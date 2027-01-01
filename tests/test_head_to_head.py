"""EV-05: independent incumbent-vs-challenger paired retest with auditable alternating order.

Covers keep_incumbent, challenger_wins, inconclusive, challenger_rejected,
order/protocol tampering checks, and read-only replay. Never runs candidate code on host.
"""
from copy import deepcopy
import json

import pytest

from evolab import cli
from evolab.benchmarks.fixtures import FIXTURES
from evolab.contracts import ExecutionResult, digest
from evolab.evaluator.paired import LOADS
from evolab.runner.docker import DockerRunner
from evolab.agent.model import FIRST, REPAIR, REVISION


def _h2h_rows(phase, incumbent_ns=2000, challenger_ns=1000, *, per_load=None):
    from evolab.evaluator.paired import HEAD_TO_HEAD_PROTOCOL, head_to_head_order

    rows = []
    for load in LOADS:
        inc, chl = per_load[load] if per_load and load in per_load else (incumbent_ns, challenger_ns)
        for i in range(HEAD_TO_HEAD_PROTOCOL["pairs"][phase]):
            rows.append({
                "load": load,
                "pair": i,
                "order": head_to_head_order(i),
                "incumbent_ns": inc,
                "challenger_ns": chl,
            })
    return rows


def test_alternating_order_and_strict_series_validation():
    from evolab.evaluator.paired import head_to_head_order, head_to_head_statistics

    assert head_to_head_order(0) == ["incumbent", "challenger"]
    assert head_to_head_order(1) == ["challenger", "incumbent"]
    assert head_to_head_order(2) == ["incumbent", "challenger"]

    stats = head_to_head_statistics(_h2h_rows("retest", 2000, 1000), "retest")
    assert stats["G"] == pytest.approx(2.0)
    assert stats["worst"] == pytest.approx(2.0)
    assert stats["interval"] == [pytest.approx(2.0), pytest.approx(2.0)]
    assert all(load_s["relative_iqr"] == 0.0 for load_s in stats["loads"].values())

    for bad_kind in ("missing", "duplicate", "swapped_order", "zero", "negative", "bool", "float"):
        raw = _h2h_rows("retest", 2000, 1000)
        if bad_kind == "missing":
            raw.pop()
        elif bad_kind == "duplicate":
            raw[1] = deepcopy(raw[0])
        elif bad_kind == "swapped_order":
            raw[0]["order"] = ["challenger", "incumbent"]
        elif bad_kind == "zero":
            raw[0]["challenger_ns"] = 0
        elif bad_kind == "negative":
            raw[0]["incumbent_ns"] = -10
        elif bad_kind == "bool":
            raw[0]["incumbent_ns"] = True
        elif bad_kind == "float":
            raw[0]["challenger_ns"] = 1000.5
        with pytest.raises(ValueError):
            head_to_head_statistics(raw, "retest")


def test_decision_rules_cover_wins_keep_incumbent_and_inconclusive():
    from evolab.evaluator.paired import decide_head_to_head, head_to_head_statistics

    stable_cal = head_to_head_statistics(_h2h_rows("calibration", 1000, 1000), "calibration")

    # 1. Challenger wins: G=1.25 >= 1.05, worst=1.20 >= 0.95, CI > 1, low noise
    win_stats = head_to_head_statistics(
        _h2h_rows("retest", per_load={"sparse": (1200, 1000), "dense": (1300, 1000),
                                      "repeated": (1250, 1000), "distinct": (1250, 1000)}),
        "retest",
    )
    res_win = decide_head_to_head(stable_cal, win_stats, identical=False)
    assert res_win["decision"] == "challenger_wins" and res_win["winner"] == "challenger"
    assert res_win["reason"] == "reliable_speedup"

    # 2. Keep incumbent: identical source guard
    res_same = decide_head_to_head(stable_cal, win_stats, identical=True)
    assert res_same["decision"] == "keep_incumbent" and res_same["reason"] == "identical_source"

    # 3. Keep incumbent: below practical 1.05x threshold (1.02x)
    tiny_stats = head_to_head_statistics(_h2h_rows("retest", 1020, 1000), "retest")
    res_tiny = decide_head_to_head(stable_cal, tiny_stats, identical=False)
    assert res_tiny["decision"] == "keep_incumbent" and res_tiny["reason"] == "below_practical_threshold"

    # 4. Keep incumbent: single-load regression (worst 0.90 < 0.95 despite G > 1.2)
    reg_stats = head_to_head_statistics(
        _h2h_rows("retest", per_load={"sparse": (900, 1000), "dense": (1600, 1000),
                                      "repeated": (1600, 1000), "distinct": (1600, 1000)}),
        "retest",
    )
    res_reg = decide_head_to_head(stable_cal, reg_stats, identical=False)
    assert res_reg["decision"] == "keep_incumbent" and res_reg["reason"] == "load_regression"

    # 5. Keep incumbent: unreliable 95% bootstrap interval crossing 1.0
    mixed_rows = _h2h_rows("retest", 1080, 1000)
    for r in mixed_rows:
        if r["pair"] in (0, 1, 2, 3):
            r["incumbent_ns"], r["challenger_ns"] = 960, 1000
        else:
            r["incumbent_ns"], r["challenger_ns"] = 1120, 1000
    mixed_stats = head_to_head_statistics(mixed_rows, "retest")
    assert mixed_stats["G"] >= 1.05 and mixed_stats["interval"][0] <= 1.0
    res_ci = decide_head_to_head(stable_cal, mixed_stats, identical=False)
    assert res_ci["decision"] == "keep_incumbent" and res_ci["reason"] == "unreliable_interval"

    # 6. Inconclusive: calibration noise exceeds bounds (median or relative IQR)
    noisy_cal_rows = _h2h_rows("calibration", 1000, 1000)
    for r in noisy_cal_rows[:4]:
        r["incumbent_ns"] = 2200
    noisy_cal = head_to_head_statistics(noisy_cal_rows, "calibration")
    res_cal_noise = decide_head_to_head(noisy_cal, win_stats, identical=False)
    assert res_cal_noise["decision"] == "inconclusive" and res_cal_noise["reason"] == "calibration_noise_exceeded"
    assert res_cal_noise["winner"] == "incumbent"

    # 7. Inconclusive: retest relative IQR exceeds stability ceiling
    noisy_retest_rows = _h2h_rows("retest", 1300, 1000)
    for r in noisy_retest_rows[:5]:
        r["incumbent_ns"] = 2400
    noisy_retest = head_to_head_statistics(noisy_retest_rows, "retest")
    res_retest_noise = decide_head_to_head(stable_cal, noisy_retest, identical=False)
    assert res_retest_noise["decision"] == "inconclusive" and res_retest_noise["reason"] == "retest_noise_exceeded"


def _patch_fake_isolated_env(monkeypatch, *, cal_times, retest_times, gate_override=None):
    """Patch DockerRunner & benchmark.session for deterministic host-safe tests."""
    from evolab import benchmark as bench
    from evolab.evaluator import head_to_head

    counter = {"n": 0}

    def fake_doctor(self):
        return {
            "status": "ready", "python": "3.12.14", "image": "test-image",
            "wall_seconds": 10, "stream_bytes": 65536, "protocol_bytes": 4194304,
            "probe_container": "h2h-probe-0", "probe_cleanup_verified": True,
        }

    def fake_execute(self, candidate, cases):
        counter["n"] += 1
        if gate_override and candidate.source in gate_override:
            return gate_override[candidate.source](cases, counter["n"])
        rows = [{"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]
        return ExecutionResult(
            status="ok",
            stdout=json.dumps({"status": "ok", "rows": rows}),
            returncode=0,
            container=f"h2h-gate-{counter['n']}",
            cleanup_verified=True,
        )

    class FakeSession:
        def __init__(self, source, task="D01"):
            counter["n"] += 1
            self.name = f"h2h-sess-{counter['n']}"
            self.source = source
            self.calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def measure(self, cases):
            idx = self.calls
            self.calls += 1
            if self.source == REPAIR:
                return cal_times(idx)
            return retest_times(idx)

    monkeypatch.setattr(DockerRunner, "doctor", fake_doctor)
    monkeypatch.setattr(DockerRunner, "execute", fake_execute)
    monkeypatch.setattr(bench, "session", FakeSession)
    monkeypatch.setattr(head_to_head, "session", FakeSession)


def test_end_to_end_cli_three_outcomes_replay_and_tamper_detection(tmp_path, monkeypatch):
    from evolab.evaluator import head_to_head

    inc_file = tmp_path / "incumbent.py"
    inc_file.write_text(REPAIR, encoding="utf-8")
    chl_file = tmp_path / "challenger.py"
    chl_file.write_text(REVISION, encoding="utf-8")
    bad_file = tmp_path / "bad.py"
    bad_file.write_text(FIRST, encoding="utf-8")

    # Case 1: challenger_wins (incumbent 40ms vs challenger 20ms -> G=2.0x)
    _patch_fake_isolated_env(
        monkeypatch,
        cal_times=lambda i: 40_000_000,
        retest_times=lambda i: 20_000_000,
    )
    win_dir = tmp_path / "case-win"
    assert cli.main(["compare", "--task", "D01", "--incumbent", str(inc_file),
                     "--challenger", str(chl_file), "--out", str(win_dir)]) == 0
    assert {p.name for p in win_dir.iterdir()} == {"head_to_head.json", "checksum.txt", "report.md"}
    win_rec = json.loads((win_dir / "head_to_head.json").read_text(encoding="utf-8"))
    assert win_rec["summary"]["decision"] == "challenger_wins"
    assert win_rec["summary"]["winner"] == "challenger"
    assert win_rec["order_audit"]["verified"] is True
    assert win_rec["order_audit"]["even_pairs"] == 20 and win_rec["order_audit"]["odd_pairs"] == 20

    # Read-only replay verifies exact record and matches report.md
    replay_out = tmp_path / "case-win-replay"
    assert cli.main(["compare", "--replay", str(win_dir), "--out", str(replay_out)]) == 0
    assert (replay_out / "report.md").read_text(encoding="utf-8") == (win_dir / "report.md").read_text(encoding="utf-8")

    # Tampering with a pair order (even after re-signing checksum.txt) MUST fail closed
    tampered = deepcopy(win_rec)
    tampered["retest"]["raw"][0]["order"] = ["challenger", "incumbent"]
    tampered_dir = tmp_path / "tampered"
    tampered_dir.mkdir()
    (tampered_dir / "head_to_head.json").write_text(json.dumps(tampered), encoding="utf-8")
    (tampered_dir / "checksum.txt").write_text(digest(tampered) + "\n", encoding="ascii")
    assert cli.main(["compare", "--replay", str(tampered_dir), "--out", str(tmp_path / "tampered-out")]) == 2

    # Case 2: keep_incumbent (challenger 39.5ms vs incumbent 40ms -> G ~ 1.013 < 1.05)
    _patch_fake_isolated_env(
        monkeypatch,
        cal_times=lambda i: 40_000_000,
        retest_times=lambda i: 39_500_000,
    )
    keep_dir = tmp_path / "case-keep"
    assert cli.main(["compare", "--task", "D01", "--incumbent", str(inc_file),
                     "--challenger", str(chl_file), "--out", str(keep_dir)]) == 0
    keep_rec = json.loads((keep_dir / "head_to_head.json").read_text(encoding="utf-8"))
    assert keep_rec["summary"]["decision"] == "keep_incumbent"
    assert keep_rec["summary"]["reason"] == "below_practical_threshold"

    # Case 3: inconclusive (noisy incumbent calibration -> stops before challenger timing)
    def noisy_cal(i):
        return 80_000_000 if i % 2 == 0 else 25_000_000

    _patch_fake_isolated_env(
        monkeypatch,
        cal_times=noisy_cal,
        retest_times=lambda i: pytest.fail("must not run challenger retest when calibration is noisy"),
    )
    inc_dir = tmp_path / "case-inconclusive"
    assert cli.main(["compare", "--task", "D01", "--incumbent", str(inc_file),
                     "--challenger", str(chl_file), "--out", str(inc_dir)]) == 2
    inc_rec = json.loads((inc_dir / "head_to_head.json").read_text(encoding="utf-8"))
    assert inc_rec["summary"]["decision"] == "inconclusive"
    assert inc_rec["summary"]["reason"] == "calibration_noise_exceeded"
    assert inc_rec["retest"] is None

    # Case 4: challenger_rejected (wrong answer rejected at gate with EV-04 counterexample, never timed)
    def wrong_gate(cases, n):
        rows = [{"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]
        rows[3]["value"] = [1, 1, 1]
        return ExecutionResult(
            status="ok", stdout=json.dumps({"status": "ok", "rows": rows}),
            returncode=0, container=f"bad-gate-{n}", cleanup_verified=True,
        )

    _patch_fake_isolated_env(
        monkeypatch,
        cal_times=lambda i: pytest.fail("must not time when challenger fails gate"),
        retest_times=lambda i: pytest.fail("must not time when challenger fails gate"),
        gate_override={FIRST: wrong_gate},
    )
    rej_dir = tmp_path / "case-rejected"
    assert cli.main(["compare", "--task", "D01", "--incumbent", str(inc_file),
                     "--challenger", str(bad_file), "--out", str(rej_dir)]) == 1
    rej_rec = json.loads((rej_dir / "head_to_head.json").read_text(encoding="utf-8"))
    assert rej_rec["summary"]["decision"] == "challenger_rejected"
    assert rej_rec["challenger_counterexample"]["case_id"] == "repeated_user"
    assert rej_rec["calibration"] is None and rej_rec["retest"] is None

    # Case 5: runner_unavailable -> inconclusive, zero host execution
    monkeypatch.setattr(DockerRunner, "doctor", lambda self: {"status": "runner_unavailable", "error": "no docker"})
    unavail_dir = tmp_path / "case-unavail"
    assert cli.main(["compare", "--task", "D01", "--incumbent", str(inc_file),
                     "--challenger", str(chl_file), "--out", str(unavail_dir)]) == 2
    assert json.loads((unavail_dir / "head_to_head.json").read_text(encoding="utf-8"))["summary"]["decision"] == "inconclusive"


def test_multitask_identical_static_reject_and_agent_entry(tmp_path, monkeypatch):
    from evolab.agent import evaluation
    from evolab.benchmarks.tasks import TASKS
    from evolab.evaluator import head_to_head

    d02_base = TASKS["D02"].baseline
    d02_fast = (
        "def net_sales(orders, customers):\n"
        "    totals = {}\n"
        "    for buyer, amount in orders:\n"
        "        totals[buyer] = totals.get(buyer, 0) + amount\n"
        "    return [totals.get(c, 0) for c in customers]\n"
    )
    _patch_fake_isolated_env(
        monkeypatch,
        cal_times=lambda i: 30_000_000,
        retest_times=lambda i: 10_000_000,
    )
    # Monkeypatch session measure to distinguish d02_base vs d02_fast
    orig_sess = head_to_head.session

    class D02Session(orig_sess):
        def measure(self, cases):
            return 30_000_000 if self.source == d02_base else 10_000_000

    monkeypatch.setattr(head_to_head, "session", D02Session)

    # 1. Agent entry point on D02 -> challenger_wins (3.0x)
    rec = evaluation.head_to_head("D02", d02_base, d02_fast, incumbent_id="n1", challenger_id="n4")
    assert rec["task"] == "D02"
    assert rec["summary"]["decision"] == "challenger_wins"
    assert rec["summary"]["G"] == pytest.approx(3.0)
    saved = head_to_head.save(rec, tmp_path / "d02-win")
    assert head_to_head.replay(saved)["summary"]["decision"] == "challenger_wins"

    # 2. Identical sources -> keep_incumbent (never dispatches retest)
    rec_same = evaluation.head_to_head("D02", d02_base, d02_base)
    assert rec_same["summary"]["decision"] == "keep_incumbent"
    assert rec_same["summary"]["reason"] == "identical_source"
    assert rec_same["retest"] is None

    # 3. Challenger AST failure -> challenger_rejected before touching Docker
    monkeypatch.setattr(DockerRunner, "doctor", lambda self: pytest.fail("must stop before Docker"))
    rec_ast = evaluation.head_to_head("D02", d02_base, "import os\ndef net_sales(orders, customers): return []\n")
    assert rec_ast["summary"]["decision"] == "challenger_rejected"
    assert rec_ast["summary"]["reason"] == "challenger_static_rejected"

    # 4. Tampering with summary decision or raw duration fails replay verification even if re-signed
    for mutator in (
        lambda r: r["summary"].__setitem__("decision", "keep_incumbent"),
        lambda r: r["retest"]["raw"][0].__setitem__("incumbent_ns", 1),
        lambda r: r["protocol"].__setitem__("min_geomean", 1.01),
        lambda r: r["gates"]["incumbent"].update(status="wrong_answer"),
        lambda r: r["calibration"]["cleanup_verified"].clear(),
        lambda r: r["retest"]["samples"].pop(),
        lambda r: r["retest"].update(sessions=r["calibration"]["sessions"]),
        lambda r: r.update(options=[]),
    ):
        bad = deepcopy(rec)
        mutator(bad)
        with pytest.raises(ValueError):
            head_to_head.verify_record(bad)
