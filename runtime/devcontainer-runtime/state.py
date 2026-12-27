"""Per-container and per-user state, shared by entrypoint, lifecycle hooks, and cache helpers."""

import base64
import fcntl
import hashlib
import os
import re
import secrets
import socket
import stat
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

DEFAULT_UPLOAD_KEY_PATH = Path("/run/devcontainer-nix-upload.key")
LOCAL_CACHE_PROBE_TIMEOUT = 0.1
NIX32_ALPHABET = "0123456789abcdfghijklmnpqrsvwxyz"
PUBLIC_KEY_RE = re.compile(r"^[^ :\s]+:[A-Za-z0-9+/]{43}=$")
SECRET_KEY_RE = re.compile(r"^([^ :\s]+):([A-Za-z0-9+/]{86}==)$")

_ED25519_P = 2**255 - 19
_ED25519_L = 2**252 + 27742317777372353535851937790883648493
_ED25519_D = (-121665 * pow(121666, -1, _ED25519_P)) % _ED25519_P
_ED25519_BX = (
    15112221349535400772501151409588531511454012693041857206046113283949847762202
)
_ED25519_BY = (
    46316835694926478169428394003475163141307993866256225615783033603165251855960
)
_ED25519_B = (
    _ED25519_BX,
    _ED25519_BY,
    1,
    (_ED25519_BX * _ED25519_BY) % _ED25519_P,
)


class StateError(Exception):
    pass


def _ed25519_point_add(
    p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _ED25519_P
    b = ((y1 + x1) * (y2 + x2)) % _ED25519_P
    c = (2 * _ED25519_D * t1 * t2) % _ED25519_P
    d = (2 * z1 * z2) % _ED25519_P
    e = (b - a) % _ED25519_P
    f = (d - c) % _ED25519_P
    g = (d + c) % _ED25519_P
    h = (b + a) % _ED25519_P
    return (
        (e * f) % _ED25519_P,
        (g * h) % _ED25519_P,
        (f * g) % _ED25519_P,
        (e * h) % _ED25519_P,
    )


def _ed25519_scalar_mult(
    scalar: int, point: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    result = (0, 1, 1, 0)
    addend = point
    k = scalar
    while k > 0:
        if k & 1:
            result = _ed25519_point_add(result, addend)
        addend = _ed25519_point_add(addend, addend)
        k >>= 1
    return result


def _ed25519_encode_point(point: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = point
    inv_z = pow(z, -1, _ED25519_P)
    px = (x * inv_z) % _ED25519_P
    py = (y * inv_z) % _ED25519_P
    encoded = bytearray(py.to_bytes(32, "little"))
    if px & 1:
        encoded[31] |= 0x80
    return bytes(encoded)


def ed25519_public_key(seed: bytes) -> bytes:
    if len(seed) != 32:
        raise StateError(f"expected 32-byte Ed25519 seed, got {len(seed)} bytes")
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return _ed25519_encode_point(_ed25519_scalar_mult(scalar, _ED25519_B))


def ed25519_sign(seed: bytes, pub: bytes, message: bytes) -> bytes:
    if len(seed) != 32 or len(pub) != 32:
        raise StateError("Ed25519 signing requires 32-byte seed and 32-byte public key")
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    prefix = digest[32:]
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _ED25519_L
    r_encoded = _ed25519_encode_point(_ed25519_scalar_mult(r, _ED25519_B))
    k = (
        int.from_bytes(hashlib.sha512(r_encoded + pub + message).digest(), "little")
        % _ED25519_L
    )
    s = (r + k * scalar) % _ED25519_L
    return r_encoded + s.to_bytes(32, "little")


def parse_nix_public_key(text: str) -> str:
    stripped = text.strip()
    if PUBLIC_KEY_RE.fullmatch(stripped) is None:
        raise StateError(f"invalid Nix public key: {text!r}")
    _, b64_part = stripped.split(":", 1)
    try:
        raw = base64.b64decode(b64_part, validate=True)
    except ValueError as exc:
        raise StateError(f"invalid Nix public key base64: {text!r}") from exc
    if len(raw) != 32 or base64.b64encode(raw).decode("ascii") != b64_part:
        raise StateError(f"invalid 32-byte Nix public key: {text!r}")
    return stripped


def parse_nix_secret_key(text: str) -> tuple[str, bytes, bytes]:
    stripped = text.strip()
    match = SECRET_KEY_RE.fullmatch(stripped)
    if match is None:
        raise StateError("invalid Nix Ed25519 secret key format")
    key_name, b64_part = match.group(1), match.group(2)
    try:
        raw = base64.b64decode(b64_part, validate=True)
    except ValueError as exc:
        raise StateError("invalid Nix Ed25519 secret key base64") from exc
    if len(raw) != 64 or base64.b64encode(raw).decode("ascii") != b64_part:
        raise StateError("invalid 64-byte Nix Ed25519 secret key")
    seed, pub = raw[:32], raw[32:]
    if ed25519_public_key(seed) != pub:
        raise StateError("Nix Ed25519 secret key public half does not match seed")
    return key_name, seed, pub


def load_nix_secret_key_file(key_path: Path) -> tuple[str, bytes, bytes] | None:
    if not _is_plain_file(key_path) or not os.access(key_path, os.R_OK):
        return None
    flags = os.O_RDONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(key_path, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            raw = handle.read(4097)
    except OSError:
        if fd >= 0:
            os.close(fd)
        return None
    if not raw or len(raw) > 4096:
        return None
    try:
        return parse_nix_secret_key(raw.decode("ascii"))
    except (UnicodeDecodeError, StateError):
        return None


def valid_machine_id(value: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{32}", value) is not None and value != "0" * 32


def mount_points() -> set[Path]:
    def unescape(value: str) -> str:
        return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)

    return {
        Path(unescape(line.split()[4]))
        for line in Path("/proc/self/mountinfo")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.split()[4] != "/"
    }


def on_mount(path: Path, mounts: set[Path]) -> bool:
    return any(path == mount or mount in path.parents for mount in mounts)


def to_nix32_sha256(raw: bytes) -> str:
    if len(raw) != 32:
        raise StateError(f"expected 32-byte SHA-256 digest, got {len(raw)} bytes")
    chars: list[str] = []
    for idx in range(51, -1, -1):
        bit = idx * 5
        byte_idx, bit_offset = bit // 8, bit % 8
        val = (raw[byte_idx] >> bit_offset) | (
            0 if byte_idx >= 31 else (raw[byte_idx + 1] << (8 - bit_offset))
        )
        chars.append(NIX32_ALPHABET[val & 0x1F])
    return "".join(chars)


def normalize_sri_or_nix32_sha256(nar_hash: str) -> str:
    if nar_hash.startswith("sha256:") and len(nar_hash) == 59:
        return nar_hash
    if nar_hash.startswith("sha256-"):
        raw = base64.b64decode(nar_hash.removeprefix("sha256-"))
        return "sha256:" + to_nix32_sha256(raw)
    raise StateError(f"unsupported SHA-256 hash representation: {nar_hash!r}")


def read_machine_id(path: Path) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise StateError(f"machine-id must be a regular file: {path}")
        data = handle.read(34)
    if data == b"":
        return None
    try:
        value = data.removesuffix(b"\n").decode("ascii")
    except UnicodeDecodeError:
        value = ""
    if not valid_machine_id(value):
        raise StateError(f"invalid nonempty machine-id at {path}")
    return value


def machine_id_source(root: Path, mounts: set[Path]) -> tuple[Path, bool]:
    public = root / "etc/machine-id"
    target = root / "var/lib/devcontainer/machine-id"
    if public.is_symlink():
        if os.readlink(public) != "/var/lib/devcontainer/machine-id":
            raise StateError(
                "/etc/machine-id must point to /var/lib/devcontainer/machine-id"
            )
        source = target
    else:
        source = public
    external = source == public or on_mount(source, mounts)
    if source == target and any(parent.is_symlink() for parent in source.parents):
        raise StateError("machine-id state directory must not be a symlink")
    return source, external


def validate_machine_id(root: Path, mounts: set[Path]) -> None:
    source, external = machine_id_source(root, mounts)
    value = read_machine_id(source)
    if external and value is None:
        raise StateError(
            "mounted /etc/machine-id must contain a valid nonempty machine-id"
        )


def ensure_machine_id(root: Path, mounts: set[Path]) -> None:
    source, external = machine_id_source(root, mounts)
    value = read_machine_id(source)
    if external:
        if value is None:
            raise StateError(
                "mounted /etc/machine-id must contain a valid nonempty machine-id"
            )
        return
    if value is not None:
        return
    directory = source.parent
    st = directory.stat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise StateError(
            "machine-id state directory must be owned by the container user"
        )
    lock = directory / ".machine-id.lock"
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "wb") as handle:
        st = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or st.st_nlink != 1
        ):
            raise StateError("invalid machine-id lock file")
        fcntl.flock(handle, fcntl.LOCK_EX)
        if read_machine_id(source) is not None:
            return
        value = secrets.token_hex(16)
        while not valid_machine_id(value):
            value = secrets.token_hex(16)
        with tempfile.NamedTemporaryFile(
            dir=directory, prefix=".machine-id-", delete=False
        ) as output:
            temporary = Path(output.name)
            try:
                output.write((value + "\n").encode("ascii"))
                output.flush()
                os.fchmod(output.fileno(), 0o444)
                os.fsync(output.fileno())
                os.replace(temporary, source)
            finally:
                temporary.unlink(missing_ok=True)


def ensure_timezone(root: Path, mounts: set[Path], environ: dict[str, str]) -> None:
    raw_tz = environ.get("TZ", "").lstrip(":").strip()
    if not raw_tz:
        return
    try:
        zoneinfo_root = (root / "etc/zoneinfo").resolve(strict=True)
        resolved = (zoneinfo_root / raw_tz).resolve(strict=True)
    except OSError:
        return
    if not resolved.is_relative_to(zoneinfo_root) or not resolved.is_file():
        return
    zone = resolved.relative_to(zoneinfo_root).as_posix()
    state_dir = root / "var/lib/devcontainer"
    localtime_target = state_dir / "localtime"
    timezone_target = state_dir / "timezone"
    if any(
        on_mount(p, mounts)
        for p in (
            root / "etc/localtime",
            root / "etc/timezone",
            localtime_target,
            timezone_target,
        )
    ):
        return
    if not _is_writable_dir(state_dir):
        return
    link_dest = f"/etc/zoneinfo/{zone}"
    try:
        current_link = os.readlink(localtime_target)
    except OSError:
        current_link = None
    if current_link != link_dest:
        tmp_link = state_dir / f".localtime-{secrets.token_hex(8)}.tmp"
        try:
            os.symlink(link_dest, tmp_link)
            os.replace(tmp_link, localtime_target)
        finally:
            tmp_link.unlink(missing_ok=True)
    try:
        current_tz = timezone_target.read_text(encoding="utf-8")
    except OSError:
        current_tz = None
    desired_tz = f"{zone}\n"
    if current_tz != desired_tz:
        _atomic_write_text(timezone_target, desired_tz)


def init_state_dir(environ: dict[str, str]) -> Path:
    home = Path(environ.get("HOME") or "/home/vscode")
    return Path(environ.get("XDG_STATE_HOME") or home / ".local/state") / "devcontainer"


@contextmanager
def init_lock(environ: dict[str, str], *, exclusive: bool = True):
    state_dir = init_state_dir(environ)
    state_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd = os.open(
        state_dir / ".init.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StateError("initialization lock must be a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def pid1_boot_token(pid1_stat_path: Path = Path("/proc/1/stat")) -> str | None:
    try:
        # Field 22 is starttime. The parenthesized comm in field 2 may contain ')'.
        fields = pid1_stat_path.read_bytes().rsplit(b")", 1)[1].split()
        return fields[19].decode("ascii")
    except (OSError, IndexError):
        return None


def pid1_is_entrypoint(pid1_cmdline_path: Path = Path("/proc/1/cmdline")) -> bool:
    try:
        argv = pid1_cmdline_path.read_bytes().split(b"\0")
    except OSError:
        return False
    return any(os.path.basename(arg) == b"devcontainer-entrypoint" for arg in argv)


def mark_init_ready(
    environ: dict[str, str], *, pid1_stat_path: Path = Path("/proc/1/stat")
) -> None:
    token = pid1_boot_token(pid1_stat_path) or "ready"
    _atomic_write_text(init_state_dir(environ) / ".init.ready", token + "\n")


def wait_for_init_ready(
    environ: dict[str, str],
    *,
    pid1_cmdline_path: Path = Path("/proc/1/cmdline"),
    pid1_stat_path: Path = Path("/proc/1/stat"),
    timeout: float = 30.0,
) -> None:
    ready = init_state_dir(environ) / ".init.ready"
    deadline = time.monotonic() + timeout
    while True:
        with init_lock(environ, exclusive=False):
            if not pid1_is_entrypoint(pid1_cmdline_path):
                return
            token = pid1_boot_token(pid1_stat_path)
            if (
                token is not None
                and _is_plain_file(ready)
                and ready.read_bytes().strip() == token.encode("ascii")
            ):
                return
        # PID 1 may still be about to take the exclusive lock.
        if time.monotonic() >= deadline:
            raise StateError(
                "timed out waiting for devcontainer-entrypoint initialization"
            )
        time.sleep(0.01)


def ensure_xdg(environ: dict[str, str], runtime_dir: str | None = None) -> None:
    home = environ.get("HOME", "")
    for name, suffix in {
        "XDG_CONFIG_HOME": ".config",
        "XDG_CACHE_HOME": ".cache",
        "XDG_DATA_HOME": ".local/share",
        "XDG_STATE_HOME": ".local/state",
    }.items():
        value = environ.get(name) or (str(Path(home) / suffix) if home else "")
        if not value or not Path(value).is_absolute():
            raise StateError(f"{name} must be an absolute path (or HOME must be set)")
        Path(value).mkdir(parents=True, exist_ok=True)
    state_dir = init_state_dir(environ)
    (state_dir.parent / "bash").mkdir(mode=0o700, exist_ok=True)
    state_dir.mkdir(mode=0o755, exist_ok=True)
    if runtime_dir is not None:
        path = Path(runtime_dir)
        if not path.is_absolute() or ".." in path.parts:
            raise StateError("XDG_RUNTIME_DIR must be an absolute normalized path")
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = path.stat()
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.geteuid()
            or stat.S_IMODE(st.st_mode) != 0o700
        ):
            raise StateError(
                "XDG_RUNTIME_DIR must be owned by the current user with mode 0700"
            )


def parse_cache_endpoint(
    raw_addr: str, env_name: str = "DEVCONTAINER_SHARED_CACHE_ADDR"
) -> tuple[str, int, str]:
    raw_addr = raw_addr.strip()
    if raw_addr.startswith("["):
        match = re.fullmatch(r"\[([^\]]+)\]:([0-9]+)", raw_addr)
        if match is None:
            raise StateError(f"invalid {env_name}: {raw_addr!r}")
        host, port_text = match.group(1), match.group(2)
        formatted = f"[{host}]:{port_text}"
    else:
        if ":" not in raw_addr:
            raise StateError(f"{env_name} must include host:port, got {raw_addr!r}")
        host, port_text = raw_addr.rsplit(":", 1)
        if not host or not port_text.isdigit():
            raise StateError(f"invalid {env_name}: {raw_addr!r}")
        formatted = f"{host}:{port_text}"
    port = int(port_text, 10)
    if port < 1 or port > 65535:
        raise StateError(f"port out of range in {env_name}: {port}")
    return host, port, formatted


def _is_plain_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


def _is_plain_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _is_writable_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or (st.st_mode & 0o222) == 0:
        return False
    return os.access(path, os.W_OK | os.X_OK)


def has_non_loopback_interface(
    proc_net_dev: Path = Path("/proc/net/dev"),
) -> bool:
    try:
        lines = proc_net_dev.read_text(encoding="utf-8").splitlines()
    except OSError:
        return True
    interfaces = [
        line.split(":", 1)[0].strip()
        for line in lines[2:]
        if ":" in line and line.split(":", 1)[0].strip()
    ]
    if not interfaces:
        return True
    return any(iface != "lo" for iface in interfaces)


def probe_nix_http_cache(host: str, port: int, formatted: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    try:
        with socket.create_connection((host, port), timeout=timeout) as conn:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            conn.settimeout(remaining)
            request = (
                f"GET /nix-cache-info HTTP/1.1\r\n"
                f"Host: {formatted}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            conn.sendall(request)
            chunks: list[bytes] = []
            total = 0
            while total < 4096:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                conn.settimeout(remaining)
                block = conn.recv(4096 - total)
                if not block:
                    break
                chunks.append(block)
                total += len(block)
    except OSError:
        return False

    raw = b"".join(chunks).decode("utf-8", errors="replace")
    if "\r\n\r\n" in raw:
        head, body = raw.split("\r\n\r\n", 1)
    elif "\n\n" in raw:
        head, body = raw.split("\n\n", 1)
    else:
        return False

    status_line = head.splitlines()[0] if head.splitlines() else ""
    if not re.match(r"^HTTP/1\.[01]\s+200\b", status_line):
        return False
    return any(line.strip() == "StoreDir: /nix/store" for line in body.splitlines())


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}-",
        delete=False,
    ) as handle:
        tmp_path = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
            os.replace(tmp_path, path)
        finally:
            tmp_path.unlink(missing_ok=True)


def refresh_local_cache(
    environ: dict[str, str],
    mounts: set[Path] | None = None,
    post_build_hook: str | None = None,
    has_external_net: bool | None = None,
    *,
    upload_key_path: Path | str | None = None,
) -> bool:
    del mounts
    conf_path = init_state_dir(environ) / "nix-local-cache.conf"

    raw_host_addr = environ.get("DEVCONTAINER_HOST_STORE_CACHE_ADDR", "").strip()
    host_store_target = (
        parse_cache_endpoint(raw_host_addr, "DEVCONTAINER_HOST_STORE_CACHE_ADDR")
        if raw_host_addr
        else None
    )

    raw_shared_addr = environ.get("DEVCONTAINER_SHARED_CACHE_ADDR", "").strip()
    shared_cache_target = (
        parse_cache_endpoint(raw_shared_addr, "DEVCONTAINER_SHARED_CACHE_ADDR")
        if raw_shared_addr
        else None
    )
    shared_pubkey: str | None = None
    if shared_cache_target is not None:
        raw_pubkey = environ.get("DEVCONTAINER_SHARED_CACHE_PUBKEY", "").strip()
        if not raw_pubkey:
            raise StateError(
                "DEVCONTAINER_SHARED_CACHE_PUBKEY is required when DEVCONTAINER_SHARED_CACHE_ADDR is set"
            )
        shared_pubkey = parse_nix_public_key(raw_pubkey)

    host_store_reachable = False
    shared_cache_reachable = False
    if host_store_target is not None and shared_cache_target is not None:
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_host = pool.submit(
                probe_nix_http_cache,
                host_store_target[0],
                host_store_target[1],
                host_store_target[2],
                LOCAL_CACHE_PROBE_TIMEOUT,
            )
            fut_shared = pool.submit(
                probe_nix_http_cache,
                shared_cache_target[0],
                shared_cache_target[1],
                shared_cache_target[2],
                LOCAL_CACHE_PROBE_TIMEOUT,
            )
            host_store_reachable = fut_host.result()
            shared_cache_reachable = fut_shared.result()
    elif host_store_target is not None:
        host_store_reachable = probe_nix_http_cache(
            host_store_target[0],
            host_store_target[1],
            host_store_target[2],
            LOCAL_CACHE_PROBE_TIMEOUT,
        )
    elif shared_cache_target is not None:
        shared_cache_reachable = probe_nix_http_cache(
            shared_cache_target[0],
            shared_cache_target[1],
            shared_cache_target[2],
            LOCAL_CACHE_PROBE_TIMEOUT,
        )

    substituters: list[str] = []
    if host_store_reachable and host_store_target is not None:
        substituters.append(f"http://{host_store_target[2]}?trusted=1&priority=20")
    if shared_cache_reachable and shared_cache_target is not None:
        substituters.append(f"http://{shared_cache_target[2]}?priority=30")

    if not substituters:
        conf_path.unlink(missing_ok=True)
        return False

    key_path = (
        Path(upload_key_path)
        if upload_key_path is not None
        else DEFAULT_UPLOAD_KEY_PATH
    )
    active_hook = (
        post_build_hook
        if (
            shared_cache_reachable
            and bool(post_build_hook)
            and load_nix_secret_key_file(key_path) is not None
        )
        else None
    )

    external_net = (
        has_non_loopback_interface() if has_external_net is None else has_external_net
    )
    lines: list[str] = []
    if not external_net:
        lines.append(f"substituters = {' '.join(substituters)}")
    else:
        lines.append(f"extra-substituters = {' '.join(substituters)}")
    if shared_cache_reachable and shared_pubkey is not None:
        lines.append(f"extra-trusted-public-keys = {shared_pubkey}")
    if active_hook is not None:
        lines.append(f"post-build-hook = {active_hook}")
    lines.append("fallback = true")
    _atomic_write_text(conf_path, "\n".join(lines) + "\n")
    return True
