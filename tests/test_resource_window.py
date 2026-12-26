from hashlib import sha256
import json

import pytest

from evolab import resource_window as rw
from evolab.runner import supervisor, docker
from support import simulated_probe
from test_live_evidence import event, point
from base64 import b64encode


def fixture():
    probe=simulated_probe()
    observation=event(1,{})
    info=dict(start="2026-12-23T12:00:00Z",end="2026-12-23T12:00:02Z",model="test")
    body=dict(before=point(1),after=point(1_100_000_001),response=info)
    observation["exchange"]["protocol_b64"]=b64encode(json.dumps(body).encode()).decode()
    host=rw.environment.snapshot()
    os,server=probe["server"].split()
    engine=dict(os=os,version=server,cpus=2,memory_bytes=2**31,running=0,residual=0)
    raw=dict(engine_before=engine,engine_after=engine.copy(),doctor=probe,event=observation,before=host,
             after=host,options=docker.OPTIONS,start=info["start"],end=info["end"],draft_sha256="a"*64,
             worker=sha256(supervisor.OBSERVE.encode()).hexdigest())
    return raw,dict(draft_sha256="a"*64,environment_choice="B",blockers=["exclusive_access_unverified"])


def test_real_readings_do_not_establish_exclusivity():
    raw,checked=fixture()
    report=rw.assess(raw,checked)
    assert report["admission"]=="blocked" and not report["formal_search_enabled"]
    assert report["inventory_template"]["window"]["exclusive"] is None
    assert report["inventory_template"]["before"]["cpuset_effective"]==[0,1]
    raw["engine_after"]["running"]=1
    assert "competing_or_unclean_containers" in rw.assess(raw,checked)["blockers"]


@pytest.mark.parametrize("bad",["worker","start","draft_sha256","cleanup"])
def test_inconsistent_windows(bad):
    raw,checked=fixture()
    if bad=="cleanup":
        raw["event"]["removed"]=False
    else:
        raw[bad]="invalid"
    with pytest.raises(ValueError):
        rw.assess(raw,checked)
