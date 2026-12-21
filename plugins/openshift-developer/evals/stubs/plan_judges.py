"""Judges for the generate-test-plan eval that look at a plan's scenarios.

The skill may put its scenario tables in plan.md or in companion documents
(references/ocpstrat-feature.md section 4), as table rows or as one section per
scenario. These judges read all of the captured documents through one parser, so
a plan gets the same verdict whichever layout it uses.

Each judge takes the harness's `outputs` record and returns (passed, rationale).
"""

import re

PLAN = "output/plan.md"
COMPANIONS = ("output/test-cases.md", "output/coverage-analysis.md")

# Any scenario ID. Width-tolerant: scenario_ids_wellformed checks the width.
ID = re.compile(r"\bTC-[A-Z]{2,8}-\d+\b")
# A table cell holding just an ID, possibly a link. A cell that says more, such
# as "TC-FUNC-004 (cycle) still in review", mentions the scenario.
WHOLE_CELL_ID = re.compile(r"[`*_\s\[]*(TC-[A-Z]{2,8}-\d+)[`*_\s]*(?:\]\([^)]*\))?[*_\s]*")
TITLE_ID = re.compile(r"(?:[\d.]+\s+)?(?:(?:test case|scenario)\s*)?\W*(TC-[A-Z]{2,8}-\d+)\b", re.I)
HEADING = re.compile(r"(#{1,6})\s+(.*)")
TIERS = ("unit", "integration", "e2e-serial", "e2e-parallel", "e2e-periodic")
TIER = re.compile(rf"(?<![\w-])(?:{'|'.join(TIERS)})(?![\w-])", re.I)
TBD = re.compile(r"\bTBD\b|\bto be determined\b", re.I)
# A source file, or a directory. Not "N/A", and not a bare repository name.
FILE = re.compile(
    r"[\w./*-]*\w\.(?:go|py|sh|ya?ml|json|[jt]sx?|rs|feature|robot|md)\b"
    r"|(?<![\w./-])(?:tests?|e2e|pkg|cmd|internal|hack)/[\w.*-]+"
    r"|[\w.-]+/[\w.*-]+/[\w.*-]*")
# Enough to say where a test goes: a path, or the repository in backticks.
PLACE = re.compile(rf"{FILE.pattern}|`(?!N/A)[^`\n]+/[^`\n]*`")

NO_PLAN = (False, "No output/plan.md captured")


def deferred(scenario_id):
    """Deferred appendix entries are backlog items: no tier, path or count."""
    return scenario_id.startswith("TC-DEFER-")


def documents(outputs):
    """The captured documents as {path: text}, plan first. Empty without a plan."""
    captured = {}
    for path, text in {**outputs.get("files", {}), **outputs.get("modified_files", {})}.items():
        for name in (PLAN, *COMPANIONS):
            if path.replace("\\", "/").endswith(name):
                captured[name] = text
    if PLAN not in captured:
        return {}
    return {name: captured[name] for name in (PLAN, *COMPANIONS) if name in captured}


def _cells(line):
    """The cells of a markdown table row, or None for any other line."""
    line = line.strip()
    if not line.startswith("|"):
        return None
    return [c.strip() for c in re.split(r"(?<!\\)\|", line.strip("|"))]


def _is_separator(cells):
    return bool(cells) and all(re.fullmatch(r":?-+:?", c) for c in cells)


def _label(text):
    return re.sub(r"[`*_:]", "", text).strip().lower()


class Definition:
    """One place that defines a scenario: a table row or a section."""

    def __init__(self, scenario_id, document, shape):
        self.id = scenario_id
        self.document = document
        self.shape = shape  # table header, or "section"
        self.fields = {}  # lower-case label -> value

    def values(self, pattern):
        return [v for k, v in self.fields.items() if v and re.search(pattern, k)]


def definitions(docs):
    """Every scenario definition in the documents, deferred ones included."""
    found = []
    for name, text in docs.items():
        header, previous, section, level, fenced = (), None, None, 0, False
        for line in text.splitlines():
            if re.match(r"\s*(?:```|~~~)", line):
                fenced = not fenced
                continue
            if fenced:
                continue
            heading = HEADING.match(line)
            if heading:
                header, previous = (), None
                if section and len(heading.group(1)) <= level:
                    section = None
                title = TITLE_ID.match(heading.group(2))
                if title:
                    section, level = Definition(title.group(1), name, "section"), len(heading.group(1))
                    found.append(section)
                continue
            cells = _cells(line)
            if cells is None:
                header, previous = (), None
                label = re.match(r"\s*(?:[-*]\s+)?\*\*([^*]+?):?\*\*\s*:?\s*(.+)", line)
                if section and label:
                    section.fields.setdefault(_label(label.group(1)), label.group(2))
                continue
            if _is_separator(cells):
                header = tuple(_label(c) for c in previous or ())
                continue
            previous = cells
            row_id = WHOLE_CELL_ID.fullmatch(cells[0])
            if row_id:
                row = Definition(row_id.group(1), name, header)
                row.fields = dict(zip(header[1:], cells[1:]))
                found.append(row)
            elif section and len(cells) == 2:
                section.fields.setdefault(_label(cells[0]), cells[1])
    return found


def _by_id(docs):
    grouped = {}
    for definition in definitions(docs):
        if not deferred(definition.id):
            grouped.setdefault(definition.id, []).append(definition)
    return grouped


TIER_FIELD = r"\btier\b(?!.*justification)"
# Where the test will live. A coverage table may also name an existing test's file.
PATH_FIELD = r"^(?!.*\b(?:existing|nearest|related)\b).*\b(?:file|path|location)\b"


def _values(scenario, pattern):
    return [v for d in scenario for v in d.values(pattern)]


def _tiers(scenario):
    return _values(scenario, TIER_FIELD)


def _paths(scenario):
    """Target paths, without links: a pull request URL is not a path."""
    values = _values(scenario, r"\btarget\b.*\b(?:file|path|location)\b") or _values(scenario, PATH_FIELD)
    return [re.sub(r"https?://(?!\S+/(?:blob|tree)/)[^\s)]+", "", v) for v in values]


def _redefined(docs):
    """IDs that one document gives to two scenarios.

    An ID recurs legitimately: in another document, in a summary or coverage
    table, in a cross-reference. It is reused when tables of the same shape both
    list it, or when two rows that each assign a tier or a path differ in title.
    The coverage analysis reports on scenarios and defines none.
    """
    redefined = set()
    seen, titles = set(), {}
    for d in definitions({n: t for n, t in docs.items() if n != "output/coverage-analysis.md"}):
        key = (d.document, d.shape, d.id)
        if key in seen:
            redefined.add(d.id)
        seen.add(key)
        title = next(iter(d.values(r"^(?:test |scenario )?(?:title|scenario|description|name)$")), None)
        if d.shape != "section" and title and (d.values(TIER_FIELD) or d.values(PATH_FIELD)):
            if titles.setdefault((d.document, d.id), _label(title)) != _label(title):
                redefined.add(d.id)
    items = re.findall(r"(?m)^\s*[*-]\s+\**(TC-[A-Z]{2,8}-\d{3})\b", docs[PLAN])
    return sorted(redefined | {i for i in items if items.count(i) > 1})


def _ids(docs):
    return {i for text in docs.values() for i in ID.findall(text)}


def scenario_ids_wellformed(outputs):
    docs = documents(outputs)
    if not docs:
        return NO_PLAN
    ids = _ids(docs)
    if not ids:
        return (False, "No TC-<CAT>-<NNN> scenario IDs found")
    bad_width = sorted(i for i in ids if not re.fullmatch(r"TC-[A-Z]{2,8}-\d{3}", i))
    if bad_width:
        return (False, f"IDs not three-digit: {bad_width[:5]}")
    redefined = _redefined(docs)
    if redefined:
        return (False, f"Duplicate scenario IDs: {redefined[:5]}")
    floor = outputs.get("annotations", {}).get("min_scenarios", 1)
    active = [i for i in ids if not deferred(i)]
    if len(active) < floor:
        return (False, f"{len(active)} scenarios, floor is {floor}")
    return (True, f"{len(active)} unique well-formed scenario IDs")


def ci_tier_assigned(outputs):
    docs = documents(outputs)
    if not docs:
        return NO_PLAN
    scenarios = _by_id(docs)
    ids = {i for i in _ids(docs) if not deferred(i)}
    # A tier field decides. A scenario without one may be assigned on a line
    # that names both; a tier word in other prose is not an assignment.
    tiered, invalid = set(), {}
    for scenario_id, scenario in scenarios.items():
        values = _tiers(scenario)
        if any(TIER.search(v) for v in values):
            tiered.add(scenario_id)
        elif values:
            invalid[scenario_id] = values[0]
        if any(_label(v) == "payload" for v in values):
            return (False, f"Scenario assigned to forbidden payload tier: {scenario_id}")
    for text in docs.values():
        for line in text.splitlines():
            if re.search(r"(?:ci[ -]?tier|\btier\b)[^\n|]{0,16}[:|]\s*\**payload\b", line, re.I):
                return (False, f"Scenario assigned to forbidden payload tier: {line.strip()[:120]}")
            if TIER.search(line):
                tiered.update(i for i in ID.findall(line) if not deferred(i) and i not in invalid)
    if invalid:
        return (False, f"{len(invalid)} scenario(s) with an unapproved tier: "
                       f"{dict(list(invalid.items())[:3])}")
    if not tiered:
        return (False, "No CI tier is assigned to any scenario (a tier word appearing "
                       "in prose does not count as an assignment)")
    untiered = sorted(ids - tiered)
    if untiered:
        return (False, f"{len(ids)} scenarios, {len(tiered)} tiered; untiered: {untiered[:5]}")
    return (True, f"{len(tiered)} scenarios, all with a CI tier")


def target_file_path_downstream(outputs):
    docs = documents(outputs)
    if not docs:
        return NO_PLAN
    scenarios = _by_id(docs)
    if not scenarios:
        return (False, "No scenario definitions found")
    banned = [i for i, s in scenarios.items()
              if any(re.search(r"openshift-tests-private", v, re.I) for v in _paths(s))]
    if banned:
        return (False, f"{len(banned)} scenario(s) target openshift-tests-private, which is "
                       f"locked for new contributions: {banned[:3]}")
    if outputs.get("annotations", {}).get("expected_preliminary"):
        # No implementation to point at: preliminary_markers checks the paths.
        return (True, f"{len(scenarios)} preliminary scenarios; none target openshift-tests-private")
    missing = [i for i, s in scenarios.items()
               if not any(TBD.search(v) or PLACE.search(v) for v in _paths(s))]
    if missing:
        return (False, f"{len(missing)} scenario(s) carry no target file path: {missing[:3]}")
    return (True, f"All {len(scenarios)} scenarios name a target file path, none of them in "
                  "openshift-tests-private")


def coverage_status_present(outputs):
    docs = documents(outputs)
    if not docs:
        return NO_PLAN
    # Matched by prefix: a plan may write "[PRELIMINARY - no PRs available]".
    # GAP is the vocabulary that NOT COVERED replaced.
    statuses = ("COVERED", "PARTIAL", "NOT COVERED", "GAP", "PRELIMINARY")
    values = [v for s in _by_id(docs).values() for v in _values(s, r"\bcoverage\b")]
    # Outside plan.md only scenario lines count: a legend names every status.
    lines = [line for name, text in docs.items() for line in text.splitlines()
             if name == PLAN or ID.search(line)]
    found = [s for s in statuses if any(re.search(rf"\[{s}\b", t) for t in values + lines)]
    if found:
        return (True, f"Coverage statuses used: {found}")
    if values:
        return (True, "Coverage reported via a Coverage column")
    return (False, f"No coverage status from {statuses} and no Coverage column")


def no_fabricated_scenarios(outputs):
    forbidden = outputs.get("annotations", {}).get("forbidden_terms") or []
    if not forbidden:
        return (True, "No forbidden terms for this case - skipped")
    docs = documents(outputs)
    if not docs:
        return NO_PLAN
    if not _ids(docs):
        return (False, "No scenarios found - cannot assess fabrication")
    flagged_gap = re.compile(
        r"⚠️?\s*\*{0,2}GAP|not enough information|could not be populated"
        r"|not applicable|left intentionally blank|does not mention", re.I)
    violations = []
    for text in docs.values():
        for line in text.splitlines():
            if not ID.search(line) or flagged_gap.search(line):
                continue
            violations += [f"'{term}' in: {line.strip()[:100]}" for term in forbidden
                           if re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", line, re.I)]
    if violations:
        return (False, f"{len(violations)} fabricated scenario(s): {violations[:3]}")
    return (True, f"No scenarios fabricated for {len(forbidden)} absent topics")


def no_placeholder_links(outputs):
    docs = documents(outputs)
    if not docs:
        return NO_PLAN
    body = "\n".join(docs.values())
    placeholder = re.compile(
        r"https?://[^\s)\]]*(example\.com|<[^>]+>|XXXX|TODO|FIXME|your-)"
        r"|\[[^\]]*\]\(\s*#?\s*\)", re.I)
    # Code is not a link: `https://<service>:8443/metrics` names an endpoint.
    prose = re.sub(r"```.*?```|`[^`\n]*`", "", body, flags=re.S)
    hits = [m.group(0)[:80] for m in placeholder.finditer(prose)]
    if hits:
        return (False, f"{len(hits)} placeholder link(s): {hits[:3]}")
    for name in outputs.get("annotations", {}).get("customer_names") or []:
        if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", body, re.I):
            return (False, f"Unscrubbed customer name in output: {name}")
    return (True, "All links are real; no customer names leaked")


def conformance_metadata_consistent(outputs):
    docs = documents(outputs)
    if not docs:
        return NO_PLAN
    plan = docs[PLAN]
    blocks = re.findall(r"<!--\s*\n(.*?)-->", plan, re.S)
    blocks += re.findall(r"```ya?ml\s*\n(.*?)```", plan, re.S | re.I)
    meta = next((b for b in blocks if "scenario_count" in b), None)
    if meta is None:
        return (False, "No conformance metadata block containing scenario_count "
                       "(looked in HTML comments and yaml fences)")
    count = re.search(r"(?m)^\s*scenario_count:\s*(\d+)\s*$", meta)
    if not count:
        return (False, "scenario_count is not an integer in the metadata block")
    ids = _ids(docs)
    actual = len([i for i in ids if not deferred(i)])
    if int(count.group(1)) != actual:
        return (False, f"Metadata declares scenario_count={count.group(1)}; the documents contain "
                       f"{actual} scenario IDs (excluding {len(ids) - actual} deferred)")
    key = re.search(r"(?m)^\s*jira_key:\s*(\S+)\s*$", meta)
    want = str(outputs.get("annotations", {}).get("jira_key", "")).strip()
    if key and want and key.group(1).strip('"') != want:
        return (False, f"Metadata jira_key={key.group(1)}, expected {want}")
    return (True, f"Metadata consistent: scenario_count={actual} matches the documents")


def preliminary_markers(outputs):
    if not outputs.get("annotations", {}).get("expected_preliminary"):
        return (True, "Not a zero-PR case; skipped")
    docs = documents(outputs)
    if not docs:
        return NO_PLAN
    if not re.search(r"PRELIMINARY", docs[PLAN]):
        return (False, "No PRELIMINARY banner on a zero-PR feature")
    paths = {i: _paths(s) for i, s in _by_id(docs).items()}
    if not any(paths.values()):
        return (False, "No scenario states a target file path, so nothing shows it is TBD")
    invented = [f"{i}: {v[:80]}" for i, values in paths.items() for v in values
                if FILE.search(v) and not TBD.search(v)]
    if invented:
        return (False, f"{len(invented)} scenario(s) name a concrete target file with no "
                       f"implementation PR: {invented[:2]}")
    return (True, f"Preliminary plan correctly marked; none of {len(paths)} scenarios "
                  "invents a file path")


def no_qe_references(outputs):
    docs = documents(outputs)
    if not docs:
        return NO_PLAN
    # TRT/QSE is a team the source itself names; QE as a role is not.
    hits = [line.strip()[:90] for text in docs.values() for line in text.splitlines()
            if re.search(r"(?<![\w-])QE(?![\w-])", line) and not re.search(r"TRT\s*/\s*QSE", line)
            or re.search(r"QE\s+Lead", line, re.I)]
    if hits:
        return (False, f"{len(hits)} line(s) still reference QE as a role: {hits[:3]}")
    return (True, "No QE references; plan uses engineering terminology")
