"""Black-box independent acceptance for EV-01 to EV-03 early-stopping replay.

Runs `python -m evolab stopping` in child processes and verifies:
1. 105-row exact parity against the independently supplied reference CSV.
2. Public baseline totals, 27/21/6 slot separation, and D03-2C spotlight.
3. Byte-for-byte immutability of docs/index.html.
4. Prefix causality (replacing future suffix does not change early stop points).
5. Corrupt, empty, unstarted-without-noise-evidence, and adversarial XSS inputs.
"""
import argparse
import csv
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import subprocess
import sys


EXPECTED_BASELINES = {
    "full": (123, 159_608, 21, "0.00%"),
    "max_5": (103, 129_954, 19, "2.76%"),
    "max_4": (83, 100_766, 15, "18.72%"),
    "stale_2": (87, 109_777, 16, "47.71%"),
    "stale_3": (109, 139_395, 19, "18.72%"),
}

CSV_CONDITION_TO_POLICY = {
    "完整记录": "full",
    "最多五次": "max_5",
    "最多四次": "max_4",
    "连续两次未换最佳": "stale_2",
    "连续三次未换最佳": "stale_3",
}


def run_cli(snapshot: Path, out: Path, *, expected_exit: int = 0) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [sys.executable, "-m", "evolab", "stopping", "--snapshot", str(snapshot), "--out", str(out)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert proc.returncode == expected_exit, (
        f"unexpected exit {proc.returncode} (expected {expected_exit}) for {out}\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
    return proc


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def check_105_rows(ref_csv: Path, out_dir: Path, summary: dict) -> int:
    with ref_csv.open(encoding="utf-8-sig", newline="") as f:
        ref_rows = list(csv.DictReader(f))
    assert len(ref_rows) == 105, f"expected 105 reference rows, got {len(ref_rows)}"

    with (out_dir / "routes.csv").open(encoding="utf-8-sig", newline="") as f:
        actual_rows = list(csv.DictReader(f))
    assert len(actual_rows) == 105, f"expected 105 exported CSV rows, got {len(actual_rows)}"

    actual_by_key = {(r["policy_id"], r["route_id"]): r for r in actual_rows}
    matrix_by_key = {(r["policy_id"], r["route_id"]): r for r in summary["matrix"]}
    assert len(actual_by_key) == 105 and len(matrix_by_key) == 105

    for ref in ref_rows:
        pid = CSV_CONDITION_TO_POLICY[ref["停止条件"]]
        route = ref["路线"]
        key = (pid, route)
        csv_row = actual_by_key[key]
        json_row = matrix_by_key[key]

        exp_req = int(ref["截取请求数"])
        exp_tok = int(ref["截取Tokens"])
        exp_best = ref["截取后最佳"]
        exp_full_best = ref["完整最佳"]
        exp_g = float(ref["截取后G"])
        exp_full_g = float(ref["完整G"])
        exp_loss = float(ref["相对G损失比例"])
        exp_same = int(ref["选中相同节点"])

        assert int(csv_row["stop_requests"]) == json_row["stop_requests"] == exp_req, key
        assert int(csv_row["stop_tokens"]) == json_row["stop_tokens"] == exp_tok, key
        assert csv_row["stop_best"] == json_row["stop_best"] == exp_best, key
        assert csv_row["full_best"] == json_row["full_best"] == exp_full_best, key
        assert int(csv_row["same_best"]) == int(json_row["same_best"]) == exp_same, key
        assert math.isclose(float(csv_row["stop_best_g"]), exp_g, rel_tol=1e-12, abs_tol=1e-12), key
        assert math.isclose(json_row["stop_best_g"], exp_g, rel_tol=1e-12, abs_tol=1e-12), key
        assert math.isclose(float(csv_row["full_best_g"]), exp_full_g, rel_tol=1e-12, abs_tol=1e-12), key
        assert math.isclose(json_row["full_best_g"], exp_full_g, rel_tol=1e-12, abs_tol=1e-12), key
        assert math.isclose(float(csv_row["relative_g_loss"]), exp_loss, rel_tol=1e-12, abs_tol=1e-12), key
        assert math.isclose(json_row["relative_g_loss"], exp_loss, rel_tol=1e-12, abs_tol=1e-12), key
    return len(ref_rows)


def check_html_security(html: str) -> None:
    assert "default-src 'none'" in html
    assert not re.search(r'(?:src|href)\s*=\s*["\']https?://', html, re.IGNORECASE)
    assert "innerHTML" not in html
    assert '<script id="stopping-data" type="application/json">' in html


def main() -> None:
    if not __debug__:
        raise SystemExit("acceptance requires enabled assertions")
    parser = argparse.ArgumentParser()
    parser.add_argument("snapshot", type=Path, help="path to docs/index.html")
    parser.add_argument("reference_csv", type=Path, help="path to 105-row reference CSV")
    parser.add_argument("--out", type=Path, required=True, help="new acceptance output directory")
    args = parser.parse_args()

    root = args.out
    assert not root.exists(), f"choose a new output directory: {root}"
    root.mkdir(parents=True)

    gallery_before = sha256(args.snapshot.read_bytes()).hexdigest()

    # 1. Public gallery export & 105-row exact check
    public_out = root / "public"
    run_cli(args.snapshot, public_out, expected_exit=0)
    assert {p.name for p in public_out.iterdir()} == {"summary.json", "routes.csv", "report.html"}

    summary = read_json(public_out / "summary.json")
    assert summary["schema"] == "evolab-stopping-replay-v1"
    assert summary["evidence_scope"] == "historical_prefix_replay_only"
    assert summary["source"]["format"] == "gallery_snapshot"
    ov = summary["overview"]
    assert (ov["planned_slots"], ov["started_routes"], ov["not_started_slots"]) == (27, 21, 6)
    assert (ov["total_requests"], ov["total_tokens"]) == (123, 159_608)
    assert len(summary["not_started"]) == 6
    assert {s["route_id"] for s in summary["not_started"]} == {
        "D01-1B", "D01-1C", "D01-1D", "D01-2B", "D01-2C", "D01-2D",
    }

    policy_baselines = {}
    for p in summary["policies"]:
        req, tok, same, max_loss = EXPECTED_BASELINES[p["id"]]
        assert p["requests"] == req, p
        assert p["tokens"] == tok, p
        assert p["same_best_count"] == same, p
        assert f"{p['max_relative_g_loss']:.2%}" == max_loss, p
        policy_baselines[p["id"]] = dict(
            requests=p["requests"],
            tokens=p["tokens"],
            same_best=f"{p['same_best_count']}/{p['started_routes']}",
            max_relative_g_loss=f"{p['max_relative_g_loss']:.2%}",
        )

    matched_rows = check_105_rows(args.reference_csv, public_out, summary)
    check_html_security((public_out / "report.html").read_text(encoding="utf-8"))
    assert summary["spotlight"]["route_id"] == "D03-2C"
    assert summary["spotlight"]["breakthrough_step"] == 5

    # Refuses overwriting existing directory
    run_cli(args.snapshot, public_out, expected_exit=2)

    # 2. Causality test via CLI: mutate unseen suffix after step 3 of D03-2C
    raw_html = args.snapshot.read_text(encoding="utf-8")
    raw_snap = json.loads(
        raw_html.split('<script id="snapshot" type="application/json">', 1)[1].split("</script>", 1)[0]
    )
    mutated = json.loads(json.dumps(raw_snap))
    mutated["runs"]["D03-2C"] = mutated["runs"]["D03-2C"][:3] + [
        {"seq": 4, "event": 999, "outcome": "qualified_local", "back": True, "tokens": 111, "fee": 300,
         "node": "n3", "parent": "n1", "latest": "n2", "best": "n3", "prior_best": "n1", "reused": None, "g": 88.0},
    ]
    causal_in = root / "inputs" / "causal.json"
    causal_in.parent.mkdir(parents=True)
    causal_in.write_text(json.dumps(mutated, ensure_ascii=False), encoding="utf-8")
    causal_out = root / "causal"
    run_cli(causal_in, causal_out, expected_exit=0)
    causal_summary = read_json(causal_out / "summary.json")
    orig_s2 = next(p for p in summary["policies"] if p["id"] == "stale_2")["routes"]["D03-2C"]
    alt_s2 = next(p for p in causal_summary["policies"] if p["id"] == "stale_2")["routes"]["D03-2C"]
    assert (alt_s2["stop_requests"], alt_s2["stop_tokens"], alt_s2["stop_best"], alt_s2["stop_reason"]) == (
        orig_s2["stop_requests"], orig_s2["stop_tokens"], orig_s2["stop_best"], orig_s2["stop_reason"]
    )

    # 3. Empty & unstarted-without-noise-controls snapshots
    unstarted_in = root / "inputs" / "unstarted.json"
    unstarted_in.write_text('{"runs": {"D01-1B": [], "D01-1C": []}}', encoding="utf-8")
    run_cli(unstarted_in, root / "unstarted", expected_exit=0)
    un_summary = read_json(root / "unstarted" / "summary.json")
    assert un_summary["overview"]["started_routes"] == 0
    assert all(s["reason"] == "not_started" for s in un_summary["not_started"])

    empty_in = root / "inputs" / "empty.json"
    empty_in.write_text('{"runs": {}}', encoding="utf-8")
    run_cli(empty_in, root / "empty", expected_exit=0)

    # 4. Adversarial XSS snapshot
    evil_route = '</script><script>alert("xss")</script>'
    evil_node = '<img src=x onerror=alert(1)>'
    xss_in = root / "inputs" / "xss.json"
    xss_in.write_text(json.dumps({
        "runs": {
            evil_route: [
                {"seq": 1, "outcome": "qualified_local", "tokens": 123, "node": evil_node, "parent": "n0",
                 "latest": "n0", "best": evil_node, "prior_best": "n0", "g": 2.5},
            ],
        },
    }, ensure_ascii=False), encoding="utf-8")
    run_cli(xss_in, root / "xss", expected_exit=0)
    xss_html = (root / "xss" / "report.html").read_text(encoding="utf-8")
    check_html_security(xss_html)
    assert evil_route not in xss_html and evil_node not in xss_html

    # 5. Corrupt inputs must all fail closed with exit 2 and no partial directory
    corrupt_cases = {
        "bad_json": "{not valid json",
        "bad_parent": json.dumps({"runs": {"D03-2C": [
            {"seq": 1, "outcome": "qualified_local", "tokens": 100, "node": "n1", "parent": "n99",
             "best": "n1", "prior_best": "n0", "g": 2.0},
        ]}}),
        "bad_seq": json.dumps({"runs": {"D03-2C": [
            {"seq": 2, "outcome": "qualified_local", "tokens": 100, "node": "n1", "parent": "n0",
             "best": "n1", "prior_best": "n0", "g": 2.0},
        ]}}),
        "bool_tokens": json.dumps({"runs": {"D03-2C": [
            {"seq": 1, "outcome": "qualified_local", "tokens": True, "node": "n1", "parent": "n0",
             "best": "n1", "prior_best": "n0", "g": 2.0},
        ]}}),
        "non_qualified_best": json.dumps({"runs": {"D03-2C": [
            {"seq": 1, "outcome": "wrong_answer", "tokens": 100, "node": "n1", "parent": "n0",
             "best": "n1", "prior_best": "n0"},
        ]}}),
    }
    rejected = {}
    for name, content in corrupt_cases.items():
        bad_file = root / "inputs" / f"{name}.json"
        bad_file.write_text(content, encoding="utf-8")
        bad_out = root / "rejected" / name
        proc = run_cli(bad_file, bad_out, expected_exit=2)
        assert not bad_out.exists()
        rejected[name] = proc.stderr.strip()

    gallery_after = sha256(args.snapshot.read_bytes()).hexdigest()
    assert gallery_before == gallery_after, "docs/index.html was modified!"

    report = {
        "gallery_sha256": gallery_after,
        "gallery_unchanged": True,
        "reference_rows_matched": matched_rows,
        "policy_baselines": policy_baselines,
        "d03_2c_spotlight_step": summary["spotlight"]["breakthrough_step"],
        "not_started_count": len(summary["not_started"]),
        "causality_verified": True,
        "empty_and_unstarted_verified": True,
        "xss_escaping_verified": True,
        "corrupt_inputs_rejected": rejected,
    }
    (root / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Accepted: 105/105 rows matched, 5 corrupt inputs rejected, gallery unchanged. See {root / 'summary.json'}")


if __name__ == "__main__":
    main()
