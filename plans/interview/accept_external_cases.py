"""Independent read-only acceptance for CPython transfer v1. Standard library only."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re

# Retained before the first formal execution. Includes controller labels, static
# checks and exact source bytes. Values below are hand predictions, not a judge
# imported from the application.
MANIFEST = "ef5ab420594a6d6117409d237e755807e936f0c640927d077d64b022bd5e6606"
IMAGE = "python@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f"
WORKER = "e800d7b63868bab87d27390ea7d7c66ea132fbc339d12a330030fa46467fd429"
W1 = ["107565","106242","106844","107565","107565","95065"]
LABEL = ["107565","106242","106844","95065"]
W2 = ["109991"] * 3
TRIALS = {
    "n0": (["106242","106844","107565","95065"], 1),
    "n1": (LABEL, None),
    "adjacent": (["107565","106242","106844","107565","95065"], 4),
}
FILES = {"manifest.json","probe.json","receipts.json","report.md","summary.json"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unique(fields):
    obj = dict(fields)
    require(len(obj)==len(fields), "duplicate key")
    return obj


def read(path, expected):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 2**20, "file bounds")
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == expected, "external digest mismatch: " + path.name)
    return json.loads(raw, object_pairs_hook=unique) if path.suffix == ".json" else raw


def check_run(folder, expected, used):
    index = read(folder/"index.json", expected)
    require(set(index)==FILES and index["manifest.json"]==MANIFEST, "unexpected manifest")
    files = {name:read(folder/name, index[name]) for name in FILES}
    doc = files["manifest.json"]
    probe = files["probe.json"]
    require(probe["status"]=="ready" and probe["probe_cleanup_verified"] is True
            and probe["image"]==IMAGE and probe["python"]=="3.12.14", "probe")
    limits = probe["limits"]
    require(limits["uid"]==65534 and limits["root_read_only"] is True
            and limits["interfaces"]==["lo"] and limits["docker_socket"] is False
            and limits["memory_max"]==512*1024**2 and limits["pids_max"]==32
            and limits["cpu_max"][0]==limits["cpu_max"][1] and limits["caps"]==0
            and limits["no_new_privileges"]==1, "isolation")
    require(doc["cases"]==[dict(id="W1", words=W1, expected=LABEL),
                            dict(id="W2", words=W2, expected=["109991"])], "manual labels")
    summary = files["summary.json"]
    require(summary["worker_sha256"]==WORKER and summary["image_id"]==probe["image_id"]
            and summary["model_calls"]==0 and summary["kind"]=="public_transfer"
            and summary["decision"]=="controls_passed", "unexpected scope")
    names = [probe["probe_container"]]
    evidence = []
    planned = [(key, window) for key in TRIALS for window in ("W1","W2")]
    for (key, window), cell, record in zip(planned, files["receipts.json"],summary["rows"],strict=True):
        candidate = doc["candidates"][key]
        inputs = W1 if window=="W1" else W2
        packet = json.dumps({"words":inputs},separators=(",",":")).encode()
        binding = dict(candidate=key, window=window, inputs_sha256=sha256(packet).hexdigest(),
                       source_sha256=sha256(candidate["source"].encode()).hexdigest())
        require(cell["binding"]==binding, "misbound input")
        result = cell["execution"]
        names.append(result["container"])
        require(result["cleanup_verified"] is True and result["status"]=="ok"
                and type(result["returncode"]) is int and result["returncode"]==0, "failed execution")
        actual, pos = TRIALS[key] if window=="W1" else (["109991"], None)
        reply = json.loads(result["stdout"],object_pairs_hook=unique)
        require(reply==dict(status="ok",rows=[dict(status="ok",mutated=False,value=actual)])
                and reply["rows"][0]["mutated"] is False, "wire output differs from prediction")
        verdict = "passed" if pos is None else "wrong_answer"
        rebuilt = dict(**binding,origin=candidate["origin"],actual=actual,actual_type="list",
                       expected=LABEL if window=="W1" else ["109991"],first_difference=pos,
                       mutated=False,status=verdict,container=result["container"],
                       cleanup_verified=True,returncode=0)
        require(json.dumps(record,sort_keys=True)==json.dumps(rebuilt,sort_keys=True), "incorrect verdict")
        evidence.append([key,window,actual,verdict,pos])
    for name in names:
        require(re.fullmatch(r"evolab-d01-[0-9a-f]{32}",name) and name not in used, "container reused")
        used.add(name)
    return dict(image=probe["image_id"], results=evidence)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("live","installed"):
        parser.add_argument("--"+name, type=Path, required=True)
        parser.add_argument("--"+name+"-expect", required=True)
    args = parser.parse_args()
    used = set()
    try:
        require(args.live.resolve()!=args.installed.resolve() and args.live_expect!=args.installed_expect,
                "independent runs required")
        left = check_run(args.live,args.live_expect,used)
        right = check_run(args.installed,args.installed_expect,used)
        require(left==right and len(used)==14, "inconsistent environments")
    except (OSError,ValueError,KeyError,TypeError,IndexError,RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(verified=True,manifest_sha256=MANIFEST,live=args.live_expect,
                          installed=args.installed_expect,distinct_containers=len(used),
                          scopes=["live","installed"],**left),indent=2))


if __name__ == "__main__":
    main()
