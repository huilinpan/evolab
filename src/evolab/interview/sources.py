"""Read fixed artifacts only. The roman wheel is data, never imported here."""
from hashlib import sha256
from pathlib import Path

from evolab.contracts import digest
from evolab.evidence import decode_json
from evolab.generation import pipeline_archive

MIXED = "platform/v50/EV-P28/routing/installed/mixed"
CONTROL = "platform/v42/EV-P23/project-test/installed/regression"
INDEX = "f4f23cb8a7e8ebd9d59505f71b0f05c92b71f97ca2005a4f0b0fe37e69e217e5"
PINS = {
    "n0": "1ac3587c66b2df514407cb2019b7512713dc3a056b293713ba366128aac7ef56",
    "n1": "a56c20a5e850c814fb8e4194d9299302c283ff9498afaf384d111abf665bfc6f",
}
ORIGINS = {"n0": "replay", "n1": "local_fixture", "adjacent": "manual_control"}
SDIST = "3a86572e9bc9183e771769601189e5fa32f1620ffeceebb9eca836affb409986"
WHEEL = "c64c95083d33feee0abfb7134dd22edea888f1b958748c3a86fdb7556a7bbf53"
ROMAN = "1e98ca8164aeafebf9e61e1cbc4f54dd8011037afd728352a09a4b3203fe9d91"
CONTROL_INDEX = "0288152cbafc45dcc795a058a65fd9dac20248dd78a2eeee065ae818c1fe3b93"


def read(path: Path, limit=262144):
    for part in (path, *path.absolute().parents):
        if part.is_symlink() or part.is_junction():
            raise ValueError("linked artifact path")
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"missing or excessive file: {path.name}")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("excessive file")
    return raw


def pinned(root, name, expected, limit=16*1024*1024):
    if (Path(name).anchor or ":" in name or "\\" in name
            or any(part in ("", ".", "..") for part in name.split("/"))):
        raise ValueError("invalid relative path")
    raw = read(root/name, limit)
    if sha256(raw).hexdigest() != expected:
        raise ValueError(f"file digest mismatch: {name}")
    return raw


def history(folder):
    code = {key: pinned(folder, f"versions/{key}.py", pin, 8192).decode()
            for key, pin in PINS.items()}
    report = pipeline_archive.verify(folder, INDEX)
    for node in report["nodes"][:2]:
        if node["cost"]["origin"] != ORIGINS[node["id"]]:
            raise ValueError("wrong generation source")
    return code


def roman(folder):
    pinned(folder, "roman-5.1.tar.gz", SDIST)
    pinned(folder, "final-package/evolab_local-0.2.0-py3-none-any.whl", WHEEL)
    root = folder/"roman-final"
    result = decode_json(read(root/"result.json"))
    if digest(result) != ROMAN:
        raise ValueError("roman result object digest mismatch")
    for name, pin in {"plan.json": result["plan_sha256"], **result["evidence"]}.items():
        if digest(decode_json(read(root/name, 16*1024*1024))) != pin:
            raise ValueError(f"roman object digest mismatch: {name}")
    pinned(root, "report.html", "1254fde4003c09c08b67aef632a23e462e54b1fcf0375353274f4174991e83f2")
    pinned(root, "patch.diff", "05ef6d02e5b9d096677fc8e7d15a8d6d8a65cde06b70e179645dcc5e77bb5e1f")
    return dict(scope="historical_pins_only", origin=result["origin"], sdist_sha256=SDIST,
                wheel_sha256=WHEEL, result_object_sha256=ROMAN, decision=result["status"],
                adopted=result["adopted"], geomean=result["phases"]["retest"]["G"],
                tests={s["side"]:s["tests_run"] for s in result["steps"] if s["action"]=="tests"})


def synthetic(folder):
    changes = "139d9dd2e8975bb700aaa11c0cda8a14c562cf4e234084cd9ecee6f1cc5675b4"
    pinned(folder, "changes.json", changes)
    index = decode_json(pinned(folder, "run/index.json", CONTROL_INDEX))
    files = {name:pinned(folder/"run", name, pin) for name,pin in index.items()}
    report = decode_json(files["report.json"])
    loads = report["timing"]["retest"]["loads"]
    return dict(scope="historical_synthetic", index_sha256=CONTROL_INDEX, changes_sha256=changes,
                decision=report["decision"], reason=report["reason"],
                function_ratio=loads["function"]["median"], entry_ratio=loads["report"]["median"])


def audit(root):
    history(root/MIXED)
    return dict(schema="case-provenance-v1", new_model_calls=0, new_executions=0,
                R1=roman(root/"audit-v3"), C1=synthetic(root/CONTROL),
                R2=dict(scope="pipeline_reverified", index_sha256=INDEX, sources=PINS,
                        origin={key:ORIGINS[key] for key in PINS}))
