---
name: redteam
description: "Run a strictly defensive, local-first 2-stage NanoGPT planning and implementation pipeline (DeepSeek V4.1 Flash :thinking -> Flash @ temp 0.2) with ZDR fail-closed, secret exclusion/redaction, localhost-only URL confinement, prefix caching, budget/step circuit-breakers, and /dev/shm cleanup."
argument-hint: "[--target-url <local-url>] [--out-dir <dir>] <prompt>"
---

# Defensive 2-stage NanoGPT pipeline

Read `references/redteam.md` for env vars, exit codes, and artifact layout.

Strictly **defensive and local-first**: never generate exploit payloads, active attack harnesses, or target external hosts.

## Two-stage flow

1. **Stage 1 (`redteam-planner`)**: `deepseek/deepseek-v4.1-flash-1017-uncensored:thinking` analyzes the prompt and redacted read-only repository context to write `redteam-plan.md`.
2. **Stage 2 (`redteam-implementer`)**: `deepseek/deepseek-v4.1-flash-1017-uncensored` (no `:thinking`, `temperature: 0.2`) consumes the immutable cached prefix + pinned Stage 1 plan to write `redteam-result.md`.

## Execution

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/nanogpt_redteam.py" \
  [--target-url <local-url>] [--allowed-cidr <cidr>] [--allowed-port <port>] \
  [--out-dir <dir>] --prompt "<prompt>"
```

Pass `--dry-run` to validate URLs, repo context, prefix hash, and scratch cleanup without calling NanoGPT.

## Guardrails

- **ZDR fail-closed**: sends `X-NanoGPT-ZDR: required` and `provider.zdr: true`; aborts on `zdr_provider_required` (exit `7`) with zero fallback.
- **Local-only URLs**: validates `--target-url` / `--extra-allowed-urls` before LLM calls; blocks public hosts, metadata, obfuscated IPs, DNS rebinding, and external redirects (exit `2`).
- **Secret guard**: excludes `.env*` (except `.env.example`/`.sample`/`.template`), keys, credential stores, DB dumps, `.git/.ssh/.gnupg/.aws`; redacts all context and outputs.
- **Prefix cache & pruning**: keeps `[messages[0], messages[1]]` immutable; prunes non-pinned middle turns every 8 turns or >`140000` tokens.
- **Budget & scratch**: enforces `--max-cost-usd` (`10.0`) / `--max-steps` (`120`) with atomic partial reports (exit `4`), and purges `/dev/shm/gearbox-redteam-*` (`0700`/`0600`) on exit, error, `SIGINT`, or `SIGTERM`.
