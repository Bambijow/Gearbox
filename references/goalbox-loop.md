# Goalbox — Autonomous Gearbox Convergence Loop

`/goalbox` combines `/goal`-style zero-interruption persistence with Gearbox's full multi-agent orchestration, isolated worktrees, configured model routing, specialist lanes, and real verification gates.

## Core contract

1. **Zero interruptions**: Once launched, `/goalbox` never pauses to ask setup questions, model-policy questions, spec clarification questions, or plan-approval checkpoints.
2. **Unbounded convergence**: Unlike `/loop` (capped at `max_cycles: 3` and fixed dispatch budgets), `/goalbox` loops until the requested goal is genuinely achieved and verified (`PASS`), or until provider token/API quota is actually exhausted (`QUOTA_EXHAUSTED`).
3. **100% subagent freedom per Gearbox config**: The orchestrator freely spawns whatever mix of Gearbox subagents, parallel workers, specialists, reviewers, simplifiers, and verifiers best achieves the goal, strictly honoring `.gearbox/config.md` (`model_policy`, `gemini_models`, `claude_models`, `max_parallel_workers`, `capability_routing`, `token_profile`, `ponytail`, `quality_profile`).
4. **Delegated control plane preserved**: The main orchestrator plans, inspects, routes, verifies, and adjudicates; isolated Gearbox workers perform all product edits (`scripts/gemini_worker.py` on Antigravity; `worker-*` / role agents on Claude Code).
5. **Plain-language communication**: Read `references/plain-language.md`. Keep all user-facing messages, progress notes, assumptions, and final summaries clear and jargon-free unless `communication_style: technical` is configured.

## 1. Zero-prompt initialization

Initialize the run with `--goal-mode` before any work:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/run_state.py" init \
  --run-dir ".gearbox/runs/goalbox-<slug>" \
  --run-id "goalbox-<slug>" \
  --goal-mode
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/run_state.py" lock \
  --run-dir ".gearbox/runs/goalbox-<slug>"
```

`--goal-mode`:
- Sets `state.goal_mode = true`;
- Auto-approves plans (`plan_approval.required = false`, `approved_by = "goalbox"`);
- Clears artificial `max_cycles` and dispatch caps (`max_worker_dispatches`, `max_gemini_dispatches`, `max_review_dispatches`, `max_model_escalations`, `max_pr_repair_cycles` become `null` = unlimited).

### Automatic config & model resolution

- If `.gearbox/config.md` exists, resolve it with `scripts/agy_models.py resolve --cwd .` and honor its `model_policy`, `gemini_models`, `claude_models`, `max_parallel_workers`, `capability_routing`, and `communication_style`.
- If `.gearbox/config.md` is missing, do **not** ask the user to run `/setup`. Discover installed models with `scripts/agy_models.py discover`, use `gemini-heavy` on Antigravity (or `hybrid` when Claude Code is the host), `efficient` token profile, and `plain` communication style.

## 2. Self-resolving requirements (no `SPEC_BLOCKED` pauses)

Instead of pausing on ambiguities:

1. Inspect the repository first (`gearbox-inspector` or read-only inspection) to deduce conventions, stack, existing tests, UI patterns, and architecture.
2. For any remaining product or UX ambiguity, pick the safest, cleanest, most idiomatic default that delivers the user's intent.
3. Record every assumption in plain language in `.gearbox/runs/<run-id>/assumptions.md` (what was chosen and how it can be changed later if the user wants).
4. Write a concise, verifiable `$RUN_DIR/spec.md` with concrete acceptance checks so every later cycle knows exactly what "done" means.

Never silently weaken the goal or skip requested features to finish faster.

## 3. Full subagent freedom (config-driven)

Route every task dynamically using Gearbox's routers (`scripts/gemini_claude_router.py`, `scripts/route_task.py`, `scripts/review_router.py`, `scripts/review_plan.py`) with `--cwd . --policy from-config`:

- **Exploration / investigation**: `gearbox-inspector` or `researcher` subagents whenever the codebase or external docs need parallel reading.
- **Parallel implementation**: spawn isolated worktree workers up to `max_parallel_workers` from `.gearbox/config.md`, scheduled via `scripts/frontier_scheduler.py` on non-overlapping owned paths.
- **Specialists**: automatically engage Gearbox specialist lanes whenever the goal involves them (`web-design`, `creative-web`, `a11y-audit`, `experience-perf`, `model-3d`, `review-3d`, `pixel-art`, `asset-image`, `audio-design`, `level-design`, `debug`, `optimize`, `security-audit`, `dogfood`).
- **Integration, simplification, review, verification**: delegate to `integrator`, `ponytail-simplifier`, independent reviewers (`claude_review_worker.py` / `gemini_worker.py --kind review` according to `model_policy`), and `verifier`.
- **Shipping**: only when `--ship` is explicitly passed, delegate commit/push/PR creation to `shipper` after `PASS`.

## 4. Unbounded convergence & anti-spin loop

Repeat cycles (`cycle = 0, 1, 2, ...`) until **all acceptance checks, tests, builds, and visual/runtime verifications genuinely pass**:

1. **Plan / Re-plan**: build or refine the DAG for remaining unmet criteria; persist the auto-approved digest (`run_state.py plan-await --plan <dag> --auto`).
2. **Execute**: dispatch ready workers in parallel isolated worktrees.
3. **Integrate**: merge accepted worktree commits via `integrator`.
4. **Simplify & Review**: simplify material complexity (`ponytail-simplifier`) and run configured reviews.
5. **Verify for real**: run repository-native tests, lint, typecheck, build, and live UI/browser/runtime checks via `verifier` (and `dogfood` / Playwright when UI is touched). Never declare `PASS` on unverified claims.
6. **Diagnose & pivot on failure**:
   - Record validated failures via `scripts/repair_findings.py`.
   - If the same strategy fails twice, **do not repeat it**: pivot strategy — inspect deeper, split the task differently, escalate model tier (`economy -> standard -> deep -> frontier` per config), or dispatch an independent diagnostic review — and continue looping!

## 5. Stop conditions

`/goalbox` stops **only** in these three cases:

### A. `PASS` — Goal achieved and verified
- All goal requirements and acceptance checks are verified with fresh evidence.
- Release the lock (`run_state.py unlock`) and clean up temporary worktrees (`run_state.py cleanup-worktrees`).
- Report in plain language (per `references/plain-language.md`):
  1. What was built / fixed;
  2. How it was verified;
  3. Any sensible assumptions made (so the user can easily tweak them).

### B. `QUOTA_EXHAUSTED` — Token or API quota reached
- Workers (`gemini_worker.py` and `claude_review_worker.py`) detect provider quota / rate-limit / token-exhaustion errors and exit with code `8` (`QUOTA_EXHAUSTED:`).
- If a secondary provider's quota runs out on a **non-critical** review under `gemini-heavy`, log a note and continue with Gemini review so the goal keeps progressing.
- If the primary provider (or a mandatory critical-risk reviewer) hits quota exhaustion:
  1. Persist the clean blocker without losing any completed commits or evidence:
     ```bash
     python3 "${CLAUDE_PLUGIN_ROOT}/scripts/run_state.py" quota-block \
       --run-dir "$RUN_DIR" \
       --provider <gemini|claude> \
       --message "<plain reason>"
     python3 "${CLAUDE_PLUGIN_ROOT}/scripts/run_state.py" unlock --run-dir "$RUN_DIR"
     ```
  2. Report in plain language what is already completed and saved, and give the single command to resume once quota resets: `/gearbox:resume <run-id>`.

### C. Hard external impossibility (rare)
- Never interrupt for ordinary design, architecture, naming, or coding choices.
- Only stop if progress is physically impossible without an external secret/account/service that does not exist locally (e.g. a missing third-party API key that cannot be mocked/tested locally) or if completing the goal would perform an unrequested destructive production action (dropping prod data, force-pushing protected branches, spending real money).
- Persist via `run_state.py human-block`, unlock, and explain in 2 plain sentences what is needed to resume.
