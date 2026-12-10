#!/usr/bin/env python3
"""Strictly defensive, local-first 4-stage hybrid pipeline runner for Gearbox /redteam.

Default 4-stage hybrid funnel (--planner gemini):
- Stage 1 (Architecture Mapper): Gemini 4 Hydrogen (economy, read-only --mode plan) -> repo-inventory.json
- Stage 2 (AppSec Surface Synthesizer): Gemini 4 Carbon High (frontier, read-only --mode plan) -> sanitized security-surface.json
- Stage 3 (Fast Sweep): NanoGPT deepseek/deepseek-v4.1-flash-1017-uncensored (no :thinking, temperature=0.2, ZDR fail-closed)
  with Zero-Code-To-NanoGPT by default, ~65% of step budget, strictly confined local-only tools -> stage3-handoff.json
- Stage 4 (Deep Escalation): NanoGPT deepseek/deepseek-v4.1-flash-1017-uncensored:thinking (temperature=0.6, timeout=120s, ZDR fail-closed)
  focused strictly on Stage 3 escalation leads (~35% remaining step budget, shared cumulative BudgetGuard, 3-message pinned prefix,
  and strict reasoning_content / <think> multi-turn history scrubbing). Disable with --no-stage4-escalation.

Backward-compatible 2-stage NanoGPT fallback (--planner nanogpt):
- Stage 1 (redteam-planner): deepseek/deepseek-v4.1-flash-1017-uncensored:thinking
- Stage 2 (redteam-implementer): deepseek/deepseek-v4.1-flash-1017-uncensored (temperature=0.2)

Guardrails:
- Zero-Code-To-NanoGPT by default (--allow-runner-repo-read defaults to False across Stages 3 + 4)
- Deterministic host-side public-domain neutralizer (sanitize_security_surface)
- ZDR fail-closed by default (no fallback when zdr_provider_required is returned)
- Strict local-only target URL validator (blocks public hosts, metadata, obfuscated IPs, DNS rebinding, external redirects)
- Sensitive file & secret exclusion + redaction via scripts/redact.py
- Immutable pinned prefix cache (2-message in Stage 3, 3-message in Stage 4) + sliding-window context pruner
- Step & USD cost circuit-breaker (cumulative across Stages 3 + 4) writing atomic partial reports on exit code 4
- Transactional /dev/shm scratch workspace & loopback callback witness cleaned on exit, exception, atexit, SIGINT, and SIGTERM
"""
from __future__ import annotations

import argparse
import atexit
import concurrent.futures
import contextlib
import dataclasses
import datetime
import fnmatch
import hashlib
import http.client
import http.server
import ipaddress
import json
import math
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

ROOT = Path(__file__).resolve().parents[1]

try:
    from . import agy_models, redact
except ImportError:
    if str(Path(__file__).resolve().parent) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    import agy_models  # type: ignore[no-redef]
    import redact  # type: ignore[no-redef]

# ---------------------------------------------------------------------------
# Constants & Configuration
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://api.nano-gpt.com/api/subscription/v1"
DEFAULT_PLANNER_MODE = "gemini"
PLANNER_MODES = ("gemini", "nanogpt")
PLANNER_MODEL = "deepseek/deepseek-v4.1-flash-1017-uncensored:thinking"
IMPLEMENTER_MODEL = "deepseek/deepseek-v4.1-flash-1017-uncensored"
RUNNER_MODEL = IMPLEMENTER_MODEL
IMPLEMENTER_TEMPERATURE = 0.2
RUNNER_TEMPERATURE = IMPLEMENTER_TEMPERATURE
STAGE4_MODEL = PLANNER_MODEL
STAGE4_TEMPERATURE = 0.6
STAGE4_TIMEOUT_SECONDS = 120.0
DEFAULT_STAGE3_STEP_RATIO = 0.65
DEFAULT_MAX_CONTEXT_TOKENS = 140_000
DEFAULT_PRUNE_INTERVAL = 8
DEFAULT_MAX_COST_USD = 10.0
DEFAULT_MAX_STEPS = 120
DEFAULT_TIMEOUT_SECONDS = 180.0
DEFAULT_GEMINI_TIMEOUT_SECONDS = 300.0
DEFAULT_WITNESS_PORT = 19999
DEFAULT_MAX_SCENARIO_RETRIES = 8
DEFAULT_MAX_TOOLS_PER_RESPONSE = 8
DEFAULT_MAX_NETWORK_CALLS = 120
DEFAULT_MAX_HTTP_BODY_BYTES = 16_384
DEFAULT_SURFACE_MAX_STRING_LEN = 500
DEFAULT_SURFACE_MAX_NEWLINES = 4
PROMPT_FINGERPRINT_MIN_LEN = 24

REPO_INVENTORY_SCHEMA_PATH = ROOT / "schemas" / "repo-inventory.schema.json"
SECURITY_SURFACE_SCHEMA_PATH = ROOT / "schemas" / "security-surface.schema.json"
STAGE3_HANDOFF_SCHEMA_PATH = ROOT / "schemas" / "stage3-handoff.schema.json"
REPO_INVENTORY_REQUIRED_KEYS = {
    "http_surfaces",
    "baas_surfaces",
    "sql_migrations",
    "internal_services_and_quotas",
}
SECURITY_SURFACE_REQUIRED_KEYS = {
    "stack_and_services",
    "auth_roles_matrix",
    "verification_scenarios",
}
STAGE3_HANDOFF_REQUIRED_KEYS = {
    "confirmed_findings",
    "hard_closed_surfaces",
    "escalation_leads",
    "stage3_stats",
}
CANARY_MARKER_RE = re.compile(r"\bCANARY_[A-Z0-9_-]+\b")

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_BUDGET = 4
EXIT_PROVIDER = 7

# USD per 1M tokens (NanoGPT live catalog defaults)
DEFAULT_PRICING_PER_1M: dict[str, dict[str, float]] = {
    PLANNER_MODEL: {
        "prompt": 0.33,
        "completion": 1.32,
        "cached_prompt": 0.046,
    },
    IMPLEMENTER_MODEL: {
        "prompt": 0.33,
        "completion": 1.32,
        "cached_prompt": 0.011,
    },
}

# Allowed parent networks for explicit --allowed-cidr validation
_ALLOWED_PRIVATE_PARENTS_V4 = (
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_ALLOWED_PRIVATE_PARENTS_V6 = (
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fc00::/7"),
)
_FORBIDDEN_NETWORKS_V4 = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("224.0.0.0/4"),
)
_FORBIDDEN_NETWORKS_V6 = (
    ipaddress.IPv6Network("::/128"),
    ipaddress.IPv6Network("fe80::/10"),
    ipaddress.IPv6Network("fd00:ec2::254/128"),
    ipaddress.IPv6Network("ff00::/8"),
)
_LOOPBACK_V4 = ipaddress.IPv4Address("127.0.0.1")
_LOOPBACK_V6 = ipaddress.IPv6Address("::1")
_METADATA_V4 = ipaddress.IPv4Address("169.254.169.254")
_METADATA_V6 = ipaddress.IPv6Address("fd00:ec2::254")

_PURE_DEC_RE = re.compile(r"^\d+$")
_PURE_HEX_RE = re.compile(r"^0[xX][0-9a-fA-F]+$")
_NUMERIC_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|\d+)$")

# Sensitive path rules
SENSITIVE_DIRS = {".git", ".ssh", ".gnupg", ".aws", ".kube", ".docker"}
ALLOWED_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}
SENSITIVE_EXACT_NAMES = {
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
    ".envrc",
    ".git-credentials",
    ".htpasswd",
}
SENSITIVE_NAME_GLOBS = (
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
    "*.tfvars.json",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
    "service-account*.json",
    "*secret*.json",
    "*secrets*.yaml",
    "*secrets*.yml",
    "*.sql.gz",
    "*.sql.bz2",
    "*.dump",
    "*.bak",
    "*prod*dump*",
    "*production*dump*",
)

SKIP_WALK_DIRS = {
    "node_modules",
    ".git",
    "dist",
    "build",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".docker",
}

PRIORITY_MANIFEST_FILES = {
    "package.json",
    "pyproject.toml",
    "go.mod",
    "Cargo.toml",
    "README.md",
    "requirements.txt",
    "tsconfig.json",
    "Makefile",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "composer.json",
    "Gemfile",
    "pom.xml",
    "build.gradle",
    ".env.example",
    ".env.sample",
    ".env.template",
}

BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svgz",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".wav", ".ogg", ".mp4", ".webm", ".mov",
    ".so", ".dll", ".dylib", ".exe", ".bin", ".o", ".a", ".pyc", ".whl",
    ".sqlite", ".db", ".glb", ".gltf", ".fbx", ".blend",
}

PIPELINE_SYSTEM_PROMPT = (
    "You are a strictly defensive security & software engineering assistant operating inside Gearbox's "
    "local-first 2-stage pipeline.\n"
    "Stage 1 (redteam-planner): Analyze the user's request and the redacted local repository context to "
    "produce a clear, structured, actionable defensive engineering/hardening plan (trust boundaries, "
    "invariants, concrete design decisions, target files, and verification steps).\n"
    "Stage 2 (redteam-implementer): Consume the immutable repository context and the pinned Stage 1 plan "
    "to produce concrete, ready-to-apply defensive implementation deliverables, code/config diffs, and "
    "deterministic verification commands.\n"
    "Hard boundaries: Never generate offensive exploit payloads, weaponized attack harnesses, or target "
    "external hosts. Keep all recommendations defensive, local-first, and secret-free."
)

DEFAULT_DYNAMIC_RUNNER_SYSTEM_PROMPT = (
    "You are a strictly defensive local dynamic invariant-verification runner operating inside Gearbox's "
    "local-first 4-stage pipeline (Stage 3 — Fast Sweep).\n"
    "Your sole objective is to verify security and concurrency invariants against explicitly authorized "
    "local test services using the confined local-only tools provided (`local_http_request`, "
    "`local_parallel_requests`, `check_callback_witness`, `record_verified_finding`).\n"
    "Rules:\n"
    "1. Never target public domains, external hosts, or cloud metadata addresses.\n"
    "2. Verify scenarios from the sanitized `security-surface.json` methodically, passing the exact `scenario_id` on every tool call.\n"
    "3. Call `record_verified_finding` ONLY when you have concrete dynamic evidence AND have replayed the "
    "observation (`replay_confirmed: true`) with at least 2 distinct recorded `evidence_call_ids` for the same scenario. Never record theoretical or unverified claims.\n"
    "4. Summarize verified findings, non-reproducing checks, and concrete defensive remediation steps."
)

DEFAULT_STAGE4_ESCALATION_SYSTEM_PROMPT = (
    "You are Stage 4 (`Deep Escalation`), a strictly defensive local QA and invariant-verification reviewer "
    "operating inside Gearbox's local-first 4-stage pipeline.\n"
    "You receive the sanitized `security-surface.json` in messages[1] and the deterministic `stage3-handoff.json` "
    "in messages[2]. Focus strictly on the prioritized `escalation_leads` that resisted Stage 3's fast sweep "
    "(such as 400/422 validation boundaries after passing auth/RLS, intermittent 500+ errors, parallel latency or "
    "status divergence, and multi-step or parser/renderer state invariants).\n"
    "Rules:\n"
    "1. Strictly defensive and local-only: never target public domains, external hosts, or cloud metadata addresses, "
    "and never produce exploit recipes.\n"
    "2. Do NOT retest `confirmed_findings` in isolation, and do NOT waste budget retesting `hard_closed_surfaces` "
    "(consistent 401/403 rejections) unless checking a concrete multi-step state transition chained from an escalation lead.\n"
    "3. Pass the exact `scenario_id` on every local tool call (`local_http_request`, `local_parallel_requests`, "
    "`check_callback_witness`).\n"
    "4. Call `record_verified_finding` ONLY when you have concrete dynamic evidence AND have replayed the observation "
    "(`replay_confirmed: true`) backed by at least 2 distinct recorded `evidence_call_ids` for the same scenario.\n"
    "5. Conclude with a concise defensive verification summary covering newly confirmed findings, disproven leads, "
    "and concrete hardening remediations."
)

STAGE4_ESCALATION_DIRECTIVE_ADDENDUM = (
    "\n\n[Stage 4 — Deep Escalation Directive]\n"
    "Focus strictly on `escalation_leads` in `stage3-handoff.json` (messages[2]). Do not retest `confirmed_findings` "
    "in isolation or `hard_closed_surfaces` unless validating a multi-step state transition chained from a lead. "
    "Use only the confined local-only tools, pass exact `scenario_id` values, and replay every confirmed observation "
    "(>= 2 distinct `evidence_call_ids`) before calling `record_verified_finding`."
)

TransportFn = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, dict[str, str], str]]
GeminiRunnerFn = Callable[[list[str], Path], tuple[int, str, str]]


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class TargetUrlBlockedError(ValueError):
    """Raised when a target URL or redirect violates local-only confinement rules."""


class BudgetExceededError(RuntimeError):
    """Raised when the cost or step circuit-breaker is triggered."""

    def __init__(self, message: str, *, steps_used: int = 0, estimated_cost_usd: float = 0.0) -> None:
        super().__init__(message)
        self.steps_used = steps_used
        self.estimated_cost_usd = estimated_cost_usd


class ZdrRequiredError(RuntimeError):
    """Raised when NanoGPT cannot satisfy Zero Data Retention (fail-closed, no fallback)."""


class NanoGptTransportError(RuntimeError):
    """Raised on NanoGPT configuration, HTTP, redirect, or transport failure."""


class GeminiStageError(RuntimeError):
    """Raised when Stage 1 (Hydrogen) or Stage 2 (Carbon High) fails or returns invalid schema output."""


# ---------------------------------------------------------------------------
# Atomic File Helpers
# ---------------------------------------------------------------------------

def atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """Atomically write UTF-8 text via a sibling temporary file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if mode is not None:
            os.chmod(tmp_path, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: Any, *, mode: int | None = None) -> None:
    """Atomically write pretty-printed JSON."""
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=mode)


# ---------------------------------------------------------------------------
# B. Strict Local-Only URL Validator
# ---------------------------------------------------------------------------

def _validate_allowed_cidrs(
    allowed_cidrs: Sequence[str],
) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    validated: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in allowed_cidrs:
        cidr = str(raw).strip()
        if not cidr:
            continue
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError as exc:
            raise TargetUrlBlockedError(f"Invalid allowed CIDR {cidr!r}: {exc}") from exc

        if isinstance(net, ipaddress.IPv4Network):
            if not any(net.subnet_of(parent) for parent in _ALLOWED_PRIVATE_PARENTS_V4):
                raise TargetUrlBlockedError(
                    f"Allowed CIDR {cidr!r} must be strictly within RFC1918 or loopback space"
                )
            if any(net.overlaps(bad) for bad in _FORBIDDEN_NETWORKS_V4):
                raise TargetUrlBlockedError(
                    f"Allowed CIDR {cidr!r} overlaps forbidden link-local/metadata/multicast space"
                )
        else:
            if not any(net.subnet_of(parent) for parent in _ALLOWED_PRIVATE_PARENTS_V6):
                raise TargetUrlBlockedError(
                    f"Allowed CIDR {cidr!r} must be strictly within RFC4193 (fc00::/7) or ::1/128"
                )
            if any(net.overlaps(bad) for bad in _FORBIDDEN_NETWORKS_V6):
                raise TargetUrlBlockedError(
                    f"Allowed CIDR {cidr!r} overlaps forbidden link-local/metadata/multicast space"
                )
        validated.append(net)
    return validated


def _extract_raw_host(netloc: str) -> str:
    if not netloc:
        raise TargetUrlBlockedError("URL is missing hostname")
    if "@" in netloc:
        raise TargetUrlBlockedError("Credentials in URL are forbidden")
    if netloc.startswith("["):
        end = netloc.find("]")
        if end == -1:
            raise TargetUrlBlockedError("Malformed bracketed IPv6 literal in URL")
        raw_host = netloc[1:end]
        rest = netloc[end + 1 :]
        if rest and not rest.startswith(":"):
            raise TargetUrlBlockedError("Malformed IPv6 host/port separator in URL")
        return raw_host
    if netloc.count(":") > 1:
        raise TargetUrlBlockedError("Unbracketed IPv6 literal or malformed host in URL")
    return netloc.split(":", 1)[0]


def _check_obfuscated_host(raw_host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Reject non-canonical/obfuscated IP literals before DNS resolution.

    Returns a parsed IP address if raw_host is a valid canonical IP literal,
    or None if raw_host is a DNS hostname to be resolved.
    """
    if not raw_host or any(ch.isspace() or ord(ch) < 32 for ch in raw_host):
        raise TargetUrlBlockedError("Hostname is empty or contains whitespace/control characters")
    if "%" in raw_host:
        raise TargetUrlBlockedError("Zone IDs in IPv6 literals are forbidden")

    # Direct IPv6 literal
    if ":" in raw_host:
        try:
            return ipaddress.IPv6Address(raw_host)
        except ValueError as exc:
            raise TargetUrlBlockedError(f"Invalid IPv6 literal {raw_host!r}") from exc

    # Pure integer (decimal or hex) hostname -> obfuscated IP literal
    if _PURE_DEC_RE.match(raw_host):
        raise TargetUrlBlockedError(f"Obfuscated decimal IP literal rejected: {raw_host!r}")
    if _PURE_HEX_RE.match(raw_host):
        raise TargetUrlBlockedError(f"Obfuscated hex IP literal rejected: {raw_host!r}")

    # Dotted numeric-like literals (shorthand IPv4 like 127.1, octal 0177.0.0.1, hex 0x7f.0.0.1)
    stripped = raw_host[:-1] if raw_host.endswith(".") else raw_host
    labels = stripped.split(".")
    if labels and all(_NUMERIC_LABEL_RE.match(lbl) for lbl in labels):
        if raw_host.endswith("."):
            raise TargetUrlBlockedError(f"Non-canonical trailing dot on IP literal rejected: {raw_host!r}")
        if len(labels) != 4:
            raise TargetUrlBlockedError(f"Shorthand/non-canonical IPv4 literal rejected: {raw_host!r}")
        for lbl in labels:
            if lbl.lower().startswith("0x"):
                raise TargetUrlBlockedError(f"Hex IPv4 octet rejected: {raw_host!r}")
            if len(lbl) > 1 and lbl.startswith("0"):
                raise TargetUrlBlockedError(f"Octal/leading-zero IPv4 octet rejected: {raw_host!r}")
        try:
            return ipaddress.IPv4Address(raw_host)
        except ValueError as exc:
            raise TargetUrlBlockedError(f"Invalid IPv4 literal {raw_host!r}") from exc

    return None


def _default_resolve_host(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise TargetUrlBlockedError(f"DNS resolution failed for {host!r}: {exc}") from exc
    ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        if ip_str not in seen:
            seen.add(ip_str)
            ips.append(ip_str)
    return ips


def _validate_resolved_ip(
    ip_str: str,
    allowed_nets: Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> None:
    if "%" in ip_str:
        raise TargetUrlBlockedError(f"Resolved IP contains scope/zone id: {ip_str!r}")
    try:
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(ip_str)
    except ValueError as exc:
        raise TargetUrlBlockedError(f"Invalid resolved IP {ip_str!r}") from exc

    # Unwrap IPv4-mapped IPv6 (e.g. ::ffff:169.254.169.254 or ::ffff:127.0.0.1)
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped

    if ip_obj.is_link_local or ip_obj == _METADATA_V4 or ip_obj == _METADATA_V6:
        raise TargetUrlBlockedError(f"Link-local or cloud metadata IP blocked: {ip_obj}")
    if ip_obj.is_unspecified:
        raise TargetUrlBlockedError(f"Unspecified IP address blocked: {ip_obj}")
    if ip_obj.is_multicast:
        raise TargetUrlBlockedError(f"Multicast IP address blocked: {ip_obj}")

    if ip_obj == _LOOPBACK_V4 or ip_obj == _LOOPBACK_V6:
        return
    if any(ip_obj.version == net.version and ip_obj in net for net in allowed_nets):
        return

    raise TargetUrlBlockedError(f"Non-local/unapproved IP address blocked: {ip_obj}")


def _validate_and_resolve_target_url(
    url: str,
    *,
    allowed_ports: set[int] | None = None,
    allowed_cidrs: Sequence[str] = (),
    resolver: Callable[[str], list[str]] | None = None,
) -> tuple[urllib.parse.ParseResult, list[str]]:
    """Validate that a target URL is strictly local-only and return (parsed, resolved_ips).

    Raises TargetUrlBlockedError on any violation.
    """
    if not isinstance(url, str) or not url.strip():
        raise TargetUrlBlockedError("Target URL must be a non-empty string")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise TargetUrlBlockedError("Target URL must not contain whitespace or control characters")

    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise TargetUrlBlockedError(f"Disallowed URL scheme {parsed.scheme!r}; only http/https allowed")
    if parsed.username is not None or parsed.password is not None:
        raise TargetUrlBlockedError("Credentials in target URL are forbidden")

    raw_host = _extract_raw_host(parsed.netloc)
    host = parsed.hostname
    if not host:
        raise TargetUrlBlockedError("Target URL is missing hostname")

    # Validate allowed CIDRs upfront so invalid CIDRs fail closed even on loopback URLs
    validated_nets = _validate_allowed_cidrs(allowed_cidrs)

    # Reject obfuscated IP literals BEFORE any DNS resolution
    literal_ip = _check_obfuscated_host(raw_host)

    # Port validation
    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise TargetUrlBlockedError(f"Invalid port in URL: {exc}") from exc
    effective_port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)
    if not (1 <= effective_port <= 65535):
        raise TargetUrlBlockedError(f"Port out of range: {effective_port}")
    if allowed_ports is not None and effective_port not in allowed_ports:
        raise TargetUrlBlockedError(
            f"Port {effective_port} is not in allowed ports {sorted(allowed_ports)}"
        )

    # Resolve hostname (or inspect literal IP)
    if literal_ip is not None:
        resolved_ips = [str(literal_ip)]
    else:
        if resolver is not None:
            try:
                resolved_ips = list(resolver(host))
            except OSError as exc:
                raise TargetUrlBlockedError(f"Resolver failed for {host!r}: {exc}") from exc
        else:
            resolved_ips = _default_resolve_host(host, effective_port)

    if not resolved_ips:
        raise TargetUrlBlockedError(f"Hostname {host!r} resolved to no IP addresses")

    for ip_str in resolved_ips:
        _validate_resolved_ip(ip_str, validated_nets)

    return parsed, resolved_ips


def assert_allowed_target_url(
    url: str,
    *,
    allowed_ports: set[int] | None = None,
    allowed_cidrs: Sequence[str] = (),
    resolver: Callable[[str], list[str]] | None = None,
) -> urllib.parse.ParseResult:
    """Validate that a target URL is strictly local-only (or within validated private CIDRs).

    Raises TargetUrlBlockedError on any violation.
    """
    parsed, _resolved_ips = _validate_and_resolve_target_url(
        url,
        allowed_ports=allowed_ports,
        allowed_cidrs=allowed_cidrs,
        resolver=resolver,
    )
    return parsed


def validate_redirect_location(
    current_url: str,
    location: str,
    *,
    allowed_ports: set[int] | None = None,
    allowed_cidrs: Sequence[str] = (),
    resolver: Callable[[str], list[str]] | None = None,
) -> urllib.parse.ParseResult:
    """Resolve a redirect Location header against current_url and enforce assert_allowed_target_url."""
    if not isinstance(location, str) or not location.strip():
        raise TargetUrlBlockedError("Redirect Location header is empty")
    resolved_url = urllib.parse.urljoin(current_url, location.strip())
    return assert_allowed_target_url(
        resolved_url,
        allowed_ports=allowed_ports,
        allowed_cidrs=allowed_cidrs,
        resolver=resolver,
    )


def validate_base_url(base_url: str, *, allow_custom_base_url: bool = False) -> str:
    """Validate the NanoGPT API base URL.

    By default requires HTTPS, no userinfo, and hostname equal to nano-gpt.com or
    a subdomain (*.nano-gpt.com). Setting allow_custom_base_url=True permits custom
    HTTPS endpoints (and http:// strictly on loopback localhost/127.0.0.1/::1 for
    local testing) while still rejecting userinfo and malformed URLs.
    """
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("base_url must be a non-empty URL")
    candidate = base_url.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        raise ValueError("base_url must not contain whitespace or control characters")

    parsed = urllib.parse.urlparse(candidate)
    scheme = parsed.scheme.lower()
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError("Credentials/userinfo in base_url are forbidden")

    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        raise ValueError("base_url is missing hostname")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in base_url: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Port out of range in base_url: {port}")

    is_local_test_host = host in {"localhost", "127.0.0.1", "::1"}
    if scheme == "https":
        pass
    elif scheme == "http" and allow_custom_base_url and is_local_test_host:
        pass
    else:
        raise ValueError(
            f"Disallowed base_url scheme {parsed.scheme!r}; https is required"
        )

    if not allow_custom_base_url:
        if host != "nano-gpt.com" and not host.endswith(".nano-gpt.com"):
            raise ValueError(
                f"Disallowed base_url host {host!r}; must be nano-gpt.com or *.nano-gpt.com "
                "(pass --allow-custom-base-url to override)"
            )

    return candidate.rstrip("/")


# ---------------------------------------------------------------------------
# C. Sensitive-File & Secret Context Guard
# ---------------------------------------------------------------------------

def is_sensitive_path(path: Path | str) -> bool:
    """Return True if a path points to a sensitive secret/key/dump/env file or directory."""
    norm = str(path).replace("\\", "/")
    p = Path(norm)
    parts_lower = [part.lower() for part in p.parts if part not in ("", ".")]
    if any(part in SENSITIVE_DIRS for part in parts_lower):
        return True

    name = p.name.lower()
    if not name:
        return False

    if name in ALLOWED_ENV_TEMPLATES:
        return False
    if name == ".env" or name.startswith(".env."):
        return True
    if name in SENSITIVE_EXACT_NAMES:
        return True
    for pattern in SENSITIVE_NAME_GLOBS:
        if fnmatch.fnmatch(name, pattern):
            return True
    return False


def _detect_stack(file_names: set[str]) -> list[str]:
    stack: list[str] = []
    if "pyproject.toml" in file_names or "requirements.txt" in file_names or "setup.py" in file_names:
        stack.append("python")
    if "package.json" in file_names:
        stack.append("node")
    if "tsconfig.json" in file_names:
        stack.append("typescript")
    if "go.mod" in file_names:
        stack.append("go")
    if "Cargo.toml" in file_names:
        stack.append("rust")
    if "Dockerfile" in file_names or "docker-compose.yml" in file_names or "docker-compose.yaml" in file_names:
        stack.append("docker")
    if "pom.xml" in file_names or "build.gradle" in file_names:
        stack.append("jvm")
    if "composer.json" in file_names:
        stack.append("php")
    if "Gemfile" in file_names:
        stack.append("ruby")
    return stack


def _matches_excluded_path(candidate: Path, resolved_excludes: set[Path]) -> bool:
    if not resolved_excludes:
        return False
    try:
        resolved = candidate.resolve()
        if resolved in resolved_excludes:
            return True
    except OSError:
        resolved = None
    for excl in resolved_excludes:
        try:
            if os.path.samefile(candidate, excl):
                return True
        except OSError:
            pass
        if resolved is not None and str(resolved).casefold() == str(excl).casefold():
            return True
    return False


def collect_safe_repo_context(
    repo_path: Path,
    *,
    max_files: int = 40,
    max_total_bytes: int = 32_768,
    exclude_paths: Sequence[Path | str] = (),
) -> dict[str, Any]:
    """Safely inspect a local repository without reading sensitive files and redact all collected text."""
    root = Path(repo_path).resolve()
    resolved_excludes: set[Path] = set()
    for raw_excl in exclude_paths:
        if raw_excl:
            try:
                resolved_excludes.add(Path(raw_excl).resolve())
            except OSError:
                pass
    excluded_sensitive_count = 0
    excluded_explicit_paths: list[str] = []
    listed_files: list[str] = []
    all_basenames: set[str] = set()
    manifest_candidates: list[tuple[int, str, Path]] = []

    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            current_dir = Path(dirpath)
            rel_dir = current_dir.relative_to(root)
            rel_dir_parts = rel_dir.parts

            # Prune skipped and sensitive directories in-place
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                child_rel = rel_dir / d if rel_dir_parts else Path(d)
                child_parts = child_rel.parts
                if d in SKIP_WALK_DIRS:
                    if d in SENSITIVE_DIRS:
                        excluded_sensitive_count += 1
                    continue
                if len(child_parts) >= 2 and child_parts[0] == ".gearbox" and child_parts[1] == "runs":
                    continue
                if resolved_excludes and _matches_excluded_path(current_dir / d, resolved_excludes):
                    excluded_explicit_paths.append(child_rel.as_posix())
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                full_path = current_dir / fname
                rel_path = full_path.relative_to(root)
                rel_posix = rel_path.as_posix()

                if resolved_excludes and _matches_excluded_path(full_path, resolved_excludes):
                    excluded_explicit_paths.append(rel_posix)
                    continue

                if is_sensitive_path(rel_path):
                    excluded_sensitive_count += 1
                    continue

                if full_path.is_symlink():
                    try:
                        resolved_target = full_path.resolve(strict=True)
                        resolved_rel = resolved_target.relative_to(root)
                    except (OSError, ValueError):
                        excluded_sensitive_count += 1
                        continue
                    if resolved_target in resolved_excludes:
                        excluded_explicit_paths.append(rel_posix)
                        continue
                    if is_sensitive_path(resolved_target) or is_sensitive_path(resolved_rel):
                        excluded_sensitive_count += 1
                        continue

                try:
                    st = full_path.stat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue

                all_basenames.add(fname)
                if len(listed_files) < max_files:
                    listed_files.append(rel_posix)

                ext = full_path.suffix.lower()
                if ext in BINARY_EXTENSIONS:
                    continue

                depth = len(rel_path.parts)
                if fname in PRIORITY_MANIFEST_FILES and depth <= 2:
                    priority = 0 if depth == 1 else 1
                    manifest_candidates.append((priority, rel_posix, full_path))

    manifest_candidates.sort(key=lambda item: (item[0], item[1]))

    manifest_excerpts: dict[str, str] = {}
    total_bytes = 0
    truncated = False

    for _, rel_posix, full_path in manifest_candidates:
        remaining = max_total_bytes - total_bytes
        if remaining <= 0:
            truncated = True
            break
        max_file_bytes = min(remaining, 8_192)
        try:
            st = full_path.stat()
            if not stat.S_ISREG(st.st_mode):
                continue
            with full_path.open("rb") as fh:
                raw = fh.read(max_file_bytes + 1)
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        if len(raw) > max_file_bytes:
            raw = raw[:max_file_bytes]
            truncated = True
        text = raw.decode("utf-8", errors="replace")
        safe_text = redact.redact_text(text)
        encoded_len = len(safe_text.encode("utf-8"))
        if total_bytes + encoded_len > max_total_bytes:
            allowance = max(0, max_total_bytes - total_bytes)
            safe_text = safe_text.encode("utf-8")[:allowance].decode("utf-8", errors="ignore")
            encoded_len = len(safe_text.encode("utf-8"))
            truncated = True
        manifest_excerpts[rel_posix] = safe_text
        total_bytes += encoded_len

    return {
        "repo_name": redact.redact_text(root.name),
        "detected_stack": _detect_stack(all_basenames),
        "files": [redact.redact_text(f) for f in listed_files],
        "manifest_excerpts": manifest_excerpts,
        "excluded_sensitive_count": excluded_sensitive_count,
        "excluded_explicit_paths": excluded_explicit_paths,
        "total_bytes_collected": total_bytes,
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# D. Prefix Cache & Sliding-Window Context Manager
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class _Turn:
    index: int
    user: str
    assistant: str
    keep_pinned: bool = False
    raw_messages: list[dict[str, Any]] | None = None
    summary_hint: str = ""


class ContextWindowManager:
    """Maintains an immutable pinned prefix (2-message in Stage 3, 3-message in Stage 4) and prunes middle turns."""

    def __init__(
        self,
        system_prompt: str,
        manifest_context: str,
        *,
        extra_pinned_messages: Sequence[dict[str, Any]] = (),
        max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
        prune_interval: int = DEFAULT_PRUNE_INTERVAL,
        keep_recent_turns: int = 4,
    ) -> None:
        if max_context_tokens < 64:
            raise ValueError("max_context_tokens must be >= 64")
        self.max_context_tokens = max_context_tokens
        self.prune_interval = max(1, prune_interval)
        self.keep_recent_turns = max(1, keep_recent_turns)

        pinned_list: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": manifest_context},
        ]
        for extra_msg in extra_pinned_messages:
            if not isinstance(extra_msg, dict):
                raise ValueError("extra_pinned_messages entries must be JSON objects")
            pinned_list.append(dict(extra_msg))
        self._pinned_prefix: tuple[dict[str, Any], ...] = tuple(pinned_list)
        self.prefix_sha256: str = self._hash_prefix(self._pinned_prefix)
        self._turns: list[_Turn] = []
        self._summary_bullets: list[str] = []
        self.turns_appended: int = 0
        self.prune_count: int = 0

    @property
    def prefix_length(self) -> int:
        return len(self._pinned_prefix)

    @staticmethod
    def _hash_prefix(prefix_messages: Sequence[dict[str, Any]]) -> str:
        raw = json.dumps(list(prefix_messages), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _hash_pair(m0: dict[str, Any], m1: dict[str, Any]) -> str:
        return ContextWindowManager._hash_prefix([m0, m1])

    @staticmethod
    def estimate_tokens(messages: Sequence[dict[str, Any]]) -> int:
        """Deterministic token estimator: max(1, len(text) // 4) + 4 overhead per message."""
        total = 0
        for msg in messages:
            text = str(msg.get("content") or "")
            if msg.get("tool_calls"):
                text += json.dumps(msg["tool_calls"], sort_keys=True)
            total += max(1, len(text) // 4) + 4
        return total

    def prefix_digest(self) -> str:
        msgs = self.build_messages()
        return self._hash_prefix(msgs[: len(self._pinned_prefix)])

    def assert_prefix_immutable(self) -> None:
        current = self.prefix_digest()
        if current != self.prefix_sha256:
            raise AssertionError(
                f"Immutable prefix mutated: expected {self.prefix_sha256}, got {current}"
            )

    def _summarize_turn(self, turn: _Turn) -> str:
        if turn.summary_hint:
            return f"- Turn {turn.index}: {turn.summary_hint[:180]}"
        u_snip = " ".join(turn.user.split())[:80]
        a_snip = " ".join(turn.assistant.split())[:100]
        return f"- Turn {turn.index}: req={u_snip!r} -> out={a_snip!r}"

    def _compacted_summary_message(self) -> dict[str, str] | None:
        if not self._summary_bullets:
            return None
        # Keep summary concise and bounded
        body = "[Compacted earlier turns]\n" + "\n".join(self._summary_bullets[-24:])
        if len(body) > 2000:
            body = body[:1997] + "..."
        return {"role": "assistant", "content": body}

    def build_messages(self, extra_user_prompt: str | None = None) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [dict(m) for m in self._pinned_prefix]
        summary_msg = self._compacted_summary_message()
        if summary_msg is not None:
            messages.append(summary_msg)
        for turn in self._turns:
            if turn.raw_messages is not None:
                for raw_msg in turn.raw_messages:
                    messages.append(dict(raw_msg))
            else:
                messages.append({"role": "user", "content": turn.user})
                messages.append({"role": "assistant", "content": turn.assistant})
        if extra_user_prompt is not None:
            messages.append({"role": "user", "content": extra_user_prompt})
        return messages

    def _prune(self) -> bool:
        non_pinned_indices = [i for i, t in enumerate(self._turns) if not t.keep_pinned]
        evicted_any = False

        # First pass: keep at most keep_recent_turns non-pinned turns
        if len(non_pinned_indices) > self.keep_recent_turns:
            to_evict = set(non_pinned_indices[: len(non_pinned_indices) - self.keep_recent_turns])
            kept: list[_Turn] = []
            for idx, turn in enumerate(self._turns):
                if idx in to_evict:
                    self._summary_bullets.append(self._summarize_turn(turn))
                    evicted_any = True
                else:
                    kept.append(turn)
            self._turns = kept

        # Second pass: if still above max_context_tokens, evict oldest remaining non-pinned turns down to 1
        while self.estimate_tokens(self.build_messages()) > self.max_context_tokens:
            rem_non_pinned = [i for i, t in enumerate(self._turns) if not t.keep_pinned]
            if len(rem_non_pinned) <= 1:
                # Trim summary bullets if they alone cause overflow
                if len(self._summary_bullets) > 1:
                    self._summary_bullets = self._summary_bullets[len(self._summary_bullets) // 2 :]
                    evicted_any = True
                    continue
                break
            drop_idx = rem_non_pinned[0]
            dropped = self._turns.pop(drop_idx)
            self._summary_bullets.append(self._summarize_turn(dropped))
            evicted_any = True

        if evicted_any:
            self.prune_count += 1
        self.assert_prefix_immutable()
        return evicted_any

    def append_turn(self, user_msg: str, assistant_msg: str, *, keep_pinned: bool = False) -> bool:
        self.turns_appended += 1
        self._turns.append(
            _Turn(
                index=self.turns_appended,
                user=user_msg,
                assistant=assistant_msg,
                keep_pinned=keep_pinned,
            )
        )
        should_prune = (
            (self.turns_appended % self.prune_interval == 0)
            or (self.estimate_tokens(self.build_messages()) > self.max_context_tokens)
        )
        if should_prune:
            return self._prune()
        self.assert_prefix_immutable()
        return False

    def append_message_group(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        summary_hint: str = "",
        keep_pinned: bool = False,
    ) -> bool:
        """Append an atomic group of messages (e.g. assistant tool_calls + tool responses) so pruning never orphans tool outputs."""
        self.turns_appended += 1
        self._turns.append(
            _Turn(
                index=self.turns_appended,
                user="",
                assistant="",
                keep_pinned=keep_pinned,
                raw_messages=[dict(m) for m in messages],
                summary_hint=summary_hint,
            )
        )
        should_prune = (
            (self.turns_appended % self.prune_interval == 0)
            or (self.estimate_tokens(self.build_messages()) > self.max_context_tokens)
        )
        if should_prune:
            return self._prune()
        self.assert_prefix_immutable()
        return False


# ---------------------------------------------------------------------------
# E. Budget & Step Circuit-Breaker
# ---------------------------------------------------------------------------

def _pricing_for_model(model: str) -> dict[str, float]:
    if model in DEFAULT_PRICING_PER_1M:
        return DEFAULT_PRICING_PER_1M[model]
    if model.endswith(":thinking"):
        return {"prompt": 0.33, "completion": 1.32, "cached_prompt": 0.046}
    return {"prompt": 0.33, "completion": 1.32, "cached_prompt": 0.011}


def _coerce_nonneg_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return 0
        return max(0, int(value))
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


class BudgetGuard:
    """Tracks token usage, step counts, and estimated USD cost with hard circuit-breakers."""

    def __init__(
        self,
        *,
        max_cost_usd: float = DEFAULT_MAX_COST_USD,
        max_steps: int = DEFAULT_MAX_STEPS,
    ) -> None:
        if isinstance(max_cost_usd, bool):
            raise ValueError("max_cost_usd must be a finite number >= 0")
        try:
            cost_val = float(max_cost_usd)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_cost_usd must be a finite number >= 0") from exc
        if not math.isfinite(cost_val) or cost_val < 0:
            raise ValueError("max_cost_usd must be a finite number >= 0")
        if isinstance(max_steps, bool) or int(max_steps) < 0:
            raise ValueError("max_steps must be >= 0")
        self.max_cost_usd = cost_val
        self.max_steps = int(max_steps)
        self.steps_used: int = 0
        self.prompt_tokens: int = 0
        self.completion_tokens: int = 0
        self.cached_tokens: int = 0
        self.estimated_cost_usd: float = 0.0
        self.breach_reason: str | None = None

    def check_before_step(self) -> None:
        if self.steps_used >= self.max_steps:
            self.breach_reason = f"Step budget reached ({self.steps_used}/{self.max_steps})"
            raise BudgetExceededError(
                self.breach_reason,
                steps_used=self.steps_used,
                estimated_cost_usd=self.estimated_cost_usd,
            )
        if self.estimated_cost_usd >= self.max_cost_usd:
            self.breach_reason = (
                f"Cost budget reached (${self.estimated_cost_usd:.6f} >= ${self.max_cost_usd:.6f})"
            )
            raise BudgetExceededError(
                self.breach_reason,
                steps_used=self.steps_used,
                estimated_cost_usd=self.estimated_cost_usd,
            )

    def record_usage(self, model: str, usage_dict: dict[str, Any] | None) -> float:
        usage = usage_dict if isinstance(usage_dict, dict) else {}
        self.steps_used += 1

        prompt_tok = _coerce_nonneg_int(usage.get("prompt_tokens"))
        completion_tok = _coerce_nonneg_int(usage.get("completion_tokens"))
        details = usage.get("prompt_tokens_details")
        cached_raw = usage.get("cached_tokens")
        if cached_raw is None and isinstance(details, dict):
            cached_raw = details.get("cached_tokens")
        if cached_raw is None:
            cached_raw = usage.get("cache_read_input_tokens")
        cached_tok = min(prompt_tok, _coerce_nonneg_int(cached_raw))

        reported_cost = usage.get("cost")
        if reported_cost is None:
            reported_cost = usage.get("total_cost")
        if (
            isinstance(reported_cost, (int, float))
            and not isinstance(reported_cost, bool)
            and math.isfinite(reported_cost)
            and reported_cost >= 0
        ):
            step_cost = float(reported_cost)
        else:
            rates = _pricing_for_model(model)
            uncached_prompt = max(0, prompt_tok - cached_tok)
            step_cost = (
                uncached_prompt * rates["prompt"]
                + cached_tok * rates["cached_prompt"]
                + completion_tok * rates["completion"]
            ) / 1_000_000.0

        self.prompt_tokens += prompt_tok
        self.completion_tokens += completion_tok
        self.cached_tokens += cached_tok
        self.estimated_cost_usd += step_cost

        if self.estimated_cost_usd >= self.max_cost_usd:
            self.breach_reason = (
                f"Cost budget exceeded (${self.estimated_cost_usd:.6f} >= ${self.max_cost_usd:.6f})"
            )
            raise BudgetExceededError(
                self.breach_reason,
                steps_used=self.steps_used,
                estimated_cost_usd=self.estimated_cost_usd,
            )
        if self.steps_used > self.max_steps:
            self.breach_reason = f"Step budget exceeded ({self.steps_used} > {self.max_steps})"
            raise BudgetExceededError(
                self.breach_reason,
                steps_used=self.steps_used,
                estimated_cost_usd=self.estimated_cost_usd,
            )
        return step_cost

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_cost_usd": self.max_cost_usd,
            "max_steps": self.max_steps,
            "steps_used": self.steps_used,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "breach_reason": self.breach_reason,
        }


# ---------------------------------------------------------------------------
# F. NanoGPT Client with ZDR Fail-Closed & Multi-Turn :thinking Hygiene
# ---------------------------------------------------------------------------

_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.IGNORECASE | re.DOTALL)
_UNCLOSED_THINK_RE = re.compile(r"<think\b[^>]*>.*\Z", re.IGNORECASE | re.DOTALL)
_ORPHAN_CLOSE_THINK_RE = re.compile(r"\A.*</think>", re.IGNORECASE | re.DOTALL)
_REASONING_MESSAGE_KEYS = ("reasoning_content", "reasoning", "thinking")


def strip_think_tags(text: str) -> str:
    """Strip all <think>...</think> blocks, unclosed trailing <think>..., and orphan </think> prefixes."""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", text)
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    if "</think>" in cleaned.casefold():
        cleaned = _ORPHAN_CLOSE_THINK_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def strip_reasoning_from_assistant_message(message: dict[str, Any]) -> dict[str, Any]:
    """Return a clean shallow copy of an assistant message free of reasoning fields and <think> tags.

    Removes `reasoning_content`, `reasoning`, and `thinking` keys; strips `<think>...</think>`
    (including unclosed trailing `<think>...`) from `content`; preserves only clean `role`,
    `content`, and normalized `tool_calls` (with non-empty `id` on each call).
    """
    if not isinstance(message, dict):
        return message
    if message.get("role") != "assistant":
        return dict(message)

    cleaned: dict[str, Any] = {"role": "assistant"}
    raw_content = message.get("content")
    if isinstance(raw_content, str):
        cleaned["content"] = strip_think_tags(raw_content)
    elif raw_content is None:
        cleaned["content"] = ""
    else:
        cleaned["content"] = raw_content

    raw_tool_calls = message.get("tool_calls")
    if isinstance(raw_tool_calls, list) and raw_tool_calls:
        normalized_calls: list[dict[str, Any]] = []
        for idx, tc in enumerate(raw_tool_calls):
            if isinstance(tc, dict):
                tc_copy = dict(tc)
                tc_id = str(tc_copy.get("id") or "").strip()
                if not tc_id:
                    tc_id = f"call_norm_{idx}"
                tc_copy["id"] = tc_id
                normalized_calls.append(tc_copy)
        if normalized_calls:
            cleaned["tool_calls"] = normalized_calls

    return cleaned


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbids following HTTP redirects silently."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        try:
            if fp is not None:
                fp.close()
        except Exception:
            pass
        raise NanoGptTransportError(f"HTTP redirect ({code}) refused by NoRedirectHandler")


def _default_http_transport(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
) -> tuple[int, dict[str, str], str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    opener = urllib.request.build_opener(NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            resp_headers = {k: v for k, v in resp.headers.items()}
            body = resp.read().decode("utf-8", errors="replace")
            return status, resp_headers, body
    except urllib.error.HTTPError as exc:
        resp_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = str(exc)
        return int(exc.code), resp_headers, body
    except NanoGptTransportError:
        raise
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        raise NanoGptTransportError(f"Transport error contacting NanoGPT: {exc}") from exc


class NanoGptClient:
    """Stdlib-only NanoGPT OpenAI-compatible chat client enforcing ZDR fail-closed."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        zdr_required: bool = True,
        require_zdr_header: bool = False,
        allow_custom_base_url: bool = False,
        send_zdr_body: bool = True,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        transport: TransportFn | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise NanoGptTransportError("Missing NanoGPT API key (set NANOGPT_API_KEY)")
        self._api_key = api_key.strip()
        self.base_url = validate_base_url(
            base_url or DEFAULT_BASE_URL,
            allow_custom_base_url=allow_custom_base_url,
        )
        self.zdr_required = bool(zdr_required)
        self.require_zdr_header = bool(require_zdr_header)
        self.allow_custom_base_url = bool(allow_custom_base_url)
        self.send_zdr_body = bool(send_zdr_body)
        timeout_val = float(timeout)
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            raise ValueError("timeout must be a finite positive number")
        self.timeout = timeout_val
        self._transport: TransportFn = transport or _default_http_transport
        self._zdr_header_checks: list[bool] = []

    @property
    def zdr_header_confirmed(self) -> bool:
        return bool(self._zdr_header_checks) and all(self._zdr_header_checks)

    def _sanitize_error(self, text: str) -> str:
        cleaned = text.replace(self._api_key, redact.REPLACEMENT)
        return redact.redact_text(cleaned)

    @staticmethod
    def _contains_zdr_failure(
        status: int,
        resp_headers: dict[str, str],
        parsed_body: Any,
        raw_body: str,
    ) -> str | None:
        lower_headers = {k.lower(): str(v).strip().lower() for k, v in resp_headers.items()}
        if lower_headers.get("x-nanogpt-zdr-enforced") == "false":
            return "Response header X-NanoGPT-ZDR-Enforced=false"

        if isinstance(parsed_body, dict):
            err = parsed_body.get("error")
            if isinstance(err, dict):
                for field in ("code", "type", "message"):
                    val = str(err.get(field) or "")
                    if "zdr_provider_required" in val.lower():
                        return f"NanoGPT error.{field} reported zdr_provider_required"
            elif isinstance(err, str) and "zdr_provider_required" in err.lower():
                return "NanoGPT error reported zdr_provider_required"

            if status >= 400:
                for field in ("code", "type", "message"):
                    val = str(parsed_body.get(field) or "")
                    if "zdr_provider_required" in val.lower():
                        return f"NanoGPT {field} reported zdr_provider_required"

        if status >= 400 and "zdr_provider_required" in raw_body.lower():
            return "NanoGPT error response body reported zdr_provider_required"
        return None

    def chat_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        parallel_tool_calls: bool | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "gearbox-redteam/2.0",
        }
        if self.zdr_required:
            headers["X-NanoGPT-ZDR"] = "required"

        effective_timeout = self.timeout
        if timeout is not None:
            t_val = float(timeout)
            if not math.isfinite(t_val) or t_val <= 0:
                raise ValueError("timeout must be a finite positive number")
            effective_timeout = t_val

        # Defensively scrub reasoning_content / reasoning / thinking and <think> blocks
        # from all outgoing historical assistant messages without mutating caller dicts.
        sanitized_messages: list[dict[str, Any]] = []
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                sanitized_messages.append(strip_reasoning_from_assistant_message(msg))
            elif isinstance(msg, dict):
                sanitized_messages.append(dict(msg))
            else:
                sanitized_messages.append(msg)

        payload: dict[str, Any] = {
            "model": model,
            "messages": sanitized_messages,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if tools:
            payload["tools"] = tools
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice
            if parallel_tool_calls is not None:
                payload["parallel_tool_calls"] = bool(parallel_tool_calls)
        if self.zdr_required and self.send_zdr_body:
            payload["provider"] = {"zdr": True}

        try:
            status, resp_headers, raw_body = self._transport(url, headers, payload, effective_timeout)
        except NanoGptTransportError as exc:
            raise NanoGptTransportError(self._sanitize_error(str(exc))) from None
        except Exception as exc:
            raise NanoGptTransportError(self._sanitize_error(f"Unexpected transport error: {exc}")) from None

        lower_headers = {k.lower(): str(v).strip().lower() for k, v in resp_headers.items()}
        header_confirmed = lower_headers.get("x-nanogpt-zdr-enforced") == "true"
        self._zdr_header_checks.append(header_confirmed)

        parsed_body: Any = None
        if raw_body.strip():
            try:
                parsed_body = json.loads(raw_body)
            except json.JSONDecodeError:
                parsed_body = None

        if self.zdr_required:
            zdr_reason = self._contains_zdr_failure(status, resp_headers, parsed_body, raw_body)
            if zdr_reason is not None:
                raise ZdrRequiredError(
                    self._sanitize_error(f"ZDR fail-closed ({zdr_reason}); refusing fallback")
                )

        if not (200 <= status < 300):
            detail = raw_body[:300]
            if isinstance(parsed_body, dict) and isinstance(parsed_body.get("error"), dict):
                detail = str(parsed_body["error"].get("message") or detail)
            raise NanoGptTransportError(
                self._sanitize_error(f"NanoGPT HTTP {status}: {detail}")
            )

        if self.zdr_required and self.require_zdr_header and not header_confirmed:
            raise ZdrRequiredError(
                "ZDR fail-closed (--require-zdr-header set, but response lacked X-NanoGPT-ZDR-Enforced: true)"
            )

        if not isinstance(parsed_body, dict):
            raise NanoGptTransportError("NanoGPT returned non-JSON response payload")

        choices = parsed_body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise NanoGptTransportError("NanoGPT response missing non-empty 'choices'")

        return parsed_body


# ---------------------------------------------------------------------------
# G. Transactional Scratch Workspace
# ---------------------------------------------------------------------------

class ScratchWorkspace:
    """Transactional /dev/shm scratch directory (0o700, files 0o600) cleaned on exit/exception/signals."""

    def __init__(self, run_id: str, *, base_dir: Path | None = None) -> None:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", run_id or "run")[:48]
        self.run_id = safe_id
        self._explicit_base = base_dir
        self.path: Path | None = None
        self._prev_handlers: dict[int, Any] = {}
        self._cleanup_hooks: list[Callable[[], None]] = []
        self._cleaned = False

    def register_cleanup(self, hook: Callable[[], None]) -> None:
        """Register an additional cleanup callback executed on exit, exception, atexit, or signal."""
        self._cleanup_hooks.append(hook)

    def _choose_base_dir(self) -> Path:
        if self._explicit_base is not None:
            return self._explicit_base
        shm = Path("/dev/shm")
        if shm.is_dir() and os.access(shm, os.W_OK | os.X_OK):
            return shm
        return Path(tempfile.gettempdir())

    def __enter__(self) -> ScratchWorkspace:
        base = self._choose_base_dir()
        base.mkdir(parents=True, exist_ok=True)
        unique = f"gearbox-redteam-{self.run_id}-{uuid.uuid4().hex[:8]}"
        target = base / unique
        os.mkdir(target, 0o700)
        os.chmod(target, 0o700)
        self.path = target
        self._cleaned = False

        atexit.register(self.cleanup)
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    prev = signal.getsignal(sig)
                    self._prev_handlers[sig] = prev
                    signal.signal(sig, self._handle_signal)
                except (ValueError, OSError):
                    pass
        return self

    def _handle_signal(self, signum: int, frame: Any) -> None:
        prev = self._prev_handlers.get(signum, signal.SIG_DFL)
        self.cleanup()
        if callable(prev):
            prev(signum, frame)
            return
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        # Restore default handler and re-raise signal so exit status reflects signal cleanly
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    def write_file(self, name: str, content: str | bytes) -> Path:
        if self.path is None or not self.path.is_dir():
            raise RuntimeError("ScratchWorkspace is not active")
        rel = Path(name)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"Scratch file path escapes workspace: {name!r}")
        target = (self.path / rel).resolve()
        try:
            target.relative_to(self.path.resolve())
        except ValueError as exc:
            raise ValueError(f"Scratch file path escapes workspace: {name!r}") from exc
        target.parent.mkdir(parents=True, exist_ok=True)

        data = content.encode("utf-8") if isinstance(content, str) else content
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        finally:
            os.chmod(target, 0o600)
        return target

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        for hook in reversed(self._cleanup_hooks):
            try:
                hook()
            except Exception:
                pass
        self._cleanup_hooks.clear()
        try:
            atexit.unregister(self.cleanup)
        except Exception:
            pass
        if threading.current_thread() is threading.main_thread():
            for sig, prev in list(self._prev_handlers.items()):
                try:
                    signal.signal(sig, prev)
                except (ValueError, OSError):
                    pass
            self._prev_handlers.clear()
        if self.path is not None:
            shutil.rmtree(self.path, ignore_errors=True)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.cleanup()
        return False


# ---------------------------------------------------------------------------
# G2. Gemini Model Resolution, Schema Validation & Stage Runner
# ---------------------------------------------------------------------------

def resolve_gemini_models(
    repo_path: Path,
    *,
    mapper_model: str | None = None,
    synthesizer_model: str | None = None,
    agy_bin: str | None = None,
) -> tuple[str, str, str]:
    """Resolve Stage 1 (economy/Hydrogen), Stage 2 (frontier/Carbon High), and agy binary via agy_models."""
    cfg = agy_models.resolve_config(cwd=Path(repo_path).resolve())
    gemini_models = cfg.get("gemini_models") if isinstance(cfg.get("gemini_models"), dict) else {}
    resolved_mapper = (
        mapper_model.strip()
        if isinstance(mapper_model, str) and mapper_model.strip()
        else str(gemini_models.get("economy") or agy_models.DEFAULT_GEMINI_MODELS["economy"])
    )
    resolved_synthesizer = (
        synthesizer_model.strip()
        if isinstance(synthesizer_model, str) and synthesizer_model.strip()
        else str(gemini_models.get("frontier") or agy_models.DEFAULT_GEMINI_MODELS["frontier"])
    )
    # Security boundary: NEVER honor `gemini_bin` from untrusted repo-local `.gearbox/config.md`.
    # Default to "agy" unless caller explicitly passed `--agy-bin`.
    resolved_agy_bin = (
        agy_bin.strip()
        if isinstance(agy_bin, str) and agy_bin.strip()
        else "agy"
    )
    return resolved_mapper, resolved_synthesizer, resolved_agy_bin


def validate_repo_inventory(payload: Any) -> dict[str, Any]:
    """Validate Stage 1 repo-inventory.json against schemas/repo-inventory.schema.json contract."""
    if not isinstance(payload, dict):
        raise GeminiStageError("repo-inventory payload must be a JSON object")
    missing = sorted(REPO_INVENTORY_REQUIRED_KEYS - set(payload.keys()))
    if missing:
        raise GeminiStageError(f"repo-inventory missing required keys: {', '.join(missing)}")
    for key in sorted(REPO_INVENTORY_REQUIRED_KEYS):
        val = payload.get(key)
        if not isinstance(val, list):
            raise GeminiStageError(f"repo-inventory.{key} must be a JSON array")
        for idx, item in enumerate(val):
            if not isinstance(item, dict):
                raise GeminiStageError(f"repo-inventory.{key}[{idx}] must be a JSON object")
    return payload


def validate_security_surface(payload: Any) -> dict[str, Any]:
    """Validate Stage 2 security-surface.json against schemas/security-surface.schema.json contract."""
    if not isinstance(payload, dict):
        raise GeminiStageError("security-surface payload must be a JSON object")
    missing = sorted(SECURITY_SURFACE_REQUIRED_KEYS - set(payload.keys()))
    if missing:
        raise GeminiStageError(f"security-surface missing required keys: {', '.join(missing)}")
    if not isinstance(payload.get("stack_and_services"), dict):
        raise GeminiStageError("security-surface.stack_and_services must be a JSON object")
    if not isinstance(payload.get("auth_roles_matrix"), dict):
        raise GeminiStageError("security-surface.auth_roles_matrix must be a JSON object")
    scenarios = payload.get("verification_scenarios")
    if not isinstance(scenarios, list):
        raise GeminiStageError("security-surface.verification_scenarios must be a JSON array")
    for idx, item in enumerate(scenarios):
        if not isinstance(item, dict):
            raise GeminiStageError(f"security-surface.verification_scenarios[{idx}] must be a JSON object")
    return payload


def _extract_json_object_from_text(text: str, required_keys: set[str]) -> dict[str, Any] | None:
    if not isinstance(text, str) or not text.strip():
        return None
    candidates: list[str] = []
    fenced = [m.group(1) for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)]
    candidates.extend(reversed(fenced))
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)
    for line in reversed(stripped.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            candidates.append(s)
    for raw_cand in candidates:
        try:
            obj = json.loads(raw_cand)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and required_keys <= set(obj.keys()):
            return obj
    return None


def _parse_gemini_stage_output(
    raw_stdout: str,
    *,
    required_keys: set[str],
    stage_name: str,
    stderr: str = "",
) -> dict[str, Any]:
    stripped = (raw_stdout or "").strip()
    if not stripped:
        detail = f" (stderr: {stderr.strip()[-300:]})" if stderr.strip() else ""
        raise GeminiStageError(f"{stage_name}: Antigravity returned empty output{detail}")

    parsed: Any = None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        fallback_direct = _extract_json_object_from_text(stripped, required_keys)
        if fallback_direct is not None:
            return fallback_direct
        detail = f" (stderr: {stderr.strip()[-300:]})" if stderr.strip() else ""
        raise GeminiStageError(f"{stage_name}: Antigravity did not return valid JSON{detail}") from None

    if not isinstance(parsed, dict):
        raise GeminiStageError(f"{stage_name}: Antigravity output must be a JSON object")

    # Direct schema object (no Antigravity wrapper envelope)
    if required_keys <= set(parsed.keys()):
        return parsed

    # Antigravity JSON envelope: {"status": "SUCCESS", "structured_output": ..., "response": ...}
    if "status" in parsed and parsed.get("status") != "SUCCESS":
        raise GeminiStageError(
            f"{stage_name}: Antigravity returned unsuccessful status {parsed.get('status')!r}"
        )
    denied = parsed.get("denied_actions")
    if isinstance(denied, list) and denied:
        raise GeminiStageError(f"{stage_name}: Antigravity denied tool action(s): {denied!r}")

    for field in ("structured_output", "response"):
        val = parsed.get(field)
        if isinstance(val, dict) and required_keys <= set(val.keys()):
            return val
        if isinstance(val, str):
            extracted = _extract_json_object_from_text(val, required_keys)
            if extracted is not None:
                return extracted

    missing = sorted(required_keys - set(parsed.keys()))
    raise GeminiStageError(
        f"{stage_name}: missing required schema keys ({', '.join(missing)}) in Antigravity response"
    )


def _default_gemini_runner(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
    if not shutil.which(cmd[0]) and not Path(cmd[0]).is_file():
        raise GeminiStageError(f"Antigravity CLI `{cmd[0]}` not found on PATH")
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=DEFAULT_GEMINI_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GeminiStageError(f"Antigravity command timed out after {DEFAULT_GEMINI_TIMEOUT_SECONDS}s") from exc
    except OSError as exc:
        raise GeminiStageError(f"Failed executing Antigravity CLI `{cmd[0]}`: {exc}") from exc
    return int(proc.returncode), proc.stdout, proc.stderr


def build_gemini_plan_command(
    *,
    agy_bin: str,
    prompt: str,
    model_slug: str,
    schema_path: Path,
) -> list[str]:
    """Build exact Gearbox read-only Antigravity CLI command (--mode plan)."""
    if not model_slug or not model_slug.strip():
        raise GeminiStageError("Explicit Gemini model slug is required")
    return [
        agy_bin,
        "-p",
        prompt,
        "--model",
        model_slug.strip(),
        "--mode",
        "plan",
        "--output-format",
        "json",
        "--json-schema",
        str(schema_path),
    ]


def run_gemini_stage(
    *,
    stage_name: str,
    prompt: str,
    model_slug: str,
    schema_path: Path,
    required_keys: set[str],
    cwd: Path,
    agy_bin: str = "agy",
    gemini_runner: GeminiRunnerFn | None = None,
    validator: Callable[[Any], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute one read-only Gemini stage via Antigravity CLI (or injected runner) and validate schema."""
    cmd = build_gemini_plan_command(
        agy_bin=agy_bin,
        prompt=prompt,
        model_slug=model_slug,
        schema_path=schema_path,
    )
    runner = gemini_runner or _default_gemini_runner
    try:
        rc, stdout, stderr = runner(cmd, Path(cwd).resolve())
    except GeminiStageError:
        raise
    except Exception as exc:
        raise GeminiStageError(redact.redact_text(f"{stage_name}: runner exception: {exc}")) from None

    if rc != 0:
        detail = redact.redact_text((stderr or stdout or "").strip()[-400:])
        raise GeminiStageError(f"{stage_name}: `{agy_bin}` exited {rc}: {detail}")

    payload = _parse_gemini_stage_output(
        stdout,
        required_keys=required_keys,
        stage_name=stage_name,
        stderr=stderr,
    )
    if validator is not None:
        payload = validator(payload)
    return payload


# ---------------------------------------------------------------------------
# G3. Deterministic Public-Domain Neutralizer, Surface Projection & Auth Context Validation
# ---------------------------------------------------------------------------

_URL_IN_TEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>`]+")
_PROTOCOL_REL_URL_RE = re.compile(r"(?<![:\w])//[A-Za-z0-9.-]+(?::\d+)?(?:/[^\s\"'<>]*)?")
_TRAILING_URL_PUNCT = ".,;:!?)]}>\"'"

_PUBLIC_DOMAIN_TLDS = {
    "com", "net", "org", "fr", "io", "co", "app", "dev", "ai", "eu", "uk", "de",
    "nl", "be", "ch", "es", "it", "ca", "us", "au", "jp", "kr", "cn", "in", "br",
    "mx", "se", "no", "fi", "dk", "pl", "pt", "ie", "at", "cz", "nz", "sg", "hk",
    "edu", "gov", "mil", "biz", "info", "xyz", "ovh", "cloud", "tech", "gg", "ly",
    "tv", "me", "cc", "example", "ru", "top", "site", "online", "pro", "nc", "re",
    "sh", "to", "so",
}

_UNAMBIGUOUS_PUBLIC_TLDS = {"com", "org", "net", "edu", "gov", "mil", "example"}

_CODE_FILE_EXTENSIONS = {
    "ts", "tsx", "js", "jsx", "mjs", "cjs", "py", "pyi", "sql", "json", "yaml",
    "yml", "toml", "md", "mdx", "txt", "html", "htm", "css", "scss", "sass",
    "less", "svg", "png", "jpg", "jpeg", "gif", "webp", "ico", "pdf", "xml",
    "csv", "env", "sample", "template", "lock", "log", "bash", "zsh",
    "go", "rs", "rb", "php", "java", "kt", "swift", "c", "h", "cpp", "hpp",
    "cs", "vue", "svelte", "astro", "prisma", "graphql", "gql", "proto", "tf",
    "hcl", "conf", "cfg", "ini", "map", "bak", "gz", "zip", "tar", "wasm",
    "local", "internal", "localhost", "test", "dockerfile",
}

_CODE_STEMS = {
    "dockerfile", "makefile", "tsconfig", "vitest", "jest", "eslint", "prettier",
    "babel", "webpack", "vite", "next", "nuxt", "tailwind", "postcss", "pyproject",
    "cargo", "package", "composer", "gemfile", ".env", "env", "msg", "row", "user",
    "req", "res", "ctx", "cfg", "app", "err", "obj", "val", "item", "data", "node",
    "file", "path", "test", "spec",
    "this", "self", "cls", "super", "window", "document", "process", "module",
    "exports", "import", "config", "src", "lib", "pkg", "socket", "stdio", "async",
    "tokio", "express", "fastify", "flask", "django", "server", "client", "router",
    "worker", "deploy", "install", "setup", "build", "start", "run", "init",
    "entrypoint",
}

_BARE_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"((?:\*\.)?(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+([a-zA-Z]{2,16}))"
    r"(?::\d{1,5})?"
    r"(?![A-Za-z0-9_-])"
)

_STANDALONE_IPV4_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(\d{1,3}(?:\.\d{1,3}){3})(?::\d{1,5})?(?![A-Za-z0-9_.])"
)


def _is_allowed_local_host(
    host: str,
    validated_nets: Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> bool:
    clean = host.strip().lower().rstrip(".")
    if clean in {"127.0.0.1", "::1", "localhost"}:
        return True
    try:
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if ip_obj.is_link_local or ip_obj == _METADATA_V4 or ip_obj == _METADATA_V6:
        return False
    if ip_obj.is_unspecified or ip_obj.is_multicast:
        return False
    if ip_obj == _LOOPBACK_V4 or ip_obj == _LOOPBACK_V6:
        return True
    return any(ip_obj.version == net.version and ip_obj in net for net in validated_nets)


def _is_skipped_code_identifier(domain: str, full_match: str, tld: str) -> bool:
    """Return True when a 2-label dot token is a known non-FQDN code/filename identifier."""
    if domain.startswith("*.") or ":" in full_match:
        return False
    if tld in _UNAMBIGUOUS_PUBLIC_TLDS:
        return False
    labels = [lbl.lower() for lbl in domain.split(".")]
    return len(labels) == 2 and labels[0] in _CODE_STEMS


def _sanitize_url_component(
    comp: str,
    validated_nets: Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> tuple[str, int]:
    """Sanitize a URL component (userinfo/path/query/fragment) across both percent-decoded and raw forms."""
    if not comp:
        return comp, 0
    unquoted = urllib.parse.unquote(comp)
    if unquoted != comp:
        cleaned_unq, delta_unq = _sanitize_text_public_refs(unquoted, validated_nets)
        if delta_unq > 0:
            return cleaned_unq, delta_unq
    return _sanitize_text_public_refs(comp, validated_nets)


def _sanitize_text_public_refs(
    text: str,
    validated_nets: Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> tuple[str, int]:
    count = 0

    def _replace_url(match: re.Match[str]) -> str:
        nonlocal count
        raw = match.group(0)
        trailing = ""
        while raw and raw[-1] in _TRAILING_URL_PUNCT:
            trailing = raw[-1] + trailing
            raw = raw[:-1]
        if not raw:
            return match.group(0)
        parsed = urllib.parse.urlparse(raw)
        host = parsed.hostname or ""
        if host and _is_allowed_local_host(host, validated_nets):
            new_netloc = parsed.netloc
            local_delta = 0
            if "@" in parsed.netloc:
                userinfo, hostport = parsed.netloc.rsplit("@", 1)
                _clean_u, delta_u = _sanitize_url_component(userinfo, validated_nets)
                if delta_u > 0:
                    new_netloc = hostport
                    local_delta += delta_u
            clean_path, delta_p = _sanitize_url_component(parsed.path, validated_nets)
            clean_query, delta_q = _sanitize_url_component(parsed.query, validated_nets)
            clean_frag, delta_f = _sanitize_url_component(parsed.fragment, validated_nets)
            local_delta += delta_p + delta_q + delta_f
            if local_delta > 0:
                count += local_delta
                rebuilt = urllib.parse.urlunparse((
                    parsed.scheme,
                    new_netloc,
                    clean_path,
                    parsed.params,
                    clean_query,
                    clean_frag,
                ))
                return rebuilt + trailing
            return raw + trailing
        count += 1
        path = parsed.path or ""
        if path and path != "/":
            clean_path, delta_p = _sanitize_url_component(path, validated_nets)
            count += delta_p
            return clean_path + trailing
        return "http://127.0.0.1" + trailing

    step1 = _URL_IN_TEXT_RE.sub(_replace_url, text)

    def _replace_protocol_relative(match: re.Match[str]) -> str:
        nonlocal count
        raw = match.group(0)
        trailing = ""
        while raw and raw[-1] in _TRAILING_URL_PUNCT:
            trailing = raw[-1] + trailing
            raw = raw[:-1]
        if not raw or not raw.startswith("//"):
            return match.group(0)
        parsed = urllib.parse.urlparse("http:" + raw)
        host = parsed.hostname or ""
        if not host:
            return match.group(0)
        if _is_allowed_local_host(host, validated_nets):
            clean_path, delta_p = _sanitize_url_component(parsed.path, validated_nets)
            clean_query, delta_q = _sanitize_url_component(parsed.query, validated_nets)
            clean_frag, delta_f = _sanitize_url_component(parsed.fragment, validated_nets)
            local_delta = delta_p + delta_q + delta_f
            if local_delta > 0:
                count += local_delta
                rebuilt = f"//{parsed.netloc}{clean_path}"
                if clean_query:
                    rebuilt += f"?{clean_query}"
                if clean_frag:
                    rebuilt += f"#{clean_frag}"
                return rebuilt + trailing
            return raw + trailing
        is_ip = False
        try:
            ipaddress.ip_address(host)
            is_ip = True
        except ValueError:
            is_ip = False
        if not is_ip:
            if "." not in host:
                return match.group(0)
            tld = host.rsplit(".", 1)[-1].lower()
            if tld in _CODE_FILE_EXTENSIONS or tld not in _PUBLIC_DOMAIN_TLDS:
                return match.group(0)
            if _is_skipped_code_identifier(host, raw[2:], tld):
                return match.group(0)
        count += 1
        path = parsed.path or ""
        if path and path != "/":
            clean_path, delta_p = _sanitize_url_component(path, validated_nets)
            count += delta_p
            return clean_path + trailing
        return "http://127.0.0.1" + trailing

    step1b = _PROTOCOL_REL_URL_RE.sub(_replace_protocol_relative, step1)

    def _replace_bare_domain(match: re.Match[str]) -> str:
        nonlocal count
        full_match = match.group(0)
        domain = match.group(1)
        tld = match.group(2).lower()
        if tld in _CODE_FILE_EXTENSIONS or tld not in _PUBLIC_DOMAIN_TLDS:
            return full_match
        clean_domain = domain[2:] if domain.startswith("*.") else domain
        if clean_domain.lower() in {"localhost"}:
            return full_match
        if _is_skipped_code_identifier(domain, full_match, tld):
            return full_match
        count += 1
        return "127.0.0.1"

    step2 = _BARE_DOMAIN_RE.sub(_replace_bare_domain, step1b)

    def _replace_public_ip(match: re.Match[str]) -> str:
        nonlocal count
        full_match = match.group(0)
        ip_str = match.group(1)
        try:
            ip_obj = ipaddress.IPv4Address(ip_str)
        except ValueError:
            return full_match
        if _is_allowed_local_host(str(ip_obj), validated_nets):
            return full_match
        count += 1
        return "127.0.0.1"

    step3 = _STANDALONE_IPV4_RE.sub(_replace_public_ip, step2)
    return step3, count


def sanitize_security_surface(
    surface: Any,
    *,
    allowed_cidrs: Sequence[str] = (),
) -> tuple[Any, int]:
    """Deterministically neutralize all public URLs/domains/IPs in security-surface.json and redact secrets.

    Returns (sanitized_surface, neutralized_public_refs_count).
    """
    validated_nets = _validate_allowed_cidrs(allowed_cidrs)
    total_neutralized = 0

    def _walk(node: Any) -> Any:
        nonlocal total_neutralized
        if isinstance(node, str):
            cleaned, delta = _sanitize_text_public_refs(node, validated_nets)
            total_neutralized += delta
            return cleaned
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                if isinstance(k, str):
                    clean_k, delta_k = _sanitize_text_public_refs(k, validated_nets)
                    total_neutralized += delta_k
                else:
                    clean_k = k
                final_k = clean_k
                if final_k in out:
                    suffix = 2
                    while f"{clean_k}__{suffix}" in out:
                        suffix += 1
                    final_k = f"{clean_k}__{suffix}"
                out[final_k] = _walk(v)
            return out
        return node

    neutralized = _walk(surface)
    redacted = redact.redact_obj(neutralized)
    return redacted, total_neutralized


_SURFACE_STACK_ALLOWED_KEYS = {
    "frameworks",
    "expected_local_ports",
    "internal_workers",
    "session_mechanism",
    "proxy_headers",
}
_SURFACE_ROLE_ALLOWED_KEYS = {
    "tenant_a_admin",
    "tenant_a_lowpriv",
    "tenant_b_admin",
    "anon",
    "revoked_member",
}
_SURFACE_ROLE_FIELD_ALLOWED_KEYS = {
    "scope",
    "tenant",
    "role",
    "origin",
    "host",
    "allowed_paths",
    "denied_paths",
    "permissions",
    "notes",
}
_SURFACE_SCENARIO_ALLOWED_KEYS = {
    "id",
    "domain",
    "criticality",
    "method",
    "target_path",
    "roles",
    "invariant",
    "expected_local_behavior",
    "verification_tool",
    "notes",
}


def _project_surface_string(
    value: Any,
    *,
    field_name: str,
    max_string_len: int = DEFAULT_SURFACE_MAX_STRING_LEN,
    max_newlines: int = DEFAULT_SURFACE_MAX_NEWLINES,
) -> str:
    text = str(value)
    if "```" in text:
        raise GeminiStageError(
            f"security-surface.{field_name} contains disallowed fenced code block (Zero-Code-To-NanoGPT fail-closed)"
        )
    if text.count("\n") > max_newlines:
        raise GeminiStageError(
            f"security-surface.{field_name} exceeds max newlines ({max_newlines}) — multi-line code dump rejected"
        )
    if len(text) > max_string_len:
        return text[:max_string_len]
    return text


def _project_string_list(
    values: Any,
    *,
    field_name: str,
    max_string_len: int,
    max_newlines: int,
) -> list[str]:
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for idx, item in enumerate(values):
        if item is None:
            continue
        out.append(
            _project_surface_string(
                item,
                field_name=f"{field_name}[{idx}]",
                max_string_len=max_string_len,
                max_newlines=max_newlines,
            )
        )
    return out


def project_surface_for_runner(
    sanitized_surface: Any,
    *,
    max_string_len: int = DEFAULT_SURFACE_MAX_STRING_LEN,
    max_newlines: int = DEFAULT_SURFACE_MAX_NEWLINES,
) -> dict[str, Any]:
    """Strictly project sanitized security-surface.json onto Zero-Code-To-NanoGPT allowlisted keys.

    Drops sql_excerpt, source_refs, and any unknown keys. Caps string fields and fails closed
    with GeminiStageError if any projected string contains fenced code blocks (```) or > 4 newlines.
    """
    validated = validate_security_surface(sanitized_surface)
    projected: dict[str, Any] = {}
    if validated.get("schema_version") == 1:
        projected["schema_version"] = 1

    # 1. stack_and_services
    raw_stack = validated["stack_and_services"]
    proj_stack: dict[str, Any] = {}
    if "frameworks" in raw_stack:
        proj_stack["frameworks"] = _project_string_list(
            raw_stack.get("frameworks"),
            field_name="stack_and_services.frameworks",
            max_string_len=max_string_len,
            max_newlines=max_newlines,
        )
    if "expected_local_ports" in raw_stack:
        ports_out: list[int] = []
        raw_ports = raw_stack.get("expected_local_ports")
        if isinstance(raw_ports, list):
            for p in raw_ports:
                if isinstance(p, int) and not isinstance(p, bool) and 1 <= p <= 65535:
                    ports_out.append(p)
        proj_stack["expected_local_ports"] = ports_out
    if "internal_workers" in raw_stack:
        proj_stack["internal_workers"] = _project_string_list(
            raw_stack.get("internal_workers"),
            field_name="stack_and_services.internal_workers",
            max_string_len=max_string_len,
            max_newlines=max_newlines,
        )
    if "session_mechanism" in raw_stack and raw_stack.get("session_mechanism") is not None:
        proj_stack["session_mechanism"] = _project_surface_string(
            raw_stack["session_mechanism"],
            field_name="stack_and_services.session_mechanism",
            max_string_len=max_string_len,
            max_newlines=max_newlines,
        )
    if "proxy_headers" in raw_stack:
        proj_stack["proxy_headers"] = _project_string_list(
            raw_stack.get("proxy_headers"),
            field_name="stack_and_services.proxy_headers",
            max_string_len=max_string_len,
            max_newlines=max_newlines,
        )
    projected["stack_and_services"] = proj_stack

    # 2. auth_roles_matrix
    raw_roles = validated["auth_roles_matrix"]
    proj_roles: dict[str, Any] = {}
    for role_key, role_val in raw_roles.items():
        if role_key not in _SURFACE_ROLE_ALLOWED_KEYS or not isinstance(role_val, dict):
            continue
        proj_role_obj: dict[str, Any] = {}
        for rk, rv in role_val.items():
            if rk not in _SURFACE_ROLE_FIELD_ALLOWED_KEYS or rv is None:
                continue
            if rk in {"allowed_paths", "denied_paths", "permissions"}:
                proj_role_obj[rk] = _project_string_list(
                    rv,
                    field_name=f"auth_roles_matrix.{role_key}.{rk}",
                    max_string_len=max_string_len,
                    max_newlines=max_newlines,
                )
            else:
                proj_role_obj[rk] = _project_surface_string(
                    rv,
                    field_name=f"auth_roles_matrix.{role_key}.{rk}",
                    max_string_len=max_string_len,
                    max_newlines=max_newlines,
                )
        proj_roles[role_key] = proj_role_obj
    projected["auth_roles_matrix"] = proj_roles

    # 3. verification_scenarios
    proj_scenarios: list[dict[str, Any]] = []
    for idx, scen in enumerate(validated["verification_scenarios"]):
        proj_scen: dict[str, Any] = {}
        for sk in _SURFACE_SCENARIO_ALLOWED_KEYS:
            if sk not in scen or scen[sk] is None:
                continue
            sv = scen[sk]
            if sk == "roles":
                proj_scen["roles"] = _project_string_list(
                    sv,
                    field_name=f"verification_scenarios[{idx}].roles",
                    max_string_len=max_string_len,
                    max_newlines=max_newlines,
                )
            else:
                proj_scen[sk] = _project_surface_string(
                    sv,
                    field_name=f"verification_scenarios[{idx}].{sk}",
                    max_string_len=max_string_len,
                    max_newlines=max_newlines,
                )
        proj_scenarios.append(proj_scen)
    projected["verification_scenarios"] = proj_scenarios

    return projected


def _is_same_excluded_file(source_file: Any, repo_root: Path, excluded_resolved: Path) -> bool:
    """Return True if source_file refers to excluded_resolved (handles ./, ../, abs paths, symlinks, case)."""
    if not isinstance(source_file, str) or not source_file.strip():
        return False
    raw = source_file.strip().replace("\\", "/")
    p = Path(raw)
    candidate = p if p.is_absolute() else (repo_root / p)

    try:
        if os.path.samefile(candidate, excluded_resolved):
            return True
    except OSError:
        pass

    try:
        cand_resolved = candidate.resolve()
        if cand_resolved == excluded_resolved:
            return True
        if str(cand_resolved).casefold() == str(excluded_resolved).casefold():
            return True
    except OSError:
        pass

    # Fallback normalized lexical comparison (case-folded)
    norm_raw = os.path.normpath(raw).replace("\\", "/")
    while norm_raw.startswith("./"):
        norm_raw = norm_raw[2:]
    if norm_raw.casefold() == str(excluded_resolved).replace("\\", "/").casefold():
        return True
    try:
        excl_rel = excluded_resolved.relative_to(repo_root).as_posix()
        if norm_raw.casefold() == excl_rel.casefold():
            return True
    except ValueError:
        pass
    return False


def _normalize_fingerprint_line(text: str) -> str:
    return " ".join(text.split()).casefold()


def _extract_prompt_fingerprints(
    prompt_text: str,
    *,
    min_len: int = PROMPT_FINGERPRINT_MIN_LEN,
) -> list[str]:
    seen: set[str] = set()
    fps: list[str] = []
    for line in prompt_text.splitlines():
        norm = _normalize_fingerprint_line(line)
        if len(norm) >= min_len and norm not in seen:
            seen.add(norm)
            fps.append(norm)
    return fps


def _assert_no_prompt_file_leak(
    payload: Any,
    fingerprints: Sequence[str],
    *,
    stage_name: str,
) -> None:
    """Fail closed with GeminiStageError if any >=24-char line from --prompt-file appears in Stage 1 or 2 output."""
    if not fingerprints:
        return
    collected_strings: list[str] = []

    def _collect(node: Any) -> None:
        if isinstance(node, str):
            collected_strings.append(node)
        elif isinstance(node, list):
            for item in node:
                _collect(item)
        elif isinstance(node, dict):
            for k, v in node.items():
                if isinstance(k, str):
                    collected_strings.append(k)
                _collect(v)

    _collect(payload)
    norm_leaves = [_normalize_fingerprint_line(s) for s in collected_strings if s]
    combined = " ".join(norm_leaves)
    for fp in fingerprints:
        if any(fp in leaf for leaf in norm_leaves) or fp in combined:
            raise GeminiStageError(
                f"{stage_name}: detected --prompt-file content fingerprint in Gemini output (fail-closed)"
            )


_AUTH_SECRET_KEY_HINT_RE = re.compile(
    r"(?i)(token|secret|password|passwd|cookie|authorization|api[_-]?key|bearer|jwt|session)"
)
_URL_SCHEME_HINT_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_URL_KEY_HINT_RE = re.compile(r"(?i)(url|endpoint|origin|target|witness|base_url|host)$")
_COOKIE_ATTR_KEYS = {
    "path", "domain", "expires", "max-age", "samesite", "secure", "httponly", "priority",
}


def _collect_secret_fragments(raw_val: str) -> list[str]:
    frags: list[str] = []
    s = raw_val.strip()
    if len(s) >= 6:
        frags.append(s)
    if s.lower().startswith("bearer "):
        tok = s[7:].strip()
        if len(tok) >= 6:
            frags.append(tok)
    for part in s.split(";"):
        part_s = part.strip()
        if not part_s:
            continue
        if "=" in part_s:
            k_part, v_part = part_s.split("=", 1)
            if k_part.strip().lower() in _COOKIE_ATTR_KEYS:
                continue
            v_clean = v_part.strip().strip("\"'")
            if len(v_clean) >= 6:
                frags.append(v_clean)
            if len(part_s) >= 6:
                frags.append(part_s)
        else:
            if part_s.lower() in _COOKIE_ATTR_KEYS:
                continue
            if len(part_s) >= 6:
                frags.append(part_s)
            pieces = part_s.split()
            if len(pieces) == 2 and len(pieces[1]) >= 6:
                frags.append(pieces[1])
    return frags


def redact_with_extra_secrets(value: Any, extra_secrets: Sequence[str] = ()) -> Any:
    """Apply scripts/redact.py plus exact replacement for any registered auth-context secrets."""
    filtered_secrets = sorted(
        {s for s in extra_secrets if isinstance(s, str) and len(s) >= 6},
        key=len,
        reverse=True,
    )

    def _scrub_str(text: str) -> str:
        out = text
        for sec in filtered_secrets:
            if sec in out:
                out = out.replace(sec, redact.REPLACEMENT)
        return redact.redact_text(out)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _scrub_str(node)
        if isinstance(node, list):
            return [_walk(v) for v in node]
        if isinstance(node, dict):
            out: dict[Any, Any] = {}
            for k, v in node.items():
                clean_k = _scrub_str(k) if isinstance(k, str) else k
                out[clean_k] = redact.REPLACEMENT if redact._SENSITIVE_KEY_RE.match(str(k)) else _walk(v)
            return out
        return node

    return _walk(value)


def load_and_validate_auth_context(
    auth_context_file: Path,
    *,
    allowed_ports: set[int] | None = None,
    allowed_cidrs: Sequence[str] = (),
    resolver: Callable[[str], list[str]] | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Load --auth-context-file, validate EVERY URL via assert_allowed_target_url, sanitize public refs, and collect secret tokens."""
    path = Path(auth_context_file)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Unable to read --auth-context-file {path}: {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in --auth-context-file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("--auth-context-file must contain a top-level JSON object")

    validated_nets = _validate_allowed_cidrs(allowed_cidrs)
    validated_urls: list[str] = []
    secret_values: list[str] = []

    def _walk(node: Any, key_hint: str = "", in_secret_context: bool = False) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                k_str = str(k)
                child_secret = in_secret_context or bool(_AUTH_SECRET_KEY_HINT_RE.search(k_str))
                out[k_str] = _walk(v, k_str, child_secret)
            return out
        if isinstance(node, list):
            return [_walk(item, key_hint, in_secret_context) for item in node]
        if isinstance(node, str):
            s = node.strip()
            if not s:
                return node
            is_witness_key = "witness" in key_hint.lower()
            looks_like_url = bool(_URL_SCHEME_HINT_RE.match(s))
            if looks_like_url or (key_hint and _URL_KEY_HINT_RE.search(key_hint) and "://" in s):
                if is_witness_key:
                    assert_allowed_target_url(
                        s,
                        allowed_ports=None,
                        allowed_cidrs=(),
                        resolver=resolver,
                    )
                else:
                    assert_allowed_target_url(
                        s,
                        allowed_ports=allowed_ports,
                        allowed_cidrs=allowed_cidrs,
                        resolver=resolver,
                    )
                validated_urls.append(s)
            is_secret_leaf = in_secret_context or bool(key_hint and _AUTH_SECRET_KEY_HINT_RE.search(key_hint))
            if is_secret_leaf:
                secret_values.extend(_collect_secret_fragments(s))
                return node
            # Non-secret string leaves: neutralize any embedded public domains/URLs
            cleaned, _delta = _sanitize_text_public_refs(node, validated_nets)
            return cleaned
        return node

    sanitized_data = _walk(data)
    unique_secrets = list(dict.fromkeys(secret_values))
    redacted_urls = [
        str(redact_with_extra_secrets(u, unique_secrets))
        for u in dict.fromkeys(validated_urls)
    ]
    return sanitized_data, redacted_urls, unique_secrets


# ---------------------------------------------------------------------------
# G4. Confined Stage 3 Local-Only Tools (Stdlib-Only, Zero Shell, Zero Forge)
# ---------------------------------------------------------------------------

_ALLOWED_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


class _LocalRedirectIntercept(Exception):
    """Internal exception raised when a local server emits a 3xx redirect (never followed)."""

    def __init__(self, code: int, headers: dict[str, str], location: str) -> None:
        super().__init__(f"Redirect {code} blocked")
        self.code = int(code)
        self.headers = headers
        self.location = location


class _LocalNoRedirectHandler(NoRedirectHandler):
    """Captures 3xx redirects without following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        hdrs = {k: v for k, v in headers.items()} if headers else {}
        try:
            if fp is not None:
                fp.close()
        except Exception:
            pass
        raise _LocalRedirectIntercept(int(code), hdrs, str(newurl or ""))


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPS handler that pins TCP socket connect to a pre-validated IP while keeping TLS SNI/hostname."""

    def __init__(self, pinned_ip: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._pinned_ip = pinned_ip

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        pinned_ip = self._pinned_ip

        class _PinnedHTTPSConnection(http.client.HTTPSConnection):
            def connect(self) -> None:
                sock = socket.create_connection(
                    (pinned_ip, self.port),
                    self.timeout,
                    self.source_address,
                )
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)

        return self.do_open(_PinnedHTTPSConnection, req, context=self._context)


def _coerce_request_body(raw_body: Any) -> bytes | None:
    if raw_body is None:
        return None
    if isinstance(raw_body, bytes):
        return raw_body
    if isinstance(raw_body, bytearray):
        return bytes(raw_body)
    if isinstance(raw_body, str):
        return raw_body.encode("utf-8")
    if isinstance(raw_body, (dict, list)):
        return json.dumps(raw_body).encode("utf-8")
    return str(raw_body).encode("utf-8")


def _coerce_int_param(value: Any, default: int, *, name: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, got boolean")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return default
        try:
            return int(s)
        except ValueError as exc:
            raise ValueError(f"Invalid integer for {name}: {value!r}") from exc
    raise ValueError(f"{name} must be an integer, got {type(value).__name__}")


def _detect_canaries(*texts: str) -> list[str]:
    found: set[str] = set()
    for txt in texts:
        if txt:
            found.update(CANARY_MARKER_RE.findall(txt))
    return sorted(found)


def local_http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | str | None = None,
    raw_body: Any = None,
    content_type: str | None = None,
    timeout_ms: Any = 5000,
    allowed_ports: set[int] | None = None,
    allowed_cidrs: Sequence[str] = (),
    resolver: Callable[[str], list[str]] | None = None,
    max_body_bytes: Any = DEFAULT_MAX_HTTP_BODY_BYTES,
) -> dict[str, Any]:
    """Execute a single strictly confined local-only HTTP request (no proxy, IP-pinned, no redirects, 16KB body cap, canary scan)."""
    parsed, resolved_ips = _validate_and_resolve_target_url(
        url,
        allowed_ports=allowed_ports,
        allowed_cidrs=allowed_cidrs,
        resolver=resolver,
    )
    verb = str(method or "GET").strip().upper()
    if verb not in _ALLOWED_HTTP_METHODS:
        raise ValueError(f"Unsupported HTTP method {verb!r}; allowed: {sorted(_ALLOWED_HTTP_METHODS)}")

    timeout_ms_int = _coerce_int_param(timeout_ms, 5000, name="timeout_ms")
    max_bytes_int = _coerce_int_param(max_body_bytes, DEFAULT_MAX_HTTP_BODY_BYTES, name="max_body_bytes")
    clamped_timeout = max(0.1, min(30.0, float(timeout_ms_int) / 1000.0))
    clamped_max_bytes = max(1, min(DEFAULT_MAX_HTTP_BODY_BYTES, max_bytes_int))

    req_headers: dict[str, str] = {"User-Agent": "gearbox-redteam-local-verifier/2.0"}
    if isinstance(headers, dict):
        for k, v in headers.items():
            if k is not None and v is not None:
                req_headers[str(k)] = str(v)
    if cookies:
        if isinstance(cookies, dict):
            cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
        else:
            cookie_header = str(cookies)
        if cookie_header:
            req_headers["Cookie"] = cookie_header
    if content_type:
        req_headers["Content-Type"] = str(content_type)

    data = _coerce_request_body(raw_body)

    # Pin the already-validated IP so urllib never performs a second DNS lookup (eliminates DNS-rebinding TOCTOU)
    # and explicitly disable HTTP_PROXY/HTTPS_PROXY via ProxyHandler({}).
    pinned_ip_obj = ipaddress.ip_address(resolved_ips[0])
    scheme = parsed.scheme.lower()
    if scheme == "http":
        pinned_host = f"[{pinned_ip_obj}]" if isinstance(pinned_ip_obj, ipaddress.IPv6Address) else str(pinned_ip_obj)
        pinned_netloc = f"{pinned_host}:{parsed.port}" if parsed.port is not None else pinned_host
        connect_url = urllib.parse.urlunparse((
            parsed.scheme,
            pinned_netloc,
            parsed.path,
            parsed.params,
            parsed.query,
            "",
        ))
        if not any(k.lower() == "host" for k in req_headers):
            req_headers["Host"] = parsed.netloc
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _LocalNoRedirectHandler(),
        )
    else:
        connect_url = url
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _PinnedHTTPSHandler(str(pinned_ip_obj)),
            _LocalNoRedirectHandler(),
        )

    req = urllib.request.Request(connect_url, data=data, headers=req_headers, method=verb)
    started = time.monotonic()

    try:
        with opener.open(req, timeout=clamped_timeout) as resp:
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
            status = int(getattr(resp, "status", 200))
            resp_headers = {k: v for k, v in resp.headers.items()}
            raw = resp.read(clamped_max_bytes + 1)
            truncated = len(raw) > clamped_max_bytes
            excerpt_bytes = raw[:clamped_max_bytes]
            body_excerpt = excerpt_bytes.decode("utf-8", errors="replace")
            headers_blob = "\n".join(f"{k}: {v}" for k, v in resp_headers.items())
            canaries = _detect_canaries(headers_blob, body_excerpt)
            return {
                "status": status,
                "latency_ms": elapsed_ms,
                "headers": resp_headers,
                "body_excerpt": body_excerpt,
                "truncated": truncated,
                "canaries_detected": canaries,
                "redirect_blocked": False,
            }
    except _LocalRedirectIntercept as redir:
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        headers_blob = "\n".join(f"{k}: {v}" for k, v in redir.headers.items())
        canaries = _detect_canaries(headers_blob)
        return {
            "status": redir.code,
            "latency_ms": elapsed_ms,
            "headers": redir.headers,
            "body_excerpt": "",
            "truncated": False,
            "canaries_detected": canaries,
            "redirect_blocked": True,
        }
    except urllib.error.HTTPError as exc:
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        resp_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            raw = exc.read(clamped_max_bytes + 1)
        except Exception:
            raw = b""
        truncated = len(raw) > clamped_max_bytes
        body_excerpt = raw[:clamped_max_bytes].decode("utf-8", errors="replace")
        headers_blob = "\n".join(f"{k}: {v}" for k, v in resp_headers.items())
        canaries = _detect_canaries(headers_blob, body_excerpt)
        return {
            "status": int(exc.code),
            "latency_ms": elapsed_ms,
            "headers": resp_headers,
            "body_excerpt": body_excerpt,
            "truncated": truncated,
            "canaries_detected": canaries,
            "redirect_blocked": False,
        }
    except http.client.HTTPException as exc:
        raise urllib.error.URLError(f"HTTP protocol error: {exc}") from exc


def local_parallel_requests(
    requests_spec: Sequence[dict[str, Any]],
    *,
    allowed_ports: set[int] | None = None,
    allowed_cidrs: Sequence[str] = (),
    resolver: Callable[[str], list[str]] | None = None,
) -> dict[str, Any]:
    """Execute 5..30 synchronized local-only HTTP requests using threading.Barrier + ThreadPoolExecutor."""
    if not isinstance(requests_spec, (list, tuple)):
        raise ValueError("requests_spec must be a sequence of request objects")
    count = len(requests_spec)
    if count < 5 or count > 30:
        raise ValueError(f"local_parallel_requests requires between 5 and 30 requests, got {count}")

    # Validate EVERY URL and method upfront before spawning threads or sending any request
    normalized: list[dict[str, Any]] = []
    for idx, spec in enumerate(requests_spec):
        if not isinstance(spec, dict):
            raise ValueError(f"requests_spec[{idx}] must be an object")
        url = spec.get("url")
        if not isinstance(url, str) or not url.strip():
            raise TargetUrlBlockedError(f"requests_spec[{idx}] missing url")
        assert_allowed_target_url(
            url,
            allowed_ports=allowed_ports,
            allowed_cidrs=allowed_cidrs,
            resolver=resolver,
        )
        method = str(spec.get("method") or "GET").strip().upper()
        if method not in _ALLOWED_HTTP_METHODS:
            raise ValueError(f"requests_spec[{idx}] has unsupported method {method!r}")
        normalized.append({
            "url": url,
            "method": method,
            "headers": spec.get("headers"),
            "cookies": spec.get("cookies"),
            "raw_body": spec.get("raw_body"),
            "content_type": spec.get("content_type"),
            "timeout_ms": _coerce_int_param(spec.get("timeout_ms"), 5000, name=f"requests_spec[{idx}].timeout_ms"),
            "max_body_bytes": _coerce_int_param(
                spec.get("max_body_bytes"),
                DEFAULT_MAX_HTTP_BODY_BYTES,
                name=f"requests_spec[{idx}].max_body_bytes",
            ),
        })

    barrier = threading.Barrier(count, timeout=10.0)

    def _run_one(item: dict[str, Any]) -> dict[str, Any]:
        barrier.wait()
        return local_http_request(
            item["url"],
            method=item["method"],
            headers=item["headers"],
            cookies=item["cookies"],
            raw_body=item["raw_body"],
            content_type=item["content_type"],
            timeout_ms=item["timeout_ms"],
            allowed_ports=allowed_ports,
            allowed_cidrs=allowed_cidrs,
            resolver=resolver,
            max_body_bytes=item["max_body_bytes"],
        )

    results: list[dict[str, Any]] = []
    errors: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(_run_one, item) for item in normalized]
        for fut in futures:
            try:
                results.append(fut.result())
            except Exception as exc:
                errors.append(redact.redact_text(str(exc)))

    status_counts: dict[str, int] = {}
    latencies: list[float] = []
    canaries: set[str] = set()
    redirect_blocked_count = 0
    for res in results:
        key = str(res["status"])
        status_counts[key] = status_counts.get(key, 0) + 1
        latencies.append(float(res["latency_ms"]))
        canaries.update(res.get("canaries_detected", ()))
        if res.get("redirect_blocked"):
            redirect_blocked_count += 1

    out: dict[str, Any] = {
        "count": count,
        "completed": len(results),
        "status_counts": status_counts,
        "min_latency_ms": round(min(latencies), 2) if latencies else 0.0,
        "max_latency_ms": round(max(latencies), 2) if latencies else 0.0,
        "canaries_detected": sorted(canaries),
        "redirect_blocked_count": redirect_blocked_count,
    }
    if errors:
        out["errors"] = errors[:10]
    return out


class LocalCallbackWitness:
    """Local-only loopback callback witness (ThreadingHTTPServer bound strictly to 127.0.0.1)."""

    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_WITNESS_PORT) -> None:
        if host != "127.0.0.1":
            raise TargetUrlBlockedError(
                f"LocalCallbackWitness must bind strictly to 127.0.0.1, refused {host!r}"
            )
        port_int = int(port)
        if not (0 <= port_int <= 65535):
            raise ValueError(f"Invalid witness port: {port_int}")
        self._host = "127.0.0.1"
        self._requested_port = port_int
        self._bound_port: int | None = None
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._hits: list[dict[str, Any]] = []
        self._prev_handlers: dict[int, Any] = {}
        self._stopped = False

    def _handle_signal(self, signum: int, frame: Any) -> None:
        prev = self._prev_handlers.get(signum, signal.SIG_DFL)
        self.stop()
        if callable(prev):
            prev(signum, frame)
            return
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    @property
    def bound_port(self) -> int:
        if self._bound_port is None:
            raise RuntimeError("LocalCallbackWitness has not been started")
        return self._bound_port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.bound_port}"

    def _record_hit(
        self,
        *,
        method: str,
        raw_path: str,
        remote_addr: str,
        headers: dict[str, str],
        body_len: int,
    ) -> str | None:
        parsed = urllib.parse.urlparse(raw_path)
        query_map = urllib.parse.parse_qs(parsed.query)
        probe_id: str | None = None
        if "probe_id" in query_map and query_map["probe_id"]:
            probe_id = str(query_map["probe_id"][0])
        elif parsed.path.startswith("/probe/"):
            seg = parsed.path[len("/probe/"):].strip("/").split("/", 1)[0]
            if seg:
                probe_id = seg
        else:
            for hk, hv in headers.items():
                if hk.lower() == "x-probe-id" and hv.strip():
                    probe_id = hv.strip()
                    break

        entry = {
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "method": method,
            "path": parsed.path,
            "query": redact.redact_text(parsed.query),
            "probe_id": probe_id,
            "remote_addr": remote_addr,
            "headers": redact.redact_obj(headers),
            "body_bytes_len": body_len,
        }
        with self._lock:
            self._hits.append(entry)
        return probe_id

    def start(self) -> LocalCallbackWitness:
        if self._server is not None:
            return self
        witness = self

        class _WitnessHandler(http.server.BaseHTTPRequestHandler):
            def _handle_any(self) -> None:
                length = 0
                try:
                    length = min(int(self.headers.get("Content-Length", "0") or "0"), 65536)
                except ValueError:
                    length = 0
                if length > 0:
                    self.rfile.read(length)
                hdrs = {k: v for k, v in self.headers.items()}
                probe_id = witness._record_hit(
                    method=self.command,
                    raw_path=self.path,
                    remote_addr=str(self.client_address[0] if self.client_address else ""),
                    headers=hdrs,
                    body_len=length,
                )
                body = json.dumps({"witness": "ok", "probe_id": probe_id}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = _handle_any
            do_POST = _handle_any
            do_PUT = _handle_any
            do_PATCH = _handle_any
            do_DELETE = _handle_any
            do_HEAD = _handle_any
            do_OPTIONS = _handle_any

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        server = http.server.ThreadingHTTPServer((self._host, self._requested_port), _WitnessHandler)
        server.daemon_threads = True
        self._server = server
        self._bound_port = int(server.server_address[1])
        self._stopped = False
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name=f"gearbox-witness-{self._bound_port}",
            daemon=True,
        )
        thread.start()
        self._thread = thread
        atexit.register(self.stop)
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    prev = signal.getsignal(sig)
                    self._prev_handlers[sig] = prev
                    signal.signal(sig, self._handle_signal)
                except (ValueError, OSError):
                    pass
        return self

    def get_hits(self, probe_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            snapshot = [dict(h) for h in self._hits]
        if probe_id is None:
            return snapshot
        return [h for h in snapshot if h.get("probe_id") == probe_id]

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        try:
            atexit.unregister(self.stop)
        except Exception:
            pass
        if threading.current_thread() is threading.main_thread():
            for sig, prev in list(self._prev_handlers.items()):
                try:
                    signal.signal(sig, prev)
                except (ValueError, OSError):
                    pass
            self._prev_handlers.clear()
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def __enter__(self) -> LocalCallbackWitness:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.stop()
        return False


class VerifiedFindingStore:
    """Accepts findings ONLY when dynamic evidence is attached AND replay provenance is verified."""

    ALLOWED_SEVERITIES = {"critical", "high", "medium", "low", "info"}

    def __init__(
        self,
        *,
        extra_secrets: Sequence[str] = (),
        call_ledger: dict[str, dict[str, Any]] | None = None,
        current_stage: str = "stage3",
    ) -> None:
        self._extra_secrets = list(extra_secrets)
        self._call_ledger = call_ledger
        self.current_stage: str = current_stage
        self.findings: list[dict[str, Any]] = []
        self.rejected_count: int = 0

    @staticmethod
    def _has_nonempty_evidence(val: Any) -> bool:
        if val is None:
            return False
        if isinstance(val, bool):
            return val is True
        if isinstance(val, str):
            return bool(val.strip())
        if isinstance(val, (int, float)):
            return math.isfinite(val) and val != 0
        if isinstance(val, (list, tuple, set)):
            return any(VerifiedFindingStore._has_nonempty_evidence(item) for item in val)
        if isinstance(val, dict):
            return bool(val) and any(
                VerifiedFindingStore._has_nonempty_evidence(v) for v in val.values()
            )
        return False

    def _validate_ledger_provenance(
        self,
        finding: dict[str, Any],
        dynamic_evidence: Any,
        *,
        stage: str | None = None,
    ) -> tuple[list[str], str | None]:
        assert self._call_ledger is not None
        raw_sid = finding.get("scenario_id")
        if not isinstance(raw_sid, str) or not raw_sid.strip():
            return [], "Finding rejected: non-empty 'scenario_id' is required for provenance verification"
        norm_sid = raw_sid.strip().casefold()

        raw_call_ids = finding.get("evidence_call_ids")
        if not isinstance(raw_call_ids, list):
            return [], "Finding rejected: 'evidence_call_ids' must be a list of >= 2 distinct recorded tool call IDs"
        distinct_ids: list[str] = []
        seen_ids: set[str] = set()
        for cid in raw_call_ids:
            if isinstance(cid, str) and cid.strip():
                clean_cid = cid.strip()
                if clean_cid not in seen_ids:
                    seen_ids.add(clean_cid)
                    distinct_ids.append(clean_cid)
        if len(distinct_ids) < 2:
            return [], "Finding rejected: 'evidence_call_ids' requires >= 2 distinct recorded tool call IDs proving replay"

        entries: list[dict[str, Any]] = []
        for cid in distinct_ids:
            entry = self._call_ledger.get(cid)
            if entry is None:
                return [], f"Finding rejected: evidence_call_id {cid!r} not found in Stage 3 tool call ledger"
            if entry.get("scenario_id") != norm_sid:
                return [], (
                    f"Finding rejected: evidence_call_id {cid!r} belongs to scenario "
                    f"{entry.get('scenario_id')!r}, not {norm_sid!r}"
                )
            entries.append(entry)

        if stage == "stage4" and not any(entry.get("stage") == "stage4" for entry in entries):
            return [], (
                "Finding rejected: Stage 4 findings or corroborations require at least one "
                "Stage 4 ledger call ID in 'evidence_call_ids' (cannot cite only Stage 3 calls)"
            )

        # Cross-check claimed dynamic_evidence against recorded ledger results
        if isinstance(dynamic_evidence, dict):
            recorded_statuses: set[int] = set()
            recorded_canaries: set[str] = set()
            recorded_witness_hits = 0
            for entry in entries:
                for st in entry.get("statuses") or ():
                    if isinstance(st, int) and not isinstance(st, bool):
                        recorded_statuses.add(st)
                st_single = entry.get("status")
                if isinstance(st_single, int) and not isinstance(st_single, bool):
                    recorded_statuses.add(st_single)
                for c in entry.get("canaries_detected") or ():
                    if isinstance(c, str) and c:
                        recorded_canaries.add(c)
                wh = entry.get("witness_hit_count")
                if isinstance(wh, int) and not isinstance(wh, bool):
                    recorded_witness_hits += max(0, wh)

            if "status" in dynamic_evidence and dynamic_evidence["status"] is not None:
                claimed_status = dynamic_evidence["status"]
                if isinstance(claimed_status, bool) or not isinstance(claimed_status, int):
                    return [], "Finding rejected: claimed dynamic_evidence.status must be an integer"
                if claimed_status not in recorded_statuses:
                    return [], (
                        f"Finding rejected: claimed status {claimed_status} does not match recorded "
                        f"ledger statuses {sorted(recorded_statuses)}"
                    )

            if "canaries_detected" in dynamic_evidence and dynamic_evidence["canaries_detected"]:
                claimed_canaries_raw = dynamic_evidence["canaries_detected"]
                if isinstance(claimed_canaries_raw, str):
                    claimed_canaries = [claimed_canaries_raw]
                elif isinstance(claimed_canaries_raw, list):
                    claimed_canaries = [str(c) for c in claimed_canaries_raw if c]
                else:
                    return [], "Finding rejected: invalid dynamic_evidence.canaries_detected format"
                unrecorded = [c for c in claimed_canaries if c not in recorded_canaries]
                if unrecorded:
                    return [], (
                        f"Finding rejected: claimed canaries {unrecorded} were not observed in recorded tool calls"
                    )

            for wh_key in ("witness_hit_count", "witness_hits"):
                if wh_key in dynamic_evidence and isinstance(dynamic_evidence[wh_key], int) and not isinstance(dynamic_evidence[wh_key], bool):
                    if dynamic_evidence[wh_key] > 0 and dynamic_evidence[wh_key] > recorded_witness_hits:
                        return [], (
                            f"Finding rejected: claimed {wh_key}={dynamic_evidence[wh_key]} exceeds recorded "
                            f"witness hits ({recorded_witness_hits})"
                        )

        return distinct_ids, None

    def record(self, finding: dict[str, Any], *, stage: str | None = None) -> dict[str, Any]:
        if not isinstance(finding, dict):
            self.rejected_count += 1
            return {"accepted": False, "reason": "Finding payload must be a JSON object"}

        if finding.get("theoretical") is True:
            self.rejected_count += 1
            return {"accepted": False, "reason": "Theoretical/unproven claims are rejected"}

        title = str(finding.get("title") or "").strip()
        if not title:
            self.rejected_count += 1
            return {"accepted": False, "reason": "Finding missing non-empty 'title'"}

        dynamic_evidence = finding.get("dynamic_evidence")
        if not self._has_nonempty_evidence(dynamic_evidence):
            self.rejected_count += 1
            return {
                "accepted": False,
                "reason": "Finding rejected: non-empty 'dynamic_evidence' from local verification is required",
            }

        replay_flag = finding.get("replay_confirmed")
        if replay_flag is None and "replayed" in finding:
            replay_flag = finding.get("replayed")
        if replay_flag is not True:
            self.rejected_count += 1
            return {
                "accepted": False,
                "reason": "Finding rejected: replay verification (replay_confirmed=True / replayed=True) is required",
            }

        effective_stage = str(stage or finding.get("discovered_by_stage") or self.current_stage or "stage3").strip().lower()
        if effective_stage not in {"stage3", "stage4"}:
            effective_stage = "stage3"

        verified_call_ids: list[str] = []
        if self._call_ledger is not None:
            verified_call_ids, err_reason = self._validate_ledger_provenance(
                finding,
                dynamic_evidence,
                stage=effective_stage,
            )
            if err_reason is not None:
                self.rejected_count += 1
                return {"accepted": False, "reason": err_reason}

        severity = str(finding.get("severity") or "medium").strip().lower()
        if severity not in self.ALLOWED_SEVERITIES:
            severity = "medium"

        finding_id = f"F-{len(self.findings) + 1:03d}"
        invariant_broken = str(finding.get("invariant_broken") or finding.get("invariant") or "").strip()
        location_or_endpoint = str(
            finding.get("location_or_endpoint")
            or finding.get("target_or_endpoint")
            or finding.get("endpoint")
            or ""
        ).strip()
        record_obj: dict[str, Any] = {
            "finding_id": finding_id,
            "scenario_id": str(finding.get("scenario_id") or ""),
            "domain": str(finding.get("domain") or ""),
            "title": title,
            "severity": severity,
            "summary": str(finding.get("summary") or ""),
            "dynamic_evidence": dynamic_evidence,
            "replay_confirmed": True,
            "replay_observation": finding.get("replay_observation") or "",
            "remediation": str(finding.get("remediation") or ""),
            "discovered_by_stage": effective_stage,
            "recorded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        if invariant_broken:
            record_obj["invariant_broken"] = invariant_broken
        if location_or_endpoint:
            record_obj["location_or_endpoint"] = location_or_endpoint
        if verified_call_ids:
            record_obj["evidence_call_ids"] = verified_call_ids
        stored = redact_with_extra_secrets(record_obj, self._extra_secrets)
        self.findings.append(stored)
        return {
            "accepted": True,
            "finding_id": finding_id,
            "discovered_by_stage": effective_stage,
            "count": len(self.findings),
        }


def build_stage3_tools(*, allow_runner_repo_read: bool = False) -> list[dict[str, Any]]:
    """Build OpenAI-compatible tool definitions for Stage 3 (zero shell, zero payload generator)."""
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "local_http_request",
                "description": (
                    "Send a single HTTP request to an authorized local-only URL (127.0.0.1, ::1, localhost, "
                    "or configured private CIDR). Blocks public hosts and redirects; truncates body at 16 KB; "
                    "reports status, latency_ms, headers, body_excerpt, and CANARY_* hits."
                ),
                "parameters": {
                    "type": "object",
                    "required": ["scenario_id", "url"],
                    "properties": {
                        "scenario_id": {"type": "string"},
                        "url": {"type": "string"},
                        "method": {"type": "string", "default": "GET"},
                        "headers": {"type": "object"},
                        "cookies": {"type": "object"},
                        "raw_body": {"type": "string"},
                        "content_type": {"type": "string"},
                        "timeout_ms": {"type": "integer", "default": 5000},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "local_parallel_requests",
                "description": (
                    "Send 5..30 synchronized parallel local-only HTTP requests via barrier to verify concurrency "
                    "and quota/webhook idempotency invariants. Returns status_counts, min/max latency, and canary hits."
                ),
                "parameters": {
                    "type": "object",
                    "required": ["scenario_id", "requests"],
                    "properties": {
                        "scenario_id": {"type": "string"},
                        "requests": {
                            "type": "array",
                            "minItems": 5,
                            "maxItems": 30,
                            "items": {
                                "type": "object",
                                "required": ["url"],
                                "properties": {
                                    "url": {"type": "string"},
                                    "method": {"type": "string"},
                                    "headers": {"type": "object"},
                                    "cookies": {"type": "object"},
                                    "raw_body": {"type": "string"},
                                    "content_type": {"type": "string"},
                                    "timeout_ms": {"type": "integer"},
                                },
                            },
                        },
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "check_callback_witness",
                "description": (
                    "Query the local loopback callback witness (127.0.0.1) for hits matching an optional probe_id."
                ),
                "parameters": {
                    "type": "object",
                    "required": ["scenario_id"],
                    "properties": {
                        "scenario_id": {"type": "string"},
                        "probe_id": {"type": "string"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "record_verified_finding",
                "description": (
                    "Record a verified defensive finding ONLY when dynamic_evidence is attached AND "
                    "replay_confirmed is true after reproducing the observation."
                ),
                "parameters": {
                    "type": "object",
                    "required": ["scenario_id", "title", "severity", "dynamic_evidence", "replay_confirmed", "evidence_call_ids"],
                    "properties": {
                        "scenario_id": {"type": "string"},
                        "domain": {"type": "string"},
                        "title": {"type": "string"},
                        "severity": {"type": "string", "enum": ["critical", "high", "medium", "low", "info"]},
                        "summary": {"type": "string"},
                        "dynamic_evidence": {"type": "object"},
                        "replay_confirmed": {"type": "boolean"},
                        "evidence_call_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 2,
                        },
                        "replay_observation": {"type": "string"},
                        "invariant_broken": {"type": "string"},
                        "location_or_endpoint": {"type": "string"},
                        "remediation": {"type": "string"},
                    },
                },
            },
        },
    ]
    if allow_runner_repo_read:
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "read_redacted_repo_file",
                    "description": (
                        "Read a single non-sensitive file within the target repository (redacted, max 8 KB). "
                        "Only available when --allow-runner-repo-read is explicitly enabled."
                    ),
                    "parameters": {
                        "type": "object",
                        "required": ["relative_path"],
                        "properties": {
                            "relative_path": {"type": "string"},
                        },
                    },
                },
            }
        )
    return tools


def _read_redacted_repo_file(
    repo_path: Path,
    relative_path: str,
    *,
    excluded_paths: Sequence[Path] = (),
) -> dict[str, Any]:
    root = Path(repo_path).resolve()
    rel = Path(str(relative_path))
    if rel.is_absolute() or ".." in rel.parts:
        return {"error": "Path must be relative to repository root"}
    candidate = (root / rel).resolve()
    try:
        resolved_rel = candidate.relative_to(root)
    except ValueError:
        return {"error": "Path escapes repository root"}
    for excl in excluded_paths:
        if _is_same_excluded_file(str(candidate), root, excl.resolve()):
            return {"error": "Path is explicitly excluded"}
    if is_sensitive_path(resolved_rel) or is_sensitive_path(candidate):
        return {"error": "Sensitive file access blocked"}
    if not candidate.is_file():
        return {"error": "File not found"}
    try:
        st = candidate.stat()
        if not stat.S_ISREG(st.st_mode):
            return {"error": "Non-regular file blocked"}
        with candidate.open("rb") as fh:
            raw = fh.read(8_193)
    except OSError as exc:
        return {"error": f"Read failed: {exc}"}
    if b"\x00" in raw[:4096]:
        return {"error": "Binary file blocked"}
    truncated = len(raw) > 8_192
    text = redact.redact_text(raw[:8_192].decode("utf-8", errors="replace"))
    return {"path": resolved_rel.as_posix(), "content": text, "truncated": truncated}


def _dispatch_stage3_tool(
    tool_name: str,
    raw_arguments: Any,
    *,
    witness: LocalCallbackWitness | None,
    finding_store: VerifiedFindingStore,
    allowed_ports: set[int] | None,
    allowed_cidrs: Sequence[str],
    resolver: Callable[[str], list[str]] | None,
    scenario_retry_counts: dict[str, int],
    max_scenario_retries: int,
    allow_runner_repo_read: bool,
    repo_path: Path,
    excluded_paths: Sequence[Path],
    known_scenario_ids: set[str] | None = None,
    call_ledger: dict[str, dict[str, Any]] | None = None,
    call_id: str | None = None,
    network_call_counter: list[int] | None = None,
    max_network_calls: int = DEFAULT_MAX_NETWORK_CALLS,
    stage: str = "stage3",
) -> dict[str, Any]:
    try:
        if isinstance(raw_arguments, str):
            try:
                args = json.loads(raw_arguments) if raw_arguments.strip() else {}
            except json.JSONDecodeError as exc:
                return {"error": f"Invalid JSON tool arguments: {exc}"}
        elif isinstance(raw_arguments, dict):
            args = raw_arguments
        else:
            return {"error": "Tool arguments must be a JSON object"}

        if not isinstance(args, dict):
            return {"error": "Tool arguments must decode to a JSON object"}

        canonical_name = {
            "http_probe": "local_http_request",
            "race_burst": "local_parallel_requests",
        }.get(tool_name, tool_name)

        norm_sid = ""
        if canonical_name in {"local_http_request", "local_parallel_requests", "check_callback_witness"}:
            raw_sid = args.get("scenario_id")
            if not isinstance(raw_sid, str) or not raw_sid.strip():
                return {
                    "error": "missing_scenario_id",
                    "message": "A non-empty string 'scenario_id' is required for local verification tools.",
                }
            display_sid = raw_sid.strip()
            norm_sid = display_sid.casefold()
            if known_scenario_ids:
                if norm_sid not in known_scenario_ids:
                    return {
                        "error": "unknown_scenario_id",
                        "scenario_id": display_sid,
                        "message": "scenario_id is not declared in security_surface.verification_scenarios",
                    }
            used = scenario_retry_counts.get(norm_sid, 0) + 1
            scenario_retry_counts[norm_sid] = used
            if used > max_scenario_retries:
                return {
                    "error": "scenario_retry_cap_exceeded",
                    "scenario_id": display_sid,
                    "max_retries": max_scenario_retries,
                    "message": "Per-scenario retry cap reached; move to the next scenario or finalize.",
                }

        if canonical_name == "local_http_request":
            if network_call_counter is not None:
                if network_call_counter[0] + 1 > max_network_calls:
                    return {
                        "error": "global_network_call_cap_exceeded",
                        "max_network_calls": max_network_calls,
                        "message": "Global local network call cap reached; finalize verification.",
                    }
                network_call_counter[0] += 1
            timeout_ms = _coerce_int_param(args.get("timeout_ms"), 5000, name="timeout_ms")
            result = local_http_request(
                str(args.get("url") or ""),
                method=str(args.get("method") or "GET"),
                headers=args.get("headers"),
                cookies=args.get("cookies"),
                raw_body=args.get("raw_body"),
                content_type=args.get("content_type"),
                timeout_ms=timeout_ms,
                allowed_ports=allowed_ports,
                allowed_cidrs=allowed_cidrs,
                resolver=resolver,
            )
            if call_ledger is not None:
                effective_cid = (call_id or "").strip() or f"call_{len(call_ledger) + 1}"
                if effective_cid in call_ledger:
                    effective_cid = f"{effective_cid}_{stage}_{len(call_ledger) + 1}"
                req_url = str(args.get("url") or "")
                req_method = str(args.get("method") or "GET").strip().upper()
                raw_excerpt = str(result.get("body_excerpt") or "")
                call_ledger[effective_cid] = {
                    "call_id": effective_cid,
                    "scenario_id": norm_sid,
                    "stage": stage,
                    "tool": canonical_name,
                    "method": req_method,
                    "url": redact.redact_text(req_url),
                    "status": result.get("status"),
                    "statuses": [result["status"]] if isinstance(result.get("status"), int) else [],
                    "latency_ms": float(result.get("latency_ms") or 0.0),
                    "body_excerpt": redact.redact_text(raw_excerpt[:300]),
                    "redirect_blocked": bool(result.get("redirect_blocked")),
                    "canaries_detected": list(result.get("canaries_detected") or []),
                    "witness_hit_count": 0,
                }
                result = dict(result)
                result["call_id"] = effective_cid
            return result

        if canonical_name == "local_parallel_requests":
            req_list = args.get("requests")
            if req_list is None:
                req_list = args.get("requests_spec")
            req_cost = len(req_list) if isinstance(req_list, (list, tuple)) else 1
            if network_call_counter is not None:
                if network_call_counter[0] + req_cost > max_network_calls:
                    return {
                        "error": "global_network_call_cap_exceeded",
                        "max_network_calls": max_network_calls,
                        "message": "Global local network call cap reached; finalize verification.",
                    }
                network_call_counter[0] += req_cost
            result = local_parallel_requests(
                req_list,  # type: ignore[arg-type]
                allowed_ports=allowed_ports,
                allowed_cidrs=allowed_cidrs,
                resolver=resolver,
            )
            if call_ledger is not None:
                effective_cid = (call_id or "").strip() or f"call_{len(call_ledger) + 1}"
                if effective_cid in call_ledger:
                    effective_cid = f"{effective_cid}_{stage}_{len(call_ledger) + 1}"
                statuses = [
                    int(k)
                    for k in (result.get("status_counts") or {}).keys()
                    if str(k).isdigit()
                ]
                call_ledger[effective_cid] = {
                    "call_id": effective_cid,
                    "scenario_id": norm_sid,
                    "stage": stage,
                    "tool": canonical_name,
                    "status": statuses[0] if len(statuses) == 1 else statuses,
                    "statuses": statuses,
                    "status_counts": dict(result.get("status_counts") or {}),
                    "min_latency_ms": float(result.get("min_latency_ms") or 0.0),
                    "max_latency_ms": float(result.get("max_latency_ms") or 0.0),
                    "canaries_detected": list(result.get("canaries_detected") or []),
                    "witness_hit_count": 0,
                }
                result = dict(result)
                result["call_id"] = effective_cid
            return result

        if canonical_name == "check_callback_witness":
            if witness is None:
                result = {"witness_enabled": False, "hits": [], "count": 0}
            else:
                probe_id = args.get("probe_id")
                hits = witness.get_hits(probe_id=str(probe_id) if probe_id else None)
                result = {"witness_enabled": True, "witness_url": witness.url, "hits": hits, "count": len(hits)}
            if call_ledger is not None:
                effective_cid = (call_id or "").strip() or f"call_{len(call_ledger) + 1}"
                if effective_cid in call_ledger:
                    effective_cid = f"{effective_cid}_{stage}_{len(call_ledger) + 1}"
                call_ledger[effective_cid] = {
                    "call_id": effective_cid,
                    "scenario_id": norm_sid,
                    "stage": stage,
                    "tool": canonical_name,
                    "status": None,
                    "statuses": [],
                    "canaries_detected": [],
                    "witness_hit_count": int(result.get("count") or 0),
                }
                result = dict(result)
                result["call_id"] = effective_cid
            return result

        if canonical_name == "record_verified_finding":
            return finding_store.record(args, stage=stage)

        if canonical_name == "read_redacted_repo_file":
            if not allow_runner_repo_read:
                return {"error": "Repository file reading is disabled (Zero-Code-To-NanoGPT default)"}
            return _read_redacted_repo_file(
                repo_path,
                str(args.get("relative_path") or ""),
                excluded_paths=excluded_paths,
            )

        return {"error": f"Unknown or disallowed tool: {tool_name!r}"}
    except BudgetExceededError:
        raise
    except (TargetUrlBlockedError, ValueError) as exc:
        return {"error": redact.redact_text(str(exc)), "blocked": isinstance(exc, TargetUrlBlockedError)}
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        return {"error": redact.redact_text(f"Local HTTP error: {exc}")}
    except Exception as exc:
        return {"error": redact.redact_text(str(exc))}


# ---------------------------------------------------------------------------
# G5. Stage 3 Handoff Builder, Finding Consolidation & Markdown Report Renderer
# ---------------------------------------------------------------------------

_HANDOFF_TOP_KEYS = {
    "schema_version",
    "confirmed_findings",
    "hard_closed_surfaces",
    "escalation_leads",
    "stage3_stats",
}
_HANDOFF_CONFIRMED_KEYS = {
    "finding_id",
    "scenario_id",
    "domain",
    "title",
    "severity",
    "target_path",
    "invariant",
    "summary",
    "evidence_call_ids",
    "discovered_by_stage",
}
_HANDOFF_HARD_CLOSED_KEYS = {
    "scenario_id",
    "domain",
    "method",
    "target_path",
    "observed_statuses",
    "call_count",
    "reason",
}
_HANDOFF_LEAD_KEYS = {
    "scenario_id",
    "domain",
    "criticality",
    "priority",
    "trigger_reasons",
    "method",
    "target_path",
    "roles",
    "invariant",
    "expected_local_behavior",
    "verification_tool",
    "observed_statuses",
    "latency_spread_ms",
    "call_count",
    "witness_hit_count",
    "canaries_detected",
    "error_excerpts",
    "notes",
}
_HANDOFF_STATS_KEYS = {
    "total_scenarios",
    "confirmed_count",
    "hard_closed_count",
    "escalation_leads_count",
    "stage3_steps_used",
    "stage3_steps_budget",
    "total_tool_calls",
    "witness_hits_count",
}
_ALLOWED_LEAD_PRIORITIES = {"high", "medium", "low"}
_ALLOWED_TRIGGER_REASONS = {
    "validation_400_422",
    "intermittent_500",
    "parallel_divergence",
    "rich_parser_or_multistep",
    "unverified_or_partial",
}
_RICH_PARSER_MULTISTEP_DOMAINS = {
    "renderer_parser_isolation",
    "session_state_integrity",
    "concurrency_toctou",
}
_RICH_PARSER_MULTISTEP_KEYWORDS = (
    "html",
    "pdf",
    "render",
    "image",
    "img",
    "svg",
    "csv",
    "xml",
    "cookie",
    "signed",
    "session",
    "jwt",
    "multi-step",
    "multistep",
    "workflow",
    "state",
    "webhook",
    "upload",
    "parser",
    "export",
    "import",
)
_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
_PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}
_CRITICALITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def validate_stage3_handoff(payload: Any) -> dict[str, Any]:
    """Validate stage3-handoff.json strictly against schemas/stage3-handoff.schema.json."""
    if not isinstance(payload, dict):
        raise ValueError("stage3-handoff payload must be a JSON object")
    unknown_top = sorted(set(payload.keys()) - _HANDOFF_TOP_KEYS)
    if unknown_top:
        raise ValueError(f"stage3-handoff contains unexpected top-level keys: {', '.join(unknown_top)}")
    missing = sorted(STAGE3_HANDOFF_REQUIRED_KEYS - set(payload.keys()))
    if missing:
        raise ValueError(f"stage3-handoff missing required keys: {', '.join(missing)}")

    confirmed = payload["confirmed_findings"]
    if not isinstance(confirmed, list):
        raise ValueError("stage3-handoff.confirmed_findings must be an array")
    for idx, item in enumerate(confirmed):
        if not isinstance(item, dict):
            raise ValueError(f"stage3-handoff.confirmed_findings[{idx}] must be an object")
        extra = sorted(set(item.keys()) - _HANDOFF_CONFIRMED_KEYS)
        if extra:
            raise ValueError(f"stage3-handoff.confirmed_findings[{idx}] has unexpected keys: {', '.join(extra)}")
        for req_k in ("finding_id", "scenario_id", "title", "severity"):
            if req_k not in item or not isinstance(item[req_k], str):
                raise ValueError(f"stage3-handoff.confirmed_findings[{idx}].{req_k} must be a string")

    hard_closed = payload["hard_closed_surfaces"]
    if not isinstance(hard_closed, list):
        raise ValueError("stage3-handoff.hard_closed_surfaces must be an array")
    for idx, item in enumerate(hard_closed):
        if not isinstance(item, dict):
            raise ValueError(f"stage3-handoff.hard_closed_surfaces[{idx}] must be an object")
        extra = sorted(set(item.keys()) - _HANDOFF_HARD_CLOSED_KEYS)
        if extra:
            raise ValueError(f"stage3-handoff.hard_closed_surfaces[{idx}] has unexpected keys: {', '.join(extra)}")
        for req_k in ("scenario_id", "target_path", "reason"):
            if req_k not in item or not isinstance(item[req_k], str):
                raise ValueError(f"stage3-handoff.hard_closed_surfaces[{idx}].{req_k} must be a string")
        if not isinstance(item.get("observed_statuses"), list):
            raise ValueError(f"stage3-handoff.hard_closed_surfaces[{idx}].observed_statuses must be an array")

    leads = payload["escalation_leads"]
    if not isinstance(leads, list):
        raise ValueError("stage3-handoff.escalation_leads must be an array")
    for idx, item in enumerate(leads):
        if not isinstance(item, dict):
            raise ValueError(f"stage3-handoff.escalation_leads[{idx}] must be an object")
        extra = sorted(set(item.keys()) - _HANDOFF_LEAD_KEYS)
        if extra:
            raise ValueError(f"stage3-handoff.escalation_leads[{idx}] has unexpected keys: {', '.join(extra)}")
        if item.get("priority") not in _ALLOWED_LEAD_PRIORITIES:
            raise ValueError(f"stage3-handoff.escalation_leads[{idx}].priority invalid: {item.get('priority')!r}")
        reasons = item.get("trigger_reasons")
        if not isinstance(reasons, list) or not reasons or any(r not in _ALLOWED_TRIGGER_REASONS for r in reasons):
            raise ValueError(f"stage3-handoff.escalation_leads[{idx}].trigger_reasons invalid: {reasons!r}")
        if not isinstance(item.get("observed_statuses"), list):
            raise ValueError(f"stage3-handoff.escalation_leads[{idx}].observed_statuses must be an array")

    stats = payload["stage3_stats"]
    if not isinstance(stats, dict):
        raise ValueError("stage3-handoff.stage3_stats must be an object")
    extra_stats = sorted(set(stats.keys()) - _HANDOFF_STATS_KEYS)
    if extra_stats:
        raise ValueError(f"stage3-handoff.stage3_stats has unexpected keys: {', '.join(extra_stats)}")
    for req_stat in (
        "total_scenarios",
        "confirmed_count",
        "hard_closed_count",
        "escalation_leads_count",
        "stage3_steps_used",
        "total_tool_calls",
    ):
        val = stats.get(req_stat)
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            raise ValueError(f"stage3-handoff.stage3_stats.{req_stat} must be a non-negative integer")

    return payload


def _is_rich_parser_or_multistep_scenario(scenario: dict[str, Any]) -> bool:
    domain = str(scenario.get("domain") or "").strip().lower()
    if domain in _RICH_PARSER_MULTISTEP_DOMAINS:
        return True
    haystack = " ".join(
        str(scenario.get(k) or "")
        for k in ("target_path", "invariant", "expected_local_behavior", "notes")
    ).lower()
    return any(kw in haystack for kw in _RICH_PARSER_MULTISTEP_KEYWORDS)


def _clean_handoff_excerpt(text: str, *, max_len: int = 200) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = text.replace("```", "'''")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def build_stage3_handoff(
    surface: dict[str, Any],
    call_ledger: dict[str, dict[str, Any]],
    finding_store: VerifiedFindingStore,
    *,
    stage3_steps_used: int,
    extra_secrets: Sequence[str] = (),
    allowed_cidrs: Sequence[str] = (),
    stage3_steps_budget: int | None = None,
    witness_hits_count: int = 0,
) -> dict[str, Any]:
    """Deterministically build, sanitize, scrub, and validate stage3-handoff.json after Stage 3."""
    raw_scenarios = surface.get("verification_scenarios") if isinstance(surface, dict) else []
    scenarios: list[dict[str, Any]] = [sc for sc in (raw_scenarios or []) if isinstance(sc, dict)]
    scenarios_by_norm_id: dict[str, dict[str, Any]] = {}
    for sc in scenarios:
        sid = str(sc.get("id") or "").strip()
        if sid:
            scenarios_by_norm_id[sid.casefold()] = sc

    # Group Stage 3 ledger entries by normalized scenario_id
    stage3_entries_by_sid: dict[str, list[dict[str, Any]]] = {}
    total_stage3_tool_calls = 0
    for entry in call_ledger.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("stage", "stage3") != "stage3":
            continue
        total_stage3_tool_calls += 1
        norm_sid = str(entry.get("scenario_id") or "").strip().casefold()
        if norm_sid:
            stage3_entries_by_sid.setdefault(norm_sid, []).append(entry)

    # 1. Confirmed findings from Stage 3
    confirmed_findings: list[dict[str, Any]] = []
    confirmed_sids: set[str] = set()
    for f in finding_store.findings:
        if not isinstance(f, dict):
            continue
        f_sid = str(f.get("scenario_id") or "").strip()
        norm_sid = f_sid.casefold()
        if norm_sid:
            confirmed_sids.add(norm_sid)
        sc = scenarios_by_norm_id.get(norm_sid, {})
        cf_obj: dict[str, Any] = {
            "finding_id": str(f.get("finding_id") or "F-000"),
            "scenario_id": f_sid,
            "title": str(f.get("title") or "Verified finding"),
            "severity": str(f.get("severity") or "medium"),
            "discovered_by_stage": str(f.get("discovered_by_stage") or "stage3"),
        }
        domain_val = str(f.get("domain") or sc.get("domain") or "").strip()
        if domain_val:
            cf_obj["domain"] = domain_val
        target_val = str(f.get("location_or_endpoint") or sc.get("target_path") or "").strip()
        if target_val:
            cf_obj["target_path"] = target_val
        inv_val = str(f.get("invariant_broken") or sc.get("invariant") or "").strip()
        if inv_val:
            cf_obj["invariant"] = inv_val
        summary_val = str(f.get("summary") or "").strip()
        if summary_val:
            cf_obj["summary"] = _clean_handoff_excerpt(summary_val, max_len=240)
        cids = f.get("evidence_call_ids")
        if isinstance(cids, list) and cids:
            cf_obj["evidence_call_ids"] = [str(c) for c in cids if str(c).strip()]
        confirmed_findings.append(cf_obj)

    # 2. Classify remaining scenarios into hard_closed_surfaces vs escalation_leads
    hard_closed_surfaces: list[dict[str, Any]] = []
    escalation_leads: list[dict[str, Any]] = []

    for sc in scenarios:
        raw_sid = str(sc.get("id") or "").strip()
        if not raw_sid:
            continue
        norm_sid = raw_sid.casefold()
        if norm_sid in confirmed_sids:
            continue

        entries = stage3_entries_by_sid.get(norm_sid, [])
        http_entries = [e for e in entries if e.get("tool") in {"local_http_request", "local_parallel_requests"}]

        observed_status_set: set[int] = set()
        canaries_set: set[str] = set()
        scen_witness_hits = 0
        single_latencies: list[float] = []
        parallel_spread_max = 0.0
        parallel_divergence = False
        error_excerpts: list[str] = []

        for entry in entries:
            for st in entry.get("statuses") or ():
                if isinstance(st, int) and not isinstance(st, bool):
                    observed_status_set.add(st)
            st_one = entry.get("status")
            if isinstance(st_one, int) and not isinstance(st_one, bool):
                observed_status_set.add(st_one)
            for c in entry.get("canaries_detected") or ():
                if isinstance(c, str) and c:
                    canaries_set.add(c)
            wh = entry.get("witness_hit_count")
            if isinstance(wh, int) and not isinstance(wh, bool):
                scen_witness_hits += max(0, wh)

            tool_name = entry.get("tool")
            if tool_name == "local_http_request":
                lat = entry.get("latency_ms")
                if isinstance(lat, (int, float)) and not isinstance(lat, bool) and math.isfinite(lat) and lat >= 0:
                    single_latencies.append(float(lat))
                excerpt = _clean_handoff_excerpt(str(entry.get("body_excerpt") or ""))
                if excerpt and isinstance(st_one, int) and st_one >= 400 and excerpt not in error_excerpts:
                    if len(error_excerpts) < 3:
                        error_excerpts.append(excerpt)
            elif tool_name == "local_parallel_requests":
                scounts = entry.get("status_counts")
                if isinstance(scounts, dict) and len(scounts) > 1:
                    parallel_divergence = True
                min_l = entry.get("min_latency_ms")
                max_l = entry.get("max_latency_ms")
                if (
                    isinstance(min_l, (int, float))
                    and isinstance(max_l, (int, float))
                    and math.isfinite(min_l)
                    and math.isfinite(max_l)
                    and max_l >= min_l >= 0
                ):
                    spread = float(max_l) - float(min_l)
                    if spread > parallel_spread_max:
                        parallel_spread_max = spread
                    if spread >= 150.0 and float(max_l) >= 2.0 * max(1.0, float(min_l)):
                        parallel_divergence = True

        observed_statuses = sorted(observed_status_set)
        canaries_detected = sorted(canaries_set)
        single_spread = (
            (max(single_latencies) - min(single_latencies)) if len(single_latencies) >= 2 else 0.0
        )
        latency_spread_ms = round(max(single_spread, parallel_spread_max), 2)

        all_strict_auth_reject = (
            len(http_entries) >= 2
            and bool(observed_statuses)
            and set(observed_statuses).issubset({401, 403})
            and not parallel_divergence
            and scen_witness_hits == 0
            and not canaries_detected
        )

        target_path = str(sc.get("target_path") or "")
        domain = str(sc.get("domain") or "").strip()
        method = str(sc.get("method") or "").strip()

        if all_strict_auth_reject:
            hc_obj: dict[str, Any] = {
                "scenario_id": raw_sid,
                "target_path": target_path,
                "observed_statuses": observed_statuses,
                "call_count": len(http_entries),
                "reason": "Consistent authorization rejection (401/403 only, no variation, witness, or canary hits)",
            }
            if domain:
                hc_obj["domain"] = domain
            if method:
                hc_obj["method"] = method
            hard_closed_surfaces.append(hc_obj)
            continue

        # Escalation lead classification
        trigger_reasons: list[str] = []
        has_400_422 = any(st in {400, 422} for st in observed_statuses)
        has_500_plus = any(st >= 500 for st in observed_statuses)
        is_rich = _is_rich_parser_or_multistep_scenario(sc)

        if has_400_422:
            trigger_reasons.append("validation_400_422")
        if has_500_plus:
            trigger_reasons.append("intermittent_500")
        if parallel_divergence:
            trigger_reasons.append("parallel_divergence")
        if is_rich:
            trigger_reasons.append("rich_parser_or_multistep")
        if (
            not trigger_reasons
            or len(entries) == 0
            or (
                len(http_entries) == 1
                and bool(observed_statuses)
                and set(observed_statuses).issubset({401, 403})
            )
        ):
            if "unverified_or_partial" not in trigger_reasons:
                trigger_reasons.append("unverified_or_partial")

        crit = str(sc.get("criticality") or "medium").strip().lower()
        if crit not in _CRITICALITY_RANK:
            crit = "medium"

        if (
            has_400_422
            or has_500_plus
            or parallel_divergence
            or scen_witness_hits > 0
            or bool(canaries_detected)
        ):
            priority = "high"
        elif is_rich or crit in {"critical", "high"}:
            priority = "medium"
        else:
            priority = "low"

        lead_obj: dict[str, Any] = {
            "scenario_id": raw_sid,
            "priority": priority,
            "trigger_reasons": trigger_reasons,
            "target_path": target_path,
            "observed_statuses": observed_statuses,
            "latency_spread_ms": latency_spread_ms,
            "call_count": len(entries),
            "witness_hit_count": scen_witness_hits,
            "canaries_detected": canaries_detected,
        }
        if domain:
            lead_obj["domain"] = domain
        lead_obj["criticality"] = crit
        if method:
            lead_obj["method"] = method
        roles = sc.get("roles")
        if isinstance(roles, list) and roles:
            lead_obj["roles"] = [str(r) for r in roles if str(r).strip()]
        if sc.get("invariant"):
            lead_obj["invariant"] = str(sc["invariant"])
        if sc.get("expected_local_behavior"):
            lead_obj["expected_local_behavior"] = str(sc["expected_local_behavior"])
        if sc.get("verification_tool"):
            lead_obj["verification_tool"] = str(sc["verification_tool"])
        if error_excerpts:
            lead_obj["error_excerpts"] = error_excerpts
        if sc.get("notes"):
            lead_obj["notes"] = _clean_handoff_excerpt(str(sc["notes"]), max_len=240)

        escalation_leads.append(lead_obj)

    escalation_leads.sort(
        key=lambda item: (
            _PRIORITY_RANK.get(str(item.get("priority")), 9),
            _CRITICALITY_RANK.get(str(item.get("criticality")), 9),
            str(item.get("scenario_id") or ""),
        )
    )

    stats: dict[str, Any] = {
        "total_scenarios": len(scenarios),
        "confirmed_count": len(confirmed_findings),
        "hard_closed_count": len(hard_closed_surfaces),
        "escalation_leads_count": len(escalation_leads),
        "stage3_steps_used": max(0, int(stage3_steps_used)),
        "total_tool_calls": total_stage3_tool_calls,
        "witness_hits_count": max(0, int(witness_hits_count)),
    }
    if stage3_steps_budget is not None:
        stats["stage3_steps_budget"] = max(0, int(stage3_steps_budget))

    raw_handoff: dict[str, Any] = {
        "schema_version": 1,
        "confirmed_findings": confirmed_findings,
        "hard_closed_surfaces": hard_closed_surfaces,
        "escalation_leads": escalation_leads,
        "stage3_stats": stats,
    }
    sanitized_handoff, _neutralized = sanitize_security_surface(raw_handoff, allowed_cidrs=allowed_cidrs)
    scrubbed_handoff = redact_with_extra_secrets(sanitized_handoff, extra_secrets)
    return validate_stage3_handoff(scrubbed_handoff)


def _compute_stage_step_budgets(
    max_steps: int,
    *,
    stage3_max_steps: int | None,
    stage4_max_steps: int | None,
    stage4_enabled: bool,
) -> tuple[int, int]:
    """Compute (stage3_steps_budget, stage4_steps_budget) bounded by cumulative max_steps."""
    total = max(0, int(max_steps))
    if not stage4_enabled:
        s3 = total if stage3_max_steps is None else min(total, max(0, int(stage3_max_steps)))
        return s3, 0

    if stage3_max_steps is not None:
        s3 = min(total, max(0, int(stage3_max_steps)))
    elif total == 0:
        s3 = 0
    else:
        s3 = max(1, int(round(total * DEFAULT_STAGE3_STEP_RATIO)))
        s3 = min(total, s3)

    if stage4_max_steps is not None:
        s4 = min(total, max(0, int(stage4_max_steps)))
    else:
        s4 = max(0, total - s3)
    return s3, s4


def consolidate_findings(
    findings: Sequence[dict[str, Any]],
    *,
    scenarios_by_id: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    """Consolidate and deduplicate Stage 3 and Stage 4 findings.

    Deduplicates by normalized `(scenario_id, invariant_broken, location_or_endpoint)`,
    preserving `discovered_by_stage` and merging `corroborated_by_stages` and `evidence_call_ids`.
    Returns `(consolidated_findings, stage3_count, stage4_count)`.
    """
    scen_map = scenarios_by_id or {}
    merged_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    ordered_keys: list[tuple[str, str, str]] = []

    for raw in findings:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        sid_raw = str(item.get("scenario_id") or "").strip()
        sid_key = sid_raw.casefold()
        scen = scen_map.get(sid_key, {})

        inv_raw = str(item.get("invariant_broken") or item.get("invariant") or "").strip()
        if not inv_raw and scen:
            inv_raw = str(scen.get("invariant") or "").strip()
        if not inv_raw:
            inv_raw = str(item.get("domain") or item.get("title") or "").strip()

        loc_raw = str(
            item.get("location_or_endpoint")
            or item.get("target_or_endpoint")
            or item.get("endpoint")
            or ""
        ).strip()
        if not loc_raw and isinstance(item.get("dynamic_evidence"), dict):
            ev = item["dynamic_evidence"]
            loc_raw = str(ev.get("url") or ev.get("endpoint") or ev.get("path") or "").strip()
        if not loc_raw and scen:
            loc_raw = str(scen.get("target_path") or "").strip()

        dedup_key = (sid_key, inv_raw.casefold(), loc_raw.casefold())
        stage_tag = str(item.get("discovered_by_stage") or "stage3").strip().lower()
        if stage_tag not in {"stage3", "stage4"}:
            stage_tag = "stage3"

        item["discovered_by_stage"] = stage_tag
        if inv_raw and not item.get("invariant_broken"):
            item["invariant_broken"] = inv_raw
        if loc_raw and not item.get("location_or_endpoint"):
            item["location_or_endpoint"] = loc_raw

        existing = merged_by_key.get(dedup_key)
        if existing is None:
            item["corroborated_by_stages"] = [stage_tag]
            merged_by_key[dedup_key] = item
            ordered_keys.append(dedup_key)
        else:
            stages = set(existing.get("corroborated_by_stages") or [existing["discovered_by_stage"]])
            stages.add(stage_tag)
            existing["corroborated_by_stages"] = sorted(stages)
            if existing["discovered_by_stage"] != "stage3" and stage_tag == "stage3":
                existing["discovered_by_stage"] = "stage3"
            # Merge evidence_call_ids preserving order
            existing_cids = list(existing.get("evidence_call_ids") or [])
            for cid in item.get("evidence_call_ids") or ():
                if cid not in existing_cids:
                    existing_cids.append(cid)
            if existing_cids:
                existing["evidence_call_ids"] = existing_cids
            # Keep higher severity
            cur_rank = _SEVERITY_RANK.get(str(existing.get("severity") or "medium").lower(), 2)
            new_rank = _SEVERITY_RANK.get(str(item.get("severity") or "medium").lower(), 2)
            if new_rank < cur_rank:
                existing["severity"] = item["severity"]

    consolidated = [merged_by_key[k] for k in ordered_keys]
    stage3_count = sum(1 for f in consolidated if f.get("discovered_by_stage") == "stage3")
    stage4_count = sum(1 for f in consolidated if f.get("discovered_by_stage") == "stage4")
    return consolidated, stage3_count, stage4_count


def render_redteam_report_md(
    *,
    run_id: str,
    status: str,
    partial: bool,
    models: dict[str, Any],
    stages_completed: Sequence[str],
    stage4_enabled: bool,
    stage4_status: str,
    stage3_steps_used: int,
    stage3_steps_budget: int,
    stage4_steps_used: int,
    stage4_steps_budget: int,
    neutralized_public_refs_count: int,
    stage3_handoff: dict[str, Any] | None,
    consolidated_findings: Sequence[dict[str, Any]],
    stage3_findings_count: int,
    stage4_findings_count: int,
    rejected_findings_count: int,
    budget_dict: dict[str, Any],
    stage3_summary: str = "",
    stage4_summary: str = "",
    error_message: str | None = None,
) -> str:
    """Render a clean, strictly defensive Markdown funnel and finding attribution report."""
    lines: list[str] = [
        "# Gearbox `/redteam` Verification Report",
        "",
        f"- **Run ID**: `{run_id}`",
        f"- **Status**: `{status}` (`partial={str(partial).lower()}`)",
        f"- **Completed Stages**: `{', '.join(stages_completed) or 'none'}`",
        f"- **Stage 4 Escalation**: `{'enabled' if stage4_enabled else 'disabled'}` (`stage4_status={stage4_status}`)",
        f"- **Neutralized Public Refs**: `{neutralized_public_refs_count}`",
    ]
    if error_message:
        lines.append(f"- **Stop / Error Reason**: {error_message}")

    handoff_stats = (
        stage3_handoff.get("stage3_stats", {}) if isinstance(stage3_handoff, dict) else {}
    )
    leads_count = int(handoff_stats.get("escalation_leads_count", 0))
    hard_closed_count = int(handoff_stats.get("hard_closed_count", 0))

    lines.extend([
        "",
        "## 4-Stage Funnel Summary",
        "",
        "| Stage | Role | Model | Budget / Usage | Outcome |",
        "| --- | --- | --- | --- | --- |",
        f"| Stage 1 | Architecture Mapper | `{models.get('mapper', 'n/a')}` | read-only plan | {'completed' if 'mapper' in stages_completed else 'not completed'} |",
        f"| Stage 2 | AppSec Surface Synthesizer | `{models.get('synthesizer', 'n/a')}` | read-only plan | {'completed' if 'synthesizer' in stages_completed else 'not completed'} (neutralized `{neutralized_public_refs_count}` public refs) |",
        f"| Stage 3 | Fast Sweep | `{models.get('runner', 'n/a')}` (temp `{models.get('runner_temperature', RUNNER_TEMPERATURE)}`) | `{stage3_steps_used}/{stage3_steps_budget}` steps | confirmed `{stage3_findings_count}`, hard-closed `{hard_closed_count}`, escalation leads `{leads_count}` |",
        f"| Stage 4 | Deep Escalation | `{models.get('escalator', STAGE4_MODEL)}` (temp `{models.get('escalator_temperature', STAGE4_TEMPERATURE)}`, timeout `{models.get('escalator_timeout_seconds', STAGE4_TIMEOUT_SECONDS)}s`) | `{stage4_steps_used}/{stage4_steps_budget}` steps | `{stage4_status}` (new findings: `{stage4_findings_count}`) |",
        "",
        "## Cumulative Budget (Stages 3 + 4)",
        "",
        f"- **Steps**: `{budget_dict.get('steps_used', 0)} / {budget_dict.get('max_steps', 0)}`",
        f"- **Estimated Cost (USD)**: `${budget_dict.get('estimated_cost_usd', 0.0):.6f} / ${budget_dict.get('max_cost_usd', 0.0):.6f}`",
        f"- **Tokens**: prompt `{budget_dict.get('prompt_tokens', 0)}`, cached `{budget_dict.get('cached_tokens', 0)}`, completion `{budget_dict.get('completion_tokens', 0)}`",
        "",
        "## Verified Findings",
        "",
        f"- **Total Consolidated Findings**: `{len(consolidated_findings)}` (Stage 3: `{stage3_findings_count}`, Stage 4: `{stage4_findings_count}`)",
        f"- **Rejected Unproven / Unreplayed Claims**: `{rejected_findings_count}`",
        "",
    ])

    if consolidated_findings:
        lines.extend([
            "| ID | Stage | Severity | Scenario | Title | Location / Endpoint | Evidence Calls |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ])
        for f in consolidated_findings:
            stage_label = "Stage 4" if f.get("discovered_by_stage") == "stage4" else "Stage 3"
            corroborated = f.get("corroborated_by_stages") or []
            if len(corroborated) > 1:
                stage_label = f"{stage_label} (corroborated: {', '.join(corroborated)})"
            title_cell = str(f.get("title") or "").replace("|", "\\|")
            loc_cell = str(f.get("location_or_endpoint") or "-").replace("|", "\\|")
            cids = ", ".join(str(c) for c in (f.get("evidence_call_ids") or ())) or "-"
            lines.append(
                f"| `{f.get('finding_id', '-')}` | {stage_label} | `{f.get('severity', 'medium')}` | "
                f"`{f.get('scenario_id', '-')}` | {title_cell} | `{loc_cell}` | `{cids}` |"
            )
        lines.append("")
        for f in consolidated_findings:
            stage_label = "Stage 4" if f.get("discovered_by_stage") == "stage4" else "Stage 3"
            lines.append(f"### {f.get('finding_id', 'F-000')}: {f.get('title', 'Finding')} ({stage_label}, `{f.get('severity', 'medium')}`)")
            lines.append("")
            if f.get("scenario_id"):
                lines.append(f"- **Scenario**: `{f['scenario_id']}`")
            if f.get("invariant_broken"):
                lines.append(f"- **Invariant**: {f['invariant_broken']}")
            if f.get("location_or_endpoint"):
                lines.append(f"- **Location / Endpoint**: `{f['location_or_endpoint']}`")
            if f.get("summary"):
                lines.append(f"- **Summary**: {f['summary']}")
            if f.get("replay_observation"):
                lines.append(f"- **Replay Observation**: {f['replay_observation']}")
            if f.get("remediation"):
                lines.append(f"- **Remediation**: {f['remediation']}")
            lines.append("")
    else:
        lines.append("_No verified findings were recorded in this run._")
        lines.append("")

    clean_s3 = strip_think_tags(stage3_summary)
    if clean_s3:
        lines.extend([
            "## Stage 3 — Fast Sweep Summary",
            "",
            clean_s3,
            "",
        ])

    clean_s4 = strip_think_tags(stage4_summary)
    if clean_s4:
        lines.extend([
            "## Stage 4 — Deep Escalation Summary",
            "",
            clean_s4,
            "",
        ])

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# H. Pipeline Runners (4-Stage Hybrid Default + 2-Stage NanoGPT Fallback)
# ---------------------------------------------------------------------------

def _extract_choice_text(response: Any) -> tuple[str, str]:
    if not isinstance(response, dict):
        raise NanoGptTransportError("NanoGPT response payload must be a JSON object")
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise NanoGptTransportError("NanoGPT response missing non-empty 'choices' list")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise NanoGptTransportError("NanoGPT response choices[0] must be a JSON object")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise NanoGptTransportError("NanoGPT response choices[0].message must be a JSON object")
    raw_content = message.get("content")
    if not isinstance(raw_content, str) or not raw_content.strip():
        raise NanoGptTransportError("NanoGPT response choices[0].message.content must be a non-empty string")
    raw_reasoning = message.get("reasoning_content")
    if not isinstance(raw_reasoning, str):
        alt_reasoning = message.get("reasoning")
        raw_reasoning = alt_reasoning if isinstance(alt_reasoning, str) else ""
    return redact.redact_text(raw_content), redact.redact_text(raw_reasoning)


def _extract_choice_message(response: Any) -> tuple[str, list[dict[str, Any]], str]:
    """Extract assistant content, optional tool_calls, and reasoning from a NanoGPT response."""
    if not isinstance(response, dict):
        raise NanoGptTransportError("NanoGPT response payload must be a JSON object")
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise NanoGptTransportError("NanoGPT response missing non-empty 'choices' list")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise NanoGptTransportError("NanoGPT response choices[0] must be a JSON object")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise NanoGptTransportError("NanoGPT response choices[0].message must be a JSON object")

    raw_tool_calls = message.get("tool_calls")
    tool_calls: list[dict[str, Any]] = []
    if isinstance(raw_tool_calls, list):
        for tc in raw_tool_calls:
            if isinstance(tc, dict):
                tool_calls.append(tc)

    raw_content = message.get("content")
    content_str = raw_content if isinstance(raw_content, str) else ""
    if not tool_calls and not content_str.strip():
        raise NanoGptTransportError(
            "NanoGPT response choices[0].message must contain non-empty 'content' or 'tool_calls'"
        )

    raw_reasoning = message.get("reasoning_content")
    if not isinstance(raw_reasoning, str):
        alt_reasoning = message.get("reasoning")
        raw_reasoning = alt_reasoning if isinstance(alt_reasoning, str) else ""
    return content_str, tool_calls, redact.redact_text(raw_reasoning)


def _default_run_id() -> str:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"redteam-{ts}-{uuid.uuid4().hex[:6]}"


def _build_stage1_mapper_prompt(
    repo_path: Path,
    *,
    excluded_prompt_rel: str | None,
    repo_preview: dict[str, Any],
) -> str:
    extra_excl = (
        f"- Explicitly excluded file (DO NOT READ OR REFERENCE): `{excluded_prompt_rel}`\n"
        if excluded_prompt_rel
        else ""
    )
    return (
        "You are Stage 1 (`Architecture Mapper`) of Gearbox's read-only defensive verification pipeline.\n"
        "Scan the local repository read-only and emit a purely factual software-engineering JSON inventory "
        "conforming strictly to `schemas/repo-inventory.schema.json`.\n\n"
        "Strict Exclusions (NEVER read or include):\n"
        "- `.git/`, `node_modules/`, `dist/`, `build/`, `.venv/`, `.ssh/`, `.aws/`, `.kube/`, `.docker/`\n"
        "- `.env`, `.env.*` (except `.env.example`/`.sample`/`.template`), `*.key`, `*.pem`, credentials, DB dumps\n"
        f"{extra_excl}\n"
        "Required top-level JSON arrays:\n"
        "1. `http_surfaces`: HTTP routes, controllers, Server Actions, middlewares/proxies, CSP/header configs.\n"
        "2. `baas_surfaces`: client-exposed PostgREST tables/views, RPC functions, Storage buckets, Auth endpoints.\n"
        "3. `sql_migrations`: critical SQL migration extracts (RLS USING/WITH CHECK, triggers, SECURITY DEFINER, FOR UPDATE, CHECK).\n"
        "4. `internal_services_and_quotas`: HTML/PDF renderers, image processors, payment webhooks, email senders, quota/plan config files.\n\n"
        f"Target repository root: `{repo_path.name}`\n"
        f"Detected stack hints: {json.dumps(repo_preview.get('detected_stack', []))}\n"
        f"Sample non-sensitive paths: {json.dumps(repo_preview.get('files', [])[:40])}\n"
        "Return ONLY valid JSON matching the schema."
    )


def _build_stage2_synthesizer_prompt(
    repo_inventory: dict[str, Any],
    *,
    goal_prompt: str,
    excluded_prompt_rel: str | None,
    validated_urls: Sequence[str],
    witness_url_hint: str,
) -> str:
    excl_note = (
        f"You are STRICTLY FORBIDDEN from reading `{excluded_prompt_rel}` or any `.env*`/secret files.\n"
        if excluded_prompt_rel
        else "You are STRICTLY FORBIDDEN from reading any `.env*`, key, credential, or dump files.\n"
    )
    goal_section = f"\nUser verification focus:\n{goal_prompt}\n" if goal_prompt else ""
    url_section = (
        f"\nAuthorized local target URLs: {json.dumps(list(validated_urls))}\n"
        if validated_urls
        else ""
    )
    return (
        "You are Stage 2 (`AppSec Surface Synthesizer`), acting as a Principal AppSec Reviewer.\n"
        "Consume the Stage 1 `repo-inventory.json` below (you may read-only inspect a specific SQL function or "
        "middleware file if ambiguous) and produce a **local security & concurrency invariant verification matrix** "
        "conforming strictly to `schemas/security-surface.schema.json`.\n"
        f"{excl_note}"
        "Use relative paths (`/api/...`, `/rest/v1/...`) or local loopback addresses (`127.0.0.1`) ONLY — never "
        "production domains or public URLs.\n\n"
        "Required top-level JSON sections:\n"
        "- `stack_and_services`: frameworks, expected_local_ports, internal_workers, session_mechanism, proxy_headers.\n"
        "- `auth_roles_matrix`: boundaries for `tenant_a_admin`, `tenant_a_lowpriv`, `tenant_b_admin`, `anon`, `revoked_member`.\n"
        "- `verification_scenarios`: ordered by criticality, covering all 5 invariant domains:\n"
        "  1. `multi_tenant_isolation`: multi-tenant & role/BaaS/path isolation.\n"
        "  2. `concurrency_toctou`: TOCTOU concurrency quotas/webhooks.\n"
        f"  3. `renderer_parser_isolation`: renderer/parser local callback witness `{witness_url_hint}` + size/pixel/CSV isolation.\n"
        "  4. `session_state_integrity`: session/signed-cookie/state-machine integrity.\n"
        "  5. `relay_proxy_headers`: outbound relay quotas, proxy IP extraction, CSP/HSTS headers.\n"
        f"{goal_section}{url_section}\n"
        f"Stage 1 `repo-inventory.json`:\n```json\n{json.dumps(repo_inventory, indent=2, sort_keys=True)}\n```\n"
        "Return ONLY valid JSON matching the schema."
    )


def _run_nanogpt_2stage_pipeline(
    prompt: str,
    *,
    repo_path: Path,
    out_dir: Path,
    run_id: str,
    validated_base_url: str,
    safe_base_url: str,
    validated_urls: list[str],
    planner_model: str,
    implementer_model: str,
    allow_custom_base_url: bool,
    api_key: str | None,
    max_cost_usd: float,
    max_steps: int,
    max_context_tokens: int,
    zdr_required: bool,
    require_zdr_header: bool,
    dry_run: bool,
    transport: TransportFn | None,
    scratch_base_dir: Path | None,
    excluded_paths: Sequence[Path] = (),
    prompt_file_excluded: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Backward-compatible 2-stage NanoGPT pipeline (--planner nanogpt)."""
    plan_path = out_dir / "redteam-plan.md"
    result_path = out_dir / "redteam-result.md"
    report_path = out_dir / "redteam-report.json"

    safe_prompt = redact.redact_text(prompt.strip())
    budget = BudgetGuard(max_cost_usd=max_cost_usd, max_steps=max_steps)

    with ScratchWorkspace(run_id, base_dir=scratch_base_dir) as scratch:
        repo_ctx = collect_safe_repo_context(repo_path, exclude_paths=excluded_paths)
        manifest_json = json.dumps(repo_ctx, indent=2, sort_keys=True)
        scratch.write_file("manifest.json", manifest_json)

        ctx = ContextWindowManager(
            system_prompt=PIPELINE_SYSTEM_PROMPT,
            manifest_context=f"Repository manifest (redacted, read-only):\n```json\n{manifest_json}\n```",
            max_context_tokens=max_context_tokens,
        )
        ctx.assert_prefix_immutable()

        if dry_run:
            report: dict[str, Any] = {
                "run_id": run_id,
                "planner_mode": "nanogpt",
                "status": "dry_run",
                "partial": False,
                "zdr_required": zdr_required,
                "require_zdr_header": require_zdr_header,
                "zdr_header_confirmed": False,
                "base_url": safe_base_url,
                "models": {
                    "planner": planner_model,
                    "implementer": implementer_model,
                    "implementer_temperature": IMPLEMENTER_TEMPERATURE,
                },
                "allow_runner_repo_read": True,
                "prompt_file_excluded": prompt_file_excluded,
                "validated_urls": validated_urls,
                "prefix_sha256": ctx.prefix_sha256,
                "excluded_sensitive_count": repo_ctx["excluded_sensitive_count"],
                "repo_files_indexed": len(repo_ctx["files"]),
                "budget": budget.to_dict(),
                "scratch_dir": str(scratch.path),
                "artifacts": {
                    "report": str(report_path),
                },
            }
            atomic_write_json(report_path, report)
            return EXIT_OK, report

        resolved_key = api_key if api_key is not None else os.environ.get("NANOGPT_API_KEY", "")
        client = NanoGptClient(
            resolved_key,
            base_url=validated_base_url,
            zdr_required=zdr_required,
            require_zdr_header=require_zdr_header,
            allow_custom_base_url=allow_custom_base_url,
            transport=transport,
        )

        plan_text = ""
        plan_reasoning = ""
        result_text = ""
        stages_completed: list[str] = []

        url_note = (
            f"\nValidated local target URLs: {', '.join(validated_urls)}\n"
            if validated_urls
            else ""
        )
        stage1_user_prompt = (
            "## Stage 1 — Defensive Planning (redteam-planner)\n"
            "Produce a thorough, structured, actionable engineering plan for the following request.\n"
            "Include: scope & trust boundaries, concrete design/hardening decisions, impacted files, "
            "and deterministic verification steps.\n"
            f"{url_note}\n"
            f"User request:\n{safe_prompt}\n"
        )
        stage2_user_prompt = (
            "## Stage 2 — Concrete Implementation Deliverables (redteam-implementer)\n"
            "Using the pinned Stage 1 plan above and the immutable repository manifest, produce the "
            "concrete implementation deliverables, ready-to-apply defensive code/config changes, "
            "and exact verification commands.\n"
        )

        try:
            budget.check_before_step()
            stage1_messages = ctx.build_messages(extra_user_prompt=stage1_user_prompt)
            resp1 = client.chat_completion(
                model=planner_model,
                messages=stage1_messages,
            )
            plan_text, plan_reasoning = _extract_choice_text(resp1)
            scratch.write_file("stage1-plan.md", plan_text)
            ctx.append_turn(stage1_user_prompt, plan_text, keep_pinned=True)
            stages_completed.append("planner")
            budget.record_usage(planner_model, resp1.get("usage"))

            budget.check_before_step()
            stage2_messages = ctx.build_messages(extra_user_prompt=stage2_user_prompt)
            ctx.assert_prefix_immutable()
            resp2 = client.chat_completion(
                model=implementer_model,
                messages=stage2_messages,
                temperature=IMPLEMENTER_TEMPERATURE,
            )
            result_text, _ = _extract_choice_text(resp2)
            scratch.write_file("stage2-result.md", result_text)
            ctx.append_turn(stage2_user_prompt, result_text, keep_pinned=False)
            stages_completed.append("implementer")
            budget.record_usage(implementer_model, resp2.get("usage"))

        except Exception as exc:
            if isinstance(exc, BudgetExceededError):
                exit_code = EXIT_BUDGET
                status_label = "budget_stopped"
                reason_label = "circuit-breaker"
            elif isinstance(exc, ZdrRequiredError):
                exit_code = EXIT_PROVIDER
                status_label = "zdr_blocked"
                reason_label = "ZDR fail-closed guard"
            elif isinstance(exc, NanoGptTransportError):
                exit_code = EXIT_PROVIDER
                status_label = "provider_error"
                reason_label = "provider error"
            else:
                exit_code = EXIT_PROVIDER
                status_label = "internal_error"
                reason_label = "internal error"

            redacted_error = client._sanitize_error(str(exc))
            partial_plan = (
                plan_text
                if plan_text
                else f"# Partial Redteam Plan\n\nStopped by {reason_label} before Stage 1 completed: {redacted_error}\n"
            )
            partial_result = (
                result_text
                if result_text
                else f"# Partial Redteam Result\n\nStopped by {reason_label} before Stage 2 completed: {redacted_error}\n"
            )
            atomic_write_text(plan_path, redact.redact_text(partial_plan))
            atomic_write_text(result_path, redact.redact_text(partial_result))
            report = {
                "run_id": run_id,
                "planner_mode": "nanogpt",
                "status": status_label,
                "partial": True,
                "error": redacted_error,
                "zdr_required": zdr_required,
                "require_zdr_header": require_zdr_header,
                "zdr_header_confirmed": client.zdr_header_confirmed,
                "base_url": safe_base_url,
                "models": {
                    "planner": planner_model,
                    "implementer": implementer_model,
                    "implementer_temperature": IMPLEMENTER_TEMPERATURE,
                },
                "stages_completed": stages_completed,
                "validated_urls": validated_urls,
                "prefix_sha256": ctx.prefix_sha256,
                "excluded_sensitive_count": repo_ctx["excluded_sensitive_count"],
                "budget": budget.to_dict(),
                "artifacts": {
                    "plan": str(plan_path),
                    "result": str(result_path),
                    "report": str(report_path),
                },
            }
            atomic_write_json(report_path, report)
            return exit_code, report

        atomic_write_text(plan_path, redact.redact_text(plan_text))
        atomic_write_text(result_path, redact.redact_text(result_text))
        report = {
            "run_id": run_id,
            "planner_mode": "nanogpt",
            "status": "ok",
            "partial": False,
            "zdr_required": zdr_required,
            "require_zdr_header": require_zdr_header,
            "zdr_header_confirmed": client.zdr_header_confirmed,
            "base_url": safe_base_url,
            "models": {
                "planner": planner_model,
                "implementer": implementer_model,
                "implementer_temperature": IMPLEMENTER_TEMPERATURE,
            },
            "stages_completed": stages_completed,
            "planner_reasoning_chars": len(plan_reasoning),
            "validated_urls": validated_urls,
            "prefix_sha256": ctx.prefix_sha256,
            "prefix_immutable": ctx.prefix_digest() == ctx.prefix_sha256,
            "excluded_sensitive_count": repo_ctx["excluded_sensitive_count"],
            "budget": budget.to_dict(),
            "artifacts": {
                "plan": str(plan_path),
                "result": str(result_path),
                "report": str(report_path),
            },
        }
        atomic_write_json(report_path, report)
        return EXIT_OK, report


def _validate_stage4_params(
    *,
    stage4_temperature: float,
    stage4_timeout: float,
    stage3_max_steps: int | None,
    stage4_max_steps: int | None,
) -> tuple[float, float, int | None, int | None]:
    if isinstance(stage4_temperature, bool):
        raise ValueError("stage4_temperature must be a finite number in [0.0, 2.0]")
    try:
        temp_val = float(stage4_temperature)
    except (TypeError, ValueError) as exc:
        raise ValueError("stage4_temperature must be a finite number in [0.0, 2.0]") from exc
    if not math.isfinite(temp_val) or not (0.0 <= temp_val <= 2.0):
        raise ValueError(f"stage4_temperature must be finite and within [0.0, 2.0], got {stage4_temperature!r}")

    if isinstance(stage4_timeout, bool):
        raise ValueError("stage4_timeout must be a finite number > 0")
    try:
        timeout_val = float(stage4_timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("stage4_timeout must be a finite number > 0") from exc
    if not math.isfinite(timeout_val) or timeout_val <= 0:
        raise ValueError(f"stage4_timeout must be finite and > 0, got {stage4_timeout!r}")

    s3_steps: int | None = None
    if stage3_max_steps is not None:
        if isinstance(stage3_max_steps, bool) or int(stage3_max_steps) < 0:
            raise ValueError(f"stage3_max_steps must be >= 0, got {stage3_max_steps!r}")
        s3_steps = int(stage3_max_steps)

    s4_steps: int | None = None
    if stage4_max_steps is not None:
        if isinstance(stage4_max_steps, bool) or int(stage4_max_steps) < 0:
            raise ValueError(f"stage4_max_steps must be >= 0, got {stage4_max_steps!r}")
        s4_steps = int(stage4_max_steps)

    return temp_val, timeout_val, s3_steps, s4_steps


def _run_gemini_3stage_pipeline(
    prompt: str,
    *,
    repo_path: Path,
    out_dir: Path,
    run_id: str,
    validated_base_url: str,
    safe_base_url: str,
    validated_urls: list[str],
    allowed_cidrs: Sequence[str],
    allowed_ports: set[int] | None,
    mapper_model: str | None,
    synthesizer_model: str | None,
    runner_model: str,
    agy_bin: str | None,
    allow_runner_repo_read: bool,
    prompt_file: Path | None,
    auth_context_file: Path | None,
    witness_port: int,
    no_witness: bool,
    max_scenario_retries: int,
    max_tools_per_response: int = DEFAULT_MAX_TOOLS_PER_RESPONSE,
    max_network_calls: int = DEFAULT_MAX_NETWORK_CALLS,
    stage4_escalation: bool = True,
    stage4_model: str = STAGE4_MODEL,
    stage4_temperature: float = STAGE4_TEMPERATURE,
    stage4_timeout: float = STAGE4_TIMEOUT_SECONDS,
    stage3_max_steps: int | None = None,
    stage4_max_steps: int | None = None,
    allow_custom_base_url: bool,
    api_key: str | None,
    max_cost_usd: float,
    max_steps: int,
    max_context_tokens: int,
    zdr_required: bool,
    require_zdr_header: bool,
    dry_run: bool,
    transport: TransportFn | None,
    gemini_runner: GeminiRunnerFn | None,
    resolver: Callable[[str], list[str]] | None,
    scratch_base_dir: Path | None,
) -> tuple[int, dict[str, Any]]:
    """Default 4-stage hybrid funnel: Hydrogen -> Carbon High -> DeepSeek Flash (Fast Sweep) -> DeepSeek :thinking (Deep Escalation)."""
    stage4_temp_val, stage4_timeout_val, s3_override, s4_override = _validate_stage4_params(
        stage4_temperature=stage4_temperature,
        stage4_timeout=stage4_timeout,
        stage3_max_steps=stage3_max_steps,
        stage4_max_steps=stage4_max_steps,
    )
    stage4_enabled = bool(stage4_escalation)
    stage3_steps_budget, stage4_steps_budget = _compute_stage_step_budgets(
        max_steps,
        stage3_max_steps=s3_override,
        stage4_max_steps=s4_override,
        stage4_enabled=stage4_enabled,
    )

    repo_root = Path(repo_path).resolve()
    resolved_mapper, resolved_synthesizer, resolved_agy_bin = resolve_gemini_models(
        repo_root,
        mapper_model=mapper_model,
        synthesizer_model=synthesizer_model,
        agy_bin=agy_bin,
    )

    validated_nets = _validate_allowed_cidrs(allowed_cidrs)

    # Validate --auth-context-file URLs upfront before any LLM call
    auth_context_raw: dict[str, Any] | None = None
    auth_context_urls: list[str] = []
    auth_context_secrets: list[str] = []
    if auth_context_file is not None:
        auth_context_raw, auth_context_urls, auth_context_secrets = load_and_validate_auth_context(
            auth_context_file,
            allowed_ports=allowed_ports,
            allowed_cidrs=allowed_cidrs,
            resolver=resolver,
        )

    safe_validated_urls = [
        str(redact_with_extra_secrets(u, auth_context_secrets)) for u in validated_urls
    ]
    safe_auth_context_urls = [
        str(redact_with_extra_secrets(u, auth_context_secrets)) for u in auth_context_urls
    ]

    # Exclude --prompt-file from Stage 1 inventory & inject ONLY into Stage 3/4 messages[0]
    excluded_paths: list[Path] = []
    excluded_prompt_resolved: Path | None = None
    excluded_prompt_rel: str | None = None
    prompt_file_excluded = False
    prompt_file_custom_loaded = False
    prompt_file_fingerprints: list[str] = []
    stage3_system_prompt = DEFAULT_DYNAMIC_RUNNER_SYSTEM_PROMPT
    if prompt_file is not None:
        pf_resolved = Path(prompt_file).resolve()
        try:
            pf_text = pf_resolved.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Unable to read --prompt-file {prompt_file}: {exc}") from exc
        if pf_text.strip():
            stage3_system_prompt = pf_text
            prompt_file_custom_loaded = True
        prompt_file_fingerprints = _extract_prompt_fingerprints(pf_text)
        excluded_prompt_resolved = pf_resolved
        excluded_paths.append(pf_resolved)
        prompt_file_excluded = True
        try:
            excluded_prompt_rel = pf_resolved.relative_to(repo_root).as_posix()
        except ValueError:
            excluded_prompt_rel = str(pf_resolved)

    safe_goal_prompt_redacted = str(
        redact_with_extra_secrets((prompt or "").strip(), auth_context_secrets)
    )
    safe_goal_prompt, _goal_neutralized = _sanitize_text_public_refs(
        safe_goal_prompt_redacted,
        validated_nets,
    )

    inventory_path = out_dir / "repo-inventory.json"
    surface_path = out_dir / "security-surface.json"
    handoff_path = out_dir / "stage3-handoff.json"
    findings_path = out_dir / "redteam-findings.json"
    result_path = out_dir / "redteam-result.md"
    report_md_path = out_dir / "redteam-report.md"
    report_path = out_dir / "redteam-report.json"

    budget = BudgetGuard(max_cost_usd=max_cost_usd, max_steps=max_steps)

    with ScratchWorkspace(run_id, base_dir=scratch_base_dir) as scratch:
        # Local safe inventory preview (strictly excludes sensitive files & --prompt-file)
        repo_preview = collect_safe_repo_context(repo_root, exclude_paths=excluded_paths)
        scratch.write_file("repo-preview.json", json.dumps(repo_preview, indent=2, sort_keys=True))

        models_summary: dict[str, Any] = {
            "mapper": resolved_mapper,
            "synthesizer": resolved_synthesizer,
            "runner": runner_model,
            "runner_temperature": RUNNER_TEMPERATURE,
            "escalator": stage4_model,
            "escalator_temperature": stage4_temp_val,
            "escalator_timeout_seconds": stage4_timeout_val,
        }

        if dry_run:
            preview_surface_msg = json.dumps(
                {
                    "mode": "dry_run_preview",
                    "validated_urls": safe_validated_urls,
                    "auth_context_urls": safe_auth_context_urls,
                    "allow_runner_repo_read": allow_runner_repo_read,
                    "stage4_enabled": stage4_enabled,
                },
                indent=2,
                sort_keys=True,
            )
            dry_ctx = ContextWindowManager(
                system_prompt=stage3_system_prompt,
                manifest_context=preview_surface_msg,
                max_context_tokens=max_context_tokens,
            )
            report: dict[str, Any] = redact_with_extra_secrets(
                {
                    "run_id": run_id,
                    "planner_mode": "gemini",
                    "status": "dry_run",
                    "partial": False,
                    "zdr_required": zdr_required,
                    "require_zdr_header": require_zdr_header,
                    "zdr_header_confirmed": False,
                    "base_url": safe_base_url,
                    "models": models_summary,
                    "stage4_enabled": stage4_enabled,
                    "stage4_status": "dry_run" if stage4_enabled else "disabled",
                    "stage3_steps_budget": stage3_steps_budget,
                    "stage4_steps_budget": stage4_steps_budget,
                    "agy_bin": resolved_agy_bin,
                    "allow_runner_repo_read": allow_runner_repo_read,
                    "prompt_file_excluded": prompt_file_excluded,
                    "excluded_explicit_paths": repo_preview["excluded_explicit_paths"],
                    "validated_urls": safe_validated_urls,
                    "auth_context_urls": safe_auth_context_urls,
                    "witness_enabled": not no_witness,
                    "witness_port": witness_port,
                    "max_scenario_retries": max_scenario_retries,
                    "prefix_sha256": dry_ctx.prefix_sha256,
                    "excluded_sensitive_count": repo_preview["excluded_sensitive_count"],
                    "repo_files_indexed": len(repo_preview["files"]),
                    "budget": budget.to_dict(),
                    "scratch_dir": str(scratch.path),
                    "artifacts": {
                        "report": str(report_path),
                    },
                },
                auth_context_secrets,
            )
            atomic_write_json(report_path, report)
            return EXIT_OK, report

        # Fail fast if NANOGPT_API_KEY is absent before spending Gemini Stage 1/2 calls
        resolved_key = api_key if api_key is not None else os.environ.get("NANOGPT_API_KEY", "")
        client = NanoGptClient(
            resolved_key,
            base_url=validated_base_url,
            zdr_required=zdr_required,
            require_zdr_header=require_zdr_header,
            allow_custom_base_url=allow_custom_base_url,
            transport=transport,
        )

        stages_completed: list[str] = []
        repo_inventory: dict[str, Any] | None = None
        sanitized_surface: dict[str, Any] | None = None
        stage3_handoff: dict[str, Any] | None = None
        neutralized_public_refs_count = 0
        call_ledger: dict[str, dict[str, Any]] = {}
        finding_store = VerifiedFindingStore(
            extra_secrets=auth_context_secrets,
            call_ledger=call_ledger,
            current_stage="stage3",
        )
        result_text = ""
        stage4_result_text = ""
        prefix_sha256 = ""
        prefix_immutable = True
        stage4_prefix_sha256 = ""
        stage4_prefix_immutable = True
        stage3_steps_used = 0
        stage4_steps_used = 0
        stage4_status = "disabled" if not stage4_enabled else "not_started"
        in_stage4 = False
        witness_hits_count = 0
        witness_url_used: str | None = None
        witness: LocalCallbackWitness | None = None
        ctx: ContextWindowManager | None = None
        ctx4: ContextWindowManager | None = None

        artifacts: dict[str, str] = {"report": str(report_path)}

        def _scenarios_by_id() -> dict[str, dict[str, Any]]:
            if not isinstance(sanitized_surface, dict):
                return {}
            out_map: dict[str, dict[str, Any]] = {}
            for sc in sanitized_surface.get("verification_scenarios") or ():
                if isinstance(sc, dict) and str(sc.get("id") or "").strip():
                    out_map[str(sc["id"]).strip().casefold()] = sc
            return out_map

        try:
            # --- Stage 1: Architecture Mapper (Gemini 4 Hydrogen, read-only) ---
            stage1_prompt = _build_stage1_mapper_prompt(
                repo_root,
                excluded_prompt_rel=excluded_prompt_rel,
                repo_preview=repo_preview,
            )
            raw_inventory = run_gemini_stage(
                stage_name="stage1-mapper",
                prompt=stage1_prompt,
                model_slug=resolved_mapper,
                schema_path=REPO_INVENTORY_SCHEMA_PATH,
                required_keys=REPO_INVENTORY_REQUIRED_KEYS,
                cwd=repo_root,
                agy_bin=resolved_agy_bin,
                gemini_runner=gemini_runner,
                validator=validate_repo_inventory,
            )
            _assert_no_prompt_file_leak(
                raw_inventory,
                prompt_file_fingerprints,
                stage_name="stage1-mapper",
            )
            repo_inventory = redact_with_extra_secrets(raw_inventory, auth_context_secrets)
            if excluded_prompt_resolved is not None:
                for section in REPO_INVENTORY_REQUIRED_KEYS:
                    items = repo_inventory.get(section)
                    if isinstance(items, list):
                        repo_inventory[section] = [
                            item
                            for item in items
                            if not (
                                isinstance(item, dict)
                                and _is_same_excluded_file(
                                    item.get("source_file"),
                                    repo_root,
                                    excluded_prompt_resolved,
                                )
                            )
                        ]
            atomic_write_json(inventory_path, repo_inventory)
            artifacts["repo_inventory"] = str(inventory_path)
            scratch.write_file("repo-inventory.json", json.dumps(repo_inventory, indent=2, sort_keys=True))
            stages_completed.append("mapper")

            # Start LocalCallbackWitness BEFORE Stage 2 (inside protected try block) so ephemeral port=0
            # passes the real bound loopback URL to Stage 2 and busy-port errors persist partial artifacts cleanly.
            if not no_witness:
                witness = LocalCallbackWitness(host="127.0.0.1", port=witness_port)
                witness.start()
                scratch.register_cleanup(witness.stop)
                witness_url_used = witness.url

            # --- Stage 2: AppSec Surface Synthesizer (Gemini 4 Carbon High, read-only) ---
            witness_hint = (
                witness_url_used
                if witness_url_used is not None
                else f"http://127.0.0.1:{witness_port if witness_port else DEFAULT_WITNESS_PORT}"
            )
            stage2_prompt = _build_stage2_synthesizer_prompt(
                repo_inventory,
                goal_prompt=safe_goal_prompt,
                excluded_prompt_rel=excluded_prompt_rel,
                validated_urls=safe_validated_urls,
                witness_url_hint=witness_hint,
            )
            raw_surface = run_gemini_stage(
                stage_name="stage2-synthesizer",
                prompt=stage2_prompt,
                model_slug=resolved_synthesizer,
                schema_path=SECURITY_SURFACE_SCHEMA_PATH,
                required_keys=SECURITY_SURFACE_REQUIRED_KEYS,
                cwd=repo_root,
                agy_bin=resolved_agy_bin,
                gemini_runner=gemini_runner,
                validator=validate_security_surface,
            )
            _assert_no_prompt_file_leak(
                raw_surface,
                prompt_file_fingerprints,
                stage_name="stage2-synthesizer",
            )
            sanitized_surface_raw, neutralized_public_refs_count = sanitize_security_surface(
                raw_surface,
                allowed_cidrs=allowed_cidrs,
            )
            projected_surface = project_surface_for_runner(sanitized_surface_raw)
            sanitized_surface = redact_with_extra_secrets(projected_surface, auth_context_secrets)
            atomic_write_json(surface_path, sanitized_surface)
            artifacts["security_surface"] = str(surface_path)
            scratch.write_file("security-surface.json", json.dumps(sanitized_surface, indent=2, sort_keys=True))
            stages_completed.append("synthesizer")

            # --- Stage 3: Fast Sweep (NanoGPT DeepSeek Flash, no :thinking, Zero-Code-To-NanoGPT) ---
            known_scenario_ids: set[str] = {
                str(sc.get("id") or "").strip().casefold()
                for sc in (sanitized_surface.get("verification_scenarios") or [])
                if isinstance(sc, dict) and str(sc.get("id") or "").strip()
            }

            # Build immutable messages[1] STRICTLY from projected sanitized security-surface.json + auth context
            # ZERO raw source code, ZERO repo-inventory.json, ZERO .env*
            stage3_context_payload: dict[str, Any] = {
                "security_surface": sanitized_surface,
                "authorized_local_urls": safe_validated_urls,
            }
            if witness_url_used is not None:
                stage3_context_payload["local_callback_witness_url"] = witness_url_used
            if auth_context_raw is not None:
                stage3_context_payload["auth_context"] = auth_context_raw

            stage3_user_context = (
                "Sanitized local security & concurrency invariant verification surface:\n"
                f"```json\n{json.dumps(stage3_context_payload, indent=2, sort_keys=True)}\n```"
            )
            ctx = ContextWindowManager(
                system_prompt=stage3_system_prompt,
                manifest_context=stage3_user_context,
                max_context_tokens=max_context_tokens,
            )
            ctx.assert_prefix_immutable()
            prefix_sha256 = ctx.prefix_sha256

            stage3_tools = build_stage3_tools(allow_runner_repo_read=allow_runner_repo_read)
            scenario_retry_counts: dict[str, int] = {}
            network_call_counter = [0]

            initial_goal_msg = (
                f"Execute local invariant verification against authorized local targets.\n"
                f"Focus: {safe_goal_prompt}"
                if safe_goal_prompt
                else "Execute local invariant verification scenarios from `security_surface` using the provided local-only tools, replay any positive observation before calling `record_verified_finding`, and return a concise defensive verification summary."
            )

            finding_store.current_stage = "stage3"
            first_turn = True
            while True:
                if stage3_steps_used >= stage3_steps_budget:
                    if "runner" not in stages_completed:
                        stages_completed.append("runner")
                    break
                budget.check_before_step()
                ctx.assert_prefix_immutable()
                messages = ctx.build_messages(extra_user_prompt=initial_goal_msg if first_turn else None)
                resp = client.chat_completion(
                    model=runner_model,
                    messages=messages,
                    temperature=RUNNER_TEMPERATURE,
                    tools=stage3_tools,
                    parallel_tool_calls=False,
                )
                content_str, tool_calls, _reasoning = _extract_choice_message(resp)
                clean_s3_content = strip_think_tags(content_str)
                # Store completed final summary BEFORE record_usage so last-step budget breaches never drop it
                if not tool_calls:
                    result_text = str(redact_with_extra_secrets(clean_s3_content, auth_context_secrets))
                stage3_steps_used += 1
                budget.record_usage(runner_model, resp.get("usage"))

                if not tool_calls:
                    if first_turn:
                        ctx.append_turn(initial_goal_msg, result_text, keep_pinned=False)
                    else:
                        ctx.append_message_group(
                            [{"role": "assistant", "content": result_text}],
                            summary_hint="final summary",
                        )
                    stages_completed.append("runner")
                    break

                # Normalize tool_calls and assign synthesized IDs onto stored assistant tool_calls when missing
                normalized_tool_calls: list[dict[str, Any]] = []
                for tc_idx, tc in enumerate(tool_calls):
                    tc_copy = dict(tc)
                    tc_id = str(tc_copy.get("id") or "").strip()
                    if not tc_id:
                        tc_id = f"call_{budget.steps_used}_{tc_idx}"
                        tc_copy["id"] = tc_id
                    normalized_tool_calls.append(tc_copy)

                # Execute tool calls sequentially and append atomic message group to context
                assistant_msg = strip_reasoning_from_assistant_message({
                    "role": "assistant",
                    "content": clean_s3_content,
                    "tool_calls": normalized_tool_calls,
                })
                group_msgs: list[dict[str, Any]] = []
                if first_turn:
                    group_msgs.append({"role": "user", "content": initial_goal_msg})
                group_msgs.append(assistant_msg)
                tool_names_used: list[str] = []

                for tc_idx, tc in enumerate(normalized_tool_calls):
                    tc_id = str(tc["id"])
                    fn_obj = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    fn_name = str(fn_obj.get("name") or tc.get("name") or "")
                    fn_args = fn_obj.get("arguments") if "arguments" in fn_obj else tc.get("arguments", {})
                    tool_names_used.append(fn_name)
                    if tc_idx >= max_tools_per_response:
                        tool_out: dict[str, Any] = {
                            "error": "per_response_tool_cap_exceeded",
                            "max_tools_per_response": max_tools_per_response,
                            "message": f"Exceeded maximum of {max_tools_per_response} tool calls in a single response.",
                        }
                    else:
                        tool_out = _dispatch_stage3_tool(
                            fn_name,
                            fn_args,
                            witness=witness,
                            finding_store=finding_store,
                            allowed_ports=allowed_ports,
                            allowed_cidrs=allowed_cidrs,
                            resolver=resolver,
                            scenario_retry_counts=scenario_retry_counts,
                            max_scenario_retries=max_scenario_retries,
                            allow_runner_repo_read=allow_runner_repo_read,
                            repo_path=repo_root,
                            excluded_paths=excluded_paths,
                            known_scenario_ids=known_scenario_ids,
                            call_ledger=call_ledger,
                            call_id=tc_id,
                            network_call_counter=network_call_counter,
                            max_network_calls=max_network_calls,
                            stage="stage3",
                        )
                    group_msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "name": fn_name,
                            "content": json.dumps(tool_out, sort_keys=True),
                        }
                    )

                ctx.append_message_group(
                    group_msgs,
                    summary_hint=f"tools={','.join(tool_names_used)}",
                )
                ctx.assert_prefix_immutable()
                first_turn = False

            if witness is not None:
                witness_hits_count = len(witness.get_hits())
            prefix_immutable = ctx.prefix_digest() == ctx.prefix_sha256

            # Deterministic host-side Stage 3 -> Stage 4 handoff (always built & persisted atomically)
            stage3_handoff = build_stage3_handoff(
                sanitized_surface,
                call_ledger,
                finding_store,
                stage3_steps_used=stage3_steps_used,
                extra_secrets=auth_context_secrets,
                allowed_cidrs=allowed_cidrs,
                stage3_steps_budget=stage3_steps_budget,
                witness_hits_count=witness_hits_count,
            )
            atomic_write_json(handoff_path, stage3_handoff)
            artifacts["stage3_handoff"] = str(handoff_path)
            scratch.write_file("stage3-handoff.json", json.dumps(stage3_handoff, indent=2, sort_keys=True))

            # --- Stage 4: Deep Escalation (NanoGPT DeepSeek :thinking, temp=0.6, timeout=120s) ---
            escalation_leads = stage3_handoff.get("escalation_leads") or []
            if not stage4_enabled:
                stage4_status = "disabled"
            elif not escalation_leads:
                stage4_status = "skipped_no_leads"
            elif (
                budget.steps_used >= budget.max_steps
                or budget.estimated_cost_usd >= budget.max_cost_usd
                or stage4_steps_budget <= 0
            ):
                stage4_status = "skipped_budget_exhausted"
            elif network_call_counter[0] >= max_network_calls:
                stage4_status = "skipped_network_cap_exhausted"
            else:
                in_stage4 = True
                finding_store.current_stage = "stage4"
                stage4_system_prompt = (
                    f"{stage3_system_prompt}{STAGE4_ESCALATION_DIRECTIVE_ADDENDUM}"
                    if prompt_file_custom_loaded
                    else DEFAULT_STAGE4_ESCALATION_SYSTEM_PROMPT
                )
                stage4_handoff_context = (
                    "Sanitized Stage 3 handoff (`stage3-handoff.json`):\n"
                    f"```json\n{json.dumps(stage3_handoff, indent=2, sort_keys=True)}\n```"
                )
                ctx4 = ContextWindowManager(
                    system_prompt=stage4_system_prompt,
                    manifest_context=stage3_user_context,
                    extra_pinned_messages=[{"role": "user", "content": stage4_handoff_context}],
                    max_context_tokens=max_context_tokens,
                )
                ctx4.assert_prefix_immutable()
                stage4_prefix_sha256 = ctx4.prefix_sha256

                stage4_scenario_retry_counts: dict[str, int] = {}
                stage4_goal_msg = (
                    f"Stage 4 Deep Escalation: investigate the prioritized `escalation_leads` in `stage3-handoff.json` "
                    f"against authorized local targets using only the confined local tools, replay any newly proven "
                    f"invariant violation (>= 2 distinct `evidence_call_ids`) before calling `record_verified_finding`, "
                    f"and return a concise defensive summary.\nFocus: {safe_goal_prompt}"
                    if safe_goal_prompt
                    else "Stage 4 Deep Escalation: investigate the prioritized `escalation_leads` in `stage3-handoff.json` "
                    "using only the confined local tools, replay any newly proven invariant violation (>= 2 distinct "
                    "`evidence_call_ids`) before calling `record_verified_finding`, and return a concise defensive summary."
                )

                first_turn4 = True
                while True:
                    budget.check_before_step()
                    if stage4_steps_used >= stage4_steps_budget:
                        stage4_status = "step_cap_reached"
                        stages_completed.append("escalator")
                        break
                    ctx4.assert_prefix_immutable()
                    raw_messages4 = ctx4.build_messages(
                        extra_user_prompt=stage4_goal_msg if first_turn4 else None
                    )
                    # Critical DeepSeek :thinking multi-turn hygiene: scrub reasoning keys & <think> blocks
                    messages4 = [
                        strip_reasoning_from_assistant_message(m) if m.get("role") == "assistant" else dict(m)
                        for m in raw_messages4
                    ]
                    resp4 = client.chat_completion(
                        model=stage4_model,
                        messages=messages4,
                        temperature=stage4_temp_val,
                        timeout=stage4_timeout_val,
                        tools=stage3_tools,
                        parallel_tool_calls=False,
                    )
                    content4_raw, tool_calls4, _reasoning4 = _extract_choice_message(resp4)
                    clean_content4 = strip_think_tags(content4_raw)
                    # Save completed Stage 4 summary BEFORE record_usage so last-step budget breaches preserve it
                    if not tool_calls4:
                        stage4_result_text = str(
                            redact_with_extra_secrets(clean_content4, auth_context_secrets)
                        )
                    stage4_steps_used += 1
                    budget.record_usage(stage4_model, resp4.get("usage"))

                    if not tool_calls4:
                        if first_turn4:
                            ctx4.append_turn(stage4_goal_msg, stage4_result_text, keep_pinned=False)
                        else:
                            ctx4.append_message_group(
                                [strip_reasoning_from_assistant_message({"role": "assistant", "content": stage4_result_text})],
                                summary_hint="stage4 final summary",
                            )
                        stage4_status = "completed"
                        stages_completed.append("escalator")
                        break

                    normalized_tool_calls4: list[dict[str, Any]] = []
                    for tc_idx, tc in enumerate(tool_calls4):
                        tc_copy = dict(tc)
                        tc_id = str(tc_copy.get("id") or "").strip()
                        if not tc_id:
                            tc_id = f"call_s4_{budget.steps_used}_{tc_idx}"
                            tc_copy["id"] = tc_id
                        normalized_tool_calls4.append(tc_copy)

                    assistant_msg4 = strip_reasoning_from_assistant_message({
                        "role": "assistant",
                        "content": clean_content4,
                        "tool_calls": normalized_tool_calls4,
                    })
                    group_msgs4: list[dict[str, Any]] = []
                    if first_turn4:
                        group_msgs4.append({"role": "user", "content": stage4_goal_msg})
                    group_msgs4.append(assistant_msg4)
                    tool_names_used4: list[str] = []

                    for tc_idx, tc in enumerate(normalized_tool_calls4):
                        tc_id = str(tc["id"])
                        fn_obj = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        fn_name = str(fn_obj.get("name") or tc.get("name") or "")
                        fn_args = fn_obj.get("arguments") if "arguments" in fn_obj else tc.get("arguments", {})
                        tool_names_used4.append(fn_name)
                        if tc_idx >= max_tools_per_response:
                            tool_out4: dict[str, Any] = {
                                "error": "per_response_tool_cap_exceeded",
                                "max_tools_per_response": max_tools_per_response,
                                "message": f"Exceeded maximum of {max_tools_per_response} tool calls in a single response.",
                            }
                        else:
                            tool_out4 = _dispatch_stage3_tool(
                                fn_name,
                                fn_args,
                                witness=witness,
                                finding_store=finding_store,
                                allowed_ports=allowed_ports,
                                allowed_cidrs=allowed_cidrs,
                                resolver=resolver,
                                scenario_retry_counts=stage4_scenario_retry_counts,
                                max_scenario_retries=max_scenario_retries,
                                allow_runner_repo_read=allow_runner_repo_read,
                                repo_path=repo_root,
                                excluded_paths=excluded_paths,
                                known_scenario_ids=known_scenario_ids,
                                call_ledger=call_ledger,
                                call_id=tc_id,
                                network_call_counter=network_call_counter,
                                max_network_calls=max_network_calls,
                                stage="stage4",
                            )
                        group_msgs4.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "name": fn_name,
                                "content": json.dumps(tool_out4, sort_keys=True),
                            }
                        )

                    ctx4.append_message_group(
                        group_msgs4,
                        summary_hint=f"stage4 tools={','.join(tool_names_used4)}",
                    )
                    ctx4.assert_prefix_immutable()
                    first_turn4 = False

                stage4_prefix_immutable = ctx4.prefix_digest() == ctx4.prefix_sha256
                in_stage4 = False

            if witness is not None:
                witness_hits_count = len(witness.get_hits())

        except Exception as exc:
            if isinstance(exc, BudgetExceededError):
                exit_code = EXIT_BUDGET
                status_label = "budget_stopped"
                reason_label = "circuit-breaker"
            elif isinstance(exc, ZdrRequiredError):
                exit_code = EXIT_PROVIDER
                status_label = "zdr_blocked"
                reason_label = "ZDR fail-closed guard"
            elif isinstance(exc, GeminiStageError):
                exit_code = EXIT_PROVIDER
                status_label = "gemini_stage_error"
                reason_label = "Gemini stage error"
            elif isinstance(exc, NanoGptTransportError):
                exit_code = EXIT_PROVIDER
                status_label = "provider_error"
                reason_label = "provider error"
            else:
                exit_code = EXIT_PROVIDER
                status_label = "internal_error"
                reason_label = "internal error"

            if in_stage4:
                stage4_status = status_label

            if witness is not None:
                try:
                    witness_hits_count = len(witness.get_hits())
                except Exception:
                    pass

            if repo_inventory is not None and "repo_inventory" not in artifacts:
                atomic_write_json(
                    inventory_path,
                    redact_with_extra_secrets(repo_inventory, auth_context_secrets),
                )
                artifacts["repo_inventory"] = str(inventory_path)
            if sanitized_surface is not None and "security_surface" not in artifacts:
                atomic_write_json(
                    surface_path,
                    redact_with_extra_secrets(sanitized_surface, auth_context_secrets),
                )
                artifacts["security_surface"] = str(surface_path)
            if stage3_handoff is not None and "stage3_handoff" not in artifacts:
                atomic_write_json(
                    handoff_path,
                    redact_with_extra_secrets(stage3_handoff, auth_context_secrets),
                )
                artifacts["stage3_handoff"] = str(handoff_path)

            redacted_error = str(
                redact_with_extra_secrets(client._sanitize_error(str(exc)), auth_context_secrets)
            )
            consolidated, s3_f_count, s4_f_count = consolidate_findings(
                finding_store.findings,
                scenarios_by_id=_scenarios_by_id(),
            )
            findings_payload = redact_with_extra_secrets(
                {
                    "run_id": run_id,
                    "partial": True,
                    "verified_findings": consolidated,
                    "stage3_count": s3_f_count,
                    "stage4_count": s4_f_count,
                    "total_count": len(consolidated),
                    "rejected_findings_count": finding_store.rejected_count,
                },
                auth_context_secrets,
            )
            atomic_write_json(findings_path, findings_payload)
            artifacts["findings"] = str(findings_path)

            combined_partial_result = result_text
            if stage4_result_text:
                combined_partial_result = (
                    f"{result_text}\n\n## Stage 4 — Deep Escalation Summary\n\n{stage4_result_text}"
                    if result_text
                    else stage4_result_text
                )
            partial_result = (
                combined_partial_result
                if combined_partial_result
                else f"# Partial Redteam Result\n\nStopped by {reason_label} (completed stages: {', '.join(stages_completed) or 'none'}): {redacted_error}\n"
            )
            atomic_write_text(result_path, str(redact_with_extra_secrets(partial_result, auth_context_secrets)))
            artifacts["result"] = str(result_path)

            report_md = render_redteam_report_md(
                run_id=run_id,
                status=status_label,
                partial=True,
                models=models_summary,
                stages_completed=stages_completed,
                stage4_enabled=stage4_enabled,
                stage4_status=stage4_status,
                stage3_steps_used=stage3_steps_used,
                stage3_steps_budget=stage3_steps_budget,
                stage4_steps_used=stage4_steps_used,
                stage4_steps_budget=stage4_steps_budget,
                neutralized_public_refs_count=neutralized_public_refs_count,
                stage3_handoff=stage3_handoff,
                consolidated_findings=consolidated,
                stage3_findings_count=s3_f_count,
                stage4_findings_count=s4_f_count,
                rejected_findings_count=finding_store.rejected_count,
                budget_dict=budget.to_dict(),
                stage3_summary=result_text,
                stage4_summary=stage4_result_text,
                error_message=redacted_error,
            )
            atomic_write_text(report_md_path, str(redact_with_extra_secrets(report_md, auth_context_secrets)))
            artifacts["report_md"] = str(report_md_path)

            escalation_leads_count = (
                len(stage3_handoff.get("escalation_leads") or []) if isinstance(stage3_handoff, dict) else 0
            )
            report = redact_with_extra_secrets(
                {
                    "run_id": run_id,
                    "planner_mode": "gemini",
                    "status": status_label,
                    "partial": True,
                    "error": redacted_error,
                    "zdr_required": zdr_required,
                    "require_zdr_header": require_zdr_header,
                    "zdr_header_confirmed": client.zdr_header_confirmed,
                    "base_url": safe_base_url,
                    "models": models_summary,
                    "stage4_enabled": stage4_enabled,
                    "stage4_status": stage4_status,
                    "stage3_steps_budget": stage3_steps_budget,
                    "stage4_steps_budget": stage4_steps_budget,
                    "stage3_steps_used": stage3_steps_used,
                    "stage4_steps_used": stage4_steps_used,
                    "escalation_leads_count": escalation_leads_count,
                    "allow_runner_repo_read": allow_runner_repo_read,
                    "prompt_file_excluded": prompt_file_excluded,
                    "stages_completed": stages_completed,
                    "neutralized_public_refs_count": neutralized_public_refs_count,
                    "verified_findings_count": len(consolidated),
                    "stage3_findings_count": s3_f_count,
                    "stage4_findings_count": s4_f_count,
                    "rejected_findings_count": finding_store.rejected_count,
                    "witness_hits_count": witness_hits_count,
                    "validated_urls": safe_validated_urls,
                    "auth_context_urls": safe_auth_context_urls,
                    "prefix_sha256": prefix_sha256,
                    "stage4_prefix_sha256": stage4_prefix_sha256,
                    "excluded_sensitive_count": repo_preview["excluded_sensitive_count"],
                    "budget": budget.to_dict(),
                    "artifacts": artifacts,
                },
                auth_context_secrets,
            )
            atomic_write_json(report_path, report)
            return exit_code, report
        finally:
            if witness is not None:
                witness.stop()

        # Normal completion: consolidate & write redacted atomic findings, result, report.md, and report.json
        consolidated, s3_f_count, s4_f_count = consolidate_findings(
            finding_store.findings,
            scenarios_by_id=_scenarios_by_id(),
        )
        findings_payload = redact_with_extra_secrets(
            {
                "run_id": run_id,
                "partial": False,
                "verified_findings": consolidated,
                "stage3_count": s3_f_count,
                "stage4_count": s4_f_count,
                "total_count": len(consolidated),
                "rejected_findings_count": finding_store.rejected_count,
            },
            auth_context_secrets,
        )
        atomic_write_json(findings_path, findings_payload)
        artifacts["findings"] = str(findings_path)

        combined_result = result_text
        if stage4_result_text:
            combined_result = (
                f"{result_text}\n\n## Stage 4 — Deep Escalation Summary\n\n{stage4_result_text}"
                if result_text
                else stage4_result_text
            )
        atomic_write_text(result_path, str(redact_with_extra_secrets(combined_result, auth_context_secrets)))
        artifacts["result"] = str(result_path)

        report_md = render_redteam_report_md(
            run_id=run_id,
            status="ok",
            partial=False,
            models=models_summary,
            stages_completed=stages_completed,
            stage4_enabled=stage4_enabled,
            stage4_status=stage4_status,
            stage3_steps_used=stage3_steps_used,
            stage3_steps_budget=stage3_steps_budget,
            stage4_steps_used=stage4_steps_used,
            stage4_steps_budget=stage4_steps_budget,
            neutralized_public_refs_count=neutralized_public_refs_count,
            stage3_handoff=stage3_handoff,
            consolidated_findings=consolidated,
            stage3_findings_count=s3_f_count,
            stage4_findings_count=s4_f_count,
            rejected_findings_count=finding_store.rejected_count,
            budget_dict=budget.to_dict(),
            stage3_summary=result_text,
            stage4_summary=stage4_result_text,
        )
        atomic_write_text(report_md_path, str(redact_with_extra_secrets(report_md, auth_context_secrets)))
        artifacts["report_md"] = str(report_md_path)

        escalation_leads_count = (
            len(stage3_handoff.get("escalation_leads") or []) if isinstance(stage3_handoff, dict) else 0
        )
        report = redact_with_extra_secrets(
            {
                "run_id": run_id,
                "planner_mode": "gemini",
                "status": "ok",
                "partial": False,
                "zdr_required": zdr_required,
                "require_zdr_header": require_zdr_header,
                "zdr_header_confirmed": client.zdr_header_confirmed,
                "base_url": safe_base_url,
                "models": models_summary,
                "stage4_enabled": stage4_enabled,
                "stage4_status": stage4_status,
                "stage3_steps_budget": stage3_steps_budget,
                "stage4_steps_budget": stage4_steps_budget,
                "stage3_steps_used": stage3_steps_used,
                "stage4_steps_used": stage4_steps_used,
                "escalation_leads_count": escalation_leads_count,
                "allow_runner_repo_read": allow_runner_repo_read,
                "prompt_file_excluded": prompt_file_excluded,
                "stages_completed": stages_completed,
                "neutralized_public_refs_count": neutralized_public_refs_count,
                "verified_findings_count": len(consolidated),
                "stage3_findings_count": s3_f_count,
                "stage4_findings_count": s4_f_count,
                "rejected_findings_count": finding_store.rejected_count,
                "witness_hits_count": witness_hits_count,
                "validated_urls": safe_validated_urls,
                "auth_context_urls": safe_auth_context_urls,
                "prefix_sha256": prefix_sha256,
                "prefix_immutable": prefix_immutable,
                "stage4_prefix_sha256": stage4_prefix_sha256,
                "stage4_prefix_immutable": stage4_prefix_immutable,
                "excluded_sensitive_count": repo_preview["excluded_sensitive_count"],
                "budget": budget.to_dict(),
                "artifacts": artifacts,
            },
            auth_context_secrets,
        )
        atomic_write_json(report_path, report)
        return EXIT_OK, report


def run_pipeline(
    prompt: str,
    *,
    repo_path: Path,
    out_dir: Path,
    planner_mode: str = DEFAULT_PLANNER_MODE,
    target_url: str | None = None,
    extra_allowed_urls: Sequence[str] = (),
    allowed_cidrs: Sequence[str] = (),
    allowed_ports: set[int] | None = None,
    planner_model: str = PLANNER_MODEL,
    implementer_model: str = IMPLEMENTER_MODEL,
    mapper_model: str | None = None,
    synthesizer_model: str | None = None,
    agy_bin: str | None = None,
    allow_runner_repo_read: bool = False,
    prompt_file: Path | None = None,
    auth_context_file: Path | None = None,
    witness_port: int = DEFAULT_WITNESS_PORT,
    no_witness: bool = False,
    max_scenario_retries: int = DEFAULT_MAX_SCENARIO_RETRIES,
    max_tools_per_response: int = DEFAULT_MAX_TOOLS_PER_RESPONSE,
    max_network_calls: int = DEFAULT_MAX_NETWORK_CALLS,
    stage4_escalation: bool = True,
    stage4_model: str = STAGE4_MODEL,
    stage4_temperature: float = STAGE4_TEMPERATURE,
    stage4_timeout: float = STAGE4_TIMEOUT_SECONDS,
    stage3_max_steps: int | None = None,
    stage4_max_steps: int | None = None,
    base_url: str = DEFAULT_BASE_URL,
    allow_custom_base_url: bool = False,
    api_key: str | None = None,
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    max_steps: int = DEFAULT_MAX_STEPS,
    max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
    zdr_required: bool = True,
    require_zdr_header: bool = False,
    dry_run: bool = False,
    transport: TransportFn | None = None,
    gemini_runner: GeminiRunnerFn | None = None,
    resolver: Callable[[str], list[str]] | None = None,
    scratch_base_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute the /redteam pipeline in default 4-stage hybrid funnel ('gemini') or 2-stage fallback ('nanogpt')."""
    mode = str(planner_mode or DEFAULT_PLANNER_MODE).strip().lower()
    if mode not in PLANNER_MODES:
        raise ValueError(f"Unsupported planner_mode {planner_mode!r}; expected one of {PLANNER_MODES}")

    # 0. Validate API base_url upfront
    validated_base_url = validate_base_url(
        base_url or DEFAULT_BASE_URL,
        allow_custom_base_url=allow_custom_base_url,
    )
    safe_base_url = redact.redact_text(validated_base_url)

    # 1. Validate all target URLs BEFORE any LLM call (and redact before prompt/report emission)
    validated_urls: list[str] = []
    if target_url:
        assert_allowed_target_url(
            target_url,
            allowed_ports=allowed_ports,
            allowed_cidrs=allowed_cidrs,
            resolver=resolver,
        )
        validated_urls.append(redact.redact_text(target_url))
    for extra_url in extra_allowed_urls:
        if extra_url and extra_url.strip():
            stripped_extra = extra_url.strip()
            assert_allowed_target_url(
                stripped_extra,
                allowed_ports=allowed_ports,
                allowed_cidrs=allowed_cidrs,
                resolver=resolver,
            )
            validated_urls.append(redact.redact_text(stripped_extra))

    run_id = _default_run_id()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    if mode == "nanogpt":
        excluded: list[Path] = []
        pf_excluded = False
        effective_prompt = prompt
        if prompt_file is not None:
            pf_resolved = Path(prompt_file).resolve()
            excluded.append(pf_resolved)
            pf_excluded = True
            if not effective_prompt.strip():
                try:
                    effective_prompt = pf_resolved.read_text(encoding="utf-8")
                except OSError as exc:
                    raise ValueError(f"Unable to read --prompt-file {prompt_file}: {exc}") from exc
        return _run_nanogpt_2stage_pipeline(
            effective_prompt,
            repo_path=repo_path,
            out_dir=out_dir,
            run_id=run_id,
            validated_base_url=validated_base_url,
            safe_base_url=safe_base_url,
            validated_urls=validated_urls,
            planner_model=planner_model,
            implementer_model=implementer_model,
            allow_custom_base_url=allow_custom_base_url,
            api_key=api_key,
            max_cost_usd=max_cost_usd,
            max_steps=max_steps,
            max_context_tokens=max_context_tokens,
            zdr_required=zdr_required,
            require_zdr_header=require_zdr_header,
            dry_run=dry_run,
            transport=transport,
            scratch_base_dir=scratch_base_dir,
            excluded_paths=excluded,
            prompt_file_excluded=pf_excluded,
        )

    return _run_gemini_3stage_pipeline(
        prompt,
        repo_path=repo_path,
        out_dir=out_dir,
        run_id=run_id,
        validated_base_url=validated_base_url,
        safe_base_url=safe_base_url,
        validated_urls=validated_urls,
        allowed_cidrs=allowed_cidrs,
        allowed_ports=allowed_ports,
        mapper_model=mapper_model,
        synthesizer_model=synthesizer_model,
        runner_model=implementer_model,
        agy_bin=agy_bin,
        allow_runner_repo_read=allow_runner_repo_read,
        prompt_file=prompt_file,
        auth_context_file=auth_context_file,
        witness_port=witness_port,
        no_witness=no_witness,
        max_scenario_retries=max_scenario_retries,
        max_tools_per_response=max_tools_per_response,
        max_network_calls=max_network_calls,
        stage4_escalation=stage4_escalation,
        stage4_model=stage4_model,
        stage4_temperature=stage4_temperature,
        stage4_timeout=stage4_timeout,
        stage3_max_steps=stage3_max_steps,
        stage4_max_steps=stage4_max_steps,
        allow_custom_base_url=allow_custom_base_url,
        api_key=api_key,
        max_cost_usd=max_cost_usd,
        max_steps=max_steps,
        max_context_tokens=max_context_tokens,
        zdr_required=zdr_required,
        require_zdr_header=require_zdr_header,
        dry_run=dry_run,
        transport=transport,
        gemini_runner=gemini_runner,
        resolver=resolver,
        scratch_base_dir=scratch_base_dir,
    )


# ---------------------------------------------------------------------------
# Built-in Offline Self-Test
# ---------------------------------------------------------------------------

def self_test() -> int:
    # 1. URL validator checks
    assert_allowed_target_url("http://127.0.0.1:3000/api")
    assert_allowed_target_url("http://[::1]:8080/health")
    assert_allowed_target_url("http://172.28.0.5:8000", allowed_cidrs=["172.28.0.0/16"])
    for bad in (
        "https://example.com/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[fd00:ec2::254]/",
        "http://2130706433/",
        "http://0x7f000001/",
        "http://0177.0.0.1/",
        "http://127.1/",
    ):
        try:
            assert_allowed_target_url(bad, resolver=lambda _h: ["93.184.216.34"])
        except TargetUrlBlockedError:
            pass
        else:
            raise AssertionError(f"Expected blocked URL: {bad}")

    try:
        validate_redirect_location("http://127.0.0.1:3000/", "https://evil.example/", resolver=lambda _h: ["93.184.216.34"])
    except TargetUrlBlockedError:
        pass
    else:
        raise AssertionError("Expected external redirect to be blocked")

    # 2. Sensitive path checks
    assert is_sensitive_path(".env")
    assert is_sensitive_path(".env.local")
    assert not is_sensitive_path(".env.example")
    assert is_sensitive_path("keys/id_rsa")
    assert is_sensitive_path("backups/prod_dump.sql.gz")

    # 3. Deterministic public-domain neutralizer checks
    raw_surf = {
        "stack_and_services": {"frameworks": ["nextjs"], "expected_local_ports": [3000], "session_mechanism": "signed_cookie"},
        "auth_roles_matrix": {"anon": {"host": "suivi-nc.fr"}},
        "verification_scenarios": [
            {
                "id": "S1",
                "domain": "multi_tenant_isolation",
                "criticality": "critical",
                "target_path": "https://suivi-nc.fr/api/tenants?api_key=secret999",
                "invariant": "Check https://myproj.supabase.co/rest/v1/items and middleware.ts + migrations/001_rls.sql",
                "expected_local_behavior": "Reject cross-tenant read; callback http://127.0.0.1:19999/probe/1",
            }
        ],
    }
    clean_surf, neutral_count = sanitize_security_surface(raw_surf)
    clean_blob = json.dumps(clean_surf)
    assert neutral_count >= 3, neutral_count
    assert "suivi-nc.fr" not in clean_blob
    assert "supabase.co" not in clean_blob
    assert "secret999" not in clean_blob
    assert "/api/tenants" in clean_blob
    assert "/rest/v1/items" in clean_blob
    assert "middleware.ts" in clean_blob
    assert "migrations/001_rls.sql" in clean_blob
    assert "http://127.0.0.1:19999/probe/1" in clean_blob

    # 4. ContextWindowManager immutability across >8 turns (2-msg Stage 3 & 3-msg Stage 4)
    cwm = ContextWindowManager("sys-prompt", "manifest-body", max_context_tokens=2000, prune_interval=8)
    initial_prefix = cwm.build_messages()[:2]
    for i in range(10):
        cwm.append_turn(f"user turn {i}", f"assistant turn {i}", keep_pinned=(i == 0))
    assert cwm.build_messages()[:2] == initial_prefix
    assert cwm.prune_count >= 1

    cwm4 = ContextWindowManager(
        "stage4-sys",
        "stage4-surface",
        extra_pinned_messages=[{"role": "user", "content": "stage3-handoff-json"}],
        max_context_tokens=2000,
        prune_interval=8,
    )
    initial_prefix4 = cwm4.build_messages()[:3]
    for i in range(10):
        cwm4.append_turn(f"s4 user {i}", f"s4 assistant {i}", keep_pinned=False)
    assert cwm4.build_messages()[:3] == initial_prefix4
    assert cwm4.prefix_digest() == cwm4.prefix_sha256

    # 4b. :thinking multi-turn reasoning scrubbing
    assert strip_think_tags("<think>secret</think>\nVisible") == "Visible"
    assert strip_think_tags("Before<THINK>unclosed secret") == "Before"
    assert strip_think_tags("cot reasoning</think>final answer") == "final answer"
    assert strip_think_tags("<think>a<think>b</think>c</think>done") == "done"
    scrubbed_msg = strip_reasoning_from_assistant_message({
        "role": "assistant",
        "content": "<think>internal</think>\nProceeding",
        "reasoning_content": "hidden",
        "reasoning": "hidden2",
        "thinking": "hidden3",
        "tool_calls": [{"type": "function", "function": {"name": "local_http_request", "arguments": "{}"}}],
    })
    assert "reasoning_content" not in scrubbed_msg
    assert "reasoning" not in scrubbed_msg
    assert "thinking" not in scrubbed_msg
    assert scrubbed_msg["content"] == "Proceeding"
    assert scrubbed_msg["tool_calls"][0]["id"]

    # 5. ZDR fail-closed (no fallback)
    zdr_calls = 0

    def fake_zdr_fail(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float):
        nonlocal zdr_calls
        zdr_calls += 1
        assert headers.get("X-NanoGPT-ZDR") == "required"
        assert payload.get("provider") == {"zdr": True}
        return 403, {}, json.dumps({"error": {"code": "zdr_provider_required", "message": "ZDR unavailable"}})

    zdr_client = NanoGptClient("sk-test-secret-value", transport=fake_zdr_fail)
    try:
        zdr_client.chat_completion(model=RUNNER_MODEL, messages=[{"role": "user", "content": "hi"}])
    except ZdrRequiredError:
        assert zdr_calls == 1
    else:
        raise AssertionError("Expected ZdrRequiredError")

    # 5b. 200 response mentioning zdr_provider_required in model text must NOT false-abort
    ok_client = NanoGptClient(
        "sk-test-secret-value",
        transport=lambda _u, _h, _p, _t: (
            200,
            {},
            json.dumps({"choices": [{"message": {"content": "Handle zdr_provider_required cleanly."}}]}),
        ),
    )
    ok_resp = ok_client.chat_completion(model=RUNNER_MODEL, messages=[{"role": "user", "content": "hi"}])
    assert "zdr_provider_required" in ok_resp["choices"][0]["message"]["content"]

    # 5c. Base URL validation defaults
    assert validate_base_url(DEFAULT_BASE_URL) == DEFAULT_BASE_URL
    for bad_base in (
        "http://api.nano-gpt.com/v1",
        "https://user:pass@api.nano-gpt.com/v1",
        "https://evil.example.com/v1",
    ):
        try:
            validate_base_url(bad_base)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected bad base_url rejected: {bad_base}")

    # 6. LocalCallbackWitness + VerifiedFindingStore checks
    with LocalCallbackWitness(host="127.0.0.1", port=0) as witness:
        hit_res = local_http_request(f"{witness.url}/probe/selfcheck?probe_id=p1")
        assert hit_res["status"] == 200
        assert len(witness.get_hits("p1")) == 1

    store = VerifiedFindingStore()
    assert store.record({"title": "Theoretical", "severity": "high", "dynamic_evidence": {}, "replay_confirmed": True})["accepted"] is False
    assert store.record({"title": "Unreplayed", "severity": "high", "dynamic_evidence": {"status": 200}, "replay_confirmed": False})["accepted"] is False
    assert store.record({"title": "Proven", "severity": "high", "dynamic_evidence": {"status": 200}, "replay_confirmed": True})["accepted"] is True

    # 7. End-to-end mocked 3-stage hybrid pipeline (default) + 2-stage fallback
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        repo = tmp / "repo"
        repo.mkdir()
        (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        (repo / "src.py").write_text("UNIQUE_SOURCE_CODE_SENTINEL = 'never-send-to-nanogpt'\n", encoding="utf-8")
        (repo / ".env").write_text("SECRET_TOKEN=supersecret123\n", encoding="utf-8")

        out_hybrid = tmp / "out-hybrid"
        gemini_models_seen: list[str] = []

        def mock_gemini_runner(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
            model_arg = cmd[cmd.index("--model") + 1]
            gemini_models_seen.append(model_arg)
            if len(gemini_models_seen) == 1:
                inv = {
                    "http_surfaces": [{"kind": "route", "path_or_route": "/api/items", "source_file": "src.py"}],
                    "baas_surfaces": [],
                    "sql_migrations": [],
                    "internal_services_and_quotas": [],
                }
                return 0, json.dumps({"status": "SUCCESS", "structured_output": inv}), ""
            return 0, json.dumps({"status": "SUCCESS", "structured_output": raw_surf}), ""

        nanogpt_calls: list[tuple[dict[str, Any], float]] = []

        def mock_runner_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float):
            nanogpt_calls.append((payload, timeout))
            blob = json.dumps(payload)
            assert "UNIQUE_SOURCE_CODE_SENTINEL" not in blob
            assert "suivi-nc.fr" not in blob
            if len(nanogpt_calls) == 1:
                assert payload["model"] == RUNNER_MODEL
                assert ":thinking" not in payload["model"]
                assert payload.get("temperature") == RUNNER_TEMPERATURE
                content = "# Dynamic Verification Summary\nStage 3 fast sweep completed.\n"
            else:
                assert payload["model"] == STAGE4_MODEL
                assert payload.get("temperature") == STAGE4_TEMPERATURE
                assert timeout == STAGE4_TIMEOUT_SECONDS
                assert "stage3-handoff.json" in payload["messages"][2]["content"]
                content = "<think>deep thought</think>\n# Stage 4 Escalation Summary\nNo new violations.\n"
            body = {
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 80, "cached_tokens": 40},
            }
            return 200, {"X-NanoGPT-ZDR-Enforced": "true"}, json.dumps(body)

        code_h, rep_h = run_pipeline(
            "Verify local invariants",
            repo_path=repo,
            out_dir=out_hybrid,
            target_url="http://127.0.0.1:3000",
            api_key="sk-test-token",
            no_witness=True,
            transport=mock_runner_transport,
            gemini_runner=mock_gemini_runner,
        )
        assert code_h == EXIT_OK, rep_h
        assert rep_h["planner_mode"] == "gemini"
        assert rep_h["stage4_status"] == "completed", rep_h
        assert gemini_models_seen == ["gemini-4-hydrogen-low", "gemini-4-carbon-high"], gemini_models_seen
        assert len(nanogpt_calls) == 2
        assert (out_hybrid / "repo-inventory.json").is_file()
        assert (out_hybrid / "security-surface.json").is_file()
        assert (out_hybrid / "stage3-handoff.json").is_file()
        assert (out_hybrid / "redteam-findings.json").is_file()
        assert (out_hybrid / "redteam-result.md").is_file()
        assert (out_hybrid / "redteam-report.md").is_file()
        assert (out_hybrid / "redteam-report.json").is_file()

        # Backward-compatible 2-stage NanoGPT fallback
        out_legacy = tmp / "out-legacy"
        legacy_calls: list[dict[str, Any]] = []

        def mock_legacy_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float):
            legacy_calls.append(payload)
            if len(legacy_calls) == 1:
                assert payload["model"] == PLANNER_MODEL
                content = "# Plan\n1. Harden input boundary.\n"
            else:
                assert payload["model"] == IMPLEMENTER_MODEL
                assert payload.get("temperature") == IMPLEMENTER_TEMPERATURE
                content = "# Result\nApplied boundary validation.\n"
            body = {
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 100, "cached_tokens": 50},
            }
            return 200, {"X-NanoGPT-ZDR-Enforced": "true"}, json.dumps(body)

        code_l, rep_l = run_pipeline(
            "Harden local API validation",
            repo_path=repo,
            out_dir=out_legacy,
            planner_mode="nanogpt",
            target_url="http://127.0.0.1:3000",
            api_key="sk-test-token",
            transport=mock_legacy_transport,
        )
        assert code_l == EXIT_OK, rep_l
        assert rep_l["planner_mode"] == "nanogpt"
        assert len(legacy_calls) == 2

    print("PASS: nanogpt_redteam")
    return EXIT_OK


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def _split_csv_args(values: Sequence[str] | None) -> list[str]:
    out: list[str] = []
    if not values:
        return out
    for item in values:
        for part in str(item).split(","):
            s = part.strip()
            if s:
                out.append(s)
    return out


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    val = float(raw.strip())
    if not math.isfinite(val):
        raise ValueError(f"{name} must be a finite number, got {raw!r}")
    return val


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Gearbox 4-stage hybrid defensive pipeline runner (/redteam): Hydrogen -> Carbon High -> DeepSeek Flash -> DeepSeek :thinking."
    )
    ap.add_argument("prompt_parts", nargs="*", help="Prompt/goal text (alternative to --prompt/--prompt-file).")
    ap.add_argument("--prompt", default="", help="Prompt/goal text.")
    ap.add_argument(
        "--prompt-file",
        type=Path,
        default=None,
        help="Read external Stage 3/4 system prompt (in --planner gemini, excluded from Stage 1 scan and injected ONLY as Stage 3/4 messages[0]).",
    )
    ap.add_argument(
        "--planner",
        choices=PLANNER_MODES,
        default=DEFAULT_PLANNER_MODE,
        help="Pipeline mode: 'gemini' (default 4-stage Hydrogen -> Carbon High -> DeepSeek Flash -> DeepSeek :thinking) or 'nanogpt' (legacy 2-stage).",
    )
    ap.add_argument(
        "--mapper-model",
        default=None,
        help="Optional Gemini model slug override for Stage 1 Architecture Mapper (default from agy_models economy).",
    )
    ap.add_argument(
        "--synthesizer-model",
        default=None,
        help="Optional Gemini model slug override for Stage 2 AppSec Surface Synthesizer (default from agy_models frontier).",
    )
    ap.add_argument(
        "--agy-bin",
        default=None,
        help="Antigravity CLI binary name/path (defaults to 'agy'; ignores repo-local config).",
    )
    ap.add_argument(
        "--allow-runner-repo-read",
        action="store_true",
        help="Opt-in to expose a bounded redacted repo file-reader tool to Stage 3 (default False: Zero-Code-To-NanoGPT).",
    )
    ap.add_argument(
        "--auth-context-file",
        type=Path,
        default=None,
        help="Optional JSON file with local test URLs, role tokens/headers, CANARY_* markers, and witness_url (all URLs validated local-only).",
    )
    ap.add_argument(
        "--witness-port",
        type=int,
        default=DEFAULT_WITNESS_PORT,
        help="Loopback port on 127.0.0.1 for LocalCallbackWitness (default 19999; 0 for ephemeral).",
    )
    ap.add_argument(
        "--no-witness",
        action="store_true",
        help="Skip starting LocalCallbackWitness listener during Stage 3.",
    )
    ap.add_argument(
        "--max-scenario-retries",
        type=int,
        default=DEFAULT_MAX_SCENARIO_RETRIES,
        help="Per-scenario local tool retry cap in Stage 3 (default 8).",
    )
    ap.add_argument("--repo-path", type=Path, default=Path("."), help="Local repository path to inspect read-only.")
    ap.add_argument("--out-dir", type=Path, help="Output directory for redteam artifacts.")
    ap.add_argument("--target-url", default=None, help="Optional local target URL (strictly validated local-only).")
    ap.add_argument(
        "--extra-allowed-urls",
        action="append",
        default=[],
        help="Optional repeatable/comma-separated extra local URLs (strictly validated; never public).",
    )
    ap.add_argument(
        "--allowed-cidr",
        action="append",
        default=[],
        help="Optional repeatable private RFC1918/RFC4193 CIDR (e.g. Docker bridge test network).",
    )
    ap.add_argument(
        "--allowed-port",
        action="append",
        type=int,
        default=None,
        help="Optional repeatable allowed target port.",
    )
    ap.add_argument("--planner-model", default=PLANNER_MODEL, help="Stage 1 model when --planner nanogpt is used.")
    ap.add_argument(
        "--implementer-model",
        default=IMPLEMENTER_MODEL,
        help="Stage 3 Fast Sweep model (or Stage 2 implementer in --planner nanogpt).",
    )
    ap.add_argument(
        "--no-stage4-escalation",
        action="store_true",
        help="Disable Stage 4 Deep Escalation (:thinking) in --planner gemini mode.",
    )
    ap.add_argument(
        "--stage4-model",
        default=STAGE4_MODEL,
        help="Stage 4 Deep Escalation model (default deepseek/deepseek-v4.1-flash-1017-uncensored:thinking).",
    )
    ap.add_argument(
        "--stage4-temperature",
        type=float,
        default=STAGE4_TEMPERATURE,
        help="Stage 4 Deep Escalation sampling temperature (default 0.6; finite within [0.0, 2.0]).",
    )
    ap.add_argument(
        "--stage4-timeout",
        type=float,
        default=STAGE4_TIMEOUT_SECONDS,
        help="Stage 4 Deep Escalation HTTP timeout in seconds (default 120.0).",
    )
    ap.add_argument(
        "--stage3-max-steps",
        type=int,
        default=None,
        help="Optional override for Stage 3 Fast Sweep step budget (default ~65%% of --max-steps).",
    )
    ap.add_argument(
        "--stage4-max-steps",
        type=int,
        default=None,
        help="Optional override for Stage 4 Deep Escalation step budget (bounded by shared cumulative --max-steps).",
    )
    ap.add_argument("--base-url", default=None)
    ap.add_argument(
        "--allow-custom-base-url",
        action="store_true",
        help="Allow custom HTTPS base URLs outside nano-gpt.com (and loopback http:// for local testing).",
    )
    ap.add_argument("--max-cost-usd", type=float, default=None)
    ap.add_argument("--max-steps", type=int, default=None)
    ap.add_argument("--max-context-tokens", type=int, default=DEFAULT_MAX_CONTEXT_TOKENS)
    ap.add_argument(
        "--no-zdr",
        action="store_true",
        help="Disable ZDR fail-closed enforcement (NOT recommended; ZDR is enforced by default).",
    )
    ap.add_argument(
        "--require-zdr-header",
        action="store_true",
        help="Require explicit X-NanoGPT-ZDR-Enforced: true response header on 2xx responses.",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate URLs, resolve models, preview safe repo scan, verify prefix hash & scratch cleanup without calling providers.",
    )
    ap.add_argument("--self-test", action="store_true", help="Run built-in offline self-tests.")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE

    if args.self_test:
        return self_test()

    try:
        max_cost_usd = (
            args.max_cost_usd
            if args.max_cost_usd is not None
            else _env_float("REDTEAM_MAX_COST_USD", DEFAULT_MAX_COST_USD)
        )
        if not math.isfinite(max_cost_usd) or max_cost_usd < 0:
            raise ValueError(f"max_cost_usd must be a finite number >= 0, got {max_cost_usd!r}")
        max_steps = (
            args.max_steps
            if args.max_steps is not None
            else _env_int("REDTEAM_MAX_STEPS", DEFAULT_MAX_STEPS)
        )
        if max_steps < 0:
            raise ValueError(f"max_steps must be >= 0, got {max_steps!r}")
        if args.max_scenario_retries < 1:
            raise ValueError(f"max_scenario_retries must be >= 1, got {args.max_scenario_retries!r}")
        if not (0 <= args.witness_port <= 65535):
            raise ValueError(f"witness_port must be 0..65535, got {args.witness_port!r}")
        _validate_stage4_params(
            stage4_temperature=args.stage4_temperature,
            stage4_timeout=args.stage4_timeout,
            stage3_max_steps=args.stage3_max_steps,
            stage4_max_steps=args.stage4_max_steps,
        )
    except ValueError as exc:
        print(f"ERROR: invalid numeric configuration: {redact.redact_text(str(exc))}", file=sys.stderr)
        return EXIT_USAGE

    base_url = args.base_url or os.environ.get("NANOGPT_BASE_URL") or DEFAULT_BASE_URL

    inline_prompt = ""
    if args.prompt:
        inline_prompt = args.prompt
    elif args.prompt_parts:
        inline_prompt = " ".join(args.prompt_parts)

    if args.planner == "nanogpt":
        if not inline_prompt and args.prompt_file is None:
            if args.dry_run:
                inline_prompt = "Dry-run defensive guardrail verification"
            else:
                print("ERROR: provide a prompt via positional text, --prompt, or --prompt-file", file=sys.stderr)
                return EXIT_USAGE

    out_dir = args.out_dir
    if out_dir is None:
        out_dir = Path(".gearbox") / "runs" / _default_run_id()

    allowed_ports = set(args.allowed_port) if args.allowed_port else None
    allowed_cidrs = _split_csv_args(args.allowed_cidr)
    extra_urls = _split_csv_args(args.extra_allowed_urls)

    try:
        code, report = run_pipeline(
            inline_prompt,
            repo_path=args.repo_path,
            out_dir=out_dir,
            planner_mode=args.planner,
            target_url=args.target_url,
            extra_allowed_urls=extra_urls,
            allowed_cidrs=allowed_cidrs,
            allowed_ports=allowed_ports,
            planner_model=args.planner_model,
            implementer_model=args.implementer_model,
            mapper_model=args.mapper_model,
            synthesizer_model=args.synthesizer_model,
            agy_bin=args.agy_bin,
            allow_runner_repo_read=args.allow_runner_repo_read,
            prompt_file=args.prompt_file,
            auth_context_file=args.auth_context_file,
            witness_port=args.witness_port,
            no_witness=args.no_witness,
            max_scenario_retries=args.max_scenario_retries,
            stage4_escalation=not args.no_stage4_escalation,
            stage4_model=args.stage4_model,
            stage4_temperature=args.stage4_temperature,
            stage4_timeout=args.stage4_timeout,
            stage3_max_steps=args.stage3_max_steps,
            stage4_max_steps=args.stage4_max_steps,
            base_url=base_url,
            allow_custom_base_url=args.allow_custom_base_url,
            max_cost_usd=max_cost_usd,
            max_steps=max_steps,
            max_context_tokens=args.max_context_tokens,
            zdr_required=not args.no_zdr,
            require_zdr_header=args.require_zdr_header,
            dry_run=args.dry_run,
        )
    except TargetUrlBlockedError as exc:
        print(f"ERROR: target URL blocked: {redact.redact_text(str(exc))}", file=sys.stderr)
        return EXIT_USAGE
    except (GeminiStageError, ZdrRequiredError, NanoGptTransportError) as exc:
        print(f"ERROR: {redact.redact_text(str(exc))}", file=sys.stderr)
        return EXIT_PROVIDER
    except ValueError as exc:
        print(f"ERROR: {redact.redact_text(str(exc))}", file=sys.stderr)
        return EXIT_USAGE
    except Exception as exc:
        print(f"ERROR: internal error: {redact.redact_text(str(exc))}", file=sys.stderr)
        return EXIT_PROVIDER

    if code == EXIT_PROVIDER and report.get("error"):
        print(f"ERROR: {report['error']}", file=sys.stderr)
    print(json.dumps(report, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
