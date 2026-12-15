# ADR-0025: GitHub Copilot as a gateway provider

- Status: proposed. The code is ready but off. A Copilot administrator must confirm the points below.
- Date: 2026-12-15
- Updates: the GitHub Copilot rule in ADR-0023

## Context
The office wants to run the agents on its GitHub Copilot licences. ADR-0023 allows only the official SDK, only for
low volume, and only after an administrator confirms terms, billing and data approval. `github-copilot-sdk` has since
been replaced by `microsoft-copilot-sdk`.

## Decision
- Add the provider type `copilot_sdk`, using `microsoft-copilot-sdk` 2.x as an optional install.
- Use Copilot as a plain chat model: sessions start in `empty` mode with no tools, and each session is deleted after
  the answer. The SDK files live in a separate folder, never in the user's `~/.copilot`.
- Use only the token named in `github_token_ref`. The signed-in user, IDE sessions and other environment tokens are
  ignored. Copied IDE tokens and proxies stay forbidden.
- The gateway refuses to start when an alias uses Copilot and `data_approval` is empty.
- Allowed uses: review of rule hits (at most `max_reviews` per run) and HLD purpose text. Bulk enrichment in Sentinel
  stays forbidden. Copilot offers no embeddings.

## The administrator must confirm
1. The licence terms allow automated use by a service, and which account or app holds the token.
2. How the requests are billed, and the monthly limit.
3. Which models the organisation has enabled.
4. That code from the ten repositories may be sent to them.

## Options considered
Calling Copilot's private endpoints breaks its terms. Azure AI Foundry (ADR-0020) stays supported and needs no change
in the agents, because they only name the aliases `smart` and `fast`.

## Consequences
- The gateway's cost figure comes from `prices` in the configuration, not from the Copilot bill.
- The SDK has no limit for output tokens, so the gateway's limit does not shorten an answer. Budgets still apply.
- Tested against a stand-in, and against SDK 2.0.14 with an invalid token: the client started and GitHub refused the
  token, as it should. Nobody has received a live answer yet.
