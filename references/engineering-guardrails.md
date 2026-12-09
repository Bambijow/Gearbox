# Engineering guardrails (dependency rules, structure, fast builds, feature flags, o11y, formal validation)

AI-accelerated delivery stays fast and safe when the repository enforces invariants mechanically rather than relying on prose reminders. Apply these guardrails proportionally to risk and surface — never as blanket ceremony on trivial changes.

## 1. Detect what the repository already has

During `/setup` or `/plan`, run `scripts/repo_facts_cache.py --auto` and inspect `engineering_signals`:

- `dependency_rules` — boundary/layer enforcers (`dependency-cruiser`, `eslint-plugin-boundaries`, `import-linter`, `tach`, `ArchUnit`, `cargo-deny`, `depguard`).
- `structure_policing` — strict typecheckers, linters, dead-code detectors (`tsc --strict`, `eslint`, `biome`, `ruff`, `mypy`, `pyright`, `knip`, `clippy`, `golangci-lint`).
- `feature_flags` — flag/rollout SDKs (`LaunchDarkly`, `Unleash`, `Flagsmith`, `OpenFeature`, `PostHog`, `GrowthBook`, `Statsig`, `Flipt`).
- `o11y` — tracing, structured logging, metrics (`OpenTelemetry`, `pino`, `winston`, `structlog`, `tracing`, `Sentry`, `dd-trace`, Prometheus).
- `formal_validation` — strict boundary schemas and property/model checkers (`zod`, `valibot`, `pydantic`, `ajv`, `jsonschema`, `hypothesis`, `fast-check`, `proptest`, `z3`).
- `fast_build` — incremental/cached runners (`turbo`, `nx`, `vitest`, `pytest-xdist`, `cargo-nextest`, `tsc --composite`).

Use `scripts/verification_plan.py --from-facts <facts.json>` to seed deterministic `arch`, `structure`, `typecheck`, and `test` entries in `.gearbox/config.md` (`arch_commands`, `check_commands`, `verification_catalog`).

## 2. Enforced dependency rules & code structure policing

- Prefer one mechanical check (layer boundary rule, cycle check, strict lint/typecheck) over repeating the same architectural rule in `CLAUDE.md` or review comments.
- Run registered `arch_commands` and `structure` checks as part of normal deterministic verification whenever touched paths cross module/layer boundaries.
- When a repository has no dependency or structure enforcement and a boundary violation recurs across runs, `/retro` should propose installing one lightweight native rule rather than adding prompt text.

## 3. Fast builds & feedback-loop budgets

- Record real execution duration with `scripts/evidence.py add --duration-ms <ms>` for build, test, lint, and arch checks.
- Keep worker inner loops on targeted checks (`dev` profile, `scripts/test_impact.py`, incremental builds); reserve broad suites for integration/release gates.
- During `/retro`, run `scripts/evidence.py timings --file <run>/evidence.json` to surface recurring slow builds/checks (`slow_checks`) and route genuine bottlenecks to `/gearbox:optimize`.

## 4. Feature flags & reversible rollouts

Apply when a change has `risk=high|critical`, alters user-visible production behavior, changes a public API/protocol, or carries migration/rollout risk:

- State explicitly in `/shape` and `/plan` whether a feature flag or kill switch is required (or why a direct atomic rollout/revert is safer).
- When using a flag: reuse the repository's existing flag mechanism, default to the safe state, cover both on/off paths in focused tests, and record a concrete removal criterion so flags do not become permanent debt.

## 5. o11y tracing & runtime observability

Apply when adding or modifying backend entry points, async jobs, persistence writes, external integrations, or `high`/`critical` failure paths:

- Reuse the repository's existing observability stack (never introduce a parallel logger or telemetry SDK).
- Instrument new critical boundaries with structured logs, trace/span context (correlation/trace ID propagation where the stack supports it), and actionable error/outcome signals without leaking secrets (`references/secret-redaction.md`).

## 6. Formal validation at boundaries

Apply when implementing or changing trust boundaries, parsers, protocols, state machines, auth, billing, or `critical` invariants:

- Validate untrusted inputs and cross-boundary contracts with strict schemas/types at the seam rather than ad-hoc defensive checks scattered deep inside business logic.
- State explicit state-transition invariants and verify them with targeted property tests, bounded fuzzing, or independent guard mutation proofs via `/gearbox:test-harden`.
