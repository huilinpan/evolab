"""Read the two separately pinned textwrap archives without importing EvoLab."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re

PINS = {
    "3.13": ("29d0b8998731f9adc2cded79b967ae6c16ac34bf6230a99ca9b19743d0de8f87",
             "adab5e7f98cdaa2b12978519fc2d06fc4e91c58c99a76395f829f1ced625c28b", 66, 0),
    "main": ("6ccba3b38f4998e0e1394fd36a677e848e77b1202804f075d2359b51bec4fad0",
             "c5d9d67f051f4dea5714b7446af8a5b63ab7c862a5dcaa23e5fae1bb20c80e98", 68, 2),
}
IMAGE = "python@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f"
WORKER = "6b5b4df3608c60ef5bf87c22d015ee7ceddb6ee735a93be74708626b2ec9f06e"
TARGETS = ["LongWordTestCase.test_break_long","LongWordTestCase.test_max_lines_long"]
FILES = {"scope.json","controls.json","candidate.json","local.json","summary.json","report.md"}


def ensure(ok, reason):
    if not ok:
        raise ValueError(reason)


def unique(pairs):
    d = dict(pairs)
    ensure(len(d)==len(pairs),"duplicate field")
    return d


def load(path, pin):
    ensure(path.is_file() and not path.is_symlink() and path.stat().st_size<=2**22,"bad file")
    raw = path.read_bytes()
    ensure(sha256(raw).hexdigest()==pin,"hash mismatch: "+path.name)
    return json.loads(raw,object_pairs_hook=unique) if path.suffix==".json" else raw


def register(used, key):
    ensure(re.fullmatch("evolab-d01-[a-f0-9]{32}",key) and key not in used,"container reused")
    used.add(key)


def probe_check(group, used):
    probe = group["probe"]
    limits = probe["limits"]
    ensure(group["worker_sha256"]==WORKER and probe["image"]==IMAGE and probe["status"]=="ready"
           and probe["probe_cleanup_verified"] is True and probe["python"]=="3.12.14"
           and limits["interfaces"]==["lo"] and limits["caps"]==0 and limits["uid"]==65534
           and limits["no_new_privileges"]==1 and limits["docker_socket"] is False
           and limits["root_read_only"] is True and limits["memory_max"]==536870912
           and limits["cpu_max"][0]==limits["cpu_max"][1] and limits["pids_max"]==32
           and probe["wall_seconds"]==10,"isolation")
    register(used,probe["probe_container"])
    return probe["image_id"]


def arm(folder, pin, used):
    index = load(folder/"index.json",pin)
    ensure(set(index)==FILES and {p.name for p in folder.iterdir()}==FILES|{"index.json"},"inventory")
    data = {name:load(folder/name,index[name]) for name in FILES}
    spec, proposal, summary = data["scope.json"],data["candidate.json"],data["summary.json"]
    branch = spec["branch"]
    s,c,count,aliases = PINS[branch]
    ensure(index["scope.json"]==s and index["candidate.json"]==c,"unapproved inputs")
    ensure(len(spec["ids"])==count and summary["decision"]=="passed_in_scope"
           and summary["auto_apply"] is False and summary["model_requests_by_evolab"]==0
           and summary["regex_aliases"]==aliases and summary["worker_sha256"]==WORKER
           and len(summary["rows"])==12 and summary["distinct_containers"]==14,"summary")
    sources = {name:record["sha256"] for name,record in spec["files"].items()}
    sources["L"] = proposal["source"]
    ensure(len({sources[k] for k in ["B0","B1","L"]})==3, "source alias")
    evidence = []
    images = set()
    for role,sides in (("controls",("B0","B1")),("local",("L",))):
        group = data[role+".json"]
        images.add(probe_check(group,used))
        grid = [(r,s,t) for r in (1,2) for s in sides for t in ("T0","T1")]
        for run, (rep,side,test) in zip(group["runs"],grid,strict=True):
            ensure((run["iteration"],run["side"],run["test"])==(rep,side,test),"order")
            ex = run["execution"]
            register(used,ex["container"])
            ensure(ex["status"]=="ok" and ex["returncode"]==0 and ex["cleanup_verified"] is True
                   and not ex["stderr"],"transport")
            reply = json.loads(ex["stdout"],object_pairs_hook=unique)
            ensure(reply["path"]=="/tmp/textwrap.py" and reply["test_path"]=="/tmp/test_textwrap.py"
                   and reply["bound"] is True and reply["source"]==sources[side]
                   and reply["tests"]==sources[test] and reply["regex_aliases"]==aliases,
                   "loaded wrong file or regex profile")
            ensure(reply["count"]==count and [r["id"] for r in reply["rows"]]==spec["ids"],"test list")
            failures = []
            observed = {}
            for row in reply["rows"]:
                key = row["id"]
                if key in TARGETS:
                    # Independently check the whole list against the frozen upstream
                    # literals, changing only the first trailing space.
                    expected = spec["expected"]["T1"][key].copy()
                    actual = expected.copy()
                    if test=="T0":
                        expected[0] += " "
                    if side=="B0":
                        actual[0] += " "
                    ensure(row["actual"]==actual and row["expected"]==expected,"output or label")
                    observed[key] = actual
                    if actual != expected:
                        failures.append(key)
                        trace = row["trace"]
                        ensure(row["error"]=="AssertionError" and row["status"]=="failed"
                               and "First differing element 0:" in trace
                               and key.split(".")[-1] in trace and "/tmp/test_textwrap.py" in trace,
                               "not the upstream assertion")
                        continue
                ensure(row["status"]=="passed","unexpected failure or skip")
            rebuilt = dict(iteration=rep,side=side,test=test,count=count,failures=failures,
                           passed=count-len(failures),observed=observed,container=ex["container"])
            ensure(rebuilt==summary["rows"][len(evidence)],"derived verdict")
            evidence.append([side,test,rep,count-len(failures)])
    ensure(len(images)==1,"image drift")
    return dict(branch=branch, tests=count, aliases=aliases, image=images.pop(), results=evidence)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("live","installed"):
        parser.add_argument(name,type=Path)
        parser.add_argument(name+"_pin")
    a = parser.parse_args()
    used = set()
    try:
        ensure(a.live.resolve()!=a.installed.resolve() and a.live_pin!=a.installed_pin,
               "distinct runs required")
        left = arm(a.live,a.live_pin,used)
        right = arm(a.installed,a.installed_pin,used)
        ensure(left==right and len(used)==28,"two environments differ")
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(verified=True,containers=len(used),live=a.live_pin,
                          installed=a.installed_pin,**left),indent=2))


if __name__ == "__main__":
    main()
