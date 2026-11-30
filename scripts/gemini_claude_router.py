#!/usr/bin/env python3
"""Explicit Gemini/Claude routing; no legacy provider fallback."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

try:
    from . import agy_models, route_task
except ImportError:
    import agy_models
    import route_task

MODELS = dict(agy_models.DEFAULT_GEMINI_MODELS)
CLAUDE_MODELS = {
    "fast": "haiku",
    "standard": "claude-sonnet-5-5",
    "deep": "claude-opus-5-5",
}
CRITICAL = {"security", "auth", "concurrency", "persistence", "migration"}
CREATIVE = {"art-direction", "creative-direction"}
ARCHITECTURE = {"architecture", "domain-modeling", "architecture-decision", "architecture-review"}
THREE_D = {"model-3d", "review-3d", "motion-3d"}
ECONOMY_KINDS = {"docs", "changelog", "metadata", "formatting", "simple-test"}


def _apply_configured_models(payload: dict, gemini_models: dict, claude_models: dict) -> dict:
    """Replace candidate default slugs with repository-configured slugs."""
    g_map = {
        "gemini-4-hydrogen-low": gemini_models["economy"],
        "gemini-4-neon-medium": gemini_models["standard"],
        "gemini-4-neon-high": gemini_models["deep"],
        "gemini-4-carbon-high": gemini_models["frontier"],
    }
    c_map = {
        "haiku": claude_models["fast"],
        "sonnet": claude_models["standard"],
        "claude-sonnet-5-5": claude_models["standard"],
        "opus": claude_models["deep"],
        "claude-opus-5-5": claude_models["deep"],
    }
    out = dict(payload)
    for k, v in list(out.items()):
        if isinstance(v, str):
            if v in g_map:
                out[k] = g_map[v]
            elif v in c_map:
                out[k] = c_map[v]
    return out


def route(
    kind,
    risk="medium",
    complexity="medium",
    gemini=True,
    claude=True,
    capabilities=(),
    models=None,
    *,
    policy="hybrid",
    scope="surface",
    claude_models=None,
    claude_capabilities=(),
    cwd: Path | None = None,
    config_path: Path | None = None,
    token_profile="from-config",
):
    cfg = agy_models.resolve_config(cwd, config_path, token_profile=token_profile) if (cwd or config_path) else None
    if token_profile and token_profile != "from-config":
        effective_tp = agy_models.normalize_token_profile(token_profile)
    elif cfg:
        effective_tp = cfg["token_profile"]
    else:
        effective_tp = "efficient"

    resolved_gemini = {**MODELS, **(cfg["gemini_models"] if cfg else {}), **(models or {})}
    resolved_claude = {**CLAUDE_MODELS, **(cfg["claude_models"] if cfg else {}), **(claude_models or {})}
    effective_policy = policy if policy != "from-config" else (cfg["model_policy"] if cfg else "gemini-heavy")

    # Specialist routes registered in orchestration-registry.json (excluding kinds
    # directly handled below such as art-direction and 3D).
    registry = route_task.load_registry()
    if kind in registry.get("task_routes", {}) and kind not in (CREATIVE | THREE_D):
        comp_pol = cfg["web_comp_policy"] if cfg else ("skip" if effective_tp == "low" else "auto")
        spec = route_task.route_task(
            kind,
            list(claude_capabilities),
            list(capabilities),
            scope=scope,
            comp_policy=comp_pol,
            policy=effective_policy if effective_policy in {"hybrid", "gemini-heavy", "gemini-only"} else "hybrid",
            token_profile=effective_tp,
        )
        r = _apply_configured_models(spec["route"], resolved_gemini, resolved_claude)
        backend = spec["router_backend"]
        if backend == "web_design":
            provider, model = r["builder_engine"], r["builder_model"]
            reviewer, review_model = r["reviewer_engine"], r["reviewer_model"]
            director = {"provider": r["director_engine"], "model": r["director_model"], "effort": r["director_effort"]}
            needs_claude = (director["provider"] == "claude") or (reviewer == "claude")
            unavailable = (not gemini) or (needs_claude and not claude)
            blocked = unavailable or bool(r.get("blocked"))
            return {
                "task_kind": kind, "provider": provider, "model": model,
                "director": director,
                "review_provider": reviewer, "review_model": review_model,
                "independent_review": True,
                "specialist_backend": backend, "specialist_route": r,
                "token_profile": effective_tp,
                "status": "BLOCKED" if blocked else "READY",
                "blocker": r.get("blocker") or ("provider/reviewer missing" if unavailable else None),
                "policy": f"{effective_policy}: specialist lane ({backend}); no legacy provider",
            }
        if backend == "product_quality":
            provider = r.get("executor_engine") or r["owner_engine"]
            model = r.get("executor_model") or r["owner_model"]
            if effective_tp == "low":
                reviewer = r.get("reviewer_engine")
                review_model = r.get("reviewer_model")
                independent_review = bool(reviewer)
            else:
                reviewer = r.get("reviewer_engine") or r["owner_engine"]
                review_model = r.get("reviewer_model") or r["owner_model"]
                independent_review = True
            needs_claude = "claude" in {provider, reviewer, r["owner_engine"]}
            needs_gemini = "gemini" in {provider, reviewer, r["owner_engine"]}
            unavailable = (needs_gemini and not gemini) or (needs_claude and not claude)
            return {
                "task_kind": kind, "provider": provider, "model": model,
                "owner": {"provider": r["owner_engine"], "model": r["owner_model"], "effort": r["owner_effort"]},
                "review_provider": reviewer, "review_model": review_model,
                "independent_review": independent_review,
                "specialist_backend": backend, "specialist_route": r,
                "token_profile": effective_tp,
                "status": "BLOCKED" if unavailable else "READY",
                "blocker": "provider/reviewer missing" if unavailable else None,
                "policy": f"{effective_policy}: specialist lane ({backend}); no legacy provider",
            }
        # game_asset (asset-image, pixel-art, motion-design, video-create)
        provider, model = r["engine"], r["model"]
        delegate_provider = r.get("delegate_engine")
        if effective_policy in {"gemini-heavy", "gemini-only"} and provider == "gemini":
            reviewer = r.get("review_engine") or "gemini"
        else:
            reviewer = r.get("review_engine") or ("claude" if provider == "gemini" else "gemini")
        review_model = r.get("review_model") or (
            resolved_claude["standard"] if reviewer == "claude" else resolved_gemini["deep"]
        )
        needs_gemini = "gemini" in {provider, delegate_provider, reviewer}
        needs_claude = "claude" in {provider, delegate_provider, reviewer}
        unavailable = (needs_gemini and not gemini) or (needs_claude and not claude)
        blocked = unavailable or bool(r.get("blocked"))
        return {
            "task_kind": kind, "provider": provider, "model": model,
            "review_provider": reviewer, "review_model": review_model,
            "independent_review": bool(reviewer),
            "specialist_backend": backend, "specialist_route": r,
            "token_profile": effective_tp,
            "status": "BLOCKED" if blocked else "READY",
            "blocker": r.get("blocker") or ("provider/reviewer missing" if unavailable else None),
            "policy": f"{effective_policy}: specialist lane ({backend}); no legacy provider",
        }

    is_critical_arch = kind in ARCHITECTURE and (risk == "critical" or complexity == "high")
    is_high_risk_work = risk in {"high", "critical"} or complexity == "high" or kind in CRITICAL
    requires3d = kind in THREE_D

    if effective_tp == "low":
        if is_critical_arch:
            # Critical/high-complexity architecture NEVER downgrades even in low-token mode.
            provider = "gemini"
            model = resolved_gemini["frontier"]
            reviewer = "claude"
            review_model = resolved_claude["deep"]
        elif requires3d:
            provider = "gemini"
            model = resolved_gemini["frontier"]
            reviewer = "gemini"
            review_model = model
        elif kind in CREATIVE:
            provider = "claude"
            model = resolved_claude["standard"]
            reviewer = "gemini"
            review_model = resolved_gemini["standard"]
        elif (
            risk == "low"
            and complexity in {"low", "medium"}
            and kind not in (CRITICAL | ARCHITECTURE | CREATIVE | THREE_D)
        ) or (kind in ECONOMY_KINDS and risk == "low"):
            provider = "gemini"
            model = resolved_gemini["economy"]
            if kind in ECONOMY_KINDS or effective_policy in {"gemini-heavy", "gemini-only"}:
                reviewer = None
                review_model = None
            else:
                reviewer = "claude"
                review_model = resolved_claude["fast"]
        elif kind in ARCHITECTURE:
            provider = "gemini"
            model = resolved_gemini["standard"]
            reviewer = "gemini" if effective_policy in {"gemini-heavy", "gemini-only"} else "claude"
            review_model = resolved_gemini["deep"] if reviewer == "gemini" else resolved_claude["standard"]
        elif is_high_risk_work:
            provider = "gemini"
            reviewer = "gemini" if effective_policy == "gemini-only" else "claude"
            if risk == "critical":
                model = resolved_gemini["deep"]
                review_model = resolved_gemini["frontier"] if reviewer == "gemini" else resolved_claude["deep"]
            else:
                model = resolved_gemini["deep"] if complexity == "high" else resolved_gemini["standard"]
                review_model = resolved_gemini["deep"] if reviewer == "gemini" else resolved_claude["standard"]
        else:
            provider = "gemini"
            model = resolved_gemini["standard"]
            reviewer = "gemini" if effective_policy in {"gemini-heavy", "gemini-only"} else "claude"
            review_model = resolved_gemini["economy"] if reviewer == "gemini" else resolved_claude["fast"]
    else:
        if kind in CREATIVE:
            provider, model, reviewer = "claude", resolved_claude["deep"], "gemini"
        elif kind in ARCHITECTURE:
            # Ordinary, reversible design stays on Neon. Under gemini-heavy/gemini-only,
            # ordinary architecture is reviewed by fresh Gemini Carbon (saving Claude Max).
            # Critical/high-complexity design ALWAYS uses Carbon + independent Opus review.
            provider = "gemini"
            model = resolved_gemini["frontier"] if is_critical_arch else resolved_gemini["standard"]
            if is_critical_arch:
                reviewer = "claude"
            elif effective_policy in {"gemini-heavy", "gemini-only"}:
                reviewer = "gemini"
            else:
                reviewer = "claude"
        elif requires3d:
            provider, model, reviewer = "gemini", resolved_gemini["frontier"], "gemini"
        elif kind in ECONOMY_KINDS and risk == "low":
            provider, model, reviewer = "gemini", resolved_gemini["economy"], None
        elif is_high_risk_work:
            provider = "gemini"
            model = resolved_gemini["deep"]
            # Under gemini-heavy, high-risk/security/persistence/migration still gets
            # independent Claude review (where Claude Max adds maximum leverage).
            reviewer = "gemini" if effective_policy == "gemini-only" else "claude"
        else:
            provider = "gemini"
            model = resolved_gemini["standard"]
            # Under gemini-heavy (Google AI Ultra + Claude Max), ordinary low/medium tasks
            # are reviewed by a fresh Gemini Neon High worker instead of burning Claude quota.
            reviewer = "gemini" if effective_policy in {"gemini-heavy", "gemini-only"} else "claude"

        if reviewer == "gemini" and requires3d:
            review_model = model
        elif reviewer == "gemini" and kind in ARCHITECTURE:
            review_model = resolved_gemini["frontier"]
        elif reviewer == "gemini":
            review_model = resolved_gemini["deep"]
        elif reviewer == "claude":
            review_model = resolved_claude["deep"] if (is_critical_arch or risk == "critical") else resolved_claude["standard"]
        else:
            review_model = None

    blocked3d = requires3d and not ({"blender", "godot"} & set(capabilities))
    unavailable = not (gemini if provider == "gemini" else claude)
    unavailable_review = (reviewer == "gemini" and not gemini) or (reviewer == "claude" and not claude)
    blocked = unavailable or unavailable_review or blocked3d

    return {
        "task_kind": kind,
        "provider": provider,
        "model": model,
        "review_provider": reviewer,
        "review_model": review_model,
        "independent_review": bool(reviewer),
        "token_profile": effective_tp,
        "status": "BLOCKED" if blocked else "READY",
        "blocker": (
            "provider/reviewer missing" if unavailable or unavailable_review
            else "Gemini Blender/Godot capability required" if blocked3d
            else None
        ),
        "policy": (
            "gemini-heavy: Gemini Ultra handles routine dev/reviews/ordinary architecture; Claude Max reserved for high-risk/critical reviews and major creative direction"
            if effective_policy == "gemini-heavy"
            else "No legacy provider and no silent provider fallback"
        ),
    }


def self_test():
    assert route("feature")["model"] == MODELS["standard"]
    assert route("docs", risk="low")["model"] == MODELS["economy"]
    assert route("architecture")["provider"] == "gemini"
    assert route("architecture")["model"] == MODELS["standard"]
    critical = route("architecture", risk="critical")
    assert critical["provider"] == "gemini" and critical["model"] == MODELS["frontier"]
    assert critical["review_provider"] == "claude" and critical["review_model"] == "claude-opus-5-5"
    assert critical["independent_review"] is True
    assert route("domain-modeling", complexity="high")["model"] == MODELS["frontier"]
    assert route("architecture", complexity="high", claude=False)["status"] == "BLOCKED"
    # gemini-heavy (Google AI Ultra + Claude Max): 0 Claude on routine features, ordinary arch, and refine UI
    gh_feat = route("feature", claude=False, policy="gemini-heavy")
    assert gh_feat["status"] == "READY" and gh_feat["review_provider"] == "gemini" and gh_feat["review_model"] == MODELS["deep"]
    gh_arch = route("architecture", risk="medium", complexity="medium", claude=False, policy="gemini-heavy")
    assert gh_arch["status"] == "READY" and gh_arch["review_provider"] == "gemini" and gh_arch["review_model"] == MODELS["frontier"]
    gh_sec = route("security", risk="high", policy="gemini-heavy")
    assert gh_sec["review_provider"] == "claude" and gh_sec["review_model"] == CLAUDE_MODELS["standard"]
    gh_crit = route("architecture", risk="critical", claude=False, policy="gemini-heavy")
    assert gh_crit["status"] == "BLOCKED"
    gh_refine = route("web-design", scope="refine", claude=False, policy="gemini-heavy", capabilities=["browser"])
    assert gh_refine["status"] == "READY" and gh_refine["director"]["provider"] == "gemini" and gh_refine["review_provider"] == "gemini"
    # Explicit gemini-only works for ordinary dev without Claude, but still blocks critical architecture!
    gem_only = route("feature", claude=False, policy="gemini-only")
    assert gem_only["status"] == "READY" and gem_only["review_provider"] == "gemini"
    assert route("architecture", risk="critical", claude=False, policy="gemini-only")["status"] == "BLOCKED"
    assert route("art-direction")["provider"] == "claude"
    assert route("architecture", models={"frontier": "my-carbon-id"}, risk="critical")["model"] == "my-carbon-id"
    assert route("feature", claude=False)["status"] == "BLOCKED"
    assert route("model-3d")["status"] == "BLOCKED"
    assert route("model-3d", capabilities=["blender"])["model"] == MODELS["frontier"]
    assert route("model-3d", capabilities=["godot"])["review_provider"] == "gemini"
    web = route("web-design", capabilities=["browser"], claude_capabilities=["inspo"])
    assert web["status"] == "READY" and web["provider"] == "gemini" and web["director"]["provider"] == "claude"

    # Low-token mode checks
    low_feat_gh = route("feature", risk="low", complexity="medium", claude=False, policy="gemini-heavy", token_profile="low")
    assert low_feat_gh["token_profile"] == "low"
    assert low_feat_gh["model"] == MODELS["economy"] and low_feat_gh["independent_review"] is False
    low_feat_hyb_low = route("feature", risk="low", complexity="medium", policy="hybrid", token_profile="low")
    assert low_feat_hyb_low["model"] == MODELS["economy"]
    assert low_feat_hyb_low["review_provider"] == "claude" and low_feat_hyb_low["review_model"] == "haiku"
    assert low_feat_hyb_low["independent_review"] is True
    assert route("feature", risk="low", complexity="medium", claude=False, policy="hybrid", token_profile="low")["status"] == "BLOCKED"
    low_feat_med = route("feature", risk="medium", complexity="medium", policy="gemini-heavy", token_profile="low")
    assert low_feat_med["model"] == MODELS["standard"] and low_feat_med["review_model"] == MODELS["economy"]
    low_feat_hyb = route("feature", risk="medium", complexity="medium", policy="hybrid", token_profile="low")
    assert low_feat_hyb["review_provider"] == "claude" and low_feat_hyb["review_model"] == "haiku"
    low_a11y = route("a11y-audit", claude=False, policy="gemini-heavy", token_profile="low")
    assert low_a11y["review_provider"] is None and low_a11y["independent_review"] is False
    low_art = route("art-direction", token_profile="low")
    assert low_art["provider"] == "claude" and low_art["model"] == CLAUDE_MODELS["standard"]
    assert low_art["review_provider"] == "gemini" and low_art["review_model"] == MODELS["standard"]
    low_crit_arch = route("architecture", risk="critical", token_profile="low")
    assert low_crit_arch["model"] == MODELS["frontier"] and low_crit_arch["review_model"] == "claude-opus-5-5"
    assert route("architecture", risk="critical", claude=False, token_profile="low")["status"] == "BLOCKED"
    print("PASS: Gemini/Claude router self-test")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task-kind", default="feature")
    ap.add_argument("--risk", choices=["low", "medium", "high", "critical"], default="medium")
    ap.add_argument("--complexity", choices=["low", "medium", "high"], default="medium")
    ap.add_argument("--scope", choices=["refine", "surface", "redesign"], default="surface")
    ap.add_argument("--policy", choices=["hybrid", "gemini-heavy", "claude-heavy", "gemini-only", "from-config"], default="hybrid")
    ap.add_argument("--token-profile", choices=["low", "low-token", "efficient", "strict", "from-config"], default="from-config")
    ap.add_argument("--low-token", action="store_true")
    ap.add_argument("--no-gemini", action="store_true")
    ap.add_argument("--no-claude", action="store_true")
    ap.add_argument("--gemini-capability", action="append", default=[])
    ap.add_argument("--claude-capability", action="append", default=[])
    ap.add_argument("--cwd", type=Path)
    ap.add_argument("--config", type=Path)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        self_test()
        return
    result = route(
        a.task_kind,
        a.risk,
        a.complexity,
        not a.no_gemini,
        not a.no_claude,
        capabilities=a.gemini_capability,
        policy=a.policy,
        scope=a.scope,
        claude_capabilities=a.claude_capability,
        cwd=a.cwd,
        config_path=a.config,
        token_profile="low" if a.low_token else a.token_profile,
    )
    print(json.dumps(result, indent=2))
    if result["status"] != "READY":
        raise SystemExit(7)


if __name__ == "__main__":
    main()
