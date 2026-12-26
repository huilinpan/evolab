"""Portable development replay. Never dispatch candidates, adapters or timers."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from evolab.agent.storage import artifacts, database, ingest, recover
from evolab.contracts import digest
from evolab.verification import RUN_ID
from evolab.web.tree import inspect_node
from evolab.web.views import inventory_rows, detail, snapshot, EVIDENCE_ERRORS

STATIC = Path(__file__).parent / "static"
ASSETS = ("style.css", "tree.css", "tree.js", "app.js")
FORMAT = "evolab-offline-v1"


def checksum(data):
    return sha256(data).hexdigest()


def page(payload, counts):
    # JSON is inert data, including literal closing tags inside a candidate.
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    text = text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    data = (f'<script type="application/json" id="replay-data" data-sha256="{checksum(text.encode())}">'
            f'{text}</script>')
    banner = ('<div class="wrap replay-note"><b>开发集 · 历史回放</b>'
              '仅展示导出时的记录，不执行候选或模型'
              f'<span>共 {sum(counts.values())} 条　复算通过 {counts["verified"]}　'
              f'前缀 {counts["prefix"]}　拒绝 {counts["rejected"]}</span></div>')
    html = (STATIC/"index.html").read_text("utf8")
    if any(v.get("origin") == "provider" for v in payload.values() if isinstance(v, dict)):
        html = html.replace("离线模拟响应 · 无 API 费用", "DeepSeek 试跑 · 回放无新增费用")
    policy = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; form-action 'none'; base-uri 'none'"
    return (html.replace("<head>", f'<head><meta http-equiv="Content-Security-Policy" content="{policy}">')
            .replace('href="/"', 'href="index.html"').replace('"/assets/', '"assets/')
            .replace("</header>", "</header>"+banner+data)
            .replace('id="new"', 'id="new" hidden style="display:none"')
            .replace("正在读取本地实验记录…", "正在校验离线数据…")).encode()


def trees(record, view):
    for route in record["result"]["runs"]:
        strategy = route["strategy"]
        for node in route["nodes"]:
            for base in ("parent", "baseline"):
                ident = node["id"]
                path = f"/runs/{view['id']}/tree/{strategy}/{ident}?base={base}"
                yield path, inspect_node(record, strategy, ident, base, view["entry"])


def project(paths, *, pilot_archives=None):
    files = {"assets/"+name: (STATIC/name).read_bytes() for name in ASSETS}
    inventory = []
    payload = {"/runs": dict(allow_run=False, active=None, runs=inventory)}
    counts = dict(verified=0, prefix=0, rejected=0)
    for path in paths:
        with snapshot(path) as db:
            for info in inventory_rows(db):
                key = info["id"]
                url = "/runs/"+key
                if not RUN_ID.fullmatch(key) or url in payload:
                    raise ValueError("invalid or duplicate run id")
                view = detail(db, key)
                if pilot_archives is not None:
                    if view["origin"] != "provider" or view["certification"] != "verified":
                        raise ValueError("unverified pilot")
                elif view["origin"] not in ("handwritten_simulation", "test_simulation"):
                    raise ValueError("only local simulated development runs may be exported")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                inventory.append(dict(info, archive=True, history_version=version))
                payload[url] = dict(view, active=False, failed=False, can_resume=False)
                if view["recovery"]:
                    view["recovery"].pop("review", None)
                counts[view["certification"]] += 1
                if view["certification"] != "verified":
                    continue
                record = recover(db, key)
                if pilot_archives is not None and digest(record) not in pilot_archives:
                    raise ValueError("pilot changed after audit")
                for name, text in artifacts(record):
                    files[f"records/{key}/{name}"] = text.encode()
                payload.update(trees(record, view))
    if not inventory:
        raise ValueError("no history to export")
    if pilot_archives is not None and len(inventory) != len(pilot_archives):
        raise ValueError("missing pilot archive")
    files["index.html"] = page(payload, counts)
    files["README.txt"] = (
        "请在完整解压后用新版 Edge 或 Chrome 打开 index.html。无需联网和本地服务。\n"
        "开发集历史，仅供本机使用。包含完整源码、原始响应和本地执行信息，请勿直接公开。\n"
        "复算通过不保证提速。前缀及拒绝项仅作状态展示，不提供报告或代码。\n"
        "records 下的报告和 search.json 请保留在同一目录。manifest.json 记录文件摘要。\n"
        "在匹配的 EvoLab 环境中执行 python -m evolab bundle --verify <解压目录> 可核对文件和归档。\n"
    ).encode()
    manifest = dict(format=FORMAT, counts=counts, runs={
        i["id"]: payload["/runs/"+i["id"]]["certification"] for i in inventory},
        files={name: checksum(data) for name, data in files.items()})
    return files, manifest


def verify(folder):
    manifest = json.loads((folder/"manifest.json").read_text("utf8"))
    runs = manifest["runs"]
    counts = dict(verified=0, prefix=0, rejected=0)
    expected = {"index.html", "README.txt", *("assets/"+name for name in ASSETS)}
    if manifest["format"] != FORMAT or not runs:
        raise ValueError("invalid bundle manifest")
    for key, status in runs.items():
        if not RUN_ID.fullmatch(key) or status not in counts:
            raise ValueError("invalid bundle inventory")
        counts[status] += 1
        if status == "verified":
            expected.update(f"records/{key}/{n}" for n in ("search.json", "checksum.txt", "report.md"))
    actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}
    if (counts != manifest["counts"] or set(manifest["files"]) != expected
            or actual != expected | {"manifest.json"}):
        raise ValueError("bundle inventory mismatch")
    for name in sorted(expected):
        if checksum((folder/name).read_bytes()) != manifest["files"][name]:
            raise ValueError("bundle file mismatch: "+name)
    # Check that the browser inventory and the evidence inventory describe
    # the same runs, even if someone rehashed a partially rebuilt bundle.
    html = (folder/"index.html").read_bytes()
    marker = '<script type="application/json" id="replay-data" data-sha256="'
    embedded = html.decode().split(marker, 1)[1].split('">', 1)[1].split("</script>", 1)[0]
    payload = json.loads(embedded)
    inventory = payload["/runs"]
    if (inventory["allow_run"] or inventory["active"] is not None
            or [r["id"] for r in inventory["runs"]] != list(runs)
            or page(payload, counts) != html):
        raise ValueError("inconsistent offline page")
    endpoints = {"/runs"}
    for info in inventory["runs"]:
        key = info["id"]
        status = runs[key]
        url = "/runs/"+key
        endpoints.add(url)
        view = payload[url]
        if (view["id"] != key or view["certification"] != status or view["active"]
                or view["can_resume"] or view["failed"]):
            raise ValueError("inconsistent offline status")
        if status == "verified":
            # Rebuild the event stream, costs, selections and clocks from the
            # archived observations. Operational restart history is DB-only.
            with database(version=info["history_version"]) as db:
                ingest(db, folder/"records"/key)
                record = recover(db, key)
                rebuilt = detail(db, key)
                rebuilt.update(active=False, can_resume=False, failed=False, restarts=view["restarts"])
                item = dict(inventory_rows(db)[0], archive=True, history_version=info["history_version"])
                if rebuilt != view or item != info:
                    raise ValueError("inconsistent offline view")
            for name, text in artifacts(record):
                if (folder/"records"/key/name).read_bytes() != text.encode():
                    raise ValueError("inconsistent replay artifact: "+name)
            for endpoint, comparison in trees(record, view):
                endpoints.add(endpoint)
                if payload[endpoint] != comparison:
                    raise ValueError("inconsistent offline tree")
        elif any(r["nodes"] or r["selected"] for r in view["routes"]):
            raise ValueError("unexpected uncertified result")
    if set(payload) != endpoints:
        raise ValueError("unexpected offline data")
    return counts


def export(paths, out, *, pilot_archives=None):
    if out.exists():
        raise ValueError("choose a new output directory")
    files, manifest = project(paths, pilot_archives=pilot_archives)
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as tmp:
        staged = Path(tmp)/"replay"
        for name, data in files.items():
            target = staged/name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (staged/"manifest.json").write_bytes(json.dumps(manifest, indent=2).encode())
        counts = verify(staged)
        staged.rename(out)
    return counts


def execute(args):
    try:
        if args.verify:
            if args.archive or args.include_source:
                raise ValueError("--verify takes only the exported directory")
            counts = verify(args.verify)
        else:
            if not args.archive or not args.include_source:
                raise ValueError("supply --archive and --include-source for local unredacted records")
            counts = export(args.archive, args.out)
    except EVIDENCE_ERRORS as exc:
        raise ValueError(f"bundle check failed: {exc}") from exc
    print(json.dumps(counts))
    return 0
