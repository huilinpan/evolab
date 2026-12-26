"""No Docker or timing. Reconstruct a clean-start public schedule."""
from copy import deepcopy
import json

import pytest

from evolab import cli, environment, preparation as prep
from evolab.contracts import digest
from evolab.evidence import read_json
from evolab.evaluator.timing import collect
from test_readiness import draft


def test_topology_groups_and_bad_lengths():
    def record(group,mask):
        data=bytearray(48)
        data[4]=48
        data[9]=2
        data[30]=1
        data[32]=mask
        data[40]=group
        return data
    data=record(0,3)+record(1,1)
    assert environment._core_records(data,8)==[
        dict(efficiency_class=2,threads=[[0,0],[0,1]]),
        dict(efficiency_class=2,threads=[[1,0]])]
    for bad in (data[:-1],record(0,0),b"",bytes(37)):
        assert environment._core_records(bad,8) is None


@pytest.fixture()
def registration(tmp_path, draft, monkeypatch, capsys):
    monkeypatch.setattr(prep,"package",lambda w:dict(package_sha256="a"*64,wheel_sha256=str(w)))
    plan=tmp_path/"plan"
    plan.write_text(json.dumps(draft),"utf8")
    folder=tmp_path/"registration"
    args=["environment","--plan",str(plan),"--wheel","local.whl"]
    make=args+["--prepare","B","--out",str(folder)]
    assert cli.main(make)==2
    report=json.loads(capsys.readouterr().out)
    expected=report.pop("draft_sha256")
    assert expected==digest(read_json(folder/"draft.json"))==digest(report)
    assert cli.main(make)==2 and "Traceback" not in capsys.readouterr().err
    return folder,args+["--check-draft",str(folder),"--expect",expected],report


def test_schedule_and_transient_host(registration,monkeypatch,capsys):
    folder,args,report=registration
    groups=read_json(folder/"schedule.json")["groups"]
    assert len(groups)==24
    real_order=[]
    def observe(side,stage,phase,load,i,repeats):
        real_order.append((load,stage,side))
        return 1000000
    collect("identical",{},observe)
    for task in report["tasks"]:
        projected=[]
        for row in groups:
            if row["task"]==task:
                projected.append((row["load"],"pilot",row["pilot_side"]))
                for stage,key in [("warmup","warmup"),("pair","pairs")]:
                    for pair in row[key]:
                        projected.extend((row["load"],stage,s) for s in pair)
        assert projected==real_order
    host=deepcopy(report["host"])
    host["process_host"].update(system_ticks={"user":999},loadavg=["0.0"])
    monkeypatch.setattr(prep,"snapshot",lambda:host)
    assert cli.main(args)==2
    check=json.loads(capsys.readouterr().out)
    assert check["changed"]==[] and not check["dispatch_enabled"]
    host["process_host"]["affinity"]=[]
    assert cli.main(args)==2
    assert "fixed_host_drift" in json.loads(capsys.readouterr().out)["blockers"]


def test_changed_schedule_even_with_new_hash(registration,capsys):
    folder,args,report=registration
    def deny(arguments):
        assert cli.main(arguments)==2
        data=capsys.readouterr()
        assert not data.out and "evolab:" in data.err and "Traceback" not in data.err
    deny(args[:-1]+["0"*64])
    deny([x if x!="local.whl" else "changed.whl" for x in args])
    schedule=read_json(folder/"schedule.json")
    schedule["groups"][0]["pairs"].reverse()
    (folder/"schedule.json").write_text(json.dumps(schedule),"utf8")
    deny(args)
    report["schedule_sha256"]=digest(schedule)
    (folder/"draft.json").write_text(json.dumps(report),"utf8")
    deny(args[:-1]+[digest(report)])


def test_history_never_grants_admission(monkeypatch):
    summary=dict(batch="synthetic",tasks=[
        dict(task=str(i),state="stable",groups=[dict(stable=True) for _ in range(4)]) for i in range(6)],
        missing=[],status="stable")
    monkeypatch.setattr(prep,"review",lambda *_:summary)
    assert prep.history(None,None)["all_stable"] and prep.history(None,None)["admission"]=="blocked"
    summary["tasks"][0]["groups"].pop()
    assert not prep.history(None,None)["all_stable"]
