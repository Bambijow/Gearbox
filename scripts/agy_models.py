#!/usr/bin/env python3
"""Discover installed Antigravity CLI models and resolve Gearbox model config.

Works with Python stdlib only so runtime scripts never depend on third-party YAML.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_GEMINI_MODELS = {
    "economy": "gemini-4-hydrogen-low",
    "standard": "gemini-4-neon-medium",
    "deep": "gemini-4-neon-high",
    "frontier": "gemini-4-carbon-high",
}
DEFAULT_CLAUDE_MODELS = {
    "fast": "haiku",
    "standard": "sonnet",
    "deep": "claude-opus-5-5",
}
EFFORT_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")
SLUG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._:/-]{2,}$")
HEADER_WORDS = {
    "id", "model", "models", "name", "provider", "status", "available",
    "slug", "tier", "default", "description", "context", "alias",
}


def derive_deep_model(standard: str) -> str:
    for suffix in EFFORT_SUFFIXES:
        if standard.endswith(suffix):
            return standard[:-len(suffix)] + "-high"
    return standard


def parse_frontmatter_mapping(text: str) -> dict:
    """Parse flat + 1-level nested YAML frontmatter from .gearbox/config.md."""
    if not text.startswith("---"):
        return {}
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}
    result: dict = {}
    current_section: str | None = None
    for raw_line in parts[1].splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()
        if indent == 0:
            current_section = None
            if ":" not in stripped:
                continue
            key, val = stripped.split(":", 1)
            key = key.strip()
            val = val.strip()
            if not val:
                result[key] = {}
                current_section = key
            else:
                result[key] = _coerce_scalar(val)
        elif current_section is not None:
            if stripped.startswith("- "):
                if not isinstance(result.get(current_section), list):
                    result[current_section] = []
                result[current_section].append(_coerce_scalar(stripped[2:].strip()))
            elif ":" in stripped:
                subkey, subval = stripped.split(":", 1)
                if not isinstance(result.get(current_section), dict):
                    result[current_section] = {}
                result[current_section][subkey.strip()] = _coerce_scalar(subval.strip())
    return result


def _coerce_scalar(raw: str):
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [_coerce_scalar(part.strip()) for part in inner.split(",")]
    if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
        return raw[1:-1]
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in {"null", "none", "~"}:
        return None
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    if re.fullmatch(r"-?\d+\.\d+", raw):
        return float(raw)
    return raw


def resolve_config(cwd: Path | None = None, config_path: Path | None = None) -> dict:
    cfg_file = config_path or ((cwd or Path.cwd()) / ".gearbox" / "config.md")
    raw: dict = {}
    source = "defaults"
    if cfg_file.is_file():
        raw = parse_frontmatter_mapping(cfg_file.read_text(encoding="utf-8", errors="replace"))
        source = str(cfg_file.resolve())

    raw_gemini = raw.get("gemini_models") if isinstance(raw.get("gemini_models"), dict) else {}
    gemini_models = {**DEFAULT_GEMINI_MODELS}
    for slot in ("economy", "standard", "deep", "frontier"):
        if isinstance(raw_gemini.get(slot), str) and raw_gemini[slot].strip():
            gemini_models[slot] = raw_gemini[slot].strip()
    if "deep" not in raw_gemini and isinstance(raw_gemini.get("standard"), str) and raw_gemini["standard"].strip():
        gemini_models["deep"] = derive_deep_model(gemini_models["standard"])

    raw_claude = raw.get("claude_models") if isinstance(raw.get("claude_models"), dict) else {}
    claude_models = {**DEFAULT_CLAUDE_MODELS}
    for slot in ("fast", "standard", "deep"):
        if isinstance(raw_claude.get(slot), str) and raw_claude[slot].strip():
            claude_models[slot] = raw_claude[slot].strip()

    orchestrator_model = str(raw.get("orchestrator_model") or "").strip() or gemini_models["standard"]
    return {
        "source": source,
        "model_policy": str(raw.get("model_policy") or "gemini-heavy").strip() or "gemini-heavy",
        "gemini_bin": str(raw.get("gemini_bin") or "agy").strip() or "agy",
        "allow_gemini_default_model": bool(raw.get("allow_gemini_default_model", False)),
        "orchestrator_model": orchestrator_model,
        "gemini_models": gemini_models,
        "claude_models": claude_models,
        "autopilot_runner": str(raw.get("autopilot_runner") or "auto").strip() or "auto",
        "autopilot_model": str(raw.get("autopilot_model") or "").strip(),
        "autopilot_agy_mode": str(raw.get("autopilot_agy_mode") or "auto").strip() or "auto",
        "autopilot_agy_no_sandbox": bool(raw.get("autopilot_agy_no_sandbox", False)),
    }


def parse_models_output(raw: str) -> list[str]:
    text = raw.strip()
    if not text:
        return []
    # 1. Try JSON payload first.
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if data is not None:
            items = data if isinstance(data, list) else data.get("models") if isinstance(data, dict) else []
            found: list[str] = []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str) and item.strip():
                        found.append(item.strip())
                    elif isinstance(item, dict):
                        for key in ("id", "slug", "model", "name"):
                            val = item.get(key)
                            if isinstance(val, str) and val.strip():
                                found.append(val.strip())
                                break
            return list(dict.fromkeys(found))

    # 2. Fallback to line/table parsing.
    found = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or set(stripped) <= set("-=+| "):
            continue
        # Strip leading bullet/marker such as "* " or "- " or "│ ".
        cleaned = re.sub(r"^[*\-•│|]+\s*", "", stripped)
        parts = re.split(r"[\s,|│]+", cleaned)
        for token in parts:
            cand = token.strip().strip("`\"'()[]")
            if not cand or cand.lower() in HEADER_WORDS:
                continue
            if ("-" in cand or "/" in cand or ":" in cand) and SLUG_RE.match(cand):
                found.append(cand)
                break
    return list(dict.fromkeys(found))


def _pick_slot(slugs: list[str], patterns: tuple[str, ...]) -> str | None:
    lowered = [(s, s.casefold()) for s in slugs]
    for pat in patterns:
        rx = re.compile(pat)
        for original, low in lowered:
            if rx.search(low):
                return original
    return None


def suggest_slots(slugs: list[str]) -> dict:
    gemini_slugs = [s for s in slugs if "gemini" in s.casefold() or any(k in s.casefold() for k in ("hydrogen", "neon", "carbon"))]
    pool = gemini_slugs or slugs
    economy = _pick_slot(pool, (r"hydrogen.*low", r"hydrogen", r"flash.*lite", r"flash", r"lite"))
    standard = _pick_slot(pool, (r"neon.*medium", r"\bneon\b", r"neon(?!.*high)", r"pro.*medium", r"\bpro\b"))
    deep = _pick_slot(pool, (r"neon.*high", r"neon.*xhigh", r"pro.*high")) or standard
    frontier = _pick_slot(pool, (r"carbon.*high", r"carbon", r"ultra"))
    slots = {
        "economy": economy,
        "standard": standard,
        "deep": deep,
        "frontier": frontier,
        "orchestrator": standard,
    }
    missing = [k for k in ("economy", "standard", "frontier") if not slots[k]]
    return {"slots": slots, "missing_slots": missing}


def discover(agy_bin: str = "agy", from_text: str | None = None) -> dict:
    if from_text is not None:
        slugs = parse_models_output(from_text)
        suggestion = suggest_slots(slugs)
        return {
            "ok": bool(slugs),
            "source": "supplied-text",
            "models": slugs,
            "suggested_slots": suggestion["slots"],
            "missing_slots": suggestion["missing_slots"],
            "blocker": None if slugs else "No model identifiers parsed from supplied text",
        }
    if not shutil.which(agy_bin):
        return {
            "ok": False,
            "source": agy_bin,
            "models": [],
            "suggested_slots": {"economy": None, "standard": None, "deep": None, "frontier": None, "orchestrator": None},
            "missing_slots": ["economy", "standard", "frontier"],
            "blocker": f"Antigravity CLI `{agy_bin}` not found on PATH",
        }
    proc = subprocess.run([agy_bin, "models"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if proc.returncode != 0:
        return {
            "ok": False,
            "source": agy_bin,
            "models": [],
            "suggested_slots": {"economy": None, "standard": None, "deep": None, "frontier": None, "orchestrator": None},
            "missing_slots": ["economy", "standard", "frontier"],
            "blocker": f"`{agy_bin} models` exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-400:]}",
        }
    slugs = parse_models_output(proc.stdout)
    suggestion = suggest_slots(slugs)
    return {
        "ok": bool(slugs),
        "source": agy_bin,
        "models": slugs,
        "suggested_slots": suggestion["slots"],
        "missing_slots": suggestion["missing_slots"],
        "blocker": None if slugs else f"`{agy_bin} models` returned no parseable model slugs",
    }


def self_test() -> None:
    json_sample = json.dumps({"models": [
        {"id": "gemini-4-hydrogen-low"},
        {"id": "gemini-4-neon-medium"},
        {"id": "gemini-4-neon-high"},
        {"id": "gemini-4-carbon-high"},
        {"id": "claude-opus-5-5"},
    ]})
    parsed = parse_models_output(json_sample)
    assert "gemini-4-neon-medium" in parsed and "gemini-4-carbon-high" in parsed
    slots = suggest_slots(parsed)
    assert slots["slots"]["economy"] == "gemini-4-hydrogen-low"
    assert slots["slots"]["standard"] == "gemini-4-neon-medium"
    assert slots["slots"]["deep"] == "gemini-4-neon-high"
    assert slots["slots"]["frontier"] == "gemini-4-carbon-high"
    assert slots["slots"]["orchestrator"] == "gemini-4-neon-medium"
    assert slots["missing_slots"] == []

    table_sample = """
    MODEL                    TIER        STATUS
    ------------------------ ----------- ---------
    * gemini-4-hydrogen-low  economy     available
    * gemini-4-neon-medium   standard    available
    * gemini-4-carbon-high   frontier    available
    """
    parsed_table = parse_models_output(table_sample)
    assert parsed_table == ["gemini-4-hydrogen-low", "gemini-4-neon-medium", "gemini-4-carbon-high"], parsed_table

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg_dir = root / ".gearbox"
        cfg_dir.mkdir()
        (cfg_dir / "config.md").write_text(
            "---\n"
            "model_policy: gemini-heavy\n"
            "gemini_bin: agy\n"
            "orchestrator_model: my-neon-med\n"
            "gemini_models:\n"
            "  economy: my-hydro-low\n"
            "  standard: my-neon-med\n"
            "  frontier: my-carbon-hi\n"
            "claude_models:\n"
            "  fast: haiku\n"
            "  standard: sonnet\n"
            "  deep: claude-opus-5-5\n"
            "autopilot_runner: agy\n"
            "---\n",
            encoding="utf-8",
        )
        cfg = resolve_config(root)
        assert cfg["model_policy"] == "gemini-heavy"
        assert cfg["gemini_models"]["economy"] == "my-hydro-low"
        assert cfg["gemini_models"]["standard"] == "my-neon-med"
        assert cfg["gemini_models"]["deep"] == "my-neon-med"
        assert cfg["gemini_models"]["frontier"] == "my-carbon-hi"
        assert cfg["orchestrator_model"] == "my-neon-med"
        assert cfg["autopilot_runner"] == "agy"
    print("PASS: agy-models self-test")


def main() -> int:
    ap = argparse.ArgumentParser(description="Discover Antigravity CLI models and resolve Gearbox config.")
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    disc = sub.add_parser("discover")
    disc.add_argument("--agy-bin", default="agy")
    disc.add_argument("--from-file", type=Path, help="Parse saved `agy models` output instead of invoking the CLI.")
    res = sub.add_parser("resolve")
    res.add_argument("--cwd", type=Path, default=Path("."))
    res.add_argument("--config", type=Path)
    args = ap.parse_args()
    if args.self_test:
        self_test()
        return 0
    if args.cmd == "discover":
        raw = args.from_file.read_text(encoding="utf-8") if args.from_file else None
        out = discover(args.agy_bin, from_text=raw)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if out["ok"] else 7
    if args.cmd == "resolve":
        out = resolve_config(args.cwd, args.config)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    ap.error("subcommand required: discover | resolve (or --self-test)")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
