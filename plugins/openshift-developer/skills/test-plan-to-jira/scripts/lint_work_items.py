#!/usr/bin/env python3
"""Lint draft Jira work items derived from a test plan.

Catches the generic shapes that make a work item impossible to size, assign, or
close: category-heading summaries ("Functional validation test coverage —
openshift/origin"), summaries with no feature-specific anchor, tautological
acceptance criteria ("tests are written"), and drafts missing a target path,
plan reference, or source line.

This is a floor, not the bar: the skill must also apply the rubric's judgment
checks (transplant, pick-up, close, single-PR) in references/work-item-rubric.md.

Usage:
    lint_work_items.py <drafts.json>

Input: JSON list of objects with keys
    slug, summary, description, acceptance_criteria (list), target_paths (list),
    plan_refs (list)

Output: JSON report on stdout. Exit 0 when there are no errors, 1 when any
error is found, 2 when the input cannot be read.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

MAX_SUMMARY_CHARS = 100
MIN_SUMMARY_WORDS = 4
MAX_SUMMARY_WORDS = 12

STOPWORDS = {
    "a", "an", "and", "as", "at", "by", "for", "from", "in", "into", "is", "of",
    "on", "or", "the", "to", "via", "with", "all", "new", "existing",
}

# Words that carry no feature-specific meaning on their own. A summary built
# only from these (plus stopwords and repo names) could be pasted onto any
# feature unchanged.
GENERIC_VOCAB = {
    "add", "adds", "write", "create", "implement", "complete", "perform",
    "execute", "run", "update", "verify", "ensure", "validate", "support",
    "test", "tests", "testing", "tested", "coverage", "validation", "case",
    "cases", "scenario", "scenarios", "suite", "suites", "plan", "plans",
    "functional", "e2e", "end-to-end", "unit", "integration", "regression",
    "upgrade", "upgrades", "rollback", "negative", "non-functional", "nfr",
    "operational", "interoperability", "deployment", "topology", "security",
    "performance", "scale", "qe", "qa", "automation", "automated", "manual",
    "ci", "job", "jobs", "feature", "features", "work", "item", "items",
    "story", "task", "tracking", "track", "openshift", "origin", "ocp",
}

CATEGORY_WORDS = (
    r"functional(?:\s+validation)?|testing\s+and\s+validation|e2e|end-to-end|unit|"
    r"integration|regression|upgrade(?:\s*/\s*rollback)?|rollback|negative|"
    r"non-functional|nfr|operational(?:\s*/\s*day-2)?|day-2|interoperability|"
    r"deployment(?:\s*/\s*topology)?|topology|security|performance|scale|"
    r"success\s+criteria|qe|qa|automated|manual"
)

GENERIC_SUMMARY_PATTERNS = [
    (
        "category-heading",
        re.compile(rf"(?i)^\s*(?:{CATEGORY_WORDS})\s+test(?:s|ing)?\s+coverage\b"),
        "summary mirrors a plan category heading",
    ),
    (
        "category-heading",
        re.compile(r"(?i)\btest\s+coverage\s*[—–-]\s*\S+/\S+\s*$"),
        "summary is '<something> test coverage — <repo>'",
    ),
    (
        "whole-plan",
        re.compile(r"(?i)\b(?:implement|execute|complete|run)\s+(?:the\s+)?test\s+plan\b"),
        "summary tracks the whole plan in one item",
    ),
    (
        "whole-plan",
        re.compile(
            rf"(?i)^\s*(?:(?:add|write|create|implement|complete|run|execute)\s+)?(?:the\s+)?"
            rf"(?:(?:{CATEGORY_WORDS})\s+)?test(?:s|ing)?\s+(?:plan\s+)?for\s+[A-Z][A-Z0-9]+-\d+\s*$"
        ),
        "summary names only the feature key, not a deliverable",
    ),
    (
        "bare-test-verb",
        re.compile(
            rf"(?i)^\s*(?:add|write|create|implement)\s+(?:the\s+)?(?:(?:{CATEGORY_WORDS})\s+)?"
            r"(?:tests?|test\s+cases?|testing)\s*$"
        ),
        "summary is a bare 'add tests'",
    ),
]

TAUTOLOGICAL_CRITERIA = [
    re.compile(
        r"(?i)^\s*(?:all\s+)?(?:the\s+)?(?:new\s+)?(?:e2e\s+|unit\s+|integration\s+)?"
        r"tests?\s+(?:are|is|have\s+been|has\s+been)\s+"
        r"(?:written|added|created|implemented|automated|passing|green|run|executed)\.?\s*$"
    ),
    re.compile(r"(?i)^\s*(?:all\s+)?tests?\s+pass(?:es|ed)?\.?\s*$"),
    re.compile(r"(?i)\bworks?\s+as\s+expected\b"),
    re.compile(r"(?i)^\s*(?:test\s+)?coverage\s+(?:is\s+)?(?:added|increased|improved)\.?\s*$"),
    re.compile(r"(?i)^\s*(?:feature|it)\s+is\s+tested\.?\s*$"),
]

TC_ID_RE = re.compile(r"\bTC-[A-Z]+-\d+\b")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:[-.][a-z0-9]+)*$")
REPO_RE = re.compile(r"^[a-z0-9_.-]+/[a-z0-9_.-]+$", re.IGNORECASE)
WORD_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./+-]*")


def _words(text: str) -> list[str]:
    return WORD_RE.findall(text or "")


def _normalize(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s.]", " ", (text or "").casefold()).split())


def anchor_tokens(summary: str) -> list[str]:
    """Return tokens that carry feature-specific meaning.

    A token counts as an anchor when it is not a stopword, not generic test
    vocabulary, and not a bare owner/repo name.
    """
    anchors = []
    for word in _words(summary):
        low = word.casefold().strip(".")
        if not low or low in STOPWORDS or low in GENERIC_VOCAB:
            continue
        if REPO_RE.match(low):
            continue
        anchors.append(word)
    return anchors


LIST_FIELDS = ("acceptance_criteria", "target_paths", "plan_refs")
BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")


def _string_list(value: Any) -> list[str] | None:
    """Return the non-empty stripped strings in a list field, or None if the type is wrong.

    A missing field (None) counts as an empty list; any non-list value, or a list
    holding non-strings, is invalid.
    """
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return [v.strip() for v in value if v.strip()]


def description_criteria(description: str) -> list[str]:
    """Return the bullet lines under the description's 'Acceptance criteria' heading."""
    bullets: list[str] = []
    in_section = False
    for line in description.splitlines():
        if re.match(r"^\s*#+\s", line):
            in_section = bool(re.match(r"(?i)^\s*#+\s*acceptance criteria\b", line))
            continue
        if in_section:
            match = BULLET_RE.match(line)
            if match:
                bullets.append(match.group(1))
    return bullets


def is_tautological(criterion: str) -> bool:
    return any(p.search(criterion) for p in TAUTOLOGICAL_CRITERIA)


def lint_item(item: dict[str, Any]) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    slug = str(item.get("slug") or "")

    def add(rule: str, severity: str, message: str) -> None:
        findings.append({"slug": slug or "<missing>", "rule": rule, "severity": severity, "message": message})

    if not slug:
        add("slug", "error", "missing slug")
    elif not SLUG_RE.match(slug):
        add("slug", "error", f"slug '{slug}' is not kebab-case")

    summary = str(item.get("summary") or "").strip()
    if not summary:
        add("summary-empty", "error", "missing summary")
    else:
        words = _words(summary)
        if len(summary) > MAX_SUMMARY_CHARS:
            add("summary-length", "error", f"summary is {len(summary)} chars (max {MAX_SUMMARY_CHARS})")
        if len(words) < MIN_SUMMARY_WORDS:
            add("summary-length", "error", f"summary has {len(words)} words (min {MIN_SUMMARY_WORDS})")
        if len(words) > MAX_SUMMARY_WORDS:
            add("summary-length", "error", f"summary has {len(words)} words (max {MAX_SUMMARY_WORDS})")
        if re.match(r"(?i)^\s*as\s+an?\b", summary) or re.search(r"(?i)\bi\s+want\b|\bso\s+that\b", summary):
            add("summary-user-story", "error", "summary is a user story; put that in the description")
        if TC_ID_RE.search(summary):
            add("summary-scenario-id", "error", "summary contains a plan scenario ID; IDs belong in the description")
        for rule, pattern, message in GENERIC_SUMMARY_PATTERNS:
            if pattern.search(summary):
                add(rule, "error", message)
                break
        if not anchor_tokens(summary):
            add(
                "summary-no-anchor",
                "error",
                "summary has no feature-specific anchor (version path, behavior, artifact, or code symbol)",
            )

    fields: dict[str, list[str]] = {}
    invalid: set[str] = set()
    for name in LIST_FIELDS:
        values = _string_list(item.get(name))
        if values is None:
            add(f"{name.replace('_', '-')}-type", "error", f"{name} must be a list of strings")
            invalid.add(name)
        fields[name] = values or []

    targets = fields["target_paths"]
    if not targets and "target_paths" not in invalid:
        add("target-paths", "error", "no target path; name the file or artifact the change lands in")
    elif targets and all(t.upper().startswith("TBD") for t in targets):
        add("target-paths-tbd", "warning", "all target paths are TBD; flag this in the report")

    criteria = fields["acceptance_criteria"]
    if not criteria and "acceptance_criteria" not in invalid:
        add("acceptance-criteria", "error", "no acceptance criteria")
    for criterion in criteria:
        if is_tautological(criterion):
            add("criterion-tautological", "error", f"acceptance criterion is not observable: '{criterion}'")
        elif len(_words(criterion)) < 4:
            add("criterion-short", "warning", f"acceptance criterion may be too vague: '{criterion}'")

    if not fields["plan_refs"] and "plan_refs" not in invalid:
        add("plan-refs", "error", "no plan scenario or task reference")

    description = str(item.get("description") or "")
    if not description.strip():
        add("description-empty", "error", "missing description")
    else:
        if not re.search(r"(?im)^#+\s*acceptance criteria\b", description):
            add("description-criteria", "error", "description has no '## Acceptance criteria' section")
        if not re.search(r"(?i)\btest plan:\s*\S+", description):
            add("description-source", "error", "description has no 'Test plan: <link> @ <revision>' source line")
        for criterion in description_criteria(description):
            if is_tautological(criterion):
                add(
                    "description-criterion-tautological",
                    "error",
                    f"description acceptance criterion is not observable: '{criterion}'",
                )

    return findings


def lint_items(items: list[dict[str, Any]]) -> dict[str, Any]:
    findings: list[dict[str, str]] = []
    for item in items:
        findings.extend(lint_item(item))

    seen_slugs: dict[str, int] = {}
    seen_summaries: dict[str, str] = {}
    seen_criteria: dict[tuple[str, ...], str] = {}
    for item in items:
        slug = str(item.get("slug") or "<missing>")
        seen_slugs[slug] = seen_slugs.get(slug, 0) + 1
        norm = _normalize(str(item.get("summary") or ""))
        if norm:
            if norm in seen_summaries:
                findings.append({
                    "slug": slug, "rule": "duplicate-summary", "severity": "error",
                    "message": f"same summary as '{seen_summaries[norm]}'",
                })
            else:
                seen_summaries[norm] = slug
        crit = tuple(sorted(_normalize(c) for c in (_string_list(item.get("acceptance_criteria")) or [])))
        if crit:
            if crit in seen_criteria:
                findings.append({
                    "slug": slug, "rule": "duplicate-criteria", "severity": "warning",
                    "message": f"same acceptance criteria as '{seen_criteria[crit]}'; merge or differentiate",
                })
            else:
                seen_criteria[crit] = slug
    for slug, count in seen_slugs.items():
        if count > 1 and slug != "<missing>":
            findings.append({
                "slug": slug, "rule": "duplicate-slug", "severity": "error",
                "message": f"slug used by {count} drafts",
            })

    errors = sum(1 for f in findings if f["severity"] == "error")
    warnings = sum(1 for f in findings if f["severity"] == "warning")
    return {"ok": errors == 0, "items": len(items), "errors": errors, "warnings": warnings, "findings": findings}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        data = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"cannot read drafts: {exc}", file=sys.stderr)
        return 2
    if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
        print("drafts must be a JSON list of objects", file=sys.stderr)
        return 2
    report = lint_items(data)
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
