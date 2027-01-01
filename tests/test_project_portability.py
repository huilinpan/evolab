"""Offline acceptance gate. No test project or archive may be executed by Python on the host."""
from pathlib import Path
import runpy

import pytest


def script():
    return runpy.run_path(str(Path("plans/projects/accept_project_import.py")))


def test_frozen_members_include_test_files_and_independent_cases():
    accept=script()
    for label in ("alerts","dispatch"):
        spec=accept["SAMPLES"][label]
        data=accept["pinned"](label)
        assert data["source_sha256"]==spec["source"]
        assert data["cases_sha256"]==spec["cases"] and data["test_files"]==1


def test_fixed_projects_are_separate_and_unsupported_names_rejected():
    accept=script()
    assert set(accept["SAMPLES"])=={"alerts","dispatch"}
    assert set(accept["FIXED"])=={"orders","roman-5.1"}
    with pytest.raises(ValueError):
        accept["pinned"]("../other")


def test_offline_verifier_refuses_forged_external_digest_before_transport(tmp_path,monkeypatch):
    from evolab.runner import supervisor
    accept=script()
    monkeypatch.setattr(supervisor,"ready",lambda:pytest.fail("unexpected Docker"))
    (tmp_path/"summary.json").write_text('{"status":"passed"}')
    with pytest.raises(ValueError):
        accept["verify"](tmp_path,"a"*64,None)
