---
name: goalbox
description: "Autonomous Gearbox goal loop: drives any goal to verified completion without interrupting the user (only stops on quota/token exhaustion or verified PASS), with full freedom to spawn configured Gearbox workers, specialists, and reviewers."
argument-hint: "[goal | spec path | GitHub issue] [--ship] [--follow-pr] [--workers N] [--models auto|hybrid|claude-heavy|gemini-heavy|gemini-only] [--token-profile low|efficient|strict] [--communication-style plain|technical]"
---

# Goalbox — Autonomous goal loop powered by Gearbox

Drive the user's goal all the way to a genuinely verified result **without interrupting the user**, using the full Gearbox orchestration engine and subagent freedom governed by `.gearbox/config.md`.

Read:
- `references/goalbox-loop.md` for the full zero-interruption, unbounded convergence, and quota-stop protocol;
- `references/plain-language.md` for plain, jargon-free user communication (default unless `communication_style: technical`);
- `references/control-plane.md` and `references/antigravity-runtime.md` for the delegated worker boundary and runtime script mapping;
- `references/engineering-loop.md` and `references/model-routing.md` for routing, specialists, and verification gates.

## Non-negotiable behavior

1. **Do not interrupt the user.** Never stop to ask setup, model-policy, spec-clarification (`SPEC_BLOCKED`), or plan-approval (`PLAN_APPROVAL_REQUIRED`) questions. Resolve facts from the repository, make the cleanest standard product/engineering defaults for any remaining ambiguity, record those choices in plain language in `.gearbox/runs/<run-id>/assumptions.md`, and keep moving.
2. **Loop until truly done (or out of quota).** Initialize the run with `--goal-mode` (`scripts/run_state.py init --run-dir .gearbox/runs/goalbox-<slug> --run-id goalbox-<slug> --goal-mode`) and acquire the lock. This removes artificial cycle and dispatch caps. Keep iterating — plan, build, integrate, simplify, review, verify, diagnose, pivot strategy on repeat failures, repair — until every requirement passes real verification.
3. **100% freedom to spawn Gearbox subagents per config.** Read `.gearbox/config.md` (or auto-discover installed models with `scripts/agy_models.py discover` if no config exists, without prompting). Freely spawn `gearbox-inspector`, parallel isolated worktree workers (`scripts/gemini_worker.py`), specialists (`web-design`, `creative-web`, `a11y-audit`, `experience-perf`, `model-3d`, `pixel-art`, `asset-image`, `audio-design`, `level-design`, `debug`, `optimize`, `dogfood`), `integrator`, `ponytail-simplifier`, `verifier`, and independent Claude reviewers/directors (`scripts/claude_review_worker.py`) according to the repository's Gearbox config (`model_policy`, `max_parallel_workers`, `gemini_models`, `claude_models`, `capability_routing`).
4. **Stay a control plane.** Delegate all product file edits to isolated workers; never hand-edit product files from the main thread.
5. **Real verification only.** Never claim `PASS` without running real tests/checks/builds (and live browser/UI checks when UI changed). If an approach fails twice, pivot strategy or escalate model tier per config instead of repeating the same failing edit.
6. **Clean quota stop.** If a worker exits with `QUOTA_EXHAUSTED` (exit code `8`) and cannot proceed on the configured provider, save progress cleanly with `scripts/run_state.py quota-block`, release the lock, preserve all completed work, and stop gracefully. Never fabricate results or discard progress.
7. **Total-beginner plain-language reporting.** Follow `references/plain-language.md` and reply in the user's language. Under `plain` (default), speak so someone who has never coded can understand everything: hide all internal Gearbox/dev jargon (DAGs, worktrees, SHA digests, gates, raw `PASS`/`QUOTA_EXHAUSTED` labels, file paths) unless `communication_style: technical` is set or the user asks.

## Finish states

Record the machine state in `state.json` (`PASS`, `QUOTA_EXHAUSTED`, or `BLOCKED`), and report to the user in plain everyday language:

- **Done (`PASS`)**: explain simply what was built/fixed, how you checked that it really works, and any choices you made on their behalf so they can easily ask to adjust them.
- **Out of quota (`QUOTA_EXHAUSTED`)**: explain gently that the subscription usage limit was reached, reassure them that everything finished so far is safely saved, and give the one command to continue later (`/gearbox:resume <run-id>`).
- **Blocked (`BLOCKED`)** *(only for hard external impossibilities like a missing external account/key or unrequested destructive production action)*: explain in 2 simple sentences what is needed to continue.
