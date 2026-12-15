# ADR-0024: Redact secrets before text reaches a model provider

- Status: accepted (the repository owner approved the change on 2026-12-15)
- Date: 2026-12-15

## Context
The gateway redacted text for its own records but sent the original prompt to the provider. Test secrets in common
places (connection strings, `web.config` keys, appsettings) also passed the existing patterns. The new agents read
many more repositories, so this had to be fixed first.

## Decision
- One detector, `hapm_codeintel.secrets`, replaces secret **values** and keeps line counts, so line references stay valid.
- The gateway redacts chat messages and embedding inputs before the provider call. Patterns from the configuration
  run first, then the shared detector.
- ArchAgent and NFR Agent also redact each file as it is read, so facts, reports and tickets are clean too.
- The Developer agent may not push a change that contains a redaction marker or a detected secret.

## Options considered
Redacting only in the new agents would leave the Developer agent and Sentinel exposed. Blocking prompts with secrets
would stop work on every legacy repository.

## Consequences
- A model cannot see the value it is asked to remove. It still sees the key and the line.
- Pattern matching misses unusual secrets. It reduces the risk and does not replace rotating secrets found in code.
