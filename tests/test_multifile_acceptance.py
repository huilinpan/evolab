from hashlib import sha256
from pathlib import Path
import runpy

import pytest

HERE = Path(__file__).resolve().parents[1]/"plans"/"multifile"


@pytest.fixture
def accept():
    return runpy.run_path(str(HERE/"accept_multifile.py"))


def test_independent_oracle(accept):
    spec = accept["workload"]()
    assert spec == accept["workload"]()
    assert set(spec["loads"]) == {"function","report","sparse_queries","repeated_queries"}
    for row in spec["loads"].values():
        items,queries = row["args"]
        assert [items.count(k) for k in queries] == row["expected"]


def test_anchored_read_rejects_drift(accept,tmp_path):
    evidence = tmp_path/"file"
    evidence.write_bytes(b"unchanged")
    token = accept["seal"](tmp_path,{"ok":True})
    assert token == sha256((tmp_path/"summary.json").read_bytes()).hexdigest()
    assert accept["open_archive"](tmp_path,token)["ok"]
    with pytest.raises(ValueError):
        accept["open_archive"](tmp_path,"0"*64)
    extra = tmp_path/"extra"
    extra.write_bytes(b"unexpected")
    with pytest.raises(ValueError):
        accept["open_archive"](tmp_path,token)
    extra.unlink()
    evidence.write_bytes(b"drift")
    with pytest.raises(ValueError):
        accept["open_archive"](tmp_path,token)
