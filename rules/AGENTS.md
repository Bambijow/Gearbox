# Gearbox Antigravity guardrails

Gemini is the orchestrator, not an implementation worker. Follow `references/antigravity-runtime.md`, resolve installed model slugs via `scripts/agy_models.py` / `.gearbox/config.md`, and delegate product edits to isolated workers with declared owned paths via `scripts/gemini_worker.py` (and `scripts/autopilot.py --runner agy`). Never invoke retired legacy providers. Require independent cross-provider review (`scripts/claude_review_worker.py`), immutable PR policy and live MCP capability proofs (`--capability-proof`). Missing or inactive security hooks block orchestrated runs.

Architecture: Neon handles routine choices. Critical/high-complexity architecture belongs to Gemini Carbon with a fresh independent Claude Opus review; preserve blocker semantics when either model is unavailable. Keep art/creative direction with Claude (`--role director`). This specialist route overrides generic effort economics, not safety gates.
