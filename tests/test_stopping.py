"""EV-01 to EV-03: historical snapshot validation, offline prefix stopping replay, and report export."""
from copy import deepcopy
import csv
import json
import math
from pathlib import Path
import re

import pytest

from evolab import cli
from evolab.agent.model import DemoAdapter
from evolab.runner.docker import DockerRunner

REPO_ROOT = Path(__file__).resolve().parents[1]
GALLERY_HTML = REPO_ROOT / "docs" / "index.html"


def _step(
    seq,
    *,
    outcome="qualified_local",
    tokens=1000,
    fee=3500,
    event=None,
    node=None,
    parent=None,
    latest="n0",
    best="n0",
    prior_best="n0",
    back=False,
    reused=None,
    g=None,
    pair=None,
    loads=None,
    expected=None,
    actual=None,
):
    row = {
        "seq": seq,
        "event": seq * 10 if event is None else event,
        "outcome": outcome,
        "back": back,
        "tokens": tokens,
        "fee": fee,
        "node": node,
        "parent": parent,
        "latest": latest,
        "best": best,
        "prior_best": prior_best,
        "reused": reused,
    }
    if g is not None:
        row["g"] = g
    if pair is not None:
        row["pair"] = pair
    if loads is not None:
        row["loads"] = loads
    if expected is not None:
        row["expected"] = expected
    if actual is not None:
        row["actual"] = actual
    return row


def minimal_snapshot(*, with_controls=True):
    """Minimal fixture: D03-2C, D03-2D, naturally stopped short route D01-3C, and unstarted D01-1C."""
    data = {
        "runs": {
            "D01-1C": [],
            "D03-2C": [
                _step(1, event=53, tokens=1139, fee=4300, node="n1", parent="n0", latest="n0",
                      best="n1", prior_best="n0", g=5.4239057792933725,
                      pair=[5.218769376506429, 5.637700572377552],
                      loads=[5.510307071404418, 4.7701030775312265, 5.620711283086807, 5.858058491606755]),
                _step(2, event=62, outcome="invalid_parent", tokens=1508, fee=5464,
                      node=None, parent=None, latest="n1", best="n1", prior_best="n1"),
                _step(3, event=66, tokens=1396, fee=5024, node="n2", parent="n0", latest="n1",
                      best="n1", prior_best="n1", g=4.4595237035235415,
                      pair=[4.406667099759671, 4.563106655184763],
                      loads=[6.091751740612649, 3.871280413635091, 2.7812651103330523, 6.029963626840962]),
                _step(4, event=75, tokens=1888, fee=6266, node="n3", parent="n1", latest="n2",
                      best="n1", prior_best="n1", back=True, g=5.289701569308087,
                      pair=[5.127125355056394, 5.438235751449945],
                      loads=[7.34367848535438, 4.506323679310929, 2.898698829405701, 8.161792535554195]),
                _step(5, event=84, tokens=2030, fee=6652, node="n4", parent="n1", latest="n3",
                      best="n4", prior_best="n1", back=True, g=6.6734466809599695,
                      pair=[6.571927515626861, 6.789878371888472],
                      loads=[7.226907169749414, 5.7234905629979735, 5.643956958963146, 8.495787463318301]),
                _step(6, event=93, tokens=2025, fee=6450, node="n5", parent="n4", latest="n4",
                      best="n4", prior_best="n4", g=5.437881547827906,
                      pair=[5.3388556750524465, 5.543745393320966],
                      loads=[5.972900239447911, 4.492800314472923, 5.702130192778121, 5.714516172997229]),
            ],
            "D03-2D": [
                _step(1, event=104, tokens=989, fee=3640, node="n1", parent="n0", latest="n0",
                      best="n1", prior_best="n0", g=3.406890834027421,
                      pair=[3.353299714554946, 3.4763744935865586],
                      loads=[2.354220717173506, 4.066431489629616, 6.520139283331423, 2.158317644138145]),
                _step(2, event=113, tokens=955, fee=3368, node="n2", parent="n0", latest="n1",
                      best="n1", prior_best="n1", g=3.077432160378114,
                      pair=[3.0199115855133423, 3.112137398950153],
                      loads=[2.191147484870344, 3.742291535919035, 5.765327780935935, 1.8972332201479105]),
                _step(3, event=122, outcome="duplicate", tokens=994, fee=3680,
                      node="n3", parent="n0", latest="n2", best="n1", prior_best="n1", reused="n1"),
                _step(4, event=126, tokens=989, fee=3640, node="n4", parent="n0", latest="n3",
                      best="n4", prior_best="n1", g=6.515607215255973,
                      pair=[6.306746450491871, 6.666168222566573],
                      loads=[8.005711299923478, 5.198488842009048, 5.480925030151164, 7.901120399901748]),
                _step(5, event=135, tokens=949, fee=3320, node="n5", parent="n0", latest="n4",
                      best="n4", prior_best="n4", g=5.498528219444808,
                      pair=[5.3543602647689434, 5.615190996140044],
                      loads=[6.325382330221668, 4.255604578069169, 5.434108715240844, 6.248984708281605]),
                _step(6, event=144, tokens=986, fee=3616, node="n6", parent="n0", latest="n5",
                      best="n4", prior_best="n4", g=6.506116126016919,
                      pair=[6.376933395069677, 6.708051977317566],
                      loads=[8.171954284069024, 5.031024242804566, 5.425378096675837, 8.032946865828713]),
            ],
            "D01-3C": [
                _step(1, event=99, tokens=1155, fee=4356, node="n1", parent="n0", latest="n0",
                      best="n1", prior_best="n0", g=5.115446546710071,
                      pair=[3.6187027874025905, 5.291818770106063],
                      loads=[1.3176002655764933, 9.402864764413007, 7.576545503973168, 7.294895989104361]),
                _step(2, event=108, outcome="repeated_hypothesis", tokens=1497, fee=5196,
                      node=None, parent=None, latest="n1", best="n1", prior_best="n1"),
                _step(3, event=112, outcome="invalid_source", tokens=1476, fee=5466,
                      node=None, parent=None, latest="n1", best="n1", prior_best="n1"),
            ],
        },
    }
    if with_controls:
        data["controls"] = {
            "D01-1": [
                [1.0589620261849193, 0.19199064860714898, True],
                [1.0061552985316244, 0.38134348541794616, False],
                [1.013451713437884, 0.05973609165670885, True],
                [0.974902938393442, 0.10021468618175902, True],
            ],
            "D03-2": [
                [1.023057257498279, 0.09378733546983538, True],
                [1.0338804020893546, 0.10778756422650987, True],
                [1.0312667640331525, 0.1097243970759503, True],
                [1.0853550475496183, 0.07932626934116499, True],
            ],
            "D01-3": [
                [1.010288758356539, 0.051496061282492955, True],
                [1.0379894210501814, 0.12299736866566618, True],
                [0.9767585954118937, 0.1298468493128652, True],
                [0.9688422716476377, 0.14161937516767614, True],
            ],
        }
    return data


# ---------- EV-01: Parsing, minimal fixture & strict validation ----------

def test_minimal_fixture_distinguishes_started_unimproved_and_not_started():
    from evolab.agent import stopping

    raw = minimal_snapshot(with_controls=True)
    snap = stopping.parse_snapshot(raw)
    assert snap.source_format == "gallery_snapshot"
    assert snap.planned_slots == 4
    assert len(snap.started_routes) == 3
    assert len(snap.not_started_slots) == 1
    assert snap.not_started_slots[0].route_id == "D01-1C"
    assert snap.not_started_slots[0].reason == "control_noise_failed"
    assert snap.not_started_slots[0].status == "not_started"

    # Without noise control failure evidence, never fabricate a noise-stop reason.
    no_ctrl = stopping.parse_snapshot(minimal_snapshot(with_controls=False))
    assert no_ctrl.not_started_slots[0].reason == "not_started"
    assert no_ctrl.not_started_slots[0].control_loads is None

    # Passing controls also do NOT constitute noise-failure evidence.
    passing_ctrl = minimal_snapshot(with_controls=True)
    passing_ctrl["controls"]["D01-1"] = [[1.0, 0.05, True]] * 4
    parsed_pass = stopping.parse_snapshot(passing_ctrl)
    assert parsed_pass.not_started_slots[0].reason == "not_started"
    assert parsed_pass.not_started_slots[0].control_loads is None

    # A started route with no improvement (stays at n0, G=1.0) is distinct from not_started.
    mixed = minimal_snapshot(with_controls=False)
    mixed["runs"]["D02-1B"] = [
        _step(1, outcome="invalid_source", tokens=800, node=None, parent=None,
              latest="n0", best="n0", prior_best="n0"),
        _step(2, outcome="wrong_answer", tokens=900, node="n1", parent="n0",
              latest="n0", best="n0", prior_best="n0", expected=[1], actual=[0]),
    ]
    parsed = stopping.parse_snapshot(mixed)
    assert parsed.planned_slots == 5
    assert len(parsed.started_routes) == 4
    assert len(parsed.not_started_slots) == 1
    unimproved = next(r for r in parsed.started_routes if r.route_id == "D02-1B")
    assert unimproved.status == "started"
    assert unimproved.improved is False
    assert unimproved.final_best == "n0" and unimproved.final_g == 1.0


def test_load_public_gallery_snapshot_counts_and_immutability():
    from evolab.agent import stopping

    before = GALLERY_HTML.read_bytes()
    snap = stopping.load_snapshot(GALLERY_HTML)
    assert GALLERY_HTML.read_bytes() == before
    assert snap.source_format == "gallery_snapshot"
    assert snap.planned_slots == 27
    assert len(snap.started_routes) == 21
    assert len(snap.not_started_slots) == 6
    assert snap.total_requests == 123
    assert snap.total_tokens == 159_608
    assert {s.route_id for s in snap.not_started_slots} == {
        "D01-1B", "D01-1C", "D01-1D", "D01-2B", "D01-2C", "D01-2D",
    }
    assert all(s.reason == "control_noise_failed" for s in snap.not_started_slots)
    assert snap.outcome_counts == {
        "qualified_local": 85,
        "duplicate": 23,
        "invalid_parent": 6,
        "invalid_source": 5,
        "wrong_answer": 3,
        "repeated_hypothesis": 1,
    }


@pytest.mark.parametrize("html", [
    "<html><body>no snapshot here</body></html>",
    '<html><script id="snapshot" type="application/json">{bad json}</script></html>',
    '<html><script id="snapshot" type="application/json">{"runs":{}}</script>'
    '<script id="snapshot" type="application/json">{"runs":{}}</script></html>',
    '<html><script id="snapshot" type="text/javascript">{"runs":{}}</script></html>',
    '<html><script id="snapshot" type="application/json">{"runs":{"A":[]},"runs":{"B":[]}}</script></html>',
    '<html><script id="snapshot" type="application/json">{"runs":{"D01-1B":[{"seq":1,"outcome":"qualified_local","tokens":10,"node":"n1","parent":"n0","best":"n1","prior_best":"n0","g":NaN}]}}</script></html>',
])
def test_reject_corrupt_html_or_json(tmp_path, html):
    from evolab.agent import stopping

    path = tmp_path / "bad.html"
    path.write_text(html, encoding="utf-8")
    with pytest.raises(ValueError):
        stopping.load_snapshot(path)


def _mutated(fn):
    raw = minimal_snapshot()
    fn(raw)
    return raw


@pytest.mark.parametrize("mutator", [
    # Structural errors
    lambda d: d.clear(),
    lambda d: d.__setitem__("runs", []),
    lambda d: d["runs"].__setitem__("D03-2C", None),
    lambda d: d["runs"].__setitem__("   ", []),
    lambda d: d["runs"].__setitem__("D03-2C", ["not-a-dict"]),
    # Missing required fields
    lambda d: d["runs"]["D03-2C"][0].pop("seq"),
    lambda d: d["runs"]["D03-2C"][0].pop("outcome"),
    lambda d: d["runs"]["D03-2C"][0].pop("tokens"),
    lambda d: d["runs"]["D03-2C"][0].pop("best"),
    lambda d: d["runs"]["D03-2C"][0].pop("prior_best"),
    lambda d: d["runs"]["D03-2C"][0].pop("node"),
    lambda d: d["runs"]["D03-2C"][0].pop("parent"),
    # Sequence order & type errors
    lambda d: d["runs"]["D03-2C"][0].__setitem__("seq", 0),
    lambda d: d["runs"]["D03-2C"][1].__setitem__("seq", 1),
    lambda d: d["runs"]["D03-2C"][1].__setitem__("seq", 3),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("seq", True),
    # Parent / node / reference integrity
    lambda d: d["runs"]["D03-2C"][0].__setitem__("parent", "n9"),
    lambda d: d["runs"]["D03-2C"][2].__setitem__("parent", "n3"),  # future node
    lambda d: d["runs"]["D03-2C"][2].__setitem__("node", "n1"),    # duplicate node id
    lambda d: d["runs"]["D03-2C"][0].__setitem__("node", "n0"),    # reserved root id
    lambda d: d["runs"]["D03-2C"][1].__setitem__("parent", "n0"),  # parent without node
    lambda d: d["runs"]["D03-2C"][0].__setitem__("parent", None),  # node without parent
    lambda d: d["runs"]["D03-2D"][2].__setitem__("reused", "n99"), # unknown reused ref
    lambda d: d["runs"]["D03-2D"][2].__setitem__("reused", "n3"),  # self reused ref
    lambda d: d["runs"]["D03-2D"][2].__setitem__("reused", None),  # duplicate missing reused
    lambda d: d["runs"]["D03-2C"][0].__setitem__("reused", "n0"),  # qualified with reused
    lambda d: d["runs"]["D03-2C"][1].__setitem__("latest", "n0"),  # mismatched latest
    lambda d: d["runs"]["D03-2C"][1].__setitem__("back", True),    # back without node
    lambda d: d["runs"]["D03-2C"][0].__setitem__("back", "false"), # non-bool back
    # Numeric & bool traps
    lambda d: d["runs"]["D03-2C"][0].__setitem__("tokens", -1),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("tokens", True),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("tokens", False),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("tokens", 12.5),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("fee", -5),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("fee", True),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("g", 0.0),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("g", -3.2),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("g", float("nan")),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("g", float("inf")),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("g", True),
    lambda d: d["runs"]["D03-2C"][0].pop("g"),                     # qualified missing g
    lambda d: d["runs"]["D03-2C"][1].__setitem__("g", 2.0),        # non-qualified with g
    lambda d: d["runs"]["D03-2C"][0].__setitem__("pair", [5.9, 5.1]),
    lambda d: d["runs"]["D03-2C"][0].__setitem__("loads", []),
    # Historical consistency errors
    lambda d: d["runs"]["D03-2C"][0].__setitem__("prior_best", "n1"),
    lambda d: d["runs"]["D03-2C"][2].__setitem__("prior_best", "n0"),
    lambda d: d["runs"]["D03-2C"][1].__setitem__("best", "n99"),   # unknown best
    lambda d: d["runs"]["D03-2D"][2].__setitem__("best", "n3"),    # duplicate becomes best
    lambda d: d["runs"]["D03-2C"][2].__setitem__("best", "n2"),    # lower g replaces best
    lambda d: d["runs"]["D03-2C"][4].__setitem__("best", "n1"),    # ignores strictly higher g
    # Invalid controls
    lambda d: d.__setitem__("controls", "bad"),
    lambda d: d["controls"].__setitem__("D01-1", [[1.0, -0.1, True]]),
    lambda d: d["controls"].__setitem__("D01-1", [[1.0, 0.1, 1]]),
])
def test_reject_invalid_snapshot_records(mutator):
    from evolab.agent import stopping

    bad = _mutated(mutator)
    with pytest.raises(ValueError):
        stopping.parse_snapshot(bad)


# ---------- EV-02: Five stopping policies, causality, and public baselines ----------

def test_minimal_fixture_five_policies():
    from evolab.agent import stopping

    snap = stopping.parse_snapshot(minimal_snapshot())
    report = stopping.replay_snapshot(snap)
    by_policy = {p.policy.id: p for p in report.policies}
    assert list(by_policy) == ["full", "max_5", "max_4", "stale_2", "stale_3"]

    # D01-3C naturally ends at step 3 and is never padded by max_4 / max_5.
    for pid in ("full", "max_5", "max_4", "stale_2", "stale_3"):
        r_short = by_policy[pid].routes["D01-3C"]
        assert r_short.stop_requests == 3
        assert r_short.stop_tokens == 4128
        assert r_short.stop_best == "n1"
        assert r_short.same_best is True
        assert r_short.relative_g_loss == 0.0

    # D03-2C key backtrack case at step 5.
    assert by_policy["max_5"].routes["D03-2C"].stop_requests == 5
    assert by_policy["max_5"].routes["D03-2C"].stop_best == "n4"
    assert by_policy["max_5"].routes["D03-2C"].same_best is True

    assert by_policy["max_4"].routes["D03-2C"].stop_requests == 4
    assert by_policy["max_4"].routes["D03-2C"].stop_best == "n1"
    assert by_policy["max_4"].routes["D03-2C"].same_best is False
    assert math.isclose(by_policy["max_4"].routes["D03-2C"].relative_g_loss, 0.18724071104541318, rel_tol=1e-9)

    assert by_policy["stale_2"].routes["D03-2C"].stop_requests == 3
    assert by_policy["stale_2"].routes["D03-2C"].stop_best == "n1"
    assert by_policy["stale_3"].routes["D03-2C"].stop_requests == 4
    assert by_policy["stale_3"].routes["D03-2C"].stop_best == "n1"

    # D03-2D breakthrough at step 4: stale_2 stops at 3 with ~47.71% loss, stale_3 keeps n4.
    assert by_policy["stale_2"].routes["D03-2D"].stop_requests == 3
    assert by_policy["stale_2"].routes["D03-2D"].stop_best == "n1"
    assert math.isclose(by_policy["stale_2"].routes["D03-2D"].relative_g_loss, 0.4771184447628528, rel_tol=1e-9)
    assert by_policy["stale_3"].routes["D03-2D"].stop_requests == 6
    assert by_policy["stale_3"].routes["D03-2D"].stop_best == "n4"


def test_prefix_causality_suffix_replacement_never_changes_stop_point():
    from evolab.agent import stopping

    base = minimal_snapshot()
    base_report = stopping.replay_snapshot(stopping.parse_snapshot(base))
    base_by_policy = {p.policy.id: p for p in base_report.policies}

    # Replace unseen suffix after step 3 in D03-2C (stale_2 stops at 3) and after step 4 (stale_3/max_4 stop at 4).
    altered = deepcopy(base)
    altered["runs"]["D03-2C"] = altered["runs"]["D03-2C"][:3] + [
        _step(4, tokens=50, node="n3", parent="n1", latest="n2", best="n3", prior_best="n1", back=True, g=99.0),
        _step(5, tokens=60, node="n4", parent="n3", latest="n3", best="n4", prior_best="n3", g=120.0),
        _step(6, tokens=70, node="n5", parent="n4", latest="n4", best="n5", prior_best="n4", g=150.0),
        _step(7, tokens=80, node="n6", parent="n5", latest="n5", best="n6", prior_best="n5", g=180.0),
        _step(8, tokens=90, node="n7", parent="n6", latest="n6", best="n7", prior_best="n6", g=200.0),
    ]
    altered_report = stopping.replay_snapshot(stopping.parse_snapshot(altered))
    altered_by_policy = {p.policy.id: p for p in altered_report.policies}

    # Stale-2 stopped at step 3 on original D03-2C -> stop decision must be identical!
    orig_s2 = base_by_policy["stale_2"].routes["D03-2C"]
    alt_s2 = altered_by_policy["stale_2"].routes["D03-2C"]
    assert (alt_s2.stop_requests, alt_s2.stop_tokens, alt_s2.stop_best, alt_s2.stop_best_g, alt_s2.stop_reason) == (
        orig_s2.stop_requests, orig_s2.stop_tokens, orig_s2.stop_best, orig_s2.stop_best_g, orig_s2.stop_reason
    )
    # Full history on the 8-step route must NOT be hardcoded to cap at 6!
    assert altered_by_policy["full"].routes["D03-2C"].stop_requests == 8
    assert altered_by_policy["stale_3"].routes["D03-2C"].stop_requests == 8

    # Also test replacing suffix after step 4 on D03-2C for max_4 and stale_3.
    altered4 = deepcopy(base)
    altered4["runs"]["D03-2C"] = altered4["runs"]["D03-2C"][:4] + [
        _step(5, tokens=9999, node="n4", parent="n1", latest="n3", best="n4", prior_best="n1", back=True, g=50.0),
    ]
    alt4_by_policy = {p.policy.id: p for p in stopping.replay_snapshot(stopping.parse_snapshot(altered4)).policies}
    for pid in ("max_4", "stale_3"):
        orig = base_by_policy[pid].routes["D03-2C"]
        alt = alt4_by_policy[pid].routes["D03-2C"]
        assert (alt.stop_requests, alt.stop_tokens, alt.stop_best, alt.stop_best_g, alt.stop_reason) == (
            orig.stop_requests, orig.stop_tokens, orig.stop_best, orig.stop_best_g, orig.stop_reason
        )


def test_public_gallery_baseline_totals_and_dynamic_recomputation():
    from evolab.agent import stopping

    snap = stopping.load_snapshot(GALLERY_HTML)
    report = stopping.replay_snapshot(snap)
    expected = {
        "full": (123, 159_608, 21, "0.00%"),
        "max_5": (103, 129_954, 19, "2.76%"),
        "max_4": (83, 100_766, 15, "18.72%"),
        "stale_2": (87, 109_777, 16, "47.71%"),
        "stale_3": (109, 139_395, 19, "18.72%"),
    }
    assert len(report.policies) == 5
    for pr in report.policies:
        req, tok, same, max_loss = expected[pr.policy.id]
        assert pr.requests == req
        assert pr.tokens == tok
        assert pr.same_best_count == same
        assert pr.started_routes == 21
        assert pr.not_started_slots == 6
        assert pr.planned_slots == 27
        assert f"{pr.max_relative_g_loss:.2%}" == max_loss

    # Dynamic recomputation check: scaling tokens on a fresh dict must scale every strategy's tokens identically.
    raw = json.loads(stopping.extract_snapshot_html(GALLERY_HTML.read_text(encoding="utf-8")))
    for steps in raw["runs"].values():
        for step in steps:
            step["tokens"] *= 2
    doubled = stopping.replay_snapshot(stopping.parse_snapshot(raw))
    for orig, scaled in zip(report.policies, doubled.policies, strict=True):
        assert scaled.tokens == orig.tokens * 2
        assert scaled.requests == orig.requests


# ---------- EV-03: CLI, exports, empty data, and HTML/XSS safety ----------

def test_cli_export_public_snapshot_and_safety_guards(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("offline stopping replay must never dispatch model or Docker")
    monkeypatch.setattr(DemoAdapter, "complete", forbidden)
    monkeypatch.setattr(DockerRunner, "doctor", forbidden)
    monkeypatch.setattr(DockerRunner, "execute", forbidden)

    out = tmp_path / "stopping-report"
    rc = cli.main(["stopping", "--snapshot", str(GALLERY_HTML), "--out", str(out)])
    assert rc == 0
    assert {p.name for p in out.iterdir()} == {"summary.json", "routes.csv", "report.html"}

    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["schema"] == "evolab-stopping-replay-v1"
    assert summary["evidence_scope"] == "historical_prefix_replay_only"
    assert summary["source"]["format"] == "gallery_snapshot"
    assert str(REPO_ROOT).replace("\\", "/") not in json.dumps(summary)
    assert summary["overview"]["planned_slots"] == 27
    assert summary["overview"]["started_routes"] == 21
    assert summary["overview"]["not_started_slots"] == 6
    assert summary["overview"]["total_requests"] == 123
    assert summary["overview"]["total_tokens"] == 159_608
    assert len(summary["policies"]) == 5
    assert len(summary["not_started"]) == 6
    assert len(summary["matrix"]) == 105
    assert summary["spotlight"]["route_id"] == "D03-2C"
    assert summary["spotlight"]["breakthrough_step"] == 5

    with (out / "routes.csv").open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 105

    html = (out / "report.html").read_text(encoding="utf-8")
    assert "default-src 'none'" in html
    assert not re.search(r'(?:src|href)\s*=\s*["\']https?://', html, re.IGNORECASE)
    assert '<script id="stopping-data" type="application/json">' in html
    assert "innerHTML" not in html
    assert "D03-2C" in html

    # Existing directory must be refused without modifying exported files.
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    assert cli.main(["stopping", "--snapshot", str(GALLERY_HTML), "--out", str(out)]) == 2
    assert {p.name: p.read_bytes() for p in out.iterdir()} == before

    # Writing into the snapshot's own directory must be refused.
    assert cli.main(["stopping", "--snapshot", str(GALLERY_HTML), "--out", str(GALLERY_HTML.parent)]) == 2


def test_cli_handles_empty_all_not_started_and_corrupt_inputs(tmp_path):
    # Empty runs dict
    empty_json = tmp_path / "empty.json"
    empty_json.write_text('{"runs": {}}', encoding="utf-8")
    out_empty = tmp_path / "out-empty"
    assert cli.main(["stopping", "--snapshot", str(empty_json), "--out", str(out_empty)]) == 0
    s_empty = json.loads((out_empty / "summary.json").read_text(encoding="utf-8"))
    assert s_empty["overview"]["started_routes"] == 0
    assert s_empty["policies"][0]["same_best_rate"] is None
    assert s_empty["policies"][0]["max_relative_g_loss"] is None

    # All positions not started
    unstarted_json = tmp_path / "unstarted.json"
    unstarted_json.write_text('{"runs": {"D01-1B": [], "D01-1C": []}}', encoding="utf-8")
    out_unstarted = tmp_path / "out-unstarted"
    assert cli.main(["stopping", "--snapshot", str(unstarted_json), "--out", str(out_unstarted)]) == 0
    s_un = json.loads((out_unstarted / "summary.json").read_text(encoding="utf-8"))
    assert s_un["overview"]["planned_slots"] == 2
    assert s_un["overview"]["started_routes"] == 0
    assert s_un["overview"]["not_started_slots"] == 2
    assert all(item["reason"] == "not_started" for item in s_un["not_started"])

    # Corrupt snapshot must exit 2 and not create output folder
    bad_json = tmp_path / "corrupt.json"
    bad_json.write_text('{"runs": {"X": [{"seq": 2}]}}', encoding="utf-8")
    out_bad = tmp_path / "out-bad"
    assert cli.main(["stopping", "--snapshot", str(bad_json), "--out", str(out_bad)]) == 2
    assert not out_bad.exists()


def test_html_escaping_prevents_script_breakout_and_xss(tmp_path):
    from evolab.agent import stopping

    evil_route = '</script><script>window.pwn=1</script>&<b>x</b>'
    evil_node = '<img src=x onerror=alert(1)>'
    evil_outcome = '<svg onload=alert(1)>'
    raw = {
        "runs": {
            evil_route: [
                _step(1, outcome="qualified_local", tokens=100, node=evil_node, parent="n0",
                      latest="n0", best=evil_node, prior_best="n0", g=2.5),
                _step(2, outcome=evil_outcome, tokens=200, node=None, parent=None,
                      latest=evil_node, best=evil_node, prior_best=evil_node),
            ],
        },
    }
    snap_path = tmp_path / "xss.json"
    snap_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "xss-out"
    assert cli.main(["stopping", "--snapshot", str(snap_path), "--out", str(out)]) == 0
    html = (out / "report.html").read_text(encoding="utf-8")
    assert evil_route not in html
    assert evil_node not in html
    assert evil_outcome not in html
    assert r"\u003c/script\u003e" in html
    assert "innerHTML" not in html
    # Embedded JSON payload must still decode cleanly to the original strings.
    marker = '<script id="stopping-data" type="application/json">'
    embedded = html.split(marker, 1)[1].split("</script>", 1)[0]
    decoded = json.loads(embedded)
    assert decoded["routes"][0]["route_id"] == evil_route
    assert decoded["routes"][0]["steps"][0]["node"] == evil_node
    assert decoded["routes"][0]["steps"][1]["outcome"] == evil_outcome
