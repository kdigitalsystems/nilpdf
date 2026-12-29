# nilpdf

**Find text still hiding in a "redacted" PDF.**

A black box drawn over text only covers it. The text stays in the file, and
anyone can select it, copy it, or search for it. That is how sealed material
leaked from a Paul Manafort court filing in 2019, and it keeps happening.

`nilpdf check-redaction` reads a PDF the way a script would and reports text
that is still there:

- **under a box**: text drawn first and then covered by an opaque box, a
  thick line or an image patch drawn over it (black boxes, white-out)
- **in the colour of the box behind it**: black text on a black box, which is
  what "highlighting in black" in a word processor produces, or white on
  white
- **under a redaction that was never applied**: `/Redact` marks, and filled
  box annotations sitting over live text
- **in an earlier saved version**: editors that save by appending changes
  keep the old version inside the same file

It needs only the redacted file, not the original. **Everything runs on your
machine.** The tool makes no network requests and sends nothing anywhere,
which matters most for exactly the documents you'd want to check.

```console
$ pip install git+https://github.com/kdigitalsystems/nilpdf@v0.4.1
$ nilpdf check-redaction filing.pdf
HIDDEN  filing.pdf: hidden text in 1 place
  page 1, hidden under a box: Page 1. SSN SECRET-123-45-6789
    Drawn over by a black shape but still in the file: it can be selected, copied and searched.
```

To try it once without installing anything:
`uvx --from git+https://github.com/kdigitalsystems/nilpdf@v0.4.1 nilpdf check-redaction filing.pdf`

Prefer a browser? The same check runs at
[nilpdf.com/check-pdf-redaction](https://nilpdf.com/check-pdf-redaction/), also
without uploading the file.

## Usage

```console
nilpdf check-redaction filing.pdf                # one file
nilpdf check-redaction docs/                     # every PDF under docs/, recursively
nilpdf check-redaction a.pdf b.pdf --password pw # encrypted PDFs
nilpdf check-redaction --json out/*.pdf          # machine-readable report
curl -s https://example.com/doc.pdf | nilpdf check-redaction -   # standard input
nilpdf check-redaction -v filing.pdf             # also show title, author and other properties
```

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Every file was checked and none has hidden text |
| `1` | At least one file has hidden text |
| `2` | No hidden text found, but a file couldn't be checked (unreadable, not a PDF, wrong password) or has a page that couldn't be read, or the arguments were wrong |

### In CI

On GitHub Actions, use the action. It annotates each file with hidden text on
the pull request and keeps the hidden text itself out of the logs:

```yaml
- uses: kdigitalsystems/nilpdf@v0
  with:
    paths: published/
    changed-only: true    # only the PDFs the pull request changed
```

See [the action's documentation](https://github.com/kdigitalsystems/nilpdf#github-action)
for its inputs and outputs. Anywhere else, the exit code does the work:

```yaml
- run: pip install git+https://github.com/kdigitalsystems/nilpdf@v0.4.1
- run: nilpdf check-redaction published/
```

### As a pre-commit hook

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/kdigitalsystems/nilpdf
    rev: v0.4.1
    hooks:
      - id: check-redaction
```

### From Python

```python
import nilpdf

report = nilpdf.check_redaction("filing.pdf")       # a path, or the PDF's bytes
if report["hidden_text_found"]:
    for f in report["findings"]:
        print(f["page"], f["kind"], f["text"])
```

Each finding has a `kind` (`covered_text`, `same_colour_text`,
`unapplied_redaction` or `earlier_revision`), a `page`, the hidden `text`, and
a `detail` explaining why it is still readable. Findings on the page also have
a `box`: where the hidden text is, as `[x0, y0, x1, y1]` in points from the
page's bottom-left corner. The report also lists document `metadata` (title, author
and so on, which can reveal information too) and any pages with an invisible
OCR text layer.

`unchecked_pages` lists pages that could not be read, and so were not checked.
When it is not empty, `hidden_text_found: False` does not mean the file is
clean; the command line reports such a file as an error.

The engine behind the website's other tools (merge, split, compress, redact,
sign and more) is available as `nilpdf.engine`. Those tools need Pillow and
reportlab, which the `full` extra adds:
`pip install "nilpdf[full] @ git+https://github.com/kdigitalsystems/nilpdf@v0.4.1"`.

## How it works, and what it can't see

The checker reads each page as a stack of layers, in the order they are
painted. A box hides text painted before it. Text painted after a box sits on
top and shows, unless it is the box's own colour. That is what keeps it from
crying wolf: a table background or a dark header bar is painted *before* its
text, so it is left alone, and a translucent highlighter is ignored because
the text shows through.

Real documents are less tidy than that, and the checker follows what a PDF
viewer does: shapes are cut to their clipping region (a web page printed to PDF
is one page-sized rectangle clipped to the printable area), a border drawn as
nested rectangles has a hole in the middle, and a box inside a reusable
fragment is placed where the fragment is drawn. Words that are drawn again on
top of whatever covers them, and a redaction tool's own labels such as
"Redacted" or a date stamped in every box, aren't reported.

It can't see inside images. If a scanned page was blacked out in the scan
itself, those pixels are simply gone or simply there, and there's no text to
find. Text behind a picture is how a scan with OCR is built, so it gets a
note, not a finding. Boxes drawn as curves or freehand ink aren't recognised.
A reported phrase can include a neighbouring word, or miss one at the very
edge of a box.

## How well it works

Measured on documents nobody here made, by
[`scripts/evaluate_checker.py`](https://github.com/kdigitalsystems/nilpdf/blob/main/scripts/evaluate_checker.py):

- On the test files of Free Law Project's
  [x-ray](https://github.com/freelawproject/x-ray), which are court filings
  with known answers, it finds all 3 with bad redactions and flags none of the
  23 built to look like bad redactions. The project's CI fails if either
  number changes.
- On 200 PDFs from the GovDocs1 corpus of US government documents, it flags 6.
  In each, text really can't be seen (chart labels under a white box, a
  caption under a table row). None is a redaction.

So a finding means the file has text a reader can't see. It doesn't mean
someone tried to redact it.

## Related

[x-ray](https://github.com/freelawproject/x-ray) from Free Law Project is an
excellent Python library for finding text under drawn rectangles in court
filings, and verifies candidates by rendering them. Its test files are the
benchmark above, and its list of redaction-tool labels is the one used here.
`nilpdf` needs no renderer, so it also runs in the browser for people who
won't install anything, and it checks annotations and earlier saved versions
as well.

## License

MIT. Source: [github.com/kdigitalsystems/nilpdf](https://github.com/kdigitalsystems/nilpdf)
