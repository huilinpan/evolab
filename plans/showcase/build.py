"""Build the standalone portfolio site without executing candidate code or fetching assets."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
DOCS = HERE.parents[1] / "docs"
OUTPUT = DOCS / "showcase.html"


def pinned(path, digest):
    text = path.read_text(encoding="utf-8")
    if sha256(text.encode()).hexdigest() != digest:
        raise ValueError(f"Unexpected {path.name}, review data and re-pin before publishing")
    return text


def between(text, start, end):
    return text.split(start, 1)[1].split(end, 1)[0]


def build():
    # Keep the policy-study input and its historical model traces byte-for-byte intact.
    old = pinned(DOCS / "index.html", "f29e979b665d778b79977aaa0a5322b284f27d6269cd24b71a0f7669514c106b")
    source = pinned(HERE / "evidence.json", "58f11336b181d821860c3e811079a725468a9e4db44730ec5676dc8e30501fff")
    data = json.loads(source)
    for prompt in data["generation"].values():
        if "code" in prompt and sha256(prompt["code"].encode()).hexdigest() != prompt["candidate"]["sha256"]:
            raise ValueError("Source does not match recorded candidate")
    scripts = between(old, '<script>"use strict";', '</script>')
    # Reuse search, route playback, comparison, recovery, help and attribution.
    # The new cases replace the old carousel and use separate keyboard/anchor navigation.
    scripts = scripts[:scripts.index('const highlights=')] + scripts[scripts.index("function showFeature("):]
    scripts = scripts[:scripts.index("$('#highlights').addEventListener")] + scripts[scripts.index("document.addEventListener('visibilitychange'"):]
    scripts = "\n".join(line for line in scripts.splitlines() if not any(token in line for token in (
        'if(d.index||d.slide)', "el.id==='cycle'", "cycleLabel();")))
    scripts = scripts.replace("stopCycle();", "").replace("stopCycle()", "").replace("createSlides();", "")
    # Closing the modal returns focus to the search button. Consume Enter before
    # its default action reopens that button's dialog in Chromium.
    scripts = scripts.replace("if(e.key==='Enter')$('#results button')?.click();",
                              "if(e.key==='Enter' && !e.isComposing){e.preventDefault();$('#results button')?.click()}")
    lab = '<section class="chapter wide" id="lab"' + between(old,'<section class="chapter wide" id="lab"', '</section>') + '</section>'
    lab = lab.replace('<h2>交互演示。</h2>', '<h2>回到旧版本，试一条新分支。</h2>')
    modules = {
        'CSS': between(old, '/* Gallery and product navigation */','</style>') + (HERE / 'site.css').read_text(encoding='utf8'),
        'SPRITES': between(old, '<body id="top">','<a href="#lab" class="skip">'),
        'GLASS': between(old, '<div class="sculpture">','</div>'),
        'STACK': '<img ' + between(old.split('<section class="architecture"',1)[1], '<img ', '>') + '>',
        'LAB': lab,
        'DIALOGS': '<dialog id="finder"' + between(old, '<dialog id="finder"', '<script>"use strict";'),
        'EVIDENCE': json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c'),
        'JS': scripts + '\n' + (HERE / 'site.js').read_text(encoding="utf8"),
    }
    template = (HERE / 'page.html').read_text(encoding='utf8')
    if set(re.findall('@@([A-Z]+)@@', template)) != modules.keys():
        raise ValueError('Template markers changed')
    return re.sub(r'@@([A-Z]+)@@', lambda m: modules[m[1]], template)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Fail if published website is out of date')
    args = parser.parse_args()
    html = build()
    if args.check:
        if not OUTPUT.exists() or OUTPUT.read_text(encoding='utf8') != html:
            raise SystemExit("Website is missing or stale. Run plans/showcase/build.py.")
    else:
        OUTPUT.write_text(html, encoding='utf8', newline='\n')
    print(OUTPUT.name, sha256(html.encode()).hexdigest())
