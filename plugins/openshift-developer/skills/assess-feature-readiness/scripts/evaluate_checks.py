#!/usr/bin/env python3
"""Deterministic helpers for assess-feature-readiness checks.

Invoke after Jira payloads are fetched. Do not reimplement R8/R1/R6 matchers
inline — import or run this script so token-boundary rules stay correct.

Examples:
  python3 evaluate_checks.py verify-fields --feature path/to/feature.json \\
      --qa-field customfield_10470
  python3 evaluate_checks.py evaluate --features-dir path/to/features \\
      --qa-field customfield_10470 --strict-provenance
  python3 evaluate_checks.py saturation --report path/to/readiness-report.json
  python3 evaluate_checks.py verdict --report path/to/readiness-report.json --in-place
  python3 evaluate_checks.py work-progress --items path/to/work_items.json
  python3 evaluate_checks.py bugs-board --issues path/to/bugs.json
  python3 evaluate_checks.py diff --previous prev.json --current curr.json
  python3 evaluate_checks.py applicability --type Epic
  python3 evaluate_checks.py derive-projects --items path/to/work_items.json

Project/type rule: nothing here is tied to a project key. An issue's *kind*
is derived from its issue type and decides which of R1..R13 may be scored, so
a Feature in a product project, an Epic on any team's board, a Story, a Bug,
and an issue type this code has never seen are all handled by one code path.
A check that does not apply to a kind renders N/A; one that is conditional
degrades to Unknown. Neither ever becomes a ❌.

Provenance rule (determinism): a missing ``remote_links_status`` means the
remote-links fetch was **not confirmed**, so it is read as ``"unavailable"``
(→ ⚠️ Unknown), never as ``"ok"`` (→ ❌ Missing). Defaulting absent provenance
to ``"ok"`` made two runs over identical Jira data disagree on every R1.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

LONG_PHRASES = ("quality", "automation", "e2e", "integration test")
SHORT_TOKEN_RE = re.compile(r"(?i)(^|[^A-Za-z0-9])(tests?|CI|QE)([^A-Za-z0-9]|$)")
QUALITY_LABELS = {"qe", "quality", "test-plan", "automation"}
EXPECTED_SECTIONS = (
    "Feature Overview",
    "Goals",
    "Requirements",
    "Use Cases",
    "Deployment Considerations",
    "Interoperability",
    "Customer Considerations",
)
PLACEHOLDER_MARKERS = ("<your text here>", "tbd", "todo", "n/a")
TEST_PLAN_TITLE_RE = re.compile(r"(?i)test.*plan")
# Real test-plan doc paths — NOT Jira Product Discovery / Plans ranking views
# (e.g. redhat.atlassian.net/jira/plans/2018/scenarios/... from ranking bots).
TEST_PLAN_URL_RE = re.compile(r"(?i)/test-plan(?:/|$)|/test_plan(?:/|$)|/testplans?(?:/|$)")
JIRA_PLANS_VIEW_RE = re.compile(r"(?i)(?:^|://)[^/]*atlassian\.net/jira/plans(?:/|$)")
REQUIRED_CORE_FIELDS = (
    "summary",
    "description",
    "priority",
    "status",
    "subtasks",
    "issuelinks",
    "labels",
    "components",
)

# --- Provenance (determinism) -------------------------------------------------
REMOTE_LINKS_STATUS_KEY = "remote_links_status"
VALID_REMOTE_LINKS_STATUS = ("ok", "unavailable")
# Absent/invalid provenance is read as this value. Must stay "unavailable":
# "ok" would turn an unconfirmed fetch into a confirmed ❌ gap.
UNCONFIRMED_REMOTE_LINKS_STATUS = "unavailable"

# --- Work-item status classification (R5) ------------------------------------
DONE_STATUSES = {
    "done", "closed", "resolved", "complete", "completed", "verified", "release pending",
}
IN_PROGRESS_STATUSES = {
    "in progress", "in review", "code review", "review", "on_qa", "on qa",
    "integration", "post", "modified", "assigned",
}
NOT_STARTED_STATUSES = {
    "open", "new", "to do", "todo", "backlog", "refinement", "planning",
}
BLOCKED_STATUSES = {"blocked", "impeded", "on hold"}

# --- Bugs board buckets ------------------------------------------------------
BUG_CRITICAL_MAJOR_PRIORITIES = {"critical", "blocker", "major", "urgent", "high"}
BUG_CLOSED_STATUSES = {"closed", "done", "resolved", "verified"}

# --- Statuses that assert nothing about the data -----------------------------
# Excluded from saturation: an all-N/A column on a single-kind scan is the
# applicability table working as designed, not an org-wide gap.
# NB: "none" is NOT here -- R4 "none" (no work items) is a real asserted gap.
NON_ASSERTIVE_STATUSES = {"not_applicable", "na", "not_assessed", ""}

# --- Issue-kind classification (project-agnostic) -----------------------------
# The skill must work for ANY Jira project and ANY issue type -- not only
# OCPSTRAT Features. Scope and applicability are driven by the issue's *kind*,
# derived from its issue-type name, never from a hardcoded project key.
ISSUE_TYPE_TO_KIND = {
    # portfolio / strategy layer
    "initiative": "initiative",
    "outcome": "initiative",
    "theme": "initiative",
    # product layer
    "feature": "feature",
    "market problem": "feature",
    "requirement": "feature",
    "feature request": "feature",
    # execution layer
    "epic": "epic",
    "story": "story",
    "task": "story",
    "spike": "story",
    "enhancement": "story",
    "improvement": "story",
    # defects
    "bug": "bug",
    "defect": "bug",
    # leaves
    "sub-task": "subtask",
    "subtask": "subtask",
    "sub task": "subtask",
    # documentation tracking
    "document": "documentation",
    "documentation": "documentation",
}
KNOWN_ISSUE_KINDS = (
    "initiative", "feature", "epic", "story", "bug", "subtask", "documentation", "unknown",
)
# Fallback matching order for issue-type names this table does not list
# verbatim. Longest token first so a compound name ("Sub-task (Dev)") is not
# captured by a shorter token it contains ("task").
_KIND_TOKENS_LONGEST_FIRST = tuple(
    sorted(ISSUE_TYPE_TO_KIND.items(), key=lambda kv: (-len(kv[0]), kv[0]))
)

# Per-kind applicability for R1..R13.
#   "yes"         -> check applies; a confirmed miss may be ❌
#   "conditional" -> applies only if the project populates the field; a miss
#                    with no field present is ⚠️ Unknown, never ❌
#   "no"          -> does not apply; report N/A, never ❌, and exclude the
#                    issue from that check's denominator
_A_YES, _A_COND, _A_NO = "yes", "conditional", "no"
CHECK_APPLICABILITY: dict[str, dict[str, str]] = {
    "initiative": {
        "R1": _A_COND, "R2": _A_COND, "R3": _A_COND, "R4": _A_YES, "R5": _A_YES,
        "R6": _A_COND, "R7": _A_COND, "R8": _A_YES, "R9": _A_COND, "R10": _A_COND,
        "R11": _A_COND, "R12": _A_COND, "R13": _A_COND,
    },
    "feature": {
        "R1": _A_YES, "R2": _A_YES, "R3": _A_YES, "R4": _A_YES, "R5": _A_YES,
        "R6": _A_YES, "R7": _A_YES, "R8": _A_YES, "R9": _A_YES, "R10": _A_YES,
        "R11": _A_YES, "R12": _A_YES, "R13": _A_YES,
    },
    "epic": {
        "R1": _A_COND, "R2": _A_NO, "R3": _A_NO, "R4": _A_YES, "R5": _A_YES,
        "R6": _A_COND, "R7": _A_NO, "R8": _A_YES, "R9": _A_NO, "R10": _A_COND,
        "R11": _A_YES, "R12": _A_COND, "R13": _A_NO,
    },
    "story": {
        "R1": _A_COND, "R2": _A_NO, "R3": _A_NO, "R4": _A_COND, "R5": _A_COND,
        "R6": _A_COND, "R7": _A_NO, "R8": _A_COND, "R9": _A_NO, "R10": _A_COND,
        "R11": _A_YES, "R12": _A_NO, "R13": _A_NO,
    },
    "bug": {
        "R1": _A_COND, "R2": _A_NO, "R3": _A_NO, "R4": _A_NO, "R5": _A_NO,
        "R6": _A_COND, "R7": _A_NO, "R8": _A_NO, "R9": _A_NO, "R10": _A_COND,
        "R11": _A_YES, "R12": _A_NO, "R13": _A_NO,
    },
    "subtask": {
        "R1": _A_NO, "R2": _A_NO, "R3": _A_NO, "R4": _A_NO, "R5": _A_NO,
        "R6": _A_NO, "R7": _A_NO, "R8": _A_NO, "R9": _A_NO, "R10": _A_NO,
        "R11": _A_COND, "R12": _A_NO, "R13": _A_NO,
    },
    "documentation": {
        "R1": _A_NO, "R2": _A_NO, "R3": _A_NO, "R4": _A_NO, "R5": _A_COND,
        "R6": _A_NO, "R7": _A_NO, "R8": _A_NO, "R9": _A_NO, "R10": _A_NO,
        "R11": _A_COND, "R12": _A_YES, "R13": _A_NO,
    },
}
# Unknown kind: never assert a gap on an issue whose shape we cannot determine.
CHECK_APPLICABILITY["unknown"] = {f"R{n}": _A_COND for n in range(1, 14)}

ALL_CHECKS = tuple(f"R{n}" for n in range(1, 14))
# Issue types whose presence marks an item as documentation tracking rather
# than engineering work. Combined with the configurable doc-project list.
DEFAULT_DOC_PROJECTS = ("OSDOCS",)
ISSUE_KEY_RE = re.compile(r"^([A-Z][A-Z0-9_]*)-(\d+)$")


def _fields_blob(feature: dict[str, Any]) -> dict[str, Any]:
    if isinstance(feature.get("fields"), dict):
        return feature["fields"]
    return feature


def remote_links_status(feature: dict[str, Any]) -> str:
    """Read remote-link provenance, treating absent/invalid as unconfirmed.

    The fetch layer must stamp ``remote_links_status`` on every persisted
    payload. When it is missing we cannot tell "fetched, genuinely empty" from
    "never fetched", so we must return ``"unavailable"`` and let dependent
    checks emit ⚠️ Unknown. Returning ``"ok"`` here is what made R1 flip
    between runs over identical data.
    """
    raw = feature.get(REMOTE_LINKS_STATUS_KEY)
    if raw is None:
        raw = _fields_blob(feature).get(REMOTE_LINKS_STATUS_KEY)
    if not isinstance(raw, str):
        return UNCONFIRMED_REMOTE_LINKS_STATUS
    value = raw.strip().lower()
    if value not in VALID_REMOTE_LINKS_STATUS:
        return UNCONFIRMED_REMOTE_LINKS_STATUS
    return value


def has_remote_links_provenance(feature: dict[str, Any]) -> bool:
    """True only when the payload explicitly carries a valid provenance value."""
    raw = feature.get(REMOTE_LINKS_STATUS_KEY)
    if raw is None:
        raw = _fields_blob(feature).get(REMOTE_LINKS_STATUS_KEY)
    return isinstance(raw, str) and raw.strip().lower() in VALID_REMOTE_LINKS_STATUS


def verify_fields(
    feature: dict[str, Any],
    qa_contact_field: str,
    require_comment: bool = True,
) -> dict[str, Any]:
    """Confirm requested keys were returned (absent key ≠ empty value)."""
    fields = _fields_blob(feature)
    missing: list[str] = []
    for name in REQUIRED_CORE_FIELDS:
        if name not in fields:
            missing.append(name)
    if qa_contact_field not in fields:
        missing.append(qa_contact_field)
    if require_comment and "comment" not in fields:
        missing.append("comment")
    # Provenance is an acquisition fact, not a Jira field — keep it out of
    # fields_missing so it cannot trip the "≥2 missing fields → STOP" rule,
    # and report it on its own keys instead.
    provenance_ok = has_remote_links_provenance(feature)
    return {
        "fields_missing": missing,
        "qa_contact_field_fetched": qa_contact_field in fields,
        "comments_available": "comment" in fields,
        "remote_links_status_present": provenance_ok,
        "remote_links_status": remote_links_status(feature),
        "ok": len(missing) == 0,
        "stop_recommended": len(missing) >= 2,
    }


def evaluate_r6(feature: dict[str, Any], qa_contact_field: str) -> dict[str, Any]:
    fields = _fields_blob(feature)
    if qa_contact_field not in fields:
        return {
            "status": "unknown",
            "qa_contact": None,
            "qa_contact_status": "unfetched",
        }
    raw = fields.get(qa_contact_field)
    if raw is None or raw == "" or raw == []:
        return {
            "status": "empty",
            "qa_contact": None,
            "qa_contact_status": "empty",
        }
    if isinstance(raw, dict):
        name = raw.get("displayName") or raw.get("name") or raw.get("emailAddress")
        if name:
            return {
                "status": "assigned",
                "qa_contact": str(name),
                "qa_contact_status": "assigned",
            }
        return {
            "status": "empty",
            "qa_contact": None,
            "qa_contact_status": "empty",
        }
    return {
        "status": "assigned",
        "qa_contact": str(raw),
        "qa_contact_status": "assigned",
    }


def is_quality_item(
    summary: str,
    labels: list[str] | None = None,
    components: list[str] | None = None,
) -> bool:
    """R8 matcher — long phrases substring; test/CI/QE token-boundary only."""
    s = summary or ""
    low = s.lower()
    if any(p in low for p in LONG_PHRASES):
        return True
    if SHORT_TOKEN_RE.search(s):
        return True
    if any((lbl or "").lower() in QUALITY_LABELS for lbl in (labels or [])):
        return True
    for c in components or []:
        cl = (c or "").lower()
        if cl == "qe" or cl.startswith("qe "):
            return True
    return False


def _size_value(raw: Any) -> str | None:
    """Extract a non-empty Size field value (select option, string, or list)."""
    if raw is None or raw == "" or raw == []:
        return None
    if isinstance(raw, dict):
        for key in ("value", "name", "displayName"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None
    if isinstance(raw, list):
        for item in raw:
            got = _size_value(item)
            if got:
                return got
        return None
    text = str(raw).strip()
    return text or None


def evaluate_size_field(
    feature: dict[str, Any],
    size_field: str = "customfield_10795",
) -> dict[str, Any]:
    """R9 sizing input from Jira Size custom field (t-shirt select)."""
    fields = _fields_blob(feature)
    if size_field not in fields:
        return {
            "size_status": "unfetched",
            "size_value": None,
            "sized": False,
        }
    value = _size_value(fields.get(size_field))
    if value is None:
        return {
            "size_status": "empty",
            "size_value": None,
            "sized": False,
        }
    return {
        "size_status": "set",
        "size_value": value,
        "sized": True,
    }


def description_has_sizing_info(description: str | None) -> bool:
    text = description_to_text(description) or ""
    return bool(
        re.search(
            r"(?i)\b(sizing|estimate|story points|t-shirt|tshirt)\b",
            text,
        )
    )


def evaluate_r9_sizing(
    feature: dict[str, Any],
    description: Any = None,
    size_field: str = "customfield_10795",
    estimation_link_present: bool = False,
) -> dict[str, Any]:
    """R9 sizing sub-check: Size field, estimation link, or description cues."""
    size = evaluate_size_field(feature, size_field)
    if size["sized"] or estimation_link_present:
        return {
            "status": "pass",
            "size_status": size["size_status"],
            "size_value": size["size_value"],
        }
    fields = _fields_blob(feature)
    if description is None and "description" in fields:
        description = fields.get("description")
    if size["size_status"] == "unfetched" and description is None and not estimation_link_present:
        return {
            "status": "unknown",
            "size_status": "unfetched",
            "size_value": None,
        }
    if description_has_sizing_info(description if isinstance(description, str) else description_to_text(description)):
        return {
            "status": "pass",
            "size_status": size["size_status"],
            "size_value": size["size_value"],
        }
    if size["size_status"] == "unfetched":
        return {
            "status": "unknown",
            "size_status": "unfetched",
            "size_value": None,
        }
    return {
        "status": "fail",
        "size_status": size["size_status"],
        "size_value": None,
    }



def _is_test_plan_link(title: str, url: str) -> bool:
    """True for real test-plan artifacts; false for Jira Plans ranking/timeline URLs."""
    if JIRA_PLANS_VIEW_RE.search(url or ""):
        return False
    if TEST_PLAN_TITLE_RE.search(title or ""):
        return True
    return bool(TEST_PLAN_URL_RE.search(url or ""))


def evaluate_r1(
    remote_links: list[dict[str, Any]] | None,
    links_status: str = UNCONFIRMED_REMOTE_LINKS_STATUS,
    comments_available: bool = True,
    description_available: bool = True,
) -> dict[str, Any]:
    """R1 test-plan check.

    ``links_status`` defaults to ``"unavailable"`` on purpose: an unspecified
    provenance is an *unconfirmed* fetch, and an unconfirmed fetch must never
    produce ❌ Missing. Callers that genuinely confirmed the fetch pass "ok".
    """
    links = remote_links or []
    for link in links:
        title = link.get("title") or ""
        url = link.get("url") or ""
        if _is_test_plan_link(title, url):
            return {
                "status": "linked",
                "plan_status": "linked",
                "plan_url": link.get("url"),
            }
    # Unreadable sources that could still hold a plan URL → Unknown, not Missing
    if (
        links_status != "ok"
        or not comments_available
        or not description_available
    ):
        return {
            "status": "unknown",
            "plan_status": "unknown",
            "plan_url": None,
        }
    return {
        "status": "missing",
        "plan_status": "missing",
        "plan_url": None,
    }


def description_to_text(description: Any) -> str | None:
    """Normalize Jira description to plain text.

    Accepts wiki/markdown strings or Atlassian Document Format (ADF) objects from
    REST v3. Never pass a raw dict into regex section matchers.
    """
    if description is None:
        return None
    if isinstance(description, str):
        return description
    if isinstance(description, (dict, list)):
        text = _adf_to_text(description).strip()
        return text if text else ""
    return None


def _adf_to_text(node: Any) -> str:
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_adf_to_text(child) for child in node)
    if not isinstance(node, dict):
        return ""
    ntype = node.get("type")
    if ntype == "text":
        return str(node.get("text") or "")
    if ntype == "hardBreak":
        return "\n"
    parts = [_adf_to_text(child) for child in (node.get("content") or [])]
    body = "".join(parts)
    if ntype == "heading":
        level = int((node.get("attrs") or {}).get("level") or 3)
        level = max(1, min(level, 6))
        return f"\n{'#' * level} {body.strip()}\n"
    if ntype in {"paragraph", "blockquote", "bulletList", "orderedList", "listItem", "panel", "table", "tableRow", "tableCell", "tableHeader"}:
        return body + ("\n" if ntype in {"paragraph", "listItem", "blockquote"} else "")
    return body


def _section_heading_re(section: str) -> re.Pattern[str]:
    """Match a section label line: wiki/markdown headings or bold-only labels.

    OCPSTRAT descriptions often use a whole line of ``*Feature Overview*`` /
    ``**Goals**`` instead of ``h2.`` / ``##`` headings.
    """
    name = re.escape(section)
    return re.compile(
        rf"(?im)^[ \t]*(?:"
        rf"h[1-6]\.[ \t]*\*?{name}\*?"
        rf"|#{{1,6}}[ \t]*\*?{name}\*?"
        rf"|\*{{1,3}}[ \t]*{name}[ \t]*\*{{1,3}}"
        rf"|_{{1,2}}[ \t]*{name}[ \t]*_{{1,2}}"
        rf")[ \t]*$"
    )


def _find_section_headings(text: str) -> list[tuple[int, str, int]]:
    """Locate expected-section headings (heading lines only — not prose mentions)."""
    matches: list[tuple[int, str, int]] = []
    for section in EXPECTED_SECTIONS:
        m = _section_heading_re(section).search(text)
        if m:
            matches.append((m.start(), section, m.end()))
    matches.sort(key=lambda x: x[0])
    return matches


def _section_bodies(text: str) -> dict[str, str]:
    """Split description into expected-section bodies by heading order.

    Bodies run until the next *expected* section heading. Nested subsection
    headings (h4 / ####) and their content are preserved inside the parent body.
    """
    matches = _find_section_headings(text)
    bodies: dict[str, str] = {s: "" for s in EXPECTED_SECTIONS}
    for i, (_start, section, end) in enumerate(matches):
        next_start = matches[i + 1][0] if i + 1 < len(matches) else len(text)
        bodies[section] = text[end:next_start]
    return bodies


def _line_is_placeholder_only(ln: str) -> bool:
    cleaned = ln.strip().strip("*_ \t").lower()
    if not cleaned:
        return True
    if re.fullmatch(r"[|*=\-_\s]+", cleaned):
        return True
    # Nested headings inside a section are structural, not content
    if re.match(r"^(?:h[1-6]\.|#{1,6})\s*", cleaned):
        return True
    normalized = re.sub(r"[.!,;:]+$", "", cleaned).strip()
    # Whole-line placeholder only — do not match markers inside substantive prose
    return normalized in PLACEHOLDER_MARKERS


def _body_is_placeholder(body: str) -> bool:
    stripped = (body or "").strip()
    if not stripped:
        return True
    meaningful: list[str] = []
    for ln in stripped.splitlines():
        cleaned = ln.strip()
        if not cleaned:
            continue
        if _line_is_placeholder_only(cleaned):
            # placeholder-only / structural line — ignore for "has content"
            continue
        meaningful.append(cleaned)
    # Placeholder when nothing substantive remains (empty or only TBD/N/A lines)
    if not meaningful:
        return True
    return False


def evaluate_r2(description: Any) -> dict[str, Any]:
    text = description_to_text(description)
    if text is None:
        return {
            "status": "unknown",
            "template_status": "unknown",
            "sections_absent": [],
            "sections_placeholder": [],
            "unfilled_sections": [],
            "unfilled_count": 0,
        }
    absent: list[str] = []
    placeholder: list[str] = []
    headings = {section for _s, section, _e in _find_section_headings(text)}
    bodies = _section_bodies(text)
    for section in EXPECTED_SECTIONS:
        if section not in headings:
            absent.append(section)
            continue
        if _body_is_placeholder(bodies.get(section, "")):
            placeholder.append(section)
    if len(absent) == len(EXPECTED_SECTIONS):
        return {
            "status": "unknown",
            "template_status": "unknown",
            "sections_absent": absent,
            "sections_placeholder": placeholder,
            "unfilled_sections": absent,
            "unfilled_count": len(absent),
        }
    unfilled = absent + placeholder
    count = len(unfilled)
    if count == 0:
        status = "filled"
    elif count <= 3:
        status = "partial"
    else:
        status = "unfilled"
    return {
        "status": status,
        "template_status": status,
        "sections_absent": absent,
        "sections_placeholder": placeholder,
        "unfilled_sections": unfilled,
        "unfilled_count": count,
    }


def project_key(issue_key: Any) -> str | None:
    """Project prefix of a Jira key, or None when it is not a Jira key.

    Used instead of hardcoded project literals so the skill works for any
    project (``OCPSTRAT``, ``CORENET``, ``SDN``, ``STOR``, a team's own, ...).
    """
    if not isinstance(issue_key, str):
        return None
    m = ISSUE_KEY_RE.match(issue_key.strip().upper())
    return m.group(1) if m else None


def _issue_type_name(issue: Any) -> str:
    """Extract an issue-type name from the several shapes Jira returns."""
    if isinstance(issue, str):
        return issue
    if not isinstance(issue, dict):
        return ""
    raw = issue.get("issuetype") or issue.get("issue_type") or issue.get("type")
    if raw is None and isinstance(issue.get("fields"), dict):
        f = issue["fields"]
        raw = f.get("issuetype") or f.get("issue_type") or f.get("type")
    if isinstance(raw, dict):
        raw = raw.get("name") or raw.get("value")
    return raw if isinstance(raw, str) else ""


def classify_issue_kind(issue: Any) -> str:
    """Map any Jira issue (or issue-type name) to a readiness *kind*.

    Kind -- not project -- decides which checks apply, so a Feature in
    ``OCPSTRAT``, an Epic in any team project, and a Story in a project this
    code has never seen are all handled by the same rules.
    """
    name = _issue_type_name(issue).strip().lower()
    if not name:
        return "unknown"
    if name in ISSUE_TYPE_TO_KIND:
        return ISSUE_TYPE_TO_KIND[name]
    # Tolerate instance-specific prefixes/suffixes ("Delivery Epic",
    # "Feature (Product)") without inventing a new kind. Longest token first,
    # so "Sub-task (Dev)" matches "sub-task" rather than the shorter "task".
    for token, kind in _KIND_TOKENS_LONGEST_FIRST:
        if re.search(rf"(^|[^a-z]){re.escape(token)}([^a-z]|$)", name):
            return kind
    return "unknown"


def check_applicability(kind: str, check: str) -> str:
    """``"yes"`` / ``"conditional"`` / ``"no"`` for one kind+check pair."""
    table = CHECK_APPLICABILITY.get(kind) or CHECK_APPLICABILITY["unknown"]
    return table.get(check.upper(), _A_COND)


def applicable_checks(kind: str, include_conditional: bool = True) -> list[str]:
    """Checks to run for an issue kind, in R1..R13 order."""
    wanted = {_A_YES, _A_COND} if include_conditional else {_A_YES}
    return [c for c in ALL_CHECKS if check_applicability(kind, c) in wanted]


def not_applicable_checks(kind: str) -> list[str]:
    """Checks that must render N/A -- never ❌ -- for this kind."""
    return [c for c in ALL_CHECKS if check_applicability(kind, c) == _A_NO]


def is_documentation_item(
    issue: Any,
    issue_key: Any = None,
    doc_projects: Sequence[str] | None = None,
) -> bool:
    """True when an item is documentation tracking, not engineering work.

    Driven by the configurable ``doc_projects`` list plus the issue type, so
    instances that track docs in a project other than ``OSDOCS`` still work.
    """
    projects = {p.strip().upper() for p in (doc_projects or DEFAULT_DOC_PROJECTS) if p}
    key = issue_key
    if key is None and isinstance(issue, dict):
        key = issue.get("key")
    proj = project_key(key)
    if proj and proj in projects:
        return True
    return classify_issue_kind(issue) == "documentation"


def derive_epic_projects(
    work_items: Sequence[dict[str, Any]] | None,
    doc_projects: Sequence[str] | None = None,
    exclude_projects: Sequence[str] | None = None,
) -> list[str]:
    """Discover which Jira projects a scope's engineering Epics live in.

    Lets the orphan-Epic sweep run without the caller naming a project key:
    the projects are learned from the traversal instead of hardcoded.
    """
    excluded = {p.strip().upper() for p in (exclude_projects or ()) if p}
    excluded |= {p.strip().upper() for p in (doc_projects or DEFAULT_DOC_PROJECTS) if p}
    found: set[str] = set()
    for item in work_items or []:
        if not isinstance(item, dict):
            continue
        if classify_issue_kind(item) != "epic":
            continue
        if is_documentation_item(item, item.get("key"), doc_projects):
            continue
        proj = project_key(item.get("key"))
        if proj and proj not in excluded:
            found.add(proj)
    return sorted(found)


def classify_work_status(status: Any) -> str:
    """Map a Jira status name to a R5 bucket. Unrecognized → ``"unknown"``."""
    if isinstance(status, dict):
        status = status.get("name") or status.get("value")
    name = (status or "")
    if not isinstance(name, str):
        return "unknown"
    key = name.strip().lower()
    if not key:
        return "unknown"
    if key in BLOCKED_STATUSES:
        return "blocked"
    if key in DONE_STATUSES:
        return "done"
    if key in IN_PROGRESS_STATUSES:
        return "in_progress"
    if key in NOT_STARTED_STATUSES:
        return "not_started"
    return "unknown"


def summarize_work_items(
    items: list[dict[str, Any]] | None,
    traversal_complete: bool = False,
) -> dict[str, Any]:
    """R5 rollup over collected work items.

    ``traversal_complete`` defaults to False — an unspecified traversal is an
    unverified one, so ``completion_definitive`` must not silently be True.
    """
    buckets = {"done": 0, "in_progress": 0, "not_started": 0, "blocked": 0, "unknown": 0}
    for item in items or []:
        buckets[classify_work_status(item.get("status"))] += 1
    total = sum(buckets.values())
    pct = round(buckets["done"] * 100 / total) if total else 0
    known_unfinished = buckets["in_progress"] + buckets["not_started"] + buckets["blocked"]
    if total == 0:
        status = "na"
    elif not traversal_complete:
        status = "incomplete_sample"
    elif pct == 100 and buckets["unknown"] == 0:
        status = "all_done"
    elif known_unfinished == 0 and buckets["unknown"]:
        status = "indeterminate"
    elif buckets["in_progress"] or buckets["blocked"] or 0 < pct < 100:
        status = "in_progress"
    else:
        status = "not_started"
    return {
        "status": status,
        **buckets,
        "total": total,
        "completion_pct": pct,
        "completion_definitive": bool(traversal_complete) and buckets["unknown"] == 0,
    }


def epic_rollup(
    items: list[dict[str, Any]] | None,
    group_fields: Sequence[str] = ("epic", "parent"),
    traversal_complete: bool = False,
) -> dict[str, dict[str, Any]]:
    """Per-parent completion so the report can name which Epics lag.

    Groups by the first populated field in ``group_fields`` -- ``epic`` or a
    generic ``parent`` -- so the rollup works for any project's hierarchy, not
    just ones that label the grouping field "epic". Items with none are
    grouped under ``"_direct"``.

    ``traversal_complete`` is threaded through to each group rather than
    assumed: hardcoding it made every Epic row claim a definitive rollup from
    a possibly truncated traversal, and -- because the returned dict then
    dropped ``completion_definitive`` entirely -- made ``format_work_breakdown``
    stamp "(not definitive -- unrecognized statuses)" on every row even when
    no status was unrecognized.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items or []:
        owner = None
        for field in group_fields:
            raw = item.get(field)
            if isinstance(raw, dict):
                raw = raw.get("key")
            if raw:
                owner = raw
                break
        grouped.setdefault(str(owner or "_direct"), []).append(item)
    out: dict[str, dict[str, Any]] = {}
    for epic_key, epic_items in sorted(grouped.items()):
        summary = summarize_work_items(
            epic_items, traversal_complete=traversal_complete
        )
        out[epic_key] = {
            key: summary[key]
            for key in (
                "status",
                "total",
                "done",
                "in_progress",
                "not_started",
                "blocked",
                "unknown",
                "completion_pct",
                "completion_definitive",
            )
        }
    return out


def format_work_breakdown(progress: dict[str, Any] | None) -> str:
    """Render the manual weekly-update breakdown, not a bare percentage.

    Example: ``12/19 done (63%) · 5 in progress · 0 blocked · 2 not started``
    """
    p = progress or {}
    total = p.get("total") or 0
    if not total:
        return "no work items"
    parts = [
        f"{p.get('done', 0)}/{total} done ({p.get('completion_pct', 0)}%)",
        f"{p.get('in_progress', 0)} in progress",
        f"{p.get('blocked', 0)} blocked",
        f"{p.get('not_started', 0)} not started",
    ]
    if p.get("unknown"):
        parts.append(f"{p['unknown']} unknown")
    text = " · ".join(parts)
    if p.get("status") == "incomplete_sample":
        text += " (sample — traversal incomplete)"
    elif not p.get("completion_definitive", False):
        text += " (not definitive — unrecognized statuses)"
    return text


def evaluate_r4_traversal(
    work_items: list[dict[str, Any]] | None,
    epics_traversed: int = 0,
    epics_skipped: int = 0,
    searches_failed: int = 0,
    epic_cap: int = 20,
    child_searches_attempted: int | None = None,
) -> dict[str, Any]:
    """R4 verdict with fail-closed ``traversal_complete``.

    ``child_searches_attempted`` is how many required child searches the caller
    actually issued. Every assessed issue needs at least the
    ``parent = <issue-key>`` search, so a real run always passes >= 1. ``None``
    means the caller did not report it, which is unconfirmed, which fails
    closed.

    Without that input an Epic expansion that silently never ran was
    indistinguishable from one that ran and found nothing: both arrived here as
    ``searches_failed=0, epics_traversed=0`` and came back
    ``traversal_complete: True``, which is the defect recorded in
    readiness-criteria.md R4 (21 of 30 features reported a finished traversal
    that had never executed). ``epics_traversed == 0`` is legal only when the
    parent search was issued and genuinely returned no engineering Epics.
    """
    items = work_items or []
    count = len(items)
    attempted = isinstance(child_searches_attempted, int) and child_searches_attempted > 0
    complete = (
        attempted
        and searches_failed == 0
        and epics_skipped == 0
        and epics_traversed <= epic_cap
    )
    if count == 0 and (searches_failed or not attempted):
        status = "unknown"
    elif count == 0:
        status = "none"
    elif complete:
        status = "found"
    else:
        status = "found_incomplete"
    return {
        "status": status,
        "work_items_count": count,
        "work_items_keys": [str(i.get("key")) for i in items if i.get("key")],
        "epics_traversed": epics_traversed,
        # Level 2 == discovered inside an Epic. Counting "has a parent" instead
        # also counted level-1 children found via `parent = <issue-key>`.
        "grandchildren_count": sum(1 for i in items if i.get("level") == 2),
        "traversal_complete": complete,
        "child_searches_attempted": child_searches_attempted,
        "epics_skipped": epics_skipped,
        "searches_failed": searches_failed,
    }


def bugs_board(issues: list[dict[str, Any]] | None) -> dict[str, int]:
    """Bucket OCPBUGS issues into the weekly-update board counts.

    Mirrors the manual report's five rows: Release Blocker, Critical/Major,
    Open, POST, ON_QA. A bug can appear in several buckets (a blocker is also
    open), exactly as the manual board counts them.
    """
    board = {
        "release_blocker": 0,
        "critical_major": 0,
        "open_bugs": 0,
        "post": 0,
        "on_qa": 0,
        "total": 0,
    }
    for issue in issues or []:
        fields = _fields_blob(issue)
        status_raw = fields.get("status")
        if isinstance(status_raw, dict):
            status_raw = status_raw.get("name")
        status = (status_raw or "").strip().lower()
        priority_raw = fields.get("priority")
        if isinstance(priority_raw, dict):
            priority_raw = priority_raw.get("name")
        priority = (priority_raw or "").strip().lower()
        blocker = fields.get("release_blocker")
        if isinstance(blocker, dict):
            blocker = blocker.get("value") or blocker.get("name")
        blocker_text = (blocker or "").strip().lower() if isinstance(blocker, str) else ""

        board["total"] += 1
        if blocker_text and blocker_text not in {"none", "false", "no"}:
            board["release_blocker"] += 1
        if priority in BUG_CRITICAL_MAJOR_PRIORITIES:
            board["critical_major"] += 1
        if status == "post":
            board["post"] += 1
        if status in {"on_qa", "on qa"}:
            board["on_qa"] += 1
        if status not in BUG_CLOSED_STATUSES:
            board["open_bugs"] += 1
    return board


def _index_features(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for team in (report.get("teams") or {}).values():
        for feat in team.get("features") or []:
            key = feat.get("key")
            if key and key not in out:
                out[str(key)] = feat
    single = report.get("feature") or {}
    if isinstance(single, dict) and single.get("key"):
        out[str(single["key"])] = single
    return out


def diff_reports(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Week-over-week delta between two JSON sidecars.

    Surfaces scope churn (features added/dropped) separately from verdict
    movement, so a change in the query is never mistaken for progress.
    """
    prev = _index_features(previous)
    curr = _index_features(current)
    added = sorted(set(curr) - set(prev))
    removed = sorted(set(prev) - set(curr))
    verdict_changes: list[dict[str, Any]] = []
    work_item_changes: list[dict[str, Any]] = []
    for key in sorted(set(prev) & set(curr)):
        pv = str(prev[key].get("verdict") or "")
        cv = str(curr[key].get("verdict") or "")
        if pv != cv:
            verdict_changes.append({"key": key, "from": pv, "to": cv})
        p_items = ((prev[key].get("checks") or {}).get("R4") or {}).get("work_items_count")
        c_items = ((curr[key].get("checks") or {}).get("R4") or {}).get("work_items_count")
        if isinstance(p_items, int) and isinstance(c_items, int) and p_items != c_items:
            work_item_changes.append({"key": key, "from": p_items, "to": c_items})
    return {
        "previous_generated": previous.get("generated"),
        "current_generated": current.get("generated"),
        "features_added": added,
        "features_removed": removed,
        "scope_changed": bool(added or removed),
        "verdict_changes": verdict_changes,
        "work_item_changes": work_item_changes,
    }


def component_matches(components: list[str] | None, team: str) -> bool:
    """Case-insensitive component membership for --team."""
    needle = (team or "").strip().lower()
    if not needle:
        return True
    return any((c or "").strip().lower() == needle for c in (components or []))


def saturation_flags(
    features: list[dict[str, Any]],
    min_features: int = 10,
    sippy_attempted: bool = False,
) -> list[str]:
    """Flag checks where one verdict is 100% across assessed features.

    Deduplicates multi-component duplicates by feature key. Skips features with
    verdict/status ``not_assessed`` (budget exhaustion) so they do not inflate
    the denominator or suppress a real calibration flag.

    Statuses in ``NON_ASSERTIVE_STATUSES`` are excluded: they assert nothing
    about the data. An all-``not_applicable`` column is the design on a
    single-kind scan (every Feature-shaped check is N/A on a pure-Epic board),
    not a finding, and flagging it put five false alarms above the Release
    Summary on the skill's own documented Epic-board example.

    R10 is suppressed entirely when ``sippy_attempted`` is false -- describing
    a query that was never run as "consistent with a data-acquisition failure"
    manufactures an alarm on the metric QE cares most about.
    """
    deduped: dict[str, dict[str, Any]] = {}
    for feat in features:
        key = feat.get("key") or id(feat)
        # Prefer first occurrence; team duplicates share the same checks
        if key not in deduped:
            deduped[str(key)] = feat
    assessed = [
        f
        for f in deduped.values()
        if str(f.get("verdict") or "").lower() != "not_assessed"
        and str((f.get("status") or "")).lower() != "not_assessed"
        and (f.get("checks") or {})
    ]
    if len(assessed) < min_features:
        return []
    by_check: dict[str, dict[str, int]] = {}
    for feat in assessed:
        checks = feat.get("checks") or {}
        for name, payload in checks.items():
            status = (payload or {}).get("status") or (payload or {}).get("qa_contact_status")
            if str(status or "").strip().lower() in NON_ASSERTIVE_STATUSES:
                continue
            by_check.setdefault(name, {})
            by_check[name][str(status)] = by_check[name].get(str(status), 0) + 1
    flags: list[str] = []
    deps = {
        "R1": "remote_links / description-comment URL merge",
        "R6": "qa_contact_field in issue payload",
        "R10": "CI remote links + feature-test association",
        "R11": "PR remote links / gh",
        "R12": "doc remote links / OSDOCS",
    }
    for check, counts in by_check.items():
        # Never cry wolf about a query that was not run.
        if check.upper() == "R10" and not sippy_attempted:
            continue
        # Denominator = features that have this check evaluated
        check_n = sum(counts.values())
        if check_n < min_features:
            continue
        if len(counts) != 1:
            continue
        verdict, count = next(iter(counts.items()))
        if count != check_n:
            continue
        dep = deps.get(check, f"field/call used by {check}")
        flags.append(
            f"⚠️ CALIBRATION: {check} returned {verdict} for 100% of {check_n} features. "
            f"This is consistent with either a genuine org-wide gap or a data-acquisition "
            f"failure. Verify before acting: {dep}."
        )
    return flags


def _cmd_verify(args: argparse.Namespace) -> int:
    feature = json.loads(Path(args.feature).read_text())
    result = verify_fields(feature, args.qa_field, require_comment=not args.no_comment)
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0 if result["ok"] or not args.strict else 2


# Statuses that assert a real gap. Only these are downgraded when a check is
# merely "conditional" for the issue's kind.
GAP_STATUSES = {
    "missing", "empty", "unfilled", "partial", "fail", "not_met",
    "critical_gap", "not_eligible", "none",
}


def apply_kind_applicability(
    kind: str, check: str, result: dict[str, Any]
) -> dict[str, Any]:
    """Constrain a raw check result by what the issue's *kind* allows.

    This is what keeps the skill honest outside OCPSTRAT Features: an Epic,
    Story, Bug or Sub-task is never shown a ❌ for a Feature-shaped field it
    was never supposed to have.

    * ``no``          -> ``not_applicable`` (render N/A, drop from denominator)
    * ``conditional`` -> a gap becomes ``unknown`` (never assert ❌)
    * ``yes``         -> untouched
    """
    applicability = check_applicability(kind, check)
    out = dict(result or {})
    out["applicability"] = applicability
    if not out.get("status") and applicability != _A_NO:
        # A missing/empty result is an unevaluated check, not a clean one.
        # Returning a dict with no "status" key degraded silently: saturation
        # skipped it and renderers blanked the cell instead of saying Unknown.
        out["status"] = "unknown"
        out["reason"] = f"{check} produced no result for issue kind '{kind}'"
    if applicability == _A_NO:
        return {
            "status": "not_applicable",
            "applicability": applicability,
            "reason": f"{check} does not apply to issue kind '{kind}'",
        }
    if applicability == _A_COND and out.get("status") in GAP_STATUSES:
        out["status"] = "unknown"
        out["downgraded_from"] = (result or {}).get("status")
        out["reason"] = (
            f"{check} is conditional for issue kind '{kind}'; the field was not "
            "confirmed present, so this is Unknown rather than a gap"
        )
    return out


# --- Per-issue verdict (deterministic) ---------------------------------------
# Statuses that count as a hard failure (❌ / 🔴) in the verdict rollup.
HARD_FAIL_STATUSES = {
    "missing", "empty", "unfilled", "none", "not_met",
    "critical_gap", "not_eligible", "not_started", "not_visible", "no_prs",
}
# Statuses that block READY without counting as a failure (⚠️).
UNKNOWN_STATUSES = {
    "unknown", "indeterminate", "incomplete_sample", "found_incomplete",
    "partial", "tracked", "adequate_unverified",
}
CRITICAL_PRIORITIES = {"critical", "blocker"}
# A confirmed miss on one of these, on a Critical/Blocker issue, forces 🔴.
CRITICAL_TRIP_CHECKS = ("R1", "R4", "R6")


def compute_verdict(issue: dict[str, Any]) -> dict[str, Any]:
    """Deterministic per-issue verdict over the kind's applicable checks.

    Counting ❌/⚠️ across 13 checks by hand is exactly the non-determinism the
    skill's own determinism rule forbids, so the rollup lives here rather than
    in prose. A check the kind marks not-applicable never enters a denominator
    and can never trip the Critical branch -- an Epic has no Definition of
    Ready to fail. READY requires zero failures *and* zero unknowns.
    """
    kind = issue.get("kind") or classify_issue_kind(issue)
    checks = issue.get("checks") or {}
    priority = str(issue.get("priority") or "").strip().lower()
    failed: list[str] = []
    unknown: list[str] = []
    scored: list[str] = []
    for name in ALL_CHECKS:
        if check_applicability(kind, name) == _A_NO:
            continue
        payload = checks.get(name) or {}
        status = str(payload.get("status") or "").strip().lower()
        if status in NON_ASSERTIVE_STATUSES:
            continue
        scored.append(name)
        if status in HARD_FAIL_STATUSES:
            failed.append(name)
        elif status in UNKNOWN_STATUSES:
            unknown.append(name)
    # Only an unconditionally-applicable check may force the Critical branch:
    # a conditional miss is Unknown, and Unknown is not a confirmed gap.
    critical_trip = [
        c for c in CRITICAL_TRIP_CHECKS
        if c in failed and check_applicability(kind, c) == _A_YES
    ]
    if priority in CRITICAL_PRIORITIES and critical_trip:
        verdict = "critical"
    elif len(failed) >= 4:
        verdict = "at_risk"
    elif failed or unknown:
        verdict = "partial"
    else:
        verdict = "ready"
    return {
        "verdict": verdict,
        "kind": kind,
        "scored_checks": scored,
        "failed_checks": failed,
        "unknown_checks": unknown,
        "critical_trip_checks": critical_trip,
        "checks_not_applicable": not_applicable_checks(kind),
    }


def apply_verdicts(report: dict[str, Any]) -> dict[str, Any]:
    """Recompute every issue's verdict in a sidecar, plus the summary buckets."""
    issues = list(_index_features(report).values())
    buckets = {"ready": 0, "partial": 0, "at_risk": 0, "critical": 0}
    changed: list[dict[str, Any]] = []
    for issue in issues:
        before = str(issue.get("verdict") or "")
        result = compute_verdict(issue)
        issue.update(result)
        buckets[result["verdict"]] += 1
        if before and before != result["verdict"]:
            changed.append(
                {"key": issue.get("key"), "from": before, "to": result["verdict"]}
            )
    summary = report.setdefault("summary", {})
    summary["total"] = len(issues)
    summary.update(buckets)
    return {
        "report": report,
        "counts": buckets,
        "total": len(issues),
        "verdicts_changed": changed,
    }


def _cmd_verdict(args: argparse.Namespace) -> int:
    report = json.loads(Path(args.report).read_text())
    result = apply_verdicts(report)
    if args.in_place:
        Path(args.report).write_text(json.dumps(result["report"], indent=2) + "\n")
        payload = {k: v for k, v in result.items() if k != "report"}
    else:
        payload = result["report"]
    json.dump(payload, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    features_dir = Path(args.features_dir)
    out: list[dict[str, Any]] = []
    missing_provenance: list[str] = []
    for path in sorted(features_dir.glob("*.json")):
        feature = json.loads(path.read_text())
        fields = _fields_blob(feature)
        verification = verify_fields(feature, args.qa_field)
        r6 = evaluate_r6(feature, args.qa_field)
        if not verification["remote_links_status_present"]:
            missing_provenance.append(str(feature.get("key") or path.stem))
        r1 = evaluate_r1(
            feature.get("remote_links") or fields.get("remote_links"),
            remote_links_status(feature),
            verification["comments_available"],
            description_available="description" in fields,
        )
        if "description" not in fields:
            r2 = {
                "status": "unknown",
                "template_status": "unknown",
                "sections_absent": [],
                "sections_placeholder": [],
                "unfilled_sections": [],
                "unfilled_count": 0,
            }
        else:
            # Flattens ADF objects; string descriptions pass through.
            r2 = evaluate_r2(fields.get("description"))
        # Kind -- not project -- decides what may be scored, so this is correct
        # for an OCPSTRAT Feature, a team Epic, a Story, a Bug, or an issue
        # type from a Jira instance this code has never seen.
        kind = classify_issue_kind(feature)
        out.append(
            {
                "key": feature.get("key") or path.stem,
                "project": project_key(feature.get("key") or path.stem),
                "issue_type": _issue_type_name(feature) or None,
                "kind": kind,
                "not_applicable_checks": not_applicable_checks(kind),
                "fields_verification": verification,
                "R1": apply_kind_applicability(kind, "R1", r1),
                "R2": apply_kind_applicability(kind, "R2", r2),
                "R6": apply_kind_applicability(kind, "R6", r6),
            }
        )
    # Scope composition, so a report can say "18 Features, 7 Epics, 2 Bugs"
    # instead of silently presenting mixed kinds as if they were all Features.
    kind_counts: dict[str, int] = {}
    project_counts: dict[str, int] = {}
    for entry in out:
        kind_counts[entry["kind"]] = kind_counts.get(entry["kind"], 0) + 1
        proj = entry.get("project") or "UNKNOWN"
        project_counts[proj] = project_counts.get(proj, 0) + 1
    payload = {
        "features": out,
        "scope": {
            "kinds": dict(sorted(kind_counts.items())),
            "projects": dict(sorted(project_counts.items())),
            "mixed_kinds": len(kind_counts) > 1,
        },
        "provenance": {
            "features_total": len(out),
            "remote_links_status_missing": missing_provenance,
            "deterministic": not missing_provenance,
        },
    }
    json.dump(payload, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if missing_provenance and args.strict_provenance:
        sys.stderr.write(
            f"ERROR: {len(missing_provenance)} feature payload(s) lack "
            f"'{REMOTE_LINKS_STATUS_KEY}'. The fetch layer must stamp it so R1 is "
            "reproducible. Re-fetch before scoring.\n"
        )
        return 2
    return 0


def _cmd_work_progress(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.items).read_text())
    items = data.get("work_items") if isinstance(data, dict) else data
    complete = bool(data.get("traversal_complete")) if isinstance(data, dict) else False
    progress = summarize_work_items(items, traversal_complete=complete)
    epic_progress = epic_rollup(items, traversal_complete=complete)
    result = {
        "R5": progress,
        "epic_progress": epic_progress,
        "epic_breakdown": {
            key: format_work_breakdown(row) for key, row in epic_progress.items()
        },
        "breakdown": format_work_breakdown(progress),
    }
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def _cmd_applicability(args: argparse.Namespace) -> int:
    """Which checks apply to an issue kind / issue type.

    Lets the skill ask "what can I legitimately score on this issue?" for any
    project and any issue type, instead of assuming an OCPSTRAT Feature.
    """
    kind = args.kind if args.kind else classify_issue_kind(args.type)
    if kind not in CHECK_APPLICABILITY:
        kind = "unknown"
    json.dump(
        {
            "issue_type": args.type,
            "kind": kind,
            "applies": applicable_checks(kind, include_conditional=False),
            "conditional": [
                c for c in ALL_CHECKS if check_applicability(kind, c) == _A_COND
            ],
            "not_applicable": not_applicable_checks(kind),
            "applicability": {c: check_applicability(kind, c) for c in ALL_CHECKS},
        },
        sys.stdout,
        indent=2,
    )
    sys.stdout.write("\n")
    return 0


def _cmd_derive_projects(args: argparse.Namespace) -> int:
    """Discover Epic projects from traversal output -- no project key needed."""
    data = json.loads(Path(args.items).read_text())
    items = data.get("work_items") if isinstance(data, dict) else data
    doc_projects = [p for p in (args.doc_projects or "").split(",") if p.strip()]
    exclude = [p for p in (args.exclude or "").split(",") if p.strip()]
    projects = derive_epic_projects(
        items,
        doc_projects=doc_projects or None,
        exclude_projects=exclude or None,
    )
    json.dump({"epic_projects": projects}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def _cmd_bugs_board(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.issues).read_text())
    issues = data.get("issues") if isinstance(data, dict) else data
    json.dump({"bugs_board": bugs_board(issues)}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    previous = json.loads(Path(args.previous).read_text())
    current = json.loads(Path(args.current).read_text())
    json.dump({"changes": diff_reports(previous, current)}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def _cmd_saturation(args: argparse.Namespace) -> int:
    report = json.loads(Path(args.report).read_text())
    features: list[dict[str, Any]] = []
    for team in (report.get("teams") or {}).values():
        features.extend(team.get("features") or [])
    if report.get("feature"):
        features.append(report["feature"])
    # Default to the run's own record; --sippy-attempted overrides it.
    sippy = bool(report.get("sippy_attempted")) or bool(args.sippy_attempted)
    flags = saturation_flags(features, sippy_attempted=sippy)
    json.dump({"calibration_flags": flags, "sippy_attempted": sippy}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def _cmd_selftest(_: argparse.Namespace) -> int:
    assert is_quality_item("QE: e2e tests for PSA") is True
    assert is_quality_item("Update latest container image") is False
    assert is_quality_item("Implement special handling") is False
    assert is_quality_item("Add automation for builds") is True
    assert is_quality_item("run tests nightly") is True
    assert component_matches(["Networking"], "networking") is True
    assert component_matches(["Networking"], "storage") is False
    sample = {"fields": {"summary": "x"}}
    v = verify_fields(sample, "customfield_10470")
    assert v["qa_contact_field_fetched"] is False
    r6 = evaluate_r6(sample, "customfield_10470")
    assert r6["qa_contact_status"] == "unfetched"
    # R9 sizing: Size field t-shirt value counts as sized
    sized = evaluate_r9_sizing(
        {"fields": {"customfield_10795": {"value": "L"}}},
        description="",
    )
    assert sized["status"] == "pass"
    assert sized["size_value"] == "L"
    unsized = evaluate_r9_sizing({"fields": {"customfield_10795": None}}, description="")
    assert unsized["status"] == "fail"
    size_missing = evaluate_r9_sizing({"fields": {"summary": "x"}}, description=None)
    assert size_missing["status"] == "unknown"
    # R1 ordered title: "Plan for test" alone is not a plan link.
    # Pass "ok" explicitly: these assert the *confirmed-fetch* outcome, so they
    # must not rely on the default, which fails closed to Unknown by design.
    r1_bad = evaluate_r1(
        [{"title": "Plan for test", "url": "https://example.com/x"}], "ok"
    )
    assert r1_bad["plan_status"] == "missing"
    r1_ok = evaluate_r1([{"title": "Test Plan — PSA", "url": "https://example.com/x"}])
    assert r1_ok["plan_status"] == "linked"
    r1_url = evaluate_r1(
        [{"title": "doc", "url": "https://docs.example.com/test-plan/foo"}]
    )
    assert r1_url["plan_status"] == "linked"
    # Ranking-bot Jira Plans URL must not count as a test plan
    r1_rank = evaluate_r1(
        [
            {
                "title": "Ranked Features view",
                "url": "https://redhat.atlassian.net/jira/plans/2018/scenarios/2018/timeline",
            }
        ],
        "ok",
    )
    assert r1_rank["plan_status"] == "missing"
    r1_nodesc = evaluate_r1([], "ok", True, description_available=False)
    assert r1_nodesc["plan_status"] == "unknown"

    # --- Determinism / provenance regression -------------------------------
    # Absent remote_links_status must read as unconfirmed, never as "ok".
    # Two runs over identical data previously disagreed on every R1 because
    # this defaulted to "ok" and produced a confirmed ❌ Missing.
    assert remote_links_status({"key": "X"}) == "unavailable"
    assert remote_links_status({"remote_links_status": "ok"}) == "ok"
    assert remote_links_status({"remote_links_status": "OK"}) == "ok"
    assert remote_links_status({"remote_links_status": "unavailable"}) == "unavailable"
    assert remote_links_status({"remote_links_status": ""}) == "unavailable"
    assert remote_links_status({"remote_links_status": "weird"}) == "unavailable"
    assert remote_links_status({"fields": {"remote_links_status": "ok"}}) == "ok"
    assert has_remote_links_provenance({"key": "X"}) is False
    assert has_remote_links_provenance({"remote_links_status": "ok"}) is True
    # Default argument must fail closed to Unknown, not Missing
    assert evaluate_r1([])["plan_status"] == "unknown"
    assert evaluate_r1([], "ok")["plan_status"] == "missing"
    assert evaluate_r1([], "unavailable")["plan_status"] == "unknown"
    # A real plan link wins regardless of provenance
    assert (
        evaluate_r1([{"title": "Test Plan", "url": "https://e/x"}])["plan_status"]
        == "linked"
    )
    # verify-fields reports the gap so the run can be rejected before scoring
    complete_fields: dict[str, Any] = {f: None for f in REQUIRED_CORE_FIELDS}
    complete_fields["customfield_10470"] = None
    no_prov = verify_fields(
        {"fields": complete_fields},
        "customfield_10470",
        require_comment=False,
    )
    assert no_prov["remote_links_status_present"] is False
    assert no_prov["remote_links_status"] == "unavailable"
    # Provenance must NOT be reported as a missing Jira field
    assert REMOTE_LINKS_STATUS_KEY not in no_prov["fields_missing"]
    assert no_prov["fields_missing"] == [], no_prov

    # --- R4 traversal must fail closed -------------------------------------
    # An unreported traversal is unconfirmed, so it is never "complete". This
    # is the regression that let an Epic expansion silently never run and
    # still report work_items_count: 0 as a definitive ❌ None.
    t_unrun = evaluate_r4_traversal([], epics_traversed=0)
    assert t_unrun["status"] == "unknown", t_unrun
    assert t_unrun["traversal_complete"] is False, t_unrun
    # A search that ran and legitimately found nothing IS complete.
    t_empty = evaluate_r4_traversal([], epics_traversed=0, child_searches_attempted=1)
    assert t_empty["status"] == "none", t_empty
    assert t_empty["traversal_complete"] is True, t_empty
    t_fail = evaluate_r4_traversal([], searches_failed=1, child_searches_attempted=1)
    assert t_fail["status"] == "unknown", t_fail
    assert t_fail["traversal_complete"] is False
    t_cap = evaluate_r4_traversal(
        [{"key": "CORENET-1"}],
        epics_traversed=20,
        epics_skipped=3,
        child_searches_attempted=21,
    )
    assert t_cap["status"] == "found_incomplete"
    assert t_cap["traversal_complete"] is False
    t_ok = evaluate_r4_traversal(
        [{"key": "CORENET-1", "epic": "CORENET-7289", "level": 2}],
        epics_traversed=1,
        child_searches_attempted=2,
    )
    assert t_ok["status"] == "found" and t_ok["traversal_complete"] is True
    assert t_ok["grandchildren_count"] == 1
    # Level-1 children found via `parent = <issue-key>` are NOT grandchildren.
    t_lvl1 = evaluate_r4_traversal(
        [{"key": "X-1", "parent": "FEAT-1", "level": 1},
         {"key": "X-2", "parent": "FEAT-1", "level": 1}],
        child_searches_attempted=1,
    )
    assert t_lvl1["grandchildren_count"] == 0, t_lvl1
    assert t_lvl1["work_items_count"] == 2

    # --- R5 breakdown (the manual weekly-update format) --------------------
    items = (
        [{"key": f"D{i}", "status": "Closed", "epic": "CORENET-7289"} for i in range(12)]
        + [{"key": f"P{i}", "status": "In Progress", "epic": "CORENET-7289"} for i in range(5)]
        + [{"key": f"N{i}", "status": "New", "epic": "CORENET-7289"} for i in range(2)]
    )
    prog = summarize_work_items(items, traversal_complete=True)
    assert prog["done"] == 12 and prog["in_progress"] == 5
    assert prog["not_started"] == 2 and prog["blocked"] == 0
    assert prog["total"] == 19 and prog["completion_pct"] == 63, prog
    assert prog["status"] == "in_progress"
    assert format_work_breakdown(prog) == (
        "12/19 done (63%) · 5 in progress · 0 blocked · 2 not started"
    ), format_work_breakdown(prog)
    # Unspecified traversal is not definitive
    assert summarize_work_items(items)["completion_definitive"] is False
    assert "sample" in format_work_breakdown(summarize_work_items(items))
    # Blocked work is never "done"
    blocked = summarize_work_items([{"key": "B", "status": "Blocked"}], True)
    assert blocked["blocked"] == 1 and blocked["status"] == "in_progress"
    # Unrecognized status is surfaced, not dropped
    odd = summarize_work_items([{"key": "O", "status": "Wat"}], True)
    assert odd["unknown"] == 1 and odd["completion_definitive"] is False
    # Dict-shaped status (raw Jira field) classifies correctly
    assert classify_work_status({"name": "Closed"}) == "done"
    assert classify_work_status({"name": "Code Review"}) == "in_progress"
    assert classify_work_status("Backlog") == "not_started"
    assert classify_work_status(None) == "unknown"
    rollup = epic_rollup(items, traversal_complete=True)
    assert rollup["CORENET-7289"]["total"] == 19
    assert rollup["CORENET-7289"]["done"] == 12
    assert format_work_breakdown(summarize_work_items([], True)) == "no work items"
    # An Epic row with every status recognized and a complete traversal must
    # carry NO caveat. Previously epic_rollup hardcoded completeness and then
    # dropped completion_definitive, so every row read "(not definitive —
    # unrecognized statuses)" and readers learned to ignore the caveat.
    clean_row = epic_rollup(items, traversal_complete=True)["CORENET-7289"]
    assert clean_row["completion_definitive"] is True, clean_row
    assert "not definitive" not in format_work_breakdown(clean_row)
    assert "sample" not in format_work_breakdown(clean_row)
    # ...and a truncated traversal must say so on the Epic row too.
    trunc_row = epic_rollup(items, traversal_complete=False)["CORENET-7289"]
    assert trunc_row["completion_definitive"] is False
    assert "sample — traversal incomplete" in format_work_breakdown(trunc_row)
    # An unrecognized status still earns the real caveat.
    odd_row = epic_rollup(
        [{"key": "O", "status": "Wat", "epic": "E-1"}], traversal_complete=True
    )["E-1"]
    assert "not definitive" in format_work_breakdown(odd_row)

    # --- Bugs board --------------------------------------------------------
    board = bugs_board(
        [
            {"fields": {"status": {"name": "New"}, "priority": {"name": "Critical"},
                        "release_blocker": {"value": "Approved"}}},
            {"fields": {"status": {"name": "POST"}, "priority": {"name": "Major"}}},
            {"fields": {"status": {"name": "ON_QA"}, "priority": {"name": "Minor"}}},
            {"fields": {"status": {"name": "Closed"}, "priority": {"name": "Critical"}}},
        ]
    )
    assert board["release_blocker"] == 1, board
    assert board["critical_major"] == 3, board
    assert board["post"] == 1 and board["on_qa"] == 1, board
    assert board["open_bugs"] == 3, board
    assert board["total"] == 4

    # --- Trend diff --------------------------------------------------------
    prev_report = {
        "generated": "2026-11-23T06:37:00Z",
        "teams": {
            "networking": {
                "features": [
                    {"key": "A", "verdict": "partial",
                     "checks": {"R4": {"work_items_count": 4}}},
                    {"key": "B", "verdict": "critical", "checks": {}},
                ]
            }
        },
    }
    curr_report = {
        "generated": "2026-11-25T09:34:00Z",
        "teams": {
            "networking": {
                "features": [
                    {"key": "A", "verdict": "critical",
                     "checks": {"R4": {"work_items_count": 27}}},
                    {"key": "C", "verdict": "ready", "checks": {}},
                ]
            }
        },
    }
    changes = diff_reports(prev_report, curr_report)
    assert changes["features_added"] == ["C"], changes
    assert changes["features_removed"] == ["B"], changes
    assert changes["scope_changed"] is True
    assert changes["verdict_changes"] == [
        {"key": "A", "from": "partial", "to": "critical"}
    ], changes
    assert changes["work_item_changes"] == [{"key": "A", "from": 4, "to": 27}], changes
    # R2: all headings with TBD bodies → unfilled, not filled
    tbd_desc = "\n".join(f"h3. *{s}*\nTBD\n" for s in EXPECTED_SECTIONS)
    r2 = evaluate_r2(tbd_desc)
    assert r2["template_status"] == "unfilled"
    assert r2["unfilled_count"] == 7
    # R2: prose mention of another section must not steal the heading match
    prose_trap = (
        "h3. *Feature Overview*\nSee Requirements for limits.\n"
        "h3. *Goals*\nShip the feature.\n"
        "h3. *Requirements*\nTBD\n"
        "h3. *Use Cases*\nUsers install the operator.\n"
        "h3. *Deployment Considerations*\nStandard.\n"
        "h3. *Interoperability*\nNone.\n"
        "h3. *Customer Considerations*\nSupportable.\n"
    )
    r2_trap = evaluate_r2(prose_trap)
    assert "Requirements" in r2_trap["sections_placeholder"]
    assert r2_trap["template_status"] in ("partial", "unfilled")
    # R2: nested subsection content must count as filled
    nested = (
        "h3. *Feature Overview*\nOverview text.\n"
        "h3. *Goals*\nh4. Scope\nImplemented behavior.\n"
        "h3. *Requirements*\nMust work on AWS.\n"
        "h3. *Use Cases*\nInstall and upgrade.\n"
        "h3. *Deployment Considerations*\nHA.\n"
        "h3. *Interoperability*\nOVN.\n"
        "h3. *Customer Considerations*\nDocumented.\n"
    )
    r2_nested = evaluate_r2(nested)
    assert r2_nested["template_status"] == "filled", r2_nested
    # R2: bold-only section labels (no h2./##) are common on OCPSTRAT
    bold_only = (
        "*Feature Overview*\nOverview text.\n"
        "*Goals*\nShip it.\n"
        "*Requirements*\nMust work.\n"
        "*Use Cases*\nInstall.\n"
        "*Deployment Considerations*\nHA.\n"
        "*Interoperability*\nOVN.\n"
        "*Customer Considerations*\nSupportable.\n"
    )
    r2_bold = evaluate_r2(bold_only)
    assert r2_bold["template_status"] == "filled", r2_bold
    assert not r2_bold["sections_absent"], r2_bold
    # R2: "n/a" inside substantive prose is not a placeholder line
    na_prose = (
        "h3. *Feature Overview*\nAuthentication/authorization uses existing RBAC.\n"
        "h3. *Goals*\nSecure access.\n"
        "h3. *Requirements*\nUse platform RBAC.\n"
        "h3. *Use Cases*\nAdmin grants access.\n"
        "h3. *Deployment Considerations*\nNone special.\n"
        "h3. *Interoperability*\nWorks with SSO.\n"
        "h3. *Customer Considerations*\nNo new IAM.\n"
    )
    r2_na = evaluate_r2(na_prose)
    assert r2_na["template_status"] == "filled", r2_na
    # R2: ADF object description flattens instead of TypeError
    adf = {
        "type": "doc",
        "content": [
            {
                "type": "heading",
                "attrs": {"level": 3},
                "content": [{"type": "text", "text": "Feature Overview"}],
            },
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": "ADF overview body"}],
            },
        ],
    }
    r2_adf = evaluate_r2(adf)
    assert "Feature Overview" not in (r2_adf.get("sections_absent") or []), r2_adf
    # Saturation: dedupe multi-component + ignore not_assessed
    feats = []
    for i in range(10):
        feats.append({"key": f"K{i}", "checks": {"R6": {"status": "empty"}}})
        feats.append({"key": f"K{i}", "checks": {"R6": {"status": "empty"}}})  # dupe team
    feats.append({"key": "Z", "verdict": "not_assessed", "checks": {}})
    flags = saturation_flags(feats)
    assert any("R6" in f and "10 features" in f for f in flags)
    # N/A is not a finding: a pure-Epic scan marks every Feature-shaped check
    # not_applicable by design, and flagging that put five false CALIBRATION
    # alarms above the Release Summary.
    na_feats = [
        {"key": f"E{i}", "verdict": "partial",
         "checks": {"R2": {"status": "not_applicable"}, "R13": {"status": "na"}}}
        for i in range(12)
    ]
    assert saturation_flags(na_feats) == [], saturation_flags(na_feats)
    # R10 saturation is suppressed unless Sippy was actually queried.
    r10_feats = [
        {"key": f"F{i}", "verdict": "partial", "checks": {"R10": {"status": "unknown"}}}
        for i in range(12)
    ]
    assert saturation_flags(r10_feats) == [], saturation_flags(r10_feats)
    assert any("R10" in f for f in saturation_flags(r10_feats, sippy_attempted=True))

    # --- Project-agnostic: no hardcoded project keys -------------------------
    assert project_key("CORENET-7289") == "CORENET"
    assert project_key("OCPSTRAT-2962") == "OCPSTRAT"
    # A project this code has never seen must work identically.
    assert project_key("MADEUP9_X-1") == "MADEUP9_X"
    assert project_key("not-a-key") is None
    assert project_key(None) is None
    assert project_key(12345) is None

    # --- Issue-kind classification across all layers -------------------------
    assert classify_issue_kind("Feature") == "feature"
    assert classify_issue_kind("Epic") == "epic"
    assert classify_issue_kind("Story") == "story"
    assert classify_issue_kind("Task") == "story"
    assert classify_issue_kind("Bug") == "bug"
    assert classify_issue_kind("Sub-task") == "subtask"
    assert classify_issue_kind("Initiative") == "initiative"
    assert classify_issue_kind("Outcome") == "initiative"
    assert classify_issue_kind("Market Problem") == "feature"
    assert classify_issue_kind("Document") == "documentation"
    # Instance-specific variants must not fall through to "unknown".
    assert classify_issue_kind("Delivery Epic") == "epic"
    assert classify_issue_kind("Feature (Product)") == "feature"
    # A compound name must match its longest token, not a shorter one it
    # contains: "Sub-task (Dev)" is a subtask, never a story via "task".
    assert classify_issue_kind("Sub-task (Dev)") == "subtask"
    assert classify_issue_kind("Sub Task - QE") == "subtask"
    assert classify_issue_kind("Feature Request (New)") == "feature"
    # Nested Jira shapes.
    assert classify_issue_kind({"issuetype": {"name": "Epic"}}) == "epic"
    assert classify_issue_kind({"fields": {"issuetype": {"name": "Bug"}}}) == "bug"
    assert classify_issue_kind({"type": "Story"}) == "story"
    # Genuinely unknown stays unknown -- and unknown is never scored as a gap.
    assert classify_issue_kind("Wibble") == "unknown"
    assert classify_issue_kind({}) == "unknown"
    assert not_applicable_checks("unknown") == []
    assert applicable_checks("unknown", include_conditional=False) == []

    # --- Applicability matrix ------------------------------------------------
    # Feature-shaped checks must be N/A (never ❌) on an Epic.
    for na in ("R2", "R3", "R7", "R9", "R13"):
        assert check_applicability("epic", na) == _A_NO, na
        assert na in not_applicable_checks("epic")
    # Work tracking does apply to an Epic.
    for yes in ("R4", "R5", "R8", "R11"):
        assert check_applicability("epic", yes) == _A_YES, yes
    # Every kind covers all 13 checks with a legal value.
    for kind in KNOWN_ISSUE_KINDS:
        table = CHECK_APPLICABILITY[kind]
        assert set(table) == set(ALL_CHECKS), kind
        assert set(table.values()) <= {_A_YES, _A_COND, _A_NO}, kind
        assert (
            sorted(
                applicable_checks(kind) + not_applicable_checks(kind),
                key=lambda c: int(c[1:]),
            )
            == list(ALL_CHECKS)
        ), kind
    # A Feature is the only kind where everything is unconditionally scored.
    assert applicable_checks("feature", include_conditional=False) == list(ALL_CHECKS)
    assert not_applicable_checks("feature") == []

    # --- Kind gating of raw results (no ❌ outside a check's own shape) ------
    gap = {"status": "missing", "detail": "keep me"}
    # Feature: R1 applies, so a confirmed gap survives untouched.
    feat_r1 = apply_kind_applicability("feature", "R1", gap)
    assert feat_r1["status"] == "missing"
    assert feat_r1["applicability"] == _A_YES
    assert feat_r1["detail"] == "keep me"
    # Epic: R2 is Feature-shaped -> N/A, never a gap.
    epic_r2 = apply_kind_applicability("epic", "R2", {"status": "unfilled"})
    assert epic_r2["status"] == "not_applicable"
    assert "R2" in epic_r2["reason"] and "epic" in epic_r2["reason"]
    # Epic: R1 is conditional -> a gap is downgraded to Unknown, not ❌.
    epic_r1 = apply_kind_applicability("epic", "R1", gap)
    assert epic_r1["status"] == "unknown"
    assert epic_r1["downgraded_from"] == "missing"
    # Conditional downgrade only touches gap statuses, never good news.
    assert apply_kind_applicability("epic", "R1", {"status": "linked"})["status"] == "linked"
    assert apply_kind_applicability("bug", "R6", {"status": "assigned"})["status"] == "assigned"
    # Unknown kind is fully conditional: it can never produce a gap.
    for check in ALL_CHECKS:
        got = apply_kind_applicability("unknown", check, {"status": "missing"})
        assert got["status"] == "unknown", check
    # Story / Bug / Sub-task must not be scored on Feature-shaped checks.
    for kind in ("story", "bug", "subtask"):
        for check in ALL_CHECKS:
            got = apply_kind_applicability(kind, check, {"status": "missing"})
            assert got["status"] in ("not_applicable", "unknown", "missing"), (kind, check)
            if check_applicability(kind, check) != _A_YES:
                assert got["status"] != "missing", (kind, check)
    # A null result is tolerated rather than crashing the run -- and it must
    # say Unknown out loud. Returning a statusless dict degraded silently:
    # saturation skipped it and renderers blanked the cell.
    null_r5 = apply_kind_applicability("epic", "R5", None)
    assert null_r5["status"] == "unknown", null_r5
    assert null_r5["applicability"] == _A_YES
    assert apply_kind_applicability("epic", "R5", {})["status"] == "unknown"
    # ...and a null result on a not-applicable pair still renders N/A cleanly.
    assert apply_kind_applicability("epic", "R2", None)["status"] == "not_applicable"

    # --- Documentation items: configurable, not OSDOCS-hardcoded -------------
    assert is_documentation_item({"key": "OSDOCS-1", "issuetype": {"name": "Epic"}})
    assert not is_documentation_item({"key": "CORENET-1", "issuetype": {"name": "Epic"}})
    # A different instance tracking docs in its own project.
    assert is_documentation_item(
        {"key": "MYDOCS-5", "issuetype": {"name": "Epic"}}, doc_projects=["MYDOCS"]
    )
    # ...and once overridden, OSDOCS is no longer special by project.
    assert not is_documentation_item(
        {"key": "OSDOCS-1", "issuetype": {"name": "Epic"}}, doc_projects=["MYDOCS"]
    )
    # Type-based detection works with no project list at all.
    assert is_documentation_item({"key": "ZZ-1", "issuetype": {"name": "Documentation"}})

    # --- Epic-project auto-discovery (removes the need to name a project) ----
    traversed = [
        {"key": "CORENET-7289", "issuetype": {"name": "Epic"}},
        {"key": "CORENET-7482", "issuetype": {"name": "Epic"}},
        {"key": "SDN-100", "issuetype": {"name": "Epic"}},
        {"key": "OSDOCS-20703", "issuetype": {"name": "Epic"}},
        {"key": "CORENET-9", "issuetype": {"name": "Story"}},
    ]
    assert derive_epic_projects(traversed) == ["CORENET", "SDN"]
    assert derive_epic_projects(traversed, exclude_projects=["SDN"]) == ["CORENET"]
    assert derive_epic_projects([]) == []
    assert derive_epic_projects(None) == []
    # Malformed entries must not crash discovery.
    assert derive_epic_projects([None, "x", {"key": None}]) == []

    # --- Rollup groups by any hierarchy field, not just "epic" ---------------
    generic = [
        {"key": "A-1", "status": "Closed", "parent": "WHATEVER-1"},
        {"key": "A-2", "status": "In Progress", "parent": {"key": "WHATEVER-1"}},
        {"key": "A-3", "status": "New"},
    ]
    roll = epic_rollup(generic)
    assert roll["WHATEVER-1"]["total"] == 2, roll
    assert roll["WHATEVER-1"]["done"] == 1, roll
    assert roll["_direct"]["total"] == 1, roll
    # "epic" still wins when both are present, so existing callers are stable.
    assert epic_rollup([{"key": "A", "status": "Closed", "epic": "E-1", "parent": "P-1"}])[
        "E-1"
    ]["total"] == 1

    # --- Deterministic verdict rollup ---------------------------------------
    # Clean Feature: no failures, no unknowns -> READY.
    ready = compute_verdict(
        {"kind": "feature", "priority": "Major",
         "checks": {c: {"status": "linked"} for c in ALL_CHECKS}}
    )
    assert ready["verdict"] == "ready", ready
    assert len(ready["scored_checks"]) == 13
    # A lone Unknown blocks READY -- it must fall to PARTIAL, never through.
    lone_unknown = compute_verdict(
        {"kind": "feature", "priority": "Major",
         "checks": {**{c: {"status": "linked"} for c in ALL_CHECKS},
                    "R13": {"status": "unknown"}}}
    )
    assert lone_unknown["verdict"] == "partial", lone_unknown
    # Critical + confirmed missing test plan -> CRITICAL.
    crit = compute_verdict(
        {"kind": "feature", "priority": "Critical",
         "checks": {"R1": {"status": "missing"}, "R4": {"status": "found"}}}
    )
    assert crit["verdict"] == "critical", crit
    assert crit["critical_trip_checks"] == ["R1"]
    # Same gap on an Epic, where R1 is only conditional, must NOT trip
    # Critical -- a conditional miss is Unknown, not a confirmed gap.
    epic_crit = compute_verdict(
        {"kind": "epic", "priority": "Critical",
         "checks": {"R1": {"status": "missing"}, "R4": {"status": "found"}}}
    )
    assert epic_crit["verdict"] == "partial", epic_crit
    assert epic_crit["critical_trip_checks"] == []
    # N/A never enters a denominator.
    epic_na = compute_verdict(
        {"kind": "epic", "priority": "Major",
         "checks": {"R2": {"status": "not_applicable"}, "R4": {"status": "found"},
                    "R5": {"status": "all_done"}, "R8": {"status": "found"},
                    "R11": {"status": "evidence"}}}
    )
    assert "R2" not in epic_na["scored_checks"], epic_na
    assert "R2" in epic_na["checks_not_applicable"]
    assert epic_na["verdict"] == "ready", epic_na
    # Four hard failures -> AT RISK (non-Critical priority).
    at_risk = compute_verdict(
        {"kind": "feature", "priority": "Minor",
         "checks": {"R2": {"status": "unfilled"}, "R3": {"status": "empty"},
                    "R11": {"status": "no_prs"}, "R12": {"status": "missing"}}}
    )
    assert at_risk["verdict"] == "at_risk", at_risk
    # Verdict rollup over a whole sidecar, including summary buckets.
    rep = {
        "teams": {
            "networking": {
                "features": [
                    {"key": "A", "kind": "feature", "priority": "Critical",
                     "verdict": "ready", "checks": {"R6": {"status": "empty"}}},
                    {"key": "B", "kind": "epic", "priority": "Major",
                     "checks": {"R4": {"status": "found"}}},
                ]
            }
        }
    }
    applied = apply_verdicts(rep)
    assert applied["counts"]["critical"] == 1, applied
    assert applied["total"] == 2
    assert applied["verdicts_changed"] == [
        {"key": "A", "from": "ready", "to": "critical"}
    ], applied
    assert rep["summary"]["total"] == 2 and rep["summary"]["critical"] == 1

    print("selftest ok")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_verify = sub.add_parser("verify-fields")
    p_verify.add_argument("--feature", required=True)
    p_verify.add_argument("--qa-field", default="customfield_10470")
    p_verify.add_argument("--no-comment", action="store_true")
    p_verify.add_argument("--strict", action="store_true")
    p_verify.set_defaults(func=_cmd_verify)

    p_eval = sub.add_parser("evaluate")
    p_eval.add_argument("--features-dir", required=True)
    p_eval.add_argument("--qa-field", default="customfield_10470")
    p_eval.add_argument(
        "--strict-provenance",
        action="store_true",
        help="Exit 2 when any payload lacks remote_links_status (R1 not reproducible)",
    )
    p_eval.set_defaults(func=_cmd_evaluate)

    p_sat = sub.add_parser("saturation")
    p_sat.add_argument("--report", required=True)
    p_sat.add_argument(
        "--sippy-attempted",
        action="store_true",
        help="Sippy was actually queried; without it R10 saturation is suppressed",
    )
    p_sat.set_defaults(func=_cmd_saturation)

    p_verdict = sub.add_parser("verdict")
    p_verdict.add_argument("--report", required=True)
    p_verdict.add_argument(
        "--in-place",
        action="store_true",
        help="Rewrite the sidecar with recomputed verdicts and summary buckets",
    )
    p_verdict.set_defaults(func=_cmd_verdict)

    p_wp = sub.add_parser("work-progress")
    p_wp.add_argument("--items", required=True)
    p_wp.set_defaults(func=_cmd_work_progress)

    p_bugs = sub.add_parser("bugs-board")
    p_bugs.add_argument("--issues", required=True)
    p_bugs.set_defaults(func=_cmd_bugs_board)

    p_diff = sub.add_parser("diff")
    p_diff.add_argument("--previous", required=True)
    p_diff.add_argument("--current", required=True)
    p_diff.set_defaults(func=_cmd_diff)

    p_appl = sub.add_parser("applicability")
    p_appl.add_argument(
        "--type", default="", help='Jira issue type name, e.g. "Epic", "Story", "Feature"'
    )
    p_appl.add_argument(
        "--kind",
        default="",
        choices=("", *KNOWN_ISSUE_KINDS),
        help="Override the derived kind",
    )
    p_appl.set_defaults(func=_cmd_applicability)

    p_dp = sub.add_parser("derive-projects")
    p_dp.add_argument("--items", required=True)
    p_dp.add_argument("--doc-projects", default="", help="Comma-separated doc projects")
    p_dp.add_argument("--exclude", default="", help="Comma-separated projects to skip")
    p_dp.set_defaults(func=_cmd_derive_projects)

    p_test = sub.add_parser("selftest")
    p_test.set_defaults(func=_cmd_selftest)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
