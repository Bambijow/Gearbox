# Gearbox Antigravity Runtime Mapping

On Antigravity Desktop and `agy` CLI, **Gemini Neon** is the primary orchestrator (`gearbox-orchestrator`, `model: inherit` by default). The main orchestrator is strictly a control plane: it may write only inside `.gearbox/runs/`, configured `specs_dir`, and `plans_dir`. All product code, tests, migrations, simplifications, integrations, and PR actions are executed through isolated headless workers.

## 1. Model Discovery & Configuration

Commands below use `"$HOME/.gemini/config/plugins/gearbox"` (expands natively in Windows PowerShell and POSIX `sh`/`bash`/`zsh`; workspace-local installs use `.agents/plugins/gearbox`, and Windows `cmd.exe` uses `"%USERPROFILE%\.gemini\config\plugins\gearbox"`).

During `/gearbox:setup` (or whenever local models change), discover installed slugs:

```bash
python3 "$HOME/.gemini/config/plugins/gearbox/scripts/agy_models.py" discover
```

Persist the exact returned IDs into `.gearbox/config.md`:

- `orchestrator_model`: configured Gemini Neon slug
- `gemini_models.economy`: Hydrogen slug
- `gemini_models.standard`: Neon medium slug
- `gemini_models.deep`: Neon high slug
- `gemini_models.frontier`: Carbon slug
- `autopilot_runner: agy`
- `model_policy: gemini-heavy` *(recommended default on Antigravity for Google AI Ultra + Claude Max: keeps orchestration, implementation, verification, simplification, integration, shipping, routine reviews, ordinary architecture, refine UI, and technical quality audits 100% on Gemini; reserves Claude Max for high-risk/security reviews, critical architecture adversarial challenge, and major creative direction)*. Use `hybrid` for strict opposite-provider review on every task, or `gemini-only` when Claude CLI is unavailable on ordinary tasks (critical architecture still blocks without Claude Opus).
- `token_profile: low` *(optional Low-Token Mode for lower-quota subscriptions such as Google AI Pro + Claude Pro)*: activate during `/gearbox:setup --low-token` or apply directly with:
  ```bash
  python3 "$HOME/.gemini/config/plugins/gearbox/scripts/agy_models.py" init-config --cwd . --low-token --write
  ```
  This sets `output_style: terse`, `quality_profile: dev`, `max_parallel_workers: 1`, `max_cycles: 2`, `context_max_bytes: 6144`, `ponytail: material-only`, `learning_policy: off`, `web_comp_policy: skip`, and tighter dispatch/escalation budgets while preserving Carbon + Claude Opus on critical architecture and critical-risk reviews.
- `output_style: standard | terse | caveman`: controls prose verbosity in summaries, notes, and findings (`standard` default for `efficient`/`strict`, `terse` default for `low`, or opt-in `--output-style caveman` / `--caveman` via `/gearbox:setup` or `agy_models.py init-config`). Never compresses code, diffs, specs, PR text, or critical-risk rationale.
- `communication_style: plain | technical`: controls user-facing jargon level (`plain` default per `references/plain-language.md`: everyday outcome-focused language, no plumbing questions, recommended option clearly marked; set `technical` via `/gearbox:setup --communication-style technical` for raw engineering terminology in chat).
- `/gearbox:goalbox`: uninterrupted autonomous Gearbox goal loop (`references/goalbox-loop.md`, initialized via `run_state.py init --goal-mode`). Removes artificial cycle/dispatch caps, auto-approves plans, self-resolves ambiguities with documented assumptions, spawns any Gearbox subagents per `.gearbox/config.md`, and stops only on verified `PASS` or provider `QUOTA_EXHAUSTED` (worker exit code `8`).

## 2. Routing Commands

Resolve task, specialist, and review routes from `.gearbox/config.md` (`--policy from-config` defaults to `gemini-heavy` on Antigravity):

```bash
python3 "$HOME/.gemini/config/plugins/gearbox/scripts/gemini_claude_router.py" \
  --cwd . --policy from-config --task-kind <kind> --risk <risk> --complexity <complexity>

python3 "$HOME/.gemini/config/plugins/gearbox/scripts/review_router.py" \
  --cwd . --policy from-config --implementation-engine gemini --task-tier <tier> --risk <risk> --json

python3 "$HOME/.gemini/config/plugins/gearbox/scripts/review_plan.py" \
  --cwd . --policy from-config --quality-plan <plan.json> --risk <risk>
```

## 3. Role-to-Worker Mapping

Shared skills reference conceptual Gearbox roles. On Antigravity, execute every role through its native script:

| Gearbox Role | Antigravity Command | Isolation / Gate |
| --- | --- | --- |
| `worker-low` / `worker-medium` / `worker-high` / `worker-xhigh` | `python3 "$HOME/.gemini/config/plugins/gearbox/scripts/gemini_worker.py" --kind implementation --model-tier economy\|standard\|deep\|frontier --worktree <wt> --prompt <pkt> --result <out> --owned-path <path> --commit-message "<msg>" --run-dir <run>` | Isolated git worktree, strict owned-path check, optional local task commit |
| Routine `task-reviewer` (`bounded` / `normal` low-medium under `gemini-heavy`), `review-3d`, technical quality audits (`a11y`, `perf`, `visual-regression`, `content`, `design-system`, `refine` UI) | `python3 "$HOME/.gemini/config/plugins/gearbox/scripts/gemini_worker.py" --kind review --model-tier economy\|deep\|frontier --worktree <wt> --prompt <pkt> --result <out> --cwd . --run-dir <run>` | Fresh `--mode plan` Gemini session, clean-worktree gate, 0 Claude quota |
| High-risk / critical `task-reviewer*`, `cross-reviewer`, critical architecture challenge, `redesign`/`creative-web` final review | `python3 "$HOME/.gemini/config/plugins/gearbox/scripts/claude_review_worker.py" --role review --model-tier standard\|deep [--effort low\|medium\|high\|xhigh\|max] --worktree <wt> --prompt <pkt> --result <out> --cwd . --run-dir <run>` | Fresh `claude -p --permission-mode plan --permission-prompts none --tools Read,Glob,Grep --disable-slash-commands --exclude-dynamic-system-prompt-sections --strict-mcp-config`, effort/pacing/resource signals, live elapsed-time clock, generous backstops (25 turns / 600s), clean-worktree gate before and after, optional `harness_issues` -> `harness-reports.jsonl` |
| Major creative direction (`web-design` `surface`/`redesign`, `creative-web`, `art-direction`, `audio-design`, `level-design`, `motion-design`) | `python3 "$HOME/.gemini/config/plugins/gearbox/scripts/claude_review_worker.py" --role director --model-tier deep [--effort high\|xhigh] [--mcp-config <cfg>] --worktree <wt> --prompt <pkt> --result <out> --cwd . --run-dir <run>` | Single read-only structured contract (`worker-director-result.schema.json`), 20-turn / 600s backstop, explicit effort & time signals, optional `harness_issues` reporting; Gemini executes and reviews technical gates |
| `verifier` | `python3 "$HOME/.gemini/config/plugins/gearbox/scripts/gemini_worker.py" --kind verify --model-tier economy --worktree <wt> --prompt <pkt> --result <out> --cwd . --run-dir <run>` | Read-only verification gate |
| `ponytail-simplifier` | `python3 "$HOME/.gemini/config/plugins/gearbox/scripts/gemini_worker.py" --kind simplify --model-tier standard --worktree <wt> --prompt <pkt> --result <out> --owned-path <path> --commit-message "<msg>" --run-dir <run>` | Owned-path bounded simplification |
| `integrator` | `python3 "$HOME/.gemini/config/plugins/gearbox/scripts/gemini_worker.py" --kind integrate --model-tier economy --worktree <wt> --prompt <pkt> --result <out> --cwd . --run-dir <run>` | Mechanical branch/worktree integration |
| `shipper` | `python3 "$HOME/.gemini/config/plugins/gearbox/scripts/gemini_worker.py" --kind ship --model-tier economy --worktree <wt> --prompt <pkt> --result <out> --cwd . --run-dir <run>` | Commit/push/PR publication after PASS |
| `researcher` / codebase inspection | `gearbox-inspector` subagent | Read-only (`commandExecutionPolicy: off`) |
| `autopilot` | `python3 "$HOME/.gemini/config/plugins/gearbox/scripts/autopilot.py" run <target> --runner agy [--low-token]` | Fresh `agy -p` process per issue with `merge_gate` |

## 4. MCP Capability Preflight & Windows Notes

- Configuration in `~/.gemini/config/mcp_config.json` or `.agents/mcp_config.json` is `configured-only`, never live proof.
- Before dispatching a worker with `--required-capability <name>`, record a live-observed capability proof JSON (`{"live_verified": true, "verified_capabilities": [...]}`) and pass `--capability-proof <path>` to `gemini_worker.py`. Without valid live proof, the worker exits with `CAPABILITY_BLOCKED`.
- On Windows hosts where `agy --sandbox` blocks local shell/Docker tests, pass `--no-sandbox` and `--mode accept-edits` (isolated git worktree and owned-path checks remain enforced).
