"""Report generation freshness helpers.

The report itself stays a plain ProjectState.report string.  Freshness metadata
is recorded as policy audit log events and compared against the raw saved report
content at export time.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
import re
from typing import Any

from version import APP_VERSION, get_git_sha


UNKNOWN_CODE_VERSION = "unknown"
CODE_VERSION_ENV_VARS = ("V4_CODE_VERSION", "GIT_COMMIT", "COMMIT_SHA", "SOURCE_VERSION")
SAFE_CODE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

RELEASE_ONLY_RE = re.compile(r"^[vV]?\d+\.\d+\.\d+$")
GIT_REVISION_RE = re.compile(r"(?:[0-9a-f]{12}|[0-9a-f]{40})", re.I)

GENERIC_FRESHNESS_WARNING = (
    "Freshness check: report generation metadata is missing or incomplete. "
    "Regenerate from the current branch before client delivery."
)

UNVERIFIED_VERSION_WARNING = (
    "Freshness check: report hash matches the stored report, but code-version "
    "metadata is unverified. Regenerate from the current branch before client delivery."
)

VERSIONED_FRESHNESS_WARNING = (
    "Freshness check: report was generated with code version {old_version}; "
    "current code version is {current_version}. Regenerate from the current "
    "branch before client delivery."
)

CONTENT_MISMATCH_WARNING = (
    "Freshness check: stored report-generation metadata does not match the "
    "current report content hash. Regenerate from the current branch before "
    "client delivery."
)


@dataclass(frozen=True)
class ReportFreshness:
    status: str
    current_code_version: str
    report_sha256: str = ""
    generated_code_version: str = ""
    generated_at: str = ""
    metadata_found: bool = False
    matching_report_hash: bool = False
    is_fresh: bool = False
    warning: str = ""


def current_code_version() -> str:
    """Match /health when a Git revision is available, including in containers."""
    revision = get_git_sha()
    if revision != UNKNOWN_CODE_VERSION:
        return revision
    for name in CODE_VERSION_ENV_VARS:
        version = _sanitize_code_version(os.getenv(name))
        if version:
            return version
    return _sanitize_code_version(APP_VERSION) or UNKNOWN_CODE_VERSION


def report_sha256(report: str | None) -> str:
    return hashlib.sha256((report or "").encode("utf-8")).hexdigest()


def build_report_generation_metadata(
    report: str | None,
    *,
    code_version: str | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    raw_report = report or ""
    return {
        "phase": "report",
        "generated_at": generated_at or _utc_now(),
        "code_version": code_version or current_code_version(),
        "report_sha256": report_sha256(raw_report),
        "report_length": len(raw_report),
    }


def assess_report_freshness(
    state: Any,
    *,
    current_version: str | None = None,
) -> ReportFreshness:
    raw_report = getattr(state, "report", None) or ""
    version = _sanitize_code_version(current_version or current_code_version()) or UNKNOWN_CODE_VERSION
    if not raw_report:
        return ReportFreshness(status="no_report", current_code_version=version)

    raw_hash = report_sha256(raw_report)
    latest_metadata = None
    matching_metadata = None
    for details in _iter_report_generation_details(state):
        latest_metadata = latest_metadata or details
        if details.get("report_sha256") == raw_hash:
            matching_metadata = details
            break

    metadata = matching_metadata or latest_metadata
    # The API and operator downloads expose this projection of historical events.
    # Keep their raw details in the audit log only.
    old_version = _sanitize_code_version((metadata or {}).get("code_version"))
    generated_at = _safe_generated_at((metadata or {}).get("generated_at"))
    comparable = matching_metadata and _known(old_version) and _known(version)

    if comparable and _same_code_version(old_version, version):
        return ReportFreshness(
            status="fresh",
            current_code_version=version,
            report_sha256=raw_hash,
            generated_code_version=old_version,
            generated_at=generated_at,
            metadata_found=True,
            matching_report_hash=True,
            is_fresh=True,
        )

    if comparable:
        warning = VERSIONED_FRESHNESS_WARNING.format(
            old_version=old_version,
            current_version=version,
        )
        return ReportFreshness(
            status="stale",
            current_code_version=version,
            report_sha256=raw_hash,
            generated_code_version=old_version,
            generated_at=generated_at,
            metadata_found=True,
            matching_report_hash=True,
            warning=warning,
        )

    if matching_metadata:
        warning = UNVERIFIED_VERSION_WARNING
        if RELEASE_ONLY_RE.fullmatch(old_version):
            warning = (
                f"Freshness check: only product release {old_version} was recorded. "
                "The generating Git revision is unverified. "
                "Regenerate from the current branch before client delivery."
            )
        return ReportFreshness(
            status="unproven",
            current_code_version=version,
            report_sha256=raw_hash,
            generated_code_version=old_version,
            generated_at=generated_at,
            metadata_found=True,
            matching_report_hash=True,
            warning=warning,
        )

    if latest_metadata:
        return ReportFreshness(
            status="content_mismatch",
            current_code_version=version,
            report_sha256=raw_hash,
            generated_code_version=old_version,
            generated_at=generated_at,
            metadata_found=True,
            matching_report_hash=False,
            warning=CONTENT_MISMATCH_WARNING,
        )

    return ReportFreshness(
        status="unproven",
        current_code_version=version,
        report_sha256=raw_hash,
        generated_code_version=old_version,
        generated_at=generated_at,
        metadata_found=bool(metadata),
        matching_report_hash=bool(matching_metadata),
        warning=GENERIC_FRESHNESS_WARNING,
    )


def report_freshness_manifest(state: Any, *, current_version: str | None = None) -> dict[str, Any]:
    freshness = assess_report_freshness(state, current_version=current_version)
    return {
        "status": freshness.status,
        "is_fresh": freshness.is_fresh,
        "metadata_found": freshness.metadata_found,
        "matching_report_hash": freshness.matching_report_hash,
        "generated_code_version": freshness.generated_code_version,
        "current_code_version": freshness.current_code_version,
        "generated_at": freshness.generated_at,
        "report_sha256": freshness.report_sha256,
        "warning": freshness.warning,
    }


def _iter_report_generation_details(state: Any):
    for event in reversed(list(getattr(state, "policy_audit_log", []) or [])):
        if not isinstance(event, dict):
            continue
        if event.get("event_type") != "report_generated":
            continue
        details = event.get("details") or {}
        if not isinstance(details, dict):
            continue
        if details.get("phase", "report") != "report":
            continue
        yield details


def _known(version: str) -> bool:
    # A release label can cover multiple commits, even when both labels match.
    return bool(version) and version.lower() != UNKNOWN_CODE_VERSION and not RELEASE_ONLY_RE.fullmatch(version)


def _same_code_version(generated: str, current: str) -> bool:
    if generated == current:
        return True
    # Legacy GIT_COMMIT stamps can be full SHAs. Compare against the 12-digit
    # display SHA without truncating two full IDs or matching label prefixes.
    if not (GIT_REVISION_RE.fullmatch(generated) and GIT_REVISION_RE.fullmatch(current)):
        return False
    short, long = sorted((generated.lower(), current.lower()), key=len)
    return long.startswith(short)


def _sanitize_code_version(value: object) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not SAFE_CODE_VERSION_RE.fullmatch(text) or re.search(r"\bsk-[A-Za-z0-9_-]{8,}", text, re.I):
        return ""
    return text


def _safe_generated_at(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?", value
    ):
        return ""
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return value


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
