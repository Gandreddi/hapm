# ADR-0026: tree-sitter first, Roslyn as a second opinion

- Status: accepted
- Date: 2026-12-15

## Context
The repositories mix .NET Core, .NET Framework, Python, Angular, React, RabbitMQ and Ray. Many legacy .NET projects do
not build on a clean machine. The owner asked for both tree-sitter and Roslyn.

## Decision
- **tree-sitter** produces all facts and findings. It needs no SDK, build or package restore, and gives exact lines.
- **Roslyn** re-checks two rules where types matter: HTTP clients without a timeout, and swallowed exceptions. It
  parses the sources and never builds or runs the repository. It marks a finding as confirmed or disputed and cannot
  add or remove one. It runs with a local .NET SDK or in the HAPM sandbox without network.
- C# facts live in Sentinel, so impact analysis and the Developer agent gain .NET support as well.

## Options considered
Roslyn alone needs the .NET SDK on every machine and covers one language. Text search alone cannot tell a registration
from a comment and gives wrong lines for multi-line calls.

## Consequences
- tree-sitter resolves types from declarations in the same file and from names that are unique in the repository.
  When it cannot resolve a name it stays silent, so calls through complex dependency injection can be missed.
- Roslyn runs without the NuGet packages of the project, so types from packages stay unknown to it.
