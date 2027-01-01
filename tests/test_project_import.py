"""Import arbitrary local snapshots without executing their setup, modules or tests."""
import hashlib
import json
from pathlib import Path
import shutil
import stat

import pytest

from evolab import cli, project_import as imp, repo_adapters

SAMPLES=Path("plans/projects")
ALERTS="alerts:active_alerts"
FREIGHT="freight.shipping:shipment"


def copy(tmp_path, kind="alerts"):
    return Path(shutil.copytree(SAMPLES/kind,tmp_path/"original"))


def hashes(folder):
    return {p.relative_to(folder).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("name,entry,helper,test",[
    ("alerts",ALERTS,"policy:incident_key","test_alerts.Active.test_empty"),
    ("dispatch",FREIGHT,"freight.packing:cartons","tests.test_shipping.Shipping.test_partial")])
def test_standalone_import(tmp_path,name,entry,helper,test):
    root=copy(tmp_path,name)
    prior=hashes(root)
    out=tmp_path/"stage"
    assert cli.main(["repo","import",str(root),"--entry",entry,"--out",str(out)])==0
    token=hashlib.sha256((out/"inventory.json").read_bytes()).hexdigest()
    assert cli.main(["repo","check-import",str(out),"--expect",token])==0
    inv,files=imp.verify(out,token)
    assert inv["entry"]==entry and inv["calls"][entry]==[helper]
    assert inv["files"]==prior==hashes(root)==hashes(out/"snapshot")
    assert sorted(files)==sorted(prior)
    assert inv["test_links"][test]==[entry]
    assert len(inv["tests"])==3 and set(inv["protected"])==set(prior)-set(inv["scope"])
    assert all(not (p.stat().st_mode & stat.S_IWRITE) for p in (out/"snapshot").rglob("*") if p.is_file())
    assert inv["dependencies"]["third_party"]==[] and inv["dependencies"]["python"]=="3.12.14"
    assert set(repo_adapters.ADAPTERS)=={"orders","roman-5.1"}
    assert str(root) not in (out/"inventory.json").read_text("utf8")
    with pytest.raises(ValueError):
        imp.verify(out,"0"*64)
    target=next((out/"snapshot").rglob("test_*.py"))
    target.chmod(stat.S_IWRITE|stat.S_IREAD)
    target.write_bytes(b"pass\n")
    target.chmod(stat.S_IREAD)
    with pytest.raises(ValueError):
        imp.verify(out,token)


@pytest.mark.parametrize("filename,content",[
    (".env","ignored"),("private.key","ignored"),("credentials.py","pass"),
    ("logs/log.py","pass"),("secret_config.py","pass"),("data.bin","ignored"),
    ("extra.py","TOKEN = 'fixture_only'"),("readme.md","password = 'fixture_only'"),
    ("requirements.txt","requests==2.0"),("requirements.txt","-r more.txt"),
    ("pyproject.toml","[project]\ndependencies=['outside']"),
    ("pyproject.toml","[build-system]\nrequires=['custom']"),
    ("setup.py","pass"),("math.py","pass"),("a.py","import requests"),
    ("a.py","from missing import abc"),("a.py","from os import path"),
    ("a.py","from policy import missing"),("a.py","import sys"),
    ("a.py","def load():\n    return __import__('third_party')"),
    ("a.py","from policy import *"),("a.py","x = open('private')"),
    ("a.py","# coding: latin-1\ndef total(): return 'é'"),
    ("a.py","from policy import incident_key as key\ndef use(a,b):\n    call=key\n    return call(a,b)"),
    ("a.py","import policy\ndef use(a,b):\n    call=policy.incident_key\n    return call(a,b)"),
    ("a.py","def use():\n    def invisible(): return 1\n    return invisible()"),
    ("unused/test_empty.py",""),
    ("auth_token.txt","unused"),("README.md","api_key = 'fixture_only'"),
    ("a.py","def run():\n    import requests"),("a.py","def bad(:"),("a.py","x"*530000),
    ("tests/test_new.py","def test_one(): assert False"),
])
def test_reject_before_writing(tmp_path,filename,content):
    root=copy(tmp_path)
    p=root/filename
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(content,encoding="utf8")
    out=tmp_path/"copy"
    with pytest.raises(ValueError):
        imp.stage(root,ALERTS,out)
    assert not out.exists()


@pytest.mark.parametrize("entry",["../alerts:active_alerts","alerts:missing","test_alerts:Active","policy:incident_key:2",
                                  "alerts.active_alerts","alerts:__builtins__","alerts:active_alerts()"])
def test_only_declared_source_functions(tmp_path,entry):
    with pytest.raises(ValueError):
        imp.stage(copy(tmp_path),entry,tmp_path/"stage")


def test_hardlink_and_reparse_boundaries(tmp_path,monkeypatch):
    root=copy(tmp_path)
    private=tmp_path/"outside"
    private.write_bytes(b"pass")
    alias=root/"alias.py"
    with monkeypatch.context() as m:
        try:
            alias.hardlink_to(private)
        except PermissionError:
            # Some Windows sandboxes deny creating hard links even in tmp_path.
            from types import SimpleNamespace
            alias.write_bytes(b"pass")
            previous=Path.lstat
            m.setattr(Path,"lstat",lambda p:SimpleNamespace(st_mode=stat.S_IFREG,st_nlink=2)
                      if p==alias else previous(p))
        with pytest.raises(ValueError):
            imp.stage(root,ALERTS,tmp_path/"s")
    alias.unlink()
    original=Path.is_junction
    monkeypatch.setattr(Path,"is_junction",lambda p:p==root or original(p))
    with pytest.raises(ValueError):
        imp.stage(root,ALERTS,tmp_path/"s")


def test_overlapping_or_existing_output(tmp_path):
    root=copy(tmp_path)
    for out in (root/"output",root,tmp_path,tmp_path/"prior"):
        if out.name=="prior":
            out.mkdir()
        with pytest.raises((ValueError,FileExistsError)):
            imp.stage(root,ALERTS,out)
    assert not (root/"output").exists()


def test_new_names_and_dead_code_protection(tmp_path):
    root=copy(tmp_path)
    (root/"policy.py").rename(root/"normalize.py")
    path=root/"alerts.py"
    path.write_text(path.read_text().replace("from policy","from normalize"),encoding="utf8")
    (root/"unrelated.py").write_text("def other(): return 0\n")
    data,_=imp.verify(tmp_path/"stage",imp.stage(root,ALERTS,tmp_path/"stage"))
    assert data["calls"][ALERTS]==["normalize:incident_key"]
    assert "unrelated.py" in data["protected"]
    assert set(data["scope"])=={"normalize.py","alerts.py"}


def test_src_named_file_is_not_a_layout_directory(tmp_path):
    root=copy(tmp_path)
    (root/"alerts.py").rename(root/"src.py")
    tests=root/"test_alerts.py"
    tests.write_text(tests.read_text(encoding="utf8").replace("from alerts ","from src "),encoding="utf8")
    stage=tmp_path/"stage"
    inventory,_=imp.verify(stage,imp.stage(root,"src:active_alerts",stage))
    assert inventory["modules"]["src"]=="src.py"
    assert inventory["scope"]==["policy.py","src.py"]


def test_import_never_invokes_project(tmp_path,monkeypatch):
    root=copy(tmp_path)
    marker=tmp_path/"must_not_exist"
    (root/"side.py").write_text(f"open({str(marker)!r},'w').close()")
    with pytest.raises(ValueError):
        imp.stage(root,ALERTS,tmp_path/"stage")
    assert not marker.exists()


def test_unittest_launch_guard_and_indirect_test_links(tmp_path):
    root=copy(tmp_path)
    with (root/"test_alerts.py").open("a",encoding="utf8") as f:
        f.write('\nif __name__ == "__main__":\n    unittest.main()\n')
    stage=tmp_path/"stage"
    inv,_=imp.verify(stage,imp.stage(root,ALERTS,stage))
    assert all("policy:incident_key" in impacted for impacted in inv["test_reach"].values())


@pytest.mark.parametrize("new_file,code",[
    ("test_orphan.py","pass"),
    ("policy2.py","import typing\nfrom typing import Any\nvalue = typing.Any"),
    ("sample.py","from math import __loader__"),
    ("unused.py","def later():\n    return 1\nlater = 2"),
    ("unittest.py","pass"),
    ("misc.py","from . import alerts"),
    ("utils.py","import collections as c\nc = 5"),
    ("project.py","from __future__ import annotations\nfrom __future__ import division"),
])
def test_fail_closed_on_incomplete_or_shadowed_modules(tmp_path,new_file,code):
    root=copy(tmp_path)
    (root/new_file).write_text(code,encoding="utf8")
    with pytest.raises(ValueError):
        imp.stage(root,ALERTS,tmp_path/"stage")


def test_test_dependency_cannot_be_disguised(tmp_path):
    root=copy(tmp_path)
    (root/"helper.py").write_text("import unittest\nclass Extra(unittest.TestCase):\n    def test_extra(self): pass")
    with pytest.raises(ValueError):
        imp.stage(root,ALERTS,tmp_path/"stage")
