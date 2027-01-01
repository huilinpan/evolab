"""EV-P37. Fixed single-file local proposal, no test edits or patch imports."""
import pytest

from evolab.interview import textwrap_case as case
from evolab.interview import textwrap_scope as scope


def test_only_edit_approved_implementation_once():
    s = scope.OLD_LINE
    assert scope.local_edit(s).startswith("            while ")
    for other in ("",s+s," "+s, "    pass\n"):
        with pytest.raises(ValueError):
            scope.local_edit(other)


@pytest.mark.parametrize("change", ["seen","origin","path","tests","baseline","author","source"])
def test_reject_misrepresented_or_out_of_scope_candidate(change):
    doc = scope.proposal()
    scope.check_proposal(doc)
    doc[change] = "changed"
    with pytest.raises(ValueError):
        scope.check_proposal(doc)


def test_controlled_old_conflict_is_not_a_candidate_regression():
    assert case.recommend([dict(test="T0",failures=list(scope.TARGETS)),
                           dict(test="T1",failures=[])]) == "passed_in_scope"


def test_one_unrelated_regression_or_new_failure_blocks_candidate():
    for t in ("T0","T1"):
        rows = [dict(test="T0",failures=[]),dict(test="T1",failures=[])]
        rows[int(t[-1])]["failures"] = ["WrapTestCase.test_simple"]
        assert case.recommend(rows)=="keep_original"
    assert case.recommend([dict(test="T0",failures=[]),
                           dict(test="T1",failures=list(scope.TARGETS))])=="keep_original"


def test_missing_control_cannot_declare_success():
    with pytest.raises(ValueError):
        case.recommend([dict(test="T1",failures=[])])


def test_invalid_archive_blocked_before_start(tmp_path,monkeypatch):
    monkeypatch.setattr(case.docker,"DockerRunner",lambda:pytest.fail("no probe"))
    with pytest.raises(ValueError):
        case.verify(tmp_path,tmp_path,"0"*64)


def test_backport_cannot_reuse_another_proposal():
    doc = scope.proposal("3.13")
    assert doc["source"] != scope.BACK_PINS["B1"]
    with pytest.raises(ValueError):
        scope.check_proposal(doc,"main")


def test_independent_assessment_requires_two_environments(tmp_path):
    from pathlib import Path
    import subprocess
    import sys
    tool = Path(__file__).resolve().parents[1]/"plans/interview/accept_historical_case.py"
    assert tool.is_file()
    args = [sys.executable,"-I","-B",str(tool),str(tmp_path),"a"*64,str(tmp_path),"a"*64]
    attempt = subprocess.run(args,capture_output=True)
    assert attempt.returncode != 0 and b"distinct" in attempt.stderr
