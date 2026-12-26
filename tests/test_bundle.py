"""Offline bundles must be read-only and carry only certified evidence."""
import json

import pytest

from evolab import cli
from evolab.agent.model import DemoAdapter
from evolab.agent.storage import database
from evolab.runner.docker import DockerRunner
from evolab.web.bundle import export, page, verify
from evolab.web.bundle import checksum
from test_history import persisted, rig
from test_recovery import interrupt


def test_replay_folder(tmp_path, persisted, monkeypatch):
    source, original, key = persisted
    before = source.read_bytes()

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected dispatch")
    monkeypatch.setattr(DemoAdapter, "complete", forbidden)
    monkeypatch.setattr(DockerRunner, "doctor", forbidden)
    monkeypatch.setattr(DockerRunner, "execute", forbidden)
    out = tmp_path / "离线 replay"
    cmd = ["bundle", "--archive", str(source), "--out", str(out)]
    assert cli.main(cmd) == 2 and not out.exists()
    assert cli.main(cmd + ["--include-source"]) == 0
    assert cli.main(cmd + ["--include-source"]) == 2
    assert cli.main(["bundle", "--verify", str(out)]) == 0
    folder = out / "records" / key
    assert json.loads((folder/"search.json").read_text("utf8")) == original
    assert "](search.json)" in (folder/"report.md").read_text("utf8")
    assert source.read_bytes() == before
    assert not list(out.rglob("*.sqlite3"))
    assert "/tree/C/n3?base=parent" in (out/"index.html").read_text("utf8")
    # A stale summary must fail even if both file and page hashes were refreshed.
    html = (out/"index.html").read_bytes()
    manifest = json.loads((out/"manifest.json").read_text("utf8"))
    embedded = html.split(b'id="replay-data" data-sha256="')[1].split(b'">',1)[1].split(b'</script>')[0]
    data = json.loads(embedded)
    data["/runs/"+key]["routes"][0]["selected"] = "n99"
    changed = page(data, manifest["counts"])
    (out/"index.html").write_bytes(changed)
    manifest["files"]["index.html"] = checksum(changed)
    (out/"manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    assert cli.main(["bundle", "--verify", str(out)]) == 2
    (out/"index.html").write_bytes(html)
    manifest["files"]["index.html"] = checksum(html)
    (out/"manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    (folder/"report.md").write_text("replaced", encoding="utf8")
    assert cli.main(["bundle", "--verify", str(out)]) == 2
    (folder/"search.json").unlink()
    assert cli.main(["bundle", "--verify", str(out)]) == 2


def test_pending_and_rejected_never_publish_sources(tmp_path, persisted, rig):
    source, _, key = persisted
    with database(source) as db:
        db.execute("UPDATE candidates SET parent='bad' WHERE node='n3'")
        pending = interrupt(db, rig, "pending")
    out = tmp_path / "demo"
    assert export([source], out) == dict(verified=0, prefix=1, rejected=1)
    assert not (out/"records").exists()
    html = (out/"index.html").read_text("utf8")
    assert key in html and pending in html and "3543" in html
    assert "/tree/B/" not in html and "def rolling_unique" not in html
    assert '"review":' not in html
    (out/"extra.txt").write_text("unexpected")
    with pytest.raises(ValueError, match="inventory"):
        verify(out)


def test_duplicate_run_ids_and_non_simulations_fail_closed(tmp_path, persisted):
    source, _, key = persisted
    out = tmp_path / "demo"
    with pytest.raises(ValueError, match="duplicate"):
        export([source, source], out)
    with database(source) as db:
        raw, = db.execute("SELECT config FROM runs WHERE run_id=?", (key,)).fetchone()
        config = dict(json.loads(raw), origin="provider")
        db.execute("UPDATE runs SET config=?", (json.dumps(config),))
    with pytest.raises(ValueError, match="simulated"):
        export([source], out)
    assert not out.exists()


def test_inert_source_text():
    raw = '</script><script>doSomething()</script>&甲'
    text = page({"idea":raw}, dict(verified=0, prefix=0, rejected=0)).decode()
    assert raw not in text and r"\u003c/script\u003e" in text
    assert "default-src 'none'" in text and 'src="/assets/' not in text
