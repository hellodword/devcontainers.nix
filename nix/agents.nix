# CLI packages from the independently updated tool input, in OCI leaf order.
{
  inputs,
  system,
  collectCli,
}:
collectCli (
  with inputs.llm-agents.packages.${system};
  [
    {
      package = opencode;
      checks = [
        [
          "opencode"
          "--version"
        ]
      ];
    }
    {
      package = codex;
      checks = [
        [
          "codex"
          "--version"
        ]
      ];
    }
    {
      package = pi;
      checks = [
        [
          "pi"
          "--version"
        ]
      ];
    }
    {
      package = antigravity-cli;
      checks = [
        [
          "agy"
          "--version"
        ]
      ];
    }
  ]
)
