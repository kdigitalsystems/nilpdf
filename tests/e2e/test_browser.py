"""End-to-end tests in Chromium, against the stamped site and the real Pyodide.

These cover what the unit tests can't, each written after a bug of exactly
that kind reached production or nearly did:

- the worker booting at all (Pyodide 314 refused classic workers, and a
  top-level failure left the page waiting forever with no error)
- every worker action on the real WebAssembly builds of pypdf, Pillow,
  cryptography and reportlab, including JS null crossing into Python
- the package cache on a second visit, which restores files outside pip
- the engine's whole unit suite running inside Pyodide itself
- the feedback form, the redaction checker, offline mode, and the analytics
  payload, through the actual UI
- the redaction checker on PDFs made by a real program: pages printed by
  this same Chromium, which is how a large share of real PDFs are made

Run with: pip install -r requirements-e2e.txt && python -m pytest tests/e2e
"""
import base64
import io
import json
import os
import re
import struct
import time
import zipfile

import pytest
from pypdf import PdfReader, PdfWriter

from test_engine import (UNTOUCHED_FORM, box, form_state, make_encrypted_pdf, make_flat_page_png_base64,
                         make_form_pdf, make_full_form_pdf, make_line_pdf, make_pdf, make_pdf_with_raw_image,
                         make_signature_png_base64)
from test_site_consistency import worker_packages

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SECRET = "SECRET-123-45-6789"
BOOT_TIMEOUT_MS = 240_000


def read(rel):
    with open(os.path.join(BASE, rel), encoding="utf-8") as f:
        return f.read()


def b64(data):
    return base64.b64encode(data).decode()


def unb64(s):
    return base64.b64decode(s)


def worker_actions():
    return re.findall(r"action === '([A-Z_]+)'", read("assets/js/pdf_worker.js"))


def tool_count():
    m = re.search(r"const TOOL_META = \{(.*?)\n\s*\};", read("assets/js/app.js"), re.S)
    return len(re.findall(r"^\s*(\w+):\s*\{", m.group(1), re.M))


def webp_signature():
    from PIL import Image
    img = Image.new("RGBA", (120, 40), (0, 0, 0, 0))
    for x in range(10, 110):
        img.putpixel((x, 20 + (x % 7) - 3), (20, 20, 120, 255))
    buf = io.BytesIO()
    img.save(buf, "WEBP")
    return "data:image/webp;base64," + b64(buf.getvalue())


def pdf_with_metadata():
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Author": "Jane Secret", "/Title": "Draft memo"})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def pages(data):
    return len(PdfReader(io.BytesIO(data)).pages)


def image_filters(data):
    xobjects = PdfReader(io.BytesIO(data)).pages[0]["/Resources"]["/XObject"]
    return [str(xobjects[k].get_object().get("/Filter")) for k in xobjects]


def text(data):
    return "".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(data)).pages)


# ── Page-side helpers ──────────────────────────────────────────────────────

BOOT_JS = """async (timeoutMs) => {
    const msgs = [];
    ensureWorker();
    worker.addEventListener('message', e => {
        if (e.data.type === 'BOOT_PROGRESS') msgs.push(e.data.msg);
        if (e.data.type === 'BOOT_ERROR') msgs.push('BOOT_ERROR: ' + e.data.error);
    });
    const t0 = performance.now();
    await new Promise((resolve, reject) => {
        const iv = setInterval(() => {
            if (isReady) { clearInterval(iv); resolve(); }
            const err = msgs.find(m => m.startsWith('BOOT_ERROR'));
            if (err) { clearInterval(iv); reject(new Error(err)); }
        }, 100);
        setTimeout(() => { clearInterval(iv); reject(new Error('boot timed out; messages: ' + msgs.join(' | '))); }, timeoutMs);
    });
    return { ms: Math.round(performance.now() - t0), msgs };
}"""

# Calls the real worker exactly as app.js does, with binary fields decoded from
# base64, and resolves with this job's own result.
CALL_JS = """async ({ action, payload, binary }) => {
    const bytes = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
    const toB64 = u => { let s = ''; for (let i = 0; i < u.length; i += 0x8000) s += String.fromCharCode(...u.subarray(i, i + 0x8000)); return btoa(s); };
    for (const key of binary) payload[key] = Array.isArray(payload[key]) ? payload[key].map(bytes) : bytes(payload[key]);
    const id = 'e2e-' + action + '-' + Math.random().toString(36).slice(2);
    return await new Promise(resolve => {
        const h = e => {
            if (e.data.id !== id || !['SUCCESS', 'ERROR'].includes(e.data.type)) return;
            worker.removeEventListener('message', h);
            resolve(e.data.type === 'SUCCESS' ? { ok: true, b64: toB64(new Uint8Array(e.data.result)) } : { ok: false, error: e.data.error });
        };
        worker.addEventListener('message', h);
        worker.postMessage({ id, action, payload });
    });
}"""


def wait_until(page, js, timeout_s, what):
    """Poll an async predicate. page.wait_for_function() can't: it treats the
    Promise an async function returns as truthy and returns at once, which let
    the warm-boot test reload before the cache was saved. evaluate() awaits it."""
    deadline = time.monotonic() + timeout_s
    while not page.evaluate(js):
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout_s}s waiting for {what}")
        page.wait_for_timeout(500)


def boot(page):
    return page.evaluate(BOOT_JS, BOOT_TIMEOUT_MS)


def call(page, action, payload, binary=("buffer",)):
    return page.evaluate(CALL_JS, {"action": action, "payload": payload, "binary": list(binary)})


# ── Every worker action ────────────────────────────────────────────────────

def worker_cases():
    """action -> (payload, binary keys, check(result_bytes, earlier_results)).
    Order matters only for UNLOCK, which unlocks PROTECT's output."""
    raw = make_pdf_with_raw_image()
    sig_png = make_signature_png_base64()
    return {
        "MERGE": ({"buffers": [b64(make_pdf(2)), b64(make_pdf(3))], "password": ""}, ("buffers",),
                  lambda r, _: pages(r) == 5),
        "SPLIT": ({"buffer": b64(make_pdf(4)), "indices": [0, 2], "password": ""}, ("buffer",),
                  lambda r, _: pages(r) == 2),
        "SPLIT_MULTI": ({"buffer": b64(make_pdf(3)), "ranges": [[0, 1], [2]], "password": ""}, ("buffer",),
                        lambda r, _: len(zipfile.ZipFile(io.BytesIO(r)).namelist()) == 2),
        "REORDER": ({"buffer": b64(make_pdf(3)), "order": [2, 0, 1], "password": ""}, ("buffer",),
                    lambda r, _: pages(r) == 3),
        "ANONYMIZE": ({"buffer": b64(pdf_with_metadata()), "password": ""}, ("buffer",),
                      lambda r, _: not (PdfReader(io.BytesIO(r)).metadata or {}).get("/Author")),
        "COMPRESS": ({"buffer": b64(raw), "password": ""}, ("buffer",),
                     lambda r, _: image_filters(r) == ["/DCTDecode"]),
        "BULK_PROCESS": ({"sub_action": "COMPRESS", "names": ["a.pdf", "b.pdf"],
                          "buffers": [b64(make_pdf(1)), b64(make_pdf(2))], "password": ""}, ("buffers",),
                         lambda r, _: len(zipfile.ZipFile(io.BytesIO(r)).namelist()) == 2),
        "ROTATE": ({"buffer": b64(make_pdf(2)), "degrees": 90, "indices": [0], "password": ""}, ("buffer",),
                   lambda r, _: PdfReader(io.BytesIO(r)).pages[0].rotation == 90),
        "REMOVE_PAGES": ({"buffer": b64(make_pdf(3)), "indices": [1], "password": ""}, ("buffer",),
                         lambda r, _: pages(r) == 2),
        "EXTRACT_TEXT": ({"buffer": b64(make_line_pdf()), "password": ""}, ("buffer",),
                         lambda r, _: SECRET in r.decode()),
        "WATERMARK": ({"buffer": b64(make_pdf(2)), "text": "CONFIDENTIAL", "opacity": 0.3, "password": ""}, ("buffer",),
                      lambda r, _: pages(r) == 2 and "CONFIDENTIAL" in text(r)),
        "ADD_PAGE_NUMBERS": ({"buffer": b64(make_pdf(3)), "position": "bottom-center", "startNum": 1, "password": ""},
                             ("buffer",), lambda r, _: "3" in text(r)),
        "ADD_FOOTER": ({"buffer": b64(make_pdf(1)), "password": ""}, ("buffer",),
                       lambda r, _: "NilPDF" in text(r)),
        "REPAIR": ({"buffer": b64(make_pdf(2)), "password": ""}, ("buffer",), lambda r, _: pages(r) == 2),
        "EDIT": ({"buffer": b64(make_pdf(1)), "password": "",
                  "edits": [{"page": 0, "type": "text", "x": 10, "y": 10, "text": "Hello", "size": 14}]}, ("buffer",),
                 lambda r, _: "Hello" in text(r)),
        # Page 2's entry is an explicit null. The engine skips pages whose image
        # is None; a JS null that reached Python as pyodide's jsnull would slip
        # past that check and be decoded as an image, failing the whole action.
        "REDACT": ({"buffer": b64(make_line_pdf()), "password": "",
                    "pageImages": {"0": make_flat_page_png_base64(800, 600), "1": None}}, ("buffer",),
                   lambda r, _: SECRET not in text(r) and "Page 2. nothing sensitive here" in text(r)),
        "SIGN": ({"buffer": b64(make_pdf(1)), "password": "",
                  "signatures": [{"page": 0, "x": 5, "y": 5, "width": 40, "height": 20, "image": webp_signature()}]},
                 ("buffer",), lambda r, _: pages(r) == 1),
        # A JS null reaches Python as jsnull unless the worker converts it; the
        # engine's None checks would let jsnull through.
        "FILL_FORM": ({"buffer": b64(make_form_pdf()), "fields": {"name_field": "Ada", "subscribe_cb": None},
                       "flatten": False, "password": ""}, ("buffer",),
                      lambda r, _: (PdfReader(io.BytesIO(r)).get_fields() or {})["name_field"].get("/V") == "Ada"),
        "PROTECT": ({"buffer": b64(make_pdf(1)), "newPassword": "pw-123", "password": ""}, ("buffer",),
                    lambda r, _: PdfReader(io.BytesIO(r)).is_encrypted),
        "UNLOCK": (None, ("buffer",), lambda r, _: not PdfReader(io.BytesIO(r)).is_encrypted),
        "CHECK_REDACTION": ({"buffer": b64(make_line_pdf(draw=box(0, 0, 0))), "password": ""}, ("buffer",),
                            lambda r, _: json.loads(r)["hidden_text_found"] is True),
        "FILL_AND_SIGN": ({"buffer": b64(make_form_pdf()), "fields": {"name_field": "Ada"}, "edits": [], "flatten": True,
                           "signatures": [{"page": 0, "x": 5, "y": 5, "width": 40, "height": 20, "image": sig_png}],
                           "password": ""}, ("buffer",), lambda r, _: pages(r) == 1),
    }


def test_every_worker_action_is_covered_here():
    """A new action in pdf_worker.js without a browser test fails the build."""
    assert set(worker_cases()) == set(worker_actions())


def test_every_worker_action_runs_in_the_real_runtime(page, site_url):
    page.goto(site_url + "/index.html", wait_until="load")
    result = boot(page)
    assert "Installing Python packages" in " ".join(result["msgs"]), result
    # Detach the app's own handler so it doesn't try to download each result.
    page.evaluate("() => { worker.onmessage = null; }")

    cases = worker_cases()
    outputs, failures = {}, []
    order = [a for a in cases if a != "UNLOCK"] + ["UNLOCK"]
    for action in order:
        payload, binary, check = cases[action]
        if action == "UNLOCK":
            payload = {"buffer": b64(outputs["PROTECT"]), "password": "pw-123"}
        res = call(page, action, payload, binary)
        if not res["ok"]:
            failures.append(f"{action}: worker error: {res['error']}")
            continue
        outputs[action] = unb64(res["b64"])
        try:
            ok = check(outputs[action], outputs)
        except Exception as exc:
            ok, msg = False, f"{type(exc).__name__}: {exc}"
        else:
            msg = "output check failed"
        if not ok:
            failures.append(f"{action}: {msg}")
    assert not failures, "\n".join(failures)
    assert not page.context.page_errors


def test_wrong_password_reaches_the_page_as_a_clean_message(page, site_url):
    page.goto(site_url + "/index.html", wait_until="load")
    boot(page)
    page.evaluate("() => { worker.onmessage = null; }")
    res = call(page, "EXTRACT_TEXT", {"buffer": b64(make_encrypted_pdf(password="pw")), "password": "nope"})
    assert res == {"ok": False, "error": "Incorrect or missing password."}


def test_second_visit_boots_from_the_package_cache(page, site_url):
    page.goto(site_url + "/index.html", wait_until="load")
    boot(page)
    # pkg-version.txt is written last, once packages.bin is complete, so it marks
    # a finished save. packages.bin exists from the moment the save starts, and
    # reloading then kills the save midway.
    wait_until(page, """async () => {
        try {
            const d = await navigator.storage.getDirectory();
            const f = await (await d.getFileHandle('pkg-version.txt')).getFile();
            return (await f.text()).startsWith('nilpdf-pkgs-');
        } catch { return false; } }""", 120, "the package cache to be saved")
    page.reload(wait_until="load")
    result = boot(page)
    assert "Packages ready (cached)" in " ".join(result["msgs"]), result
    page.evaluate("() => { worker.onmessage = null; }")
    # Pillow and cryptography are compiled; make sure the cached copies load.
    assert call(page, "COMPRESS", {"buffer": b64(make_pdf_with_raw_image()), "password": ""})["ok"]
    protected = call(page, "PROTECT", {"buffer": b64(make_pdf(1)), "newPassword": "pw", "password": ""})
    assert protected["ok"]
    assert call(page, "UNLOCK", {"buffer": protected["b64"], "password": "pw"})["ok"]
    sig = {"page": 0, "x": 5, "y": 5, "width": 40, "height": 20, "image": webp_signature()}
    assert call(page, "SIGN", {"buffer": b64(make_pdf(1)), "signatures": [sig], "password": ""})["ok"]


def test_engine_unit_suite_passes_inside_pyodide(page, site_url):
    """The whole engine suite, run by the WebAssembly builds the site uses,
    with exactly the packages the worker installs."""
    worker = read("assets/js/pdf_worker.js")
    version = re.search(r"const PYODIDE_VERSION = '([^']+)'", worker).group(1)
    pins = worker_packages()
    assert pins, "no PACKAGES list found in pdf_worker.js"
    page.goto(site_url + "/index.html", wait_until="load")
    summary = page.evaluate("""async ({ version, pins }) => {
        const { loadPyodide } = await import(`https://cdn.jsdelivr.net/pyodide/${version}/full/pyodide.mjs`);
        const py = await loadPyodide();
        await py.loadPackage('micropip');
        await py.pyimport('micropip').install(pins);
        py.FS.mkdirTree('/work/core');
        py.FS.writeFile('/work/core/pdf_engine.py', await (await fetch('/core/pdf_engine.py')).text());
        py.FS.writeFile('/work/test_engine.py', await (await fetch('/tests/test_engine.py')).text());
        return py.runPython(`
import io, json, sys, unittest
sys.path.insert(0, '/work')
res = unittest.TextTestRunner(stream=io.StringIO()).run(unittest.defaultTestLoader.loadTestsFromName('test_engine'))
import pypdf
json.dumps({'ran': res.testsRun, 'pypdf': pypdf.__version__,
            'problems': [f"{t.id()}: {tb.strip().splitlines()[-1]}" for t, tb in res.failures + res.errors]})
`);
    }""", {"version": version, "pins": pins})
    summary = json.loads(summary)
    assert summary["ran"] > 100, summary
    tested = re.search(r"(?m)^pypdf==(\S+)$", read("requirements.txt")).group(1)
    assert summary["pypdf"] == tested, f"Pyodide loaded pypdf {summary['pypdf']}, CI tests {tested}"
    assert not summary["problems"], "\n".join(summary["problems"])


# ── The UI ─────────────────────────────────────────────────────────────────

def test_page_loads_cleanly(page, site_url):
    failed = []
    page.on("requestfailed", lambda r: failed.append(r.url) if site_url in r.url else None)
    page.goto(site_url + "/index.html", wait_until="load")
    state = page.evaluate("""() => ({
        libs: [typeof pdfjsLib, typeof Sortable, typeof JSZip, typeof PDFLib],
        isolated: window.crossOriginIsolated,
        tools: Object.keys(TOOL_META).length,
        handlers: [typeof switchTab, typeof openTool, typeof openFeedback, typeof submitFeedback],
    })""")
    # Each CDN library has an SRI hash; a mismatch leaves it undefined.
    assert "undefined" not in state["libs"], state
    assert state["isolated"] is True
    assert state["tools"] == tool_count()
    assert "undefined" not in state["handlers"], state
    assert not failed, failed
    assert not page.context.page_errors


def test_redaction_checker(page, site_url):
    page.goto(site_url + "/index.html", wait_until="load")
    page.evaluate("() => { ensureWorker(); openTool('checkredact'); }")
    page.wait_for_function("() => isReady === true", timeout=BOOT_TIMEOUT_MS, polling=200)

    def check(name, data):
        page.set_input_files("#checkredact-upload", {"name": name, "mimeType": "application/pdf", "buffer": data})
        page.click("#checkredact-btn")
        # Wait for the report itself, not the status line: that reads "Done." from
        # the engine's last progress message just before the report is drawn.
        # Choosing a file clears the report, so the previous one can't match.
        page.wait_for_selector("#checkredact-results .redaction-verdict", timeout=120_000)
        return page.evaluate("""() => ({
            verdict: document.querySelector('#checkredact-results .redaction-verdict strong').textContent,
            hits: [...document.querySelectorAll('#checkredact-results .redaction-hit')].map(e => e.textContent),
            injected: !!document.querySelector('#checkredact-results img'),
        })""")

    leak = check("leak.pdf", make_line_pdf(draw=box(0, 0, 0)))
    assert leak["verdict"].startswith("Hidden text found") and any(SECRET in h for h in leak["hits"]), leak
    assert check("clean.pdf", make_line_pdf())["verdict"] == "No hidden text found"
    hostile = check("x.pdf", make_line_pdf(draw=box(0, 0, 0), text='<img src=x onerror="window.__xss=1">'))
    assert hostile["injected"] is False and page.evaluate("() => window.__xss") is None


def test_feedback_falls_back_to_a_prefilled_github_issue(page, context, site_url):
    context.route("https://github.com/**", lambda route: route.abort())
    page.goto(site_url + "/index.html", wait_until="load")
    page.evaluate("() => openFeedback()")
    spinner_at_rest = page.evaluate(
        "() => getComputedStyle(document.getElementById('feedback-submit-spinner')).display")
    assert spinner_at_rest == "none", "the submit spinner is visible before anything was submitted"
    page.select_option("#feedback-type", "bug")
    page.fill("#feedback-message", 'Merge drops page 3 when "Apply" is pressed & held')
    with context.expect_page():
        page.click("#feedback-submit")
    href = page.get_attribute("#feedback-github-link", "href")
    assert href.startswith("https://github.com/kdigitalsystems/nilpdf/issues/new?"), href
    from urllib.parse import parse_qs, urlsplit
    q = parse_qs(urlsplit(href).query)
    assert q["title"][0].startswith("[Bug report] Merge drops page 3"), q
    assert q["labels"] == ["bug"]
    assert page.is_visible("#feedback-github-state")


def test_feedback_uses_the_relay_once_its_endpoint_is_stamped(page, context, site_url_with_relay, relay_endpoint):
    seen = []

    def relay(route):
        seen.append({"method": route.request.method, "headers": route.request.headers,
                     "body": json.loads(route.request.post_data)})
        route.fulfill(status=200, content_type="application/json", body='{"issue_number": 1}')

    context.route(relay_endpoint + "/**", relay)
    context.route(relay_endpoint, relay)
    page.goto(site_url_with_relay + "/index.html", wait_until="load")
    page.evaluate("() => openFeedback()")
    assert page.text_content("#feedback-submit-text").strip() == "Send Feedback"
    page.fill("#feedback-message", "works")
    page.click("#feedback-submit")
    page.wait_for_selector("#feedback-success-state", state="visible", timeout=30_000)
    assert len(seen) == 1 and seen[0]["method"] == "POST"
    assert seen[0]["body"] == {"type": "general", "name": "", "message": "works"}
    assert "authorization" not in {k.lower() for k in seen[0]["headers"]}


def test_app_still_works_offline_after_one_visit(page, context, site_url):
    page.goto(site_url + "/index.html", wait_until="load")
    page.wait_for_function("() => navigator.serviceWorker.controller !== null", timeout=60_000)
    page.wait_for_timeout(1500)  # let the install-time precache finish
    context.set_offline(True)
    try:
        page.reload(wait_until="load")
        state = page.evaluate("() => ({ tools: Object.keys(TOOL_META).length, ui: typeof switchTab })")
    finally:
        context.set_offline(False)
    assert state == {"tools": tool_count(), "ui": "function"}, state


def test_analytics_receives_only_the_tool_name(page, site_url):
    page.goto(site_url + "/index.html", wait_until="load")
    page.evaluate("() => { ensureWorker(); openTool('merge'); }")
    page.wait_for_function("() => isReady === true", timeout=BOOT_TIMEOUT_MS, polling=200)
    before = page.evaluate("() => window.dataLayer.length")
    page.set_input_files("#pdf-upload", [
        {"name": "contract-acme.pdf", "mimeType": "application/pdf", "buffer": make_pdf(2)},
        {"name": "nda-acme.pdf", "mimeType": "application/pdf", "buffer": make_pdf(1)},
    ])
    page.wait_for_function("() => !document.getElementById('merge-btn').disabled")
    with page.expect_download():
        page.click("#merge-btn")
    pushed = page.evaluate("""(n) => window.dataLayer.slice(n).map(a =>
        (a && typeof a.length === 'number' && !Array.isArray(a)) ? Array.from(a) : a)""", before)
    events = [e for e in pushed if isinstance(e, list) and e and e[0] == "event"]
    assert events == [["event", "tool_complete", {"tool": "merge"}]], pushed
    assert "acme" not in json.dumps(pushed), "a file name reached analytics"


# ── The checker on PDFs made by a real program ─────────────────────────────

NAME = "Margaret Okonkwo-Reyes"


def sentence(name=NAME):
    return "<p>The settlement was signed on behalf of the claimant by " + name + " at the regional office.</p>"


def box_over(colour):
    cover = "<span style='position:absolute;left:-2px;top:-2px;right:-2px;bottom:-2px;background:" + colour + "'></span>"
    return sentence("<span style='position:relative'>" + NAME + cover + "</span>")


TABLE = "<table style='border-collapse:collapse'>" + "".join(
    "<tr style='background:" + ("#ddd" if i % 2 else "#fff") + "'><td style='border:1px solid #333;padding:6px'>Exhibit "
    + str(i) + "</td><td style='border:1px solid #333;padding:6px'>" + NAME + ", statement " + str(i) + "</td></tr>"
    for i in range(1, 7)) + "</table>"
BAR = "<div style='position:fixed;{}:0;left:0;right:0;background:#eee;padding:4px'>Case 4:19-cv-00412</div>"

# Pages where the name can't be seen but is still in the file: (HTML, kind of finding).
HIDDEN_PAGES = {
    "highlighted in black": (sentence("<span style='background:#000;color:#000'>" + NAME + "</span>"), "same_colour_text"),
    "white text on a white panel": ("<div style='background:#fff;padding:4px'>"
                                    + sentence("<span style='color:#fff'>" + NAME + "</span>") + "</div>", "same_colour_text"),
    "a black box placed over it": (box_over("#000"), "covered_text"),
    "a white box placed over it": (box_over("#fff"), "covered_text"),
}
# Ordinary pages. Each is a layout an earlier version of the checker flagged,
# or one built the same way as one it flagged.
ORDINARY_PAGES = {
    "plain text": sentence() + sentence("her solicitor"),
    "a yellow highlight": sentence("<mark>" + NAME + "</mark>"),
    "white text on a black banner": "<div style='background:#000;color:#fff;padding:12px'><h2>" + NAME + "</h2></div>" + sentence(),
    "a table with shaded rows": TABLE,
    "a gradient panel with rounded corners": "<div style='background:linear-gradient(90deg,#036,#69c);color:#fff;"
                                             "border-radius:12px;padding:14px'>" + sentence() + "</div>",
    "a text shadow and a translucent block": "<h1 style='text-shadow:2px 2px 0 #999'>" + NAME + "</h1><div style='opacity:.6'>"
                                             + sentence() + "</div>",
    "a card that clips its overflow": "<div style='width:260px;height:60px;overflow:hidden;border:1px solid #000;background:#fafafa'>"
                                      + sentence() + "</div><p>After the card.</p>",
    # Several printed pages: each has the page's own white background, clipped
    # to the printable area, painted around the text.
    "sixty paragraphs over several pages": "<div style='background:#fff'>" + "".join(sentence() for _ in range(60)) + "</div>",
}


def print_to_pdf(browser, body):
    page = browser.new_page()
    try:
        page.set_content('<html><body style="font:16px Arial,sans-serif;margin:40px;line-height:1.7">' + body + "</body></html>")
        return page.pdf(format="Letter", print_background=True)
    finally:
        page.close()


def check_redaction(data):
    from core.pdf_engine import process_check_redaction
    return json.loads(process_check_redaction(data))


@pytest.mark.parametrize("case", sorted(HIDDEN_PAGES))
def test_checker_finds_text_hidden_in_a_page_chromium_printed(browser, case):
    body, kind = HIDDEN_PAGES[case]
    report = check_redaction(print_to_pdf(browser, body))
    found = [f for f in report["findings"] if f["kind"] == kind]
    assert found, report["findings"]
    # The report names what is hidden and nothing next to it.
    assert [f["text"] for f in found] == [NAME], found


@pytest.mark.parametrize("case", sorted(ORDINARY_PAGES))
def test_checker_leaves_ordinary_pages_chromium_printed_alone(browser, case):
    pdf = print_to_pdf(browser, ORDINARY_PAGES[case])
    report = check_redaction(pdf)
    assert not report["hidden_text_found"], report["findings"]
    # Clean because nothing is hidden, not because the text isn't there.
    assert "Margaret" in PdfReader(io.BytesIO(pdf)).pages[0].extract_text()


def test_checker_reports_text_a_fixed_header_really_covers(browser):
    """A bar fixed to the top of every printed page, with the text flowing
    underneath it: the lines under the bar can't be seen, and say so."""
    body = BAR.format("top") + "".join(sentence() for _ in range(60))
    report = check_redaction(print_to_pdf(browser, body))
    assert report["pages"] > 1
    assert {f["kind"] for f in report["findings"]} == {"covered_text"}, report["findings"]
    assert all(f["page"] > 1 for f in report["findings"]), "page 1 starts below the bar"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


# ── The tools, driven the way a visitor drives them ───────────────────────
#
# The tests above call the engine through the worker. These go through the
# page: what it reads from pdf.js, what it shows, and what it sends. Each one
# is a bug that was live because nothing exercised that path.

def open_tool(page, site_url, tool):
    page.goto(site_url + "/index.html", wait_until="load")
    page.evaluate("(tool) => { ensureWorker(); openTool(tool); }", tool)
    page.wait_for_function("() => isReady === true", timeout=BOOT_TIMEOUT_MS, polling=200)


def pdf_file(name, data):
    return {"name": name, "mimeType": "application/pdf", "buffer": data}


def download_after(page, click):
    with page.expect_download(timeout=120_000) as got:
        page.click(click)
    with open(got.value.path(), "rb") as f:
        return f.read()


def downloads_during(page, action, wait_ms=3000):
    seen = []

    def note(download):
        seen.append(download)
    page.on("download", note)
    action()
    page.wait_for_timeout(wait_ms)
    page.remove_listener("download", note)
    return seen


def workspace_open(tool):
    """True once the tool has opened a file and is showing it."""
    return f"() => document.getElementById('{tool}-workspace').style.display !== 'none'"


FORM_CONTROLS_JS = """(overlay) => ({
    boxes:  [...document.querySelectorAll(overlay + ' input[type=checkbox]')].map(e => e.checked),
    radios: [...document.querySelectorAll(overlay + ' input[type=radio]')].map(e => e.checked),
    dropDown: document.querySelector(overlay + ' select:not([multiple])').value,
    listBox: [...document.querySelector(overlay + ' select[multiple]').selectedOptions].map(o => o.value),
})"""


@pytest.mark.parametrize("tool", ["fillform", "fillsign"])
def test_forms_show_and_keep_tick_boxes_radio_buttons_and_lists(page, site_url, tool):
    """Typing a name and saving used to untick every box, clear every radio
    group, and fail outright on a form with a drop-down."""
    overlay = f"#{tool}-overlay"
    open_tool(page, site_url, tool)
    page.set_input_files(f"#{tool}-upload", pdf_file("form.pdf", make_full_form_pdf()))
    page.wait_for_selector(f"{overlay} .fillform-field", timeout=60_000)

    assert page.evaluate(FORM_CONTROLS_JS, overlay) == {
        "boxes": [True, False], "radios": [True, False], "dropDown": "B", "listBox": ["B"]}

    page.fill(f"{overlay} input[type=text]", "Ada")
    assert form_state(download_after(page, f"#{tool}-btn")) == {**UNTOUCHED_FORM, "name": "Ada"}

    page.locator(f"{overlay} input[type=checkbox]").nth(0).uncheck()
    page.locator(f"{overlay} input[type=checkbox]").nth(1).check()
    page.locator(f"{overlay} input[type=radio]").nth(1).check()
    page.select_option(f"{overlay} select:not([multiple])", "C")
    page.select_option(f"{overlay} select[multiple]", ["A", "C"])
    assert form_state(download_after(page, f"#{tool}-btn")) == {
        "name": "Ada", "cb_ticked": ["/Off"], "cb_empty": ["/Yes"], "grp": ["/Off", "/optB"], "dd": "C", "lb": ["A", "C"]}


def test_form_boxes_sit_on_their_fields_on_a_rotated_page(page, site_url):
    """The boxes were placed from each field's own rectangle, which knows
    nothing about the page being shown turned."""
    open_tool(page, site_url, "fillform")
    page.set_input_files("#fillform-upload", pdf_file("form.pdf", make_full_form_pdf(rotate=90)))
    page.wait_for_selector("#fillform-overlay .fillform-field", timeout=60_000)
    got = page.evaluate("""() => {
        const canvas = document.getElementById('fillform-canvas');
        const el = document.querySelector('#fillform-overlay input[type=text]');
        return { canvas: [canvas.width, canvas.height],
                 box: [el.style.left, el.style.top, el.style.width, el.style.height].map(parseFloat) };
    }""")
    # A 612 x 792 page turned a quarter is shown 792 wide; the text field is at
    # x 100-300, y 700-720. Turned clockwise, the page's bottom edge is on the
    # left: across = y, down = x.
    scale = got["canvas"][0] / 792
    assert got["canvas"][1] == pytest.approx(612 * scale, abs=1)
    assert got["box"] == pytest.approx([700 * scale, 100 * scale, 20 * scale, 200 * scale], abs=1.5)


def test_a_failed_merge_says_why_and_a_finished_one_says_so(page, site_url):
    """Merge's status line hid itself when a run ended, so a failure showed
    nothing at all."""
    open_tool(page, site_url, "merge")
    page.set_input_files("#pdf-upload", [pdf_file("a.pdf", make_pdf(1)),
                                         pdf_file("locked.pdf", make_encrypted_pdf(password="pw"))])
    page.click("#merge-btn")
    page.wait_for_function("() => document.getElementById('status').classList.contains('text-red')", timeout=120_000)
    assert page.is_visible("#status")
    assert "password" in page.inner_text("#status").lower()

    page.fill("#merge-password", "pw")
    assert pages(download_after(page, "#merge-btn")) >= 2
    page.wait_for_function("() => document.getElementById('status').textContent.includes('Done')", timeout=30_000)
    assert page.is_visible("#status")


def test_rotate_does_not_turn_every_page_when_the_page_box_names_none(page, site_url):
    """Text that parsed to no page ("odd") was sent as an empty list, which
    means every page, while the preview said "Rotating 0 page(s)"."""
    open_tool(page, site_url, "rotate")
    page.set_input_files("#rotate-upload", pdf_file("three.pdf", make_pdf(3)))
    page.wait_for_selector("#rotate-thumbnail-grid canvas", timeout=60_000)

    page.fill("#rotate-pages", "odd")
    assert downloads_during(page, lambda: page.click("#rotate-btn")) == []
    assert "Enter page numbers" in page.inner_text("#rotate-status")
    assert "Enter page numbers" in page.inner_text("#rotate-preview")

    page.fill("#rotate-pages", "2\u20133")                 # an en dash, as a phone types it
    rotated = PdfReader(io.BytesIO(download_after(page, "#rotate-btn")))
    assert [p.rotation for p in rotated.pages] == [0, 90, 90]

    page.fill("#rotate-pages", "")
    everything = PdfReader(io.BytesIO(download_after(page, "#rotate-btn")))
    assert [p.rotation for p in everything.pages] == [90, 90, 90]


def test_inspect_says_whether_a_file_is_encrypted(page, site_url):
    """It read a property pdf.js does not have, and always said "No"."""
    open_tool(page, site_url, "inspect")

    def encrypted(data, password=""):
        page.set_input_files("#inspect-upload", pdf_file("x.pdf", data))
        page.fill("#inspect-password", password)
        page.click("#inspect-btn")
        page.wait_for_selector("#inspect-results .inspect-row", timeout=60_000)
        rows = page.evaluate("""() => Object.fromEntries([...document.querySelectorAll('#inspect-results .inspect-row')]
            .map(r => [r.querySelector('.inspect-key')?.textContent, r.querySelector('.inspect-val')?.textContent]))""")
        return rows["Encrypted"]

    assert encrypted(make_encrypted_pdf(password="pw"), "pw") == "Yes"
    assert encrypted(make_pdf(1)) == "No"


def coloured_pages():
    """Four pages, each one solid colour, so a canvas says which it shows."""
    from reportlab.pdfgen import canvas as rl_canvas
    colours = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(300, 300))
    for r, g, b in colours:
        c.setFillColorRGB(r / 255, g / 255, b / 255)
        c.rect(0, 0, 300, 300, stroke=0, fill=1)
        c.showPage()
    c.save()
    return buf.getvalue(), colours


@pytest.mark.parametrize("tool", ["redact", "edit", "sign", "fillsign"])
def test_two_quick_clicks_on_next_show_the_page_the_label_names(page, site_url, tool):
    """The second click started a second drawing on the same canvas, which
    pdf.js refuses: page 2 stayed on screen while the label, and whatever was
    drawn next, belonged to page 3. In Redact that put the black boxes on a
    page the visitor was not looking at."""
    data, colours = coloured_pages()
    open_tool(page, site_url, tool)
    page.set_input_files(f"#{tool}-upload", pdf_file("pages.pdf", data))
    page.wait_for_function(
        f"() => document.getElementById('{tool}-page-indicator').textContent.trim() === 'Page 1 / 4'"
        f" && document.getElementById('{tool}-canvas').width > 300", timeout=60_000)

    page.evaluate(f"() => {{ const next = document.getElementById('{tool}-next-page'); next.click(); next.click(); }}")
    page.wait_for_function(
        f"() => document.getElementById('{tool}-page-indicator').textContent.trim() === 'Page 3 / 4'"
        f" && !document.getElementById('{tool}-overlay').classList.contains('is-rendering')", timeout=30_000)
    page.wait_for_timeout(500)

    shown = page.evaluate(f"""() => {{
        const canvas = document.getElementById('{tool}-canvas');
        return [...canvas.getContext('2d').getImageData(canvas.width >> 1, canvas.height >> 1, 1, 1).data].slice(0, 3);
    }}""")
    assert shown == list(colours[2]), f"the label says page 3 but the canvas shows {shown}"
    assert page.inner_text(f"#{tool}-page-indicator").strip() == "Page 3 / 4"


def test_enter_on_a_focused_button_presses_only_that_button(page, site_url):
    """A page-wide shortcut pressed the open tool's main button on Enter
    wherever the focus was. On that button itself the job started twice, and
    the second download got a made-up name."""
    data, _colours = coloured_pages()
    open_tool(page, site_url, "redact")
    page.set_input_files("#redact-upload", pdf_file("pages.pdf", data))
    page.wait_for_function(workspace_open("redact"), timeout=60_000)
    page.focus("#redact-next-page")
    page.keyboard.press("Enter")
    page.wait_for_function(
        "() => document.getElementById('redact-page-indicator').textContent.trim() === 'Page 2 / 4'", timeout=30_000)
    page.wait_for_timeout(500)
    assert "text-red" not in page.get_attribute("#redact-status", "class"), page.inner_text("#redact-status")

    page.evaluate("() => openTool('rotate')")
    page.set_input_files("#rotate-upload", pdf_file("three.pdf", make_pdf(3)))
    page.wait_for_selector("#rotate-thumbnail-grid canvas", timeout=60_000)
    page.focus("#rotate-btn")
    started = downloads_during(page, lambda: page.keyboard.press("Enter"), wait_ms=8000)
    assert [d.suggested_filename for d in started] == ["three_rotated.pdf"]


@pytest.mark.parametrize("tool,ready", [
    ("redact", workspace_open("redact")),
    ("sign", workspace_open("sign")),
    ("reorder", "() => document.querySelectorAll('#thumbnail-grid canvas').length === 2"),
    ("fillform", "() => document.querySelectorAll('#fillform-overlay .fillform-field').length > 0"),
], ids=["redact", "sign", "reorder", "fillform"])
def test_a_password_typed_after_choosing_the_file_opens_it(page, site_url, tool, ready):
    """The message said to enter the password "and try again", and there was
    nothing to try: choosing the same file twice is not a change."""
    locked = make_form_pdf(password="pw") if tool == "fillform" else make_encrypted_pdf(2, password="pw")
    open_tool(page, site_url, tool)
    page.set_input_files(f"#{tool}-upload", pdf_file("locked.pdf", locked))
    page.wait_for_function(
        f"() => {{ const s = document.getElementById('{tool}-status');"
        " return s.classList.contains('text-red') && /password/i.test(s.textContent); }", timeout=60_000)
    assert page.evaluate(ready) is False

    page.fill(f"#{tool}-password", "pw")
    page.press(f"#{tool}-password", "Enter")
    page.wait_for_function(ready, timeout=60_000)
    assert "text-red" not in page.get_attribute(f"#{tool}-status", "class")


SVG_SIGNATURE = (b'<svg xmlns="http://www.w3.org/2000/svg" width="300" height="100">'
                 b'<path d="M10 80 L290 20" stroke="#0000cc" stroke-width="12"/></svg>')


def test_an_uploaded_signature_in_any_format_the_browser_shows_is_signed(page, site_url):
    """An SVG previewed, placed, and "Done! File downloaded." appeared: the
    PDF had no signature in it. The engine cannot read SVG, and skipped it."""
    open_tool(page, site_url, "sign")
    page.set_input_files("#sign-upload", pdf_file("doc.pdf", make_line_pdf()))
    page.wait_for_function(workspace_open("sign"), timeout=60_000)
    page.click("#sign-mode-upload")
    page.set_input_files("#sign-upload-image", {"name": "sig.svg", "mimeType": "image/svg+xml", "buffer": SVG_SIGNATURE})
    page.wait_for_function("() => document.getElementById('sign-upload-preview').src.startsWith('data:image/png')",
                           timeout=30_000)
    page.check("#sign-remember")
    page.click("#sign-add-btn")
    page.wait_for_selector("#sign-overlay .sign-item", timeout=30_000)
    signed = PdfReader(io.BytesIO(download_after(page, "#sign-btn")))
    assert len(signed.pages[0].images) == 1

    # A saved signature keeps its own shape (it was always reused at 400:140).
    page.wait_for_function("() => !document.getElementById('sign-use-saved').hidden", timeout=30_000)
    before = page.locator("#sign-overlay .sign-item").count()
    page.click("#sign-use-saved")
    page.wait_for_function(f"() => document.querySelectorAll('#sign-overlay .sign-item').length > {before}",
                           timeout=30_000)
    box = page.evaluate("""() => { const items = document.querySelectorAll('#sign-overlay .sign-item');
                                   const r = items[items.length - 1].getBoundingClientRect();
                                   return r.width / r.height; }""")
    assert box == pytest.approx(3.0, rel=0.08)



# ── Starting the engine, and pressing buttons twice ────────────────────────

def watermark_ready(page, name, data):
    page.evaluate("() => openTool('watermark')")
    page.set_input_files("#watermark-upload", pdf_file(name, data))
    page.fill("#watermark-text", "DRAFT")


def test_a_failed_engine_start_can_be_retried_without_reloading(browser, site_url):
    """Every later click said "Engine already starting, please wait" until the
    page was reloaded."""
    # Without a service worker, so the request can be made to fail.
    context = browser.new_context(accept_downloads=True, service_workers="block")
    try:
        page = context.new_page()
        engine = re.compile(r"/core/pdf_engine\.py")
        context.route(engine, lambda route: route.abort())
        page.goto(site_url + "/index.html", wait_until="load")
        watermark_ready(page, "a.pdf", make_pdf(2))
        page.click("#watermark-btn")
        page.wait_for_function(
            "() => /could not start/.test(document.getElementById('watermark-status').textContent)",
            timeout=BOOT_TIMEOUT_MS)
        assert page.is_enabled("#watermark-btn")

        context.unroute(engine)
        assert pages(download_after(page, "#watermark-btn")) == 2
    finally:
        context.close()


def test_an_engine_that_dies_mid_job_is_replaced(page, site_url):
    """The tool spun forever, and every other tool's button was useless."""
    open_tool(page, site_url, "watermark")
    watermark_ready(page, "a.pdf", make_pdf(2))
    # The result never arrives; then the worker reports that it has failed.
    page.evaluate("""() => { const deliver = worker.onmessage;
        worker.onmessage = e => { if (e.data.type !== 'SUCCESS') deliver(e); }; }""")
    page.click("#watermark-btn")
    page.wait_for_timeout(2000)
    assert page.is_disabled("#watermark-btn")
    page.evaluate("() => worker.onerror()")
    assert "stopped unexpectedly" in page.inner_text("#watermark-status")
    assert page.is_enabled("#watermark-btn")
    assert pages(download_after(page, "#watermark-btn")) == 2


def test_two_tools_started_while_the_engine_loads_both_finish(page, site_url):
    """The second click was answered with "please wait" and then dropped."""
    page.goto(site_url + "/index.html", wait_until="load")
    saved = []
    page.on("download", lambda download: saved.append(download))
    watermark_ready(page, "first.pdf", make_pdf(2))
    page.click("#watermark-btn")
    page.evaluate("() => openTool('pagenums')")
    page.set_input_files("#pagenums-upload", pdf_file("second.pdf", make_pdf(2)))
    page.click("#pagenums-btn")
    assert page.evaluate("() => isReady") is False, "the engine was meant to be still starting"

    deadline = time.monotonic() + BOOT_TIMEOUT_MS / 1000
    while len(saved) < 2 and time.monotonic() < deadline:
        page.wait_for_timeout(500)
    assert sorted(d.suggested_filename.split("_")[0] for d in saved) == ["first", "second"]


def test_a_tool_runs_once_at_a_time(page, site_url):
    """Pressed again mid-run, the first file downloaded under the second one's
    name and the second under a made-up one."""
    open_tool(page, site_url, "watermark")
    watermark_ready(page, "first.pdf", make_pdf(2))
    # Hold the result back, so the second press lands while the first runs.
    page.evaluate("""() => { const deliver = worker.onmessage;
        worker.onmessage = e => e.data.type === 'SUCCESS' ? setTimeout(() => deliver(e), 3000) : deliver(e); }""")
    saved = []
    page.on("download", lambda download: saved.append(download))
    # In one go: press, choose another file before the first is even read, and
    # press again.
    assert page.evaluate("""(other) => {
        const button = document.getElementById('watermark-btn');
        button.click();
        const chosen = new DataTransfer();
        chosen.items.add(new File([Uint8Array.from(atob(other), c => c.charCodeAt(0))], 'second.pdf',
                                  { type: 'application/pdf' }));
        document.getElementById('watermark-upload').files = chosen.files;
        button.click();
        return button.disabled;
    }""", b64(make_pdf(3)))
    page.wait_for_timeout(9000)
    assert [d.suggested_filename for d in saved] == ["first_watermarked.pdf"]
    assert page.is_enabled("#watermark-btn")


def test_a_bulk_run_names_the_files_it_could_not_process(page, site_url):
    """The page said "Done!"; the failure was a note inside the zip."""
    open_tool(page, site_url, "compress")
    page.set_input_files("#compress-upload", [pdf_file("good.pdf", make_pdf(1)), pdf_file("bad.pdf", b"not a pdf")])
    download_after(page, "#compress-btn")
    page.wait_for_function("() => /bad\\.pdf/.test(document.getElementById('compress-status').textContent)",
                           timeout=30_000)
    assert "text-red" in page.get_attribute("#compress-status", "class")


# ── Pictures and text the browser has to draw ──────────────────────────────

# Draws a page of the given PDF with the site's copy of pdf.js.
RENDER_JS = """async ({ data, number }) => {
    const pdf = await pdfjsLib.getDocument({ data: Uint8Array.from(atob(data), c => c.charCodeAt(0)) }).promise;
    const page = await pdf.getPage(number);
    const viewport = page.getViewport({ scale: 1 });
    const canvas = document.createElement('canvas');
    canvas.width = viewport.width; canvas.height = viewport.height;
    const ctx = canvas.getContext('2d');
    await page.render({ canvasContext: ctx, viewport }).promise;
    const at = (x, y) => [...ctx.getImageData(canvas.width * x | 0, canvas.height * y | 0, 1, 1).data].slice(0, 3);
    return { size: [canvas.width, canvas.height],
             corners: [at(.25, .25), at(.75, .25), at(.25, .75), at(.75, .75)] };
}"""

# A wide picture with a different colour in each corner.
QUADRANTS_JS = """() => {
    const canvas = document.createElement('canvas');
    canvas.width = 64; canvas.height = 32;
    const ctx = canvas.getContext('2d');
    [['#f00', 0, 0], ['#0f0', 32, 0], ['#00f', 0, 16], ['#ff0', 32, 16]].forEach(([colour, x, y]) => {
        ctx.fillStyle = colour; ctx.fillRect(x, y, 32, 16);
    });
    return canvas.toDataURL('image/jpeg', 0.95).split(',')[1];
}"""

# What the browser itself shows for a photo with an orientation tag.
AS_SEEN_JS = """async (data) => {
    const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0));
    const bitmap = await createImageBitmap(new Blob([bytes], { type: 'image/jpeg' }), { imageOrientation: 'from-image' });
    const canvas = document.createElement('canvas');
    canvas.width = bitmap.width; canvas.height = bitmap.height;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(bitmap, 0, 0);
    const at = (x, y) => [...ctx.getImageData(canvas.width * x | 0, canvas.height * y | 0, 1, 1).data].slice(0, 3);
    return { size: [canvas.width, canvas.height],
             corners: [at(.25, .25), at(.75, .25), at(.25, .75), at(.75, .75)] };
}"""


def with_orientation(jpeg, value):
    """`jpeg` with an EXIF orientation tag, as a phone camera writes it; both
    byte orders are in use, so take turns."""
    order = "<" if value % 2 else ">"
    tiff = struct.pack(order + "2sHIHHHIHHI", b"II" if order == "<" else b"MM", 42, 8, 1, 0x0112, 3, 1, value, 0, 0)
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(tiff) + 8) + b"Exif\0\0" + tiff + jpeg[2:]


def test_images_to_pdf_turns_phone_photos_the_right_way_up(page, site_url):
    """A portrait photo from a phone came out lying on its side."""
    open_tool(page, site_url, "topdf")
    plain = unb64(page.evaluate(QUADRANTS_JS))
    photos = [with_orientation(plain, value) for value in range(1, 9)]
    page.set_input_files("#topdf-upload", [{"name": f"{n}.jpg", "mimeType": "image/jpeg", "buffer": photo}
                                           for n, photo in enumerate(photos, 1)])
    result = b64(download_after(page, "#topdf-btn"))
    for number, photo in enumerate(photos, 1):
        seen = page.evaluate(AS_SEEN_JS, b64(photo))
        drawn = page.evaluate(RENDER_JS, {"data": result, "number": number})
        assert drawn["size"] == seen["size"], f"orientation {number}"
        for got, expected in zip(drawn["corners"], seen["corners"]):
            assert got == pytest.approx(expected, abs=40), f"orientation {number}: {drawn} != {seen}"


def test_images_to_pdf_says_which_picture_it_left_out(page, site_url):
    """The message was replaced at once by "Done!"."""
    open_tool(page, site_url, "topdf")
    good = unb64(page.evaluate(QUADRANTS_JS))
    page.set_input_files("#topdf-upload", [{"name": "broken.jpg", "mimeType": "image/jpeg", "buffer": b"\xff\xd8nope"},
                                           {"name": "fine.jpg", "mimeType": "image/jpeg", "buffer": good}])
    assert pages(download_after(page, "#topdf-btn")) == 1
    page.wait_for_function("() => /broken\\.jpg/.test(document.getElementById('topdf-status').textContent)",
                           timeout=30_000)


def test_chinese_text_is_drawn_when_the_file_does_not_carry_its_font(page, site_url):
    """It drew nothing: blank previews, and Redact's output lost the text."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas as rl_canvas
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(300, 200))
    c.setFont("STSong-Light", 28)
    c.drawString(20, 100, "中文内容测试文件")
    c.save()

    open_tool(page, site_url, "redact")
    page.set_input_files("#redact-upload", pdf_file("cn.pdf", buf.getvalue()))
    page.wait_for_function(workspace_open("redact"), timeout=60_000)
    page.wait_for_timeout(1000)
    dark = page.evaluate("""() => { const c = document.getElementById('redact-canvas');
        const data = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
        let n = 0; for (let i = 0; i < data.length; i += 4) if (data[i] < 128 && data[i + 3]) n++; return n; }""")
    assert dark > 1000, f"only {dark} dark pixels"


# ── Phones ─────────────────────────────────────────────────────────────────

@pytest.fixture
def phone(browser):
    context = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=3,
                                  is_mobile=True, has_touch=True, accept_downloads=True)
    context.route(re.compile(r"google(tagmanager|-analytics)\.com"), lambda route: route.abort())
    yield context.new_page()
    context.close()


def letter_page():
    from reportlab.pdfgen import canvas as rl_canvas
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(612, 792))
    c.drawString(72, 720, "Top line")
    c.drawString(72, 40, "Bottom line")
    c.save()
    return buf.getvalue()


def open_on_phone(page, site_url, tool):
    """Open a letter-size page in `tool` and return the overlay's box on screen."""
    open_tool(page, site_url, tool)
    page.set_input_files(f"#{tool}-upload", pdf_file("letter.pdf", letter_page()))
    # The page indicator reads "Page 1 / 1" before anything is loaded, so wait
    # for the drawing itself.
    page.wait_for_function(
        f"() => document.getElementById('{tool}-overlay').offsetHeight > 100"
        f" && !document.getElementById('{tool}-overlay').classList.contains('is-rendering')", timeout=60_000)
    # "instant": the site scrolls smoothly, and the box is measured next.
    page.evaluate(f"() => document.getElementById('{tool}-canvas-wrap')"
                  ".scrollIntoView({ block: 'center', behavior: 'instant' })")
    page.wait_for_timeout(500)
    return page.locator(f"#{tool}-overlay").bounding_box()


def scrolled(page):
    return page.evaluate("() => document.scrollingElement.scrollTop")


def drag_finger(page, start, end, steps=10):
    """A real touch gesture, so the browser decides whether it scrolls."""
    cdp = page.context.new_cdp_session(page)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": start[0], "y": start[1]}]})
    for step in range(1, steps + 1):
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [
            {"x": start[0] + (end[0] - start[0]) * step / steps, "y": start[1] + (end[1] - start[1]) * step / steps}]})
        page.wait_for_timeout(16)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    page.wait_for_timeout(1000)


@pytest.mark.parametrize("tool", ["redact", "edit", "sign"])
def test_the_whole_page_is_on_a_phone_screen(phone, site_url, tool):
    """It was drawn 918 pixels wide in a box that a finger could not scroll,
    so most of it could not be reached."""
    box = open_on_phone(phone, site_url, tool)
    assert box["x"] >= 0 and box["x"] + box["width"] <= 390, box
    assert box["height"] <= 844 * 0.75 + 1, box
    assert box["height"] / box["width"] == pytest.approx(792 / 612, rel=0.02)
    assert phone.evaluate(f"""() => {{ const w = document.getElementById('{tool}-canvas-wrap');
        return w.scrollWidth <= w.clientWidth + 1 && w.scrollHeight <= w.clientHeight + 1; }}""")
    # Drawn at the screen's own resolution, or the text would be unreadable.
    assert phone.evaluate(f"() => document.getElementById('{tool}-canvas').width") >= box["width"] * 2.5


def test_turning_the_phone_fits_the_page_again(phone, site_url):
    open_on_phone(phone, site_url, "edit")
    phone.set_viewport_size({"width": 844, "height": 390})
    phone.wait_for_function("() => document.getElementById('edit-overlay').offsetHeight <= 390 * 0.75 + 1",
                            timeout=30_000)
    phone.set_viewport_size({"width": 390, "height": 844})
    phone.wait_for_function("() => document.getElementById('edit-overlay').offsetHeight > 380", timeout=30_000)


def test_a_tap_on_a_phone_puts_text_where_the_finger_was(phone, site_url):
    box = open_on_phone(phone, site_url, "edit")
    phone.once("dialog", lambda dialog: dialog.accept("HERE"))
    phone.touchscreen.tap(box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.25)
    phone.wait_for_selector("#edit-overlay .redact-text-box", timeout=10_000)
    result = PdfReader(io.BytesIO(download_after(phone, "#edit-btn")))
    found = []

    def visit(text, cm, tm, *_):
        if "HERE" in text:
            found.append((tm[4] * cm[0] + tm[5] * cm[2] + cm[4], tm[4] * cm[1] + tm[5] * cm[3] + cm[5]))
    result.pages[0].extract_text(visitor_text=visit)
    assert found[0] == pytest.approx((612 * 0.5, 792 * 0.75 - 14), abs=6)


@pytest.mark.parametrize("tool", ["edit", "sign"])
def test_a_swipe_over_the_page_scrolls(phone, site_url, tool):
    """It did nothing, and in Edit it asked for text to add."""
    box = open_on_phone(phone, site_url, tool)
    asked = []
    phone.on("dialog", lambda dialog: (asked.append(dialog.message), dialog.dismiss()))
    before = scrolled(phone)
    # A point that is on the screen even if the page were wider than it.
    middle = min(box["x"] + box["width"] / 2, 195)
    drag_finger(phone, (middle, box["y"] + 100), (middle, box["y"] + 350))   # finger down: page goes up
    assert scrolled(phone) < before - 50
    assert not asked


def test_a_finger_draws_a_redaction_box_on_a_phone(phone, site_url):
    box = open_on_phone(phone, site_url, "redact")
    before = scrolled(phone)
    start = (box["x"] + box["width"] * 0.2, box["y"] + box["height"] * 0.3)
    drag_finger(phone, start, (start[0] + 160, start[1] + 80))
    phone.wait_for_selector("#redact-overlay .redact-box:not(.redact-box-drawing)", timeout=10_000)
    drawn = phone.locator("#redact-overlay .redact-box").bounding_box()
    assert drawn["width"] == pytest.approx(160, abs=6) and drawn["height"] == pytest.approx(80, abs=6)
    assert scrolled(phone) == before
