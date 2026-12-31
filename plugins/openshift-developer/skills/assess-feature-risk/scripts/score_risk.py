#!/usr/bin/env python3
"""Deterministic helpers for assess-feature-risk scoring (F1-F15).

Invoke after readiness R1-R13 results are available. Do not reimplement F2
customer matching or group caps inline - run this script so rules stay correct.

Boundary rules this script enforces, because the risk model has no quality
data of its own and every historical defect lived at a seam:

* The readiness contract is validated, not assumed. An unrecognised check
  status degrades that check to uncertain and raises a contract warning
  instead of silently failing to fire a factor (``--strict-contract`` makes
  it fatal).
* ``not_applicable`` is not evidence. A check readiness marked N/A for the
  issue kind can neither fire its factor nor count as a usable check, so a
  feature whose checks are all N/A is reported as insufficient data rather
  than Low Risk.
* Feature-level provenance (``remote_links_status``, ``fields_missing``,
  ``qa_contact_field_fetched``) degrades the checks derived from it, so a
  failed fetch cannot be scored as a confirmed planning gap.
* Classification scales against the *capped* achievable score, because the
  score being classified is group-capped. Scaling against the uncapped sum
  made band severity drift with fetch luck.

Examples:
  python3 score_risk.py selftest
  python3 score_risk.py freeze-days --release openshift-5.1
  python3 score_risk.py validate --readiness path/to/readiness-report.json
  python3 score_risk.py score --readiness path/to/readiness-report.json \\
      --days-to-freeze 22 --scope release --out-dir .work/assess-feature-risk
  python3 score_risk.py score --fixture path/to/input.yaml --out-dir output
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# --------------------------------------------------------------------------
# Factor model
# --------------------------------------------------------------------------

# Factor metadata (weights match references/risk-scoring-model.md).
FACTORS: dict[str, dict[str, Any]] = {
    "F1": {"name": "Critical + no plan", "weight": 10, "group": "G1"},
    "F2": {"name": "Customer-linked + gaps", "weight": 8, "group": "G1"},
    # F3 scores by severity: a fully unfilled template weighs more than a
    # partially filled one, so its weights live under "weights" by variant.
    "F3": {
        "name": "Unfilled template",
        "weight": None,
        "weights": {"unfilled": 5, "partial": 3},
        "group": "G1",
    },
    "F4": {"name": "No PRs near/past code freeze", "weight": 7, "group": "G3"},
    "F5": {"name": "Zero tests / invalid automation", "weight": 8, "group": "G2"},
    "F6": {"name": "No QA contact", "weight": 4, "group": "G4"},
    "F7": {"name": "High plan drift", "weight": 5, "group": "G5"},  # planned
    "F8": {"name": "High interop surface", "weight": 3, "group": "G5"},
    "F9": {"name": "Blocked work items", "weight": 4, "group": "G4"},
    "F10": {"name": "No quality work items", "weight": 4, "group": "G2"},
    "F11": {"name": "DoR not met", "weight": 5, "group": "G1"},
    "F12": {"name": "Tests not in CI", "weight": 6, "group": "G2"},
    "F13": {"name": "No PR evidence", "weight": 3, "group": "G3"},
    "F14": {"name": "No documentation", "weight": 3, "group": "G4"},
    "F15": {"name": "At RP but not eligible", "weight": 5, "group": "G4"},
}

GROUP_CAPS = {"G1": 14, "G2": 12, "G3": 8, "G4": 10, "G5": 8}

# F7 stays planned until analyze-plan-drift exists. Declared once here so the
# skill, the reference and the scorer cannot disagree about it.
PLANNED_FACTORS = frozenset({"F7"})


def _max_weight(meta: dict[str, Any]) -> int:
    """Largest weight a factor can contribute (for F3, its full-gap variant)."""
    if meta.get("weight") is not None:
        return int(meta["weight"])
    return max(int(w) for w in (meta.get("weights") or {}).values())


def factor_weight(fid: str, variant: str | None = None) -> int:
    """Configured weight for a factor - the single source scoring reads.

    Scoring never hard-codes a weight: retuning `FACTORS` (and `GROUP_CAPS`)
    is enough to change what a factor contributes. Multi-weight factors (F3)
    require an explicit variant so a partial gap cannot silently score as a
    full one.
    """
    meta = FACTORS[fid]
    if variant is not None:
        return int(meta["weights"][variant])
    weight = meta.get("weight")
    if weight is None:
        raise KeyError(f"{fid} has variant weights {sorted(meta['weights'])}; pass variant=")
    return int(weight)


# Max weight contribution when reachable, derived from FACTORS so a factor's
# reachability budget can never drift from the weight it actually scores.
MAX_WEIGHT = {fid: _max_weight(meta) for fid, meta in FACTORS.items()}

ENGLISH_NAME = {fid: meta["name"] for fid, meta in FACTORS.items()}


def _factor_order(fid: str) -> int:
    """Numeric sort key for a factor id, so F10 follows F9 rather than F1."""
    m = re.search(r"\d+", fid or "")
    return int(m.group(0)) if m else 10**6


def capped_max_for(reachable: Iterable[str]) -> int:
    """Highest risk_score the given reachable factors can produce after caps.

    This - not the uncapped weight sum - is the scale a classified score lives
    on, so it is the denominator the band thresholds are scaled against.
    """
    by_group: dict[str, int] = {}
    for fid in reachable:
        group = FACTORS[fid]["group"]
        by_group[group] = by_group.get(group, 0) + MAX_WEIGHT[fid]
    return sum(min(total, GROUP_CAPS[group]) for group, total in by_group.items())


# Everything the report prints as a denominator is derived, never literal, so
# retuning FACTORS cannot leave a stale "/80" in the markdown header.
FACTOR_COUNT = len(FACTORS)
MODEL_MAX = sum(MAX_WEIGHT.values())
MODEL_CAPPED_MAX = capped_max_for(MAX_WEIGHT)
SCOREABLE_CAPPED_MAX = capped_max_for(f for f in MAX_WEIGHT if f not in PLANNED_FACTORS)

# Band cutoffs are a fraction of the capped achievable score. The ratios are
# chosen so a fully reachable run (capped max 47) reproduces the model's
# original cutoffs of critical>=17 / high>=12 / medium>=6, while partial
# reachability now moves the cutoff with the scale the score actually lives
# on. Scaling against the uncapped sum made the same feature state land in
# different bands depending only on which sibling checks were fetchable.
BAND_RATIOS: dict[str, float] = {"critical": 0.36, "high": 0.25, "medium": 0.125}
BAND_ORDER = ("low", "medium", "high", "critical")

# Input-sufficiency floor, per scope. Release and team runs draw reachability
# from the whole feature set, so 40 points of evaluable weight is a fair bar.
# A single-feature deep dive has only its own checks to draw on and would
# refuse far more often at the same floor, so it gets a lower one - the mode
# the skill calls "preferred for decisions" must not be the mode that refuses
# most.
MIN_REACHABLE_MAX_BY_SCOPE = {"release": 40, "team": 40, "feature": 25}

# --------------------------------------------------------------------------
# Readiness contract
# --------------------------------------------------------------------------

CONTRACT_VERSION = "readiness/1"

# Readiness documents a per-check named status field and also writes a generic
# "status" key in its sidecar. Read the generic key first and fall back to the
# documented name, so either shape of a real sidecar scores identically.
CHECK_STATUS_ALIASES = {
    "R1": "plan_status",
    "R2": "template_status",
    "R3": "quality_status_verdict",
    "R6": "qa_contact_status",
    "R8": "quality_status",
    "R9": "dor_status",
    "R10": "ci_visibility",
    "R12": "documentation_status",
    "R13": "rp_eligible",
}

# Statuses meaning "this was never actually fetched".
PROVENANCE_VALUES = frozenset({"unfetched", "unavailable"})
# Statuses meaning "this check does not apply to this issue kind".
NOT_APPLICABLE_VALUES = frozenset({"not_applicable", "not applicable"})

# Known status vocabulary per check, from the readiness criteria reference.
# An unrecognised value is a contract break: the check degrades to uncertain
# and the run reports it, rather than a factor silently never firing.
CHECK_STATUS_ENUM: dict[str, frozenset[str]] = {
    "R1": frozenset({"linked", "missing", "unknown"}),
    "R2": frozenset({"filled", "partial", "unfilled", "unknown"}),
    "R3": frozenset({"has_numbers", "partial", "empty", "unknown"}),
    "R5": frozenset(
        {
            "all_done",
            "incomplete_sample",
            "indeterminate",
            "in_progress",
            "not_started",
            "blocked",
            "na",
            "unknown",
        }
    ),
    "R6": frozenset({"assigned", "empty", "unknown"}),
    "R8": frozenset({"found", "none", "unknown"}),
    "R9": frozenset({"met", "partial", "not_met", "unknown"}),
    "R10": frozenset({"visible", "not_visible", "unknown"}),
    "R11": frozenset({"evidence", "partial", "no_prs", "unknown"}),
    "R12": frozenset({"exists", "tracked", "missing", "unknown"}),
    "R13": frozenset({"eligible", "not_eligible", "unknown", "na"}),
}

# Accepted on any check regardless of its own vocabulary.
UNIVERSAL_STATUSES = PROVENANCE_VALUES | NOT_APPLICABLE_VALUES | frozenset({"na", ""})

CHECK_CODES = tuple(CHECK_STATUS_ENUM)

# R1 (test plan link), R11 (PR evidence) and R12 (doc links) are all derived
# from the feature's remote links. If readiness recorded that remote links
# were never read, a "missing" verdict on any of them is an artefact of the
# failed fetch, not a confirmed planning gap.
LINK_DEPENDENT_CHECKS = ("R1", "R11", "R12")
VALID_REMOTE_LINKS_OK = frozenset({"ok", "fetched", "present"})

# Jira fields readiness reports as unreturned, and the checks that become
# unreliable without them.
FIELD_DEPENDENT_CHECKS: dict[str, tuple[str, ...]] = {
    "description": ("R2", "R3"),
    "issuelinks": (),
    "priority": (),
    "status": (),
    "subtasks": ("R5",),
    "issuelinks_count": (),
}

CUST_CODE_RE = re.compile(r"\bCUST-\d+\b")
# Trigger phrase matches case-insensitively; the requester token must stay
# capitalized ([A-Z]) so phrases like "requested by operations" do not count.
# The word boundary applies only to alternatives that end in a word character:
# "account:" ends with a colon, so "Account: Contoso" must still match.
REQUEST_BY_RE = re.compile(
    r"(?:\b(?i:requested by|customer request from|for customer)\b|\b(?i:account:)).{0,60}?\b([A-Z][A-Za-z0-9][\w-]*)"
)
KNOWN_ACCOUNTS_DEFAULT = (
    "Acme Corp",
    "Globex",
    "Globex Financial",
    "Initech",
)

# Section opens with the label alone on a line, accepting the heading forms
# readiness emits: Jira (h3. *...*), Markdown (### ...), bold-only (*...* / **...**),
# and plain. The section ends only at a real heading (Jira hN., Markdown #+,
# or a bold label line) - ordinary capitalized text lines inside the section
# do not terminate it.
CUSTOMER_SECTION_RE = re.compile(
    r"(?is)(?:^|\n)[ \t]*(?:h[1-6]\.[ \t]*|#{1,6}[ \t]+)?\**[ \t]*Customer Considerations[ \t]*\**[ \t]*\n"
    r"(.*?)"
    r"(?=\n[ \t]*(?:h[1-6]\.[ \t]*|#{1,6}[ \t]+|\*+[ \t]*[A-Z])|\Z)"
)

PRIORITY_RANK = {"Critical": 0, "Blocker": 0, "Major": 1, "Normal": 2, "Minor": 3, "Trivial": 4}

# Values readiness may use for a failed DoR sub-check. Its criteria reference
# documents pass/fail/unknown strings while its own worked example emits
# booleans, so both shapes must be understood or F11 degrades to a generic
# action that names no sub-check.
DOR_FAIL_VALUES = frozenset({"fail", "failed", "missing", "false", "no", "not_met"})
DOR_PASS_VALUES = frozenset({"pass", "passed", "true", "yes", "met", "ok"})

DEFAULT_QA_CONTACT_FIELD = "customfield_12319243"
DEFAULT_SIDECAR_MAX_AGE_DAYS = 7
DEFAULT_CHECK_COVERAGE_PCT = 95

# Optional, caller-supplied, and absent from the repo on purpose.
#
# There is no API for OpenShift code-freeze dates (Sippy's /api/releases has
# development_start and ga, not code_freeze), so a calendar committed here
# would be a hand-maintained table that silently goes stale and then feeds a
# go/no-go artifact. The sibling assess-feature-readiness skill reached the
# same conclusion and takes its milestones from the caller instead.
#
# So the date is supplied per run - --days-to-freeze, --code-freeze, or the
# readiness sidecar - and a team that keeps its own calendar can point at it
# with --calendar. When no source provides a date, F4 is simply unreachable
# and the report says so. Never guess one.
DEFAULT_CALENDAR_PATH = (
    Path(__file__).resolve().parent.parent / "references" / "release-calendar.json"
)

NO_FREEZE_DATE_WARNING = (
    "No code-freeze date for {release}, so F4 (No PRs near/past code freeze) is "
    "unreachable and the achievable maximum is reduced accordingly. Supply one with "
    "--code-freeze YYYY-MM-DD or --days-to-freeze N, from the readiness sidecar's "
    "days_to_code_freeze, or from a team calendar via --calendar. Do not estimate it."
)


class ContractError(RuntimeError):
    """Raised when the readiness input violates the agreed contract."""


def english_factor(fid: str) -> str:
    return ENGLISH_NAME.get(fid, fid)


# --------------------------------------------------------------------------
# Check accessors (contract-aware)
# --------------------------------------------------------------------------


def _check(feature: dict[str, Any], code: str) -> dict[str, Any]:
    checks = feature.get("checks") or {}
    raw = checks.get(code)
    return raw if isinstance(raw, dict) else {}


def check_status(check: dict[str, Any], code: str | None = None) -> str:
    """Status of a check, reading the generic key then the documented alias."""
    if not isinstance(check, dict):
        return ""
    raw = check.get("status")
    if raw in (None, "") and code:
        alias = CHECK_STATUS_ALIASES.get(code)
        if alias:
            raw = check.get(alias)
    return str(raw or "").strip().lower()


def _provenance_values(check: dict[str, Any], code: str | None) -> list[str]:
    values = [check.get("provenance"), check.get("status")]
    if code:
        alias = CHECK_STATUS_ALIASES.get(code)
        if alias:
            values.append(check.get(alias))
    # Honoured on any check for backwards compatibility with earlier sidecars
    # that stamped QA-contact provenance generically.
    values.append(check.get("qa_contact_status"))
    return [str(v or "").strip().lower() for v in values]


def check_unfetched(check: dict[str, Any], code: str | None = None) -> bool:
    """True when the check was never actually fetched.

    Provenance markers win regardless of the recorded status: a check marked
    unfetched/unavailable was never fetched, whatever its status says. A bare
    status of "unknown" may be a real outcome (R10), so only provenance turns
    it into unfetched.
    """
    return any(v in PROVENANCE_VALUES for v in _provenance_values(check, code))


def check_not_applicable(check: dict[str, Any], code: str | None = None) -> bool:
    """True when readiness marked this check N/A for the issue kind.

    N/A is not evidence of health: it means the question was never asked.
    It must not fire a factor and must not count towards usable checks.
    """
    if not isinstance(check, dict):
        return False
    if str(check.get("applicability") or "").strip().lower() in ("no", "not_applicable", "false"):
        return True
    return any(v in NOT_APPLICABLE_VALUES for v in _provenance_values(check, code))


def check_status_known(check: dict[str, Any], code: str) -> bool:
    """True when the status is in the agreed vocabulary for this check."""
    status = check_status(check, code)
    if status in UNIVERSAL_STATUSES:
        return True
    return status in CHECK_STATUS_ENUM.get(code, frozenset())


def check_usable(check: dict[str, Any], code: str) -> bool:
    """A check is usable when it exists, was fetched, applies, and parses."""
    if not check:
        return False
    if check_unfetched(check, code) or check_not_applicable(check, code):
        return False
    return check_status_known(check, code)


# --------------------------------------------------------------------------
# Feature-level provenance
# --------------------------------------------------------------------------


def feature_provenance(
    feature: dict[str, Any],
    qa_contact_field: str = DEFAULT_QA_CONTACT_FIELD,
) -> dict[str, Any]:
    """Checks and Jira inputs made unreliable by a failed fetch on this feature.

    Readiness records acquisition facts at feature level - remote-link status,
    the list of Jira fields that never came back, whether the QA-contact field
    was returned. Scoring a "missing" verdict that is really a failed fetch is
    exactly the false gap the accuracy rule forbids, so those checks are
    degraded to uncertain here before any factor reads them.
    """
    degraded: set[str] = set()
    reasons: dict[str, str] = {}

    def degrade(codes: Iterable[str], reason: str) -> None:
        for code in codes:
            if code:
                degraded.add(code)
                reasons.setdefault(code, reason)

    # Remote links. Degrade only when the key is present and says the fetch
    # did not succeed: a sidecar that omits the key entirely is reported as a
    # contract warning rather than silently voiding three checks.
    raw_links = feature.get("remote_links_status")
    if raw_links is None:
        raw_links = ((feature.get("fields") or {}) if isinstance(feature.get("fields"), dict) else {}).get(
            "remote_links_status"
        )
    links_status = str(raw_links or "").strip().lower()
    if links_status and links_status not in VALID_REMOTE_LINKS_OK:
        degrade(LINK_DEPENDENT_CHECKS, f"remote_links_status={links_status}")

    # Jira fields that were requested but never returned.
    description_unknown = False
    issuelinks_unknown = False
    priority_unknown = False
    status_unknown = False
    missing = feature.get("fields_missing")
    if isinstance(missing, list):
        for raw_name in missing:
            name = str(raw_name or "").strip()
            lowered = name.lower()
            degrade(FIELD_DEPENDENT_CHECKS.get(lowered, ()), f"fields_missing={name}")
            if lowered == "description":
                description_unknown = True
            elif lowered in ("issuelinks", "issue_links"):
                issuelinks_unknown = True
            elif lowered == "priority":
                priority_unknown = True
            elif lowered == "status":
                status_unknown = True
            elif name == qa_contact_field:
                degrade(("R6",), f"fields_missing={name}")

    if feature.get("qa_contact_field_fetched") is False:
        degrade(("R6",), "qa_contact_field_fetched=false")

    return {
        "degraded_checks": degraded,
        "reasons": reasons,
        "description_unknown": description_unknown,
        "issuelinks_unknown": issuelinks_unknown,
        "priority_unknown": priority_unknown,
        "status_unknown": status_unknown,
        "remote_links_status": links_status or None,
    }


def validate_features(features: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Contract problems in the input, as structured warnings.

    Reported rather than assumed away: an unknown status means a factor that
    would otherwise have fired silently does not, which is the failure mode
    hardest to notice in a ranked report.
    """
    problems: list[dict[str, Any]] = []
    for feature in features:
        key = str(feature.get("key") or "<no key>")
        checks = feature.get("checks")
        if checks is not None and not isinstance(checks, dict):
            problems.append(
                {"key": key, "kind": "checks_not_an_object", "detail": type(checks).__name__}
            )
            continue
        for code in CHECK_CODES:
            check = _check(feature, code)
            if not check:
                continue
            if not check_status_known(check, code):
                problems.append(
                    {
                        "key": key,
                        "kind": "unknown_status",
                        "check": code,
                        "detail": check_status(check, code) or "<empty>",
                    }
                )
        if "remote_links_status" not in feature and isinstance(feature.get("checks"), dict):
            fields = feature.get("fields")
            if not (isinstance(fields, dict) and "remote_links_status" in fields):
                problems.append({"key": key, "kind": "missing_remote_links_provenance"})
    return problems


# --------------------------------------------------------------------------
# F2 customer matching
# --------------------------------------------------------------------------


def extract_customer_section(description: str | None) -> str:
    if not description:
        return ""
    m = CUSTOMER_SECTION_RE.search(description)
    return m.group(1) if m else ""


def has_customer_names(
    description: str | None,
    known_accounts: tuple[str, ...] = KNOWN_ACCOUNTS_DEFAULT,
) -> tuple[bool, str | None]:
    """Mechanical F2 matcher. Returns (matched, evidence)."""
    section = extract_customer_section(description)
    if not section.strip():
        return False, None
    m = CUST_CODE_RE.search(section)
    if m:
        return True, m.group(0)
    m = REQUEST_BY_RE.search(section)
    if m:
        return True, m.group(0)[:80]
    lower = section.lower()
    for acct in known_accounts:
        if acct.lower() in lower:
            # whole-phrase / token-ish: require non-alnum boundaries roughly
            pat = re.compile(rf"(?i)(^|[^A-Za-z0-9]){re.escape(acct)}([^A-Za-z0-9]|$)")
            if pat.search(section):
                return True, acct
    return False, None


# --------------------------------------------------------------------------
# Reachability
# --------------------------------------------------------------------------


def factor_reachability(
    features: list[dict[str, Any]],
    days_to_code_freeze: int | None,
    qa_contact_field: str = DEFAULT_QA_CONTACT_FIELD,
) -> dict[str, Any]:
    """Determine which factors are evaluable given the feature set + calendar.

    Reachability requires usable inputs, not merely present check keys: a
    check that was never fetched, does not apply to the issue kind, or carries
    a status outside the agreed vocabulary does not count, and missing or
    unavailable signals must reduce the achievable maximum.
    """
    provenance = [feature_provenance(f, qa_contact_field) for f in features]

    def usable_anywhere(code: str) -> bool:
        return any(
            check_usable(_check(f, code), code) and code not in p["degraded_checks"]
            for f, p in zip(features, provenance)
        )

    unreachable: list[str] = list(PLANNED_FACTORS)

    # F2 needs a description that was actually returned.
    if not any(
        (f.get("description") or "").strip() and not p["description_unknown"]
        for f, p in zip(features, provenance)
    ):
        unreachable.append("F2")

    # F8 needs issue-link data present (a count key or a link list).
    if not any(
        _issuelinks_known(f) and not p["issuelinks_unknown"]
        for f, p in zip(features, provenance)
    ):
        unreachable.append("F8")

    # F4 needs days_to_code_freeze AND a usable R11 (the pr_count source).
    if days_to_code_freeze is None or not usable_anywhere("R11"):
        unreachable.append("F4")

    need_check = {
        "F1": "R1",
        "F3": "R2",
        "F5": "R3",
        "F6": "R6",
        "F9": "R5",
        "F10": "R8",
        "F11": "R9",
        "F12": "R10",
        "F13": "R11",
        "F14": "R12",
        "F15": "R13",
    }
    for fid, rcode in need_check.items():
        if fid in unreachable:
            continue
        if not usable_anywhere(rcode):
            unreachable.append(fid)

    # F2's gap condition is a disjunction (see score_feature): a single usable
    # check among R1/R2/R3 can confirm the gap on its own. Requiring all three
    # would drop F2 run-wide - and silently zero a feature whose own fetched
    # R1=missing already confirms the gap - whenever a sibling's checks are
    # unavailable. Per feature, an unconfirmed gap with unknown inputs stays
    # uncertain rather than scoring.
    if "F2" not in unreachable and not any(
        usable_anywhere(code) for code in ("R1", "R2", "R3")
    ):
        unreachable.append("F2")

    unreachable_set = set(unreachable)
    reachable = [f for f in MAX_WEIGHT if f not in unreachable_set]
    return {
        "factors_unreachable": sorted(unreachable_set, key=_factor_order),
        "factors_evaluable": len(reachable),
        "reachable_max": sum(MAX_WEIGHT[f] for f in reachable),
        "capped_reachable_max": capped_max_for(reachable),
        # Derived live rather than read from the import-time snapshot, so a
        # retuned weight can never leave a stale denominator in the header.
        "model_max": sum(MAX_WEIGHT.values()),
        "model_capped_max": capped_max_for(MAX_WEIGHT),
        "factor_count": len(FACTORS),
    }


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------


def apply_group_caps(active: list[dict[str, Any]]) -> int:
    by_group: dict[str, int] = {}
    for af in active:
        group = FACTORS[af["id"]]["group"]
        if group not in GROUP_CAPS:
            raise ContractError(f"factor {af['id']} belongs to unknown group {group!r}")
        by_group[group] = by_group.get(group, 0) + int(af["weight"])
    return sum(min(total, GROUP_CAPS[group]) for group, total in by_group.items())


def band_thresholds(capped_reachable_max: float) -> dict[str, int]:
    """Minimum integer score for each band, scaled to the capped achievable max."""
    return {band: math.ceil(ratio * capped_reachable_max) for band, ratio in BAND_RATIOS.items()}


def classify(score: float, capped_reachable_max: float) -> str:
    """Band a capped risk score against the capped achievable maximum.

    The displayed cutoffs are the ceilings of the same ratios, so a score
    equal to a displayed cutoff always lands in that band.
    """
    thresholds = band_thresholds(capped_reachable_max)
    if score >= thresholds["critical"]:
        return "critical"
    if score >= thresholds["high"]:
        return "high"
    if score >= thresholds["medium"]:
        return "medium"
    return "low"


def _issuelinks_count(feature: dict[str, Any]) -> int:
    if "issuelinks_count" in feature and feature["issuelinks_count"] is not None:
        return int(feature["issuelinks_count"])
    links = feature.get("issue_links") or feature.get("issuelinks") or []
    if isinstance(links, list):
        return len(links)
    return 0


def _issuelinks_known(feature: dict[str, Any]) -> bool:
    """True when issue-link data was supplied: a count key or a link list."""
    if feature.get("issuelinks_count") is not None:
        return True
    return isinstance(feature.get("issue_links"), list) or isinstance(feature.get("issuelinks"), list)


def _issuelinks_keys(feature: dict[str, Any]) -> list[str]:
    """Linked issue keys, in input order. Empty for count-only inputs."""
    links = feature.get("issue_links")
    if not isinstance(links, list):
        links = feature.get("issuelinks")
    if not isinstance(links, list):
        return []
    keys: list[str] = []
    for link in links:
        if isinstance(link, dict):
            key = link.get("key") or ((link.get("outwardIssue") or link.get("inwardIssue") or {}) or {}).get("key")
        else:
            key = link
        if key:
            keys.append(str(key))
    return keys


def _pr_count(feature: dict[str, Any]) -> int:
    r11 = _check(feature, "R11")
    if "pr_count" in r11 and r11["pr_count"] is not None:
        return int(r11["pr_count"])
    return 0


def _pr_count_known(feature: dict[str, Any]) -> bool:
    """True when the PR count is known: a fetched R11 with a count, or no_prs."""
    r11 = _check(feature, "R11")
    if not check_usable(r11, "R11"):
        return False
    if r11.get("pr_count") is not None:
        return True
    return check_status(r11, "R11") == "no_prs"


def _blocked_count(feature: dict[str, Any]) -> int:
    r5 = _check(feature, "R5")
    for key in ("blocked", "blocked_count"):
        if r5.get(key) is not None:
            return int(r5[key])
    return 0


def _r5_sample_complete(check: dict[str, Any]) -> bool:
    """True when R5 covered every work item, so a zero blocked count is real.

    Readiness reports a truncated epic traversal as incomplete_sample (or
    indeterminate when statuses could not be classified). A blocked count of
    zero over a partial sample is not evidence that nothing is blocked.
    """
    if check_status(check, "R5") in ("incomplete_sample", "indeterminate"):
        return False
    if check.get("completion_definitive") is False:
        return False
    return True


def _dor_failures(r9: dict[str, Any]) -> list[str]:
    """Named DoR sub-checks that failed, across both shapes readiness emits.

    Its criteria reference documents pass/fail/unknown strings; its own worked
    example emits booleans. Understanding only one shape silently degrades the
    F11 action to a generic sentence that names nothing.
    """
    dor = r9.get("dor_checks")
    if not isinstance(dor, dict):
        return []
    failures: list[str] = []
    for name, value in dor.items():
        if value is False:
            failures.append(str(name))
            continue
        if isinstance(value, bool):
            continue
        if str(value).strip().lower() in DOR_FAIL_VALUES:
            failures.append(str(name))
    return failures


def score_feature(
    feature: dict[str, Any],
    *,
    days_to_code_freeze: int | None,
    unreachable: set[str],
    known_accounts: tuple[str, ...] = KNOWN_ACCOUNTS_DEFAULT,
    qa_contact_field: str = DEFAULT_QA_CONTACT_FIELD,
) -> dict[str, Any]:
    active: list[dict[str, Any]] = []
    uncertain: list[str] = []
    not_applicable: list[str] = []
    actions: list[str] = []
    f2_evidence = None
    post_freeze = False
    key = feature.get("key") or "OCPSTRAT-????"

    prov = feature_provenance(feature, qa_contact_field)
    degraded = prov["degraded_checks"]

    def add(fid: str, action: str, *, variant: str | None = None) -> None:
        """Record an active factor at its configured weight (never a literal)."""
        active.append(
            {
                "id": fid,
                "name": english_factor(fid),
                "weight": factor_weight(fid, variant),
                "variant": variant,
            }
        )
        actions.append(action)

    def skip_uncertain(fid: str) -> None:
        if fid not in uncertain:
            uncertain.append(fid)

    def mark_not_applicable(fid: str) -> None:
        if fid not in not_applicable:
            not_applicable.append(fid)

    def state(code: str) -> str:
        """How a check should be treated for this feature: ok / na / unknown."""
        check = _check(feature, code)
        if check and check_not_applicable(check, code):
            return "na"
        if not check_usable(check, code) or code in degraded:
            return "unknown"
        return "ok"

    def gate(fid: str, code: str) -> bool:
        """Resolve a check-backed factor's precondition; True means evaluate it."""
        if fid in unreachable:
            return False
        kind = state(code)
        if kind == "na":
            mark_not_applicable(fid)
            return False
        if kind == "unknown":
            skip_uncertain(fid)
            return False
        return True

    r1, r2, r3 = _check(feature, "R1"), _check(feature, "R2"), _check(feature, "R3")
    r5, r6, r8 = _check(feature, "R5"), _check(feature, "R6"), _check(feature, "R8")
    r9, r10, r11 = _check(feature, "R9"), _check(feature, "R10"), _check(feature, "R11")
    r12, r13 = _check(feature, "R12"), _check(feature, "R13")

    priority = str(feature.get("priority") or "")
    status = str(feature.get("status") or "")

    # F1 - an unfetched, N/A or link-degraded R1 is never a hit for this feature
    if gate("F1", "R1"):
        if prov["priority_unknown"] or not priority:
            skip_uncertain("F1")
        elif check_status(r1, "R1") == "missing" and priority in ("Critical", "Blocker"):
            add("F1", f"Run /openshift-developer:generate-test-plan {key}")

    # F2 - mechanical match plus a CONFIRMED gap; unknown inputs are uncertain
    if "F2" not in unreachable:
        description = feature.get("description")
        matched, evidence = has_customer_names(description, known_accounts)
        if prov["description_unknown"] or not (description or "").strip():
            # No description was fetched for this feature, so customer evidence
            # is unknown - not "no customer". Readiness reports the same case as
            # unknown; record uncertainty instead of a silent zero.
            skip_uncertain("F2")
        elif matched:
            ok1, ok2, ok3 = state("R1") == "ok", state("R2") == "ok", state("R3") == "ok"
            confirmed_gap = (
                (ok1 and check_status(r1, "R1") == "missing")
                or (ok2 and check_status(r2, "R2") in ("unfilled", "partial"))
                or (
                    ok3
                    and (
                        check_status(r3, "R3") == "empty"
                        or r3.get("automation_pct_valid") is False
                    )
                )
            )
            if confirmed_gap:
                f2_evidence = evidence
                add("F2", "Review customer impact; prioritize template completion")
            elif not (ok1 and ok2 and ok3):
                # The gap is unconfirmed and at least one input is unknown or
                # N/A, so "no gap" is not established either.
                skip_uncertain("F2")

    # F3 - template completeness
    if gate("F3", "R2"):
        r2_status = check_status(r2, "R2")
        if r2_status == "unfilled":
            add("F3", "Fill Requirements, Deployment, Use Cases sections in Jira", variant="unfilled")
        elif r2_status == "partial":
            add("F3", "Complete remaining template sections", variant="partial")

    # F4 - requires a known PR count; unknown PR data is uncertain, never a hit
    if "F4" not in unreachable:
        if state("R11") == "na":
            mark_not_applicable("F4")
        elif days_to_code_freeze is None or not _pr_count_known(feature) or "R11" in degraded:
            skip_uncertain("F4")
        elif _pr_count(feature) == 0 and days_to_code_freeze < 30:
            post_freeze = days_to_code_freeze < 0
            msg = (
                "Past code freeze with no implementation - escalate for exception or deferral"
                if post_freeze
                else "Escalate: feature promised but no implementation delivered"
            )
            add("F4", msg)

    # F5 - consume the readiness boolean; never re-parse automation_pct text.
    # Unknown counts are uncertain, not confirmed zero.
    if gate("F5", "R3"):
        automation_invalid = r3.get("automation_pct_valid") is False
        est = r3.get("estimated_tests")
        est_n: int | None = None
        if est is not None:
            try:
                est_n = int(est)
            except (TypeError, ValueError):
                est_n = None
        confirmed_zero = est_n == 0 or check_status(r3, "R3") == "empty"
        if automation_invalid or confirmed_zero:
            add("F5", "Update Quality Status table with current test counts")
        elif est_n is None:
            skip_uncertain("F5")

    # F6 - only a fetched-and-empty QA contact fires
    if gate("F6", "R6"):
        r6_status = check_status(r6, "R6")
        if r6_status == "unknown":
            skip_uncertain("F6")
        elif r6_status == "empty":
            add("F6", "Assign a QA contact to this feature")

    # F7 is never evaluated: it is reported once per run in
    # factors_unreachable, not per feature.

    # F8 - a feature carrying no issue-link data at all is uncertain, not a
    # confirmed zero; when it fires, name the issues to review.
    if "F8" not in unreachable:
        if prov["issuelinks_unknown"] or not _issuelinks_known(feature):
            skip_uncertain("F8")
        else:
            n = _issuelinks_count(feature)
            if n > 10:
                keys = _issuelinks_keys(feature)
                if keys:
                    shown = keys[:10]
                    # The count key and the list can disagree; never claim more
                    # hidden links than the larger of the two actually implies.
                    extra = max(n, len(keys)) - len(shown)
                    detail = ", ".join(shown) + (f" (+{extra} more)" if extra > 0 else "")
                else:
                    detail = f"{n} linked issues"
                add("F8", f"Review interop surfaces: {detail}")

    # F9 - blocked work items. A zero count over a truncated traversal is not
    # evidence that nothing is blocked.
    if gate("F9", "R5"):
        if _blocked_count(feature) > 0:
            add("F9", "Review blocked items; unblock or rescope")
        elif not _r5_sample_complete(r5):
            skip_uncertain("F9")

    # F10 - quality work items
    if gate("F10", "R8"):
        if check_status(r8, "R8") == "none":
            add("F10", "Create QE stories/tasks for test writing and CI integration")

    # F11 - Definition of Ready
    if gate("F11", "R9"):
        if check_status(r9, "R9") == "not_met":
            failures = _dor_failures(r9)
            detail = ", ".join(failures) if failures else "incomplete DoR criteria"
            add("F11", f"Complete DoR: {detail}")

    # F12 - only not_visible fires; a genuine "unknown" is uncertain
    if gate("F12", "R10"):
        r10_status = check_status(r10, "R10")
        if r10_status == "unknown":
            skip_uncertain("F12")
        elif r10_status == "not_visible":
            add("F12", "Add test suite to CI job configuration")

    # F13 - PR evidence
    if gate("F13", "R11"):
        if check_status(r11, "R11") == "no_prs":
            add("F13", "Link PRs to feature; ensure CI passes")

    # F14 - documentation
    if gate("F14", "R12"):
        if check_status(r12, "R12") == "missing":
            add("F14", "Create documentation; link OSDOCS issue")

    # F15 - Release Pending eligibility
    if gate("F15", "R13"):
        if prov["status_unknown"] or not status:
            skip_uncertain("F15")
        elif status == "Release Pending" and check_status(r13, "R13") == "not_eligible":
            missing = r13.get("rp_missing") or r13.get("missing") or []
            detail = ", ".join(str(m) for m in missing) if isinstance(missing, list) and missing else "eligibility gaps"
            add("F15", f"Feature at RP but missing: {detail}. Move back or complete work")

    raw_score = sum(a["weight"] for a in active)
    risk_score = apply_group_caps(active)

    # Real invariant, not a tautology: every active factor must carry exactly
    # the weight its configuration says, so a hand-edited weight or a wrong F3
    # variant fails loudly instead of quietly shifting a band.
    expected = sum(factor_weight(a["id"], a.get("variant")) for a in active)
    if raw_score != expected:
        raise ContractError(
            f"{key}: raw_score {raw_score} != configured weight sum {expected} "
            f"for {[a['id'] for a in active]}"
        )
    if risk_score > raw_score:
        raise ContractError(f"{key}: capped score {risk_score} exceeds raw score {raw_score}")

    comps = feature.get("components") or []
    if isinstance(comps, str):
        comps = [comps]
    team = comps[0] if comps else "Unassigned"

    # How many check-consuming inputs were actually fetched, applicable and
    # parseable. Zero usable checks means the feature is materially
    # unassessed: reported as insufficient data, never "low".
    usable_checks = sum(
        1
        for code in CHECK_CODES
        if check_usable(_check(feature, code), code) and code not in degraded
    )
    na_checks = sum(1 for code in CHECK_CODES if check_not_applicable(_check(feature, code), code))
    present_checks = sum(1 for code in CHECK_CODES if _check(feature, code))

    if usable_checks:
        insufficient_reason = None
    elif na_checks and na_checks == present_checks:
        insufficient_reason = "all_checks_not_applicable"
    else:
        insufficient_reason = "no_usable_checks"

    return {
        "key": key,
        "name": feature.get("name") or feature.get("summary") or "",
        "priority": priority,
        "status": status,
        "team": team,
        "components": comps,
        "raw_score": raw_score,
        "risk_score": risk_score,
        "active_factors": active,
        "factors_uncertain": sorted(set(uncertain), key=_factor_order),
        "factors_not_applicable": sorted(set(not_applicable), key=_factor_order),
        "actions": actions,
        "f2_evidence": f2_evidence,
        "post_freeze": post_freeze if any(a["id"] == "F4" for a in active) else None,
        "usable_checks": usable_checks,
        "not_applicable_checks": na_checks,
        "insufficient_reason": insufficient_reason,
        "provenance_degraded": sorted(degraded),
        "provenance_reasons": prov["reasons"],
        "readiness_verdict": feature.get("verdict"),
    }


def _numeric_id(key: str) -> int:
    m = re.search(r"(\d+)$", key or "")
    return int(m.group(1)) if m else 10**9


def _safe_filename_id(value: Any) -> str:
    """Encode a report identifier (team / release / key) as one safe path component."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(value)).strip("-") or "unknown"


def sort_features(scored: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank by capped risk score, then priority, then numeric issue id.

    days_to_code_freeze is deliberately not a tiebreaker: it is one run-global
    scalar, identical for every feature in the run, so it can never separate
    two rows.
    """
    return sorted(
        scored,
        key=lambda f: (
            -int(f.get("risk_score") or 0),
            PRIORITY_RANK.get(str(f.get("priority") or ""), 9),
            _numeric_id(str(f.get("key") or "")),
        ),
    )


# --------------------------------------------------------------------------
# Release calendar
# --------------------------------------------------------------------------


def load_calendar(path: Path = DEFAULT_CALENDAR_PATH) -> dict[str, Any]:
    if not path.exists():
        return {"code_freeze": {}}
    data = json.loads(path.read_text())
    if not isinstance(data.get("code_freeze"), dict):
        raise ContractError(f"{path}: expected an object under 'code_freeze'")
    return data


def days_to_code_freeze(
    release: str,
    today: date | None = None,
    path: Path = DEFAULT_CALENDAR_PATH,
) -> tuple[int | None, str | None]:
    """Calendar days from today (UTC) until the release's code freeze.

    Returns (days, warning). Date arithmetic belongs here rather than in a
    prompt: it is the single input that flips F4 and chooses the post-freeze
    escalation wording.
    """
    calendar = load_calendar(path)
    freezes = calendar.get("code_freeze") or {}
    key = release if release in freezes else f"openshift-{str(release).removeprefix('openshift-')}"
    raw = freezes.get(key)
    if not raw:
        return None, NO_FREEZE_DATE_WARNING.format(release=release)
    try:
        freeze = date.fromisoformat(str(raw))
    except ValueError as exc:
        raise ContractError(f"{path}: bad ISO date {raw!r} for {key}") from exc
    now = today or datetime.now(timezone.utc).date()
    delta = (freeze - now).days
    notes: list[str] = []
    if delta < 0:
        notes.append(f"{key} code freeze was {abs(delta)} day(s) ago ({freeze.isoformat()}).")
    # An unverified freeze date still scores, but it must never pass as an
    # authoritative one: F4 is worth 7 points and chooses the post-freeze
    # escalation wording off this single number.
    record = (calendar.get("provenance") or {}).get(key) or {}
    if record.get("verified") is not True:
        notes.append(
            f"{key} code freeze ({freeze.isoformat()}) is UNVERIFIED"
            + (f" - {record['source']}" if record.get("source") else " - no provenance recorded")
            + ". Confirm against the release schedule before using this run for go/no-go."
        )
    return delta, (" ".join(notes) or None)


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def load_features_from_readiness(
    path: Path, team_filter: str | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = json.loads(path.read_text())
    features: list[dict[str, Any]] = []
    teams = data.get("teams")
    if isinstance(teams, dict):
        for tname, tbody in teams.items():
            for f in (tbody or {}).get("features") or []:
                feat = dict(f)
                if "components" not in feat or not feat["components"]:
                    feat["components"] = [tname]
                features.append(feat)
    elif isinstance(teams, list):
        for tbody in teams:
            tname = tbody.get("name") or tbody.get("team") or "Unassigned"
            for f in tbody.get("features") or []:
                feat = dict(f)
                if "components" not in feat or not feat["components"]:
                    feat["components"] = [tname]
                features.append(feat)
    else:
        features = list(data.get("features") or [])
        # Single-feature readiness sidecars store output under "feature"
        if not features:
            single = data.get("feature")
            if isinstance(single, dict):
                features = [dict(single)]

    # Readiness groups multi-component features under each team - dedupe by key.
    deduped: dict[str, dict[str, Any]] = {}
    for f in features:
        key = str(f.get("key") or "")
        if not key:
            continue
        if key not in deduped:
            deduped[key] = f
            continue
        existing = deduped[key]
        comps = list(existing.get("components") or [])
        for c in f.get("components") or []:
            if c not in comps:
                comps.append(c)
        existing["components"] = comps
    features = list(deduped.values())

    if team_filter:
        tf = team_filter.lower()
        features = [
            f for f in features if any(str(c).lower() == tf for c in (f.get("components") or []))
        ]
    return data, features


def load_features_from_fixture(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    text = path.read_text()
    if path.suffix in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore
        except ImportError as e:
            raise SystemExit("PyYAML required for fixture YAML") from e
        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    return data, list(data.get("features") or [])


def sidecar_age_days(meta: dict[str, Any], today: datetime | None = None) -> float | None:
    raw = meta.get("generated")
    if not raw:
        return None
    text = str(raw).strip().replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    now = today or datetime.now(timezone.utc)
    return (now - stamp).total_seconds() / 86400.0


def check_coverage_pct(features: list[dict[str, Any]]) -> float:
    """Percentage of features carrying every check-consuming R result."""
    if not features:
        return 0.0
    complete = sum(
        1 for f in features if all(_check(f, code) for code in CHECK_CODES)
    )
    return 100.0 * complete / len(features)


# --------------------------------------------------------------------------
# Report construction
# --------------------------------------------------------------------------


def build_report(
    *,
    release: str,
    scope: str,
    team: str | None,
    features_in: list[dict[str, Any]],
    days_to_code_freeze: int | None,
    generated: str | None = None,
    readiness_meta: dict[str, Any] | None = None,
    known_accounts: tuple[str, ...] = KNOWN_ACCOUNTS_DEFAULT,
    qa_contact_field: str = DEFAULT_QA_CONTACT_FIELD,
    contract_problems: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    reach = factor_reachability(features_in, days_to_code_freeze, qa_contact_field)
    unreachable = set(reach["factors_unreachable"])
    capped_reachable_max = reach["capped_reachable_max"]

    scored = [
        score_feature(
            f,
            days_to_code_freeze=days_to_code_freeze,
            unreachable=unreachable,
            known_accounts=known_accounts,
            qa_contact_field=qa_contact_field,
        )
        for f in features_in
    ]
    medium_cutoff = band_thresholds(capped_reachable_max)["medium"]
    for s in scored:
        # Weight this feature could have scored but could not evaluate. N/A
        # factors are excluded: "does not apply" is an answer, "not fetched"
        # is not.
        unexplained = sum(MAX_WEIGHT[f] for f in s.get("factors_uncertain") or [])
        s["unexplained_weight"] = unexplained

        # A feature with no usable readiness checks is materially unassessed:
        # reported as insufficient data - never "low risk" - and excluded from
        # the four band counts.
        if s.get("usable_checks", 0) == 0:
            s["classification"] = "insufficient_data"
            continue

        band = classify(s["risk_score"], capped_reachable_max)
        # "Low risk" must mean "we looked and found nothing", not "we could
        # not look". A feature whose unevaluable factors could by themselves
        # have reached the medium cutoff has not been cleared, so it is
        # reported as insufficient data rather than rendered green. Confirmed
        # findings still stand: a feature that already reaches medium or above
        # keeps its band whatever else was unknown.
        if band == "low" and unexplained >= medium_cutoff:
            s["classification"] = "insufficient_data"
            s["insufficient_reason"] = "unexplained_weight"
            continue
        s["classification"] = band
    scored = sort_features(scored)

    summary = {
        "critical_risk": sum(1 for s in scored if s["classification"] == "critical"),
        "high_risk": sum(1 for s in scored if s["classification"] == "high"),
        "medium_risk": sum(1 for s in scored if s["classification"] == "medium"),
        "low_risk": sum(1 for s in scored if s["classification"] == "low"),
        "insufficient_data": sum(1 for s in scored if s["classification"] == "insufficient_data"),
        "total": len(scored),
    }
    # Features that actually carry a band. Saturation and calibration are
    # statements about banded features, so an unassessed feature must not be
    # able to switch those warnings off.
    summary["banded"] = summary["total"] - summary["insufficient_data"]

    uncertain_counts: dict[str, int] = {}
    for s in scored:
        for u in s.get("factors_uncertain") or []:
            uncertain_counts[u] = uncertain_counts.get(u, 0) + 1
    banded_keys = {s["key"] for s in scored if s["classification"] != "insufficient_data"}
    banded_uncertain: dict[str, int] = {}
    for s in scored:
        if s["key"] not in banded_keys:
            continue
        for u in s.get("factors_uncertain") or []:
            banded_uncertain[u] = banded_uncertain.get(u, 0) + 1
    saturated_uncertain = sorted(
        (fid for fid, n in banded_uncertain.items() if summary["banded"] and n == summary["banded"]),
        key=_factor_order,
    )

    # Readiness reaches its own verdict per feature. A flat disagreement is a
    # signal in its own right - one of the two models is miscalibrated - so it
    # is surfaced rather than silently ignored.
    verdict_conflicts = [
        {
            "key": s["key"],
            "readiness_verdict": s.get("readiness_verdict"),
            "risk_classification": s["classification"],
        }
        for s in scored
        if str(s.get("readiness_verdict") or "").lower() == "ready"
        and s["classification"] in ("critical", "high")
    ]

    title_scope = release
    if scope == "team" and team:
        title_scope = f"{release} / {team}"

    return {
        "release": release,
        "generated": generated or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scope": scope,
        "team": team,
        "title_scope": title_scope,
        "days_to_code_freeze": days_to_code_freeze,
        "contract_version": CONTRACT_VERSION,
        "coverage": {
            "features_scored": len(scored),
            "features_in_release": len(features_in),
            "factors_evaluable": reach["factors_evaluable"],
            "factor_count": FACTOR_COUNT,
            "factors_unreachable": reach["factors_unreachable"],
            "factors_uncertain_saturated": saturated_uncertain,
            "factors_uncertain_counts": dict(sorted(uncertain_counts.items(), key=lambda kv: _factor_order(kv[0]))),
            "reachable_max": reach["reachable_max"],
            "capped_reachable_max": capped_reachable_max,
            "model_max": reach["model_max"],
            "model_capped_max": reach["model_capped_max"],
            "band_ratios": dict(BAND_RATIOS),
            "thresholds": band_thresholds(capped_reachable_max),
        },
        "summary": summary,
        "features": scored,
        "readiness_meta": readiness_meta or {},
        "contract_problems": contract_problems or [],
        "warnings": warnings or [],
        "verdict_conflicts": verdict_conflicts,
        "refused": False,
    }


# --------------------------------------------------------------------------
# Markdown rendering
# --------------------------------------------------------------------------


def render_markdown(report: dict[str, Any]) -> str:
    cov = report["coverage"]
    summary = report["summary"]
    feats = report["features"]
    title = report.get("title_scope") or report.get("release") or "feature"
    is_single = report.get("scope") == "feature" and len(feats) == 1
    lines: list[str] = []
    if is_single:
        lines.append(f"# Feature Risk - {feats[0].get('key') or title}")
    else:
        lines.append(f"# Feature Risk Report - {title}")
    lines.append(f"Generated: {report.get('generated', '')}")
    unreachable_names = ", ".join(english_factor(fid) for fid in cov["factors_unreachable"]) or "none"
    lines.append(
        f"Coverage: Scored {cov['features_scored']} of "
        f"{cov.get('features_in_release', cov['features_scored'])} features. "
        f"Factors evaluable: {cov['factors_evaluable']}/{cov.get('factor_count', FACTOR_COUNT)} "
        f"(unreachable: {unreachable_names})."
    )
    thr = cov["thresholds"]
    lines.append(
        f"Maximum achievable score: {cov['capped_reachable_max']}/"
        f"{cov.get('model_capped_max', MODEL_CAPPED_MAX)} after group caps "
        f"({cov['reachable_max']}/{cov.get('model_max', MODEL_MAX)} before caps). "
        f"Thresholds (scaled, minimum score per band): "
        f"critical>={thr['critical']} high>={thr['high']} medium>={thr['medium']}"
    )
    lines.append("")

    # Calibration / saturation
    calib: list[str] = []
    banded = summary.get("banded", summary["total"])
    if banded >= 10 and summary["critical_risk"] + summary["high_risk"] == banded:
        calib.append(
            "- SATURATION: every banded feature is Critical/High. Likely truncated factor "
            "reachability and/or widespread readiness gaps - treat as a triage queue, not "
            "proof of an org-wide emergency."
        )
    for fid in cov.get("factors_uncertain_saturated") or []:
        calib.append(
            f"- CALIBRATION: {english_factor(fid)} ({fid}) was uncertain for 100% of {banded} "
            "banded features (upstream readiness data unfetched/unavailable). Excluded from "
            "scores - not a confirmed hit."
        )
    for conflict in report.get("verdict_conflicts") or []:
        calib.append(
            f"- DISAGREEMENT: {conflict['key']} is readiness-verdict 'ready' but risk-banded "
            f"{conflict['risk_classification']}. Reconcile before relying on either."
        )
    for problem in report.get("contract_problems") or []:
        if problem.get("kind") == "unknown_status":
            calib.append(
                f"- CONTRACT: {problem['key']} {problem['check']} carries unrecognised status "
                f"'{problem['detail']}' - treated as unknown, excluded from scoring."
            )
    for warning in report.get("warnings") or []:
        calib.append(f"- {warning}")
    if calib:
        lines.append("## Calibration")
        lines.extend(calib)
        lines.append("")

    # Data coverage - only when something incomplete
    meta = report.get("readiness_meta") or {}
    uncertain = cov.get("factors_uncertain_saturated") or []
    # Features already reported as insufficient data are accounted for by
    # their own row; repeating them once per unevaluable factor turns this
    # table into noise and buries the partial gaps that actually change how a
    # score should be read.
    uncertain_by_factor: dict[str, list[str]] = {}
    na_features: set[str] = set()
    na_factors: set[str] = set()
    degraded_features: list[str] = []
    for f in feats:
        key = str(f.get("key"))
        banded_feature = f.get("classification") != "insufficient_data"
        if banded_feature:
            for u in f.get("factors_uncertain") or []:
                uncertain_by_factor.setdefault(u, []).append(key)
        if f.get("factors_not_applicable"):
            na_features.add(key)
            na_factors.update(f["factors_not_applicable"])
        if f.get("provenance_degraded") and banded_feature:
            degraded_features.append(key)
    insuff = summary.get("insufficient_data") or 0
    if (
        uncertain_by_factor
        or na_factors
        or degraded_features
        or insuff
        or meta.get("qa_contact_field_fetched_any") is False
        or meta.get("data_coverage_needed")
    ):
        unreachable_list = cov.get("factors_unreachable") or []
        lines.append("## Data coverage")
        lines.append("| Item | Value |")
        lines.append("|---|---|")
        if insuff:
            reasons: dict[str, int] = {}
            for f in feats:
                if f.get("classification") == "insufficient_data":
                    reasons[str(f.get("insufficient_reason") or "no_usable_checks")] = (
                        reasons.get(str(f.get("insufficient_reason") or "no_usable_checks"), 0) + 1
                    )
            wording = {
                "no_usable_checks": "no usable readiness checks",
                "all_checks_not_applicable": "every check not applicable to the issue kind",
                "unexplained_weight": "too much unevaluable weight to clear as low risk",
            }
            detail = "; ".join(
                f"{n} with {wording.get(reason, reason)}" for reason, n in sorted(reasons.items())
            )
            lines.append(
                f"| Features with insufficient data | {insuff} ({detail}) - "
                "excluded from the four risk bands, never counted as Low Risk |"
            )
        if degraded_features:
            shown = ", ".join(degraded_features[:5]) + ("..." if len(degraded_features) > 5 else "")
            lines.append(
                f"| Features with degraded provenance | {len(degraded_features)} ({shown}) - "
                "a failed upstream fetch voided one or more checks; excluded, not scored |"
            )
        qa = meta.get("qa_contact_field_fetched_any")
        if qa is False:
            lines.append(
                "| QA contact evaluable | no -> No QA contact factor excluded (uncertain), "
                "not confirmed missing |"
            )
        if "F12" in uncertain or meta.get("r10_all_unknown"):
            lines.append(
                "| Tests visible in CI | unknown upstream -> Tests not in CI factor does not fire |"
            )
        if "F2" in unreachable_list:
            lines.append("| Customer-linked gaps (F2) | unreachable (no descriptions in input) |")
        if "F7" in unreachable_list:
            lines.append("| High plan drift (F7) | planned - analyze-plan-drift not available |")
        total = len(feats)
        for fid in sorted(uncertain_by_factor, key=_factor_order):
            keys = uncertain_by_factor[fid]
            shown = ", ".join(keys[:5]) + ("..." if len(keys) > 5 else "")
            scope_text = "all" if len(keys) == total else f"{len(keys)} of {total}"
            lines.append(
                f"| {english_factor(fid)} ({fid}) | uncertain for {scope_text} features "
                f"({shown}) - excluded from score, not a confirmed hit |"
            )
        if na_factors:
            names = ", ".join(english_factor(f) for f in sorted(na_factors, key=_factor_order))
            shown = ", ".join(sorted(na_features)[:5]) + ("..." if len(na_features) > 5 else "")
            lines.append(
                f"| Checks not applicable by issue kind | {len(na_features)} of {total} features "
                f"({shown}): {names} - the check does not apply, which is not a pass |"
            )
        lines.append("")

    lines.append("## Risk Summary")
    lines.append("| Classification | Count |")
    lines.append("|---|---|")
    lines.append(f"| Critical Risk | {summary['critical_risk']} |")
    lines.append(f"| High Risk | {summary['high_risk']} |")
    lines.append(f"| Medium Risk | {summary['medium_risk']} |")
    lines.append(f"| Low Risk | {summary['low_risk']} |")
    if summary.get("insufficient_data"):
        lines.append(f"| Insufficient Data | {summary['insufficient_data']} |")
    lines.append("")

    if is_single:
        f = feats[0]
        factors = f.get("active_factors") or []
        actions = f.get("actions") or []
        lines.append("## Factor Breakdown")
        lines.append("| Factor | Weight | Action |")
        lines.append("|---|---|---|")
        for idx, a in enumerate(factors):
            action = actions[idx] if idx < len(actions) else ""
            lines.append(f"| {a.get('name') or a.get('id')} | +{a.get('weight')} | {action} |")
        if not factors:
            lines.append("| - | 0 | No active risk factors |")
        uncertain_f = f.get("factors_uncertain") or []
        if uncertain_f:
            lines.append("")
            lines.append(
                "Excluded as uncertain (upstream data unfetched/unavailable - not scored): "
                + ", ".join(english_factor(u) for u in uncertain_f)
            )
        na_f = f.get("factors_not_applicable") or []
        if na_f:
            lines.append("")
            lines.append(
                "Not applicable to this issue kind (not scored, not a pass): "
                + ", ".join(english_factor(n) for n in na_f)
            )
        if f.get("f2_evidence"):
            lines.append("")
            lines.append(f"Customer evidence: **{f['f2_evidence']}**")
        if f.get("post_freeze"):
            lines.append("")
            lines.append(
                "Past code freeze with no implementation - escalate for exception or deferral."
            )
        return "\n".join(lines)

    # Only promise urgency when there is some. A clean release must not be
    # rendered under a header demanding immediate attention.
    urgent = [f for f in feats if f["classification"] in ("critical", "high")]
    if urgent:
        lines.append("## Top 5 - Immediate Attention Required")
        shortlist = urgent[:5]
    else:
        lines.append("## Top Risks")
        lines.append(
            "_No feature reached Critical or High risk. The highest-scoring features follow "
            "for context only._"
        )
        shortlist = [f for f in feats if f["classification"] != "insufficient_data"][:5]
    for i, f in enumerate(shortlist, 1):
        names = ", ".join(a["name"] for a in (f.get("active_factors") or [])[:4])
        action = (f.get("actions") or ["Review active factors"])[0]
        raw_name = str(f.get("name") or "")
        display_name = raw_name if len(raw_name) <= 42 else raw_name[:41].rstrip() + "..."
        lines.append(
            f"{i}. **{f['key']}** - {display_name} · {f.get('priority')} · "
            f"score **{f['risk_score']}** ({f['classification']})"
        )
        lines.append(
            f"   Factors: {names or '-'}"
            + ("..." if len(f.get("active_factors") or []) > 4 else "")
        )
        lines.append(f"   -> {action}")
    if not shortlist:
        lines.append("_(none)_")
    lines.append("")

    lines.append("## Full Ranked Table")
    lines.append("| Rank | Feature | Team | Raw | Score | Class | Priority | Top Factors |")
    lines.append("|---|---|---|---|---|---|---|---|")
    badge = {
        "critical": "critical",
        "high": "high",
        "medium": "medium",
        "low": "low",
        "insufficient_data": "insufficient data",
    }
    for i, f in enumerate(feats, 1):
        factors = f.get("active_factors") or []
        top = ", ".join(a["name"] for a in factors[:4]) or "-"
        if len(factors) > 4:
            top += "..."
        lines.append(
            f"| {i} | {f['key']} | {f.get('team') or 'Unassigned'} | {f['raw_score']} | "
            f"{f['risk_score']} | {badge.get(f['classification'], f['classification'])} | "
            f"{f.get('priority') or ''} | {top} |"
        )
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI helpers
# --------------------------------------------------------------------------


def resolve_known_accounts(raw: str | None) -> tuple[str, ...]:
    """Accounts allowlist from a file path or a comma-separated list."""
    if not raw:
        return KNOWN_ACCOUNTS_DEFAULT
    path = Path(raw)
    if path.exists():
        if path.suffix == ".json":
            data = json.loads(path.read_text())
            names = data.get("known_accounts") if isinstance(data, dict) else data
        else:
            names = [ln.strip() for ln in path.read_text().splitlines()]
        return tuple(str(n).strip() for n in (names or []) if str(n).strip())
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def resolve_days_to_freeze(
    args: argparse.Namespace,
    release: str,
    sidecar_days: int | None = None,
) -> tuple[int | None, str | None]:
    """Days to code freeze, from the first source that has one.

    Precedence, most explicit first:
      1. --days-to-freeze N
      2. --code-freeze YYYY-MM-DD
      3. the readiness sidecar's own days_to_code_freeze
      4. a team calendar, only when one was supplied or dropped in place
      5. nothing - F4 is unreachable and the report says how to supply a date

    There is deliberately no committed calendar to fall back on. A stale
    hand-maintained date is worse than an absent one here: absent makes F4
    unreachable and visible, stale silently fires a 7-point factor and picks
    the post-freeze escalation wording.
    """
    today = date.fromisoformat(args.today) if getattr(args, "today", None) else None
    now = today or datetime.now(timezone.utc).date()

    if getattr(args, "days_to_freeze", None) is not None:
        return args.days_to_freeze, None

    if getattr(args, "code_freeze", None):
        try:
            freeze = date.fromisoformat(args.code_freeze)
        except ValueError as exc:
            raise ContractError(f"--code-freeze {args.code_freeze!r} is not an ISO date") from exc
        delta = (freeze - now).days
        note = (
            f"Code freeze {freeze.isoformat()} was {abs(delta)} day(s) ago."
            if delta < 0
            else None
        )
        return delta, note

    if sidecar_days is not None:
        return int(sidecar_days), None

    calendar_path = Path(args.calendar) if getattr(args, "calendar", None) else DEFAULT_CALENDAR_PATH
    if calendar_path.exists():
        return days_to_code_freeze(release, today, calendar_path)

    return None, NO_FREEZE_DATE_WARNING.format(release=release)


def _write_refusal(out_dir: Path, reason: str, extra: dict[str, Any] | None = None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"refused": True, "reason": reason}
    if extra:
        payload.update(extra)
    (out_dir / "refusal.json").write_text(json.dumps(payload, indent=2) + "\n")
    (out_dir / "refusal.md").write_text(
        f"# Risk scoring refused\n\n{reason}\n\n"
        "Run assess-feature-readiness with the matching scope and full R1-R13 coverage first.\n"
    )


def _latest_dir(out_dir: Path) -> Path:
    """Where the -latest pointers belong.

    When the report is written into a per-run directory (.../runs/<RUN_ID>),
    a "latest" copy beside it would be a byte-identical duplicate of the only
    report in that directory. Put it one level above the runs/ folder, where
    it actually points at something.
    """
    if out_dir.parent.name == "runs":
        return out_dir.parent.parent
    return out_dir


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


def cmd_freeze_days(args: argparse.Namespace) -> int:
    args.days_to_freeze = None
    days, warning = resolve_days_to_freeze(args, args.release)
    print(
        json.dumps(
            {"release": args.release, "days_to_code_freeze": days, "warning": warning}, indent=2
        )
    )
    return 0 if days is not None else 1


SIPPY_RELEASES_URL = "https://sippy.dptools.openshift.org/api/releases"


def check_calendar(
    sippy: dict[str, Any] | None,
    today: date | None = None,
    path: Path = DEFAULT_CALENDAR_PATH,
) -> dict[str, Any]:
    """Cross-check the hand-maintained calendar against Sippy's release data.

    Sippy knows development_start and ga but not code_freeze, so it cannot
    supply these dates - it can only prove one wrong. Two things it catches
    that nobody notices by eye: a freeze date later than its own release's GA,
    and an in-flight release nobody added.
    """
    calendar = load_calendar(path)
    freezes = calendar.get("code_freeze") or {}
    provenance = calendar.get("provenance") or {}
    now = today or datetime.now(timezone.utc).date()

    problems: list[str] = []
    unverified: list[str] = []
    missing: list[str] = []

    for key, raw in sorted(freezes.items()):
        try:
            freeze = date.fromisoformat(str(raw))
        except ValueError:
            problems.append(f"{key}: {raw!r} is not an ISO date")
            continue
        if (provenance.get(key) or {}).get("verified") is not True:
            unverified.append(key)

    if sippy:
        dates = sippy.get("dates") or {}
        ga_dates = sippy.get("ga_dates") or {}

        def ga_of(short: str) -> str | None:
            entry = dates.get(short) or {}
            return str(entry.get("ga") or ga_dates.get(short) or "")[:10] or None

        for key, raw in sorted(freezes.items()):
            short = str(key).removeprefix("openshift-")
            ga = ga_of(short)
            if ga and str(raw) > ga:
                problems.append(
                    f"{key}: code freeze {raw} is after its GA date {ga} - impossible"
                )
            if short not in dates and short not in ga_dates:
                problems.append(f"{key}: unknown to Sippy - check the release name")

        for short, entry in sorted(dates.items()):
            if not isinstance(entry, dict) or not entry.get("development_start"):
                continue
            ga = ga_of(short)
            if ga and ga < now.isoformat():
                continue  # already GA, nothing left to assess pre-freeze
            if not re.fullmatch(r"\d+\.\d+", short):
                continue  # skip layered-product and variant streams
            if f"openshift-{short}" not in freezes:
                missing.append(
                    f"openshift-{short} (development_start {entry['development_start']}, not yet GA)"
                )

    return {
        "calendar": str(path),
        "entries": len(freezes),
        "problems": problems,
        "unverified": unverified,
        "in_flight_missing": sorted(missing),
        "sippy_consulted": bool(sippy),
    }


def cmd_check_calendar(args: argparse.Namespace) -> int:
    sippy: dict[str, Any] | None = None
    if not args.offline:
        import urllib.request

        try:
            with urllib.request.urlopen(SIPPY_RELEASES_URL, timeout=30) as response:
                sippy = json.loads(response.read().decode())
        except Exception as exc:  # noqa: BLE001 - network is best-effort
            print(f"warning: could not reach Sippy ({exc}); structural checks only", file=sys.stderr)
    today = date.fromisoformat(args.today) if args.today else None
    result = check_calendar(sippy, today, Path(args.calendar))
    print(json.dumps(result, indent=2))
    return 1 if result["problems"] else 0


def cmd_validate(args: argparse.Namespace) -> int:
    path = Path(args.readiness or args.fixture)
    if args.readiness:
        meta, features = load_features_from_readiness(path)
    else:
        meta, features = load_features_from_fixture(path)
    problems = validate_features(features)
    report = {
        "contract_version": CONTRACT_VERSION,
        "path": str(path),
        "features": len(features),
        "check_coverage_pct": round(check_coverage_pct(features), 1),
        "sidecar_age_days": (
            round(sidecar_age_days(meta), 2) if sidecar_age_days(meta) is not None else None
        ),
        "problems": problems,
    }
    print(json.dumps(report, indent=2))
    blocking = [p for p in problems if p["kind"] != "missing_remote_links_provenance"]
    return 1 if (blocking and args.strict_contract) else 0


def cmd_score(args: argparse.Namespace) -> int:
    team = args.team
    warnings: list[str] = []
    out = Path(args.out_dir)
    known_accounts = resolve_known_accounts(args.known_accounts)
    qa_field = args.qa_contact_field

    if args.readiness:
        meta, features = load_features_from_readiness(Path(args.readiness), team_filter=team)
        release = args.release or meta.get("release") or "openshift-5.1"
        scope = args.scope or ("team" if team else meta.get("scope") or "release")
        if team and scope == "release":
            scope = "team"

        # Step 4.0.1 - never write a release-labeled report from a team-scoped
        # sidecar, or when --release contradicts the sidecar.
        sidecar_scope = str(meta.get("scope") or "").strip().lower()
        sidecar_release = meta.get("release")

        # A team-scoped sidecar holds part of a release. Adopting its scope
        # without knowing which team produces a partial ranking under a
        # full-release title - the precise failure Step 4.0.1 forbids. Take
        # the team name from the sidecar if it carries one; otherwise refuse
        # rather than publish an unlabelled subset.
        if sidecar_scope == "team" and not team:
            sidecar_team = meta.get("team") or meta.get("component")
            if sidecar_team:
                team = str(sidecar_team)
                scope = "team"
                warnings.append(
                    f"Scope taken from the readiness sidecar: this ranks the {team} component "
                    "only, not the full release."
                )
            else:
                reason = (
                    "Readiness sidecar is team-scoped but names no team, and no --team was "
                    "given. Ranking it would publish part of a release under a full-release "
                    "title. Re-run assess-feature-readiness release-wide, or pass --team."
                )
                _write_refusal(out, reason)
                print(reason)
                return 1

        scope_mismatch = scope == "release" and sidecar_scope not in ("", "release")
        release_mismatch = bool(args.release and sidecar_release and args.release != sidecar_release)
        if scope_mismatch or release_mismatch:
            reason = (
                f"Sidecar scope/release mismatch - sidecar scope={sidecar_scope or 'unknown'!r}, "
                f"sidecar release={sidecar_release!r}, requested scope={scope!r}"
                + (f", requested release={args.release!r}" if args.release else "")
                + ". Run assess-feature-readiness with the matching scope first."
            )
            _write_refusal(out, reason)
            print(reason)
            return 1

        # Step 4.0.2 - freshness and coverage, enforced here rather than left
        # to a prompt. These are the two gates whose failure yields a
        # confidently wrong report rather than an obviously broken one.
        age = sidecar_age_days(meta)
        if age is None:
            warnings.append(
                "Readiness sidecar has no parseable 'generated' timestamp - freshness unverified."
            )
        elif age > args.sidecar_max_age_days:
            reason = (
                f"Readiness sidecar is {age:.1f} days old (limit {args.sidecar_max_age_days}). "
                "Re-run assess-feature-readiness before ranking risk."
            )
            _write_refusal(out, reason, {"sidecar_age_days": round(age, 2)})
            print(reason)
            return 1

        coverage_pct = check_coverage_pct(features)
        if coverage_pct < args.check_coverage_pct:
            reason = (
                f"Readiness sidecar carries complete R1-R13 results on only {coverage_pct:.0f}% "
                f"of features (require {args.check_coverage_pct}%). Re-run "
                "assess-feature-readiness with full coverage first."
            )
            _write_refusal(out, reason, {"check_coverage_pct": round(coverage_pct, 1)})
            print(reason)
            return 1

        readiness_meta = dict(meta.get("acquisition") or {})
        if meta.get("calibration_flags"):
            readiness_meta["calibration_flags"] = meta["calibration_flags"]
            readiness_meta["r10_all_unknown"] = any(
                "R10" in str(c) for c in meta.get("calibration_flags") or []
            )
            readiness_meta["data_coverage_needed"] = True
        readiness_meta["sidecar_age_days"] = round(age, 2) if age is not None else None
        readiness_meta["check_coverage_pct"] = round(coverage_pct, 1)
        days = args.days_to_freeze
        if days is None and "days_to_code_freeze" in meta:
            days = meta["days_to_code_freeze"]
    elif args.fixture:
        meta, features = load_features_from_fixture(Path(args.fixture))
        release = args.release or meta.get("release") or "openshift-5.1"
        scope = args.scope or meta.get("scope") or "release"
        days = args.days_to_freeze
        if days is None:
            days = meta.get("days_to_code_freeze")
        readiness_meta = {}
        if team:
            scope = "team"
            tf = team.lower()
            features = [
                f for f in features if any(str(c).lower() == tf for c in (f.get("components") or []))
            ]
    else:
        print("Provide --readiness or --fixture", file=sys.stderr)
        return 2

    if not features:
        print(
            f"Empty feature set after load (release={args.release or meta.get('release')}, "
            f"team={team}). STOP.",
            file=sys.stderr,
        )
        return 1

    days, freeze_note = resolve_days_to_freeze(args, release, sidecar_days=days)
    if freeze_note:
        warnings.append(freeze_note)

    contract_problems = validate_features(features)
    blocking = [p for p in contract_problems if p["kind"] != "missing_remote_links_provenance"]
    if blocking and args.strict_contract:
        reason = (
            f"Readiness contract violations ({len(blocking)}) and --strict-contract is set: "
            + "; ".join(
                f"{p['key']} {p.get('check', '')} {p['kind']} {p.get('detail', '')}".strip()
                for p in blocking[:5]
            )
        )
        _write_refusal(out, reason, {"contract_problems": contract_problems})
        print(reason)
        return 1

    reach = factor_reachability(features, days, qa_field)
    floor = args.min_reachable_max
    if floor is None:
        floor = MIN_REACHABLE_MAX_BY_SCOPE.get(scope, 40)
    if reach["reachable_max"] < floor:
        names = ", ".join(english_factor(f) for f in reach["factors_unreachable"])
        reason = (
            f"Insufficient input to rank risk - only {reach['factors_evaluable']} of "
            f"{FACTOR_COUNT} factors are evaluable (unreachable: {names}); "
            f"reachable_max={reach['reachable_max']} is below the {scope}-scope floor of {floor}. "
            "Run assess-feature-readiness with full R1-R13 coverage first."
        )
        _write_refusal(out, reason, {"coverage": reach})
        print(reason)
        return 1

    report = build_report(
        release=release,
        scope=scope,
        team=team,
        features_in=features,
        days_to_code_freeze=days,
        readiness_meta=readiness_meta,
        known_accounts=known_accounts,
        qa_contact_field=qa_field,
        contract_problems=contract_problems,
        warnings=warnings,
    )

    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    id_part = team or release
    if scope == "feature" and features:
        id_part = features[0].get("key") or id_part
    safe_id = _safe_filename_id(id_part)
    base = f"risk-report-{scope}-{safe_id}-{stamp}"
    md = render_markdown(report)
    payload = json.dumps(report, indent=2) + "\n"
    (out / f"{base}.md").write_text(md)
    (out / f"{base}.json").write_text(payload)

    latest = _latest_dir(out)
    latest.mkdir(parents=True, exist_ok=True)
    (latest / f"risk-report-{scope}-{safe_id}-latest.json").write_text(payload)
    (latest / f"risk-report-{scope}-{safe_id}-latest.md").write_text(md)
    print(f"Wrote {out / (base + '.md')} ({report['summary']})")
    return 0


# --------------------------------------------------------------------------
# Selftest
# --------------------------------------------------------------------------


def _require(condition: Any, message: Any = "selftest assertion failed") -> None:
    """Assertion that survives `python3 -O`.

    Bare `assert` is erased under optimisation, which would silently turn the
    whole selftest into a no-op - exactly the sort of quiet safety-net loss
    this script exists to prevent elsewhere.
    """
    if not condition:
        raise AssertionError(str(message))


def _full_checks(**overrides: Any) -> dict[str, Any]:
    base = {
        "R1": {"status": "linked", "plan_url": "x"},
        "R2": {"status": "filled", "unfilled_count": 0},
        "R3": {"status": "has_numbers", "estimated_tests": 9, "automation_pct_valid": True},
        "R5": {"status": "all_done", "blocked": 0, "completion_definitive": True},
        "R6": {"status": "assigned", "qa_contact": "someone"},
        "R8": {"status": "found", "quality_work_items_count": 3},
        "R9": {"status": "met", "dor_checks": {}},
        "R10": {"status": "visible", "ci_jobs": ["j"]},
        "R11": {"status": "evidence", "pr_count": 4},
        "R12": {"status": "exists", "doc_links": ["u"]},
        "R13": {"status": "na", "rp_missing": []},
    }
    base.update(overrides)
    return base


def _feature(key: str, **kwargs: Any) -> dict[str, Any]:
    feature = {
        "key": key,
        "priority": kwargs.pop("priority", "Major"),
        "status": kwargs.pop("status", "In Progress"),
        "remote_links_status": kwargs.pop("remote_links_status", "ok"),
    }
    feature.update(kwargs)
    return feature


def cmd_selftest() -> int:
    # ---- F2 mechanical matching -------------------------------------------
    ok, ev = has_customer_names(
        "\nh3. *Customer Considerations*\nRequested by Globex for CUST-42 rollout.\n"
    )
    _require(ok and ev, f"F2 should match CUST code: {(ok, ev)}")
    ok2, _ = has_customer_names(
        "h3. *Customer Considerations*\nMigration guide required for customers using SNO.\n"
    )
    _require(not ok2, "generic customer prose must not match")
    ok3, _ = has_customer_names(
        "h3. *Customer Considerations*\nThese were requested by operations to simplify upgrades.\n"
    )
    _require(not ok3, "lowercase requester token must not match")
    ok4, ev4 = has_customer_names("### Customer Considerations\n- CUST-42 rollout pending\n")
    _require(ok4 and ev4 == "CUST-42", f"markdown heading form: {(ok4, ev4)}")
    ok5, ev5 = has_customer_names(
        "h3. *Customer Considerations*\nDelay noted.\nCUST-99 referenced above.\n"
    )
    _require(ok5 and ev5 == "CUST-99", f"plain lines must not end the section: {(ok5, ev5)}")
    ok6, _ = has_customer_names("h3. *Customer Considerations*\nAccount: Contoso needs this.\n")
    _require(ok6, "'Account:' label has no trailing word boundary")

    # ---- derived constants -------------------------------------------------
    _require(MAX_WEIGHT == {f: _max_weight(m) for f, m in FACTORS.items()}, "MAX_WEIGHT derived")
    _require(MODEL_MAX == sum(MAX_WEIGHT.values()), "MODEL_MAX derived from FACTORS")
    _require(MODEL_CAPPED_MAX == 52, f"capped model ceiling: {MODEL_CAPPED_MAX}")
    _require(SCOREABLE_CAPPED_MAX == 47, f"capped ceiling without F7: {SCOREABLE_CAPPED_MAX}")
    _require(factor_weight("F3", "unfilled") == 5 and factor_weight("F3", "partial") == 3, "F3 variants")

    # ---- band scaling ------------------------------------------------------
    # Full reachability reproduces the model's original cutoffs.
    full = band_thresholds(SCOREABLE_CAPPED_MAX)
    _require(full == {"critical": 17, "high": 12, "medium": 6}, f"full-coverage cutoffs: {full}")
    # A score equal to a displayed cutoff always lands in that band.
    for capped in range(10, MODEL_CAPPED_MAX + 1):
        thresholds = band_thresholds(capped)
        for band, cutoff in thresholds.items():
            got = classify(cutoff, capped)
            _require(
                BAND_ORDER.index(got) >= BAND_ORDER.index(band),
                f"capped={capped} {band}>={cutoff} classified {got}",
            )
    # Band severity stays stable as reachability shrinks. Scaling against the
    # uncapped sum used to swing this from 32.5% to 38.9% of achievable.
    severities = []
    for unreach in (
        {"F7"},
        {"F7", "F2"},
        {"F7", "F2", "F4", "F8"},
        {"F7", "F4", "F8", "F13"},
        {"F7", "F1", "F2", "F8"},
    ):
        capped = capped_max_for(f for f in MAX_WEIGHT if f not in unreach)
        severities.append(band_thresholds(capped)["critical"] / capped)
    spread = max(severities) - min(severities)
    _require(spread < 0.03, f"critical band severity spread {spread:.3f} should stay under 3 points")

    # ---- contract: status aliases and unknown vocabulary -------------------
    aliased = score_feature(
        _feature("OCPSTRAT-9100", priority="Critical", checks={"R1": {"plan_status": "missing"}}),
        days_to_code_freeze=None,
        unreachable=set(PLANNED_FACTORS),
    )
    _require(
        "F1" in {a["id"] for a in aliased["active_factors"]},
        f"documented alias plan_status must score: {aliased['active_factors']}",
    )
    bogus = _feature("OCPSTRAT-9101", priority="Critical", checks={"R1": {"status": "nonsense"}})
    problems = validate_features([bogus])
    _require(
        any(p["kind"] == "unknown_status" and p["check"] == "R1" for p in problems),
        f"unknown status must be reported: {problems}",
    )
    bogus_scored = score_feature(
        bogus, days_to_code_freeze=None, unreachable=set(PLANNED_FACTORS)
    )
    _require(
        "F1" in bogus_scored["factors_uncertain"],
        f"unknown status degrades to uncertain: {bogus_scored['factors_uncertain']}",
    )

    # ---- not_applicable is not evidence ------------------------------------
    na_feature = _feature(
        "OCPSTRAT-9102",
        priority="Critical",
        checks={c: {"status": "not_applicable", "applicability": "no"} for c in CHECK_CODES},
    )
    na_scored = score_feature(
        na_feature, days_to_code_freeze=20, unreachable=set(PLANNED_FACTORS)
    )
    _require(na_scored["usable_checks"] == 0, f"N/A is not usable: {na_scored['usable_checks']}")
    _require(
        na_scored["insufficient_reason"] == "all_checks_not_applicable",
        na_scored["insufficient_reason"],
    )
    na_report = build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=[na_feature],
        days_to_code_freeze=20,
        generated="2026-12-07T00:00:00Z",
    )
    _require(
        na_report["features"][0]["classification"] == "insufficient_data",
        "an all-N/A feature must never be reported as Low Risk",
    )
    # A partially N/A epic still scores its applicable checks.
    epic = _feature(
        "OCPSTRAT-9103",
        priority="Critical",
        checks=_full_checks(
            R2={"status": "not_applicable", "applicability": "no"},
            R1={"status": "missing", "plan_url": None},
        ),
    )
    epic_scored = score_feature(epic, days_to_code_freeze=None, unreachable=set(PLANNED_FACTORS))
    _require("F1" in {a["id"] for a in epic_scored["active_factors"]}, "applicable checks still score")
    _require("F3" in epic_scored["factors_not_applicable"], epic_scored["factors_not_applicable"])
    _require("F3" not in epic_scored["factors_uncertain"], "N/A is not the same as uncertain")

    # ---- feature-level provenance ------------------------------------------
    bad_links = _feature(
        "OCPSTRAT-9104",
        priority="Critical",
        remote_links_status="unavailable",
        checks=_full_checks(
            R1={"status": "missing", "plan_url": None},
            R11={"status": "no_prs", "pr_count": 0},
            R12={"status": "missing", "doc_links": []},
        ),
    )
    links_scored = score_feature(
        bad_links, days_to_code_freeze=5, unreachable=set(PLANNED_FACTORS)
    )
    link_ids = {a["id"] for a in links_scored["active_factors"]}
    _require(not link_ids & {"F1", "F4", "F13", "F14"}, f"link-derived gaps must not score: {link_ids}")
    for fid in ("F1", "F4", "F13", "F14"):
        _require(fid in links_scored["factors_uncertain"], f"{fid} should be uncertain")
    missing_fields = _feature(
        "OCPSTRAT-9105",
        fields_missing=["description", "customfield_12319243"],
        checks=_full_checks(R6={"status": "empty", "qa_contact": None}),
    )
    mf_scored = score_feature(
        missing_fields, days_to_code_freeze=None, unreachable=set(PLANNED_FACTORS)
    )
    _require("F6" not in {a["id"] for a in mf_scored["active_factors"]}, "unreturned QA field")
    _require("F6" in mf_scored["factors_uncertain"], mf_scored["factors_uncertain"])
    _require("F2" in mf_scored["factors_uncertain"], "unreturned description")

    # ---- R9 dor_checks, both shapes ----------------------------------------
    for shape in (
        {"sizing": False, "design_doc": False, "test_plan": True},
        {"sizing": "fail", "design_doc": "fail", "test_plan": "pass"},
    ):
        dor = score_feature(
            _feature("OCPSTRAT-9106", checks={"R9": {"status": "not_met", "dor_checks": shape}}),
            days_to_code_freeze=None,
            unreachable=set(PLANNED_FACTORS),
        )
        action = next(a for a in dor["actions"] if a.startswith("Complete DoR"))
        _require("sizing" in action and "design_doc" in action, f"named sub-checks: {action}")
        _require("test_plan" not in action, f"passing sub-check must not be listed: {action}")

    # ---- R5 truncated traversal --------------------------------------------
    truncated = score_feature(
        _feature(
            "OCPSTRAT-9107",
            checks={
                "R5": {
                    "status": "incomplete_sample",
                    "blocked": 0,
                    "unknown": 4,
                    "total": 9,
                    "completion_definitive": False,
                }
            },
        ),
        days_to_code_freeze=None,
        unreachable=set(PLANNED_FACTORS),
    )
    _require("F9" in truncated["factors_uncertain"], "zero blocked over a partial sample is unknown")
    _require("F9" not in {a["id"] for a in truncated["active_factors"]}, "and must not fire")
    blocked_found = score_feature(
        _feature(
            "OCPSTRAT-9108",
            checks={
                "R5": {"status": "incomplete_sample", "blocked": 2, "completion_definitive": False}
            },
        ),
        days_to_code_freeze=None,
        unreachable=set(PLANNED_FACTORS),
    )
    _require(
        "F9" in {a["id"] for a in blocked_found["active_factors"]},
        "a blocked item found in a partial sample is still blocked",
    )

    # ---- per-feature provenance beats a placeholder status -----------------
    f1_unfetched = score_feature(
        _feature(
            "OCPSTRAT-9003",
            priority="Critical",
            checks={
                "R1": {"status": "missing", "plan_url": None, "provenance": "unfetched"},
                "R2": {"status": "unfilled", "unfilled_count": 5},
                "R6": {"status": "empty", "qa_contact": None},
            },
        ),
        days_to_code_freeze=45,
        unreachable=set(PLANNED_FACTORS),
    )
    f1_ids = {a["id"] for a in f1_unfetched["active_factors"]}
    _require("F1" not in f1_ids and "F1" in f1_unfetched["factors_uncertain"], f1_ids)
    _require("F3" in f1_ids and "F6" in f1_ids, f"fetched negatives still score: {f1_ids}")
    r6_unfetched = score_feature(
        _feature(
            "OCPSTRAT-9002",
            checks={"R6": {"status": "empty", "qa_contact": None, "provenance": "unfetched"}},
        ),
        days_to_code_freeze=None,
        unreachable=set(PLANNED_FACTORS),
    )
    _require("F6" in r6_unfetched["factors_uncertain"], r6_unfetched["factors_uncertain"])

    # ---- F2 reachability follows the confirmed-gap disjunction -------------
    f2_partial = _feature(
        "OCPSTRAT-9005",
        description="h3. *Customer Considerations*\nRequested by Globex for CUST-11.\n",
        checks={"R1": {"status": "missing", "plan_url": None}, "R2": {"status": "unavailable"}},
    )
    f2_sibling = _feature(
        "OCPSTRAT-9006",
        description="h3. *Feature Overview*\nNo customer section.\n",
        checks=_full_checks(),
    )
    alone = build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=[f2_partial],
        days_to_code_freeze=45,
        generated="2026-12-07T00:00:00Z",
    )
    _require("F2" not in alone["coverage"]["factors_unreachable"], alone["coverage"])
    alone_feat = alone["features"][0]
    _require("F2" in {a["id"] for a in alone_feat["active_factors"]}, alone_feat)
    with_sibling = build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=[f2_partial, f2_sibling],
        days_to_code_freeze=45,
        generated="2026-12-07T00:00:00Z",
    )
    paired = next(f for f in with_sibling["features"] if f["key"] == "OCPSTRAT-9005")
    _require(paired["raw_score"] == alone_feat["raw_score"], (paired, alone_feat))

    # ---- insufficient data and saturation ----------------------------------
    feat_unknown = _feature(
        "OCPSTRAT-9001",
        description="h3. *Customer Considerations*\nCUST-7 evidence.\n",
        checks={
            "R1": {"status": "linked", "plan_url": "x"},
            "R2": {"status": "unknown"},
            "R3": {"status": "unavailable"},
            "R11": {"status": "unknown"},
        },
    )
    res = score_feature(feat_unknown, days_to_code_freeze=10, unreachable=set(PLANNED_FACTORS))
    _require("F2" in res["factors_uncertain"], res["factors_uncertain"])
    _require("F4" in res["factors_uncertain"], res["factors_uncertain"])
    _require("F5" in res["factors_uncertain"], res["factors_uncertain"])
    insuff_report = build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=[feat_unknown, _feature("OCPSTRAT-9004", checks={})],
        days_to_code_freeze=10,
        generated="2026-12-07T00:00:00Z",
    )
    by_key = {f["key"]: f for f in insuff_report["features"]}
    _require(by_key["OCPSTRAT-9004"]["classification"] == "insufficient_data", by_key)
    _require(
        by_key["OCPSTRAT-9004"]["insufficient_reason"] == "no_usable_checks",
        by_key["OCPSTRAT-9004"],
    )
    # feat_unknown scores nothing, but F2+F4+F5 were unevaluable - more than
    # enough weight to have reached medium. "Low risk" would mean we looked
    # and found nothing, so it must be reported as insufficient data instead.
    _require(
        by_key["OCPSTRAT-9001"]["classification"] == "insufficient_data",
        by_key["OCPSTRAT-9001"],
    )
    _require(
        by_key["OCPSTRAT-9001"]["insufficient_reason"] == "unexplained_weight",
        by_key["OCPSTRAT-9001"],
    )
    _require(insuff_report["summary"]["insufficient_data"] == 2, insuff_report["summary"])
    _require("Insufficient Data" in render_markdown(insuff_report))
    # One small unknown must NOT void an otherwise clean verdict, or every
    # report collapses into "insufficient data" and says nothing.
    mostly_clean = build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=[
            _feature(
                "OCPSTRAT-9015",
                description="h3. *Feature Overview*\nx\n",
                issuelinks_count=0,
                checks=_full_checks(R5={"status": "incomplete_sample", "blocked": 0}),
            )
        ],
        days_to_code_freeze=45,
        generated="Z",
    )
    only_feature = mostly_clean["features"][0]
    _require(only_feature["factors_uncertain"] == ["F9"], only_feature["factors_uncertain"])
    _require(
        only_feature["classification"] == "low",
        f"a single small unknown must not void a clean verdict: {only_feature['classification']}",
    )

    hot_checks = _full_checks(
        R1={"status": "missing", "plan_url": None},
        R2={"status": "unfilled", "unfilled_count": 5},
        R3={"status": "empty", "estimated_tests": 0, "automation_pct_valid": False},
        R6={"status": "empty", "qa_contact": None},
        R8={"status": "none"},
        R9={"status": "not_met", "dor_checks": {"sizing": False}},
        R10={"status": "not_visible"},
        R11={"status": "no_prs", "pr_count": 0},
        R12={"status": "missing", "doc_links": []},
    )
    hot = [_feature(f"OCPSTRAT-{i}", priority="Critical", checks=dict(hot_checks)) for i in range(10)]
    sat = build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=hot,
        days_to_code_freeze=20,
        generated="Z",
    )
    _require("SATURATION" in render_markdown(sat), "10 critical features must saturate")
    # One unassessed feature must not switch the warning off.
    sat2 = build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=hot + [_feature("OCPSTRAT-99", checks={})],
        days_to_code_freeze=20,
        generated="Z",
    )
    _require(
        "SATURATION" in render_markdown(sat2),
        "an insufficient-data feature must not suppress the saturation warning",
    )

    # ---- weights stay configurable -----------------------------------------
    tune = _feature("OCPSTRAT-9007", priority="Critical", checks={"R1": {"status": "missing"}})
    original = FACTORS["F1"]["weight"]
    try:
        FACTORS["F1"]["weight"] = 12
        tuned = score_feature(tune, days_to_code_freeze=None, unreachable=set(PLANNED_FACTORS))
        _require(tuned["raw_score"] == 12, tuned)
    finally:
        FACTORS["F1"]["weight"] = original
    _require(factor_weight("F1") == 10, "weight restored")

    # ---- F8 -----------------------------------------------------------------
    f8 = score_feature(
        _feature("OCPSTRAT-9008", issue_links=[{"key": f"OCPBUGS-{i}"} for i in range(1, 13)]),
        days_to_code_freeze=None,
        unreachable=set(PLANNED_FACTORS),
    )
    f8_action = next(a for a in f8["actions"] if a.startswith("Review interop surfaces"))
    _require("OCPBUGS-10" in f8_action and "(+2 more)" in f8_action, f8_action)
    _require("OCPBUGS-11" not in f8_action, f8_action)
    # A count key larger than the list must not understate the hidden links.
    f8_mixed = score_feature(
        _feature(
            "OCPSTRAT-9013",
            issuelinks_count=25,
            issue_links=[{"key": f"OCPBUGS-{i}"} for i in range(1, 13)],
        ),
        days_to_code_freeze=None,
        unreachable=set(PLANNED_FACTORS),
    )
    _require(
        "(+15 more)" in next(a for a in f8_mixed["actions"] if a.startswith("Review interop")),
        f8_mixed["actions"],
    )
    f8_count = score_feature(
        _feature("OCPSTRAT-9011", issuelinks_count=14),
        days_to_code_freeze=None,
        unreachable=set(PLANNED_FACTORS),
    )
    _require(any("14 linked issues" in a for a in f8_count["actions"]), f8_count["actions"])

    # ---- absent vs fetched-negative inputs ---------------------------------
    unknown_inputs = score_feature(
        _feature("OCPSTRAT-9009"), days_to_code_freeze=None, unreachable=set(PLANNED_FACTORS)
    )
    _require("F2" in unknown_inputs["factors_uncertain"], unknown_inputs["factors_uncertain"])
    _require("F8" in unknown_inputs["factors_uncertain"], unknown_inputs["factors_uncertain"])
    _require(not unknown_inputs["active_factors"], unknown_inputs["active_factors"])
    known_negative = score_feature(
        _feature(
            "OCPSTRAT-9012",
            description="h3. *Feature Overview*\nNo customer section.\n",
            issuelinks_count=0,
        ),
        days_to_code_freeze=None,
        unreachable=set(PLANNED_FACTORS),
    )
    _require("F2" not in known_negative["factors_uncertain"], known_negative)
    _require("F8" not in known_negative["factors_uncertain"], known_negative)

    # ---- group caps and the real invariant ---------------------------------
    _require(
        apply_group_caps(
            [
                {"id": "F1", "weight": 10},
                {"id": "F2", "weight": 8},
                {"id": "F3", "weight": 5},
                {"id": "F11", "weight": 5},
            ]
        )
        == 14,
        "G1 cap",
    )
    try:
        score_feature(
            {"key": "X", "checks": {}}, days_to_code_freeze=None, unreachable=set(PLANNED_FACTORS)
        )
    except ContractError as exc:  # pragma: no cover - guards against a regression
        raise AssertionError(f"clean feature should not raise: {exc}") from exc

    # ---- report shape -------------------------------------------------------
    single = build_report(
        release="openshift-5.1",
        scope="feature",
        team=None,
        features_in=[feat_unknown],
        days_to_code_freeze=10,
        generated="2026-12-07T00:00:00Z",
    )
    single_md = render_markdown(single)
    _require(single_md.splitlines()[0] == "# Feature Risk - OCPSTRAT-9001", single_md.splitlines()[0])
    _require("## Factor Breakdown" in single_md)
    # Printed denominators must be derived, not literal: retuning a weight has
    # to move them, or the header can go stale against the model it describes.
    def _header_of(report_features: list[dict[str, Any]]) -> str:
        return render_markdown(
            build_report(
                release="openshift-5.1",
                scope="release",
                team=None,
                features_in=report_features,
                days_to_code_freeze=20,
                generated="Z",
            )
        ).splitlines()[3]

    baseline_header = _header_of([_feature("OCPSTRAT-9200", checks=_full_checks())])
    _require(f"/{MODEL_MAX}" in baseline_header, baseline_header)
    original_f12 = FACTORS["F12"]["weight"]
    try:
        FACTORS["F12"]["weight"] = original_f12 + 9
        MAX_WEIGHT["F12"] = _max_weight(FACTORS["F12"])
        retuned_header = _header_of([_feature("OCPSTRAT-9200", checks=_full_checks())])
        _require(
            retuned_header != baseline_header,
            f"retuning a weight must move the printed maxima: {retuned_header}",
        )
    finally:
        FACTORS["F12"]["weight"] = original_f12
        MAX_WEIGHT["F12"] = _max_weight(FACTORS["F12"])

    calm = [
        _feature(
            f"OCPSTRAT-{700 + i}",
            priority="Minor",
            description="h3. *Feature Overview*\nx\n",
            issuelinks_count=0,
            checks=_full_checks(),
        )
        for i in range(3)
    ]
    calm_md = render_markdown(
        build_report(
            release="openshift-5.1",
            scope="release",
            team=None,
            features_in=calm,
            days_to_code_freeze=20,
            generated="Z",
        )
    )
    _require(
        "Immediate Attention Required" not in calm_md,
        "a clean release must not claim immediate attention is required",
    )
    _require("## Top Risks" in calm_md, calm_md[:400])

    # ---- filenames and calendar --------------------------------------------
    _require(_safe_filename_id("Node/Edge") == "Node-Edge")
    _require(_safe_filename_id("a b\\c") == "a-b-c")
    _require(_latest_dir(Path("/tmp/x/runs/20261231-000000")) == Path("/tmp/x"))
    _require(_latest_dir(Path("/tmp/x")) == Path("/tmp/x"))
    # No calendar is committed: freeze dates are supplied per run. An absent
    # date makes F4 unreachable and visible; a stale committed one would fire
    # a 7-point factor and pick the post-freeze wording off a wrong number.
    _require(
        not DEFAULT_CALENDAR_PATH.exists(),
        f"a calendar is committed at {DEFAULT_CALENDAR_PATH}; dates belong to the caller",
    )
    _require(load_calendar().get("code_freeze") == {}, "absent calendar must load as empty")
    no_date = argparse.Namespace(
        days_to_freeze=None, code_freeze=None, calendar=None, today="2026-11-20"
    )
    days, warning = resolve_days_to_freeze(no_date, "openshift-5.1")
    _require(days is None, f"a date was produced from nowhere: {days}")
    _require("--code-freeze" in (warning or ""), warning)
    explicit = argparse.Namespace(
        days_to_freeze=None, code_freeze="2026-12-15", calendar=None, today="2026-12-31"
    )
    past, past_warning = resolve_days_to_freeze(explicit, "openshift-5.1")
    _require(past == -16, f"post-freeze date math: {past}")
    _require("16 day(s) ago" in (past_warning or ""), past_warning)

    # ---- sidecar gates -------------------------------------------------------
    age = sidecar_age_days({"generated": "2026-12-01T00:00:00Z"}, datetime(2026, 12, 11, tzinfo=timezone.utc))
    _require(age is not None and 9.9 < age < 10.1, age)
    _require(check_coverage_pct([_feature("A", checks=_full_checks())]) == 100.0)
    _require(check_coverage_pct([_feature("A", checks={"R1": {"status": "linked"}})]) == 0.0)

    # ---- configurable accounts reach scoring --------------------------------
    custom = score_feature(
        _feature(
            "OCPSTRAT-9014",
            description="h3. *Customer Considerations*\nRaised by Contoso Ltd during GA.\n",
            checks={"R2": {"status": "unfilled", "unfilled_count": 4}},
        ),
        days_to_code_freeze=None,
        unreachable=set(PLANNED_FACTORS),
        known_accounts=("Contoso Ltd",),
    )
    _require(
        "F2" in {a["id"] for a in custom["active_factors"]},
        f"a caller-supplied allowlist must reach F2: {custom['active_factors']}",
    )
    _require(custom["f2_evidence"] == "Contoso Ltd", custom["f2_evidence"])
    _require(resolve_known_accounts("A Corp, B Inc") == ("A Corp", "B Inc"))

    print("selftest ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("selftest")

    fd = sub.add_parser(
        "freeze-days", help="Days until a code freeze, from a date or a team calendar"
    )
    fd.add_argument("--release", required=True)
    fd.add_argument("--code-freeze", default=None, help="ISO code-freeze date for this release")
    fd.add_argument("--calendar", default=None, help="Path to a team-maintained calendar JSON")
    fd.add_argument("--today", default=None, help="ISO date override (testing)")

    cc = sub.add_parser(
        "check-calendar",
        help="Cross-check a team-maintained release calendar against Sippy release data",
    )
    cc.add_argument("--calendar", required=True, help="Path to the calendar JSON to audit")
    cc.add_argument("--offline", action="store_true", help="Skip the Sippy fetch")
    cc.add_argument("--today", default=None, help="ISO date override (testing)")

    va = sub.add_parser("validate", help="Check a readiness sidecar against the contract")
    va.add_argument("--readiness")
    va.add_argument("--fixture")
    va.add_argument("--strict-contract", action="store_true")

    s = sub.add_parser("score")
    s.add_argument("--readiness", help="Path to readiness-report JSON")
    s.add_argument("--fixture", help="Path to hermetic input.yaml/json")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--release", default=None)
    s.add_argument("--scope", choices=["release", "team", "feature"], default=None)
    s.add_argument("--team", default=None, help="Case-insensitive component filter")
    s.add_argument("--days-to-freeze", type=int, default=None)
    s.add_argument(
        "--code-freeze",
        default=None,
        help="ISO code-freeze date for this release (preferred over --days-to-freeze)",
    )
    s.add_argument(
        "--calendar",
        default=None,
        help="Optional team-maintained code-freeze calendar JSON; none is shipped",
    )
    s.add_argument("--today", default=None, help="ISO date override for calendar math")
    s.add_argument(
        "--known-accounts",
        default=None,
        help="F2 allowlist: comma-separated names, or a path to a .json/.txt list",
    )
    s.add_argument("--qa-contact-field", default=DEFAULT_QA_CONTACT_FIELD)
    s.add_argument("--sidecar-max-age-days", type=float, default=DEFAULT_SIDECAR_MAX_AGE_DAYS)
    s.add_argument("--check-coverage-pct", type=float, default=DEFAULT_CHECK_COVERAGE_PCT)
    s.add_argument(
        "--min-reachable-max",
        type=int,
        default=None,
        help="Override the input-sufficiency floor (default: 40 release/team, 25 single feature)",
    )
    s.add_argument("--strict-contract", action="store_true", help="Refuse on contract violations")

    args = p.parse_args(argv)
    if args.cmd == "selftest":
        return cmd_selftest()
    if args.cmd == "freeze-days":
        return cmd_freeze_days(args)
    if args.cmd == "check-calendar":
        return cmd_check_calendar(args)
    if args.cmd == "validate":
        if not (args.readiness or args.fixture):
            print("Provide --readiness or --fixture", file=sys.stderr)
            return 2
        return cmd_validate(args)
    if args.cmd == "score":
        return cmd_score(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
