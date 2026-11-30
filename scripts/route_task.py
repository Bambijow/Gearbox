#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, is_dataclass
from pathlib import Path

try:
    from . import agy_models, game_asset_router, product_quality_router, web_design_router
except ImportError:
    import agy_models
    import game_asset_router
    import product_quality_router
    import web_design_router

ROOT=Path(__file__).resolve().parents[1]
REGISTRY_PATH=ROOT/"orchestration-registry.json"

def load_registry()->dict:
    data=json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    if data.get("schema_version")!=1:
        raise SystemExit("unsupported orchestration registry schema")
    return data


def _apply_config_models(payload: dict, cfg: dict) -> dict:
    g = cfg["gemini_models"]
    c = cfg["claude_models"]
    g_map = {
        "gemini-4-hydrogen-low": g["economy"],
        "gemini-4-neon-medium": g["standard"],
        "gemini-4-neon-high": g["deep"],
        "gemini-4-carbon-high": g["frontier"],
    }
    c_map = {
        "haiku": c["fast"],
        "sonnet": c["standard"],
        "claude-sonnet-5-5": c["standard"],
        "opus": c["deep"],
        "claude-opus-5-5": c["deep"],
    }
    out = dict(payload)
    for k, v in list(out.items()):
        if isinstance(v, str):
            if v in g_map:
                out[k] = g_map[v]
            elif v in c_map:
                out[k] = c_map[v]
    return out


def route_task(
    task_kind:str,
    claude_capabilities:list[str],
    gemini_capabilities:list[str],
    *,
    scope:str="surface",
    comp_policy:str="auto",
    image_generation_available:bool=False,
    image_model:str="configured-gemini-image-model",
    image_edit_model:str="configured-gemini-image-edit-model",
    policy:str="hybrid",
    cwd:Path|None=None,
    config_path:Path|None=None,
    token_profile:str="from-config",
):
    cfg = agy_models.resolve_config(cwd, config_path, token_profile=token_profile) if (cwd or config_path) else None
    if token_profile and token_profile != "from-config":
        effective_tp = agy_models.normalize_token_profile(token_profile)
    elif cfg:
        effective_tp = cfg["token_profile"]
    else:
        effective_tp = "efficient"
    effective_policy = (cfg["model_policy"] if cfg else "gemini-heavy") if policy == "from-config" else policy
    if effective_policy not in {"hybrid", "gemini-heavy", "gemini-only"}:
        effective_policy = "hybrid"
    effective_comp = cfg["web_comp_policy"] if (comp_policy == "auto" and cfg) else comp_policy

    registry=load_registry()
    entry=registry.get("task_routes",{}).get(task_kind)
    if not entry:
        raise SystemExit(f"no specialist route registered for task kind: {task_kind}")
    router=entry["router"]
    if router=="game_asset":
        result=game_asset_router.route(task_kind,claude_capabilities,gemini_capabilities)
    elif router=="web_design":
        result=web_design_router.route(
            scope,
            claude_capabilities,
            gemini_capabilities,
            comp_policy=effective_comp,
            image_generation_available=image_generation_available,
            image_generation_model=image_model,
            image_edit_model=image_edit_model,
            creative=bool(entry.get("creative",False)),
            policy=effective_policy,
            token_profile=effective_tp,
        )
    elif router=="product_quality":
        result=product_quality_router.route(task_kind, policy=effective_policy, token_profile=effective_tp)
    else:
        raise SystemExit(f"unknown router backend: {router}")
    payload=asdict(result) if is_dataclass(result) else dict(result)
    if cfg:
        payload=_apply_config_models(payload, cfg)
    return {
        "schema_version":1,
        "task_kind":task_kind,
        "router_backend":router,
        "policy":effective_policy,
        "token_profile":effective_tp,
        "route":payload,
    }

def self_test()->None:
    r=route_task("model-3d",["blender"],["blender"])
    assert r["router_backend"]=="game_asset" and r["route"]["model"]=="gemini-4-carbon-high"
    r=route_task("creative-web",["inspo"],["browser"],image_generation_available=True)
    assert r["router_backend"]=="web_design" and r["route"]["creative"] is True
    r=route_task("video-create",["fal-video"],[])
    assert r["route"]["mode"]=="image-first-fal-model-selection" and not r["route"]["blocked"]
    assert route_task("video-create",[],[])["route"]["blocked"]
    r=route_task("a11y-audit",[],[])
    assert r["router_backend"]=="product_quality" and r["route"]["owner_model"]=="sonnet"
    r_gh=route_task("a11y-audit",[],[],policy="gemini-heavy")
    assert r_gh["route"]["owner_engine"]=="gemini"
    r_low_web=route_task("web-design",["inspo"],["browser"],image_generation_available=True,policy="gemini-heavy",token_profile="low")
    assert r_low_web["token_profile"]=="low" and not r_low_web["route"]["comp_enabled"]
    r_low_a11y=route_task("a11y-audit",[],[],policy="gemini-heavy",token_profile="low-token")
    assert r_low_a11y["token_profile"]=="low" and r_low_a11y["route"]["owner_model"]=="gemini-4-neon-medium"
    print("PASS: unified route-task self-test")

def main()->int:
    ap=argparse.ArgumentParser(description="Unified specialist routing facade for Gearbox.")
    ap.add_argument("--self-test",action="store_true")
    ap.add_argument("--task-kind")
    ap.add_argument("--scope",choices=("refine","surface","redesign"),default="surface")
    ap.add_argument("--policy",choices=("hybrid","gemini-heavy","gemini-only","from-config"),default="hybrid")
    ap.add_argument("--token-profile",choices=("low","low-token","efficient","strict","from-config"),default="from-config")
    ap.add_argument("--claude-capability",action="append",default=[])
    ap.add_argument("--gemini-capability",action="append",default=[])
    ap.add_argument("--comp",choices=("auto","require","skip"),default="auto")
    ap.add_argument("--image-generation-available",action="store_true")
    ap.add_argument("--image-model",default="configured-gemini-image-model")
    ap.add_argument("--image-edit-model",default="configured-gemini-image-edit-model")
    ap.add_argument("--cwd",type=Path)
    ap.add_argument("--config",type=Path)
    args=ap.parse_args()
    if args.self_test:
        self_test(); return 0
    if not args.task_kind:
        ap.error("--task-kind is required")
    payload=route_task(
        args.task_kind,args.claude_capability,args.gemini_capability,
        scope=args.scope,
        comp_policy=args.comp,
        image_generation_available=args.image_generation_available,
        image_model=args.image_model,
        image_edit_model=args.image_edit_model,
        policy=args.policy,
        cwd=args.cwd,
        config_path=args.config,
        token_profile=args.token_profile,
    )
    print(json.dumps(payload,indent=2,ensure_ascii=False))
    blocked=bool(payload["route"].get("blocked",False))
    return 7 if blocked else 0

if __name__=="__main__":
    raise SystemExit(main())
