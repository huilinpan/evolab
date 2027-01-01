"""EV-P32: fixed external pins, including the historical tool."""
from hashlib import sha256

import pytest

from evolab.interview import sources


def test_pins_are_bytes_not_reformatted_json(tmp_path):
    data = b'{"item":1}\n'
    path = tmp_path / "index.json"
    path.write_bytes(data)
    pin = sha256(data).hexdigest()
    assert sources.pinned(tmp_path, "index.json", pin) == data
    path.write_bytes(b'{"item": 1}\n')
    with pytest.raises(ValueError, match="digest"):
        sources.pinned(tmp_path, "index.json", pin)


@pytest.mark.parametrize("name", ["../n0.py", "/versions/n0.py", "C:/other.py", "v/../n0.py"])
def test_unregistered_paths_blocked(tmp_path, name):
    with pytest.raises(ValueError, match="path"):
        sources.pinned(tmp_path, name, "a"*64)


def test_missing_file_and_different_wheel_are_not_proof(tmp_path):
    with pytest.raises((ValueError, OSError)):
        sources.pinned(tmp_path, "n1.py", "a"*64)
    (tmp_path / "old.whl").write_bytes(b"current package")
    with pytest.raises(ValueError, match="digest"):
        sources.pinned(tmp_path, "old.whl", sources.WHEEL)


def test_replaced_candidate_never_goes_to_verifier(tmp_path, monkeypatch):
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "n0.py").write_text("changed")
    monkeypatch.setattr(sources.pipeline_archive, "verify", lambda *_: pytest.fail("unverified bytes"))
    with pytest.raises(ValueError, match="digest"):
        sources.history(tmp_path)
