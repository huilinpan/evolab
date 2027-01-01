"""Black-box driver must reject wrong accounting and external anchors."""
import runpy
from pathlib import Path

import pytest


@pytest.fixture
def driver():
    return runpy.run_path(str(Path("plans/generation/accept_routing.py")))


def test_anchor_before_subprocess(tmp_path,monkeypatch,driver):
    import subprocess
    monkeypatch.setattr(subprocess,"run",lambda *a,**k: pytest.fail("untrusted archive"))
    (tmp_path/"summary.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        driver["verify"](tmp_path,"f"*64)


@pytest.mark.parametrize("change",["hidden","unexpected","origin","sample","failure","system","url"])
def test_fixture_cannot_see_other_fields(change,driver):
    req={"operation":"repair","sample":1,"spec":{},"source":"bad","examples":[],"format":"data",
         "public_failure":{"reproduced":True}}
    if change=="hidden": req["spec"]["reference"]="x"
    if change=="unexpected": req["holdout"]=[]
    if change=="origin": req["provider"]="fake"
    if change=="sample": req["sample"]=0
    if change=="failure": req["public_failure"]["reproduced"]=False
    if change=="system": req["messages"]=[]
    if change=="url": req["url"]="x"
    with pytest.raises(ValueError):
        driver["public_request"](req)
