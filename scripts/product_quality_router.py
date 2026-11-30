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
TECH_QUALITY_KINDS={"a11y-audit","visual-regression","content-design","experience-perf","design-system"}
CREATIVE_QUALITY_KINDS={"art-direction","audio-design","level-design"}

@dataclass
class Route:
    task_kind:str
    owner_engine:str
    owner_model:str
    owner_effort:str
    executor_engine:str|None
    executor_model:str|None
    executor_effort:str|None
    reviewer_engine:str|None
    reviewer_model:str|None
    reviewer_effort:str|None
    rationale:str

def _routes()->dict:
    data=json.loads(REGISTRY.read_text(encoding="utf-8"))
    return data["routing_defaults"]["product_quality"]

GEMINI_HEAVY_OVERRIDES = {
    "a11y-audit": {
        "owner_engine": "gemini", "owner_model": "gemini-4-neon-high", "owner_effort": "high",
        "executor_engine": "gemini", "executor_model": "gemini-4-neon-medium", "executor_effort": "medium",
        "reviewer_engine": "gemini", "reviewer_model": "gemini-4-neon-high", "reviewer_effort": "high",
    },
    "visual-regression": {
        "owner_engine": "gemini", "owner_model": "gemini-4-carbon-high", "owner_effort": "high",
    },
    "content-design": {
        "owner_engine": "gemini", "owner_model": "gemini-4-neon-high", "owner_effort": "high",
        "executor_engine": "gemini", "executor_model": "gemini-4-neon-medium", "executor_effort": "medium",
    },
    "experience-perf": {
        "owner_engine": "gemini", "owner_model": "gemini-4-neon-high", "owner_effort": "high",
        "executor_engine": "gemini", "executor_model": "gemini-4-neon-high", "executor_effort": "high",
        "reviewer_engine": "gemini", "reviewer_model": "gemini-4-carbon-high", "reviewer_effort": "high",
    },
    "design-system": {
        "owner_engine": "gemini", "owner_model": "gemini-4-carbon-high", "owner_effort": "high",
        "executor_engine": "gemini", "executor_model": "gemini-4-neon-medium", "executor_effort": "medium",
        "reviewer_engine": "gemini", "reviewer_model": "gemini-4-neon-high", "reviewer_effort": "high",
    },
    # Creative direction keeps 1 Opus call for direction; Gemini handles execution + review.
    "art-direction": {
        "owner_engine": "claude", "owner_model": "claude-opus-5-5", "owner_effort": "high",
        "reviewer_engine": "gemini", "reviewer_model": "gemini-4-carbon-high", "reviewer_effort": "high",
    },
    "audio-design": {
        "owner_engine": "claude", "owner_model": "claude-opus-5-5", "owner_effort": "high",
        "executor_engine": "gemini", "executor_model": "gemini-4-neon-medium", "executor_effort": "high",
        "reviewer_engine": "gemini", "reviewer_model": "gemini-4-neon-high", "reviewer_effort": "high",
    },
    "level-design": {
        "owner_engine": "claude", "owner_model": "claude-opus-5-5", "owner_effort": "high",
        "executor_engine": "gemini", "executor_model": "gemini-4-neon-medium", "executor_effort": "high",
        "reviewer_engine": "gemini", "reviewer_model": "gemini-4-carbon-high", "reviewer_effort": "high",
    },
}


def route(task_kind:str, policy:str="hybrid", token_profile:str="efficient")->Route:
    routes=_routes()
    if task_kind not in routes:
        raise SystemExit(f"unknown product-quality task kind: {task_kind}")
    tp=agy_models.normalize_token_profile(token_profile)
    cfg=dict(routes[task_kind])
    if tp=="low":
        has_exec=bool(cfg.get("executor_engine"))
        if task_kind in TECH_QUALITY_KINDS:
            if policy in {"gemini-heavy","gemini-only"}:
                owner_engine,owner_model="gemini","gemini-4-neon-medium"
            else:
                owner_engine,owner_model="claude","sonnet"
            cfg={
                "owner_engine":owner_engine,
                "owner_model":owner_model,
                "owner_effort":"medium",
                "executor_engine":"gemini" if has_exec else None,
                "executor_model":"gemini-4-neon-medium" if has_exec else None,
                "executor_effort":"medium" if has_exec else None,
                "reviewer_engine":None,
                "reviewer_model":None,
                "reviewer_effort":None,
            }
        elif task_kind in CREATIVE_QUALITY_KINDS:
            owner_engine="gemini" if policy=="gemini-only" else "claude"
            owner_model="gemini-4-neon-high" if policy=="gemini-only" else "sonnet"
            cfg={
                "owner_engine":owner_engine,
                "owner_model":owner_model,
                "owner_effort":"high",
                "executor_engine":"gemini" if has_exec else None,
                "executor_model":"gemini-4-neon-medium" if has_exec else None,
                "executor_effort":"medium" if has_exec else None,
                "reviewer_engine":"gemini",
                "reviewer_model":"gemini-4-neon-medium",
                "reviewer_effort":"medium",
            }
    elif policy=="gemini-heavy" and task_kind in GEMINI_HEAVY_OVERRIDES:
        cfg=dict(GEMINI_HEAVY_OVERRIDES[task_kind])
    elif policy=="gemini-only":
        base=dict(GEMINI_HEAVY_OVERRIDES.get(task_kind, cfg))
        if base.get("owner_engine")=="claude":
            base["owner_engine"]="gemini"
            base["owner_model"]="gemini-4-carbon-high"
        if base.get("reviewer_engine")=="claude":
            base["reviewer_engine"]="gemini"
            base["reviewer_model"]="gemini-4-carbon-high"
        cfg=base
    rationale={
        "design-system":"Opus owns system semantics; Gemini applies bounded migrations; fresh Claude reviews drift resolution",
        "a11y-audit":"fresh Claude reviews runtime accessibility; Gemini may repair validated findings",
        "visual-regression":"fresh Claude adjudicates semantic before/after evidence rather than raw pixel distance",
        "content-design":"Claude owns language/state semantics; Gemini may apply bounded copy/resource edits",
        "experience-perf":"Gemini profiles and repairs the measured hot path; fresh Claude adjudicates evidence and trade-offs",
        "art-direction":"Opus owns cross-asset visual coherence; a fresh Claude reviewer checks drift",
        "audio-design":"Opus owns sonic direction; Gemini may execute bounded engine/middleware wiring",
        "level-design":"Opus owns spatial/gameplay direction; Gemini may execute blockout; fresh Opus reviews playtest evidence",
    }[task_kind]
    if tp=="low":
        rationale=f"low-token quota policy: {cfg['owner_engine']}/{cfg['owner_model']} owns {task_kind} without redundant review passes"
    elif policy in {"gemini-heavy", "gemini-only"}:
        rationale=f"{policy} quota policy: {cfg['owner_engine']}/{cfg['owner_model']} owns {task_kind}; Gemini executes and reviews technical gates to preserve Claude quota"
    return Route(
        task_kind=task_kind,
        owner_engine=cfg["owner_engine"],owner_model=cfg["owner_model"],owner_effort=cfg["owner_effort"],
        executor_engine=cfg.get("executor_engine"),executor_model=cfg.get("executor_model"),executor_effort=cfg.get("executor_effort"),
        reviewer_engine=cfg.get("reviewer_engine"),reviewer_model=cfg.get("reviewer_model"),reviewer_effort=cfg.get("reviewer_effort"),
        rationale=rationale,
    )

def self_test()->None:
    ds=route("design-system")
    assert ds.owner_model=="claude-opus-5-5" and ds.executor_model=="gemini-4-neon-medium"
    a11y=route("a11y-audit")
    assert a11y.owner_model=="sonnet" and a11y.owner_effort=="high"
    a11y_gh=route("a11y-audit", policy="gemini-heavy")
    assert a11y_gh.owner_engine=="gemini" and a11y_gh.reviewer_engine=="gemini"
    art_gh=route("art-direction", policy="gemini-heavy")
    assert art_gh.owner_engine=="claude" and art_gh.reviewer_engine=="gemini"
    perf=route("experience-perf")
    assert perf.owner_engine=="gemini" and perf.reviewer_model=="sonnet"
    level=route("level-design")
    assert level.owner_model=="claude-opus-5-5" and level.reviewer_model=="claude-opus-5-5"
    # low-token checks
    a11y_low=route("a11y-audit", policy="gemini-heavy", token_profile="low")
    assert a11y_low.owner_model=="gemini-4-neon-medium" and a11y_low.owner_effort=="medium" and a11y_low.reviewer_engine is None
    ds_low_hyb=route("design-system", policy="hybrid", token_profile="low-token")
    assert ds_low_hyb.owner_model=="sonnet" and ds_low_hyb.owner_effort=="medium" and ds_low_hyb.reviewer_engine is None
    art_low=route("art-direction", policy="gemini-heavy", token_profile="low")
    assert art_low.owner_model=="sonnet" and art_low.reviewer_model=="gemini-4-neon-medium"
    print("PASS: product-quality-router self-test")

def main()->int:
    ap=argparse.ArgumentParser(description="Deterministic specialist routing for Gearbox product/design quality lanes.")
    ap.add_argument("--self-test",action="store_true")
    ap.add_argument("--task-kind",choices=sorted(_routes()))
    ap.add_argument("--policy",choices=("hybrid","gemini-heavy","gemini-only"),default="hybrid")
    ap.add_argument("--token-profile",choices=("low","low-token","efficient","strict"),default="efficient")
    ap.add_argument("--json",action="store_true")
    args=ap.parse_args()
    if args.self_test:
        self_test(); return 0
    if not args.task_kind:
        ap.error("--task-kind is required")
    result=route(args.task_kind, policy=args.policy, token_profile=args.token_profile)
    if args.json:
        print(json.dumps(asdict(result),indent=2,ensure_ascii=False))
    else:
        print(f"{result.task_kind}: {result.owner_engine}/{result.owner_model} effort={result.owner_effort}")
    return 0

if __name__=="__main__":
    raise SystemExit(main())
