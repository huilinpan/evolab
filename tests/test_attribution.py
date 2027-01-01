"""EV-04: factual failure attribution and replayable counterexamples.

Never executes candidate code on the host; all candidate replay goes through
verdicts or an injected/isolated runner boundary.
"""
from copy import deepcopy
import json

import pytest

from evolab import cli
from evolab.benchmarks.d01 import load_cases
from evolab.benchmarks.tasks import load_task
from evolab.contracts import ExecutionResult, digest
from evolab.evaluator.judge import judge
from evolab.runner.docker import DockerRunner
from test_search import FIRST, REVISION, Script, proposal, rig


def _exec_ok(rows):
    return ExecutionResult(
        status="ok",
        stdout=json.dumps({"status": "ok", "rows": rows}),
        returncode=0,
        container="fake-gate-1",
        cleanup_verified=True,
    )


def test_public_counterexample_extraction_and_hidden_redaction():
    from evolab.evaluator.judge import counterexample_from_verdict

    spec, cases = load_cases()
    public_ids = {c.id for c in spec.examples}

    # 1. Public wrong_answer on repeated_user (index 3 in cases)
    rows = [{"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]
    rows[3]["value"] = [1, 1, 1]
    verdict = judge(_exec_ok(rows), cases)
    assert verdict.status == "wrong_answer" and verdict.case_id == "repeated_user"

    ce = counterexample_from_verdict(verdict, cases, task="D01", public_ids=public_ids)
    assert ce is not None
    assert ce["task"] == "D01"
    assert ce["case_scope"] == "public"
    assert ce["replayable"] is True
    assert ce["case_id"] == "repeated_user"
    assert ce["observed_status"] == "wrong_answer"
    assert ce["first_diff_index"] == 2
    assert ce["expected"] == [1, 1, 2]
    assert ce["observed_actual"] == [1, 1, 1]
    assert ce["inputs"]["window"] == cases[3].window
    assert ce["sha256"]

    # 2. Public input_mutated & invalid_type also produce replayable public counterexamples
    rows_mut = [{"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]
    rows_mut[3]["mutated"] = True
    ce_mut = counterexample_from_verdict(judge(_exec_ok(rows_mut), cases), cases, task="D01", public_ids=public_ids)
    assert ce_mut["case_scope"] == "public" and ce_mut["observed_status"] == "input_mutated" and ce_mut["replayable"] is True

    rows_type = [{"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]
    rows_type[3]["value"] = [True, 1, 2]
    ce_type = counterexample_from_verdict(judge(_exec_ok(rows_type), cases), cases, task="D01", public_ids=public_ids)
    assert ce_type["case_scope"] == "public" and ce_type["observed_status"] == "invalid_type" and ce_type["first_diff_index"] == 0

    # 3. Hidden / random seed case MUST be strictly redacted (zero input/expected/actual leakage)
    hidden_idx = next(i for i, c in enumerate(cases) if c.id not in public_ids)
    rows_hid = [{"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]
    rows_hid[hidden_idx]["value"] = [987654321]
    verdict_hid = judge(_exec_ok(rows_hid), cases)
    ce_hid = counterexample_from_verdict(verdict_hid, cases, task="D01", public_ids=public_ids)
    assert ce_hid["case_scope"] == "hidden_redacted"
    assert ce_hid["replayable"] is False
    assert ce_hid["case_id"] is None
    assert ce_hid["inputs"] is None and ce_hid["expected"] is None and ce_hid["observed_actual"] is None
    assert "987654321" not in json.dumps(ce_hid)
    assert cases[hidden_idx].id not in json.dumps(ce_hid)

    # 4. Transport timeout has no case-level counterexample
    v_timeout = judge(ExecutionResult(status="timeout", stderr="wall exceeded"), cases)
    assert counterexample_from_verdict(v_timeout, cases, task="D01", public_ids=public_ids) is None


@pytest.mark.parametrize("task", ["D01", "D02", "D03"])
def test_same_counterexample_replay_reproduces_resolves_and_rejects_tampering(task):
    from evolab.evaluator.judge import counterexample_from_verdict, replay_counterexample, to_case

    spec, cases, _ = load_task(task)
    public_ids = {c.id for c in spec.examples}
    target_idx = 1  # non-empty public case across D01, D02, D03
    target = cases[target_idx]

    rows = [{"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]
    bad_output = [v + 99 for v in target.expected]
    rows[target_idx]["value"] = bad_output
    ce = counterexample_from_verdict(judge(_exec_ok(rows), cases), cases, task=task, public_ids=public_ids)
    assert ce["case_id"] == target.id and ce["replayable"] is True

    rebuilt = to_case(ce)
    assert rebuilt == target

    # Same bad execution reproduces exact failure
    rep_same = replay_counterexample(ce, _exec_ok([{"kind": "list", "value": bad_output, "mutated": False}]))
    assert rep_same["reproduced"] is True
    assert rep_same["resolved"] is False
    assert rep_same["changed_failure"] is False
    assert rep_same["replayed_status"] == "wrong_answer"
    assert rep_same["replayed_index"] == ce["first_diff_index"]

    # Correct execution resolves it
    rep_fix = replay_counterexample(ce, _exec_ok([{"kind": "list", "value": list(target.expected), "mutated": False}]))
    assert rep_fix["reproduced"] is False
    assert rep_fix["resolved"] is True
    assert rep_fix["replayed_status"] == "eligible"

    # Different failure class (input_mutated) is flagged as changed_failure, not reproduced
    rep_diff = replay_counterexample(ce, _exec_ok([{"kind": "list", "value": list(target.expected), "mutated": True}]))
    assert rep_diff["reproduced"] is False
    assert rep_diff["resolved"] is False
    assert rep_diff["changed_failure"] is True

    # Tampering with expected answer or sha256 fails closed
    tampered = deepcopy(ce)
    tampered["expected"] = [0] * len(ce["expected"])
    with pytest.raises(ValueError):
        to_case(tampered)

    tampered_rehash = deepcopy(tampered)
    tampered_rehash["sha256"] = digest({k: v for k, v in tampered.items() if k != "sha256"})
    with pytest.raises(ValueError, match="oracle|expected"):
        to_case(tampered_rehash)


def test_attribution_distinguishes_wrong_answer_invalid_parent_duplicate_and_timeout(rig):
    from evolab.agent import attribution
    from evolab.agent.memory import failure_summary

    # Build a real synthetic search record containing:
    # 1) wrong_answer (FIRST), 2) invalid_parent (proposing from n0 when only n1 legal),
    # 3) duplicate (exact same source as n1), 4) timeout (custom source hitting timeout in gate).
    timeout_src = "def rolling_unique(events, window):\n    # slow marker\n    return [0 for _ in events]\n"
    original_execute = rig.execute

    def execute_with_timeout(candidate, cases):
        if "slow marker" in candidate.source:
            return ExecutionResult(
                status="timeout",
                stderr="wall timeout",
                container=f"timeout-{len(rig.gates)}",
                cleanup_verified=True,
            )
        return original_execute(candidate, cases)

    rig.execute = execute_with_timeout
    script = Script(
        proposal("n0", FIRST),         # turn 1 -> n1 wrong_answer on public repeated_user
        proposal("n0", REVISION),      # turn 2 -> invalid_parent (only n1 is legal in strategy B)
        proposal("n1", FIRST),         # turn 3 -> n2 duplicate (reuses n1, advances latest to n2)
        proposal("n2", timeout_src),   # turn 4 -> n3 timeout
        proposal("n1", REVISION),      # turn 5 -> invalid_parent (n3 is latest)
    )
    record = rig.run(strategy="B", adapter=script)
    report = attribution.attribute_search_record(record)

    assert report["schema"] == "evolab-failure-attribution-v1"
    assert report["task"] == "D01"
    counts = report["counts"]
    assert counts["wrong_answer"] == 1
    assert counts["invalid_parent"] == 2
    assert counts["duplicate"] == 1
    assert counts["timeout"] == 1

    by_turn = {item["turn"]: item for item in report["failures"]}
    assert by_turn[1]["category"] == "wrong_answer"
    assert by_turn[1]["factual_basis"] == "observed_gate"
    assert by_turn[1]["replayable"] is True
    assert by_turn[1]["counterexample"]["case_id"] == "repeated_user"

    assert by_turn[2]["category"] == "invalid_parent"
    assert by_turn[2]["factual_basis"] == "observed_action"
    assert by_turn[2]["replayable"] is False
    assert by_turn[2]["evidence"]["legal_parents"] == ["n1"]

    assert by_turn[3]["category"] == "duplicate"
    assert by_turn[3]["factual_basis"] == "observed_dedup"
    assert by_turn[3]["replayable"] is False
    assert by_turn[3]["evidence"]["reused"] == "n1"

    assert by_turn[4]["category"] == "timeout"
    assert by_turn[4]["factual_basis"] == "observed_gate"
    assert by_turn[4]["replayable"] is False
    assert by_turn[4]["counterexample"] is None

    # Repeat pattern tracks factual repeated categories without guessing root causes
    assert any(p["category"] == "invalid_parent" and p["count"] == 2 for p in report["repeated_patterns"])

    # memory.failure_summary stays consistent with attribution counts
    mem_summary = failure_summary(record["result"]["runs"][0])
    assert mem_summary["by_category"]["wrong_answer"] == 1
    assert mem_summary["by_category"]["invalid_parent"] == 2
    assert mem_summary["by_category"]["duplicate"] == 1
    assert mem_summary["by_category"]["timeout"] == 1


def test_attribution_on_public_gallery_snapshot_and_cli_diagnose(tmp_path, monkeypatch, rig):
    from evolab.agent import attribution
    from evolab.agent.archive import save

    gallery = cli.Path(__file__).resolve().parents[1] / "docs" / "index.html"
    snap_out = tmp_path / "diag-gallery"
    assert cli.main(["diagnose", "--snapshot", str(gallery), "--out", str(snap_out)]) == 0
    assert {p.name for p in snap_out.iterdir()} == {"attribution.json", "counterexamples.json", "report.md"}
    data = json.loads((snap_out / "attribution.json").read_text(encoding="utf-8"))
    assert data["counts"] == {
        "duplicate": 23,
        "invalid_parent": 6,
        "invalid_source": 5,
        "wrong_answer": 3,
        "repeated_hypothesis": 1,
    }
    # Existing directory refused
    assert cli.main(["diagnose", "--snapshot", str(gallery), "--out", str(snap_out)]) == 2

    # Archive diagnose + isolated counterexample replay via CLI
    record = rig.run(strategy="B")
    saved = save(record, tmp_path / "runs")
    arch_out = tmp_path / "diag-archive"
    assert cli.main(["diagnose", "--archive", str(saved), "--out", str(arch_out)]) == 0
    ces = json.loads((arch_out / "counterexamples.json").read_text(encoding="utf-8"))
    assert len(ces) == 1 and ces[0]["case_id"] == "repeated_user"

    ce_file = tmp_path / "ce.json"
    ce_file.write_text(json.dumps(ces[0], ensure_ascii=False), encoding="utf-8")
    bad_src = tmp_path / "bad.py"
    bad_src.write_text(FIRST, encoding="utf-8")
    good_src = tmp_path / "good.py"
    good_src.write_text(REVISION, encoding="utf-8")

    # Mock DockerRunner so no host execution occurs and replay goes through runner.execute([case])
    seen_calls = []

    def fake_doctor(self):
        return {"status": "ready", "python": "3.12.14", "image": "test-image",
                "wall_seconds": 10, "stream_bytes": 65536, "protocol_bytes": 4194304,
                "probe_container": "probe-1", "probe_cleanup_verified": True}

    def fake_execute(self, candidate, cases):
        assert len(cases) == 1 and cases[0].id == "repeated_user"
        seen_calls.append(candidate.sha256)
        val = [1, 1, 1] if candidate.source == FIRST else [1, 1, 2]
        return _exec_ok([{"kind": "list", "value": val, "mutated": False}])

    monkeypatch.setattr(DockerRunner, "doctor", fake_doctor)
    monkeypatch.setattr(DockerRunner, "execute", fake_execute)

    rep_bad_out = tmp_path / "replay-bad"
    assert cli.main(["diagnose", "--replay-counterexample", str(ce_file),
                     "--source", str(bad_src), "--out", str(rep_bad_out)]) == 1
    rep_bad = json.loads((rep_bad_out / "replay.json").read_text(encoding="utf-8"))
    assert rep_bad["reproduced"] is True and rep_bad["resolved"] is False

    rep_good_out = tmp_path / "replay-good"
    assert cli.main(["diagnose", "--replay-counterexample", str(ce_file),
                     "--source", str(good_src), "--out", str(rep_good_out)]) == 0
    rep_good = json.loads((rep_good_out / "replay.json").read_text(encoding="utf-8"))
    assert rep_good["reproduced"] is False and rep_good["resolved"] is True
    assert len(seen_calls) == 2

    # When Docker is unavailable, must return exit 2 and never execute candidate on host
    monkeypatch.setattr(DockerRunner, "doctor", lambda self: {"status": "runner_unavailable", "error": "down"})
    monkeypatch.setattr(DockerRunner, "execute", lambda *a, **kw: pytest.fail("must not execute when unavailable"))
    unavail_out = tmp_path / "replay-unavail"
    assert cli.main(["diagnose", "--replay-counterexample", str(ce_file),
                     "--source", str(bad_src), "--out", str(unavail_out)]) == 2
    assert json.loads((unavail_out / "replay.json").read_text(encoding="utf-8"))["replayed_status"] == "runner_unavailable"

    # Unsafe source (import os) must fail static AST check before touching Docker
    unsafe_src = tmp_path / "unsafe.py"
    unsafe_src.write_text("import os\ndef rolling_unique(events, window): return []\n", encoding="utf-8")
    monkeypatch.setattr(DockerRunner, "doctor", lambda self: pytest.fail("must stop at AST check"))
    unsafe_out = tmp_path / "replay-unsafe"
    assert cli.main(["diagnose", "--replay-counterexample", str(ce_file),
                     "--source", str(unsafe_src), "--out", str(unsafe_out)]) == 1
    assert json.loads((unsafe_out / "replay.json").read_text(encoding="utf-8"))["replayed_status"] == "invalid_source"


def test_hidden_case_failure_is_redacted_in_search_attribution(tmp_path, rig):
    from evolab.agent import attribution
    from evolab.agent.archive import save

    original_execute = rig.execute
    secret_src = "def rolling_unique(events, window):\n    # hidden fail\n    return [0 for _ in events]\n"

    def fail_on_hidden(candidate, cases):
        if "hidden fail" in candidate.source:
            rows = [{"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]
            # Index 5 is first random seed case (seed-000), outside public examples!
            rows[5]["value"] = [555444333]
            return _exec_ok(rows)
        return original_execute(candidate, cases)

    rig.execute = fail_on_hidden
    record = rig.run(strategy="B", adapter=Script(proposal("n0", secret_src)))
    saved = save(record, tmp_path / "hidden-run")
    out = tmp_path / "diag-hidden"
    assert cli.main(["diagnose", "--archive", str(saved), "--out", str(out)]) == 0
    attr = json.loads((out / "attribution.json").read_text(encoding="utf-8"))
    ces = json.loads((out / "counterexamples.json").read_text(encoding="utf-8"))
    assert attr["counts"]["wrong_answer"] == 1
    assert attr["replayable_counterexamples"] == 0 and ces == []
    failure = attr["failures"][0]
    assert failure["replayable"] is False
    assert failure["counterexample"]["case_scope"] == "hidden_redacted"
    for p in out.iterdir():
        text = p.read_text(encoding="utf-8")
        assert "555444333" not in text and "seed-000" not in text


def test_untrusted_feedback_cannot_publish_an_unlisted_input():
    from evolab.agent import attribution
    case = dict(id="private", events=[[100, 44]], window=9, expected=[1], actual=[0])
    assert attribution._counterexample_from_feedback_example("D01", case, "wrong_answer") is None
    case["id"] = "repeated_user"
    assert attribution._counterexample_from_feedback_example("D01", case, "wrong_answer") is None


def test_public_replay_checks_identity_and_observed_output():
    from evolab.evaluator.judge import counterexample_from_verdict, replay_counterexample, to_case
    spec, cases, _ = load_task("D01")
    rows = [{"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]
    rows[1]["value"] = [-1] * len(cases[1].expected)
    ce = counterexample_from_verdict(judge(_exec_ok(rows), cases), cases, task="D01",
                                     public_ids={c.id for c in spec.examples})
    other = _exec_ok([{**rows[1], "value": [-2] * len(cases[1].expected)}])
    assert replay_counterexample(ce, other)["reproduced"] is False
    ce["case_id"] = "not-published"
    ce["sha256"] = digest({k: v for k, v in ce.items() if k != "sha256"})
    with pytest.raises(ValueError):
        to_case(ce)

