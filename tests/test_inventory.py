"""Static manifests only. Do not import or execute the inspected project."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil

import pytest

from evolab import cli, environment, repository
from evolab.runner.docker import DockerRunner

SAMPLE = Path(__file__).resolve().parents[1]/"plans"/"repo-sample"


def test_host_environment(monkeypatch,capsys):
    monkeypatch.setenv("EVOLAB_FAKE_PRIVATE_INPUT", "excluded-test-value")
    monkeypatch.setattr(DockerRunner,"doctor",lambda *_:pytest.fail("unexpected docker"))
    assert cli.main(["environment"])==0
    raw=capsys.readouterr().out
    assert "sample-private-value" not in raw
    result=json.loads(raw)
    assert result["admission"]=="not_evaluated" and result["runtime_observed"] is False
    assert len(result["configured_runner"]["options_digest"])==64


def test_linux_process_only(monkeypatch):
    monkeypatch.setattr(environment.platform,"system",lambda:"Linux")
    monkeypatch.setattr(environment,"_text",lambda p: {
        "/proc/self/cgroup":"0::/unit",
        "/sys/fs/cgroup/unit/cpu.max":"100000 100000",
        "/proc/loadavg":"0.5 0.6 0.7 1/200 123"}.get(str(p).replace("\\","/")))
    data=environment.snapshot()["process_host"]
    assert data["cgroup_v2"]["cpu.max"]=="100000 100000"
    assert data["loadavg"]==["0.5","0.6","0.7"]
    assert data["governor_cpu0"] is None


@pytest.fixture
def snap(tmp_path):
    folder=tmp_path/"sample"
    shutil.copytree(SAMPLE,folder)
    return folder


def manifest(root):
    return json.loads((root/repository.MANIFEST).read_text("utf8"))


def save(root,config):
    (root/repository.MANIFEST).write_text(json.dumps(config),"utf8")


def update(root,name,data):
    config=manifest(root)
    (root/name).write_bytes(data)
    config["files"][name]=sha256(data).hexdigest()
    save(root,config)


def test_sample_unchanged(snap,tmp_path,capsys):
    before={f:f.read_bytes() for f in snap.iterdir()}
    out=tmp_path/"new"
    args=["repo","inspect",str(snap),"--out",str(out)]
    assert cli.main(args)==0
    view=json.loads(capsys.readouterr().out)
    assert view==json.loads((out/"inventory.json").read_text())==repository.inspect(snap)
    assert not view["executed"] and view["profile"] is view["patch"] is None
    assert view["candidates"]==[dict(path="inventory_counts.py",function="count_orders")]
    assert {r["path"]:r["imports"] for r in view["files"] if r["role"]=="workload"}=={
        "report_workload.py":["inventory_counts"]}
    assert cli.main(args)==2
    assert cli.main(args[:-1]+[str(snap/"results")])==2
    assert {f:f.read_bytes() for f in snap.iterdir()}==before


@pytest.mark.parametrize("key",["../x.py","C:/x.py","x.py:other","\\.\\x.py","a//b.py",
                                "secrets/x.py",".env","x/.git/a.py","NUL.py","logs/y.py",
                                "x.py/./secret.py","a\\b.py","/tmp/s.py","REPORT_WORKLOAD.py"])
def test_reject_ambiguous_or_unlisted_paths(key,snap):
    config=manifest(snap)
    config["files"][key]="0"*64
    save(snap,config)
    with pytest.raises(ValueError):
        repository.inspect(snap)


def test_no_side_effects_or_dynamic_guesses(snap):
    update(snap,"inventory_counts.py",b"""
raise AssertionError('module executed')
SECRET = 'not for inventory'
def state(a: list[int], b: list[int]) -> list[int]:
    return [len(SECRET)]
def untyped(a,b):
    return []
def impure(a: list[int], b: list[int]) -> list[int]:
    a[0]=4
    return a
""")
    (snap/".env").write_text("local-secret")
    view=repository.inspect(snap)
    assert view["status"]=="no_supported_function"
    assert "local-secret" not in json.dumps(view) and "not for inventory" not in json.dumps(view)
    functions=next(m for m in view["files"] if m["role"]=="source")["functions"]
    assert [f["reasons"] for f in functions]==[["external_state"],["signature"],["unsupported_operation"]]


@pytest.mark.parametrize("case",["stale","test","lock","workload","duplicate","schema","syntax","size","encoding"])
def test_bad_manifest_controlled_exit(case,snap,capsys):
    config=manifest(snap)
    path=snap/repository.MANIFEST
    if case=="stale":
        (snap/"inventory_counts.py").write_text("x=1")
    elif case=="test":
        config["tests"]=[]
        save(snap,config)
    elif case=="lock":
        config["lock"]="inventory_counts.py"
        save(snap,config)
    elif case=="workload":
        config["workload"]["function"]="unknown"
        save(snap,config)
    elif case=="duplicate":
        path.write_text('{"files":{},'+path.read_text()[1:])
    elif case=="schema":
        config["schema"]="other"
        save(snap,config)
    else:
        update(snap,"inventory_counts.py",dict(syntax=b"def (",size=b"x"*(repository.MAX_BYTES+1),
                                               encoding=b"\xff")[case])
    assert cli.main(["repo","inspect",str(snap)])==2
    assert "Traceback" not in capsys.readouterr().err


def test_hardlink_rejected_before_read(snap,tmp_path,monkeypatch):
    target=snap/"inventory_counts.py"
    try:
        os.link(target,tmp_path/"linked.py")
    except PermissionError:
        # Restricted Windows processes cannot create links. Exercise the
        # same file metadata check without needing to change the filesystem.
        original=Path.stat
        def linked(self,*args,**kwargs):
            result=original(self,*args,**kwargs)
            if self==target:
                return os.stat_result((*result[:3], 2, *result[4:]))
            return result
        monkeypatch.setattr(Path,"stat",linked)
    with pytest.raises(ValueError,match="regular"):
        repository.inspect(snap)
