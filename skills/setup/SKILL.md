---
name: setup
description: "Configure Gearbox for the current repository: paths, validation, solution memory, model/effort routing, risk gates, execution budgets, Gemini/Ponytail availability, and resumable run state."
argument-hint: "[--low-token] [--output-style standard|terse|caveman] [--caveman] [--communication-style plain|technical] [optional preferences]"
---
# Configure Gearbox for this repository

## Legacy migration

Before setup, check for the former `.steelthread/` project directory. If `.gearbox/` does not exist and no legacy run lock is active, the plugin renames `.steelthread/` to `.gearbox/` and rewrites only internal path references from `.steelthread/` to `.gearbox/`. Do not ask the user to rename it manually. Branch names, issue/PR identifiers, evidence, and historical run IDs are preserved. If both directories already exist, stop and ask the user which one is authoritative instead of merging them silently.

Read repository instructions and build/CI manifests; reuse existing conventions.

Detect specs/ADR/runbook locations, `GLOSSARY.md`/`GLOSSARY-MAP.md`, research-note conventions, tests/lint/typecheck/arch/build/e2e commands, GitHub base branch, UI tooling, `gemini`, MCPs, and Ponytail. Run `scripts/repo_facts_cache.py --auto` (`engineering_signals`, `references/engineering-guardrails.md`) and `scripts/verification_plan.py --from-facts` to seed checks. Keep `docs/solutions/` canonical; do not create unused docs.

## Capability preflight

Read `references/capability-routing.md`; for REA setup use `references/rea-integration.md`. If Antigravity CLI exists, run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/capabilities.py" inventory`; persist only `available` names, never config/secrets. Record explicit Claude capabilities; live preflight wins. Keep Inspo, browser, game and image-generation availability, never credentials. No automatic REA installation.

## Model preflight

Follow `references/plain-language.md`: never dump raw jargon (`model_policy`, `token_profile`, `caveman`) on a beginner — offer the recommended one-click setup in everyday words, defaulting to `communication_style: plain`. Power users may pick worker policy (`auto`, `hybrid`, `claude-heavy`, `gemini-heavy`, `gemini-only`, `custom`), quota profile (`efficient`, `low`/`--low-token`, `strict`), output style (`standard`, `terse`, `caveman`), and communication style (`plain`, `technical`). Apply via `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/agy_models.py" init-config --cwd . [--low-token] [--output-style <style>|--caveman] [--communication-style plain|technical] --write`. Run `agy_models.py discover` when `agy` exists to resolve real Hydrogen/Neon/Carbon IDs. On Antigravity, Neon orchestrates (`references/control-plane.md`).

## Config

Write/update `.gearbox/config.md` with known fields only:

```yaml
---
specs_dir: docs/engineering/specs
plans_dir: docs/engineering/plans
solutions_dir: docs/solutions
tracker: github
base_branch: main
max_parallel_workers: 3
max_cycles: 3
learning_policy: conditional
token_profile: efficient
output_style: standard
communication_style: plain
quality_profile: standard
result_cache_policy: read-only
execution_mode: delegated-control-plane
orchestrator_product_writes: forbidden
implementation_policy: workers-only
task_review_policy: cross-provider-in-hybrid
post_pr_policy: manual
model_selection: ask-once
model_policy: hybrid
orchestrator_model: gemini-4-neon-medium
autopilot_runner: auto
claude_models:
  fast: haiku
  standard: sonnet
  deep: opus
gemini_models:
  economy: gemini-4-hydrogen-low
  standard: gemini-4-neon-medium
  frontier: gemini-4-carbon-high
allow_gemini_default_model: false
gemini_frontier_policy: escalation-or-exceptional
capability_routing: enabled
capability_preflight: live
gemini_mcp_policy: required-only
web_comp_policy: auto
web_comp_image_model: gpt-image-2.5-flare
web_comp_edit_model: gpt-image-2.5-sunburst
gemini_capabilities: []
claude_capabilities: []
hybrid_review_policy: opposite-provider
budget:
  max_worker_dispatches: 10
  max_gemini_dispatches: 12
  max_review_dispatches: 14
  max_model_escalations: 3
  max_pr_repair_cycles: 3
risk_policy:
  auth: high
  permissions: high
  billing: high
  destructive_migration: critical
  persistence: high
  concurrency: high
  public_api: medium
human_gate:
  - destructive_migration
  - privilege_change
  - breaking_external_contract
  - production_config
gemini_bin: agy
ponytail: preferred
test_commands: []
check_commands: []
arch_commands: []
ui_commands: []
verification_catalog: []
---
```

When `model_policy: hybrid`, `task_review_policy: cross-provider-in-hybrid` means every implementation task is reviewed once by the opposite provider before integration. The reviewer model is selected from the task tier with `scripts/review_router.py`; do not use a frontier reviewer for trivial work.

`ask-once` means a run prompts only when model policy is missing/unresolved, then offers to persist it. `--models ask` always prompts. If migrating an older Gearbox config, remove legacy intermediate Gemini tiers and normalize to `economy=Hydrogen`, `standard=Neon`, `frontier=Carbon`.

Ensure `.gearbox/.gitignore` ignores `runs/` and `diagnostics/`. Regenerate `docs/solutions/index.md` if solution notes exist. Do not edit `CLAUDE.md` just to advertise Gearbox.

## Control-plane enforcement

Gearbox ships `hooks/hooks.json` and `scripts/orchestrator_guard.py`; do not copy it into project settings. It activates automatically for orchestrated front doors and stores its per-session marker in system temp, not the repo.
