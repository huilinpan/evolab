"""Exercise the raw file boundary before any dictionary has collapsed duplicate fields."""
import json
from pathlib import Path
import runpy
import subprocess
import sys

import pytest

from evolab.contracts import digest

SCRIPT = Path(__file__).parents[1]/"plans/e19/plan.py"


@pytest.fixture(scope="module")
def evidence():
    plan = runpy.run_path(str(SCRIPT))["plan"]()
    quote = dict(model_version="fictional", sampling_version="x", meter_version="x",
                 tariff_version="x", currency="CNY", input_per_million="1", output_per_million="3",
                 extra_charges=dict(reasoning="1", cache="0.000000000001", tools="0.001",
                                    retries="0.0001", confirmation="0.12", other="0.013"))
    scope = dict(scope="formal_search_54", plan_sha256=digest(plan), quote_sha256=digest(quote),
                 currency="CNY", cap="4.842388000001", approval_reference="test-only")
    return quote, scope


@pytest.mark.parametrize("variant", [
    "exact", "short", "missing", "mismatch", "low-first", "low-last", "same",
    "escaped", "nested-first", "nested-last", "quote-root", "nonfinite"])
def test_quote_files(tmp_path, evidence, variant):
    q, s = evidence
    quote, scope = json.dumps(q), json.dumps(s)
    if variant == "short":
        scope = json.dumps(dict(s, cap="4.842388000000"))
    elif variant == "missing":
        edited = dict(q, extra_charges={k:v for k,v in q["extra_charges"].items() if k != "tools"})
        quote, scope = json.dumps(edited), json.dumps(dict(s, quote_sha256=digest(edited)))
    elif variant == "mismatch":
        scope = json.dumps(dict(s, quote_sha256="0"*64))
    elif variant == "low-first":
        scope = '{"cap":"0.01",'+scope[1:]
    elif variant == "low-last":
        scope = scope[:-1]+',"cap":"0.01"}'
    elif variant == "same":
        scope = '{"cap":"4.842388000001",'+scope[1:]
    elif variant == "escaped":
        scope = r'{"c\u0061p":"0.01",'+scope[1:]
    elif variant.startswith("nested"):
        extra = '"tools": "0.001"'
        other = '"tools": "0.00"'
        items = [other, extra] if variant == "nested-first" else [extra, other]
        quote = quote.replace(extra, ",".join(items))
        # Even a digest consistent with the last-wins view must not grant passage.
        scope = json.dumps(dict(s, quote_sha256=digest(json.loads(quote))))
    elif variant == "quote-root":
        quote = '{"currency":"USD",'+quote[1:]
    elif variant == "nonfinite":
        scope = '{"cap":NaN,'+scope[1:]
    a, b = tmp_path/"quote.json", tmp_path/"scope.json"
    a.write_text(quote, encoding="utf-8-sig")
    b.write_text(scope, encoding="utf8")
    cmd = [sys.executable, str(SCRIPT), "--preflight", "--quote", str(a), "--scope", str(b)]
    p = subprocess.run(cmd, capture_output=True)
    assert b"Traceback" not in p.stderr
    if variant == "exact":
        assert p.returncode == 0
        result = json.loads(p.stdout)
        assert result["budget"]["ceiling"] == s["cap"]
        assert not result["budget"]["approval_verified"] and not result["paid_enabled"]
    else:
        assert p.returncode == 2 and not p.stdout
