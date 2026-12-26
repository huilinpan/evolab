"""Opt in with EVOLAB_DOCKER_TESTS=1. Missing isolation is a failure when requested."""
import json
import os

import pytest

from evolab.benchmarks.d01 import load_cases, reference
from evolab.benchmarks.fixtures import COUNTS
from evolab.contracts import Candidate, Case
from evolab.evaluator.judge import judge
from evolab.runner.docker import DockerRunner, OUTPUT_BYTES, PROTOCOL_BYTES
from evolab.verification import replay, save, verify

pytestmark = [pytest.mark.docker, pytest.mark.skipif(
    os.getenv("EVOLAB_DOCKER_TESTS") != "1", reason="explicit Docker integration run required")]


def test_all_handwritten_candidates_in_fresh_containers(tmp_path):
    batch = verify(DockerRunner())
    save(batch, tmp_path)
    assert batch["status"] == "passed", (batch["environment"], [
        (r["candidate"]["id"], r["verdict"]) for r in batch["records"] if not r["matched"]])
    records = {row["candidate"]["id"]: row for row in batch["records"]}
    assert len(records) == 15
    assert len({r["execution"]["container"] for r in records.values()}) == 15
    assert all(r["execution"]["cleanup_verified"] for r in records.values())
    assert records["lossy_set"]["verdict"]["case_id"] == "repeated_user"
    assert records["closed_left"]["verdict"]["case_id"] == "left_edge"
    assert records["after_timeout"]["verdict"]["status"] == "eligible"
    assert records["stalled"]["verdict"]["status"] == "timeout"
    assert records["noisy"]["verdict"]["status"] == "output_limit"
    assert len(records["noisy"]["execution"]["stderr"]) == OUTPUT_BYTES
    assert replay(tmp_path, "latest") == batch


def test_fresh_interpreter_per_candidate():
    runner = DockerRunner()
    assert runner.doctor()["status"] == "ready"
    fixture = Candidate(id="state", source="""
calls = 0
def rolling_unique(events, window):
    global calls
    calls += 1
    return [calls]
""")
    results = [runner.execute(fixture, load_cases()[1][:1]) for _ in range(2)]
    assert results[0].container != results[1].container
    for result in results:
        assert result.status == "ok" and result.cleanup_verified
        assert json.loads(result.stdout)["rows"][0]["value"] == [1]


def test_exit_classification_oom_and_recovery():
    runner = DockerRunner()
    assert runner.doctor()["status"] == "ready"
    cases = load_cases()[1][1:3]
    plan = [
        ("oom", "def rolling_unique(events, window):\n    x = [0] * 80_000_000\n    return []\n",
         "memory_limit", "512 MiB"),
        ("exit137", "import os\ndef rolling_unique(events, window):\n    os._exit(137)\n",
         "runtime_error", "code 137"),
        ("exit3", "import os\ndef rolling_unique(events, window):\n    os._exit(3)\n",
         "runtime_error", "code 3"),
        ("recover", COUNTS, "eligible", ""),
    ]
    for cid, source, expected, marker in plan:
        res = runner.execute(Candidate(id=cid, source=source), cases)
        assert res.cleanup_verified and res.container.startswith("evolab-d01-")
        verdict = judge(res, cases)
        assert verdict.status == expected, (cid, res, verdict)
        if marker:
            assert marker in verdict.detail
    assert runner.ready


def test_log_separation_limits_and_large_d01_workloads():
    runner = DockerRunner()
    assert runner.doctor()["status"] == "ready"
    small = load_cases()[1][1:4]

    noisy_ok = Candidate(id="debug_ok", source="print('load-debug')\n" + COUNTS.replace(
        "    counts, result = {}, []", "    print('call-debug')\n    counts, result = {}, []"))
    res_dbg = runner.execute(noisy_ok, small)
    assert res_dbg.cleanup_verified and judge(res_dbg, small).status == "eligible"
    assert "load-debug" in res_dbg.stderr and "call-debug" in res_dbg.stderr

    proto_big = Candidate(id="proto_overflow", source=(
        "def rolling_unique(events, window):\n    return [10**9] * 500_000\n"))
    res_proto = runner.execute(proto_big, small[:1])
    assert res_proto.cleanup_verified and res_proto.status == "protocol_error"
    assert len(res_proto.stdout) == PROTOCOL_BYTES
    assert judge(res_proto, small[:1]).status == "protocol_error"

    log_big = Candidate(id="log_overflow", source=(
        "def rolling_unique(events, window):\n    print('z' * 100000)\n    return [1]\n"))
    res_log = runner.execute(log_big, small[:1])
    assert res_log.cleanup_verified and res_log.status == "output_limit"
    assert len(res_log.stderr) == OUTPUT_BYTES
    assert judge(res_log, small[:1]).status == "output_limit"

    quad = [Case(id=f"w4096-{k}", events=[(k, u) for u in range(4096)],
                 window=5, expected=tuple(range(1, 4097))) for k in range(4)]
    res_quad = runner.execute(Candidate(id="counts_4x4096", source=COUNTS), quad)
    assert res_quad.cleanup_verified and len(res_quad.stdout) == 77684 > OUTPUT_BYTES
    assert judge(res_quad, quad).status == "eligible"

    events_20k, t = [], 0
    for i in range(20000):
        t += i % 3
        events_20k.append((t, (i * 7919) % 5000))
    expected_20k = []
    counts_ref, left = {}, 0
    for now, uid in events_20k:
        counts_ref[uid] = counts_ref.get(uid, 0) + 1
        while events_20k[left][0] <= now - 300:
            old = events_20k[left][1]
            counts_ref[old] -= 1
            if not counts_ref[old]:
                del counts_ref[old]
            left += 1
        expected_20k.append(len(counts_ref))
    assert expected_20k[:500] == reference(events_20k[:500], 300)
    case_20k = [Case(id="p18-20000", events=events_20k, window=300, expected=expected_20k)]
    res_20k = runner.execute(Candidate(id="counts_20k", source=COUNTS), case_20k)
    assert res_20k.cleanup_verified and len(res_20k.stdout) > OUTPUT_BYTES
    assert judge(res_20k, case_20k).status == "eligible"


def test_non_json_return_types_and_runtime_error_case_id():
    runner = DockerRunner()
    assert runner.doctor()["status"] == "ready"
    cases = load_cases()[1][:5]

    checks = [
        ("nan_list", "def rolling_unique(events, window):\n    return [float('nan')] * len(events)\n",
         "invalid_type", "same_second", 0, "float"),
        ("set_list", "def rolling_unique(events, window):\n    return [set() for _ in events]\n",
         "invalid_type", "same_second", 0, "set"),
        ("bool_before_set", "def rolling_unique(events, window):\n    return [True, set()] if events else []\n",
         "invalid_type", "same_second", 0, "bool"),
        ("case_exc", (
            "def rolling_unique(events, window):\n"
            "    if len(events) == 3 and events[1] == (3, 1):\n"
            "        raise IndexError('targeted')\n"
            "    return [len({u for t, u in events[:i + 1] if now - window < t <= now})\n"
            "            for i, (now, _) in enumerate(events)]\n"),
         "runtime_error", "repeated_user", None, "IndexError"),
        ("load_exc", "1 / 0\ndef rolling_unique(events, window):\n    return []\n",
         "runtime_error", None, None, "ZeroDivisionError"),
    ]
    for cid, source, exp_status, exp_case, exp_idx, exp_detail in checks:
        res = runner.execute(Candidate(id=cid, source=source), cases)
        assert res.cleanup_verified
        v = judge(res, cases)
        assert (v.status, v.case_id, v.index) == (exp_status, exp_case, exp_idx), (cid, res, v)
        assert exp_detail in v.detail
