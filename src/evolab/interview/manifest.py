"""Seal controller labels and candidate bytes before starting any worker."""
from hashlib import sha256

from evolab.contracts import digest
from evolab.evidence import decode_json, write_once
from evolab.generation import function_runner, function_spec
from evolab.interview import sources

DATA = "03eac6c5a02d415bda7a7164750c955c424f6872481041eb98028f095bfde8f7"
SECTIONS = ("Windows", "macOS", "Tools/Demos")
ADJACENT = """def unique_strings(words):
    result = []
    for word in words:
        if not result or result[-1] != word:
            result.append(word)
    return result
"""


def specification():
    return function_spec.registered("按首次出现顺序对字符串去重。")


def _case(spec, key, words, expected):
    function_spec.check_inputs(spec, {"words": words})
    function_spec.check_value(spec.result, expected, spec.limits)
    return dict(id=key, words=words, expected=expected)


def _release_cases(spec, data):
    if digest(data) != DATA:
        raise ValueError("release source or manual labels changed")
    cases = []
    for window in data["windows"]:
        words = [word for key in SECTIONS for word in window["sections"][key]]
        # Positions were recorded independently from the historical candidates.
        positions = [i for i, word in enumerate(words, 1) if words.index(word) == i-1]
        if (positions != window["positions"]
                or [words[i-1] for i in positions] != window["expected"]):
            raise ValueError("first occurrence labels disagree")
        cases.append(_case(spec, window["id"], words, window["expected"]))
    return cases


def make(data, history, sample=None):
    spec = specification()
    if sample is None:
        cases = _release_cases(spec, data)
        kind, keys = "public_transfer", ("n0", "n1", "adjacent")
    else:
        if not isinstance(sample, dict) or set(sample) != {"words","expected"}:
            raise ValueError("only words and an expected list are allowed")
        cases = [_case(spec, "onsite", **sample)]
        kind, keys = "manual_sample", ("n1",)
    candidates = {}
    for key in keys:
        source = ADJACENT if key == "adjacent" else history[key]
        code_hash = sha256(source.encode()).hexdigest()
        if key != "adjacent" and code_hash != sources.PINS[key]:
            raise ValueError("unexpected historical source")
        identity = function_runner.check_source(spec, source)
        candidates[key] = dict(source=source, sha256=code_hash, ast_sha256=identity,
                               origin=sources.ORIGINS[key])
    return dict(schema="external-strings-v1", kind=kind, archive_sha256=sources.INDEX,
                spec=spec.model_dump(), release=data if sample is None else None,
                release_digest=DATA if sample is None else None, sample=sample,
                candidates=candidates, cases=cases)


def validate(doc):
    try:
        history = {k:v["source"] for k,v in doc["candidates"].items()}
        rebuilt = make(doc["release"], history, doc["sample"])
        if digest(rebuilt) != digest(doc) or list(rebuilt["candidates"]) != list(history):
            raise ValueError("manifest differs from fixed contract")
        return function_spec.parse(doc["spec"])
    except (AttributeError, KeyError, TypeError, IndexError, RecursionError) as exc:
        raise ValueError("invalid manifest") from exc


def save(folder, doc):
    validate(doc)
    folder.mkdir(parents=True, exist_ok=False)
    write_once(folder/"manifest.json", doc)
    return sha256(sources.read(folder/"manifest.json")).hexdigest()


def load(folder, expected):
    doc = decode_json(sources.pinned(folder, "manifest.json", expected, 262144))
    validate(doc)
    return doc
