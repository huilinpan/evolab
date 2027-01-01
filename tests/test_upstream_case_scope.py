"""EV-P35. Synthetic records exercise intake only. No upstream imports."""
from hashlib import sha256
import base64

import pytest

from evolab import project_scope
from evolab.interview import textwrap_scope as scope


def test_generic_import_protection_stays_enabled():
    with pytest.raises(ValueError, match="shadows"):
        project_scope.modules({"textwrap.py": ""})


@pytest.mark.parametrize("fault", ["parent","merge","multiple","tree"])
def test_commit_relationship(fault):
    obj = dict(sha=scope.FIX, parents=[dict(sha=scope.BASE)], tree=dict(sha=scope.TREE))
    scope.check_commit(obj)
    if fault == "parent":
        obj["parents"][0]["sha"] = scope.FIX
    elif fault == "multiple":
        obj["parents"].append(dict(sha=scope.BASE))
    elif fault == "tree":
        obj["tree"]["sha"] = "a"*40
    else:
        obj["sha"] = scope.BASE
    with pytest.raises(ValueError):
        scope.check_commit(obj)


@pytest.mark.parametrize("field", ["content","path","encoding","size","url","type","sha"])
def test_blob_only_at_declared_revision(field):
    import hashlib
    data = b"test"
    url = scope.url(scope.BASE, "Lib/textwrap.py")
    obj = dict(path="Lib/textwrap.py", url=url, encoding="base64", type="file", size=4,
               sha=hashlib.sha1(b"blob 4\0test").hexdigest(), content=base64.b64encode(data).decode())
    pin = sha256(data).hexdigest()
    assert scope.blob(obj, scope.BASE, obj["path"], pin) == data
    obj[field] = "other"
    with pytest.raises(ValueError):
        scope.blob(obj, scope.BASE, "Lib/textwrap.py", pin)


def test_only_two_changed_expectations():
    old = ["same\n"]*640
    new = old.copy()
    for index in [607,635]:
        old[index] = "  ['Did you say ',\n"
        new[index] = "  ['Did you say',\n"
    scope.check_delta("".join(old), "".join(new))
    for i in [0,607,635,639]:
        altered = new.copy()
        altered[i] = "  ['different',\n"
        with pytest.raises(ValueError):
            scope.check_delta("".join(old), "".join(altered))


def test_unregistered_upstream_files_cannot_run(tmp_path):
    with pytest.raises(ValueError):
        scope.inspect(tmp_path)


@pytest.mark.parametrize("bad", ["merged", "base", "merge_commit_sha", "body"])
def test_backport_requires_authoritative_link(bad):
    pr = dict(merged=True,base=dict(ref="3.13"),merge_commit_sha=scope.BACK_FIX,
              body="(cherry picked from commit "+scope.FIX+")")
    scope.check_backport(pr)
    pr[bad] = dict(ref="3.12") if bad=="base" else "wrong"
    with pytest.raises(ValueError):
        scope.check_backport(pr)
