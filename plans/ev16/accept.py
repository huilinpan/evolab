"""Black-box EV-16 acceptance. No EvoLab imports or model calls."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys


def read(path):
    return json.loads(path.read_bytes())


def steps(tokens, late=False):
    items = [dict(seq=n, tokens=tokens, outcome="wrong_answer", prior_best="n0",
                  best="n0", node=None, parent=None) for n in range(1, 7)]
    if late:
        items[-1].update(node="n1", parent="n0", best="n1", outcome="qualified_local", g=2.0)
    return items


def main():
    if not __debug__:
        raise SystemExit("enable assertions")
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    out = parser.parse_args().out.absolute()
    out.mkdir(parents=True)
    events = []

    def call(snapshot, *arguments, code=0):
        cmd = [sys.executable, "-m", "evolab", "policy-study", "--snapshot", snapshot, *arguments]
        run = subprocess.run(cmd, capture_output=True, timeout=45)
        events.append(dict(action=arguments[0], expected=code, actual=run.returncode))
        assert run.returncode == code, run.stderr.decode("utf8", "replace")

    historical = out / "historical"
    gallery = Path("docs/index.html")
    original = gallery.read_bytes()
    call(gallery, "--out", historical)
    call(gallery, "--replay", historical)
    history = read(historical / "study.json")
    assert history["rollback"] and history["selected"] == "full" and history["model_requests"] == 0
    assert history["not_started"] == 6 and sum(history["route_counts"].values()) == 21
    for arm, requests, lost in [("initial", 108, 0), ("fixed", 72, 6),
                                ("feedback", 77, 5), ("disconnected", 90, 2)]:
        result = history["arms"][arm]
        assert result["validation"]["requests"] == requests
        assert len(result["validation"]["regressions"]) == lost
        assert len(result["lineage"]) == 3
        assert [bool(r["reads"]) for r in result["lineage"]] == [False, arm == "feedback", arm == "feedback"]
    assert original == gallery.read_bytes()

    snapshot = out / "fixture.json"
    snapshot.write_text(json.dumps(dict(runs={f"D0{i}-1C": steps(i) for i in (1, 2, 3)})))
    call(snapshot, "--out", out / "uncommitted")
    for scenario in ("keep", "loss", "overlap", "changed"):
        folder = out / scenario
        seal = out / f"{scenario}.json"
        sample = dict(schema="evolab-sealed-routes-v1", origin="synthetic_fixture",
                      task="orders" if scenario == "overlap" else "collapse_runs",
                      runs={"H01-1B": steps(5, scenario == "loss")})
        seal.write_bytes(json.dumps(sample).encode())
        commitment = hashlib.sha256(seal.read_bytes()).hexdigest()
        call(snapshot, "--out", folder, "--seal-sha256", commitment)
        assert read(folder / "study.json")["selected"] == "stale_2"
        if scenario == "changed":
            seal.write_bytes(seal.read_bytes() + b" ")
        if scenario in ("overlap", "changed"):
            call(snapshot, "--confirm", folder, "--sealed", seal, code=2)
            assert not (folder / "confirmation.json").exists()
            continue
        call(snapshot, "--confirm", folder, "--sealed", seal)
        result = read(folder / "confirmation.json")
        assert result["active"] == "full" and result["rollback"] == (scenario == "loss")
        assert result["auto_apply"] is False and result["feedback_used"] is False
        call(snapshot, "--confirm", folder, "--sealed", seal, code=2)
        call(snapshot, "--replay", folder)
    call(snapshot, "--confirm", out / "uncommitted", "--sealed", seal, code=2)
    snapshot.write_text(json.dumps(dict(runs={"D01-1B": steps(1)})))
    call(snapshot, "--out", out / "insufficient", code=2)
    summary = dict(historical="rollback", confirmation_data="synthetic_fixture", independent_holdout=False,
                   commands=len(events), events=events)
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf8")
    print(f"EV-16 verified {len(events)} CLI runs, including expected rejections")


if __name__ == "__main__":
    main()
