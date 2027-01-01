"""No project code runs in this process. All edits are literal, scoped and reversible."""
from hashlib import sha256
import json
from pathlib import Path
import shutil

import pytest

from evolab import cli, project_import, multifile_patch as patch

FIX = Path("plans/multifile")
ENTRY = "catalog:inventory"
EDITS = ["catalog.py","tally.py"]
ADDS = ["summary.py"]


def hashes(root):
    return {f.relative_to(root).as_posix():sha256(f.read_bytes()).hexdigest()
            for f in root.rglob("*") if f.is_file()}


@pytest.fixture
def sample(tmp_path):
    root = tmp_path/"stock"
    shutil.copytree(FIX/"stock", root)
    stage = tmp_path/"stage"
    token = project_import.stage(root,ENTRY,stage)
    inv,files = project_import.verify(stage,token)
    return root,stage,token,inv,files,json.loads((FIX/"stock.json").read_bytes())


def call(*args):
    return cli.main(["repo",*map(str,args)])


def bundle(tmp_path,sample):
    root,stage,token,*_ = sample
    out = tmp_path/"bundle"
    assert call("propose-patch",stage,"--expect",token,"--changes",FIX/"stock.json",
                "--edit",EDITS[0],"--edit",EDITS[1],"--add",ADDS[0],"--out",out)==0
    return out,sha256((out/"bundle.json").read_bytes()).hexdigest()


def test_minimal_patch_no_writeback_and_exact_rollback(tmp_path,sample):
    root,stage,token,inv,files,changes=sample
    before = hashes(root)
    out,key=bundle(tmp_path,sample)
    assert set(hashes(out))=={"bundle.json","forward.diff","reverse.diff"}
    assert hashes(root)==before==hashes(stage/"snapshot")
    data=json.loads((out/"bundle.json").read_bytes())
    assert not data["auto_apply"] and data["before"]==before
    assert data["after"]["test_catalog.py"]==before["test_catalog.py"]
    text=(out/"forward.diff").read_text("utf8")
    assert "--- /dev/null\n+++ b/summary.py" in text and "test_catalog" not in text
    assert "+++ /dev/null" in (out/"reverse.diff").read_text("utf8")
    assert call("check-patch",stage,"--expect",token,"--patch",out,"--patch-expect",key)==0
    assert call("check-patch",stage,"--expect",token,"--patch",out,"--patch-expect","a"*64)==2
    common=[stage,"--expect",token,"--patch",out,"--patch-expect",key]
    target,restored=tmp_path/"trial",tmp_path/"restored"
    assert call("apply-copy",*common,"--input",root,"--out",target)==0
    assert hashes(target)==data["after"] and hashes(root)==before
    assert call("undo-copy",*common,"--input",target,"--out",restored)==0
    assert hashes(restored)==before and hashes(target)==data["after"]
    assert not (restored/"summary.py").exists()


@pytest.mark.parametrize("name",["Test_Catalog.py","Helper_TEST.py","tests.py","Tests/tool.py","__main__.py"])
def test_protected_module_names_are_case_insensitive(name):
    with pytest.raises(ValueError):
        patch.scope_path(name)


@pytest.mark.parametrize("name",["../a.py","/a.py",r"..\a.py",r"D:\a.py","file.py:stream",
    "tests/helper.py","test_other.py","other_test.py","__init__.py","setup.py","secrets.py",
    ".env","stock.json","requirements.txt","README.md","CATALOG.py","test_catalog.py","tally.py"])
def test_new_target_refuses_escape_shadowing_or_protected_files(sample,name):
    _,_,token,inv,files,changes=sample
    changes[name]=changes.pop("summary.py")
    with pytest.raises(ValueError):
        patch.build(inv,files,token,changes,EDITS,[name])


@pytest.mark.parametrize("bad",["wrong_before","empty","same","outside","duplicate","missing","protected",
    "config","unreachable","signature","dependency","extra","nontext","oversize","source","collision",
    "unsafe","secret","remove","duplicate_match","shadow","nested"])
def test_invalid_patch_is_stopped(sample,bad):
    _,_,token,inv,files,changes=sample
    edits=EDITS.copy()
    adds=ADDS.copy()
    op=changes["catalog.py"][0]
    if bad=="wrong_before": op["before"]="absent"
    if bad=="empty": op["before"]=""
    if bad=="same": op["after"]=op["before"]
    if bad=="outside": edits.pop()
    if bad=="duplicate": edits.append(edits[0])
    if bad=="missing": adds.clear()
    if bad=="protected": edits.append("test_catalog.py"); changes[edits[-1]]=[dict(before="7",after="8")]
    if bad=="config": edits.append("requirements.txt"); changes[edits[-1]]=[dict(before="3.12",after="3.13")]
    if bad=="unreachable": changes["catalog.py"]=[dict(before="Inventory",after="Stock")]
    if bad=="signature": changes["catalog.py"].append(dict(before="inventory(items, queries)",after="inventory(items, queries=[])"))
    if bad=="dependency": changes["summary.py"]="import requests\n"+changes["summary.py"]
    if bad=="extra": op["delete"]=True
    if bad=="nontext": changes["summary.py"]=123
    if bad=="oversize": changes["summary.py"]+="#"+"x"*600000
    if bad=="source": files["catalog.py"]+=b"# changed"
    if bad=="collision": edits.append("summary.py")
    if bad=="unsafe": changes["summary.py"]="open('a')\n"+changes["summary.py"]
    if bad=="secret": changes["summary.py"]+="\npassword = 'fixture'\n"
    if bad=="remove": changes["catalog.py"]=None
    if bad=="duplicate_match": op["before"]="queries"
    if bad=="shadow": adds.append("unittest.py"); changes["unittest.py"]="pass"
    if bad=="nested": adds.append("x/y.py"); changes["x/y.py"]="bad"
    with pytest.raises(ValueError):
        patch.build(inv,files,token,changes,edits,adds)


@pytest.mark.parametrize("kind",["base","test","extra","patch","forward","reverse","overlap","stage","overwrite"])
def test_drift_stops_before_writes(tmp_path,sample,kind):
    root,stage,token,*_=sample
    out,key=bundle(tmp_path,sample)
    dest=tmp_path/"dest"
    if kind in ("base","test","extra"):
        (root/{"base":"catalog.py","test":"test_catalog.py","extra":"extra.py"}[kind]).write_bytes(b"# drift")
    if kind in ("patch","forward","reverse"):
        (out/{"patch":"bundle.json","forward":"forward.diff","reverse":"reverse.diff"}[kind]).write_bytes(b"changed")
    if kind=="overlap": dest=root/"oops"
    if kind=="stage": (stage/"snapshot"/"extra.py").write_bytes(b"pass")
    if kind=="overwrite": dest.mkdir()
    before=hashes(root)
    assert call("apply-copy",stage,"--expect",token,"--patch",out,"--patch-expect",key,
                "--input",root,"--out",dest)==2
    assert hashes(root)==before and not list(dest.rglob("*"))


def test_package_paths_and_relative_imports(tmp_path):
    stage=tmp_path/"stage"
    token=project_import.stage(Path("plans/projects/dispatch"),"freight.shipping:shipment",stage)
    inv,files=project_import.verify(stage,token)
    changes=json.loads((FIX/"dispatch.json").read_bytes())
    data,trial,updated=patch.build(inv,files,token,changes,["src/freight/shipping.py"],["src/freight/pooling.py"])
    assert "freight.pooling:pooled" in trial["reachable"] and data["after"]!=data["before"]
    assert files["tests/test_shipping.py"]==updated["tests/test_shipping.py"]
