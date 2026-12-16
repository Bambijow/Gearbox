---
name: resume
description: "Resume an interrupted Gearbox run from persistent state without replaying completed workers or broad discovery. Reconcile git drift, stale locks, budgets, evidence and remote IDs before continuing."
argument-hint: "[run-id | issue number | PR number] [--approve-plan] [--break-stale-lock] [--auto] [--ship] [--follow-pr] [--low-token]"
---
# Resume a Gearbox run

Read `references/control-plane.md`, `references/state-machine.md`, `references/spec-clarification.md`, `references/plain-language.md`, `references/goalbox-loop.md` (when `goal_mode: true`), `references/evidence-ledger.md`, `references/evidence-reuse.md`, `references/worker-lifecycle.md`, `references/usage-accounting.md`, `references/model-routing.md`, and the shared engineering loop.

Locate `.gearbox/runs/<run-id>/state.json` and acquire its lock (if missing, show plausible matches). Validate repo identity, branch, base/head SHAs, worktrees, issue/PR IDs, budgets, and evidence. Reconcile `children.json` before redispatching (recover artifacts, surface orphans, avoid duplicate work) and reconcile external git drift conservatively; reusable completed work is not rerun.

Continue from the first incomplete gate:
- `PLAN_APPROVAL_REQUIRED`: show stored plan/routing and stop unless `--approve-plan` or unambiguous approval is given, then `run_state.py plan-approve` while locked (digest mismatch = re-present).
- `SPEC_BLOCKED` / `HUMAN_INPUT_REQUIRED` / `UI_APPROVAL_REQUIRED`: consume forwarded answers (`human-response.json`, `clarification.status == "ANSWERED"`, or prompt) or surface stored questions, record answers, update spec/acceptance, and clear the blocker (`spec-resolve` / `human-resolve`); with `--auto` / `--ship` / `--follow-pr`, continue directly without re-asking or pausing for plan approval.
- `ISSUE_DEPENDENCY_BLOCKED`: rerun `run_state.py issue-preflight` (verify merged PRs in base branch) before planning/dispatch.
- `QUOTA_EXHAUSTED`: clear the quota blocker (`run_state.py quota-resolve`) and resume from the first incomplete step (continuing automatically in goal mode without re-asking plan approval when `goal_mode: true`).
- Other blockers / `BUDGET_EXHAUSTED`: resolve or increase budget first; preserve model assignments unless policy/availability changed.

Release the lock on completion; never create a duplicate PR.
