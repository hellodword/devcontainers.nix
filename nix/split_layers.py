#!/usr/bin/env python3
"""Deterministic store-closure layer splitter and permission generator for nix2container."""

from __future__ import annotations

import argparse
import json
import os
import re
import zlib
from collections import deque
from pathlib import Path

SOLO_THRESHOLD_BYTES = 32 * 1024 * 1024
PNAME_SPLIT_RE = re.compile(r"-(?=[0-9])")


def parse_pname(store_path: str) -> str:
    name = os.path.basename(store_path)
    drv_name = name[33:] if len(name) > 33 and name[32] == "-" else name
    return PNAME_SPLIT_RE.split(drv_name, maxsplit=1)[0]


def compute_transitive_dependents(
    domain_by_path: dict[str, dict[str, object]],
) -> dict[str, int]:
    rev_adj: dict[str, list[str]] = {path: [] for path in domain_by_path}
    for src, info in domain_by_path.items():
        refs = info.get("references")
        if not isinstance(refs, list):
            continue
        for ref in refs:
            if isinstance(ref, str) and ref != src and ref in rev_adj:
                rev_adj[ref].append(src)

    counts: dict[str, int] = {}
    for root in domain_by_path:
        visited = {root}
        queue = deque([root])
        while queue:
            cur = queue.popleft()
            for dep in rev_adj[cur]:
                if dep not in visited:
                    visited.add(dep)
                    queue.append(dep)
        counts[root] = len(visited) - 1
    return counts


def build_split_groups(
    domain_by_path: dict[str, dict[str, object]],
    prior_paths: set[str],
    *,
    small_buckets: int,
    single_layer: bool,
    pinned_leaves: list[str],
) -> list[list[str]]:
    domain_paths = set(domain_by_path)
    if not domain_paths:
        raise ValueError("domain closure must not be empty")
    if small_buckets < 1:
        raise ValueError(f"small_buckets must be >= 1, got {small_buckets}")

    groups: list[list[str]] = []
    overlap = sorted(domain_paths & prior_paths)
    if overlap:
        groups.append(overlap)

    new_set = domain_paths - prior_paths
    if new_set:
        if single_layer:
            groups.append(sorted(new_set))
        else:
            leaf_list: list[str] = []
            seen_leaves: set[str] = set()
            for leaf in pinned_leaves:
                if leaf in new_set and leaf not in seen_leaves:
                    leaf_list.append(leaf)
                    seen_leaves.add(leaf)

            pool_set = new_set - seen_leaves
            dependents = compute_transitive_dependents(domain_by_path)
            solo = [
                path
                for path in pool_set
                if int(domain_by_path[path].get("narSize", 0)) >= SOLO_THRESHOLD_BYTES
            ]
            solo.sort(key=lambda path: (-dependents[path], parse_pname(path), path))
            for path in solo:
                groups.append([path])

            small = sorted(
                path
                for path in pool_set
                if int(domain_by_path[path].get("narSize", 0)) < SOLO_THRESHOLD_BYTES
            )
            buckets: list[list[str]] = [[] for _ in range(small_buckets)]
            for path in small:
                idx = zlib.crc32(parse_pname(path).encode("utf-8")) % small_buckets
                buckets[idx].append(path)
            for bucket in buckets:
                if bucket:
                    groups.append(bucket)

            for leaf in leaf_list:
                groups.append([leaf])

    if not groups or any(not group for group in groups):
        raise AssertionError("split groups must be non-empty")
    flattened = [path for group in groups for path in group]
    if len(flattened) != len(domain_paths) or set(flattened) != domain_paths:
        raise AssertionError("split groups do not partition domain closure")
    return groups


def build_store_perms(domain_paths: list[str]) -> list[dict[str, object]]:
    return [
        {
            "path": path,
            "regex": ".*",
            "mode": "",
            "uid": 1000,
            "gid": 1000,
            "uname": "vscode",
            "gname": "vscode",
        }
        for path in domain_paths
    ]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--attrs",
        type=Path,
        required=True,
        help="Path to Nix structured attributes JSON (.attrs.json)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="Output directory receiving split.json and perms.json",
    )
    parser.add_argument(
        "--small-buckets",
        type=int,
        default=1,
        help="Maximum number of pname-hashed buckets for < 32 MiB paths",
    )
    parser.add_argument(
        "--single-layer",
        action="store_true",
        help="Place all new domain paths into a single layer",
    )
    parser.add_argument(
        "--pinned-leaf",
        action="append",
        default=[],
        help="Store path emitted as a dedicated single-path layer at the end of the domain",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    attrs = json.loads(args.attrs.read_text(encoding="utf-8"))
    domain_entries = attrs.get("domain") or []
    prior_entries = attrs.get("prior") or []

    domain_by_path: dict[str, dict[str, object]] = {
        str(entry["path"]): entry for entry in domain_entries
    }
    prior_paths = {str(entry["path"]) for entry in prior_entries}

    groups = build_split_groups(
        domain_by_path,
        prior_paths,
        small_buckets=args.small_buckets,
        single_layer=args.single_layer,
        pinned_leaves=list(args.pinned_leaf),
    )
    perms = build_store_perms(sorted(domain_by_path))

    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "split.json").write_text(
        json.dumps(groups, indent=2) + "\n",
        encoding="utf-8",
    )
    (args.out_dir / "perms.json").write_text(
        json.dumps(perms, indent=2) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
