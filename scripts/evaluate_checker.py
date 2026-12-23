#!/usr/bin/env python3
"""Measure the redaction checker on real documents.

The unit tests prove the checker handles the structures we know about. They
can't say how it does on documents nobody here made, which is what matters:
one that misses real redactions is useless, and one that flags ordinary
documents gets switched off. This script answers both, two ways.

1. Against documents with known answers:

       git clone https://github.com/freelawproject/x-ray
       git -C x-ray checkout 4b4f5a9c77c78175eff4bb453f1047b8197ef9f5
       python3 scripts/evaluate_checker.py --labelled x-ray/tests/assets

   Free Law Project's x-ray is a respected checker for bad redactions in
   court filings, and its test files come with the right answer for each in
   its own tests. The table below is copied from those tests. The script
   exits 1 unless every bad redaction is found and no clean file is flagged,
   and CI runs it (the "Checker accuracy" job in static.yml).

2. Against any folder of ordinary PDFs:

       python3 scripts/evaluate_checker.py --corpus ~/pdfs [--max-flagged 5]

   There are no answers here, only a rate: how many files are flagged, which
   ones, and why. Look at those by hand. On 200 PDFs from the GovDocs1 corpus
   of US government documents (zip 000), this version flags 7. Each is text
   that really can't be seen: chart labels under a white box, a caption under
   a table, place names on a map outside the part that is shown. (0.4.0
   flagged 6: it could not read the map's page, and skipped it without
   saying so.) The version before that flagged 57, nearly all of them wrongly.

   It also prints how many files have a page that could not be read. The
   command and the Action report those as errors, so that number is how often
   a gate would stop on a document through no fault of its author: 0 of 200.

Files are untrusted: each is checked in its own process with a time limit,
so one that hangs or exhausts memory can't take the run down.
"""
import argparse
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# What x-ray's own tests (tests/test_utils.py at the commit above) say about
# each of its files. "bad" files have text hidden by a failed redaction.
XRAY_COMMIT = "4b4f5a9c77c78175eff4bb453f1047b8197ef9f5"
BAD = {
    "rectangles_yes.pdf": "three bad redactions on page 1: black text on black boxes",
    "bad_cross_hatched_redactions.pdf": "text under cross-hatched boxes",
    # x-ray itself misses this one (an expected failure in its tests): text
    # under white square annotations, with corrections typed on top.
    "hidden_text_on_visible_text.pdf": "two pieces of text under white-out annotations",
}
CLEAN = {
    "rect_ordering_0.8.pdf", "rect_ordering_1.23.pdf", "rect_ordering_2.1.pdf", "rect_ordering_3.20.pdf",
    "rect_ordering_4.1.pdf", "rect_ordering_5.2.pdf", "rect_ordering_6.19.pdf",    # text on top of opaque boxes
    "no_bad_redactions.2.1.pdf", "no_bad_redactions.3.1.pdf",                     # winding rules leave the middle unfilled
    "no_bad_redactions.3.2.pdf", "no_bad_redactions.6.2.pdf",                     # browser prints: shapes are clipped
    "no_bad_redactions.4.1.pdf", "no_bad_redactions.5.5.pdf", "no_bad_redactions.7.1.pdf",
    "no_bad_redactions.8.1.pdf",                                                  # only a date stamp under each box
    "whitespace_redactions.pdf", "whitespace_redactions_2.pdf", "whitespace_redaction_with_comma.pdf",
    "unfilled_rect.pdf", "ok_words.pdf", "multi_line_redaction_ok.pdf", "partial_intersections_ok.pdf",
    "rectangles_no.pdf",
}
# In x-ray's tests only for finding rectangles; it has no stated answer.
UNLABELLED = {"rectangles_yes_2.pdf"}

WORKER = """
import json, logging, sys
sys.path.insert(0, sys.argv[2])
logging.getLogger("pypdf").setLevel(logging.CRITICAL)
from core.pdf_engine import process_check_redaction
with open(sys.argv[1], "rb") as f:
    report = json.loads(process_check_redaction(f.read()))
print(json.dumps({"hidden": report["hidden_text_found"], "pages": report["pages"],
                  "unchecked": report.get("unchecked_pages") or [],
                  "findings": [[f["kind"], f["page"], f["text"][:70]] for f in report["findings"]]}))
"""


def check(path, timeout):
    """One file, in its own process. Returns the worker's dict, or {"error": ...}."""
    try:
        done = subprocess.run([sys.executable, "-I", "-c", WORKER, path, ROOT], capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"error": f"no answer after {timeout}s"}
    lines = done.stdout.strip().splitlines()
    if done.returncode != 0 or not lines:
        reason = (done.stderr.strip().splitlines() or ["no output"])[-1]
        return {"error": reason[:160]}
    return json.loads(lines[-1])


def describe(result):
    if "error" in result:
        return "could not be checked: " + result["error"]
    unread = result.get("unchecked") or []
    partly = f" (page {', '.join(map(str, unread))} could not be read)" if unread else ""
    if not result["hidden"]:
        return ("not fully checked" if unread else "clean") + partly
    kinds = {}
    for kind, _page, _text in result["findings"]:
        kinds[kind] = kinds.get(kind, 0) + 1
    return "hidden text: " + ", ".join(f"{n} x {kind}" for kind, n in sorted(kinds.items())) + partly


def pdfs_in(folder):
    return sorted(os.path.join(base, name) for base, _dirs, names in os.walk(folder)
                  for name in names if name.lower().endswith(".pdf"))


def run_labelled(folder, timeout):
    found, missed, wrongly_flagged, problems = 0, [], [], []
    names = {os.path.basename(p): p for p in pdfs_in(folder)}
    absent = sorted((set(BAD) | CLEAN) - set(names))
    if absent:
        print(f"These labelled files are not in {folder}: {', '.join(absent)}")
        print(f"The labels are for x-ray at commit {XRAY_COMMIT}.")
        return 1
    for name in sorted(names):
        result = check(names[name], timeout)
        expected = "bad" if name in BAD else "clean" if name in CLEAN else "no label"
        print(f"{name:42} {expected:9} {describe(result)}")
        if "error" in result or result.get("unchecked"):
            problems.append(name)
        elif name in BAD:
            if result["hidden"]:
                found += 1
            else:
                missed.append(name)
        elif name in CLEAN and result["hidden"]:
            wrongly_flagged.append(name)
    print(f"\nBad redactions found: {found} of {len(BAD)}. Clean files flagged: {len(wrongly_flagged)} of {len(CLEAN)}.")
    for label, names_ in (("Missed", missed), ("Wrongly flagged", wrongly_flagged), ("Could not be checked", problems)):
        if names_:
            print(f"{label}: {', '.join(names_)}")
    return 1 if missed or wrongly_flagged or problems else 0


def run_corpus(folder, timeout, max_flagged):
    files = pdfs_in(folder)
    flagged, errors, partly, pages = [], [], [], 0
    for path in files:
        result = check(path, timeout)
        pages += result.get("pages") or 0
        if "error" in result:
            errors.append((path, result["error"]))
            continue
        if result["hidden"]:
            flagged.append((path, result))
        if result.get("unchecked"):
            partly.append((path, result["unchecked"]))
    # A file with a page the checker could not read is reported as an error by
    # the command and the Action, so this number is how often a gate would
    # stop on a document through no fault of its author.
    print(f"{len(files)} files, {pages} pages: {len(flagged)} flagged, {len(errors)} could not be checked, "
          f"{len(partly)} with a page that could not be read.")
    for path, unread in partly:
        print(f"\n{os.path.relpath(path, folder)}: page {', '.join(map(str, unread))} could not be read")
    for path, result in flagged:
        print(f"\n{os.path.relpath(path, folder)}: {describe(result)}")
        for kind, page, text in result["findings"][:5]:
            print(f"    page {page}, {kind}: {text!r}")
    for path, error in errors:
        print(f"\n{os.path.relpath(path, folder)}: {error}")
    if max_flagged is not None and len(flagged) > max_flagged:
        print(f"\nMore than {max_flagged} files flagged.")
        return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--labelled", metavar="DIR", help="x-ray's tests/assets folder, at the commit in this file")
    parser.add_argument("--corpus", metavar="DIR", help="a folder of ordinary PDFs, searched recursively")
    parser.add_argument("--max-flagged", type=int, help="with --corpus: exit 1 if more files than this are flagged")
    parser.add_argument("--timeout", type=int, default=300, help="seconds allowed per file (default 300)")
    args = parser.parse_args(argv)
    if not args.labelled and not args.corpus:
        parser.error("give --labelled, --corpus, or both")
    status = 0
    if args.labelled:
        status |= run_labelled(args.labelled, args.timeout)
    if args.corpus:
        status |= run_corpus(args.corpus, args.timeout, args.max_flagged)
    return status


if __name__ == "__main__":
    sys.exit(main())
