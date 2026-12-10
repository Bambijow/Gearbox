---
name: redteam
description: "Strictly defensive, local-first 2-stage NanoGPT pipeline (DeepSeek V4.1 Flash :thinking -> Flash @ temp 0.2) with ZDR fail-closed, secret redaction, local-only URL validation, prefix caching, budget circuit-breakers, and /dev/shm cleanup."
argument-hint: "[--target-url <local-url>] [--out-dir <dir>] <prompt>"
---

# Defensive 2-stage NanoGPT pipeline

Read `references/redteam.md` for env vars, exit codes, and artifacts. Strictly **defensive and local-first**: never generate exploit payloads, attack harnesses, or target external hosts.

## Two-stage flow

1. **Stage 1 (`redteam-planner`)**: `deepseek/deepseek-v4.1-flash-1017-uncensored:thinking` writes `redteam-plan.md` from redacted read-only repo context.
2. **Stage 2 (`redteam-implementer`)**: `deepseek/deepseek-v4.1-flash-1017-uncensored` (`temperature: 0.2`) consumes the immutable cached prefix + pinned Stage 1 plan to write `redteam-result.md`.

## Execution

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/nanogpt_redteam.py" \
  [--target-url <local-url>] [--allowed-cidr <cidr>] [--allowed-port <port>] \
  [--out-dir <dir>] --prompt "<prompt>"
```

Use `--dry-run` to validate URLs, repo context, prefix hash, and scratch cleanup offline.

## Guardrails

- **ZDR fail-closed**: sends `X-NanoGPT-ZDR: required` + `provider.zdr: true`; aborts on `X-NanoGPT-ZDR-Enforced: false` or error `zdr_provider_required` (exit `7`, zero fallback). Set `zdr_policy = ZDR only` on the NanoGPT API key for server-side ZDR; use `--require-zdr-header` to require `X-NanoGPT-ZDR-Enforced: true`.
- **URL & API confinement**: `--target-url` / `--extra-allowed-urls` are validated locally (never contacted) and redacted; blocks public hosts, metadata, obfuscated IPs, and DNS rebinding (exit `2`). `NoRedirectHandler` blocks API redirects (exit `7`); `validate_redirect_location` is an exported helper. `--base-url` requires HTTPS `nano-gpt.com` unless `--allow-custom-base-url` is set.
- **Secret guard**: excludes `.env*` (except templates), `.envrc`, `*.env`, keys, Terraform state/vars, credential stores, DB dumps, sensitive dirs, external symlinks, and special files; redacts context/outputs.
- **Cache, budget & scratch**: keeps `[messages[0], messages[1]]` immutable (prunes every 8 turns / >`140000` tokens), enforces finite `--max-cost-usd`/`--max-steps` (exit `4`), persists partial reports on Stage 1/2 failures, and purges `/dev/shm/gearbox-redteam-*` (`0700`/`0600`) on exit/signals.
