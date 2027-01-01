"""EV-P28. CLI-only acceptance with an explicitly marked, local HTTP fixture.

The controller does not import any generated function, model library or server.
Verification consumes pinned files only. It never opens the test listener.
"""
import argparse
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
from threading import Thread

HERE = Path(__file__).resolve().parent
POLICY = HERE/"routing/offline.json"
TAPE = HERE/"pipeline/unique.replay.json"
SPEC = HERE/"functions/unique.json"
NEGATIVE = {"missing":"missing_credential","tokens":"output_budget_exhausted",
            "budget":"budget_exhausted","mismatch":"replay_miss",
            "redirect":"model_error","no-marker":"invalid_response",
            "duplicate":"invalid_response","truncated":"invalid_response",
            "oversize":"invalid_response"}
STUB_FAILURES = ("redirect","no-marker","duplicate","truncated","oversize")


def check(ok, message="invalid acceptance record"):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def save(path,value):
    with path.open("xb") as fp:
        fp.write((json.dumps(value,sort_keys=True,ensure_ascii=False,indent=2)+"\n").encode())
    return path


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def digest(data):
    return sha256(json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()


def cli(*args,code=0):
    r = subprocess.run([sys.executable,"-m","evolab","pipeline",*map(str,args)],
                       capture_output=True,timeout=240)
    check(r.returncode==code and b"Traceback" not in r.stderr,
          f"expected {code}, got {r.returncode} from {args[0]}: {r.stderr[-200:]!r}")


def public_request(req):
    check(set(req)=={"operation","sample","format","examples","spec","source","public_failure"})
    check(req["operation"]=="repair" and req["sample"]==1 and req["public_failure"]["reproduced"] is True)
    check(not set(req["spec"]) & {"reference","examples","unresolved","example_origin"})


@contextmanager
def local_fixture():
    events = []
    state = {"mode":"mixed"}
    answer = read(TAPE)["steps"][1]["response"]

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass

        def do_POST(self):
            size = int(self.headers.get("Content-Length","0"))
            check(0<size<=1048576 and self.path=="/fixture/chat")
            check(not self.headers.get("Authorization") and not self.headers.get("Cookie"))
            body = json.loads(self.rfile.read(size))
            check(set(body)=={"messages","stream","model","temperature","max_tokens","response_format"})
            check(body["model"]=="loopback-test" and body["max_tokens"]==2048 and body["stream"] is False)
            system,user = body["messages"]
            check(system["role"]=="system" and user["role"]=="user")
            req = json.loads(user["content"])
            mode = state["mode"]
            if mode=="mixed":
                public_request(req)
            else:
                check(req["operation"]=="generate" and "source" not in req and "public_failure" not in req)
            events.append(dict(mode=mode,operation=req["operation"],request_sha256=digest(req)))
            raw = json.dumps(dict(model=body["model"],usage=dict(prompt_tokens=140,completion_tokens=32),
                choices=[dict(finish_reason="length" if mode=="truncated" else "stop",
                              message=dict(role="assistant",content=json.dumps(answer)))])).encode()
            if mode=="duplicate":
                raw = b'{"model":"first",'+raw[1:]
            if mode=="oversize":
                raw = b"x"*131073
            self.send_response(307 if mode=="redirect" else 200)
            if mode=="redirect":
                self.send_header("Location","/unexpected")
            if mode!="no-marker":
                self.send_header("X-EvoLab-Fixture","1")
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(raw)))
            self.end_headers()
            if mode not in ("redirect","oversize","no-marker"):
                self.wfile.write(raw)

    with HTTPServer(("127.0.0.1",0),Fixture) as server:
        worker = Thread(target=server.serve_forever,daemon=True)
        worker.start()
        try:
            yield server.server_port,state,events
        finally:
            server.shutdown()
            worker.join(10)
            check(not worker.is_alive())


def test_inputs(root,port):
    tape = read(TAPE)
    record = save(root/"mixed-tape.json",dict(tape,steps=[tape["steps"][0],tape["steps"][-1]]))
    cfg = read(POLICY)
    local = dict(kind="local_fixture",port=port,model="loopback-test",max_calls=1)
    mock = cfg["roles"]["repair"]
    cfg["roles"].update(repair=local,search=mock)
    cfg["output_budget"] = 2080
    route = save(root/"mixed-route.json",cfg)
    return route,record,local,mock


def run(root):
    root.mkdir(parents=True)
    folder = root/"offline"
    text = read(SPEC)["requirement"]
    cli("--requirement",text,"--routes",POLICY,"--replay",TAPE,"--samples",2,
        "--auto-repair","--search",1,"--out",folder,"--budget",5)
    cli("--resume",folder,"--confirm",read(folder/"plan/plan.json")["plan_sha256"])
    print("in-process simulation and replay",flush=True)
    with local_fixture() as (port,state,events):
        route,record,local,mock = test_inputs(root,port)
        job = root/"mixed"
        base = ["--requirement",text,"--routes",route,"--replay",record,
                "--auto-repair","--search",1,"--budget",4]
        cli(*base,"--out",root/"denied",code=2)
        check(not (root/"denied").exists())
        cli(*base,"--out",job,"--local-port",port)
        token = read(job/"plan/plan.json")["plan_sha256"]
        cli("--resume",job,"--confirm","0"*64,"--local-port",port,code=2)
        cli("--resume",job,"--confirm",token,"--local-port",port,"--pause-after",1)
        check(not events and (job/"versions/n0.py").is_file() and not (job/"index.json").exists())
        cli("--resume",job,code=2)
        check(not events)
        cli("--resume",job,"--local-port",port)
        check(len(events)==1)
        print("explicit loopback, public repair and simulated search",flush=True)
        for name in NEGATIVE:
            state["mode"] = name
            cfg = read(POLICY)
            cfg["plan"] = "user_spec"
            cfg["roles"] = dict(generate=local if name in STUB_FAILURES else dict(mock))
            if name=="missing":
                del cfg["roles"]["generate"]["fixture_credential"]
            if name=="tokens":
                cfg["output_budget"] = 1
            path = save(root/(name+".json"),cfg)
            if name in STUB_FAILURES:
                args = ["--local-port",port]
            else:
                rec = TAPE
                if name=="mismatch":
                    src = read(TAPE)
                    rec = save(root/"wrong-tape.json",dict(src,steps=src["steps"][1:]))
                args = ["--replay",rec]
            cli("--spec",SPEC,"--routes",path,"--out",root/name,*args,
                "--budget",1 if name=="budget" else 4,code=1)
        check([e["mode"] for e in events]==["mixed",*STUB_FAILURES])
        save(root/"listener.json",events)
    print("nine failure cases",flush=True)
    summary = evaluate(root)
    expected = sha(save(root/"summary.json",summary))
    verify(root,expected)
    print("accepted",expected)


def evaluate(root):
    ids = set()
    results = {}
    listener = read(root/"listener.json")
    check([e["mode"] for e in listener]==["mixed",*STUB_FAILURES])
    for name in ("offline","mixed",*NEGATIVE):
        path = root/name
        r = read(path/"report.json")
        calls,ledger = r["calls"],r["ledger"]
        check(r["requests"]==r["routing"]["cloud_requests"]==0)
        check(r["stop"]==NEGATIVE.get(name,"verified"),f"{name} stopped at {r['stop']}")
        check(ledger["spent"]==sum(x["units"] for x in ledger["attempts"])<=ledger["budget"])
        check(len({x["generation"] for x in ledger["attempts"]})==len(ledger["attempts"]))
        check(all(x["status"]=="done" for x in ledger["attempts"]))
        check([x["cost"] for x in ledger["attempts"] if "cost" in x]==calls)
        check(len({x["call_id"] for x in calls})==len(calls))
        check(all(x["run_id"]==ledger["run_id"] for x in calls))
        check(all(c["requests"]==0 for c in calls))
        replay = sum(c["replays"] for c in calls)
        simulated = sum(c["simulated_requests"] for c in calls)
        check(replay==r["replays"] and simulated==r["routing"]["simulated_requests"])
        if name in NEGATIVE:
            check(r["stop"]==NEGATIVE[name] and not r["nodes"] and not r["deliverable"])
            check(not (path/"solution.py").exists() and not (path/"versions").exists())
            denied = name in ("missing","tokens","budget")
            check(ledger["spent"]==(1 if denied else 2) and bool(ledger["not_started"])==denied)
            check(simulated==int(name in STUB_FAILURES) and not replay)
        else:
            offline = name=="offline"
            origins = (["replay","cloud_mock","replay","replay"] if offline
                       else ["replay","local_fixture","cloud_mock"])
            check([c["origin"] for c in calls]==origins)
            check(r["routing"]["plan"]=="rules" and ledger["spent"]==(5 if offline else 4))
            check(r["routing"]["output_reserved"]==(2048 if offline else 2080))
            check(replay==(4 if offline else 2) and simulated==(1 if offline else 2))
            check(r["status"]=="verified" and r["recommended"]==r["baseline"]=="n1")
            check(r["nodes"][0]["review"]["finding"]["reproduced"])
            gate = r["nodes"][1]["acceptance"]
            check(gate["holdout"]["passed"]==gate["holdout"]["total"]>0)
            check(sha(path/"solution.py")==sha(path/"versions/n1.py")==sha(path/"baseline.py"))
            check(sha(path/"versions/n0.py")==calls[1]["parent_sha256"])
            check(sha(path/"versions/n1.py")==calls[-1]["parent_sha256"])
            check([n["parent_id"] for n in r["nodes"]]==([None,"n0",None,"n1"] if offline else [None,"n0","n1"]))
            for node in r["nodes"]:
                check(sha(path/node["path"])==node["sha256"]==node["cost"]["source_sha256"])
                for phase in ("development","review","acceptance"):
                    for row in node.get(phase,{}).get("executions",[]):
                        check(row["container"] not in ids and row["cleanup_verified"] is True)
                        check(row["returncode"]==0 and row["transport"]=="ok")
                        ids.add(row["container"])
        for e in listener:
            if e["mode"]==name:
                check(sum(c["operation"]==e["operation"] and c["request_sha256"]==e["request_sha256"]
                          and c["origin"]=="local_fixture" for c in calls)==1)
        results[name] = dict(stop=r["stop"],index_sha256=sha(path/"index.json"),spent=ledger["spent"],
                             replays=replay,simulated_requests=simulated,not_started=ledger["not_started"],
                             output_reserved=r["routing"]["output_reserved"],failed=r["routing"]["failed"])
    check(sha(root/"offline/solution.py")==sha(root/"mixed/solution.py") and len(ids)>=12)
    check({p.name for p in root.iterdir() if p.is_dir()}==set(results))
    files = {f.name:sha(f) for f in root.iterdir() if f.is_file() and f.name!="summary.json"}
    return dict(schema="routing-acceptance-v1",inputs=files,scenarios=results,cleaned_containers=len(ids),
                requests=0,cloud_requests=0,real_inference="deferred",loopback_fixture_posts=len(listener),
                solution_sha256=sha(root/"mixed/solution.py"))


def verify(root,expected):
    check(sha(root/"summary.json")==expected,"untrusted summary")
    saved = read(root/"summary.json")
    check(digest(evaluate(root))==digest(saved))
    for name,row in saved["scenarios"].items():
        cli("--verify",root/name,"--expect",row["index_sha256"])
    check(sha(root/"summary.json")==expected and digest(evaluate(root))==digest(saved))


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out",type=Path)
    mode.add_argument("--verify",type=Path)
    parser.add_argument("--expect")
    args = parser.parse_args()
    if args.out and not args.expect:
        run(args.out)
    elif args.verify and args.expect:
        verify(args.verify,args.expect)
        print("verified",args.expect)
    else:
        parser.error("use --out NEW_DIR or --verify DIR --expect SHA256")
