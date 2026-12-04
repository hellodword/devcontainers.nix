# Agent CLI packages split into redistributable open-source and restricted unfree layers.
{ inputs, system }:
let
  codex = inputs.llm-agents.packages.${system}.codex;
  opencode = inputs.llm-agents.packages.${system}.opencode;
  paseo = inputs.llm-agents.packages.${system}.paseo;
  pi = inputs.llm-agents.packages.${system}.pi;
  antigravity-cli = inputs.llm-agents.packages.${system}.antigravity-cli;
in
{
  inherit
    codex
    opencode
    paseo
    pi
    ;
  ossPackages = [
    codex
    opencode
    paseo
    pi
  ];
  restrictedPackages = [
    antigravity-cli
  ];
  allPackages = [
    codex
    opencode
    paseo
    pi
    antigravity-cli
  ];
}
