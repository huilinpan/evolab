"""The app exposes one explicitly selected hash-pinned review, never a filesystem URL."""
from hashlib import sha256
import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient
from evolab.web.app import create_app
from test_multifile_patch import sample
from test_multifile_gate import assess,rig


def test_opt_in_only_and_integrity_on_every_download(tmp_path,rig):
    root=tmp_path/"local"
    def client(*args):
        return TestClient(create_app(root,patch_review=args or None),base_url="http://127.0.0.1")
    with client() as c:
        assert c.get("/patch-review").status_code==404
        assert "/patch-review" not in c.get("/").text
    rig["args"]=rig["args"][:-2]
    assert assess(rig)[0]==0
    path=rig["path"]
    token=sha256((path/"index.json").read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        client(path,"f"*64)
    with client(path,token) as c:
        assert "/patch-review" in c.get("/").text
        page=c.get("/patch-review")
        assert page.status_code==200 and "受保护" in page.text and "未测量" in page.text
        assert str(tmp_path) not in page.text
        for name in ("forward.diff","reverse.diff","bundle.json"):
            f=c.get("/patch-review/"+name)
            assert f.content==(path/name).read_bytes() and "attachment" in f.headers["content-disposition"]
        assert c.get("/patch-review/receipts.json").status_code in (404,422)
        assert c.post("/patch-review",headers={"X-EvoLab":"offline"}).status_code==405
        (path/"reverse.diff").write_bytes(b"changed")
        assert c.get("/patch-review").status_code==409
        assert c.get("/patch-review/forward.diff").status_code==409
    assert not root.exists()
