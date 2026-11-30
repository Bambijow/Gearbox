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

TIERS = {"bounded", "normal", "deep", "exceptional"}
RISKS = {"low", "medium", "high", "critical"}


@dataclass
class ReviewRoute:
    implementation_engine: str
    review_engine: str
    model_class: str
    model: str
    effort: str
    agent: str | None
    rationale: str


def route(args: argparse.Namespace) -> ReviewRoute:
    impl = args.implementation_engine
    tier = args.task_tier
    risk = args.risk
    policy = getattr(args, "policy", "hybrid")
    tp = agy_models.normalize_token_profile(getattr(args, "token_profile", "efficient"))

    if impl not in {"claude", "gemini"}:
        raise ValueError(f"unsupported implementation engine: {impl}")

    if tp == "low":
        if policy != "hybrid" and tier == "bounded" and risk == "low":
            return ReviewRoute(
                impl,
                "none",
                "none",
                "none",
                "none",
                None,
                "low-token profile: bounded low-risk work skips separate LLM review; orchestrator diff check and deterministic verifier apply",
            )

        if impl == "claude":
            if tier == "bounded" or (tier == "normal" and risk == "low"):
                return ReviewRoute(
                    impl, "gemini", "economy", args.hydrogen_model, "low", None,
                    "low-token cross-provider review: bounded/low-risk Claude work checked by Gemini Hydrogen/low",
                )
            if tier == "normal":
                return ReviewRoute(
                    impl, "gemini", "standard", args.neon_model, "low", None,
                    "low-token cross-provider review: normal Claude work checked by Gemini Neon/low",
                )
            if tier == "deep":
                eff = "high" if risk == "critical" else "medium"
                return ReviewRoute(
                    impl, "gemini", "standard", args.neon_model, eff, None,
                    f"low-token cross-provider review: deep Claude work checked by Gemini Neon/{eff}",
                )
            eff = "high" if risk == "critical" else "medium"
            return ReviewRoute(
                impl, "gemini", "frontier", args.carbon_model, eff, None,
                f"low-token cross-provider review: exceptional Claude work checked by Gemini Carbon/{eff}",
            )

        # impl == "gemini"
        if policy == "gemini-only":
            if tier == "bounded" or (tier == "normal" and risk in {"low", "medium"}):
                return ReviewRoute(
                    impl, "gemini", "economy", args.hydrogen_model, "low", None,
                    "low-token gemini-only review: routine work checked by fresh Gemini Hydrogen/low",
                )
            if tier == "normal":
                return ReviewRoute(
                    impl, "gemini", "standard", args.neon_model, "high", None,
                    "low-token gemini-only review: high/critical normal work checked by fresh Gemini Neon/high",
                )
            if tier == "deep":
                if risk == "critical":
                    return ReviewRoute(
                        impl, "gemini", "frontier", args.carbon_model, "high", None,
                        "low-token gemini-only review: critical deep work checked by fresh Gemini Carbon/high",
                    )
                return ReviewRoute(
                    impl, "gemini", "standard", args.neon_model, "high", None,
                    "low-token gemini-only review: non-critical deep work stays on fresh Gemini Neon/high",
                )
            eff = "high" if risk == "critical" else "medium"
            return ReviewRoute(
                impl, "gemini", "frontier", args.carbon_model, eff, None,
                f"low-token gemini-only review: exceptional work checked by fresh Gemini Carbon/{eff}",
            )

        if policy == "gemini-heavy":
            if tier == "bounded" or (tier == "normal" and risk in {"low", "medium"}):
                return ReviewRoute(
                    impl, "gemini", "economy", args.hydrogen_model, "low", None,
                    "low-token gemini-heavy review: routine work checked by fresh Gemini Hydrogen/low",
                )
            if tier == "normal":
                if risk == "high":
                    return ReviewRoute(
                        impl, "claude", "economy", args.haiku_model, "low", "task-reviewer-low",
                        "low-token gemini-heavy review: high-risk normal work checked by Claude Haiku/low",
                    )
                return ReviewRoute(
                    impl, "claude", "standard", args.sonnet_model, "medium", "task-reviewer",
                    "low-token gemini-heavy review: critical normal work checked by Claude Sonnet/medium",
                )
            if tier == "deep":
                if risk == "critical":
                    return ReviewRoute(
                        impl, "claude", "deep", args.opus_model, "high", "task-reviewer-high",
                        "low-token gemini-heavy review: critical deep work keeps Claude Opus/high",
                    )
                return ReviewRoute(
                    impl, "gemini", "standard", args.neon_model, "high", None,
                    "low-token gemini-heavy review: non-critical deep work checked by fresh Gemini Neon/high",
                )
            if risk == "critical":
                return ReviewRoute(
                    impl, "claude", "deep", args.opus_model, "high", "task-reviewer-high",
                    "low-token gemini-heavy review: critical exceptional work checked by Claude Opus/high",
                )
            return ReviewRoute(
                impl, "claude", "standard", args.sonnet_model, "high", "task-reviewer-high",
                "low-token gemini-heavy review: non-critical exceptional work checked by Claude Sonnet/high",
            )

        # policy == "hybrid" (preserve cross-provider invariant!)
        if tier == "bounded" or (tier == "normal" and risk == "low"):
            return ReviewRoute(
                impl, "claude", "economy", args.haiku_model, "low", "task-reviewer-low",
                "low-token hybrid cross-provider review: bounded/low-risk Gemini work checked by Claude Haiku/low",
            )
        if tier == "normal" or (tier == "deep" and risk != "critical"):
            return ReviewRoute(
                impl, "claude", "standard", args.sonnet_model, "medium", "task-reviewer",
                "low-token hybrid cross-provider review: normal/non-critical deep Gemini work checked by Claude Sonnet/medium",
            )
        return ReviewRoute(
            impl, "claude", "deep", args.opus_model, "high", "task-reviewer-high",
            "low-token hybrid cross-provider review: critical deep/exceptional Gemini work checked by Claude Opus/high",
        )

    if impl == "claude":
        if tier == "bounded":
            return ReviewRoute(impl, "gemini", "economy", args.hydrogen_model, "low", None,
                               "cross-provider review: bounded Claude work is checked by Gemini Hydrogen/low")
        if tier == "normal":
            return ReviewRoute(impl, "gemini", "standard", args.neon_model, "medium", None,
                               "cross-provider review: normal Claude work is checked by Gemini Neon/medium")
        if tier == "deep":
            return ReviewRoute(impl, "gemini", "standard", args.neon_model, "high", None,
                               "cross-provider review: deep Claude work is checked by Gemini Neon/high")
        effort = "high" if risk == "critical" or args.escalated else "medium"
        return ReviewRoute(impl, "gemini", "frontier", args.carbon_model, effort, None,
                           "cross-provider review: exceptional Claude work receives an independent Gemini Carbon review")

    if policy == "gemini-only":
        if tier == "bounded":
            return ReviewRoute(impl, "gemini", "economy", args.hydrogen_model, "low", None,
                               "gemini-only fresh review: bounded Gemini work checked by fresh Gemini Hydrogen/low")
        if tier == "normal":
            return ReviewRoute(impl, "gemini", "standard", args.neon_model, "high", None,
                               "gemini-only fresh review: normal Gemini work checked by fresh Gemini Neon/high")
        return ReviewRoute(impl, "gemini", "frontier", args.carbon_model, "high", None,
                           "gemini-only fresh review: deep/exceptional Gemini work checked by fresh Gemini Carbon/high")

    if policy == "gemini-heavy":
        # Save Claude Max quota: keep routine bounded/normal low-medium reviews on fresh Gemini,
        # and reserve Claude for high-risk, deep, or exceptional reviews.
        if tier == "bounded":
            return ReviewRoute(impl, "gemini", "economy", args.hydrogen_model, "low", None,
                               "gemini-heavy quota policy: bounded review stays on fresh Gemini Hydrogen/low")
        if tier == "normal" and risk in {"low", "medium"}:
            return ReviewRoute(impl, "gemini", "standard", args.neon_model, "high", None,
                               "gemini-heavy quota policy: ordinary normal review stays on fresh Gemini Neon/high")
        if tier == "normal":
            return ReviewRoute(impl, "claude", "standard", args.sonnet_model, "medium", "task-reviewer",
                               "gemini-heavy quota policy: high/critical risk normal work escalates review to Claude Sonnet")
        if tier == "deep":
            if risk == "critical":
                return ReviewRoute(impl, "claude", "deep", args.opus_model, "high", "task-reviewer-high",
                                   "gemini-heavy quota policy: critical deep work escalates review to Claude Opus/high")
            return ReviewRoute(impl, "claude", "standard", args.sonnet_model, "high", "task-reviewer-high",
                               "gemini-heavy quota policy: deep work escalates review to Claude Sonnet/high")
        return ReviewRoute(impl, "claude", "deep", args.opus_model, "xhigh", "task-reviewer-xhigh",
                           "gemini-heavy quota policy: exceptional work escalates review to Claude Opus/xhigh")

    if tier == "bounded":
        return ReviewRoute(impl, "claude", "economy", args.haiku_model, "low", "task-reviewer-low",
                           "hybrid cross-provider review: bounded Gemini work is checked by Claude Haiku/low")
    if tier == "normal":
        return ReviewRoute(impl, "claude", "standard", args.sonnet_model, "medium", "task-reviewer",
                           "hybrid cross-provider review: normal Gemini work is checked by Claude Sonnet/medium")
    if tier == "deep":
        return ReviewRoute(impl, "claude", "deep", args.opus_model, "high", "task-reviewer-high",
                           "hybrid cross-provider review: deep Gemini work is checked by Claude Opus/high")
    return ReviewRoute(impl, "claude", "deep", args.opus_model, "xhigh", "task-reviewer-xhigh",
                       "hybrid cross-provider review: exceptional Gemini work is checked by Claude Opus/xhigh")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Choose the task reviewer for Gearbox (hybrid, gemini-heavy, or gemini-only).")
    p.add_argument("--implementation-engine", default="gemini", choices=["claude", "gemini"])
    p.add_argument("--task-tier", default="normal", choices=sorted(TIERS))
    p.add_argument("--risk", default="medium", choices=sorted(RISKS))
    p.add_argument("--policy", default="hybrid", choices=["hybrid", "gemini-heavy", "gemini-only", "from-config"])
    p.add_argument("--token-profile", default="from-config", choices=["low", "low-token", "efficient", "strict", "from-config"])
    p.add_argument("--escalated", action="store_true")
    p.add_argument("--cwd", type=Path)
    p.add_argument("--config", type=Path)
    p.add_argument("--hydrogen-model", default=None)
    p.add_argument("--neon-model", default=None)
    p.add_argument("--carbon-model", default=None)
    p.add_argument("--haiku-model", default=None)
    p.add_argument("--sonnet-model", default=None)
    p.add_argument("--opus-model", default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--self-test", action="store_true")
    return p


def _apply_defaults(args: argparse.Namespace) -> argparse.Namespace:
    req_tp = getattr(args, "token_profile", "from-config")
    cfg = agy_models.resolve_config(args.cwd, args.config, token_profile=req_tp) if (args.cwd or args.config) else None
    if req_tp and req_tp != "from-config":
        args.token_profile = agy_models.normalize_token_profile(req_tp)
    elif cfg:
        args.token_profile = cfg["token_profile"]
    else:
        args.token_profile = "efficient"
    g = cfg["gemini_models"] if cfg else agy_models.DEFAULT_GEMINI_MODELS
    c = cfg["claude_models"] if cfg else {"fast": "haiku", "standard": "sonnet", "deep": "opus"}
    if args.policy == "from-config":
        cfg_pol = cfg["model_policy"] if cfg else "gemini-heavy"
        args.policy = cfg_pol if cfg_pol in {"hybrid", "gemini-heavy", "gemini-only"} else "hybrid"
    args.hydrogen_model = args.hydrogen_model or g["economy"]
    args.neon_model = args.neon_model or g["standard"]
    args.carbon_model = args.carbon_model or g["frontier"]
    args.haiku_model = args.haiku_model or c["fast"]
    args.sonnet_model = args.sonnet_model or c["standard"]
    args.opus_model = args.opus_model or c["deep"]
    return args


def self_test() -> None:
    p = parser()
    cases = [
        (["--implementation-engine", "claude", "--task-tier", "bounded", "--risk", "low"], "gemini", "gemini-4-hydrogen-low", "low", None),
        (["--implementation-engine", "claude", "--task-tier", "normal", "--risk", "medium"], "gemini", "gemini-4-neon-medium", "medium", None),
        (["--implementation-engine", "claude", "--task-tier", "deep", "--risk", "high"], "gemini", "gemini-4-neon-medium", "high", None),
        (["--implementation-engine", "claude", "--task-tier", "exceptional", "--risk", "critical"], "gemini", "gemini-4-carbon-high", "high", None),
        (["--implementation-engine", "gemini", "--task-tier", "bounded", "--risk", "low"], "claude", "haiku", "low", "task-reviewer-low"),
        (["--implementation-engine", "gemini", "--task-tier", "normal", "--risk", "medium"], "claude", "sonnet", "medium", "task-reviewer"),
        (["--implementation-engine", "gemini", "--task-tier", "deep", "--risk", "high"], "claude", "opus", "high", "task-reviewer-high"),
        (["--implementation-engine", "gemini", "--task-tier", "exceptional", "--risk", "critical"], "claude", "opus", "xhigh", "task-reviewer-xhigh"),
        # gemini-heavy saves Claude Max on bounded & low/medium normal work, escalates high/critical
        (["--implementation-engine", "gemini", "--task-tier", "normal", "--risk", "medium", "--policy", "gemini-heavy"], "gemini", "gemini-4-neon-medium", "high", None),
        (["--implementation-engine", "gemini", "--task-tier", "deep", "--risk", "high", "--policy", "gemini-heavy"], "claude", "sonnet", "high", "task-reviewer-high"),
        (["--implementation-engine", "gemini", "--task-tier", "deep", "--risk", "critical", "--policy", "gemini-heavy"], "claude", "opus", "high", "task-reviewer-high"),
        # low-token profile cases
        (["--token-profile", "low", "--implementation-engine", "gemini", "--task-tier", "bounded", "--risk", "low", "--policy", "gemini-heavy"], "none", "none", "none", None),
        (["--token-profile", "low", "--implementation-engine", "gemini", "--task-tier", "bounded", "--risk", "low", "--policy", "hybrid"], "claude", "haiku", "low", "task-reviewer-low"),
        (["--token-profile", "low", "--implementation-engine", "gemini", "--task-tier", "normal", "--risk", "medium", "--policy", "gemini-heavy"], "gemini", "gemini-4-hydrogen-low", "low", None),
        (["--token-profile", "low", "--implementation-engine", "gemini", "--task-tier", "deep", "--risk", "high", "--policy", "gemini-heavy"], "gemini", "gemini-4-neon-medium", "high", None),
        (["--token-profile", "low", "--implementation-engine", "gemini", "--task-tier", "deep", "--risk", "critical", "--policy", "gemini-heavy"], "claude", "opus", "high", "task-reviewer-high"),
        (["--token-profile", "low", "--implementation-engine", "gemini", "--task-tier", "deep", "--risk", "high", "--policy", "hybrid"], "claude", "sonnet", "medium", "task-reviewer"),
        (["--token-profile", "low", "--implementation-engine", "claude", "--task-tier", "normal", "--risk", "medium"], "gemini", "gemini-4-neon-medium", "low", None),
    ]
    for argv, engine, model, effort, agent in cases:
        r = route(_apply_defaults(p.parse_args(argv)))
        assert r.review_engine == engine, (argv, asdict(r))
        assert r.model == model, (argv, asdict(r))
        assert r.effort == effort, (argv, asdict(r))
        assert r.agent == agent, (argv, asdict(r))
    print("PASS: review-router")


def main() -> int:
    p = parser()
    args = _apply_defaults(p.parse_args())
    if args.self_test:
        self_test()
        return 0
    result = route(args)
    payload = asdict(result)
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        agent = f" agent={result.agent}" if result.agent else ""
        print(f"{result.review_engine}:{result.model} effort={result.effort}{agent} :: {result.rationale}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
