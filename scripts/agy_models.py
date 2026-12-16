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
TOKEN_PROFILES = ("low", "efficient", "strict")
OUTPUT_STYLES = ("standard", "terse", "caveman")
RECOGNIZED_OUTPUT_STYLES = {"standard", "normal", "terse", "lite", "concise", "caveman", "ultra"}
COMMUNICATION_STYLES = ("plain", "technical")
RECOGNIZED_COMMUNICATION_STYLES = {"plain", "simple", "accessible", "beginner", "friendly", "technical", "tech", "expert", "detailed"}
TOKEN_PROFILE_PRESETS: dict[str, dict] = {
    "low": {
        "token_profile": "low",
        "output_style": "terse",
        "communication_style": "plain",
        "quality_profile": "dev",
        "max_parallel_workers": 1,
        "max_cycles": 2,
        "learning_policy": "off",
        "ponytail": "material-only",
        "web_comp_policy": "skip",
        "context_max_bytes": 6144,
        "budgets": {
            "max_cycles": 2,
            "max_worker_dispatches": 6,
            "max_gemini_dispatches": 6,
            "max_review_dispatches": 6,
            "max_model_escalations": 1,
            "max_pr_repair_cycles": 2,
        },
    },
    "efficient": {
        "token_profile": "efficient",
        "output_style": "standard",
        "communication_style": "plain",
        "quality_profile": "standard",
        "max_parallel_workers": 3,
        "max_cycles": 3,
        "learning_policy": "conditional",
        "ponytail": "preferred",
        "web_comp_policy": "auto",
        "context_max_bytes": 12288,
        "budgets": {
            "max_cycles": 3,
            "max_worker_dispatches": 10,
            "max_gemini_dispatches": 12,
            "max_review_dispatches": 14,
            "max_model_escalations": 3,
            "max_pr_repair_cycles": 3,
        },
    },
    "strict": {
        "token_profile": "strict",
        "output_style": "standard",
        "communication_style": "plain",
        "quality_profile": "release",
        "max_parallel_workers": 3,
        "max_cycles": 3,
        "learning_policy": "conditional",
        "ponytail": "preferred",
        "web_comp_policy": "auto",
        "context_max_bytes": 16384,
        "budgets": {
            "max_cycles": 3,
            "max_worker_dispatches": 12,
            "max_gemini_dispatches": 14,
            "max_review_dispatches": 18,
            "max_model_escalations": 3,
            "max_pr_repair_cycles": 3,
        },
    },
}


def normalize_token_profile(value: str | None) -> str:
    if not value:
        return "efficient"
    norm = str(value).strip().lower()
    if norm in {"low", "low-token", "low_token"}:
        return "low"
    if norm == "strict":
        return "strict"
    return "efficient"


def normalize_output_style(value: str | None) -> str:
    if not value:
        return "standard"
    norm = str(value).strip().lower()
    if norm in {"terse", "lite", "concise"}:
        return "terse"
    if norm in {"caveman", "ultra"}:
        return "caveman"
    return "standard"


def normalize_communication_style(value: str | None) -> str:
    if not value:
        return "plain"
    norm = str(value).strip().lower()
    if norm in {"technical", "tech", "expert", "detailed"}:
        return "technical"
    return "plain"


def derive_deep_model(standard: str) -> str:
    for suffix in EFFORT_SUFFIXES:
        if standard.endswith(suffix):
            return standard[:-len(suffix)] + "-high"
    return standard


YAML_SPECIAL_LITERALS = {"true", "false", "yes", "no", "on", "off", "null", "none", "~"}
YAML_INDICATOR_STARTS = ('[', '{', '-', '*', '&', '!', '@', '`', "'", '"', '?', '|', '>', '%')
MANAGED_SCALAR_KEYS = (
    "model_policy",
    "token_profile",
    "output_style",
    "communication_style",
    "quality_profile",
    "max_parallel_workers",
    "max_cycles",
    "learning_policy",
    "ponytail",
    "web_comp_policy",
    "context_max_bytes",
)


def _split_frontmatter(text: str) -> tuple[list[str] | None, str]:
    """Split line-anchored `---` frontmatter from trailing markdown body."""
    lines = text.splitlines(keepends=True)
    if not lines or not re.fullmatch(r"---[ \t]*\r?\n?", lines[0]):
        return None, text
    for idx in range(1, len(lines)):
        if re.fullmatch(r"---[ \t]*\r?\n?", lines[idx]):
            fm_lines = [ln.rstrip("\r\n") for ln in lines[1:idx]]
            body = "".join(lines[idx + 1:])
            return fm_lines, body
    return None, text


def _strip_inline_comment(raw: str) -> str:
    """Strip unquoted `#` comments preceded by whitespace (or at start of value)."""
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                if i + 1 < n and raw[i + 1] == "'":
                    i += 1
                else:
                    in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#" and (i == 0 or raw[i - 1] in (" ", "\t")):
                return raw[:i].strip()
        i += 1
    return raw.strip()


def _split_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if in_double:
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            cur.append(ch)
            if ch == "'":
                if i + 1 < n and inner[i + 1] == "'":
                    cur.append("'")
                    i += 1
                else:
                    in_single = False
        else:
            if ch == '"':
                in_double = True
                cur.append(ch)
            elif ch == "'":
                in_single = True
                cur.append(ch)
            elif ch == ",":
                items.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def parse_frontmatter_mapping(text: str) -> dict:
    """Parse flat + 1-level nested YAML frontmatter from .gearbox/config.md."""
    fm_lines, _ = _split_frontmatter(text)
    if fm_lines is None:
        return {}
    result: dict = {}
    current_section: str | None = None
    section_indent: int | None = None
    for raw_line in fm_lines:
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()
        if indent == 0:
            current_section = None
            section_indent = None
            if ":" not in stripped:
                continue
            key, val = stripped.split(":", 1)
            key = key.strip()
            val = _strip_inline_comment(val)
            if not val:
                result[key] = None
                current_section = key
            else:
                result[key] = _coerce_scalar(val)
        elif current_section is not None:
            if section_indent is None:
                section_indent = indent
            if indent != section_indent:
                continue
            if stripped.startswith("- ") or stripped == "-":
                if not isinstance(result.get(current_section), list):
                    result[current_section] = []
                item_val = _strip_inline_comment(stripped[2:] if stripped.startswith("- ") else "")
                result[current_section].append(None if not item_val else _coerce_scalar(item_val))
            elif ":" in stripped:
                subkey, subval = stripped.split(":", 1)
                if not isinstance(result.get(current_section), dict):
                    result[current_section] = {}
                clean_subval = _strip_inline_comment(subval)
                result[current_section][subkey.strip()] = None if not clean_subval else _coerce_scalar(clean_subval)
    return result


def _coerce_scalar(raw: str):
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [_coerce_scalar(part) for part in _split_flow_items(inner)]
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        try:
            return json.loads(raw)
        except ValueError:
            return raw[1:-1]
    if len(raw) >= 2 and raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1].replace("''", "'")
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


def resolve_config(
    cwd: Path | None = None,
    config_path: Path | None = None,
    token_profile: str | None = None,
    output_style: str | None = None,
    communication_style: str | None = None,
) -> dict:
    cfg_file = config_path or ((cwd or Path.cwd()) / ".gearbox" / "config.md")
    raw: dict = {}
    source = "defaults"
    if cfg_file.is_file():
        raw = parse_frontmatter_mapping(cfg_file.read_text(encoding="utf-8", errors="replace"))
        source = str(cfg_file.resolve())

    file_tp = normalize_token_profile(raw.get("token_profile"))
    file_preset = TOKEN_PROFILE_PRESETS[file_tp]
    explicit_tp = token_profile if (token_profile and token_profile != "from-config") else None
    tp = normalize_token_profile(explicit_tp if explicit_tp else raw.get("token_profile"))
    preset = TOKEN_PROFILE_PRESETS[tp]
    switching_profile = explicit_tp is not None and tp != file_tp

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

    def _str_field(key: str) -> str:
        val = raw.get(key)
        if val is False and key == "learning_policy":
            val = "off"
        if isinstance(val, str) and val.strip():
            cleaned = val.strip()
            if switching_profile and cleaned == str(file_preset[key]):
                return str(preset[key])
            return cleaned
        return str(preset[key])

    def _int_field(key: str) -> int:
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            if switching_profile and val == int(file_preset[key]):
                return int(preset[key])
            return val
        return int(preset[key])

    max_cycles = _int_field("max_cycles")
    raw_budget = raw.get("budget") if isinstance(raw.get("budget"), dict) else {}
    budgets = dict(preset["budgets"])
    if isinstance(raw.get("max_cycles"), int) and not isinstance(raw.get("max_cycles"), bool) and raw["max_cycles"] > 0:
        if not (switching_profile and raw["max_cycles"] == int(file_preset["max_cycles"])):
            budgets["max_cycles"] = raw["max_cycles"]
    for bkey in list(budgets):
        bval = raw_budget.get(bkey)
        if isinstance(bval, int) and not isinstance(bval, bool) and bval >= 0:
            if switching_profile and bval == int(file_preset["budgets"][bkey]):
                continue
            budgets[bkey] = bval

    explicit_os = output_style if (output_style and str(output_style).strip() and output_style != "from-config") else None
    if explicit_os is not None:
        effective_os = normalize_output_style(explicit_os)
    else:
        raw_os = raw.get("output_style")
        if isinstance(raw_os, str) and raw_os.strip():
            norm_os = normalize_output_style(raw_os)
            if switching_profile and norm_os == file_preset["output_style"]:
                effective_os = preset["output_style"]
            else:
                effective_os = norm_os
        else:
            effective_os = preset["output_style"]

    explicit_cs = communication_style if (communication_style and str(communication_style).strip() and communication_style != "from-config") else None
    if explicit_cs is not None:
        effective_cs = normalize_communication_style(explicit_cs)
    else:
        raw_cs = raw.get("communication_style")
        if isinstance(raw_cs, str) and raw_cs.strip():
            effective_cs = normalize_communication_style(raw_cs)
        else:
            effective_cs = preset["communication_style"]

    orchestrator_model = str(raw.get("orchestrator_model") or "").strip() or gemini_models["standard"]
    return {
        "source": source,
        "model_policy": str(raw.get("model_policy") or "gemini-heavy").strip() or "gemini-heavy",
        "token_profile": tp,
        "output_style": effective_os,
        "communication_style": effective_cs,
        "quality_profile": _str_field("quality_profile"),
        "max_parallel_workers": _int_field("max_parallel_workers"),
        "max_cycles": max_cycles,
        "learning_policy": _str_field("learning_policy"),
        "ponytail": _str_field("ponytail"),
        "web_comp_policy": _str_field("web_comp_policy"),
        "context_max_bytes": _int_field("context_max_bytes"),
        "budgets": budgets,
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


def _format_yaml_scalar(val) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if val is None:
        return "null"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val)
    needs_quote = (
        not s
        or s != s.strip()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in s)
        or "#" in s
        or ": " in s
        or s.endswith(":")
        or '"' in s
        or "\\" in s
        or s[0] in YAML_INDICATOR_STARTS
        or s.lower() in YAML_SPECIAL_LITERALS
        or bool(re.fullmatch(r"-?\d+(?:\.\d+)?", s))
    )
    if needs_quote:
        return json.dumps(s, ensure_ascii=False)
    return s


def _render_frontmatter(mapping: dict, body: str = "") -> str:
    lines = ["---"]
    for key, val in mapping.items():
        if isinstance(val, dict):
            if not val:
                lines.append(f"{key}: {{}}")
            else:
                lines.append(f"{key}:")
                for subk, subv in val.items():
                    lines.append(f"  {subk}: {_format_yaml_scalar(subv)}")
        elif isinstance(val, list):
            if not val:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in val:
                    lines.append(f"  - {_format_yaml_scalar(item)}")
        else:
            lines.append(f"{key}: {_format_yaml_scalar(val)}")
    lines.append("---")
    rendered = "\n".join(lines) + "\n"
    if body:
        extra = body.lstrip("\r\n")
        if extra:
            rendered += "\n" + extra.rstrip("\r\n") + "\n"
    return rendered


def _surgical_update_frontmatter(
    fm_lines: list[str],
    scalar_updates: dict[str, object],
    budget_updates: dict[str, object],
) -> list[str]:
    """Update/insert only managed scalar keys and `budget:` while preserving all other YAML blocks verbatim."""
    out: list[str] = []
    seen: set[str] = set()
    i = 0
    n = len(fm_lines)
    while i < n:
        line = fm_lines[i]
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0 and stripped and not stripped.startswith("#"):
            m = re.match(r"^([A-Za-z0-9_-]+)\s*:(.*)$", line)
            if m:
                key = m.group(1)
                last_indented = i
                j = i + 1
                while j < n:
                    nxt = fm_lines[j]
                    nxt_stripped = nxt.strip()
                    if not nxt_stripped:
                        j += 1
                        continue
                    nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                    if nxt_indent == 0:
                        break
                    last_indented = j
                    j += 1
                if key in scalar_updates:
                    if key not in seen:
                        out.append(f"{key}: {_format_yaml_scalar(scalar_updates[key])}")
                        seen.add(key)
                    i = last_indented + 1
                    continue
                if key == "budget":
                    if "budget" not in seen:
                        out.append("budget:")
                        for bk, bv in budget_updates.items():
                            out.append(f"  {bk}: {_format_yaml_scalar(bv)}")
                        seen.add("budget")
                    i = last_indented + 1
                    continue
        out.append(line)
        i += 1

    for key, val in scalar_updates.items():
        if key not in seen:
            out.append(f"{key}: {_format_yaml_scalar(val)}")
            seen.add(key)
    if "budget" not in seen:
        out.append("budget:")
        for bk, bv in budget_updates.items():
            out.append(f"  {bk}: {_format_yaml_scalar(bv)}")
        seen.add("budget")
    return out


def init_config(
    cwd: Path,
    *,
    token_profile: str = "efficient",
    model_policy: str | None = None,
    output_style: str | None = None,
    communication_style: str | None = None,
    write: bool = False,
) -> dict:
    root = Path(cwd).resolve()
    cfg_dir = root / ".gearbox"
    cfg_file = cfg_dir / "config.md"
    tp = normalize_token_profile(token_profile)
    preset = TOKEN_PROFILE_PRESETS[tp]

    existing_map: dict = {}
    fm_lines: list[str] | None = None
    body = ""
    if cfg_file.is_file():
        text = cfg_file.read_text(encoding="utf-8", errors="replace")
        fm_lines, body = _split_frontmatter(text)
        if fm_lines is not None:
            existing_map = parse_frontmatter_mapping(text)

    effective_policy = (
        model_policy.strip()
        if (isinstance(model_policy, str) and model_policy.strip())
        else (str(existing_map.get("model_policy") or "").strip() or "gemini-heavy")
    )
    if output_style and str(output_style).strip() and output_style != "from-config":
        effective_os = normalize_output_style(output_style)
    else:
        raw_existing_os = existing_map.get("output_style")
        cleaned_existing_os = raw_existing_os.strip().lower() if isinstance(raw_existing_os, str) else ""
        if cleaned_existing_os in RECOGNIZED_OUTPUT_STYLES:
            existing_os = normalize_output_style(cleaned_existing_os)
            old_preset_os = TOKEN_PROFILE_PRESETS[normalize_token_profile(existing_map.get("token_profile"))]["output_style"]
            effective_os = existing_os if existing_os != old_preset_os else preset["output_style"]
        else:
            effective_os = preset["output_style"]
    if communication_style and str(communication_style).strip() and communication_style != "from-config":
        effective_cs = normalize_communication_style(communication_style)
    else:
        raw_existing_cs = existing_map.get("communication_style")
        cleaned_existing_cs = raw_existing_cs.strip().lower() if isinstance(raw_existing_cs, str) else ""
        if cleaned_existing_cs in RECOGNIZED_COMMUNICATION_STYLES:
            effective_cs = normalize_communication_style(cleaned_existing_cs)
        else:
            effective_cs = preset["communication_style"]
    scalar_updates = {
        "model_policy": effective_policy,
        "token_profile": tp,
        "output_style": effective_os,
        "communication_style": effective_cs,
        "quality_profile": preset["quality_profile"],
        "max_parallel_workers": preset["max_parallel_workers"],
        "max_cycles": preset["max_cycles"],
        "learning_policy": preset["learning_policy"],
        "ponytail": preset["ponytail"],
        "web_comp_policy": preset["web_comp_policy"],
        "context_max_bytes": preset["context_max_bytes"],
    }
    existing_budget = dict(existing_map["budget"]) if isinstance(existing_map.get("budget"), dict) else {}
    existing_budget.update(preset["budgets"])

    if fm_lines is not None:
        updated_fm = _surgical_update_frontmatter(fm_lines, scalar_updates, existing_budget)
        preview = "---\n" + "\n".join(updated_fm) + "\n---\n"
        if body:
            preview += body if body.endswith("\n") else (body + "\n")
    else:
        merged = {
            "specs_dir": "docs/engineering/specs",
            "plans_dir": "docs/engineering/plans",
            "solutions_dir": "docs/solutions",
            "tracker": "github",
            "base_branch": "main",
            "orchestrator_model": DEFAULT_GEMINI_MODELS["standard"],
            "autopilot_runner": "auto",
            "gemini_bin": "agy",
            "gemini_models": dict(DEFAULT_GEMINI_MODELS),
            "claude_models": dict(DEFAULT_CLAUDE_MODELS),
            **scalar_updates,
            "budget": existing_budget,
        }
        preview = _render_frontmatter(merged, body)

    if write:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(preview, encoding="utf-8")
        gitignore = cfg_dir / ".gitignore"
        existing_ignores: list[str] = []
        if gitignore.is_file():
            existing_ignores = gitignore.read_text(encoding="utf-8", errors="replace").splitlines()
        normalized_ignores = {line.strip() for line in existing_ignores if line.strip()}
        for req_entry in ("runs/", "diagnostics/"):
            if req_entry not in normalized_ignores and req_entry.rstrip("/") not in normalized_ignores:
                existing_ignores.append(req_entry)
        gitignore.write_text("\n".join(existing_ignores).rstrip() + "\n", encoding="utf-8")

    return {
        "ok": True,
        "token_profile": tp,
        "output_style": effective_os,
        "communication_style": effective_cs,
        "model_policy": effective_policy,
        "config_path": str(cfg_file),
        "written": bool(write),
        "preview": preview,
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
        assert cfg["token_profile"] == "efficient"
        assert cfg["output_style"] == "standard"
        assert cfg["quality_profile"] == "standard"

        assert normalize_token_profile("low-token") == "low"
        assert normalize_token_profile("LOW_TOKEN") == "low"
        assert normalize_token_profile("strict") == "strict"
        assert normalize_token_profile(None) == "efficient"

        assert normalize_output_style(None) == "standard"
        assert normalize_output_style("") == "standard"
        assert normalize_output_style("normal") == "standard"
        assert normalize_output_style("standard") == "standard"
        assert normalize_output_style("terse") == "terse"
        assert normalize_output_style("lite") == "terse"
        assert normalize_output_style("CONCISE") == "terse"
        assert normalize_output_style("caveman") == "caveman"
        assert normalize_output_style("ultra") == "caveman"
        assert normalize_output_style("unknown") == "standard"

        assert normalize_communication_style(None) == "plain"
        assert normalize_communication_style("") == "plain"
        assert normalize_communication_style("plain") == "plain"
        assert normalize_communication_style("simple") == "plain"
        assert normalize_communication_style("technical") == "technical"
        assert normalize_communication_style("EXPERT") == "technical"
        assert cfg["communication_style"] == "plain"

        low_override = resolve_config(root, token_profile="low-token")
        assert low_override["token_profile"] == "low"
        assert low_override["output_style"] == "terse"
        assert low_override["quality_profile"] == "dev"
        assert low_override["context_max_bytes"] == 6144
        assert low_override["budgets"]["max_worker_dispatches"] == 6

        cave_override = resolve_config(root, token_profile="low-token", output_style="caveman")
        assert cave_override["output_style"] == "caveman"

        init_out = init_config(root, token_profile="low-token", write=True)
        assert init_out["ok"] is True and init_out["written"] is True
        assert init_out["token_profile"] == "low"
        assert init_out["output_style"] == "terse"
        assert (cfg_dir / ".gitignore").is_file()
        gi = (cfg_dir / ".gitignore").read_text(encoding="utf-8")
        assert "runs/" in gi and "diagnostics/" in gi
        cfg_low = resolve_config(root)
        assert cfg_low["token_profile"] == "low"
        assert cfg_low["output_style"] == "terse"
        assert cfg_low["quality_profile"] == "dev"
        assert cfg_low["max_parallel_workers"] == 1
        assert cfg_low["max_cycles"] == 2
        assert cfg_low["learning_policy"] == "off"
        assert cfg_low["ponytail"] == "material-only"
        assert cfg_low["web_comp_policy"] == "skip"
        assert cfg_low["gemini_models"]["standard"] == "my-neon-med"
        assert cfg_low["budgets"]["max_model_escalations"] == 1
        # Switching back to efficient transitions default terse -> standard
        assert resolve_config(root, token_profile="efficient")["output_style"] == "standard"
        init_out_2 = init_config(root, token_profile="low-token", write=True)
        assert init_out_2["preview"] == init_out["preview"]

        # Explicit caveman is persisted and preserved across profile switches
        init_cave = init_config(root, token_profile="efficient", output_style="caveman", write=True)
        assert init_cave["output_style"] == "caveman"
        assert resolve_config(root)["output_style"] == "caveman"
        assert resolve_config(root, token_profile="low")["output_style"] == "caveman"
        # Re-running init_config without output_style preserves explicit non-default caveman
        init_cave_rerun = init_config(root, token_profile="low", write=True)
        assert init_cave_rerun["output_style"] == "caveman"
        assert "output_style: caveman" in init_cave_rerun["preview"]
        assert resolve_config(root)["output_style"] == "caveman"

        tricky = (
            "---\n"
            "# header --- with dashes\n"
            "model_policy: hybrid # inline comment\n"
            "specs_dir: \"[core]/specs\"\n"
            "empty_key:\n"
            "test_commands:\n"
            "  - \"pytest -k \\\"auth: login\\\"\"\n"
            "verification_catalog:\n"
            "  checks:\n"
            "    - id: unit\n"
            "      command: pytest\n"
            "---\n"
            "Body --- still here.\n"
        )
        (cfg_dir / "config.md").write_text(tricky, encoding="utf-8")
        parsed_tricky = parse_frontmatter_mapping(tricky)
        assert parsed_tricky["model_policy"] == "hybrid"
        assert parsed_tricky["specs_dir"] == "[core]/specs"
        assert parsed_tricky["empty_key"] is None
        assert parsed_tricky["test_commands"] == ['pytest -k "auth: login"']
        r1 = init_config(root, token_profile="low", output_style="caveman", write=True)
        r2 = init_config(root, token_profile="low", output_style="caveman", write=True)
        assert r1["preview"] == r2["preview"]
        assert "output_style: caveman" in r2["preview"]
        assert "verification_catalog:\n  checks:\n    - id: unit\n      command: pytest" in r2["preview"]
        assert "# header --- with dashes" in r2["preview"]
        assert "Body --- still here." in r2["preview"]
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
    res.add_argument("--low-token", action="store_true", help="Resolve with low-token profile preset.")
    res.add_argument("--token-profile", choices=["low", "low-token", "efficient", "strict", "from-config"])
    res.add_argument("--output-style", choices=["standard", "terse", "caveman", "from-config"], default=None)
    res.add_argument("--caveman", action="store_true", help="Shorthand for --output-style caveman.")
    res.add_argument("--communication-style", choices=["plain", "technical", "from-config"], default=None)
    res.add_argument("--technical", action="store_true", help="Shorthand for --communication-style technical.")
    initp = sub.add_parser("init-config")
    initp.add_argument("--cwd", type=Path, default=Path("."))
    initp.add_argument("--low-token", action="store_true", help="Initialize or update .gearbox/config.md with low-token mode.")
    initp.add_argument("--token-profile", choices=["low", "low-token", "efficient", "strict"], default="efficient")
    initp.add_argument("--output-style", choices=["standard", "terse", "caveman", "from-config"], default=None)
    initp.add_argument("--caveman", action="store_true", help="Shorthand for --output-style caveman.")
    initp.add_argument("--communication-style", choices=["plain", "technical", "from-config"], default=None)
    initp.add_argument("--technical", action="store_true", help="Shorthand for --communication-style technical.")
    initp.add_argument("--model-policy", help="Optional model_policy to set or preserve.")
    initp.add_argument("--write", action="store_true", help="Write .gearbox/config.md and .gearbox/.gitignore.")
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
        tp = "low" if args.low_token else args.token_profile
        os_arg = "caveman" if args.caveman else args.output_style
        cs_arg = "technical" if args.technical else args.communication_style
        out = resolve_config(args.cwd, args.config, token_profile=tp, output_style=os_arg, communication_style=cs_arg)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "init-config":
        tp = "low" if args.low_token else args.token_profile
        os_arg = "caveman" if args.caveman else args.output_style
        cs_arg = "technical" if args.technical else args.communication_style
        out = init_config(
            args.cwd,
            token_profile=tp,
            model_policy=args.model_policy,
            output_style=os_arg,
            communication_style=cs_arg,
            write=args.write,
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    ap.error("subcommand required: discover | resolve | init-config (or --self-test)")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
