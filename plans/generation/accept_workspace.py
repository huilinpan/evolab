"""Independent browser acceptance. Use a fresh output root, offline wheel and local image."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time

import uvicorn
from evolab.web.app import create_app
from evolab.web.workspace_store import checked
from evolab.generation.pipeline_archive import verify


def check(value):
    if not value:
        raise ValueError("workspace acceptance failed")


def run(mode="workspace"):
    parser = argparse.ArgumentParser()
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--out", type=Path)
    target.add_argument("--verify", type=Path)
    parser.add_argument("--expect")
    parser.add_argument("--browser", type=Path, default=os.environ.get(
        "EVOLAB_BROWSER", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"))
    args = parser.parse_args()
    if args.verify:
        check(args.expect and not args.verify.is_symlink() and not args.verify.is_junction())
        root = args.verify.resolve()
        data = checked(root/"summary.json").read_bytes()
        check(hashlib.sha256(data).hexdigest()==args.expect)
        check(json.loads(data)==evidence_for(root,mode))
        print("verified",mode,args.expect)
        return
    check(args.expect is None)
    node = shutil.which("node")
    check(node and args.browser.is_file())
    root = args.out.resolve()
    root.mkdir(parents=True)
    app = create_app(root/"data", allow_run=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        worker = threading.Thread(target=server.run, kwargs={"sockets":[sock]}, daemon=True)
        worker.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(.05)
            check(server.started)
            subprocess.run([node, Path(__file__).with_name("workspace_browser.mjs"), mode,
                            f"http://127.0.0.1:{port}", root, args.browser], check=True, timeout=240)
        finally:
            server.should_exit = True
            worker.join(60)
            check(not worker.is_alive())
    evidence = evidence_for(root,mode)
    data = (json.dumps(evidence, indent=2)+"\n").encode()
    with (root/"summary.json").open("xb") as stream:
        stream.write(data)
    print("verified",mode,len(evidence["runs"]),"summary SHA-256",hashlib.sha256(data).hexdigest())


def evidence_for(root,mode):
    checked(root/"data",tree=True)
    results, rejected, metadata = [], 0, {}
    for task in (root/"data/projects").glob("*/*/task.json"):
        info = json.loads(task.read_bytes())
        check(info["project"]==task.parent.parent.name and info["id"]==task.parent.name)
        metadata[info["id"]] = hashlib.sha256(task.read_bytes()).hexdigest()
        folder = task.parent/"run"
        if info["status"] == "unsupported":
            check(not folder.exists() and mode=="workspace")
            rejected += 1
            continue
        report = verify(folder, info["index_sha256"])
        check(report["requests"]==0 and report["deliverable"] and
              report["ledger"]["run_id"]==info["run_id"] and report["plan_sha256"]==info["digest"])
        results.append(dict(task=task.parent.name, run_id=info["run_id"], index_sha256=info["index_sha256"],
                            revision=info["revision"], recommended=report["recommended"],
                            baseline=report["baseline"], reason=report["stop"],
                            spent=report["ledger"]["spent"], replays=report["replays"],
                            measured=bool(report["timing"] and report["timing"]["summary"].get("statistics"))))
    check(len(results)==(2 if mode=="workspace" else 1) and rejected==int(mode=="workspace"))
    results.sort(key=lambda r:r["task"])
    if mode=="workspace":
        check(sorted(r["revision"] for r in results)==[1,2] and not any(r["measured"] for r in results))
    else:
        check(results[0]["measured"] and results[0]["spent"]==5)
    browser = json.loads(checked(root/"browser.json").read_bytes())
    files = {f.name:hashlib.sha256(checked(f).read_bytes()).hexdigest()
             for f in root.iterdir() if f.suffix in (".png",".html")}
    check(not browser["errors"] and {"keyboard-n0","keyboard-n1","desktop","narrow"}<=set(browser["checks"]))
    check({"desktop.png","narrow.png","public.html"}<=files.keys())
    if mode=="workspace":
        check({"question.png","confirmation.png","rejected.png","compose.png"}<=files.keys())
    return dict(mode=mode,status="passed",runs=results,requests=0,browser=browser,files=files,
                task_sha256=metadata,rejected=rejected)


if __name__=="__main__":
    run()
