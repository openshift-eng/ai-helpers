#!/usr/bin/env python3
"""Deterministic helpers for assess-feature-risk scoring (F1–F15).

Invoke after readiness R1–R13 results are available. Do not reimplement F2
customer matching or group caps inline — run this script so rules stay correct.
Refuses to score on insufficient input (reachable_max < 40) and on scope or
release mismatches between the requested run and the readiness sidecar.

Examples:
  python3 score_risk.py selftest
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Factor metadata (weights match references/risk-scoring-model.md)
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


def _max_weight(meta: dict[str, Any]) -> int:
    """Largest weight a factor can contribute (for F3, its full-gap variant)."""
    if meta.get("weight") is not None:
        return int(meta["weight"])
    return max(int(w) for w in (meta.get("weights") or {}).values())


def factor_weight(fid: str, variant: str | None = None) -> int:
    """Configured weight for a factor — the single source scoring reads.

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
# readiness emits: Jira (h3. *…*), Markdown (### …), bold-only (*…* / **…**),
# and plain. The section ends only at a real heading (Jira hN., Markdown #+,
# or a bold label line) — ordinary capitalized text lines inside the section
# do not terminate it.
CUSTOMER_SECTION_RE = re.compile(
    r"(?is)(?:^|\n)[ \t]*(?:h[1-6]\.[ \t]*|#{1,6}[ \t]+)?\**[ \t]*Customer Considerations[ \t]*\**[ \t]*\n"
    r"(.*?)"
    r"(?=\n[ \t]*(?:h[1-6]\.[ \t]*|#{1,6}[ \t]+|\*+[ \t]*[A-Z])|\Z)"
)

PRIORITY_RANK = {"Critical": 0, "Blocker": 0, "Major": 1, "Normal": 2, "Minor": 3, "Trivial": 4}


def english_factor(fid: str) -> str:
    return ENGLISH_NAME.get(fid, fid)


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


def _check(feature: dict[str, Any], code: str) -> dict[str, Any]:
    checks = feature.get("checks") or {}
    raw = checks.get(code)
    return raw if isinstance(raw, dict) else {}


def _status(check: dict[str, Any]) -> str:
    return str(check.get("status") or "").lower()


def _unfetched(check: dict[str, Any], keys: tuple[str, ...] = ("qa_contact_status", "provenance")) -> bool:
    st = _status(check)
    # Provenance markers win regardless of the recorded status: a check marked
    # unfetched/unavailable was never actually fetched, whatever status says.
    # A bare status of "unknown" may be a real outcome (R10) — only provenance
    # turns it into unfetched.
    for k in keys:
        if str(check.get(k) or "").lower() in ("unfetched", "unavailable"):
            return True
    if st in ("unfetched", "unavailable"):
        return True
    return False


def _usable(check: dict[str, Any]) -> bool:
    """A check is usable when it exists and was actually fetched (not unavailable/unfetched)."""
    return bool(check) and not _unfetched(check)


def factor_reachability(features: list[dict[str, Any]], days_to_code_freeze: int | None) -> dict[str, Any]:
    """Determine which factors are evaluable given the feature set + calendar.

    Reachability requires usable inputs, not merely present check keys: a
    check whose status is unfetched/unavailable (or whose provenance says so)
    does not count, and missing or unavailable signals must reduce
    reachable_max.
    """
    unreachable: list[str] = []
    # F7 always planned
    unreachable.append("F7")

    # F2 needs description with Customer Considerations parseable — if no description keys at all, unreachable
    if not any((f.get("description") or "").strip() for f in features):
        unreachable.append("F2")

    # F8 needs issue-link data present (a count key or a link list) on at least one feature
    if not any(
        f.get("issuelinks_count") is not None
        or isinstance(f.get("issue_links"), list)
        or isinstance(f.get("issuelinks"), list)
        for f in features
    ):
        unreachable.append("F8")

    # F4 needs days_to_code_freeze AND a usable R11 (the pr_count source)
    if days_to_code_freeze is None or not any(_usable(_check(f, "R11")) for f in features):
        unreachable.append("F4")

    # Per-factor: reachable only when at least one feature carries a usable check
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
        if not any(_usable(_check(f, rcode)) for f in features):
            unreachable.append(fid)

    # F2's gap condition is a disjunction (see score_feature): a single usable
    # check among R1/R2/R3 can confirm the gap on its own. Requiring all three
    # would drop F2 run-wide — and silently zero a feature whose own fetched
    # R1=missing already confirms the gap — whenever a sibling's checks are
    # unavailable. Per feature, an unconfirmed gap with unknown inputs stays
    # uncertain rather than scoring.
    if "F2" not in unreachable and not any(
        _usable(_check(f, "R1")) or _usable(_check(f, "R2")) or _usable(_check(f, "R3"))
        for f in features
    ):
        unreachable.append("F2")

    reachable = [f for f in MAX_WEIGHT if f not in unreachable]
    reachable_max = sum(MAX_WEIGHT[f] for f in reachable)
    return {
        "factors_unreachable": sorted(set(unreachable), key=lambda x: int(x[1:])),
        "factors_evaluable": len(reachable),
        "reachable_max": reachable_max,
        "model_max": 80,
    }


def apply_group_caps(active: list[dict[str, Any]]) -> int:
    by_group: dict[str, int] = {g: 0 for g in GROUP_CAPS}
    for af in active:
        g = FACTORS[af["id"]]["group"]
        by_group[g] = by_group.get(g, 0) + int(af["weight"])
    return sum(min(by_group[g], GROUP_CAPS[g]) for g in GROUP_CAPS)


def classify(score: float, reachable_max: float) -> str:
    critical = 0.225 * reachable_max
    high = 0.15 * reachable_max
    medium = 0.075 * reachable_max
    if score >= critical:
        return "critical"
    if score >= high:
        return "high"
    if score >= medium:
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
    """True when the PR count is known: a fetched R11 with a count, or a no_prs status."""
    r11 = _check(feature, "R11")
    if not r11 or _unfetched(r11):
        return False
    if r11.get("pr_count") is not None:
        return True
    return _status(r11) == "no_prs"


def _blocked_count(feature: dict[str, Any]) -> int:
    r5 = _check(feature, "R5")
    if "blocked" in r5 and r5["blocked"] is not None:
        return int(r5["blocked"])
    if "blocked_count" in r5 and r5["blocked_count"] is not None:
        return int(r5["blocked_count"])
    return 0


def score_feature(
    feature: dict[str, Any],
    *,
    days_to_code_freeze: int | None,
    unreachable: set[str],
    known_accounts: tuple[str, ...] = KNOWN_ACCOUNTS_DEFAULT,
) -> dict[str, Any]:
    active: list[dict[str, Any]] = []
    uncertain: list[str] = []
    actions: list[str] = []
    f2_evidence = None
    post_freeze = False
    key = feature.get("key") or "OCPSTRAT-????"

    def add(fid: str, action: str, *, variant: str | None = None) -> None:
        """Record an active factor at its configured weight (never a literal)."""
        active.append(
            {"id": fid, "name": english_factor(fid), "weight": factor_weight(fid, variant)}
        )
        actions.append(action)

    def skip_uncertain(fid: str) -> None:
        if fid not in uncertain:
            uncertain.append(fid)

    r1, r2, r3 = _check(feature, "R1"), _check(feature, "R2"), _check(feature, "R3")
    r5, r6, r8 = _check(feature, "R5"), _check(feature, "R6"), _check(feature, "R8")
    r9, r10, r11 = _check(feature, "R9"), _check(feature, "R10"), _check(feature, "R11")
    r12, r13 = _check(feature, "R12"), _check(feature, "R13")

    priority = str(feature.get("priority") or "")
    status = str(feature.get("status") or "")

    # F1 - an unfetched/unavailable R1 is uncertain for this feature, never a hit
    if "F1" not in unreachable:
        if not _usable(r1):
            skip_uncertain("F1")
        elif _status(r1) == "missing" and priority in ("Critical", "Blocker"):
            add("F1", f"Run /openshift-developer:generate-test-plan {key}")

    # F2 — mechanical match plus a CONFIRMED gap; unknown inputs → uncertain, not a hit
    if "F2" not in unreachable:
        matched, evidence = has_customer_names(feature.get("description"), known_accounts)
        if not (feature.get("description") or "").strip():
            # No description was fetched for this feature, so customer evidence
            # is unknown — not "no customer". Readiness reports the same case as
            # unknown; record uncertainty instead of a silent zero.
            skip_uncertain("F2")
        elif matched:
            confirmed_gap = (
                (_usable(r1) and _status(r1) == "missing")
                or (_usable(r2) and _status(r2) in ("unfilled", "partial"))
                or (
                    _usable(r3)
                    and (_status(r3) == "empty" or r3.get("automation_pct_valid") is False)
                )
            )
            gap_inputs_unknown = (
                (not r1)
                or _unfetched(r1)
                or (not r2)
                or _unfetched(r2)
                or (not r3)
                or _unfetched(r3)
            )
            if confirmed_gap:
                f2_evidence = evidence
                add("F2", "Review customer impact; prioritize template completion")
            elif gap_inputs_unknown:
                skip_uncertain("F2")

    # F3 - an unfetched/unavailable R2 is uncertain, never a hit
    if "F3" not in unreachable:
        if not _usable(r2):
            skip_uncertain("F3")
        elif _status(r2) == "unfilled":
            add("F3", "Fill Requirements, Deployment, Use Cases sections in Jira", variant="unfilled")
        elif _status(r2) == "partial":
            add("F3", "Complete remaining template sections", variant="partial")

    # F4 — requires a known PR count; unknown PR data → uncertain, never a hit
    if "F4" not in unreachable:
        if days_to_code_freeze is None:
            skip_uncertain("F4")
        elif not _pr_count_known(feature):
            skip_uncertain("F4")
        elif _pr_count(feature) == 0 and days_to_code_freeze < 30:
            post_freeze = days_to_code_freeze < 0
            msg = (
                "Past code freeze with no implementation — escalate for exception or deferral"
                if post_freeze
                else "Escalate: feature promised but no implementation delivered"
            )
            add("F4", msg)

    # F5 — consume readiness boolean; never re-parse automation_pct text here.
    # Unknown/unfetchable counts are uncertain, not confirmed zero.
    if "F5" not in unreachable:
        if not _usable(r3):
            skip_uncertain("F5")
        else:
            automation_invalid = r3.get("automation_pct_valid") is False
            est = r3.get("estimated_tests")
            est_n: int | None = None
            if est is not None:
                try:
                    est_n = int(est)
                except (TypeError, ValueError):
                    est_n = None
            confirmed_zero = est_n == 0 or _status(r3) == "empty"
            if automation_invalid or confirmed_zero:
                add("F5", "Update Quality Status table with current test counts")
            elif est_n is None:
                skip_uncertain("F5")

    # F6 — only a fetched-and-empty QA contact fires; unavailable/unfetched
    # provenance or an unknown status is uncertain, never a hit
    if "F6" not in unreachable:
        if not _usable(r6) or _status(r6) == "unknown":
            skip_uncertain("F6")
        elif _status(r6) == "empty" or str(r6.get("qa_contact_status") or "").lower() == "empty":
            add("F6", "Assign a QA contact to this feature")

    # F7 skipped always

    # F8 — a feature carrying no issue-link data at all is uncertain, not a
    # confirmed zero; when it fires, name the issues to review.
    if "F8" not in unreachable:
        if not _issuelinks_known(feature):
            skip_uncertain("F8")
        else:
            n = _issuelinks_count(feature)
            if n > 10:
                keys = _issuelinks_keys(feature)
                if keys:
                    shown = ", ".join(keys[:10])
                    extra = n - min(len(keys), 10)
                    detail = shown + (f" (+{extra} more)" if extra > 0 else "")
                else:
                    # Count-only input: no keys to name.
                    detail = f"{n} linked issues"
                add("F8", f"Review interop surfaces: {detail}")

    # F9 - an unfetched/unavailable R5 is uncertain, never a hit
    if "F9" not in unreachable:
        if not _usable(r5):
            skip_uncertain("F9")
        elif _blocked_count(feature) > 0:
            add("F9", "Review blocked items; unblock or rescope")

    # F10 - an unfetched/unavailable R8 is uncertain, never a hit
    if "F10" not in unreachable:
        if not _usable(r8):
            skip_uncertain("F10")
        elif _status(r8) == "none":
            add("F10", "Create QE stories/tasks for test writing and CI integration")

    # F11 - an unfetched/unavailable R9 is uncertain, never a hit
    if "F11" not in unreachable:
        if not _usable(r9):
            skip_uncertain("F11")
        elif _status(r9) == "not_met":
            missing = []
            dor = r9.get("dor_checks") or {}
            if isinstance(dor, dict):
                missing = [k for k, v in dor.items() if str(v).lower() in ("fail", "failed", "missing")]
            detail = ", ".join(missing) if missing else "incomplete DoR criteria"
            add("F11", f"Complete DoR: {detail}")

    # F12 — only not_visible (unknown does not fire); unfetched R10 is uncertain
    if "F12" not in unreachable:
        if not _usable(r10):
            skip_uncertain("F12")
        elif _status(r10) == "not_visible":
            add("F12", "Add test suite to CI job configuration")

    # F13 - an unfetched/unavailable R11 is uncertain, never a hit
    if "F13" not in unreachable:
        if not _usable(r11):
            skip_uncertain("F13")
        elif _status(r11) == "no_prs":
            add("F13", "Link PRs to feature; ensure CI passes")

    # F14 - an unfetched/unavailable R12 is uncertain, never a hit
    if "F14" not in unreachable:
        if not _usable(r12):
            skip_uncertain("F14")
        elif _status(r12) == "missing":
            add("F14", "Create documentation; link OSDOCS issue")

    # F15 - an unfetched/unavailable R13 is uncertain, never a hit
    if "F15" not in unreachable:
        if not _usable(r13):
            skip_uncertain("F15")
        elif status == "Release Pending" and _status(r13) == "not_eligible":
            missing = r13.get("rp_missing") or r13.get("missing") or []
            detail = ", ".join(missing) if isinstance(missing, list) and missing else "eligibility gaps"
            add("F15", f"Feature at RP but missing: {detail}. Move back or complete work")

    raw_score = sum(a["weight"] for a in active)
    risk_score = apply_group_caps(active)
    assert raw_score == sum(a["weight"] for a in active)

    comps = feature.get("components") or []
    if isinstance(comps, str):
        comps = [comps]
    team = comps[0] if comps else "Unassigned"

    # How many check-consuming inputs were actually fetched (present, not
    # unfetched/unavailable). Zero usable checks means the feature is
    # materially incomplete: reported as insufficient data, never "low".
    usable_checks = sum(
        1
        for code in ("R1", "R2", "R3", "R5", "R6", "R8", "R9", "R10", "R11", "R12", "R13")
        if _usable(_check(feature, code))
    )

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
        "factors_uncertain": uncertain,
        "actions": actions,
        "f2_evidence": f2_evidence,
        "post_freeze": post_freeze if any(a["id"] == "F4" for a in active) else None,
        "usable_checks": usable_checks,
    }


def _numeric_id(key: str) -> int:
    m = re.search(r"(\d+)$", key or "")
    return int(m.group(1)) if m else 10**9


def _safe_filename_id(value: Any) -> str:
    """Encode a report identifier (team / release / key) as one safe path component."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(value)).strip("-") or "unknown"


def sort_features(scored: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        scored,
        key=lambda f: (
            -int(f.get("risk_score") or 0),
            PRIORITY_RANK.get(str(f.get("priority") or ""), 9),
            _numeric_id(str(f.get("key") or "")),
        ),
    )


def load_features_from_readiness(path: Path, team_filter: str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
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

    # Readiness groups multi-component features under each team — dedupe by key.
    deduped: dict[str, dict[str, Any]] = {}
    for f in features:
        key = str(f.get("key") or "")
        if not key:
            continue
        if key not in deduped:
            deduped[key] = f
            continue
        # Merge component lists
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
            f
            for f in features
            if any(str(c).lower() == tf for c in (f.get("components") or []))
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


def build_report(
    *,
    release: str,
    scope: str,
    team: str | None,
    features_in: list[dict[str, Any]],
    days_to_code_freeze: int | None,
    generated: str | None = None,
    readiness_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reach = factor_reachability(features_in, days_to_code_freeze)
    unreachable = set(reach["factors_unreachable"])
    reachable_max = reach["reachable_max"]

    scored = [
        score_feature(f, days_to_code_freeze=days_to_code_freeze, unreachable=unreachable)
        for f in features_in
    ]
    for s in scored:
        # A feature with no usable readiness checks is materially incomplete:
        # reported as insufficient data - never "low risk" - and excluded from
        # the four band counts.
        if s.get("usable_checks", 0) == 0:
            s["classification"] = "insufficient_data"
        else:
            s["classification"] = classify(s["risk_score"], reachable_max)
    scored = sort_features(scored)

    summary = {
        "critical_risk": sum(1 for s in scored if s["classification"] == "critical"),
        "high_risk": sum(1 for s in scored if s["classification"] == "high"),
        "medium_risk": sum(1 for s in scored if s["classification"] == "medium"),
        "low_risk": sum(1 for s in scored if s["classification"] == "low"),
        "insufficient_data": sum(1 for s in scored if s["classification"] == "insufficient_data"),
        "total": len(scored),
    }

    # Collect uncertain factors that appear widely
    uncertain_counts: dict[str, int] = {}
    for s in scored:
        for u in s.get("factors_uncertain") or []:
            uncertain_counts[u] = uncertain_counts.get(u, 0) + 1
    saturated_uncertain = [
        fid for fid, n in uncertain_counts.items() if scored and n == len(scored)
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
        "coverage": {
            "features_scored": len(scored),
            "features_in_release": len(features_in),
            "factors_evaluable": reach["factors_evaluable"],
            "factors_unreachable": reach["factors_unreachable"],
            "factors_uncertain_saturated": saturated_uncertain,
            "reachable_max": reachable_max,
            "model_max": 80,
            "thresholds": {
                "critical": math.ceil(0.225 * reachable_max),
                "high": math.ceil(0.15 * reachable_max),
                "medium": math.ceil(0.075 * reachable_max),
            },
        },
        "summary": summary,
        "features": scored,
        "readiness_meta": readiness_meta or {},
        "refused": False,
    }


def render_markdown(report: dict[str, Any]) -> str:
    cov = report["coverage"]
    summary = report["summary"]
    feats = report["features"]
    title = report.get("title_scope") or report.get("release") or "feature"
    is_single = report.get("scope") == "feature" and len(feats) == 1
    lines: list[str] = []
    if is_single:
        lines.append(f"# Feature Risk — {feats[0].get('key') or title}")
    else:
        lines.append(f"# Feature Risk Report — {title}")
    lines.append(f"Generated: {report.get('generated', '')}")
    unreachable_names = ", ".join(english_factor(fid) for fid in cov["factors_unreachable"]) or "none"
    lines.append(
        f"Coverage: Scored {cov['features_scored']} of {cov.get('features_in_release', cov['features_scored'])} features. "
        f"Factors evaluable: {cov['factors_evaluable']}/15 "
        f"(unreachable: {unreachable_names})."
    )
    thr = cov["thresholds"]
    lines.append(
        f"reachable_max: {cov['reachable_max']}/80. Thresholds (scaled, minimum score per band): "
        f"critical≥{thr['critical']} high≥{thr['high']} medium≥{thr['medium']}"
    )
    lines.append("")

    # Calibration / saturation
    calib: list[str] = []
    if summary["total"] >= 10 and summary["critical_risk"] + summary["high_risk"] == summary["total"]:
        calib.append(
            "⚠️ SATURATION: every feature is Critical/High. Likely truncated factor reachability "
            "and/or widespread readiness gaps — treat as triage queue, not proof of org-wide emergency."
        )
    for fid in cov.get("factors_uncertain_saturated") or []:
        calib.append(
            f"⚠️ CALIBRATION: {english_factor(fid)} ({fid}) was uncertain for 100% of {summary['total']} features "
            f"(upstream readiness data unfetched/unavailable). Excluded from scores — not a confirmed hit."
        )
    if calib:
        lines.append("## Calibration")
        lines.extend(calib)
        lines.append("")

    # Data coverage — only when something incomplete
    meta = report.get("readiness_meta") or {}
    uncertain = cov.get("factors_uncertain_saturated") or []
    # Aggregate per-feature uncertainty so partial gaps (some features
    # affected, others fine) also surface here, not just 100% saturation.
    uncertain_by_factor: dict[str, list[str]] = {}
    for f in feats:
        for u in f.get("factors_uncertain") or []:
            uncertain_by_factor.setdefault(u, []).append(str(f.get("key")))
    insuff = summary.get("insufficient_data") or 0
    if (
        uncertain_by_factor
        or insuff
        or meta.get("qa_contact_field_fetched_any") is False
        or meta.get("data_coverage_needed")
    ):
        unreachable_list = cov.get("factors_unreachable") or []
        lines.append("## Data coverage")
        lines.append("| Item | Value |")
        lines.append("|---|---|")
        if insuff:
            lines.append(
                f"| Features with insufficient data | {insuff} - no usable readiness checks; "
                "reported as insufficient data, excluded from the Low Risk count |"
            )
        qa = meta.get("qa_contact_field_fetched_any")
        if qa is False:
            lines.append("| QA contact evaluable | no → No QA contact factor excluded (uncertain), not confirmed missing |")
        if "F6" in uncertain:
            lines.append("| No QA contact (F6) | uncertain for all features |")
        if "F12" in uncertain or meta.get("r10_all_unknown"):
            lines.append("| Tests visible in CI | unknown upstream → Tests not in CI factor does not fire |")
        if "F2" in unreachable_list:
            lines.append("| Customer-linked gaps (F2) | unreachable (no descriptions in input) |")
        if "F7" in unreachable_list:
            lines.append("| High plan drift (F7) | planned — analyze-plan-drift not available |")
        total = len(feats)
        for fid in sorted(uncertain_by_factor, key=lambda x: int(x[1:]) if x[1:].isdigit() else 99):
            keys = uncertain_by_factor[fid]
            if len(keys) == total:
                continue  # all-features cases are covered by the rows above
            shown = ", ".join(keys[:5]) + ("…" if len(keys) > 5 else "")
            lines.append(
                f"| {english_factor(fid)} ({fid}) | uncertain for {len(keys)} of {total} features "
                f"({shown}) — excluded from score, not a confirmed hit |"
            )
        lines.append("")

    lines.append("## Risk Summary")
    lines.append("| Classification | Count |")
    lines.append("|---|---|")
    lines.append(f"| 🔴 Critical Risk | {summary['critical_risk']} |")
    lines.append(f"| 🟠 High Risk | {summary['high_risk']} |")
    lines.append(f"| 🟡 Medium Risk | {summary['medium_risk']} |")
    lines.append(f"| 🟢 Low Risk | {summary['low_risk']} |")
    if summary.get("insufficient_data"):
        lines.append(f"| ⚪ Insufficient Data | {summary['insufficient_data']} |")
    lines.append("")

    if is_single:
        # Single-feature mode: full breakdown — every active factor with its
        # weight and action, plus uncertain factors and customer evidence.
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
            lines.append("| — | 0 | No active risk factors |")
        uncertain_f = f.get("factors_uncertain") or []
        if uncertain_f:
            lines.append("")
            lines.append(
                "Excluded as uncertain (upstream data unfetched/unavailable — not scored): "
                + ", ".join(english_factor(u) for u in uncertain_f)
            )
        if f.get("f2_evidence"):
            lines.append("")
            lines.append(f"Customer evidence: **{f['f2_evidence']}**")
        if f.get("post_freeze"):
            lines.append("")
            lines.append("⚠️ Past code freeze with no implementation — escalate for exception or deferral.")
        return "\n".join(lines)

    lines.append("## Top 5 — Immediate Attention Required")
    for i, f in enumerate(feats[:5], 1):
        names = ", ".join(a["name"] for a in (f.get("active_factors") or [])[:4])
        action = (f.get("actions") or ["Review active factors"])[0]
        lines.append(
            f"{i}. **{f['key']}** — {str(f.get('name') or '')[:42]} · {f.get('priority')} · "
            f"score **{f['risk_score']}** ({f['classification']})"
        )
        lines.append(f"   Factors: {names}" + ("…" if len(f.get('active_factors') or []) > 4 else ""))
        lines.append(f"   → {action}")
    if not feats:
        lines.append("_(none)_")
    lines.append("")

    lines.append("## Full Ranked Table")
    lines.append("| Rank | Feature | Team | Raw | Score | Class | Priority | Top Factors |")
    lines.append("|---|---|---|---|---|---|---|---|")
    badge = {
        "critical": "🔴 critical",
        "high": "🟠 high",
        "medium": "🟡 medium",
        "low": "🟢 low",
        "insufficient_data": "⚪ insufficient data",
    }
    for i, f in enumerate(feats, 1):
        factors = f.get("active_factors") or []
        top = ", ".join(a["name"] for a in factors[:4]) or "—"
        if len(factors) > 4:
            top += "…"
        lines.append(
            f"| {i} | {f['key']} | {f.get('team') or 'Unassigned'} | {f['raw_score']} | "
            f"{f['risk_score']} | {badge.get(f['classification'], f['classification'])} | "
            f"{f.get('priority') or ''} | {top} |"
        )
    lines.append("")
    return "\n".join(lines)


def cmd_selftest() -> int:
    desc = """
h3. *Customer Considerations*
Requested by Globex for CUST-42 rollout.
"""
    ok, ev = has_customer_names(desc)
    assert ok and ev, (ok, ev)
    ok2, _ = has_customer_names("h3. *Customer Considerations*\nMigration guide required for customers using SNO.\n")
    assert not ok2
    # trigger phrase is case-insensitive; the requester token must stay capitalized
    ok3, _ = has_customer_names(
        "h3. *Customer Considerations*\nThese were requested by operations to simplify upgrades.\n"
    )
    assert not ok3, ok3
    # Markdown headings (readiness ADF normalizer form) open the section
    ok4, ev4 = has_customer_names("### Customer Considerations\n- CUST-42 rollout pending\n")
    assert ok4 and ev4 == "CUST-42", (ok4, ev4)
    # plain capitalized lines inside the section do not terminate it
    ok5, ev5 = has_customer_names(
        "h3. *Customer Considerations*\nDelay noted.\nCUST-99 referenced above.\n"
    )
    assert ok5 and ev5 == "CUST-99", (ok5, ev5)
    # unknown inputs → uncertain factors, never scored as risk
    feat_unknown = {
        "key": "OCPSTRAT-9001",
        "priority": "Major",
        "status": "In Progress",
        "description": "h3. *Customer Considerations*\nCUST-7 evidence.\n",
        "checks": {
            "R1": {"status": "linked", "plan_url": "x"},
            "R2": {"status": "unknown"},
            "R3": {"status": "unavailable"},
            "R11": {"status": "unknown"},
        },
    }
    res = score_feature(feat_unknown, days_to_code_freeze=10, unreachable={"F7"})
    ids = {a["id"] for a in res["active_factors"]}
    assert "F2" not in ids and "F2" in res["factors_uncertain"], (ids, res["factors_uncertain"])
    assert "F4" in res["factors_uncertain"], res["factors_uncertain"]
    assert "F5" in res["factors_uncertain"], res["factors_uncertain"]
    # "Account: <Name>" — no word boundary after the colon label
    ok6, _ = has_customer_names("h3. *Customer Considerations*\nAccount: Contoso needs this.\n")
    assert ok6, ok6
    # R6 provenance marks the check unfetched even when status says empty
    r6_unfetched = score_feature(
        {
            "key": "OCPSTRAT-9002",
            "priority": "Major",
            "status": "In Progress",
            "checks": {"R6": {"status": "empty", "qa_contact": None, "provenance": "unfetched"}},
        },
        days_to_code_freeze=None,
        unreachable={"F7"},
    )
    assert "F6" in r6_unfetched["factors_uncertain"], r6_unfetched["factors_uncertain"]
    assert all(a["id"] != "F6" for a in r6_unfetched["active_factors"])
    # Per-feature provenance: an unfetched R1 carrying a placeholder status of
    # "missing" must not fire F1 on a Critical feature, even when sibling
    # features keep F1 reachable run-wide; fetched negative results (R2
    # unfilled, R6 fetched-empty) stay eligible to score.
    f1_unfetched = score_feature(
        {
            "key": "OCPSTRAT-9003",
            "priority": "Critical",
            "status": "In Progress",
            "checks": {
                "R1": {"status": "missing", "plan_url": None, "provenance": "unfetched"},
                "R2": {"status": "unfilled", "unfilled_count": 5},
                "R6": {"status": "empty", "qa_contact": None},
            },
        },
        days_to_code_freeze=45,
        unreachable={"F7"},
    )
    f1_ids = {a["id"] for a in f1_unfetched["active_factors"]}
    assert "F1" not in f1_ids, f1_ids
    assert "F1" in f1_unfetched["factors_uncertain"], f1_unfetched["factors_uncertain"]
    assert "F3" in f1_ids and "F6" in f1_ids, f1_ids
    # F2 reachability follows the confirmed-gap disjunction: one usable check
    # that already establishes the gap keeps F2 evaluable, and a feature's own
    # score must not depend on whether a fully fetched sibling is present.
    f2_partial = {
        "key": "OCPSTRAT-9005",
        "priority": "Major",
        "status": "In Progress",
        "description": "h3. *Customer Considerations*\nRequested by Globex for CUST-11.\n",
        "checks": {
            "R1": {"status": "missing", "plan_url": None},
            "R2": {"status": "unavailable"},
        },
    }
    f2_sibling = {
        "key": "OCPSTRAT-9006",
        "priority": "Major",
        "status": "In Progress",
        "description": "h3. *Feature Overview*\nNo customer section.\n",
        "checks": {
            "R1": {"status": "linked", "plan_url": "x"},
            "R2": {"status": "filled", "unfilled_count": 0},
            "R3": {
                "status": "has_numbers",
                "estimated_tests": 9,
                "automation_pct": "80%",
                "automation_pct_valid": True,
            },
        },
    }
    alone = build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=[f2_partial],
        days_to_code_freeze=45,
        generated="2026-12-07T00:00:00Z",
    )
    assert "F2" not in alone["coverage"]["factors_unreachable"], alone["coverage"]
    alone_feat = alone["features"][0]
    assert "F2" in {a["id"] for a in alone_feat["active_factors"]}, alone_feat
    with_sibling = build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=[f2_partial, f2_sibling],
        days_to_code_freeze=45,
        generated="2026-12-07T00:00:00Z",
    )
    paired = next(f for f in with_sibling["features"] if f["key"] == "OCPSTRAT-9005")
    assert paired["raw_score"] == alone_feat["raw_score"], (paired, alone_feat)
    assert {a["id"] for a in paired["active_factors"]} == {
        a["id"] for a in alone_feat["active_factors"]
    }, (paired, alone_feat)
    # A feature with zero usable checks is insufficient data - never "low" -
    # and is excluded from the four band counts.
    insuff_report = build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=[
            feat_unknown,
            {"key": "OCPSTRAT-9004", "priority": "Major", "status": "In Progress", "checks": {}},
        ],
        days_to_code_freeze=10,
        generated="2026-12-07T00:00:00Z",
    )
    insuff_by_key = {f["key"]: f for f in insuff_report["features"]}
    assert insuff_by_key["OCPSTRAT-9004"]["usable_checks"] == 0
    assert insuff_by_key["OCPSTRAT-9004"]["classification"] == "insufficient_data"
    assert insuff_report["summary"]["insufficient_data"] == 1, insuff_report["summary"]
    insuff_md = render_markdown(insuff_report)
    assert "Insufficient Data" in insuff_md, insuff_md[:400]
    # Scoring reads the configured weights: retuning FACTORS must change what a
    # factor contributes, and a factor's reachability budget follows its weight.
    assert MAX_WEIGHT == {fid: _max_weight(meta) for fid, meta in FACTORS.items()}
    assert factor_weight("F3", "unfilled") == 5 and factor_weight("F3", "partial") == 3
    tune_feature = {
        "key": "OCPSTRAT-9007",
        "priority": "Critical",
        "status": "In Progress",
        "checks": {"R1": {"status": "missing", "plan_url": None}},
    }
    original_f1 = FACTORS["F1"]["weight"]
    try:
        FACTORS["F1"]["weight"] = 12
        tuned = score_feature(tune_feature, days_to_code_freeze=None, unreachable={"F7"})
        tuned_f1 = next(a["weight"] for a in tuned["active_factors"] if a["id"] == "F1")
        assert tuned_f1 == 12, tuned["active_factors"]
        assert tuned["raw_score"] == 12, tuned
    finally:
        FACTORS["F1"]["weight"] = original_f1
    assert factor_weight("F1") == 10
    # F3 keeps distinct full/partial weights, both read from the configuration
    f3_partial = score_feature(
        {
            "key": "OCPSTRAT-9010",
            "priority": "Major",
            "status": "In Progress",
            "checks": {"R2": {"status": "partial", "unfilled_count": 2}},
        },
        days_to_code_freeze=None,
        unreachable={"F7"},
    )
    assert next(a["weight"] for a in f3_partial["active_factors"] if a["id"] == "F3") == 3
    # F8 names the issues to review; a count-only input keeps the count
    f8_keys = score_feature(
        {
            "key": "OCPSTRAT-9008",
            "priority": "Major",
            "status": "In Progress",
            "issue_links": [{"key": f"OCPBUGS-{i}"} for i in range(1, 13)],
        },
        days_to_code_freeze=None,
        unreachable={"F7"},
    )
    f8_action = next(a for a in f8_keys["actions"] if a.startswith("Review interop surfaces"))
    assert "OCPBUGS-10" in f8_action and "(+2 more)" in f8_action, f8_action
    assert "OCPBUGS-11" not in f8_action, f8_action
    assert next(a["weight"] for a in f8_keys["active_factors"] if a["id"] == "F8") == 3
    f8_count_only = score_feature(
        {
            "key": "OCPSTRAT-9011",
            "priority": "Major",
            "status": "In Progress",
            "issuelinks_count": 14,
        },
        days_to_code_freeze=None,
        unreachable={"F7"},
    )
    assert any("14 linked issues" in a for a in f8_count_only["actions"]), f8_count_only["actions"]
    # Absent inputs are uncertain, never a confirmed zero: no description means
    # customer evidence is unknown (F2), no link data means interop is unknown (F8).
    f2_f8_unknown = score_feature(
        {"key": "OCPSTRAT-9009", "priority": "Major", "status": "In Progress"},
        days_to_code_freeze=None,
        unreachable={"F7"},
    )
    assert "F2" in f2_f8_unknown["factors_uncertain"], f2_f8_unknown["factors_uncertain"]
    assert "F8" in f2_f8_unknown["factors_uncertain"], f2_f8_unknown["factors_uncertain"]
    assert not f2_f8_unknown["active_factors"], f2_f8_unknown["active_factors"]
    # A fetched description with no Customer Considerations is a known negative,
    # not uncertainty — the section was looked for and is genuinely absent.
    f2_known_negative = score_feature(
        {
            "key": "OCPSTRAT-9012",
            "priority": "Major",
            "status": "In Progress",
            "description": "h3. *Feature Overview*\nNo customer section.\n",
            "issuelinks_count": 0,
        },
        days_to_code_freeze=None,
        unreachable={"F7"},
    )
    assert "F2" not in f2_known_negative["factors_uncertain"], f2_known_negative
    assert "F8" not in f2_known_negative["factors_uncertain"], f2_known_negative
    # displayed cutoffs are the minimum integer score meeting each ratio
    assert classify(10, 67) == "medium" and classify(11, 67) == "high"
    assert math.ceil(0.15 * 67) == 11
    # single-feature report: feature-key title + full factor breakdown
    single = build_report(
        release="openshift-5.1",
        scope="feature",
        team=None,
        features_in=[feat_unknown],
        days_to_code_freeze=10,
        generated="2026-12-07T00:00:00Z",
    )
    single_md = render_markdown(single)
    assert single_md.splitlines()[0] == "# Feature Risk — OCPSTRAT-9001", single_md.splitlines()[0]
    assert "## Factor Breakdown" in single_md
    # filename identifiers are sanitized to one safe path component
    assert _safe_filename_id("Node/Edge") == "Node-Edge"
    assert _safe_filename_id("a b\\c") == "a-b-c"
    # group caps
    active = [
        {"id": "F1", "name": "x", "weight": 10},
        {"id": "F2", "name": "x", "weight": 8},
        {"id": "F3", "name": "x", "weight": 5},
        {"id": "F11", "name": "x", "weight": 5},
    ]
    assert apply_group_caps(active) == 14
    print("selftest ok")
    return 0


def cmd_score(args: argparse.Namespace) -> int:
    team = args.team
    if args.readiness:
        meta, features = load_features_from_readiness(Path(args.readiness), team_filter=team)
        release = args.release or meta.get("release") or "openshift-5.1"
        scope = args.scope or ("team" if team else meta.get("scope") or "release")
        if team and scope == "release":
            scope = "team"
        # Step 4.0.1 guard — never write a release-labeled report from a
        # team-scoped sidecar, or when --release contradicts the sidecar.
        sidecar_scope = str(meta.get("scope") or "").strip().lower()
        sidecar_release = meta.get("release")
        scope_mismatch = scope == "release" and sidecar_scope not in ("", "release")
        release_mismatch = bool(args.release and sidecar_release and args.release != sidecar_release)
        if scope_mismatch or release_mismatch:
            reason = (
                f"Sidecar scope/release mismatch — sidecar scope={sidecar_scope or 'unknown'!r}, "
                f"sidecar release={sidecar_release!r}, requested scope={scope!r}"
                + (f", requested release={args.release!r}" if args.release else "")
                + ". Run assess-feature-readiness with the matching scope first."
            )
            out = Path(args.out_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "refusal.json").write_text(
                json.dumps({"refused": True, "reason": reason}, indent=2) + "\n"
            )
            (out / "refusal.md").write_text(
                f"# Risk scoring refused\n\n{reason}\n\nRun assess-feature-readiness with the matching scope first.\n"
            )
            print(reason)
            return 1
        readiness_meta = meta.get("acquisition") or {}
        if meta.get("calibration_flags"):
            readiness_meta = dict(readiness_meta)
            readiness_meta["calibration_flags"] = meta["calibration_flags"]
            readiness_meta["r10_all_unknown"] = any("R10" in str(c) for c in meta.get("calibration_flags") or [])
            readiness_meta["data_coverage_needed"] = True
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
            features = [f for f in features if any(str(c).lower() == tf for c in (f.get("components") or []))]
    else:
        print("Provide --readiness or --fixture", file=sys.stderr)
        return 2

    if not features:
        print(
            f"Empty feature set after load (release={args.release or meta.get('release')}, team={team}). STOP.",
            file=sys.stderr,
        )
        return 1

    reach = factor_reachability(features, days)
    if reach["reachable_max"] < 40:
        refusal = {
            "refused": True,
            "reason": (
                f"Insufficient input to rank risk — reachable_max={reach['reachable_max']} "
                f"(unreachable: {reach['factors_unreachable']})"
            ),
            "coverage": reach,
        }
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "refusal.json").write_text(json.dumps(refusal, indent=2) + "\n")
        (out / "refusal.md").write_text(
            f"# Risk scoring refused\n\n{refusal['reason']}\n\nRun assess-feature-readiness with full R1–R13 coverage first.\n"
        )
        print(refusal["reason"])
        return 1

    report = build_report(
        release=release,
        scope=scope,
        team=team,
        features_in=features,
        days_to_code_freeze=days,
        readiness_meta=readiness_meta,
    )
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    scope_part = scope
    id_part = team or release
    if scope == "feature" and features:
        id_part = features[0].get("key") or id_part
    safe_id = _safe_filename_id(id_part)
    base = f"risk-report-{scope_part}-{safe_id}-{stamp}"
    md = render_markdown(report)
    (out / f"{base}.md").write_text(md)
    (out / f"{base}.json").write_text(json.dumps(report, indent=2) + "\n")
    (out / f"risk-report-{scope_part}-{safe_id}-latest.json").write_text(
        json.dumps(report, indent=2) + "\n"
    )
    (out / f"risk-report-{scope_part}-{safe_id}-latest.md").write_text(md)
    print(f"Wrote {out / (base + '.md')} ({report['summary']})")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("selftest")

    s = sub.add_parser("score")
    s.add_argument("--readiness", help="Path to readiness-report JSON")
    s.add_argument("--fixture", help="Path to hermetic input.yaml/json")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--release", default=None)
    s.add_argument("--scope", choices=["release", "team", "feature"], default=None)
    s.add_argument("--team", default=None, help="Case-insensitive component filter")
    s.add_argument("--days-to-freeze", type=int, default=None)

    args = p.parse_args(argv)
    if args.cmd == "selftest":
        return cmd_selftest()
    if args.cmd == "score":
        return cmd_score(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
