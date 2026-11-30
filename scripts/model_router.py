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

CHEAP_KINDS = {
    "docs", "changelog", "formatting", "metadata", "fixtures",
    "generated-mappings", "generated", "rename", "wiring", "simple-test",
}
NORMAL_KINDS = {"feature", "bugfix", "test", "ui", "api", "implementation"}
DEEP_KINDS = {
    "debug", "review", "research", "simplify", "migration", "auth",
    "security", "concurrency", "persistence", "architecture",
}
FRONTIER_ELIGIBLE_KINDS = {
    "debug", "migration", "auth", "security", "concurrency",
    "persistence", "architecture", "review",
}

BASE = {**{k: 0 for k in CHEAP_KINDS}, **{k: 2 for k in NORMAL_KINDS}, **{k: 4 for k in DEEP_KINDS}}
RISK = {"low": 0, "medium": 1, "high": 2, "critical": 3}
AMBIGUITY = {"low": 0, "medium": 1, "high": 2}
BREADTH = {"narrow": 0, "moderate": 1, "broad": 2}
VERIFICATION = {"strong": -1, "medium": 0, "weak": 1}

@dataclass
class Route:
    tier: str
    model_class: str
    model: str
    effort: str
    score: int
    frontier: bool
    rationale: str


def route(args: argparse.Namespace) -> Route:
    kind = args.task_kind
    tp = agy_models.normalize_token_profile(getattr(args, "token_profile", "efficient"))
    score = BASE.get(kind, 2)
    score += RISK[args.risk]
    score += AMBIGUITY[args.ambiguity]
    score += BREADTH[args.breadth]
    score += VERIFICATION[args.verification]
    score += min(args.failed_attempts, 2) * 2
    score = max(score, 0)

    # Hard ceiling: cheap work never burns the frontier model merely because a
    # noisy classifier marked it risky. Architecture decisions must be split
    # into an architecture task plus a separate cheap documentation task.
    if kind in CHEAP_KINDS:
        effort = "low" if tp == "low" else ("medium" if args.risk in {"high", "critical"} else "low")
        return Route(
            tier="bounded",
            model_class="economy",
            model=args.hydrogen_model,
            effort=effort,
            score=score,
            frontier=False,
            rationale=f"{kind} is hard-capped to Hydrogen-class work; expensive reasoning is not justified for the deliverable",
        )

    exceptional_shape = (
        kind in FRONTIER_ELIGIBLE_KINDS
        and args.risk == "critical"
        and args.ambiguity == "high"
        and args.breadth == "broad"
        and args.verification == "weak"
    )
    min_escalation_score = 9 if tp == "low" else 8
    escalated = kind in FRONTIER_ELIGIBLE_KINDS and args.failed_attempts >= 2 and score >= min_escalation_score
    frontier = bool(args.force_frontier or exceptional_shape or escalated)

    if frontier:
        if tp == "low":
            effort = "high" if args.frontier_high else "medium"
        else:
            effort = "high" if args.failed_attempts >= 3 or args.frontier_high else "medium"
        reason = "explicit frontier override" if args.force_frontier else (
            "exceptional critical shape" if exceptional_shape else "deep route failed repeatedly"
        )
        return Route(
            tier="exceptional",
            model_class="frontier",
            model=args.carbon_model,
            effort=effort,
            score=score,
            frontier=True,
            rationale=f"{reason}; Carbon is reserved for exceptional escalation only",
        )

    if tp == "low":
        if score <= 3 or (
            score <= 4
            and args.risk == "low"
            and args.ambiguity == "low"
            and args.failed_attempts == 0
            and kind in NORMAL_KINDS
        ):
            return Route(
                "bounded",
                "economy",
                args.hydrogen_model,
                "low",
                score,
                False,
                "low-token profile: bounded low-risk work routes to Hydrogen/low",
            )
        if score <= 6:
            effort = "low" if (args.risk == "low" and args.failed_attempts == 0) else "medium"
            return Route(
                "normal",
                "standard",
                args.neon_model,
                effort,
                score,
                False,
                "low-token profile: ordinary engineering work stays on Neon with conservative effort",
            )
        effort = "medium" if (args.failed_attempts == 0 and args.risk != "critical") else "high"
        return Route(
            "deep",
            "standard",
            args.neon_model,
            effort,
            score,
            False,
            "low-token profile: deep engineering work stays on Neon and reserves high effort for critical/retried tasks",
        )

    if score <= 2:
        return Route("bounded", "economy", args.hydrogen_model, "low", score, False, "bounded deterministic work")
    if score <= 6:
        return Route("normal", "standard", args.neon_model, "medium", score, False, "ordinary engineering work; Neon is the default coding model")
    return Route("deep", "standard", args.neon_model, "high", score, False, "deep engineering task; stay on Neon and raise effort before considering Carbon")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Deterministic Gemini model/effort router for Gearbox.")
    p.add_argument("--task-kind", default="implementation", choices=sorted(CHEAP_KINDS | NORMAL_KINDS | DEEP_KINDS))
    p.add_argument("--risk", default="medium", choices=RISK)
    p.add_argument("--ambiguity", default="low", choices=AMBIGUITY)
    p.add_argument("--breadth", default="moderate", choices=BREADTH)
    p.add_argument("--verification", default="strong", choices=VERIFICATION)
    p.add_argument("--failed-attempts", type=int, default=0)
    p.add_argument("--token-profile", default="from-config", choices=["low", "low-token", "efficient", "strict", "from-config"])
    p.add_argument("--cwd", type=Path)
    p.add_argument("--config", type=Path)
    p.add_argument("--hydrogen-model", default=None)
    p.add_argument("--neon-model", default=None)
    p.add_argument("--carbon-model", default=None)
    p.add_argument("--force-frontier", action="store_true")
    p.add_argument("--frontier-high", action="store_true", help="Allow Carbon/high on an already frontier-worthy task.")
    p.add_argument("--json", action="store_true")
    p.add_argument("--self-test", action="store_true")
    return p


def _apply_defaults(a: argparse.Namespace) -> argparse.Namespace:
    req_tp = getattr(a, "token_profile", "from-config")
    cfg = agy_models.resolve_config(a.cwd, a.config, token_profile=req_tp) if (a.cwd or a.config) else None
    if req_tp and req_tp != "from-config":
        a.token_profile = agy_models.normalize_token_profile(req_tp)
    elif cfg:
        a.token_profile = cfg["token_profile"]
    else:
        a.token_profile = "efficient"
    g = cfg["gemini_models"] if cfg else agy_models.DEFAULT_GEMINI_MODELS
    if not a.hydrogen_model:
        a.hydrogen_model = g["economy"]
    if not a.neon_model:
        a.neon_model = g["standard"]
    if not a.carbon_model:
        a.carbon_model = g["frontier"]
    return a


def self_test() -> None:
    p = parser()
    cases = [
        (["--task-kind", "docs", "--risk", "critical", "--ambiguity", "high", "--breadth", "broad", "--verification", "weak"], "gemini-4-hydrogen-low", "low_or_medium"),
        (["--task-kind", "feature", "--risk", "medium", "--ambiguity", "low", "--breadth", "moderate", "--verification", "strong"], "gemini-4-neon-medium", "medium"),
        (["--task-kind", "migration", "--risk", "high", "--ambiguity", "medium", "--breadth", "broad", "--verification", "weak"], "gemini-4-neon-medium", "high"),
        (["--task-kind", "debug", "--risk", "high", "--ambiguity", "high", "--breadth", "broad", "--verification", "weak", "--failed-attempts", "2"], "gemini-4-carbon-high", "medium"),
        # low-token profile cases
        (["--token-profile", "low", "--task-kind", "docs", "--risk", "critical"], "gemini-4-hydrogen-low", "low"),
        (["--token-profile", "low", "--task-kind", "feature", "--risk", "low", "--ambiguity", "low", "--breadth", "broad", "--verification", "medium"], "gemini-4-hydrogen-low", "low"),
        (["--token-profile", "low", "--task-kind", "migration", "--risk", "high", "--ambiguity", "medium", "--breadth", "broad", "--verification", "weak"], "gemini-4-neon-medium", "medium"),
        (["--token-profile", "low-token", "--task-kind", "migration", "--risk", "critical", "--ambiguity", "medium", "--breadth", "broad", "--verification", "weak"], "gemini-4-neon-medium", "high"),
        (["--token-profile", "low", "--task-kind", "debug", "--risk", "low", "--ambiguity", "low", "--breadth", "narrow", "--verification", "medium", "--failed-attempts", "2"], "gemini-4-neon-medium", "high"),
        (["--token-profile", "low", "--task-kind", "debug", "--risk", "high", "--ambiguity", "high", "--breadth", "broad", "--verification", "weak", "--failed-attempts", "3"], "gemini-4-carbon-high", "medium"),
    ]
    for argv, model, effort in cases:
        a = _apply_defaults(p.parse_args(argv))
        r = route(a)
        assert r.model == model, (argv, asdict(r))
        if effort != "low_or_medium":
            assert r.effort == effort, (argv, asdict(r))
        else:
            assert r.effort in {"low", "medium"}, (argv, asdict(r))
    print("PASS: model-router")


def main() -> int:
    p = parser()
    a = _apply_defaults(p.parse_args())
    if a.self_test:
        self_test()
        return 0
    r = route(a)
    payload = asdict(r)
    if a.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(f"{r.model} effort={r.effort} tier={r.tier} score={r.score} :: {r.rationale}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
