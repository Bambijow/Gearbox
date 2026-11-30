#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path

try:
    from . import agy_models
except ImportError:
    import agy_models

ROOT=Path(__file__).resolve().parents[1]
REGISTRY=ROOT/"orchestration-registry.json"
AUTO_COMP={"refine":False,"surface":True,"redesign":True}

def _defaults()->dict:
    data=json.loads(REGISTRY.read_text(encoding="utf-8"))
    return data["routing_defaults"]["web_design"]

@dataclass
class Route:
    task_kind:str
    scope:str
    creative:bool
    director_engine:str
    director_model:str
    director_effort:str
    director_agent:str
    comp_generator_engine:str
    comp_generator_model:str
    comp_generator_effort:str
    comp_policy:str
    comp_enabled:bool
    comp_required:bool
    image_generation_available:bool
    image_generation_model:str
    image_edit_model:str
    comp_outputs:list[dict]
    blocked:bool
    blocker:str|None
    builder_engine:str
    builder_model:str
    builder_effort:str
    reviewer_engine:str
    reviewer_model:str
    reviewer_effort:str
    reviewer_agent:str
    interaction_gate_required:bool
    creative_gate_required:bool
    preferred_director_capabilities:list[str]
    preferred_builder_capabilities:list[str]
    preferred_reviewer_capabilities:list[str]
    inspo_available:bool
    visual_evidence_available:bool
    rationale:str

def _keys(values:list[str])->set[str]:
    return {str(v).strip().casefold() for v in values if str(v).strip()}

def route(
    scope:str,
    claude_capabilities:list[str],
    gemini_capabilities:list[str],
    *,
    comp_policy:str="auto",
    image_generation_available:bool=False,
    image_generation_model:str="configured-gemini-image-model",
    image_edit_model:str="configured-gemini-image-edit-model",
    creative:bool=False,
    policy:str="hybrid",
    token_profile:str="efficient",
)->Route:
    if scope not in AUTO_COMP:
        raise SystemExit(f"unknown web-design scope: {scope}")
    tp=agy_models.normalize_token_profile(token_profile)
    defaults=_defaults()
    director=dict(defaults["director"]); comp=defaults["comp_generator"]; builder=defaults["builder"]
    review_key="creative" if creative else scope
    reviewer=dict(defaults["reviewer"][review_key])
    claude=_keys(claude_capabilities); gemini=_keys(gemini_capabilities)
    browser_names={"browser","playwright","chrome","chromium"}
    visual_evidence=bool((claude|gemini)&browser_names)

    # Quota-aware Gemini-first overrides (Google AI Ultra + Claude Max):
    # - gemini-only: keep direction and review on Gemini Neon/Carbon.
    # - gemini-heavy: keep refine 100% on Gemini; on surface keep Opus direction
    #   but move rendered review to fresh Gemini Carbon; on redesign use Sonnet review;
    #   on creative-web keep Opus direction and Opus final review.
    if policy=="gemini-only":
        director={"engine":"gemini","model":"gemini-4-carbon-high" if (creative or scope=="redesign") else "gemini-4-neon-high","effort":"high"}
        reviewer={"engine":"gemini","model":"gemini-4-carbon-high" if (creative or scope=="redesign") else "gemini-4-neon-high","effort":"high","agent":reviewer["agent"]}
    elif policy=="gemini-heavy":
        if not creative and scope=="refine":
            director={"engine":"gemini","model":"gemini-4-neon-high","effort":"high"}
            reviewer={"engine":"gemini","model":"gemini-4-neon-high","effort":"high","agent":reviewer["agent"]}
        elif not creative and scope=="surface":
            reviewer={"engine":"gemini","model":"gemini-4-carbon-high","effort":"high","agent":reviewer["agent"]}
        elif not creative and scope=="redesign":
            reviewer={"engine":"claude","model":"sonnet","effort":"high","agent":reviewer["agent"]}

    if tp=="low" and not creative and scope in {"refine","surface"}:
        if policy in {"gemini-heavy","gemini-only"}:
            neon_model="gemini-4-neon-medium" if scope=="refine" else "gemini-4-neon-high"
            neon_effort="medium" if scope=="refine" else "high"
            director={"engine":"gemini","model":neon_model,"effort":neon_effort}
            reviewer={"engine":"gemini","model":neon_model,"effort":neon_effort,"agent":reviewer["agent"]}
        else:
            director={"engine":"claude","model":"sonnet","effort":"medium"}
            if scope=="refine":
                reviewer={"engine":"claude","model":"haiku","effort":"low","agent":reviewer["agent"]}
            else:
                reviewer={"engine":"claude","model":"sonnet","effort":"medium","agent":reviewer["agent"]}

    comp_required=comp_policy=="require"
    auto_comp=False if tp=="low" else (True if creative else AUTO_COMP[scope])
    if comp_policy=="skip":
        comp_enabled=False
    elif comp_required:
        comp_enabled=image_generation_available
    else:
        comp_enabled=bool(auto_comp and image_generation_available)

    blocked=bool(comp_required and not image_generation_available)
    blocker="WEB_COMP_BLOCKED: required image-generation path unavailable" if blocked else None
    effort_key="creative" if creative else scope
    if tp=="low":
        builder_effort="high" if creative else ("low" if scope=="refine" else "medium")
    else:
        builder_effort=builder["effort_by_scope"][effort_key]

    return Route(
        task_kind="creative-web" if creative else "web-design",
        scope=scope,creative=creative,
        director_engine=director["engine"],director_model=director["model"],director_effort=director["effort"],
        director_agent="creative-web-director" if creative else "web-design-director",
        comp_generator_engine=comp["engine"],comp_generator_model=comp["model"],comp_generator_effort=comp["effort_by_scope"][effort_key],
        comp_policy=comp_policy,comp_enabled=comp_enabled,comp_required=comp_required,
        image_generation_available=image_generation_available,image_generation_model=image_generation_model,image_edit_model=image_edit_model,
        comp_outputs=[{"kind":"desktop","size":"1536x1024"},{"kind":"mobile","size":"1024x1536"}],
        blocked=blocked,blocker=blocker,
        builder_engine=builder["engine"],builder_model=builder["model"],builder_effort=builder_effort,
        reviewer_engine=reviewer["engine"],reviewer_model=reviewer["model"],reviewer_effort=reviewer["effort"],reviewer_agent=reviewer["agent"],
        interaction_gate_required=True,creative_gate_required=creative,
        preferred_director_capabilities=["inspo"],preferred_builder_capabilities=["browser"],preferred_reviewer_capabilities=["browser"],
        inspo_available="inspo" in claude,visual_evidence_available=visual_evidence,
        rationale=(
            "low-token quota policy: disables automatic raster comps and scales refine/surface direction and review to conserve quota."
            if tp=="low" else
            "gemini-heavy quota policy: Gemini handles refine and surface reviews; Opus direction is reserved for substantial surface/redesign/creative-web contracts."
            if policy=="gemini-heavy" else
            "gemini-only quota policy: Gemini Neon/Carbon handles direction, build, and rendered review."
            if policy=="gemini-only" else
            "Opus owns visual/interaction direction; optional Gemini comp generation visualizes the approved system; Gemini builds; fresh Claude judges rendered evidence. Static model identities come from orchestration-registry.json."
        ),
    )

def self_test()->None:
    refine=route("refine",["inspo"],["browser"],image_generation_available=True)
    assert refine.director_model=="claude-opus-5-5" and refine.builder_model=="gemini-4-neon-medium"
    assert refine.reviewer_model=="sonnet" and not refine.comp_enabled
    refine_gh=route("refine",[],["browser"],policy="gemini-heavy")
    assert refine_gh.director_engine=="gemini" and refine_gh.reviewer_engine=="gemini"
    surface_gh=route("surface",[],["browser"],policy="gemini-heavy")
    assert surface_gh.director_engine=="claude" and surface_gh.reviewer_engine=="gemini" and surface_gh.reviewer_model=="gemini-4-carbon-high"
    surface=route("surface",[],["browser"],image_generation_available=True)
    assert surface.comp_enabled and surface.comp_generator_model=="gemini-4-neon-medium"
    creative=route("surface",["inspo"],["browser"],creative=True,image_generation_available=True)
    assert creative.task_kind=="creative-web" and creative.builder_effort=="high"
    assert creative.reviewer_model=="claude-opus-5-5" and creative.creative_gate_required
    required=route("surface",[],[],comp_policy="require",image_generation_available=False)
    assert required.blocked and required.blocker and "WEB_COMP_BLOCKED" in required.blocker
    # low-token checks
    low_surf_gh=route("surface",[],["browser"],image_generation_available=True,policy="gemini-heavy",token_profile="low")
    assert not low_surf_gh.comp_enabled and low_surf_gh.director_model=="gemini-4-neon-high" and low_surf_gh.reviewer_model=="gemini-4-neon-high"
    low_ref_hyb=route("refine",[],["browser"],policy="hybrid",token_profile="low-token")
    assert low_ref_hyb.director_model=="sonnet" and low_ref_hyb.reviewer_model=="haiku" and low_ref_hyb.builder_effort=="low"
    low_req=route("surface",[],[],comp_policy="require",image_generation_available=True,token_profile="low")
    assert low_req.comp_enabled
    print("PASS: web-design-router self-test")

def main()->int:
    ap=argparse.ArgumentParser(description="Deterministic routing for Gearbox web-design lanes.")
    ap.add_argument("--self-test",action="store_true")
    ap.add_argument("--scope",choices=sorted(AUTO_COMP),default="surface")
    ap.add_argument("--creative",action="store_true")
    ap.add_argument("--policy",choices=("hybrid","gemini-heavy","gemini-only"),default="hybrid")
    ap.add_argument("--token-profile",choices=("low","low-token","efficient","strict"),default="efficient")
    ap.add_argument("--claude-capability",action="append",default=[])
    ap.add_argument("--gemini-capability",action="append",default=[])
    ap.add_argument("--comp",choices=("auto","require","skip"),default="auto")
    ap.add_argument("--image-generation-available",action="store_true")
    ap.add_argument("--image-model",default="configured-gemini-image-model")
    ap.add_argument("--image-edit-model",default="configured-gemini-image-edit-model")
    ap.add_argument("--json",action="store_true")
    args=ap.parse_args()
    if args.self_test:
        self_test(); return 0
    result=route(
        args.scope,args.claude_capability,args.gemini_capability,
        comp_policy=args.comp,image_generation_available=args.image_generation_available,
        image_generation_model=args.image_model,image_edit_model=args.image_edit_model,creative=args.creative,
        policy=args.policy,token_profile=args.token_profile,
    )
    if args.json: print(json.dumps(asdict(result),indent=2,ensure_ascii=False))
    else: print(f"{result.task_kind}/{result.scope}: director={result.director_model} comp={'on' if result.comp_enabled else 'off'} builder={result.builder_model} reviewer={result.reviewer_model}")
    return 7 if result.blocked else 0

if __name__=="__main__":
    raise SystemExit(main())
