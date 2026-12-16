# Gearbox for Antigravity

Build the clean Antigravity distribution with:

```bash
python3 scripts/build_antigravity.py --output dist/gearbox-antigravity
python3 scripts/antigravity_validate.py --bundle dist/gearbox-antigravity
agy plugin validate dist/gearbox-antigravity
agy plugin install dist/gearbox-antigravity
```

The Antigravity Desktop App can also install `dist/gearbox-antigravity` via **Customizations > Installed** or `.agents/plugins/`. Never install the raw multi-provider repository root directly, because it includes Claude-only `agents/*.md` files.

## Model discovery & Neon orchestrator

`gearbox-orchestrator.md` defaults to `model: inherit` so it follows your selected Gemini Neon model in Antigravity Desktop (pass `--orchestrator-model <slug>` to pin explicitly). Run `python3 scripts/agy_models.py discover` during `/gearbox:setup` to resolve the exact installed slugs for Hydrogen (`economy`), Neon (`standard` / `deep`), and Carbon (`frontier`) and persist them in `.gearbox/config.md`.

## Runtime & Guardrails

- **Control-plane hook**: verify `/hooks` shows `gearbox-control-plane` enabled before running orchestrated skills. `antigravity_guard.py` allows orchestration writes inside `.gearbox/runs/`, `specs_dir`, and `plans_dir`, read-only `git`/`gh`/`agy models`, and approved Gearbox scripts, while blocking direct product edits by the orchestrator. For verified allowlisted Python scripts resolved inside the installed Gearbox plugin directory as well as safe `gh`, read-only `git`, and `agy models` commands (without shell chaining or writable-dir spoofing), `PreToolUse` returns `auto_approve` so Antigravity does not prompt on every call (user `Deny`/`Ask` rules still take precedence; opt out via `auto_approve_plugin_scripts: false` in `.gearbox/config.md` or `GEARBOX_AUTO_APPROVE_SCRIPTS=0`).
- **Role execution**: see `references/antigravity-runtime.md` for the exact mapping of implementation, verification, simplification, integration, shipping (`scripts/gemini_worker.py`), cross-provider review & creative direction (`scripts/claude_review_worker.py`), and `scripts/autopilot.py --runner agy`.
- **Policy**: `gemini-heavy` is the default on Antigravity (ideal for Google AI Ultra + Claude Max): Gemini handles orchestration, implementation, verification, simplification, integration, shipping, routine reviews, ordinary architecture, `refine` UI, and technical quality audits; Claude is reserved for high-risk/security reviews, critical architecture adversarial challenge, and major creative direction. Set `model_policy: hybrid` for opposite-provider review on every task, or `gemini-only` when `claude` CLI is absent on ordinary tasks (critical architecture still blocks without Claude Opus).
- **Low-Token Mode (`token_profile: low`)**: for lower-quota subscriptions (e.g. Google AI Pro / Claude Pro), initialize with `/gearbox:setup --low-token` or `python3 scripts/agy_models.py init-config --cwd . --low-token --write` (or pass `--low-token` / `--token-profile low` per run). Scales routine implementation/reviews to Hydrogen/Haiku, caps context packets at 6 KiB, skips automatic raster web comps, and tightens cycle/dispatch budgets while keeping Carbon + Claude Opus mandatory on critical architecture.
- **Autonomous Goal Loop (`/gearbox:goalbox`)**: `/goal`-style uninterrupted execution powered by Gearbox (`references/goalbox-loop.md`). Runs in `--goal-mode` (auto-approved plans, no `SPEC_BLOCKED` pauses, unlimited cycles/dispatches), spawns any configured Gearbox workers/specialists/reviewers per `.gearbox/config.md`, and stops only on verified `PASS` or provider `QUOTA_EXHAUSTED` (resumable via `/gearbox:resume`).
- **Plain-Language Communication (`communication_style: plain`)**: enabled by default (`references/plain-language.md`). Keeps questions, plan summaries, progress updates, and recaps accessible and free of unexplained technical jargon, avoids pure plumbing questions, and always highlights a recommended default. Set `communication_style: technical` (or `/gearbox:setup --communication-style technical`) for full engineering jargon in chat.
- **MCP capabilities**: configuration snapshots in `capabilities.py inventory` are `configured-only`; MCP-dependent workers require a live capability proof file (`--capability-proof`) or return `CAPABILITY_BLOCKED`.
- **3D assets**: require live Blender/Godot access on Gemini Carbon and independent Carbon `review-3d`.


