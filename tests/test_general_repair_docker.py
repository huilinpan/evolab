"""Exercise the real read-only, confirmed generation and export paths."""
import os
import pytest

from evolab import cli
from test_general_repair import BAD, GOOD, steps
from test_open_generation import FIXTURES, read, write

pytestmark = [pytest.mark.docker, pytest.mark.skipif(
    os.getenv("EVOLAB_DOCKER_TESTS") != "1",reason="requires Docker")]


def test_review_does_not_write_back(tmp_path):
    src=tmp_path/"source.py"
    src.write_bytes(BAD.encode())
    out=tmp_path/"review"
    assert cli.main(["review","--spec",str(FIXTURES/"runs.json"),"--source",str(src),"--out",str(out)])==1
    assert src.read_bytes()==BAD.encode()
    result=read(out,"report.json")
    assert result["findings"][0]["reproduced"] and not result["provider"]["calls"]
    assert [x["phase"] for x in result["executions"]]==["development","reproduce"]
    assert all(x["cleanup_verified"] for x in result["executions"])


def test_confirm_auto_repair_then_independent_export(tmp_path):
    draft=tmp_path/"plan"
    record=write(tmp_path/"generate.json",steps(None,[BAD,GOOD]))
    req=read(FIXTURES,"runs.json")["requirement"]
    assert cli.main(["plan","--requirement",req,"--out",str(draft)])==0
    token=read(draft)["plan_sha256"]
    out=tmp_path/"gen"
    assert cli.main(["generate","--from-plan",str(draft),"--confirm",token,"--auto-repair",
                     "--replay",str(record),"--out",str(out)])==0
    result=read(out,"report.json")
    assert result["plan_ref"]["plan_sha256"]==token and result["repair_rounds"]==1
    assert result["provider"]["replays"]==2 and result["provider"]["requests"]==0
    assert result["attempts"][0]["holdout"]["status"]=="not_started"
    assert result["attempts"][1]["holdout"]["passed"]==128
    new=tmp_path/"retest"
    assert cli.main(["generate","--recheck",str(out),"--out",str(new)])==0
    assert (new/"solution.py").read_bytes()==GOOD.encode()
    assert read(new,"report.json")["provider"]["calls"]==[]
    assert read(new,"function_manifest.json")==read(out,"function_manifest.json")
