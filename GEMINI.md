# Gearbox on Antigravity

Gemini is the primary orchestrator; Claude Code is the independent architecture challenger, creative director and reviewer. Main control-plane must not write product files (only `.gearbox/runs/`, configured `specs_dir`, and `plans_dir`). Read `references/antigravity-runtime.md`, resolve configured models via `scripts/agy_models.py`, route tasks with `scripts/gemini_claude_router.py --cwd . --policy from-config`, then dispatch isolated worktrees and approved worker packets via `scripts/gemini_worker.py` (and `scripts/autopilot.py --runner agy` for backlog draining). No previous provider runtime calls in Antigravity mode.

Before invoking a skill, read its `SKILL.md` and `references/antigravity-runtime.md`. Map Gearbox worker/verifier/integrator/simplifier/shipper roles to `scripts/gemini_worker.py` and review/director roles to `scripts/claude_review_worker.py`; report `CAPABILITY_BLOCKED` or `MIGRATION_BLOCKED` rather than silently bypassing capabilities or review policy.

For 3D require live-verified Blender/Godot access on the Gemini worker (`--capability-proof`) and an independent review. Confirm model IDs with `agy models` / `scripts/agy_models.py discover`; defaults in the router are candidates, not proof of availability. Never use `--dangerously-skip-permissions`. Check `/hooks` for `gearbox-control-plane` before running an orchestrated skill. If missing, block.

For independent Claude review or creative direction, dispatch `python3 scripts/claude_review_worker.py` (`--role review` or `--role director`) from a fresh, clean worktree with a focused prompt. This is strictly read-only (`--permission-mode plan` and read-only tool allowlist), and checks repository integrity after execution. Do not reuse the Gemini producer's conversation.

## Architecture decision routing

For ordinary/reversible architecture or domain-modeling questions, prefer Gemini Neon. For `risk=critical` or `complexity=high`, route the primary design to configured Gemini Carbon (`frontier`) and require a fresh independent Claude Opus adversarial review before acceptance. The reviewer challenges assumptions, invariants, alternatives, migration/rollback and operational consequences. Gearbox adjudicates using specs, code and tests, not model agreement. If Claude is unavailable, block critical approval, never silently skip the second opinion. Gemini 4 model identifiers in the preview are illustrative: verify installed IDs with `agy models` and persist explicit overrides before live execution.

## User communication & `/goalbox`

Follow `references/plain-language.md` by default (`communication_style: plain`, overridable to `technical` in `.gearbox/config.md`): keep all user-facing questions, plan summaries, progress updates, and recaps accessible and free of unexplained technical jargon, never ask pure implementation/plumbing questions, and always provide a recommended default when user input is genuinely needed. Keep internal artifacts, specs, code, and worker packets fully rigorous.

For uninterrupted autonomous execution until the goal is verified or provider quota is exhausted, use `/goalbox` (`skills/goalbox/SKILL.md`, `references/goalbox-loop.md`), which runs in `--goal-mode` with full freedom to spawn Gearbox subagents according to `.gearbox/config.md`.
