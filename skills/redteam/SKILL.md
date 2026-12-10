---
name: redteam
description: "Strictly defensive, local-first 4-stage funnel (Hydrogen -> Carbon High -> DeepSeek Flash @ 0.2 -> DeepSeek :thinking @ 0.6) keeping repo code out of NanoGPT, with public-domain neutralization, stage3-handoff escalation, confined local tools, ZDR fail-closed, reasoning scrubbing, redaction, cumulative budgets, and /dev/shm cleanup."
argument-hint: "[--target-url <local-url>] [--auth-context-file <json>] [--prompt-file <path>] [--out-dir <dir>] [--no-stage4-escalation] [--planner gemini|nanogpt]"
---

# Defensive 4-stage hybrid funnel

Read `references/redteam.md` for schemas, flags, env vars, exit codes, and artifacts. Strictly **defensive and local-first**: never generate exploit payloads, run shell tools in Stages 3/4, or target external hosts.

## 4-stage funnel (`--planner gemini`, default)

1. **Stage 1 (`Architecture Mapper`)**: Gemini 4 Hydrogen (`economy`, `--mode plan`) scans local repo (excluding `.env*`, keys, dumps, `--prompt-file`) -> `repo-inventory.json`.
2. **Stage 2 (`AppSec Surface Synthesizer`)**: Gemini 4 Carbon High (`frontier`, `--mode plan`) builds a local invariant matrix; `sanitize_security_surface` neutralizes public domains/URLs to relative paths or `127.0.0.1` and redacts secrets -> `security-surface.json`.
3. **Stage 3 (`Fast Sweep`)**: NanoGPT `deepseek/deepseek-v4.1-flash-1017-uncensored` (`temp: 0.2`, ZDR fail-closed, ~65% steps) runs with **Zero-Code-To-NanoGPT** and confined tools (`local_http_request`, `local_parallel_requests`, `check_callback_witness`, `record_verified_finding`). Host builds sanitized `stage3-handoff.json`.
4. **Stage 4 (`Deep Escalation`)**: NanoGPT `deepseek/deepseek-v4.1-flash-1017-uncensored:thinking` (`temp: 0.6`, `120s` timeout, ZDR fail-closed, ~35% steps under shared `BudgetGuard`) investigates `escalation_leads` with 3-message pinned prefix (`messages[0..2]`) and `reasoning_content`/`<think>` scrubbing. Short-circuits on `--no-stage4-escalation`, empty leads, or exhausted budget.

Pass `--planner nanogpt` for the legacy 2-stage flow (`:thinking` -> flash).

## Execution

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/nanogpt_redteam.py" \
  [--target-url <local-url>] [--auth-context-file <json>] [--prompt-file <path>] \
  [--allowed-cidr <cidr>] [--allowed-port <port>] [--no-stage4-escalation] [--out-dir <dir>]
```

Use `--dry-run` to validate URLs, resolve slugs, inspect Stage 3/4 step budgets, verify `--prompt-file` exclusion, prefix hash, and scratch cleanup offline.

## Guardrails

- **Zero-Code & neutralization**: no raw source, `repo-inventory.json`, or public domains reach NanoGPT across Stages 3 + 4 by default.
- **ZDR & local confinement**: `X-NanoGPT-ZDR: required` + `provider.zdr: true` (exit `7`, no fallback); `assert_allowed_target_url` + `NoRedirectHandler` confine probes and `LocalCallbackWitness` (`127.0.0.1`).
- **Evidence, hygiene, budget & scratch**: `record_verified_finding` requires dynamic proof + replay (`>= 2` ledger calls); Stage 4 scrubs `reasoning_content`/`<think>`; enforces cumulative `--max-cost-usd`/`--max-steps` (exit `4`); consolidates into `redteam-findings.json` + `redteam-report.md`; purges `/dev/shm/gearbox-redteam-*` and stops witness on exit/signals.
