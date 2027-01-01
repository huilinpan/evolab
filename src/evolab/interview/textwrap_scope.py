"""Static intake for CPython gh-139065 only. Never import either snapshot."""
import ast
import base64
import hashlib

from evolab.contracts import digest
from evolab.evidence import decode_json
from evolab.interview.sources import read

BASE = "5c942f11cdf5f9d7313200983fa0c58b3bc670a2"
FIX = "1c598e04361dbfc9cf465f3a02f83715c11b028c"
TREE = "45c3e66fb1ef628580dcdb3d52ea1474ae85019a"
BACK_BASE = "b367d104edffa2523c0ee040f6ae7494b2dac9e9"
BACK_FIX = "b1bc743d3668847be3aca2ece1117082bbdd3753"
BACK_TREE = "aae00fcf7a7daffe802c6786038f5f3cee05bbdb"
BACK_PINS = {
    "B0": "26836f5c17cdb4ffdeaff1a5146ed61a262aa410bdf3ad204e2bd0792f010d5e",
    "B1": "30f3d833950d53e168cc021961574b553f56aed84458712b2eb29c6495843d46",
    "T0": "72e5da91dbb14d19811eb3daf529abe62e7ccbab3bc3bb313fbe3cd08f4e9a0f",
    "T1": "1f16be769aa2aa32028b821bca3e90c3bdfabb37ffdbafa20db09ee627009214",
    "LICENSE": "78b12c3a81360b357002334f0e70ea0e92eebf7a9b358805c03c48484945f3bb",
    "L": "a5a3f981f79dc5378538b1782f65db8c9d923efb34500595e6c08789f756bbe6",
}
PINS = {
    "B0": "4da82de99528dd2877948632988fc85094b488540baed6e731367e570a6d9fc4",
    "B1": "7f05d89c983f5aa8cefcff707a9cc561ed60c51fc8a68e2e3ab61cc6dfa84544",
    "T0": "679831b1ff54c50bd557de243293a14098ea0c6c7023aea0126591f88dc46dac",
    "T1": "e9f9d41bebad018baa8647210040fda75b97c547b4b320ee3a99addd63a986e2",
    "LICENSE": "b0e25a78cffb43f4d92de8b61ccfa1f1f98ecbc22330b54b5251e7b6ba010231",
    "L": "1e4ff796b86d60a2be3bf9b7bfd56096e905448ae6fabfbfa1bfd09cf2b02b43",
}
TARGETS = ("LongWordTestCase.test_break_long", "LongWordTestCase.test_max_lines_long")
OLD_LINE = "            if self.drop_whitespace and cur_line and cur_line[-1].strip() == '':\n"
NEW_LINE = OLD_LINE.replace("if ", "while ")
API = "https://api.github.com/repos/python/cpython/"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def url(revision, path):
    return API + "contents/" + path + "?ref=" + revision


def pins(branch):
    require(branch in ("3.13","main"), "unknown branch")
    return BACK_PINS if branch == "3.13" else PINS


def check_backport(pr):
    require(pr["merged"] is True and pr["base"]["ref"] == "3.13"
            and pr["merge_commit_sha"] == BACK_FIX
            and f"(cherry picked from commit {FIX})" in pr["body"], "wrong backport")


def check_commit(obj, base=BASE, fix=FIX, tree=TREE):
    require(obj["sha"] == fix and [parent["sha"] for parent in obj["parents"]] == [base]
            and obj["tree"]["sha"] == tree, "unexpected CPython revision")


def blob(obj, revision, path, pin):
    require(obj["type"] == "file" and obj["path"] == path and obj["url"] == url(revision, path)
            and obj["encoding"] == "base64", "unexpected GitHub object")
    raw = base64.b64decode(obj["content"].replace("\n", ""), validate=True)
    header = f"blob {len(raw)}\0".encode()
    require(obj["size"] == len(raw) and hashlib.sha1(header + raw).hexdigest() == obj["sha"]
            and hashlib.sha256(raw).hexdigest() == pin, "unexpected upstream file digest")
    return raw


def check_delta(t0, t1):
    lines = [(i, a, b) for i,(a,b) in enumerate(zip(t0.splitlines(True), t1.splitlines(True),
                                                    strict=True), 1) if a != b]
    require([i for i,_,_ in lines] == [608,636] and all(
        "'Did you say '" in a and a.replace("'Did you say '", "'Did you say'") == b
        for _,a,b in lines), "unexpected test edits")


def _inventory(source, count):
    ids, expected = [], {}
    for cls in ast.parse(source).body:
        if not isinstance(cls, ast.ClassDef):
            continue
        for method in cls.body:
            if isinstance(method, ast.FunctionDef) and method.name.startswith("test"):
                key = cls.name + "." + method.name
                ids.append(key)
                if key in TARGETS:
                    call = method.body[-1].value
                    require(call.func.attr == "check_wrap" and ast.literal_eval(call.args[1]) == 12,
                            "unexpected assertion")
                    expected[key] = ast.literal_eval(call.args[2])
    require(len(ids) == len(set(ids)) == count and tuple(expected) == TARGETS, "wrong test inventory")
    return sorted(ids), expected


def inspect(root):
    """Return the frozen scope and an in-memory copy of the exact checked bytes."""
    try:
        commit = decode_json(read(root/"commit.json"))
        if commit["sha"] == BACK_FIX:
            check_backport(decode_json(read(root/"backport-pr.json")))
            branch, base, fix, tree, count = "3.13", BACK_BASE, BACK_FIX, BACK_TREE, 66
        else:
            branch, base, fix, tree, count = "main", BASE, FIX, TREE, 68
        check_commit(commit,base,fix,tree)
        files, entries = {}, {}
        for i, rev in enumerate((base, fix)):
            for tag, path in (("B","Lib/textwrap.py"), ("T","Lib/test/test_textwrap.py"),
                              ("LICENSE","LICENSE")):
                key = f"{tag}{i}"
                name = key + (".txt" if tag == "LICENSE" else ".py")
                obj = decode_json(read(root/(name+".json")))
                pin = pins(branch)["LICENSE" if tag == "LICENSE" else key]
                raw = blob(obj, rev, path, pin)
                require(raw == read(root/name), "extracted bytes changed: " + name)
                entries[key] = dict(url=obj["url"], blob=obj["sha"], sha256=pin)
                if tag != "LICENSE":
                    files[key] = raw.decode()
                    ast.parse(files[key])
        check_delta(files["T0"], files["T1"])
        ids, old = _inventory(files["T0"],count)
        after, new = _inventory(files["T1"],count)
        require(ids == after, "test selection changed")
        scope = dict(schema="cpython-textwrap-v2", issue=139065, parent=base, commit=fix, tree=tree,
                     branch=branch, regex_aliases=2 if branch=="main" else 0,
                     commit_url=API+"git/commits/"+fix, files=entries, license="PSF License Version 2",
                     scope=f"Lib/test/test_textwrap.py only; all {count} methods, same-process unittest",
                     ids=ids, expected=dict(T0=old, T1=new), target_lines=[608,636],
                     runtime="CPython 3.12.14 Linux Docker", repetitions=2)
        return scope, files
    except (KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("invalid upstream metadata") from exc


def local_edit(baseline):
    lines = baseline.splitlines(True)
    require(lines.count(OLD_LINE) == 1, "unexpected edit location")
    lines[lines.index(OLD_LINE)] = NEW_LINE
    return "".join(lines)


def proposal(branch="main"):
    approved = pins(branch)
    return dict(schema="single-local-edit-v1", origin="codex_direct_edit", author="Codex",
                seen="known public issue and changed expected outputs; not a blind task",
                inputs=["B0", "published issue", "known test expectations"], path="Lib/textwrap.py",
                attempt=1, branch=branch, baseline=approved["B0"], source=approved["L"], line=306,
                before=OLD_LINE, after=NEW_LINE, model_requests_by_evolab=0,
                reason="Drop all trailing whitespace chunks, including the zero-length split.")


def check_proposal(doc, branch="main"):
    require(digest(doc) == digest(proposal(branch)), "unapproved local proposal")


def candidate(original, doc, branch):
    approved = pins(branch)
    check_proposal(doc,branch)
    require(hashlib.sha256(original.encode()).hexdigest() == approved["B0"], "wrong parent")
    edited = local_edit(original)
    require(hashlib.sha256(edited.encode()).hexdigest() == approved["L"] != approved["B1"],
            "unexpected local implementation")
    ast.parse(edited)
    return edited
