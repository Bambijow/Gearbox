#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path

try:
    from . import agy_models
except ImportError:
    import agy_models

ROOT=Path(__file__).resolve().parents[1]
REGISTRY=ROOT/"orchestration-registry.json"
RISK_RANK={"low":0,"medium":1,"high":2,"critical":3}

def load_registry()->dict:
    return json.loads(REGISTRY.read_text(encoding="utf-8"))

def compile_review_plan(
    quality_plan:dict,
    risk:str,
    task_kind:str|None,
    *,
    policy:str="hybrid",
    cwd:Path|None=None,
    config_path:Path|None=None,
    token_profile:str="from-config",
)->dict:
    reg=load_registry()
    fusion=reg.get("review_fusion",{})
    cfg_models = agy_models.resolve_config(cwd, config_path, token_profile=token_profile) if (cwd or config_path) else None
    if token_profile and token_profile != "from-config":
        effective_tp = agy_models.normalize_token_profile(token_profile)
    elif cfg_models:
        effective_tp = cfg_models["token_profile"]
    else:
        effective_tp = "efficient"
    effective_policy = (cfg_models["model_policy"] if cfg_models else "gemini-heavy") if policy == "from-config" else policy
    required=[g for g in quality_plan.get("gates",[]) if g.get("status")=="REQUIRED"]
    by_name={g["gate"]:g for g in required}
    remaining=set(by_name)
    packs=[]
    allowed=(
        fusion.get("enabled",False)
        and risk in RISK_RANK
        and RISK_RANK[risk] <= RISK_RANK.get(fusion.get("max_risk","medium"),1)
        and quality_plan.get("quality_profile") in fusion.get("allowed_profiles",[])
        and task_kind not in set(fusion.get("excluded_task_kinds",[]))
    )
    if allowed:
        for cfg in fusion.get("packs",[]):
            members=[g for g in cfg.get("gates",[]) if g in remaining]
            group=cfg.get("require_shared_probe_group")
            if group:
                members=[g for g in members if by_name[g].get("probe_group")==group]
            min_members=int(cfg.get("min_members",2))
            max_members=int(cfg.get("max_members",len(members) or 1))
            members=members[:max_members]
            if len(members)>=min_members:
                provider = cfg["provider"]
                model = cfg["model"]
                effort = cfg["effort"]
                if effective_tp == "low":
                    if effective_policy in {"gemini-heavy", "gemini-only"}:
                        provider = "gemini"
                        model = cfg_models["gemini_models"]["standard"] if cfg_models else agy_models.DEFAULT_GEMINI_MODELS["standard"]
                        effort = "medium"
                    else:
                        provider = "claude"
                        if risk == "low":
                            model = cfg_models["claude_models"]["fast"] if cfg_models else "haiku"
                            effort = "low"
                        else:
                            model = cfg_models["claude_models"]["standard"] if cfg_models else "sonnet"
                            effort = "medium"
                elif effective_policy in {"gemini-heavy", "gemini-only"}:
                    provider = "gemini"
                    model = (cfg_models["gemini_models"]["deep"] if cfg_models else agy_models.DEFAULT_GEMINI_MODELS["deep"])
                packs.append({
                    "kind":"fused-gates",
                    "id":cfg["id"],
                    "gates":members,
                    "provider":provider,
                    "model":model,
                    "effort":effort,
                    "agent":cfg["agent"],
                    "shared_probe_group":group,
                    "independent_judgment":False,
                    "output_contract":"separate normalized gate envelopes per gate",
                })
                remaining.difference_update(members)

    for gate in sorted(remaining):
        g=by_name[gate]
        packs.append({
            "kind":"single-gate",
            "id":gate.lower(),
            "gates":[gate],
            "skill":g.get("skill"),
            "shared_probe_group":g.get("probe_group"),
            "independent_judgment":True,
        })
    return {
        "schema_version":1,
        "quality_plan_id":quality_plan.get("quality_plan_id"),
        "risk":risk,
        "task_kind":task_kind,
        "policy":effective_policy,
        "token_profile":effective_tp,
        "fusion_allowed":allowed,
        "dispatches":packs,
        "required_gate_count":len(required),
        "dispatch_count":len(packs),
        "dispatches_saved":max(0,len(required)-len(packs)),
    }

def self_test():
    qp={
      "quality_plan_id":"x","quality_profile":"standard",
      "gates":[
        {"gate":"SLOP_GATE","status":"REQUIRED","probe_group":"experience","skill":"web-design"},
        {"gate":"INTERACTION_GATE","status":"REQUIRED","probe_group":"experience","skill":"web-design"},
        {"gate":"A11Y_GATE","status":"REQUIRED","probe_group":"experience","skill":"a11y-audit"},
        {"gate":"PERF_GATE","status":"REQUIRED","probe_group":"experience","skill":"experience-perf"},
      ]
    }
    p=compile_review_plan(qp,"medium","web-design")
    fused=[x for x in p["dispatches"] if x["kind"]=="fused-gates"]
    assert len(fused)==1 and set(fused[0]["gates"])=={"SLOP_GATE","INTERACTION_GATE","A11Y_GATE"}
    assert fused[0]["provider"]=="claude"
    assert any(x["gates"]==["PERF_GATE"] for x in p["dispatches"])
    assert p["dispatches_saved"]==2
    p_gh=compile_review_plan(qp,"medium","web-design",policy="gemini-heavy")
    fused_gh=[x for x in p_gh["dispatches"] if x["kind"]=="fused-gates"]
    assert len(fused_gh)==1 and fused_gh[0]["provider"]=="gemini"
    p_low_gh=compile_review_plan({**qp,"quality_profile":"dev"},"low","web-design",policy="gemini-heavy",token_profile="low")
    fused_low_gh=[x for x in p_low_gh["dispatches"] if x["kind"]=="fused-gates"]
    assert p_low_gh["token_profile"]=="low" and fused_low_gh[0]["model"]=="gemini-4-neon-medium" and fused_low_gh[0]["effort"]=="medium"
    p_low_hyb=compile_review_plan({**qp,"quality_profile":"dev"},"low","web-design",policy="hybrid",token_profile="low-token")
    fused_low_hyb=[x for x in p_low_hyb["dispatches"] if x["kind"]=="fused-gates"]
    assert fused_low_hyb[0]["provider"]=="claude" and fused_low_hyb[0]["model"]=="haiku" and fused_low_hyb[0]["effort"]=="low"
    p2=compile_review_plan(qp,"high","web-design")
    assert all(x["kind"]=="single-gate" for x in p2["dispatches"])
    p3=compile_review_plan(qp,"low","creative-web")
    assert all(x["kind"]=="single-gate" for x in p3["dispatches"])
    print("PASS: review-plan self-test")

def main():
    ap=argparse.ArgumentParser(description="Compile controlled Gearbox quality-review fusion without collapsing gate semantics.")
    ap.add_argument("--self-test",action="store_true")
    ap.add_argument("--quality-plan")
    ap.add_argument("--risk",choices=sorted(RISK_RANK),default="medium")
    ap.add_argument("--task-kind")
    ap.add_argument("--policy",choices=("hybrid","gemini-heavy","gemini-only","from-config"),default="hybrid")
    ap.add_argument("--token-profile",choices=("low","low-token","efficient","strict","from-config"),default="from-config")
    ap.add_argument("--cwd",type=Path)
    ap.add_argument("--config",type=Path)
    ap.add_argument("--output")
    args=ap.parse_args()
    if args.self_test:self_test();return 0
    if not args.quality_plan:ap.error("--quality-plan is required")
    qp=json.loads(Path(args.quality_plan).read_text(encoding="utf-8"))
    result=compile_review_plan(qp,args.risk,args.task_kind,policy=args.policy,cwd=args.cwd,config_path=args.config,token_profile=args.token_profile);text=json.dumps(result,indent=2)+"\n"
    if args.output:Path(args.output).write_text(text,encoding="utf-8")
    print(text,end="");return 0

if __name__=="__main__":
    raise SystemExit(main())
