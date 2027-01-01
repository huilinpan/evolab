"""Verify a reviewer can use just the downloaded files with an approved stage."""
import argparse
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time

from accept_multifile import (HERE,PATCH,cli,common,ensure,fixture,open_archive,
                               read,seal,sha,tree)


def browser(path,run,token,binary):
    import uvicorn
    from evolab.web.app import create_app

    app = create_app(path/"data",patch_review=(run,token))
    profile = path.with_name(path.name+"-edge-profile")
    profile.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        server = uvicorn.Server(uvicorn.Config(app,log_level="error",ws="none",proxy_headers=False))
        worker = threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
        worker.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(.05)
            ensure(server.started)
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            subprocess.run(["node",HERE/"review_browser.mjs",profile,origin,path,binary],
                           check=True,timeout=180)
        finally:
            server.should_exit = True
            worker.join(30)
            ensure(not worker.is_alive())


def copies(root,case,name,live):
    source = fixture(name)[0]
    folder = root/name
    bundle = read(case/"patch/bundle.json")
    ensure(tree(source)==bundle["before"] and not bundle["auto_apply"])
    clean,trial,restored = [folder/n for n in ("clean","applied","restored")]
    patch = folder/"downloads"
    if live:
        patch.mkdir(parents=True)
        for f in PATCH:
            shutil.copyfile((root if name=="stock" else case/"run")/f,patch/f)
        shutil.copytree(source,clean)
    ensure(tree(patch)==tree(case/"patch"))
    args = common(case)
    args[4] = patch
    cli("check-patch",*args)
    if live:
        cli("apply-copy",*args,"--input",clean,"--out",trial)
        cli("undo-copy",*args,"--input",trial,"--out",restored)
    ensure(tree(restored)==tree(source)==tree(clean)==bundle["before"])
    ensure(tree(trial)==bundle["after"])
    for key in bundle["before"]:
        ensure((restored/key).read_bytes()==(source/key).read_bytes())
    protected = "test_catalog.py" if name=="stock" else "tests/test_shipping.py"
    ensure((trial/protected).read_bytes()==(source/protected).read_bytes())
    failures = []
    for label,initial,key,action in (("source",clean,bundle["edit"][0],"apply-copy"),
                                     ("test",clean,protected,"apply-copy"),
                                     ("trial",trial,bundle["add"][0],"undo-copy")):
        altered = folder/("drift-"+label)
        dest = folder/("refused-"+label)
        if live:
            shutil.copytree(initial,altered)
            with (altered/key).open("ab") as stream:
                stream.write(b"\n# intentional drift\n")
        before = tree(altered)
        ensure(before!=tree(initial))
        cli(action,*args,"--input",altered,"--out",dest,codes=(2,))
        ensure(not dest.exists() and before==tree(altered))
        failures.append(label)
    return dict(unchanged_files=len(tree(clean)),applied_files=len(tree(trial)),rollback_exact=True,
                rejected_drift=failures,bundle_sha256=sha(patch/"bundle.json"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source",type=Path,required=True)
    parser.add_argument("--source-expect",required=True)
    parser.add_argument("--browser",default=os.environ.get(
        "EVOLAB_BROWSER",r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out",type=Path)
    mode.add_argument("--verify",type=Path)
    parser.add_argument("--expect")
    args = parser.parse_args()
    source = args.source
    src = open_archive(source,args.source_expect)
    ensure(src["schema"]=="multifile-acceptance-v1")
    root = (args.out or args.verify).resolve()
    run = source/"stock/run"
    if args.out:
        root.mkdir(parents=True)
        browser(root,run,src["cases"]["stock"]["index_sha256"],args.browser)
    else:
        saved = open_archive(root,args.expect)
    web = read(root/"browser.json")
    ensure(not web["errors"] and web["checks"]==["scope-checks-timing","read-only-downloads",
                                               "desktop","keyboard-undo","narrow"])
    for image,width in (("desktop",1360),("narrow",375)):
        data = (root/(image+".png")).read_bytes()
        ensure(data.startswith(b"\x89PNG\r\n") and int.from_bytes(data[16:20],"big")==width)
    projects = {k:copies(root,source/k,k,bool(args.out)) for k in ("stock","dispatch")}
    result = dict(schema="review-delivery-v1",source_sha256=args.source_expect,web=web,projects=projects)
    open_archive(source,args.source_expect)
    if args.out:
        token = seal(root,result)
    else:
        ensure(result=={k:v for k,v in saved.items() if k!="files"})
        open_archive(root,args.expect)
        token = args.expect
    print("verified delivery",token)


if __name__=="__main__":
    main()
