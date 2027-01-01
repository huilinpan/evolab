"""Black-box independent acceptance for V1.1b (EV-04 + EV-05).

Executes CLI subcommands `evolab diagnose` and `evolab compare` in child processes,
verifying:
- EV-04: factual separation of wrong_answer, invalid_parent, duplicate, timeout,
  hidden-case redaction, replayable public counterexample schema & tamper rejection,
  and gallery snapshot immutability.
- EV-05: auditable alternating pair order, all three required paired outcomes
  (challenger_wins, keep_incumbent, inconclusive) plus challenger_rejected,
  read-only replay verification, tamper rejection, and safe runner_unavailable behavior.
"""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys


def run_cli(*args, expected_exit: int = 0, env=None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [sys.executable, "-m", "evolab", *map(str, args)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == expected_exit, (
        f"CLI failed for {args}: exit={proc.returncode} (expected {expected_exit})\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
    return proc


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def canonical_digest(obj) -> str:
    data = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(data.encode("utf-8")).hexdigest()


def build_synthetic_search_archive(path: Path) -> Path:
    """Create a minimal search.json covering wrong_answer, invalid_parent, duplicate, timeout, and hidden fail."""
    from evolab.benchmarks.d01 import load_cases

    spec, cases = load_cases()
    ok_rows = [{"kind": "list", "value": list(c.expected), "mutated": False} for c in cases]

    pub_wrong = deepcopy(ok_rows)
    pub_wrong[3]["value"] = [1, 1, 1]  # repeated_user public failure

    hid_wrong = deepcopy(ok_rows)
    hid_wrong[5]["value"] = [777666555]  # seed-000 hidden failure

    events = [
        {"seq": 0, "kind": "model", "key": "m0", "value": {"text": '{"action":"propose","parent_id":"n0"}'}},
        {"seq": 1, "kind": "gate", "key": "g0", "value": {
            "status": "ok", "stdout": json.dumps({"status": "ok", "rows": pub_wrong}),
            "stderr": "", "returncode": 0, "container": "acc-g0", "cleanup_verified": True,
        }},
        {"seq": 2, "kind": "model", "key": "m1", "value": {"text": '{"action":"propose","parent_id":"n0"}'}},
        {"seq": 3, "kind": "model", "key": "m2", "value": {"text": '{"action":"propose","parent_id":"n1"}'}},
        {"seq": 4, "kind": "model", "key": "m3", "value": {"text": '{"action":"propose","parent_id":"n2"}'}},
        {"seq": 5, "kind": "gate", "key": "g3", "value": {
            "status": "timeout", "stdout": "", "stderr": "wall limit",
            "returncode": None, "container": "acc-g3", "cleanup_verified": True,
        }},
        {"seq": 6, "kind": "model", "key": "m4", "value": {"text": '{"action":"propose","parent_id":"n3"}'}},
        {"seq": 7, "kind": "gate", "key": "g4", "value": {
            "status": "ok", "stdout": json.dumps({"status": "ok", "rows": hid_wrong}),
            "stderr": "", "returncode": 0, "container": "acc-g4", "cleanup_verified": True,
        }},
    ]
    nodes = [
        {"id": "n0", "parent_id": None, "sha256": "0" * 64, "feedback": {"status": "baseline"}},
        {"id": "n1", "parent_id": "n0", "sha256": "1" * 64, "gate": {"event": 1, "status": "wrong_answer"},
         "feedback": {"status": "wrong_answer"}},
        {"id": "n2", "parent_id": "n1", "sha256": "1" * 64, "reused": "n1",
         "feedback": {"status": "duplicate", "original": "n1"}},
        {"id": "n3", "parent_id": "n2", "sha256": "3" * 64, "gate": {"event": 5, "status": "timeout"},
         "feedback": {"status": "timeout"}},
        {"id": "n4", "parent_id": "n3", "sha256": "4" * 64, "gate": {"event": 7, "status": "wrong_answer"},
         "feedback": {"status": "wrong_answer"}},
    ]
    steps = [
        {"turn": 1, "model_event": 0, "node": "n1", "outcome": "wrong_answer",
         "request": {"context": {"legal_parents": ["n0"]}}},
        {"turn": 2, "model_event": 2, "outcome": "invalid_parent",
         "request": {"context": {"legal_parents": ["n1"]}}},
        {"turn": 3, "model_event": 3, "node": "n2", "outcome": "duplicate",
         "request": {"context": {"legal_parents": ["n1"]}}},
        {"turn": 4, "model_event": 4, "node": "n3", "outcome": "timeout",
         "request": {"context": {"legal_parents": ["n2"]}}},
        {"turn": 5, "model_event": 6, "node": "n4", "outcome": "wrong_answer",
         "request": {"context": {"legal_parents": ["n3"]}}},
    ]
    archive = {
        "schema": 3,
        "config": {"id": "20261226T000000000000Z-acc00001", "task": "D01", "strategy": "B"},
        "events": events,
        "result": {
            "manifest": {"task": "D01", "version": spec.version},
            "runs": [{"strategy": "B", "nodes": nodes, "steps": steps}],
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(archive, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def make_h2h_archive(folder: Path, *, mode: str) -> Path:
    """Create a valid, signed head-to-head archive for black-box CLI replay acceptance."""
    from evolab.benchmarks.tasks import load_task
    from evolab.evaluator.paired import (
        HEAD_TO_HEAD_PROTOCOL,
        LOADS,
        decide_head_to_head,
        fingerprints,
        head_to_head_order,
        head_to_head_statistics,
    )
    from evolab.runner.docker import IMAGE, OPTIONS, worker_for

    _, _, groups = load_task("D01")
    inc_sha = "a" * 64
    chl_sha = "b" * 64

    def rows(phase, inc_ns, chl_ns, *, noisy_first_four=False):
        out = []
        for load in LOADS:
            for i in range(HEAD_TO_HEAD_PROTOCOL["pairs"][phase]):
                inc_val = inc_ns * 2 if (noisy_first_four and load == "sparse" and i < 4) else inc_ns
                out.append({
                    "load": load, "pair": i, "order": head_to_head_order(i),
                    "incumbent_ns": inc_val, "challenger_ns": chl_ns,
                })
        return out

    rec = {
        "schema": "evolab-head-to-head-v1",
        "id": f"20261226T000000000000Z-{mode[:8]:0<8}",
        "task": "D01",
        "protocol": dict(HEAD_TO_HEAD_PROTOCOL),
        "inputs": fingerprints(groups),
        "worker": canonical_digest(worker_for("D01")),
        "image": IMAGE,
        "options": OPTIONS,
        "incumbent": {"id": "incumbent-v1", "sha256": inc_sha},
        "challenger": {"id": "challenger-v2", "sha256": chl_sha},
        "identical_source": False,
        "environment": {"status": "ready"},
        "gates": {"incumbent": {"status": "eligible"}, "challenger": {"status": "eligible"}},
        "challenger_counterexample": None,
        "pilots": {load: 20_000_000 for load in LOADS},
        "calibration": None,
        "retest": None,
        "order_audit": None,
        "summary": None,
    }

    if mode == "rejected":
        rec["gates"]["challenger"] = {"status": "wrong_answer"}
        rec["summary"] = {
            "decision": "challenger_rejected",
            "winner": "incumbent",
            "reason": "challenger_gate_rejected",
            "failed_loads": [],
            "gate_status": "wrong_answer",
        }
    else:
        cal_raw = rows("calibration", 20_000_000, 20_000_000, noisy_first_four=(mode == "inconclusive"))
        cal_stats = head_to_head_statistics(cal_raw, "calibration")
        rec["calibration"] = {
            "state": "complete", "sessions": ["s1", "s2"], "cleanup_verified": [True, True],
            "samples": [], "raw": cal_raw, "warmups": {}, "stats": cal_stats,
        }
        if mode == "inconclusive":
            rec["order_audit"] = cal_stats["order_audit"]
            rec["summary"] = decide_head_to_head(cal_stats, None, identical=False)
        else:
            chl_ns = 12_000_000 if mode == "win" else 19_600_000
            ret_raw = rows("retest", 20_000_000, chl_ns)
            ret_stats = head_to_head_statistics(ret_raw, "retest")
            rec["retest"] = {
                "state": "complete", "sessions": ["s3", "s4"], "cleanup_verified": [True, True],
                "samples": [], "raw": ret_raw, "warmups": {}, "stats": ret_stats,
            }
            rec["order_audit"] = ret_stats["order_audit"]
            dec = decide_head_to_head(cal_stats, ret_stats, identical=False)
            dec.update(G=ret_stats["G"], worst=ret_stats["worst"], interval=ret_stats["interval"])
            rec["summary"] = dec

    from evolab.evaluator.paired import head_to_head_order, paired_trace
    rec["origin"] = "synthetic_fixture"
    for phase in ("calibration", "retest"):
        series = rec[phase]
        if series:
            series["warmups"] = {
                name: [dict(order=head_to_head_order(i), incumbent_ns=20_000_000, challenger_ns=20_000_000)
                       for i in range(rec["protocol"]["warmups"])] for name in rec["pilots"]
            }
            series["samples"] = paired_trace(phase, list(rec["pilots"]), rec["protocol"],
                                             rec["pilots"], series["warmups"], series["raw"])
    for side, gate in rec["gates"].items():
        gate.update(cleanup_verified=True, container="fixture-" + side)
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "head_to_head.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (folder / "checksum.txt").write_text(canonical_digest(rec) + "\n", encoding="ascii")
    return folder


def main() -> None:
    if not __debug__:
        raise SystemExit("acceptance requires enabled assertions")
    parser = argparse.ArgumentParser()
    parser.add_argument("gallery", type=Path, help="path to docs/index.html")
    parser.add_argument("--out", type=Path, required=True, help="new output directory")
    args = parser.parse_args()

    root = args.out
    assert not root.exists(), f"choose a new output directory: {root}"
    root.mkdir(parents=True)

    gallery_before = sha256(args.gallery.read_bytes()).hexdigest()

    # ----- EV-04 Acceptance -----
    # 1. Gallery snapshot failure attribution
    gal_out = root / "ev04-gallery"
    run_cli("diagnose", "--snapshot", args.gallery, "--out", gal_out, expected_exit=0)
    gal_attr = read_json(gal_out / "attribution.json")
    assert gal_attr["counts"] == {
        "duplicate": 23, "invalid_parent": 6, "invalid_source": 5, "wrong_answer": 3, "repeated_hypothesis": 1,
    }

    # 2. Search archive attribution (wrong_answer + invalid_parent + duplicate + timeout + hidden redacted)
    arch_file = build_synthetic_search_archive(root / "inputs" / "search.json")
    arch_out = root / "ev04-archive"
    run_cli("diagnose", "--archive", arch_file, "--out", arch_out, expected_exit=0)
    arch_attr = read_json(arch_out / "attribution.json")
    ces = read_json(arch_out / "counterexamples.json")
    assert arch_attr["counts"] == {"wrong_answer": 2, "invalid_parent": 1, "duplicate": 1, "timeout": 1}
    assert len(ces) == 1 and ces[0]["case_id"] == "repeated_user" and ces[0]["replayable"] is True
    for artifact in arch_out.iterdir():
        txt = artifact.read_text(encoding="utf-8")
        assert "777666555" not in txt and "seed-000" not in txt

    # 3. Counterexample replay guards (tampered expected, unsafe AST, disabled Docker endpoint)
    ce_path = root / "inputs" / "ce_valid.json"
    ce_path.write_text(json.dumps(ces[0], ensure_ascii=False), encoding="utf-8")
    ce_tampered = deepcopy(ces[0])
    ce_tampered["expected"] = [0, 0, 0]
    ce_tampered["sha256"] = canonical_digest({k: v for k, v in ce_tampered.items() if k != "sha256"})
    ce_bad_path = root / "inputs" / "ce_tampered.json"
    ce_bad_path.write_text(json.dumps(ce_tampered, ensure_ascii=False), encoding="utf-8")

    valid_py = root / "inputs" / "valid.py"
    valid_py.write_text("def rolling_unique(events, window):\n    return [0 for _ in events]\n", encoding="utf-8")
    unsafe_py = root / "inputs" / "unsafe.py"
    unsafe_py.write_text("import os\ndef rolling_unique(events, window):\n    return []\n", encoding="utf-8")

    run_cli("diagnose", "--replay-counterexample", ce_bad_path, "--source", valid_py,
            "--out", root / "ev04-tampered", expected_exit=2)
    assert not (root / "ev04-tampered").exists()

    run_cli("diagnose", "--replay-counterexample", ce_path, "--source", unsafe_py,
            "--out", root / "ev04-unsafe", expected_exit=1)
    assert read_json(root / "ev04-unsafe" / "replay.json")["replayed_status"] == "invalid_source"

    disabled_env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP") if k in os.environ}
    disabled_env.update(DOCKER_HOST="disabled", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    run_cli("diagnose", "--replay-counterexample", ce_path, "--source", valid_py,
            "--out", root / "ev04-unavail", expected_exit=2, env=disabled_env)
    assert read_json(root / "ev04-unavail" / "replay.json")["replayed_status"] == "runner_unavailable"

    # ----- EV-05 Acceptance -----
    ev05_results = {}
    for mode, exp_decision, exp_winner in [
        ("win", "challenger_wins", "challenger"),
        ("keep", "keep_incumbent", "incumbent"),
        ("inconclusive", "inconclusive", "incumbent"),
        ("rejected", "challenger_rejected", "incumbent"),
    ]:
        src_dir = make_h2h_archive(root / "inputs" / f"h2h-{mode}", mode=mode)
        rep_dir = root / f"ev05-replay-{mode}"
        run_cli("compare", "--replay", src_dir, "--out", rep_dir, expected_exit=0)
        rec = read_json(rep_dir / "head_to_head.json")
        assert rec["summary"]["decision"] == exp_decision
        assert rec["summary"]["winner"] == exp_winner
        if mode in ("win", "keep"):
            assert rec["order_audit"]["verified"] is True
            assert (rec["order_audit"]["even_pairs"], rec["order_audit"]["odd_pairs"]) == (20, 20)
        ev05_results[mode] = rec["summary"]

    # Tamper detection (re-signed checksum must still fail closed!)
    tamper_rejected = {}
    base_win = read_json(root / "inputs" / "h2h-win" / "head_to_head.json")
    for tname, mutate in [
        ("swapped_order", lambda r: r["retest"]["raw"][0].__setitem__("order", ["challenger", "incumbent"])),
        ("forged_decision", lambda r: r["summary"].__setitem__("decision", "keep_incumbent")),
        ("altered_duration", lambda r: r["retest"]["raw"][0].__setitem__("challenger_ns", 100)),
    ]:
        tdir = root / "inputs" / f"tamper-{tname}"
        tdir.mkdir(parents=True)
        bad = deepcopy(base_win)
        mutate(bad)
        (tdir / "head_to_head.json").write_text(json.dumps(bad), encoding="utf-8")
        (tdir / "checksum.txt").write_text(canonical_digest(bad) + "\n", encoding="ascii")
        tout = root / f"ev05-tamper-{tname}"
        proc = run_cli("compare", "--replay", tdir, "--out", tout, expected_exit=2)
        assert not tout.exists()
        tamper_rejected[tname] = proc.stderr.strip()

    # Live compare with disabled Docker endpoint -> inconclusive/runner_unavailable, never runs on host
    inc_py = root / "inputs" / "inc.py"
    inc_py.write_text("def rolling_unique(events, window):\n    return [0 for _ in events]\n", encoding="utf-8")
    chl_py = root / "inputs" / "chl.py"
    chl_py.write_text("def rolling_unique(events, window):\n    return [1 for _ in events]\n", encoding="utf-8")
    run_cli("compare", "--task", "D01", "--incumbent", inc_py, "--challenger", chl_py,
            "--out", root / "ev05-live-unavail", expected_exit=2, env=disabled_env)
    assert read_json(root / "ev05-live-unavail" / "head_to_head.json")["summary"]["reason"] == "runner_unavailable"

    gallery_after = sha256(args.gallery.read_bytes()).hexdigest()
    assert gallery_before == gallery_after

    summary = {
        "gallery_unchanged": True,
        "ev04_gallery_counts": gal_attr["counts"],
        "ev04_archive_counts": arch_attr["counts"],
        "ev04_public_counterexample_id": ces[0]["case_id"],
        "ev04_hidden_redacted": True,
        "ev04_tampered_counterexample_rejected": True,
        "ev05_outcomes": ev05_results,
        "ev05_tamper_rejected": tamper_rejected,
        "ev05_unavailable_safe_stop": True,
    }
    (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"V1.1b accepted: EV-04 & EV-05 verified. See {root / 'summary.json'}")


if __name__ == "__main__":
    main()
