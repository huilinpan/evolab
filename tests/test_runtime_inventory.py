"""No engine, no real resource probe. Use a synthetic ledger of supervisor observations."""
from copy import deepcopy
import json

import pytest

from evolab import cli, runtime_inventory as runtime
from evolab.contracts import digest
from evolab.runner import docker
from support import simulated_probe
from test_preparation import registration
from test_readiness import draft


def inventory(choice="B", draft_sha="a"*64):
    record = runtime.template(choice,draft_sha)
    record.update(origin="synthetic", session_id="simulated-only", doctor=simulated_probe())
    record["window"].update(start_utc="2026-01-01T12:00:00Z",end_utc="2026-01-01T12:30:00Z",
        reviewer="tester",output_id="new-01",reservation_sha256="c"*64,exclusive=True,competing_timers=0)
    record["machine"].update(dedicated=True,config_sha256="b"*64)
    if choice=="B":
        record["machine"].update(vcpus=4,ram_bytes=2**32,fixed_resources=True)
    record["before"].update(at_utc="2026-01-01T12:01:00Z",cpu_model="test",cpu_max=[100000,100000],
        cpuset_effective=[0,1,2,3],affinity=[1,2],memory_max=2**29,pids_max=32,
        cgroup_sha256="d"*64,nr_periods=10,nr_throttled=3,throttled_usec=5000,usage_usec=7000)
    record["after"]=dict(deepcopy(record["before"]),at_utc="2026-01-01T12:02:00Z",
                         nr_periods=13,nr_throttled=4,throttled_usec=5500,usage_usec=16000)
    return record


@pytest.mark.parametrize("choice",["A","B"])
def test_template_consistency_is_never_admission(choice):
    data=inventory(choice)
    result=runtime.inspect(data,digest(data),choice,"a"*64)
    assert result["counter_delta"]==dict(nr_periods=3,nr_throttled=1,throttled_usec=500,usage_usec=9000)
    assert result["quota_cpus"]==1 and result["affinity_width"]==2 and result["throttle_counter_increased"]
    assert not result["source_authenticated"] and not result["dispatch_enabled"]
    assert result["issues"]==[] and result["admission"]=="blocked"
    data.update(origin="reported")
    data["after"]["affinity"]=[0]
    data["window"]["competing_timers"]=1
    data["machine"]["dedicated"]=False
    result=runtime.inspect(data,digest(data),choice,"a"*64)
    assert result["changed"]==["affinity"] and not result["dispatch_enabled"]
    assert result["issues"]==["resource_contention","shared_machine","runtime_drift"]


@pytest.mark.parametrize("field,value",[
    ("choice","A"),("draft_sha256","0"*64),("origin","verified"),("runner_options_sha256","f"*64),
    ("doctor.probe_cleanup_verified",False),("doctor.status","runner_unavailable"),
    ("doctor.image","python:latest"),("doctor.limits.memory_max",1024),("doctor.limits.caps",False),
    ("doctor.limits.extra",True),("doctor.limits.cpu_max",["200000","100000"]),
    ("machine.mode","native_linux"),("machine.vcpus",2),("machine.fixed_resources",1),
    ("window.exclusive",1),("window.reviewer"," "),("window.start_utc","2026-01-01T12:01:01Z"),
    ("window.end_utc","2026-01-01T12:01:59Z"),("after.at_utc","2026-01-01T12:01:00Z"),
    ("after.nr_periods",9),("after.usage_usec",False),("after.nr_throttled",7),
    ("after.cgroup_sha256","2"*64),("after.throttled_usec",4999),("before.cpu_max",[1,1]),
    ("before.affinity",[1,1]),("before.affinity",[4]),("before.cpuset_effective",[]),
    ("before.memory_max",0),("before.pids_max",31),("dispatch_enabled",True),
])
def test_reject_invalid_inventory_even_with_fresh_digest(field,value):
    data=inventory()
    row=data
    for key in field.split(".")[:-1]:
        row=row[key]
    row[field.split(".")[-1]]=value
    with pytest.raises(ValueError):
        runtime.inspect(data,digest(data),"B","a"*64)


def test_offline_cli_keeps_blockers(registration,monkeypatch,tmp_path,capsys):
    def forbidden(*a):
        pytest.fail("unexpected transport")
    monkeypatch.setattr(docker.DockerRunner,"doctor",forbidden)
    monkeypatch.setattr(docker,"_docker",forbidden)
    _,args,report=registration
    assert cli.main(args+["--runtime-template"])==2
    blank=json.loads(capsys.readouterr().out)["runtime_template"]
    assert blank["draft_sha256"]==digest(report) and blank["doctor"] is None
    record=inventory("B",digest(report))
    file=tmp_path/"inventory.json"
    file.write_text(json.dumps(record),"utf8")
    extra=["--runtime-record",str(file),"--runtime-expect",digest(record)]
    assert cli.main(args+extra)==2
    output=json.loads(capsys.readouterr().out)
    assert output["runtime_review"]["origin"]=="synthetic"
    assert "runtime_inventory_unverified" in output["blockers"] and "primary_not_passed" in output["blockers"]
    assert not output["dispatch_enabled"] and not output["current_host"]["runtime_observed"]
    for bad in (args+extra[:-2],args+extra[:-1]+["f"*64],["environment","--runtime-template"]):
        assert cli.main(bad)==2
        messages=capsys.readouterr()
        assert not messages.out and "Traceback" not in messages.err
    for raw in (b"{", b" "*131073, b'{"origin":"fake",'+json.dumps(record).encode()[1:]):
        file.write_bytes(raw)
        assert cli.main(args+extra)==2
        assert not capsys.readouterr().out
