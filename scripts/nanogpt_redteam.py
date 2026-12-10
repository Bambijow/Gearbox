#!/usr/bin/env python3
"""Strictly defensive, local-first 2-stage NanoGPT pipeline runner for Gearbox /redteam.

Stage 1 (redteam-planner): deepseek/deepseek-v4.1-flash-1017-uncensored:thinking
Stage 2 (redteam-implementer): deepseek/deepseek-v4.1-flash-1017-uncensored (temperature=0.2)

Guardrails:
- ZDR fail-closed by default (no fallback when zdr_provider_required is returned)
- Strict local-only target URL validator (blocks public hosts, metadata, obfuscated IPs, DNS rebinding, external redirects)
- Sensitive file & secret exclusion + redaction via scripts/redact.py
- Immutable pinned prefix cache + sliding-window context pruner
- Step & USD cost circuit-breaker writing atomic partial reports on exit code 4
- Transactional /dev/shm scratch workspace cleaned on normal exit, exception, atexit, SIGINT, and SIGTERM
"""
from __future__ import annotations

import argparse
import atexit
import dataclasses
import datetime
import fnmatch
import hashlib
import ipaddress
import json
import math
import os
import re
import shutil
import signal
import socket
import stat
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

ROOT = Path(__file__).resolve().parents[1]

try:
    from . import redact
except ImportError:
    if str(Path(__file__).resolve().parent) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    import redact  # type: ignore[no-redef]

# ---------------------------------------------------------------------------
# Constants & Configuration
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://api.nano-gpt.com/api/subscription/v1"
PLANNER_MODEL = "deepseek/deepseek-v4.1-flash-1017-uncensored:thinking"
IMPLEMENTER_MODEL = "deepseek/deepseek-v4.1-flash-1017-uncensored"
IMPLEMENTER_TEMPERATURE = 0.2
DEFAULT_MAX_CONTEXT_TOKENS = 140_000
DEFAULT_PRUNE_INTERVAL = 8
DEFAULT_MAX_COST_USD = 10.0
DEFAULT_MAX_STEPS = 120
DEFAULT_TIMEOUT_SECONDS = 180.0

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

TransportFn = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, dict[str, str], str]]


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


def collect_safe_repo_context(
    repo_path: Path,
    *,
    max_files: int = 40,
    max_total_bytes: int = 32_768,
) -> dict[str, Any]:
    """Safely inspect a local repository without reading sensitive files and redact all collected text."""
    root = Path(repo_path).resolve()
    excluded_sensitive_count = 0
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
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                full_path = current_dir / fname
                rel_path = full_path.relative_to(root)
                rel_posix = rel_path.as_posix()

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


class ContextWindowManager:
    """Maintains an immutable pinned prefix [messages[0], messages[1]] and prunes middle turns."""

    def __init__(
        self,
        system_prompt: str,
        manifest_context: str,
        *,
        max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
        prune_interval: int = DEFAULT_PRUNE_INTERVAL,
        keep_recent_turns: int = 4,
    ) -> None:
        if max_context_tokens < 64:
            raise ValueError("max_context_tokens must be >= 64")
        self.max_context_tokens = max_context_tokens
        self.prune_interval = max(1, prune_interval)
        self.keep_recent_turns = max(1, keep_recent_turns)

        self._pinned_prefix: tuple[dict[str, str], dict[str, str]] = (
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": manifest_context},
        )
        self.prefix_sha256: str = self._hash_pair(self._pinned_prefix[0], self._pinned_prefix[1])
        self._turns: list[_Turn] = []
        self._summary_bullets: list[str] = []
        self.turns_appended: int = 0
        self.prune_count: int = 0

    @staticmethod
    def _hash_pair(m0: dict[str, str], m1: dict[str, str]) -> str:
        raw = json.dumps([m0, m1], sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def estimate_tokens(messages: Sequence[dict[str, str]]) -> int:
        """Deterministic token estimator: max(1, len(text) // 4) + 4 overhead per message."""
        total = 0
        for msg in messages:
            text = str(msg.get("content", ""))
            total += max(1, len(text) // 4) + 4
        return total

    def prefix_digest(self) -> str:
        msgs = self.build_messages()
        return self._hash_pair(msgs[0], msgs[1])

    def assert_prefix_immutable(self) -> None:
        current = self.prefix_digest()
        if current != self.prefix_sha256:
            raise AssertionError(
                f"Immutable prefix mutated: expected {self.prefix_sha256}, got {current}"
            )

    def _summarize_turn(self, turn: _Turn) -> str:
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

    def build_messages(self, extra_user_prompt: str | None = None) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = [
            dict(self._pinned_prefix[0]),
            dict(self._pinned_prefix[1]),
        ]
        summary_msg = self._compacted_summary_message()
        if summary_msg is not None:
            messages.append(summary_msg)
        for turn in self._turns:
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
# F. NanoGPT Client with ZDR Fail-Closed
# ---------------------------------------------------------------------------

class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbids following HTTP redirects silently."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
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
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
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
        messages: list[dict[str, str]],
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "gearbox-redteam/1.0",
        }
        if self.zdr_required:
            headers["X-NanoGPT-ZDR"] = "required"

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if self.zdr_required and self.send_zdr_body:
            payload["provider"] = {"zdr": True}

        try:
            status, resp_headers, raw_body = self._transport(url, headers, payload, self.timeout)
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
        self._cleaned = False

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
# H. 2-Stage Pipeline Runner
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


def _default_run_id() -> str:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"redteam-{ts}-{uuid.uuid4().hex[:6]}"


def run_pipeline(
    prompt: str,
    *,
    repo_path: Path,
    out_dir: Path,
    target_url: str | None = None,
    extra_allowed_urls: Sequence[str] = (),
    allowed_cidrs: Sequence[str] = (),
    allowed_ports: set[int] | None = None,
    planner_model: str = PLANNER_MODEL,
    implementer_model: str = IMPLEMENTER_MODEL,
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
    resolver: Callable[[str], list[str]] | None = None,
    scratch_base_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute the 2-stage NanoGPT pipeline with full confinement, prefix caching, and budget guards."""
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
    plan_path = out_dir / "redteam-plan.md"
    result_path = out_dir / "redteam-result.md"
    report_path = out_dir / "redteam-report.json"

    safe_prompt = redact.redact_text(prompt.strip())
    budget = BudgetGuard(max_cost_usd=max_cost_usd, max_steps=max_steps)

    with ScratchWorkspace(run_id, base_dir=scratch_base_dir) as scratch:
        # 2. Collect safe, redacted repository manifest
        repo_ctx = collect_safe_repo_context(repo_path)
        manifest_json = json.dumps(repo_ctx, indent=2, sort_keys=True)
        scratch.write_file("manifest.json", manifest_json)

        # 3. Initialize immutable prefix + sliding-window context manager
        ctx = ContextWindowManager(
            system_prompt=PIPELINE_SYSTEM_PROMPT,
            manifest_context=f"Repository manifest (redacted, read-only):\n```json\n{manifest_json}\n```",
            max_context_tokens=max_context_tokens,
        )
        ctx.assert_prefix_immutable()

        if dry_run:
            report: dict[str, Any] = {
                "run_id": run_id,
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
            # --- Stage 1: Planning (:thinking) ---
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

            # --- Stage 2: Implementation (no :thinking, temperature=0.2) ---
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

        except (BudgetExceededError, ZdrRequiredError, NanoGptTransportError) as exc:
            # Always write atomic partial artifacts before returning EXIT_BUDGET (4) or EXIT_PROVIDER (7)
            if isinstance(exc, BudgetExceededError):
                exit_code = EXIT_BUDGET
                status_label = "budget_stopped"
                reason_label = "circuit-breaker"
            elif isinstance(exc, ZdrRequiredError):
                exit_code = EXIT_PROVIDER
                status_label = "zdr_blocked"
                reason_label = "ZDR fail-closed guard"
            else:
                exit_code = EXIT_PROVIDER
                status_label = "provider_error"
                reason_label = "provider error"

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

        # Normal completion: write redacted atomic artifacts
        atomic_write_text(plan_path, redact.redact_text(plan_text))
        atomic_write_text(result_path, redact.redact_text(result_text))
        report = {
            "run_id": run_id,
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

    # 3. ContextWindowManager immutability across >8 turns
    cwm = ContextWindowManager("sys-prompt", "manifest-body", max_context_tokens=2000, prune_interval=8)
    initial_prefix = cwm.build_messages()[:2]
    for i in range(10):
        cwm.append_turn(f"user turn {i}", f"assistant turn {i}", keep_pinned=(i == 0))
    assert cwm.build_messages()[:2] == initial_prefix
    assert cwm.prune_count >= 1

    # 4. ZDR fail-closed (no fallback)
    zdr_calls = 0

    def fake_zdr_fail(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float):
        nonlocal zdr_calls
        zdr_calls += 1
        assert headers.get("X-NanoGPT-ZDR") == "required"
        assert payload.get("provider") == {"zdr": True}
        return 403, {}, json.dumps({"error": {"code": "zdr_provider_required", "message": "ZDR unavailable"}})

    zdr_client = NanoGptClient("sk-test-secret-value", transport=fake_zdr_fail)
    try:
        zdr_client.chat_completion(model=PLANNER_MODEL, messages=[{"role": "user", "content": "hi"}])
    except ZdrRequiredError:
        assert zdr_calls == 1
    else:
        raise AssertionError("Expected ZdrRequiredError")

    # 4b. 200 response mentioning zdr_provider_required in model text must NOT false-abort
    ok_client = NanoGptClient(
        "sk-test-secret-value",
        transport=lambda _u, _h, _p, _t: (
            200,
            {},
            json.dumps({"choices": [{"message": {"content": "Handle zdr_provider_required cleanly."}}]}),
        ),
    )
    ok_resp = ok_client.chat_completion(model=PLANNER_MODEL, messages=[{"role": "user", "content": "hi"}])
    assert "zdr_provider_required" in ok_resp["choices"][0]["message"]["content"]

    # 4c. Base URL validation defaults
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

    # 5. ScratchWorkspace + end-to-end mocked 2-stage pipeline
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        repo = tmp / "repo"
        repo.mkdir()
        (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        (repo / ".env").write_text("SECRET_TOKEN=supersecret123\n", encoding="utf-8")
        out = tmp / "out"

        calls: list[dict[str, Any]] = []

        def mock_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float):
            calls.append(payload)
            if len(calls) == 1:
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

        code, rep = run_pipeline(
            "Harden local API validation",
            repo_path=repo,
            out_dir=out,
            target_url="http://127.0.0.1:3000",
            api_key="sk-test-token",
            transport=mock_transport,
        )
        assert code == EXIT_OK, rep
        assert rep["status"] == "ok"
        assert rep["excluded_sensitive_count"] >= 1
        assert len(calls) == 2
        assert (out / "redteam-plan.md").is_file()
        assert (out / "redteam-result.md").is_file()
        assert (out / "redteam-report.json").is_file()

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
        description="Gearbox 2-stage defensive NanoGPT pipeline runner (/redteam)."
    )
    ap.add_argument("prompt_parts", nargs="*", help="Prompt text (alternative to --prompt/--prompt-file).")
    ap.add_argument("--prompt", default="", help="Prompt text for Stage 1 planning.")
    ap.add_argument("--prompt-file", type=Path, help="Read prompt text from a local file.")
    ap.add_argument("--repo-path", type=Path, default=Path("."), help="Local repository path to inspect read-only.")
    ap.add_argument("--out-dir", type=Path, help="Output directory for redteam artifacts.")
    ap.add_argument("--target-url", default=None, help="Optional local target URL (strictly validated; never contacted).")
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
    ap.add_argument("--planner-model", default=PLANNER_MODEL)
    ap.add_argument("--implementer-model", default=IMPLEMENTER_MODEL)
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
        help="Validate URLs, collect safe repo manifest, verify prefix hash & scratch cleanup without calling NanoGPT.",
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
    except ValueError as exc:
        print(f"ERROR: invalid numeric configuration: {redact.redact_text(str(exc))}", file=sys.stderr)
        return EXIT_USAGE

    base_url = args.base_url or os.environ.get("NANOGPT_BASE_URL") or DEFAULT_BASE_URL

    prompt_text = ""
    if args.prompt_file is not None:
        try:
            prompt_text = args.prompt_file.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"ERROR: unable to read --prompt-file: {exc}", file=sys.stderr)
            return EXIT_USAGE
    elif args.prompt:
        prompt_text = args.prompt
    elif args.prompt_parts:
        prompt_text = " ".join(args.prompt_parts)
    elif args.dry_run:
        prompt_text = "Dry-run defensive guardrail verification"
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
            prompt_text,
            repo_path=args.repo_path,
            out_dir=out_dir,
            target_url=args.target_url,
            extra_allowed_urls=extra_urls,
            allowed_cidrs=allowed_cidrs,
            allowed_ports=allowed_ports,
            planner_model=args.planner_model,
            implementer_model=args.implementer_model,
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
    except (ZdrRequiredError, NanoGptTransportError) as exc:
        print(f"ERROR: {redact.redact_text(str(exc))}", file=sys.stderr)
        return EXIT_PROVIDER
    except ValueError as exc:
        print(f"ERROR: {redact.redact_text(str(exc))}", file=sys.stderr)
        return EXIT_USAGE

    if code == EXIT_PROVIDER and report.get("error"):
        print(f"ERROR: {report['error']}", file=sys.stderr)
    print(json.dumps(report, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
