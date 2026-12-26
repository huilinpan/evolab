"""Reconstruct every timed sample without executing project modules on the host."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from evolab import repo_optimization as opt, preparation
from evolab.evidence import read_json
from test_inventory import snap
from test_repo_validation import copies,contents


class Client:
    def __init__(self, fast):
        self.fast=fast

    def request(self,job):
        result=[opt._oracle(job["load"])]*job["repeats"]
        return result,30_000_000 if self.fast else 60_000_000


def test_generated_patch_rollback_and_binding(copies,tmp_path,monkeypatch):
    root,stage=copies
    monkeypatch.setattr(preparation,"package",lambda _:{"wheel_sha256":"test"})
    before=contents(root),contents(stage)
    args=SimpleNamespace(snapshot=root,stage=stage,wheel=None,candidate=None,out=tmp_path/"plan")
    opt._prepare(args)
    args.record=args.out
    args.expect=opt.digest(read_json(args.record/"design.json"))
    design,plan,projects=opt._load(args)
    assert design["origin"]=="counting_rule_v1"
    assert b"frequencies" in opt.propose(root)
    assert opt._rollback(plan,projects)["restored"]==plan["change"]["before"]
    assert before==(contents(root),contents(stage))
    changed=deepcopy(projects)
    changed["trial"]["modules"][plan["target"][0]]+="\n"
    with pytest.raises(ValueError):
        opt._rollback(plan,changed)
    args.expect="0"*64
    with pytest.raises(ValueError):
        opt._load(args)


def test_control_retest_and_timing_mutations():
    counts={}
    base=Client(False)
    raw=[]
    control=opt._series("calibration",counts,raw,{"base":base,"test":base})
    assert len(raw)==100 and opt._stable(control)
    assert opt._series("calibration",{},raw)==control
    assert counts==dict.fromkeys(opt.LOADS,1)
    for key,value in (("ns",True),("side","test"),("output","wrong"),("repeats",2),("load","report")):
        damaged=deepcopy(raw)
        damaged[0][key]=value
        with pytest.raises(ValueError):
            opt._series("calibration",{},damaged)
    for damaged in (raw[:-1],raw+[raw[0]]):
        with pytest.raises(ValueError):
            opt._series("calibration",{},damaged)
    changed=deepcopy(raw)
    for row in changed:
        if row["side"]=="test":
            row["ns"]*=2
    assert not opt._stable(opt._series("calibration",{},changed))
    raw=[]
    result=opt._series("retest",counts,raw,{"base":base,"test":Client(True)})
    assert len(raw)==96 and opt._decision(result)==("recommend_review",None)
    assert opt._oracle("report")==sum(opt._oracle("function"))==4124


@pytest.mark.parametrize("load,ratio,reason",[
    ("report",1.01,"report_insufficient"),("function",1.0,"function_insufficient"),
    ("sparse_queries",.94,"guard_regression"),("repeated_queries",.8,"guard_regression")])
def test_local_speed_alone_cannot_qualify(load,ratio,reason):
    loads={k:[2.0]*10 for k in opt.LOADS}
    loads[load]=[ratio]*10
    assert opt._decision(opt._summarize(loads,"retest"))==("keep_original",reason)


def test_weak_interval_or_cleanup_fails():
    stats=opt._summarize(dict.fromkeys(opt.LOADS,[1.2]*10),"retest")
    stats["loads"]["report"]["interval"][0]=1
    assert opt._decision(stats)==("keep_original","report_insufficient")
    receipt={"instance":"a"*64,"name":"evolab-repotime-"+"c"*32,"clean_exit":True,"removed":False}
    sides=dict(base=receipt,test=receipt)
    row=dict(phase="screen",sides=sides,samples=[],failure=None)
    with pytest.raises(ValueError,match="session"):
        opt._verify_series(row,"screen",{},{"target":[]},{"baseline":{}},{"timer_sha256":"x"},"",set())
