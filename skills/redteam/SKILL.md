---
name: redteam
description: "Strictly defensive, local-first 3-stage hybrid pipeline (Hydrogen -> Carbon High -> DeepSeek V4.1 Flash ZDR @ temp 0.2) keeping repo code out of NanoGPT by default, with public-domain neutralization, confined local-only tools, ZDR fail-closed, secret redaction, budget guards, and /dev/shm cleanup."
argument-hint: "[--target-url <local-url>] [--auth-context-file <json>] [--prompt-file <path>] [--out-dir <dir>] [--planner gemini|nanogpt]"
---

# Defensive 3-stage hybrid pipeline

Read `references/redteam.md` for schemas, flags, env vars, exit codes, and artifacts. Strictly **defensive and local-first**: never generate exploit payloads, run shell tools in Stage 3, or target external hosts.

## 3-stage flow (`--planner gemini`, default)

1. **Stage 1 (`Architecture Mapper`)**: Gemini 4 Hydrogen (`agy_models` `economy`, `--mode plan`) scans the local repo (excluding `.env*`, keys, dumps, `--prompt-file`) -> `repo-inventory.json`.
2. **Stage 2 (`AppSec Surface Synthesizer`)**: Gemini 4 Carbon High (`agy_models` `frontier`, `--mode plan`) builds a local invariant matrix; `sanitize_security_surface` neutralizes public URLs/domains to relative paths or `127.0.0.1` and redacts secrets -> `security-surface.json`.
3. **Stage 3 (`Dynamic Runner`)**: NanoGPT `deepseek/deepseek-v4.1-flash-1017-uncensored` (no `:thinking`, `temperature: 0.2`, ZDR fail-closed) runs with **Zero-Code-To-NanoGPT** (`--allow-runner-repo-read` off by default): `messages[0]` = `--prompt-file` (or built-in default), `messages[1]` = sanitized `security-surface.json` + validated `--auth-context-file`, confined tools (`local_http_request`, `local_parallel_requests`, `check_callback_witness`, `record_verified_finding`).

Pass `--planner nanogpt` for the legacy 2-stage NanoGPT flow (`:thinking` -> flash).

## Execution

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/nanogpt_redteam.py" \
  [--target-url <local-url>] [--auth-context-file <json>] [--prompt-file <path>] \
  [--allowed-cidr <cidr>] [--allowed-port <port>] [--out-dir <dir>]
```

Use `--dry-run` to validate URLs, resolve Hydrogen/Carbon slugs, verify `--prompt-file` exclusion, prefix hash, and scratch cleanup offline.

## Guardrails

- **Zero-Code & neutralization**: no raw source, `repo-inventory.json`, or public domains reach NanoGPT by default.
- **ZDR & local confinement**: `X-NanoGPT-ZDR: required` + `provider.zdr: true` (exit `7`, no fallback); `assert_allowed_target_url` + `NoRedirectHandler` confine probes and `LocalCallbackWitness` (`127.0.0.1`) to local/allowed CIDRs.
- **Evidence, budget & scratch**: `record_verified_finding` requires dynamic proof + replay; `[messages[0], messages[1]]` is immutable; enforces `--max-cost-usd`/`--max-steps` (exit `4`) and `--max-scenario-retries` (`8`); purges `/dev/shm/gearbox-redteam-*` and stops witness on exit/signals.
