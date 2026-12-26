import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from evolab import cli, environment, repository
from evolab.preparation import package, readiness
from test_inventory import snap, update
from test_readiness import draft


@pytest.mark.parametrize("snippet",[
    "len = a[0]\n    return [len(b)]",
    "return [len(b) for len in a]",
    "for sum in a:\n        return [sum(b)]",
    "return [max(a)]\n    max = 0",
    "return [len(b)]"])
def test_shadowed_builtin(snap,snippet):
    src=f"def compute(a:list[int], b:list[int])->list[int]:\n    {snippet}\n"
    update(snap,"inventory_counts.py",src.encode())
    result=repository.inspect(snap)
    if snippet=="return [len(b)]":
        assert result["status"]=="review_required"
    else:
        assert result["status"]=="no_supported_function"
        assert "shadowed_builtin" in result["files"][0]["functions"][0]["reasons"]


@pytest.mark.parametrize("change",["trial","baseline","source","plan","extra","absent","directory"])
def test_stage_uses_private_allowlisted_files_only(change,snap,tmp_path,capsys):
    stage=tmp_path/"new"
    (snap/".env").write_text("private")
    (snap/"setup.py").write_text("raise AssertionError()")
    before={p.name:p.read_bytes() for p in snap.iterdir()}
    args=["repo","stage",str(snap),"--out",str(stage)]
    assert cli.main(args)==0
    data=json.loads(capsys.readouterr().out)
    assert not data["adoption_enabled"] and not data["executed"]
    check=["repo","check-stage",str(snap),"--stage",str(stage)]
    assert cli.main(check)==0
    for side in ("baseline","trial"):
        assert {p.name for p in (stage/side).iterdir()}==set(data["file_sha256"])
        assert all(p.stat().st_nlink==1 for p in (stage/side).iterdir())
    assert cli.main(args)==2 and cli.main(args[:-1]+[str(snap/"child")])==2
    assert before=={p.name:p.read_bytes() for p in snap.iterdir()}
    if change in ("trial","baseline"):
        (stage/change/"test_counts.py").write_text("pass")
    elif change=="source":
        update(snap,"inventory_counts.py",b"pass\n")
    elif change=="plan":
        (stage/"stage.json").write_text("{}")
    elif change=="extra":
        (stage/"trial"/"setup.py").write_text("pass")
    elif change=="directory":
        (stage/"trial"/"cache").mkdir()
    else:
        (stage/"trial"/"requirements.txt").unlink()
    assert cli.main(check)==2
    assert "Traceback" not in capsys.readouterr().err
    if change!="source":
        assert before=={p.name:p.read_bytes() for p in snap.iterdir()}


def test_no_static_target_no_stage(snap,tmp_path):
    update(snap,"inventory_counts.py",b"def noop(): return None\n")
    with pytest.raises(ValueError):
        repository.stage(snap,tmp_path/"target")
    assert not (tmp_path/"target").exists()


def test_offline_preparation(tmp_path,draft,capsys,monkeypatch):
    from evolab.runner.docker import DockerRunner
    monkeypatch.setattr(DockerRunner,"doctor",lambda *_:pytest.fail("unexpected engine"))
    plan=tmp_path/"plan.json"
    plan.write_text(json.dumps(draft),"utf8")
    wheel=tmp_path/"package.whl"
    root=Path(environment.__file__).parent
    with ZipFile(wheel,"w") as z:
        for file in root.rglob("*"):
            if file.is_file() and file.suffix in {".py",".txt",".json",".js",".html",".css"}:
                z.write(file,file.relative_to(root.parent))
    args=["environment","--prepare","B","--plan",str(plan),"--wheel",str(wheel)]
    assert cli.main(args)==2
    report=json.loads(capsys.readouterr().out)
    assert report["required_groups"]==24 and report["median_ratio"]==[.9,1.1]
    assert report["max_relative_iqr"]==.25 and report["max_repeats"]==8
    assert report["measurement_pairs"]==10 and report["warmup_pairs"]==2
    assert report["state"]=="blocked" and report["runtime_inventory_sha256"] is None
    assert not any(report[k] for k in ("dispatch_enabled","allow_pooling","allow_noise_retry","probe_enabled"))
    with ZipFile(wheel,"a") as z:
        z.writestr("evolab/extra.py","pass")
    with pytest.raises(ValueError):
        package(wheel)
    plan.write_text("{}")
    assert cli.main(args)==2 and "Traceback" not in capsys.readouterr().err


def test_host_observations_never_clear_admission():
    host=dict(os="Linux",process_host=dict(wsl=True),timing_marker_present=True)
    assert {"native_linux_required","timing_lock_present_or_unknown"}<=set(readiness("A",host))
    host.update(os="Windows",timing_marker_present=False)
    assert "windows_ac_required" in readiness("B",host)
    host["process_host"].update(ac_power=True,affinity=[0],cpu_model="fake")
    blockers=readiness("B",host)
    assert "windows_ac_required" not in blockers
    assert {"runtime_inventory_missing","primary_not_passed","independent_not_passed"}<=set(blockers)
