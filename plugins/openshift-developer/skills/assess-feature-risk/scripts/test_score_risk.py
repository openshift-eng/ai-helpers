#!/usr/bin/env python3
"""Regression tests for the assess-feature-risk scorer.

Discovered automatically by `make test` (which CI runs), so the scorer's
safety net no longer depends on someone remembering to type `selftest`.

Two layers:
  * the scorer's own selftest, covering the specific defects it guards;
  * property checks over generated inputs, covering the invariants that
    hand-written cases systematically miss - a cap can never be exceeded,
    evidence can never lower a band, and a feature can never be cleared as
    low risk on evidence nobody could read.
"""

from __future__ import annotations

import itertools
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import score_risk as S  # noqa: E402

PLANNED = set(S.PLANNED_FACTORS)

# One status per check that makes its factor fire, and one that does not.
HIT_STATUS = {
    "R1": {"status": "missing", "plan_url": None},
    "R2": {"status": "unfilled", "unfilled_count": 5},
    "R3": {"status": "empty", "estimated_tests": 0, "automation_pct_valid": False},
    "R5": {"status": "all_done", "blocked": 3, "completion_definitive": True},
    "R6": {"status": "empty", "qa_contact": None},
    "R8": {"status": "none"},
    "R9": {"status": "not_met", "dor_checks": {"sizing": False}},
    "R10": {"status": "not_visible"},
    "R11": {"status": "no_prs", "pr_count": 0},
    "R12": {"status": "missing", "doc_links": []},
    "R13": {"status": "not_eligible", "rp_missing": ["R1"]},
}
CLEAN_STATUS = {
    "R1": {"status": "linked", "plan_url": "u"},
    "R2": {"status": "filled", "unfilled_count": 0},
    "R3": {"status": "has_numbers", "estimated_tests": 7, "automation_pct_valid": True},
    "R5": {"status": "all_done", "blocked": 0, "completion_definitive": True},
    "R6": {"status": "assigned", "qa_contact": "qe"},
    "R8": {"status": "found"},
    "R9": {"status": "met", "dor_checks": {}},
    "R10": {"status": "visible"},
    "R11": {"status": "evidence", "pr_count": 5},
    "R12": {"status": "exists", "doc_links": ["u"]},
    "R13": {"status": "na", "rp_missing": []},
}


def _feature(key: str, checks: dict, **extra) -> dict:
    base = {
        "key": key,
        "priority": extra.pop("priority", "Critical"),
        "status": extra.pop("status", "Release Pending"),
        "remote_links_status": "ok",
        "description": "h3. *Feature Overview*\nnone\n",
        "issuelinks_count": 0,
        "checks": checks,
    }
    base.update(extra)
    return base


def _score(feature: dict, days: int | None = 20, unreachable: set | None = None) -> dict:
    return S.score_feature(
        feature,
        days_to_code_freeze=days,
        unreachable=unreachable if unreachable is not None else PLANNED,
    )


def test_selftest_passes() -> None:
    """The scorer's own defect-specific suite."""
    if S.cmd_selftest() != 0:
        raise AssertionError("score_risk.py selftest failed")


def test_caps_are_never_exceeded() -> None:
    """risk_score never exceeds raw_score, nor the sum of the group caps."""
    rng = random.Random(20261231)
    ceiling = sum(S.GROUP_CAPS.values())
    for i in range(300):
        checks = {
            code: dict(rng.choice([HIT_STATUS[code], CLEAN_STATUS[code]]))
            for code in S.CHECK_CODES
        }
        scored = _score(_feature(f"OCPSTRAT-{i}", checks))
        if scored["risk_score"] > scored["raw_score"]:
            raise AssertionError(f"capped {scored['risk_score']} > raw {scored['raw_score']}")
        if scored["risk_score"] > ceiling:
            raise AssertionError(f"risk_score {scored['risk_score']} exceeds cap ceiling {ceiling}")
        per_group: dict[str, int] = {}
        for af in scored["active_factors"]:
            group = S.FACTORS[af["id"]]["group"]
            per_group[group] = per_group.get(group, 0) + af["weight"]
        expected = sum(min(v, S.GROUP_CAPS[g]) for g, v in per_group.items())
        if scored["risk_score"] != expected:
            raise AssertionError(f"cap arithmetic: {scored['risk_score']} != {expected}")


def test_more_evidence_of_harm_never_lowers_the_score() -> None:
    """Monotonicity: turning a clean check into a failing one cannot help."""
    for code in S.CHECK_CODES:
        clean = {c: dict(CLEAN_STATUS[c]) for c in S.CHECK_CODES}
        worse = {c: dict(CLEAN_STATUS[c]) for c in S.CHECK_CODES}
        worse[code] = dict(HIT_STATUS[code])
        before = _score(_feature("OCPSTRAT-1", clean))
        after = _score(_feature("OCPSTRAT-1", worse))
        if after["risk_score"] < before["risk_score"]:
            raise AssertionError(
                f"{code}: failing check lowered risk {before['risk_score']} -> {after['risk_score']}"
            )
        if after["raw_score"] < before["raw_score"]:
            raise AssertionError(f"{code}: failing check lowered raw score")


def test_unreadable_evidence_never_adds_risk() -> None:
    """Every way of saying "we could not read this" must score zero.

    An unfetched, unavailable, N/A or unrecognised status must never add
    points, whichever check it lands on - the recurring defect in this model
    was a failed fetch being scored as a confirmed planning gap.
    """
    for code, marker in itertools.product(
        S.CHECK_CODES,
        ("unfetched", "unavailable", "not_applicable", "wat-is-this"),
    ):
        checks = {c: dict(CLEAN_STATUS[c]) for c in S.CHECK_CODES}
        checks[code] = {"status": marker}
        scored = _score(_feature("OCPSTRAT-2", checks))
        if scored["active_factors"]:
            raise AssertionError(
                f"{code}={marker} produced factors {[a['id'] for a in scored['active_factors']]}"
            )
        # A placeholder failing payload behind the marker must still not score.
        checks[code] = dict(HIT_STATUS[code])
        checks[code]["provenance"] = "unfetched"
        guarded = _score(_feature("OCPSTRAT-3", checks))
        if guarded["active_factors"]:
            raise AssertionError(
                f"{code} scored despite unfetched provenance: "
                f"{[a['id'] for a in guarded['active_factors']]}"
            )


def test_low_risk_requires_readable_evidence() -> None:
    """A feature is only cleared as low risk when it was actually assessed."""
    for marker in ("unfetched", "not_applicable"):
        checks = {c: {"status": marker} for c in S.CHECK_CODES}
        report = S.build_report(
            release="openshift-5.1",
            scope="release",
            team=None,
            features_in=[_feature("OCPSTRAT-4", checks)],
            days_to_code_freeze=20,
            generated="Z",
        )
        got = report["features"][0]["classification"]
        if got != "insufficient_data":
            raise AssertionError(f"all-{marker} feature classified {got}")
        if report["summary"]["low_risk"]:
            raise AssertionError(f"all-{marker} feature counted as low risk")


def test_band_severity_is_stable_across_reachability() -> None:
    """The same score must not change band because a sibling check failed.

    Thresholds are scaled against the capped achievable maximum precisely so
    this holds; scaling against the uncapped weight sum let band severity
    drift by six points of achievable score.
    """
    severities = []
    for drop in range(0, 5):
        for combo in itertools.combinations(sorted(set(S.MAX_WEIGHT) - PLANNED), drop):
            unreachable = PLANNED | set(combo)
            capped = S.capped_max_for(f for f in S.MAX_WEIGHT if f not in unreachable)
            if capped < 20:
                continue
            severities.append(S.band_thresholds(capped)["critical"] / capped)
    spread = max(severities) - min(severities)
    if spread >= 0.05:
        raise AssertionError(f"critical band severity spread {spread:.3f} is too wide")


def test_displayed_cutoffs_match_classification() -> None:
    """A score equal to a printed cutoff always lands in that band."""
    order = list(S.BAND_ORDER)
    for capped in range(1, sum(S.GROUP_CAPS.values()) + 1):
        for band, cutoff in S.band_thresholds(capped).items():
            got = S.classify(cutoff, capped)
            if order.index(got) < order.index(band):
                raise AssertionError(f"capped={capped}: {band}>={cutoff} classified as {got}")
            below = S.classify(cutoff - 1, capped)
            if order.index(below) >= order.index(band) and cutoff - 1 >= 0:
                raise AssertionError(
                    f"capped={capped}: {cutoff - 1} should be below {band}, got {below}"
                )


def test_shipped_fixtures_match_the_readiness_contract() -> None:
    """Eval fixtures must use statuses readiness actually emits."""
    # scripts -> assess-feature-risk -> skills -> openshift-developer
    plugin_root = Path(__file__).resolve().parents[3]
    cases = sorted((plugin_root / "evals" / "cases" / "feature-risk").glob("*/input.yaml"))
    if not cases:
        raise AssertionError("no feature-risk eval fixtures found")
    for case in cases:
        _, features = S.load_features_from_fixture(case)
        blocking = [
            p
            for p in S.validate_features(features)
            if p["kind"] != "missing_remote_links_provenance"
        ]
        if blocking:
            raise AssertionError(f"{case.parent.name}: contract violations {blocking}")


def test_team_sidecar_is_never_published_as_a_release() -> None:
    """A partial-release ranking must never carry a full-release title."""
    import argparse
    import json
    import tempfile

    feature = _feature("OCPSTRAT-1", {c: dict(CLEAN_STATUS[c]) for c in S.CHECK_CODES})
    sidecar = {
        "release": "openshift-5.1",
        "scope": "team",
        "generated": S.datetime.now(S.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "features": [feature],
    }

    def run(extra: dict, out: Path) -> int:
        payload = {**sidecar, **extra}
        path = out / "sidecar.json"
        path.write_text(json.dumps(payload))
        args = argparse.Namespace(
            readiness=str(path),
            fixture=None,
            out_dir=str(out),
            release=None,
            scope=None,
            team=None,
            days_to_freeze=20,
            today=None,
            known_accounts=None,
            qa_contact_field=S.DEFAULT_QA_CONTACT_FIELD,
            sidecar_max_age_days=S.DEFAULT_SIDECAR_MAX_AGE_DAYS,
            check_coverage_pct=S.DEFAULT_CHECK_COVERAGE_PCT,
            min_reachable_max=None,
            strict_contract=False,
        )
        return S.cmd_score(args)

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "anon"
        out.mkdir()
        if run({}, out) == 0:
            raise AssertionError("an unlabelled team sidecar was ranked instead of refused")
        if not (out / "refusal.md").exists():
            raise AssertionError("refusal was not written")

        named = Path(tmp) / "named"
        named.mkdir()
        if run({"team": "networking"}, named) != 0:
            raise AssertionError("a sidecar naming its team should score")
        report = json.loads(next(named.glob("*-latest.json")).read_text())
        if report["title_scope"] != "openshift-5.1 / networking":
            raise AssertionError(f"wrong title scope: {report['title_scope']}")


def test_no_calendar_is_shipped() -> None:
    """No committed freeze dates: F4 is caller-supplied, never guessed.

    A hand-maintained table in-repo silently goes stale and then fires a
    7-point factor off a wrong date. Absent is strictly safer than stale:
    it makes F4 unreachable and visible.
    """
    if S.DEFAULT_CALENDAR_PATH.exists():
        raise AssertionError(
            f"a calendar is committed at {S.DEFAULT_CALENDAR_PATH}; freeze dates must be "
            "supplied per run, not maintained in the repo"
        )
    calendar = S.load_calendar()
    if calendar.get("code_freeze"):
        raise AssertionError("load_calendar invented entries with no file present")


def test_missing_freeze_date_disables_f4_visibly() -> None:
    """F4 unreachable, bands rescaled, and the report says how to supply a date."""
    import argparse

    args = argparse.Namespace(
        days_to_freeze=None, code_freeze=None, calendar=None, today="2026-12-31"
    )
    days, note = S.resolve_days_to_freeze(args, "openshift-5.1")
    if days is not None:
        raise AssertionError(f"a date was produced from nowhere: {days}")
    for hint in ("--code-freeze", "--days-to-freeze", "--calendar", "Do not estimate"):
        if hint not in (note or ""):
            raise AssertionError(f"warning does not mention {hint}: {note}")

    report = S.build_report(
        release="openshift-5.1",
        scope="release",
        team=None,
        features_in=[_feature("OCPSTRAT-1", {c: dict(CLEAN_STATUS[c]) for c in S.CHECK_CODES})],
        days_to_code_freeze=None,
        generated="Z",
    )
    if "F4" not in report["coverage"]["factors_unreachable"]:
        raise AssertionError("F4 should be unreachable with no freeze date")
    # The run must still be scoreable, and the bands must rescale to the
    # smaller achievable maximum rather than keeping F4's points in the
    # denominator.
    if report["coverage"]["capped_reachable_max"] >= S.SCOREABLE_CAPPED_MAX:
        raise AssertionError("achievable maximum did not shrink when F4 became unreachable")
    if report["coverage"]["reachable_max"] < 40:
        raise AssertionError("losing only F4 must not push a release run below the refusal floor")


def test_freeze_date_precedence() -> None:
    """Explicit beats sidecar beats calendar; none of them is invented."""
    import argparse
    import json
    import tempfile

    def args(**kw):
        base = dict(days_to_freeze=None, code_freeze=None, calendar=None, today="2026-12-31")
        base.update(kw)
        return argparse.Namespace(**base)

    days, _ = S.resolve_days_to_freeze(args(days_to_freeze=9), "openshift-5.1", sidecar_days=99)
    if days != 9:
        raise AssertionError(f"--days-to-freeze must win: {days}")

    days, note = S.resolve_days_to_freeze(args(code_freeze="2027-01-10"), "openshift-5.1")
    if days != 10:
        raise AssertionError(f"--code-freeze date math: {days}")
    if note:
        raise AssertionError(f"a future freeze needs no warning: {note}")

    days, note = S.resolve_days_to_freeze(args(code_freeze="2026-12-15"), "openshift-5.1")
    if days != -16 or "16 day(s) ago" not in (note or ""):
        raise AssertionError(f"post-freeze handling: {(days, note)}")

    days, _ = S.resolve_days_to_freeze(args(), "openshift-5.1", sidecar_days=21)
    if days != 21:
        raise AssertionError(f"sidecar date should be used: {days}")

    with tempfile.TemporaryDirectory() as tmp:
        cal = Path(tmp) / "cal.json"
        cal.write_text(
            json.dumps(
                {
                    "code_freeze": {"openshift-5.1": "2027-02-01"},
                    "provenance": {"openshift-5.1": {"verified": True}},
                }
            )
        )
        days, note = S.resolve_days_to_freeze(args(calendar=str(cal)), "openshift-5.1")
        if days != 32:
            raise AssertionError(f"team calendar should be consulted last: {days}")
        if note:
            raise AssertionError(f"a verified future date needs no warning: {note}")

        cal.write_text(json.dumps({"code_freeze": {"openshift-5.1": "2027-02-01"}}))
        _, note = S.resolve_days_to_freeze(args(calendar=str(cal)), "openshift-5.1")
        if "UNVERIFIED" not in (note or ""):
            raise AssertionError(f"a calendar date with no provenance must warn: {note}")

    try:
        S.resolve_days_to_freeze(args(code_freeze="next tuesday"), "openshift-5.1")
    except S.ContractError:
        pass
    else:
        raise AssertionError("a non-ISO --code-freeze must raise")


def test_check_calendar_catches_impossible_dates() -> None:
    """For teams that do keep a calendar: Sippy can prove a date wrong."""
    import json
    import tempfile

    sippy = {
        "dates": {
            "4.21": {"development_start": "2025-09-02", "ga": "2026-02-03"},
            "5.1": {"development_start": "2026-08-14"},
            "logging-6.8": {"development_start": "2026-01-01"},
        },
        "ga_dates": {},
    }
    payload = {
        "code_freeze": {"openshift-4.21": "2026-09-08"},
        "provenance": {"openshift-4.21": {"verified": True}},
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "cal.json"
        path.write_text(json.dumps(payload))
        result = S.check_calendar(sippy, today=S.date(2026, 12, 31), path=path)
        if not any("after its GA" in p for p in result["problems"]):
            raise AssertionError(f"freeze-after-GA not caught: {result['problems']}")
        if not any("openshift-5.1" in m for m in result["in_flight_missing"]):
            raise AssertionError(f"in-flight release not reported: {result['in_flight_missing']}")
        if any("logging" in m for m in result["in_flight_missing"]):
            raise AssertionError("layered-product streams must not be demanded")


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failures = 0
    for test in tests:
        try:
            test()
            print(f"  ok   {test.__name__}")
        except Exception as exc:  # noqa: BLE001 - report and continue
            failures += 1
            print(f"  FAIL {test.__name__}: {exc}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
