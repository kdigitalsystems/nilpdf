import io
import re
import zipfile
from pypdf import PdfWriter, PdfReader

def _ensure_py(data):
    """Handles both Browser (Pyodide) and Native Python (CI) inputs."""
    return data.to_py() if hasattr(data, 'to_py') else data

def _open_pdf(buf):
    """Open a PdfReader without decrypting it.

    Always lenient. This used to try strict=True first and fall back only if
    opening failed, but a strict reader also raises later, while pages and
    bookmarks are being read, on flaws every viewer tolerates. Merging a real
    government PDF with one odd bookmark failed that way.
    """
    return PdfReader(io.BytesIO(buf), strict=False)

def _open_reader(buf, password=""):
    """Open a PdfReader, decrypting with password if needed."""
    reader = _open_pdf(buf)
    if reader.is_encrypted:
        result = reader.decrypt(password or "")
        if result == 0:
            raise ValueError("Incorrect password. Please enter the correct PDF password.")
    return reader

def _needs_password(buf):
    """True if the file cannot be opened without typing a password. (Many
    files are encrypted only to restrict printing or copying, and open with
    an empty one.)"""
    reader = _open_pdf(buf)
    return bool(reader.is_encrypted) and reader.decrypt("") == 0


def _post_progress(status_id, pct, msg):
    """Send progress update to JS main thread when running in Pyodide."""
    try:
        from js import reportProgress
        reportProgress(status_id, pct, msg)
    except Exception:
        pass

def _compress_images(writer, quality=75, status_id="", start_pct=62, end_pct=92):
    """Best-effort re-compression of raw image XObjects to JPEG. Silent on failure."""
    try:
        from PIL import Image
        from pypdf.generic import NameObject, NumberObject
    except ImportError:
        return

    pages = writer.pages
    total_pages = max(len(pages), 1)
    for page_num, page in enumerate(pages):
        try:
            resources = page.get("/Resources")
            if resources is not None:
                if hasattr(resources, 'get_object'):
                    resources = resources.get_object()
                xobjects = resources.get("/XObject")
                if xobjects is not None:
                    if hasattr(xobjects, 'get_object'):
                        xobjects = xobjects.get_object()

                    for key in list(xobjects.keys()):
                        try:
                            xobj_ref = xobjects[key]
                            xobj = xobj_ref.get_object() if hasattr(xobj_ref, 'get_object') else xobj_ref

                            if str(xobj.get("/Subtype")) != "/Image":
                                continue

                            current_filter = xobj.get("/Filter")
                            if current_filter is not None:
                                if any(f in str(current_filter) for f in ("DCTDecode", "JPXDecode")):
                                    continue

                            bpc = int(xobj.get("/BitsPerComponent", 8))
                            if bpc != 8:
                                continue

                            width = int(xobj["/Width"])
                            height = int(xobj["/Height"])
                            cs_str = str(xobj.get("/ColorSpace", "/DeviceRGB"))
                            if cs_str == "/DeviceRGB":
                                mode, bpp = "RGB", 3
                            elif cs_str == "/DeviceGray":
                                mode, bpp = "L", 1
                            else:
                                continue

                            raw = xobj.get_data()
                            if len(raw) != width * height * bpp:
                                continue

                            img = Image.frombytes(mode, (width, height), raw)
                            buf = io.BytesIO()
                            img.save(buf, format="JPEG", quality=quality, optimize=True)
                            jpeg_bytes = buf.getvalue()

                            if len(jpeg_bytes) >= len(raw):
                                continue

                            # pypdf writes a stream's bytes from ._data, and its public
                            # set_data() only accepts FlateDecode, so there is no public
                            # way to store JPEG bytes. This used to set ._raw_data and
                            # ._data = None, written against older pypdf internals; with
                            # current pypdf that wrote a stream with no data, and every
                            # compression of a PDF with a raw image crashed at save.
                            # TestCompress.test_recompresses_raw_image_to_jpeg now guards
                            # this against the next internals change.
                            xobj._data = jpeg_bytes
                            if hasattr(xobj, "decoded_self"):
                                xobj.decoded_self = None  # drop the cached decode of the old pixels
                            xobj[NameObject("/Filter")] = NameObject("/DCTDecode")
                            xobj[NameObject("/Length")] = NumberObject(len(jpeg_bytes))
                            xobj.pop(NameObject("/DecodeParms"), None)
                        except Exception:
                            continue
        except Exception:
            pass
        _post_progress(status_id,
                       int(start_pct + (page_num + 1) / total_pages * (end_pct - start_pct)),
                       f"Optimising images on page {page_num + 1} of {total_pages}...")


# ── Reading limits ─────────────────────────────────────────────────────────
#
# pypdf stops reading a page after two million drawing instructions, to bound
# the work a hostile file can cause. Real documents pass that: a page holding
# a detailed map can carry several million. Ten times the default still bounds
# the work, to seconds per page, and reads them.
_PARSING_BUDGET = 20_000_000


def _with_reading_limits(fn):
    """Run one tool with the limits above. Set per call, not once at import:
    pypdf keeps its configuration per thread and per async task."""
    import functools

    @functools.wraps(fn)
    def run(*args, **kwargs):
        try:
            from pypdf import apply_configuration
        except ImportError:          # pypdf before 7.4 has no such limit
            return fn(*args, **kwargs)
        with apply_configuration(stream_parsing_work_maximum_count=_PARSING_BUDGET):
            return fn(*args, **kwargs)
    return run


# ── Keeping the rest of the document ───────────────────────────────────────

def _whole_document_writer(reader):
    """A writer holding everything in `reader`, not just its pages.

    Copying only the pages, which every tool here used to do, silently drops
    whatever hangs off the document itself: bookmarks, form fields, the title
    and author, page labels, the tags screen readers use, layers, and the
    named destinations internal links point at. A tool that stamps a page
    number has no business removing those.

    Falls back to pages only if the document's own structure can't be copied,
    which is better than failing: the pages are what the user came for.
    """
    try:
        return PdfWriter(clone_from=reader)
    except Exception:
        writer = PdfWriter()
        writer.append_pages_from_reader(reader)
        return writer


def _pages_writer(reader, indices):
    """A writer holding the chosen pages of `reader`, in the order given,
    with the bookmarks and form fields that belong to them."""
    indices = list(indices)
    if len(set(indices)) == len(indices):
        try:
            writer = PdfWriter()
            writer.append(reader, pages=indices)
            if len(writer.pages) == len(indices):
                return writer
        except Exception:
            pass
    writer = PdfWriter()
    for idx in indices:
        writer.add_page(reader.pages[idx])
    return writer


# ── Where things go on a page ──────────────────────────────────────────────

def _page_frame(page):
    """The page as a viewer shows it: (width, height, matrix).

    `matrix` takes a point measured from the bottom-left corner of the page
    as displayed, which is how the browser measures where the visitor clicked
    and where "bottom centre" is, to the page's own coordinates. The two
    differ when the page is rotated (/Rotate, about one real document in ten
    has such a page: landscape tables, scans), when the visible area is a
    crop box inside a larger media box, or when the media box does not start
    at 0,0. Ignoring that put page numbers halfway up the side of landscape
    pages and signatures off the edge.
    """
    def edges(box):
        xs = sorted((float(box.left), float(box.right)))
        ys = sorted((float(box.bottom), float(box.top)))
        return xs[0], ys[0], xs[1], ys[1]

    media = edges(page.mediabox)
    try:
        crop = edges(page.cropbox)
        x0, y0 = max(media[0], crop[0]), max(media[1], crop[1])
        x1, y1 = min(media[2], crop[2]), min(media[3], crop[3])
        if x1 - x0 <= 0 or y1 - y0 <= 0:
            x0, y0, x1, y1 = media
    except Exception:
        x0, y0, x1, y1 = media

    try:
        rotation = int(page.rotation) % 360
    except Exception:
        rotation = 0
    try:
        unit = float(page.get("/UserUnit", 1) or 1)
    except Exception:
        unit = 1.0
    if unit <= 0:
        unit = 1.0

    w, h = x1 - x0, y1 - y0
    if rotation == 90:
        width, height, m = h, w, (0, 1, -1, 0, x1, y0)
    elif rotation == 180:
        width, height, m = w, h, (-1, 0, 0, -1, x1, y1)
    elif rotation == 270:
        width, height, m = h, w, (0, -1, 1, 0, x0, y1)
    else:
        width, height, m = w, h, (1, 0, 0, 1, x0, y0)
    matrix = (m[0] / unit, m[1] / unit, m[2] / unit, m[3] / unit, m[4], m[5])
    return width * unit, height * unit, matrix


def _stamp_page(page, overlay_page, matrix):
    """Draw `overlay_page`, laid out for the page as displayed, on top of `page`."""
    from pypdf import Transformation
    page.merge_transformed_page(overlay_page, Transformation(matrix), over=True)


# ── Producer stamp (V8) ────────────────────────────────────────────────────

def _stamp_producer(writer):
    """Append NilPDF producer credit to output PDF metadata (except Anonymize)."""
    writer.add_metadata({'/Producer': 'NilPDF (nilpdf.com)'})


# ── Shared page-overlay helper (used by Edit, Sign, and Fill & Sign) ───────

def _draw_overlay(w, h, redacts=(), texts=(), signatures=()):
    """Draw redaction boxes, text notes, and/or signature images onto a blank
    page-sized reportlab canvas. Returns the resulting overlay page (from a
    fresh PdfReader) if anything was actually drawn, or None if every item
    was empty or failed to decode — callers should skip merging in that case
    rather than reading pages[0] of a reportlab canvas with zero pages, which
    is what save() produces when nothing was drawn on it.

    Each item is drawn independently and a malformed one (non-numeric
    coordinates, for example) is skipped rather than raised, the same way an
    undecodable signature image already was — one bad item from a large batch
    shouldn't take down the whole page.
    """
    import base64
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.lib.colors import black
    from reportlab.lib.utils import ImageReader

    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(w, h))
    drawn_any = False

    for edit in redacts:
        try:
            c.setFillColor(black)
            c.rect(float(edit.get("x", 0)), float(edit.get("y", 0)),
                   float(edit.get("width", 0)), float(edit.get("height", 0)),
                   stroke=0, fill=1)
            drawn_any = True
        except Exception:
            continue

    for edit in texts:
        try:
            size = float(edit.get("size") or 12)
            c.setFillColor(black)
            c.setFont("Helvetica", size)
            c.drawString(float(edit.get("x", 0)), float(edit.get("y", 0)), str(edit.get("text", "")))
            drawn_any = True
        except Exception:
            continue

    for sig in signatures:
        raw = str(sig.get("image", ""))
        if raw.startswith("data:") and "," in raw:
            raw = raw.split(",", 1)[1]
        try:
            img = ImageReader(io.BytesIO(base64.b64decode(raw)))
            c.drawImage(
                img,
                float(sig.get("x", 0)), float(sig.get("y", 0)),
                width=float(sig.get("width", 100)), height=float(sig.get("height", 40)),
                mask="auto", preserveAspectRatio=False,
            )
            drawn_any = True
        except Exception:
            continue

    if not drawn_any:
        return None
    c.save()
    buf.seek(0)
    return PdfReader(buf).pages[0]


def _clean_field_values(values):
    """Coerce a None field value to an empty string before handing it to
    pypdf, which otherwise stringifies it to the literal text "None" and
    bakes that into the field's appearance instead of leaving it blank.
    """
    return {k: ("" if v is None else v) for k, v in values.items()}


def _form_fields(writer):
    """What each form field is, by name: (type, the names of its "on" states,
    whether several options can be chosen). A field is listed under its full
    dotted name and under its own name."""
    found = {}

    def states_of(widget):
        normal = (widget.get("/AP") or {}).get("/N") if hasattr(widget, "get") else None
        try:
            return [str(k) for k in normal.get_object().keys() if str(k) != "/Off"]
        except Exception:
            return []

    def walk(ref, prefix, ftype, flags, depth):
        try:
            field = ref.get_object()
        except Exception:
            return
        if depth > 32 or not hasattr(field, "get"):
            return
        ftype = field.get("/FT", ftype)
        flags = field.get("/Ff", flags)
        name = field.get("/T")
        full = prefix if name is None else (f"{prefix}.{name}" if prefix else str(name))
        kids = field.get("/Kids") or []
        named_kids = [k for k in kids if hasattr(k.get_object(), "get") and "/T" in k.get_object()]
        if named_kids:
            for kid in named_kids:
                walk(kid, full, ftype, flags, depth + 1)
            return
        states = []
        for widget in ([field] if not kids else [k.get_object() for k in kids]):
            for state in states_of(widget):
                if state not in states:
                    states.append(state)
        try:
            flags = int(flags or 0)
        except Exception:
            flags = 0
        kind = (str(ftype), states, bool(flags & (1 << 21)), bool(flags & (1 << 16)))
        found[full] = kind
        if name is not None:
            found.setdefault(str(name), kind)

    form = writer._root_object.get("/AcroForm")
    try:
        for ref in (form.get_object().get("/Fields") or []):
            walk(ref, "", None, 0, 0)
    except Exception:
        pass
    return found


def _form_values(writer, values):
    """The values as pypdf needs them, from what a form on screen naturally
    sends.

    A tick box or radio button is set by naming one of its states, with the
    slash a PDF name has: "/Yes". A browser reads the same state back as
    "Yes", and that is what the page sent, so ticking a box did nothing and
    every box already ticked came back empty. A drop-down's value arrives as a
    list, which pypdf accepts for a list box and crashes on for a drop-down.
    """
    fields = _form_fields(writer)
    out = {}
    for name, value in _clean_field_values(values).items():
        kind = fields.get(name)
        if kind is None:
            out[name] = value
            continue
        ftype, states, multi, push_button = kind
        if ftype == "/Btn":
            if push_button or not states:
                continue                      # a button to press has no value to set
            if isinstance(value, bool):
                value = states[0] if value else "/Off"
            else:
                value = str(value).strip()
                if value in ("", "Off", "/Off"):
                    value = "/Off"
                elif not value.startswith("/"):
                    value = "/" + value
        elif isinstance(value, (list, tuple)):
            if ftype == "/Ch" and multi:
                value = [str(v) for v in value]
            else:
                value = str(value[0]) if value else ""
        out[name] = value
    return out


def _flatten_form_fields(writer):
    """Remove the interactive AcroForm and widget annotations after their
    filled appearances have already been baked in by
    update_page_form_field_values(flatten=True), leaving a non-interactive PDF.
    """
    from pypdf.generic import NameObject, ArrayObject

    for page in writer.pages:
        if "/Annots" in page:
            kept = [a for a in page["/Annots"] if a.get_object().get("/Subtype") != "/Widget"]
            if kept:
                page[NameObject("/Annots")] = ArrayObject(kept)
            else:
                del page["/Annots"]
    writer._root_object.pop("/AcroForm", None)


# ── Existing tools ─────────────────────────────────────────────────────────

def process_compress(js_buf, status_id="", password=""):
    buf = _ensure_py(js_buf)
    reader = _open_reader(buf, password)
    was_encrypted = reader.is_encrypted
    writer = _whole_document_writer(reader)

    import gc
    total = len(writer.pages)
    for i, page in enumerate(writer.pages):
        try:
            page.compress_content_streams()
        except Exception:
            pass
        _post_progress(status_id, int((i + 1) / total * 60), f"Compressing page {i + 1} of {total}...")
        if i % 20 == 19:
            gc.collect()

    _compress_images(writer, status_id=status_id, start_pct=62, end_pct=92)
    _post_progress(status_id, 93, "Removing duplicates...")
    try:
        # Store once what the file holds several copies of (the same font or
        # logo on every page), and drop what nothing refers to.
        writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
    except Exception:
        pass
    _post_progress(status_id, 95, "Writing output...")
    _stamp_producer(writer)

    out_stream = io.BytesIO()
    writer.write(out_stream)
    out = out_stream.getvalue()
    # Many real PDFs are already packed more tightly than pypdf can write
    # them, and came back larger. A compressor must never do that: hand the
    # original back untouched. The exception is an original that needs a
    # password to open, since the result is expected to open without one.
    if len(out) >= len(buf) and not (was_encrypted and _needs_password(buf)):
        return bytes(buf)
    return out


_ANONYMIZE_FIELD_LABELS = {
    "/Title": "Title", "/Author": "Author", "/Subject": "Subject",
    "/Keywords": "Keywords", "/Creator": "Creator", "/Producer": "Producer",
    "/CreationDate": "Creation date", "/ModDate": "Modification date",
}

# Annotation types whose /T entry is the name of the person who made them.
# (On a form field /T is the field's name, and on a movie or screen
# annotation its title, so those are left alone.)
_AUTHORED_ANNOTATIONS = frozenset((
    "/Text", "/FreeText", "/Line", "/Square", "/Circle", "/Polygon", "/PolyLine",
    "/Highlight", "/Underline", "/Squiggly", "/StrikeOut", "/Stamp", "/Caret",
    "/Ink", "/Popup", "/FileAttachment", "/Sound", "/Redact",
))


def _scrub_identity(writer):
    """Remove what says who worked on a document, with what, and when, from
    everywhere it is kept, not only the document's own properties.

    Measured on 266 real PDFs, clearing the properties alone left the names
    of the people who wrote comments in 7 files, XMP metadata attached to
    pages and images in 11, and the editing program's private data and
    timestamps in 6. Returns how many of each were removed.
    """
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

    removed = {"xmp": 0, "authors": 0, "app_data": 0, "timestamps": 0}

    def unlink(holder, key):
        # Removing the entry is not enough when it points at a separate
        # object: a writer saves every object it holds, linked or not, so the
        # "removed" metadata would still be in the file. Empty the object too.
        target = holder.raw_get(key)          # holder[key] would follow the reference
        del holder[key]
        if isinstance(target, IndirectObject):
            try:
                target = target.get_object()
                if hasattr(target, "_data"):
                    target._data = b""          # a stream's bytes, however they were encoded
                target.clear()
            except Exception:
                pass

    seen, stack = set(), [writer._root_object]
    while stack:
        obj = stack.pop()
        if isinstance(obj, IndirectObject):
            key = (obj.idnum, obj.generation)
            if key in seen:
                continue
            seen.add(key)
            try:
                obj = obj.get_object()
            except Exception:
                continue
        if isinstance(obj, DictionaryObject):
            if "/Metadata" in obj:
                unlink(obj, "/Metadata")
                removed["xmp"] += 1
            if "/PieceInfo" in obj:
                unlink(obj, "/PieceInfo")
                removed["app_data"] += 1
            if "/LastModified" in obj:
                unlink(obj, "/LastModified")
                removed["timestamps"] += 1
            if "/Rect" in obj and "/Subtype" in obj:          # an annotation
                if str(obj.get("/Subtype")) in _AUTHORED_ANNOTATIONS and "/T" in obj:
                    unlink(obj, "/T")
                    removed["authors"] += 1
                for stamp in ("/M", "/CreationDate"):
                    if stamp in obj:
                        unlink(obj, stamp)
                        removed["timestamps"] += 1
            stack.extend(value for key, value in obj.items() if key != "/Parent")
        elif isinstance(obj, ArrayObject):
            stack.extend(obj)
    return removed


def process_anonymize(js_buf, status_id="", password=""):
    import json
    _post_progress(status_id, 5, "Reading PDF...")
    reader = _open_reader(_ensure_py(js_buf), password)

    existing = dict(reader.metadata) if reader.metadata else {}
    removed_fields = [
        label for field, label in _ANONYMIZE_FIELD_LABELS.items()
        if str(existing.get(field, "") or "").strip()
    ]
    if any(str(value or "").strip() for field, value in existing.items() if field not in _ANONYMIZE_FIELD_LABELS):
        removed_fields.append("Custom document properties")

    _post_progress(status_id, 30, "Copying document...")
    writer = _whole_document_writer(reader)
    _post_progress(status_id, 70, "Clearing metadata...")
    # Replace the properties outright: adding to them would keep any custom
    # entries (a company name, the source file's path) the original carried.
    writer.metadata = {
        "/Author": "", "/Creator": "", "/Producer": "NilPDF (Private)",
        "/Subject": "", "/Title": "", "/Keywords": "",
        "/CreationDate": "D:19700101000000Z", "/ModDate": "D:19700101000000Z"
    }
    # The file identifier stays the same across every copy saved from one
    # original, which ties an anonymised copy back to it. pypdf has no public
    # way to drop it (generating a new one keeps the first half), so this
    # reaches into the writer; TestAnonymizeEverywhere fails if that stops working.
    writer._file_identifiers = None
    removed = _scrub_identity(writer)
    # Drop the emptied objects, and anything that only they referred to.
    # Best effort: what mattered was emptied above.
    try:
        writer.compress_identical_objects(remove_duplicates=False, remove_unreferenced=True)
    except Exception:
        pass
    for count, label in ((removed["xmp"], "Embedded XMP metadata"),
                         (removed["authors"], "Comment author names"),
                         (removed["app_data"], "Editing-program data"),
                         (removed["timestamps"], "Edit timestamps")):
        if count:
            removed_fields.append(label)

    _post_progress(status_id, 96, "Writing output...")
    out_stream = io.BytesIO()
    writer.write(out_stream)
    _post_progress(status_id, 99, "__STATS__:" + json.dumps({
        "removedCount": len(removed_fields),
        "removedFields": removed_fields,
    }))
    return out_stream.getvalue()


def process_merge(js_buffers, status_id="", password=""):
    buffers = _ensure_py(js_buffers)
    merger = PdfWriter()
    total = len(buffers)
    for i, buf in enumerate(buffers):
        reader = _open_reader(buf, password)
        merger.append(reader)
        _post_progress(status_id, int((i + 1) / total * 90), f"Merged file {i + 1} of {total}...")
    _stamp_producer(merger)
    out_stream = io.BytesIO()
    merger.write(out_stream)
    return out_stream.getvalue()


def process_split(js_buf, page_indices, status_id="", password=""):
    reader = _open_reader(_ensure_py(js_buf), password)
    indices = list(_ensure_py(page_indices))
    total_pages = len(reader.pages)

    out_of_range = [idx + 1 for idx in indices if not (0 <= idx < total_pages)]
    if out_of_range:
        raise ValueError(f"Page(s) {out_of_range} don't exist: this PDF has {total_pages} page(s).")

    writer = _pages_writer(reader, indices)
    _stamp_producer(writer)
    out_stream = io.BytesIO()
    writer.write(out_stream)
    return out_stream.getvalue()


def process_split_ranges(js_buf, ranges_list, status_id="", password=""):
    """Split PDF into multiple files — one per comma-separated range. Returns a ZIP."""
    reader = _open_reader(_ensure_py(js_buf), password)
    ranges = _ensure_py(ranges_list)
    total_pages = len(reader.pages)
    total_ranges = len(ranges)

    out_zip = io.BytesIO()
    with zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as zf:
        for i, indices in enumerate(ranges):
            indices = list(indices)
            out_of_range = [idx + 1 for idx in indices if not (0 <= idx < total_pages)]
            if out_of_range:
                raise ValueError(
                    f"Range {i + 1}: page(s) {out_of_range} don't exist, this PDF has {total_pages} page(s)."
                )
            part_writer = _pages_writer(reader, indices)
            _stamp_producer(part_writer)
            part_stream = io.BytesIO()
            part_writer.write(part_stream)
            zf.writestr(f"split_part_{i + 1}.pdf", part_stream.getvalue())
            _post_progress(status_id, int((i + 1) / total_ranges * 90), f"Split range {i + 1} of {total_ranges}...")

    return out_zip.getvalue()


def process_reorder(js_buf, new_order, status_id="", password=""):
    reader = _open_reader(_ensure_py(js_buf), password)
    total_pages = len(reader.pages)
    order = list(_ensure_py(new_order))

    if not order:
        raise ValueError("No page order was provided.")
    out_of_range = [idx + 1 for idx in order if not (0 <= idx < total_pages)]
    if out_of_range:
        raise ValueError(f"Page(s) {out_of_range} don't exist, this PDF has {total_pages} page(s).")

    writer = _pages_writer(reader, order)
    _stamp_producer(writer)
    out_stream = io.BytesIO()
    writer.write(out_stream)
    return out_stream.getvalue()


def process_bulk(action, file_names, js_buffers, status_id="", password=""):
    names = _ensure_py(file_names)
    buffers = _ensure_py(js_buffers)
    total = len(names)

    out_zip_stream = io.BytesIO()
    succeeded = 0
    failed = []
    used_names = {}
    def _unique(zip_name):
        # Two uploaded files can share a name (e.g. from different folders), which
        # would otherwise silently overwrite one output with the other in the zip.
        count = used_names.get(zip_name, 0)
        used_names[zip_name] = count + 1
        return zip_name if count == 0 else f"{zip_name.rsplit('.', 1)[0]}_{count}.{zip_name.rsplit('.', 1)[1]}"

    with zipfile.ZipFile(out_zip_stream, 'w', zipfile.ZIP_DEFLATED) as zf:
        for i, (name, buf) in enumerate(zip(names, buffers)):
            _post_progress(status_id, int(i / total * 90), f"Processing {name} ({i + 1}/{total})...")
            base_name = name.rsplit('.', 1)[0] if '.' in name else name
            try:
                if action == 'COMPRESS':
                    processed_bytes = process_compress(buf, status_id=status_id, password=password)
                    suffix = "_compressed.pdf"
                elif action == 'ANONYMIZE':
                    processed_bytes = process_anonymize(buf, status_id=status_id, password=password)
                    suffix = "_metadata_removed.pdf"
                else:
                    processed_bytes = buf
                    suffix = "_processed.pdf"
                zf.writestr(_unique(f"{base_name}{suffix}"), processed_bytes)
                succeeded += 1
            except Exception as exc:
                # One bad file (wrong password, corrupt PDF) shouldn't lose every
                # already-processed file in the batch — note the failure inside
                # the zip and keep going instead of letting the exception escape
                # and discard the whole in-progress archive.
                zf.writestr(_unique(f"{base_name}_FAILED.txt"), f"Could not process \"{name}\": {exc}")
                failed.append(name)

    if succeeded == 0:
        raise ValueError(
            "None of the selected files could be processed. "
            "If any are password-protected, check that the password entered is correct."
        )

    # So the page can say which ones, not only the notes inside the archive.
    import json
    _post_progress(status_id, 99, "__STATS__:" + json.dumps({"succeeded": succeeded, "failed": failed}))
    return out_zip_stream.getvalue()


# ── New tools (Part 3) ─────────────────────────────────────────────────────

def process_rotate(js_buf, degrees, page_indices, status_id="", password=""):
    """Rotate specific pages (or all pages if page_indices is empty)."""
    reader = _open_reader(_ensure_py(js_buf), password)
    total = len(reader.pages)
    indices_set = set(_ensure_py(page_indices))
    rotate_all = len(indices_set) == 0

    if not rotate_all:
        out_of_range = sorted(idx + 1 for idx in indices_set if not (0 <= idx < total))
        if out_of_range:
            raise ValueError(f"Page(s) {out_of_range} don't exist, this PDF has {total} page(s).")

    writer = _whole_document_writer(reader)
    for i, page in enumerate(writer.pages):
        if rotate_all or i in indices_set:
            page.rotate(int(degrees))
        _post_progress(status_id, int((i + 1) / total * 90), f"Rotating page {i + 1} of {total}...")

    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def process_remove_pages(js_buf, page_indices, status_id="", password=""):
    """Remove the specified pages; keep everything else."""
    reader = _open_reader(_ensure_py(js_buf), password)
    indices_to_remove = set(_ensure_py(page_indices))
    total = len(reader.pages)

    out_of_range = [idx + 1 for idx in indices_to_remove if not (0 <= idx < total)]
    if out_of_range:
        raise ValueError(f"Page(s) {out_of_range} don't exist: this PDF has {total} page(s).")

    kept = [i for i in range(total) if i not in indices_to_remove]
    if not kept:
        raise ValueError("Cannot remove all pages, at least one page must remain.")
    writer = _pages_writer(reader, kept)

    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def process_extract_text(js_buf, status_id="", password=""):
    """Extract all text content from the PDF. Returns UTF-8 encoded bytes."""
    reader = _open_reader(_ensure_py(js_buf), password)
    total = len(reader.pages)
    parts = []

    unreadable = 0
    for i, page in enumerate(reader.pages):
        _post_progress(status_id, int((i + 1) / total * 90), f"Extracting page {i + 1} of {total}...")
        try:
            text = page.extract_text() or ""
        except Exception:
            # Say so in the output: a missing page with no note reads as a
            # page that had no text.
            unreadable += 1
            parts.append(f"--- Page {i + 1} ---\n(This page could not be read.)")
            continue
        if text.strip():
            parts.append(f"--- Page {i + 1} ---\n{text.strip()}")

    if unreadable == total:
        raise ValueError("None of this PDF's pages could be read.")
    result = "\n\n".join(parts) if parts else "(No extractable text found in this PDF.)"
    return result.encode("utf-8")


def process_watermark(js_buf, text, opacity, status_id="", password=""):
    """Overlay a diagonal text watermark on every page."""
    try:
        from reportlab.pdfgen import canvas as rl_canvas
        from reportlab.lib.colors import Color
    except ImportError:
        raise ImportError("Watermark requires reportlab. Please reload the page.")

    reader = _open_reader(_ensure_py(js_buf), password)
    writer = _whole_document_writer(reader)
    total = len(writer.pages)

    for i in range(total):
        page = writer.pages[i]
        w, h, matrix = _page_frame(page)

        overlay_buf = io.BytesIO()
        c = rl_canvas.Canvas(overlay_buf, pagesize=(w, h))
        c.saveState()
        c.setFillColor(Color(0.45, 0.45, 0.45, alpha=float(opacity)))
        font_size = max(10.0, min(w, h) * 0.11)
        c.setFont("Helvetica-Bold", font_size)
        c.translate(w / 2, h / 2)
        c.rotate(45)
        c.drawCentredString(0, 0, str(text))
        c.restoreState()
        c.save()
        overlay_buf.seek(0)

        _stamp_page(page, PdfReader(overlay_buf).pages[0], matrix)
        _post_progress(status_id, int((i + 1) / total * 90), f"Watermarking page {i + 1} of {total}...")

    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def process_add_page_numbers(js_buf, position, start_num, status_id="", password=""):
    """Stamp a page number on every page."""
    try:
        from reportlab.pdfgen import canvas as rl_canvas
        from reportlab.lib.colors import black
    except ImportError:
        raise ImportError("Page numbers require reportlab. Please reload the page.")

    reader = _open_reader(_ensure_py(js_buf), password)
    writer = _whole_document_writer(reader)
    total = len(writer.pages)
    start = int(start_num) if start_num else 1
    pos = str(position) if position else "bottom-center"
    MARGIN = 28
    FONT_SIZE = 11

    for i in range(total):
        page = writer.pages[i]
        w, h, matrix = _page_frame(page)

        overlay_buf = io.BytesIO()
        c = rl_canvas.Canvas(overlay_buf, pagesize=(w, h))
        c.setFont("Helvetica", FONT_SIZE)
        c.setFillColor(black)

        label = str(start + i)
        y = MARGIN if "bottom" in pos else (h - MARGIN)

        if "center" in pos:
            c.drawCentredString(w / 2, y, label)
        elif "right" in pos:
            c.drawRightString(w - MARGIN, y, label)
        else:
            c.drawString(MARGIN, y, label)

        c.save()
        overlay_buf.seek(0)

        _stamp_page(page, PdfReader(overlay_buf).pages[0], matrix)
        _post_progress(status_id, int((i + 1) / total * 90), f"Numbering page {i + 1} of {total}...")

    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _add_footer(writer, credit_text="Processed with NilPDF.com"):
    """Overlay a small grey credit line at the bottom-centre of every page."""
    try:
        from reportlab.pdfgen import canvas as rl_canvas
        from reportlab.lib.colors import Color
    except ImportError:
        return
    for page in writer.pages:
        w, h, matrix = _page_frame(page)
        buf = io.BytesIO()
        c = rl_canvas.Canvas(buf, pagesize=(w, h))
        c.setFont("Helvetica", 8)
        c.setFillColor(Color(0.5, 0.5, 0.5, alpha=0.55))
        c.drawCentredString(w / 2, 10, str(credit_text))
        c.save()
        buf.seek(0)
        _stamp_page(page, PdfReader(buf).pages[0], matrix)


def process_add_footer(js_buf, status_id="", password=""):
    """Add a small 'Processed with NilPDF.com' credit line to every page."""
    buf = _ensure_py(js_buf)
    reader = _open_reader(buf, password)
    writer = _whole_document_writer(reader)
    _post_progress(status_id, 50, "Adding footer credit…")
    _add_footer(writer)
    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# ── Repair: rebuilding a damaged file from what is left of it ───────────────
#
# A PDF ends with a table saying where each object is. A cut-off download has
# lost that table, and often the list of pages too, while most of the pages
# themselves are still there. So: find the objects by looking for them, write a
# new table over them, and gather the pages directly if the list of them is
# gone. The objects' own bytes are left as they are, which also keeps this
# working for encrypted files.

_WS = rb'[\x00\t\n\x0c\r ]'
_OBJECT_HEADER = re.compile(rb'(?<![0-9])([0-9]{1,10})' + _WS + rb'+([0-9]{1,5})' + _WS + rb'+obj(?![A-Za-z0-9])')
_STREAM_OR_END = re.compile(rb'(?<=>>)' + _WS + rb'*stream(?:\r\n|\n|\r)|endobj')
_DIRECT_LENGTH = re.compile(rb'/Length' + _WS + rb'+([0-9]+)(?!' + _WS + rb'+[0-9]+' + _WS + rb'+R)')
_ANY_LENGTH = re.compile(rb'/Length' + _WS + rb'+[0-9]+(?:' + _WS + rb'+[0-9]+' + _WS + rb'+R)?')
_TRAILER = re.compile(rb'trailer' + _WS + rb'*(?=<<)')
_INDIRECT_LENGTH = re.compile(rb'/Length' + _WS + rb'+([0-9]{1,10})' + _WS + rb'+[0-9]{1,5}' + _WS + rb'+R')
_REFERENCE = re.compile(rb'(?<![0-9.])([0-9]{1,7})' + _WS + rb'+[0-9]{1,5}' + _WS + rb'+R(?![A-Za-z0-9])')
_HIGHEST_OBJECT = 8_388_607          # the limit the PDF specification sets


def _scan_objects(data):
    """Find every object in `data`, whatever its cross-reference table says.

    Returns a dict:
      objects:  number -> (offset, generation), a later copy replacing an
                earlier one, as incremental saves do
      streams:  numbers of object streams, which hold further objects
      trailers: (offset, dictionary bytes) of everything that may name the root
      cut:      the stream object the file stops in the middle of, or None
      end:      where the last whole object ends
      lengths:  length object number -> the length of the stream that names it
    """
    found = {'objects': {}, 'streams': [], 'trailers': [], 'cut': None, 'end': 0, 'lengths': {}}
    pos, marker = 0, None
    while True:
        header = _OBJECT_HEADER.search(data, pos)
        if not header:
            break
        number, generation = int(header.group(1)), int(header.group(2))
        pos = header.end()
        if not 0 < number <= _HIGHEST_OBJECT or generation > 65535:
            continue
        # Reused while it is still ahead: searching afresh from every header
        # would take quadratic time on a file of headers that never close.
        if marker is None or marker.start() < header.end():
            marker = _STREAM_OR_END.search(data, header.end())
        if not marker:
            break                                   # stops inside a dictionary
        swallowed = _OBJECT_HEADER.search(data, header.end(), marker.start())
        if swallowed:                               # this one never closed
            found['objects'][number] = (header.start(), generation)
            pos = swallowed.start()
            continue
        if marker.group(0) == b'endobj':
            pos = marker.end()
        else:
            head = data[header.end():marker.start()]
            body = marker.end()
            length = _DIRECT_LENGTH.search(head)
            if length and data[body + int(length.group(1)):body + int(length.group(1)) + 32].lstrip().startswith(b'endstream'):
                close = data.find(b'endstream', body + int(length.group(1)))
            else:
                close = data.find(b'endstream', body)
            if close < 0:
                found['cut'] = (number, generation, head, data[body:])
                break
            indirect = _INDIRECT_LENGTH.search(head)
            if indirect:
                actual = data[body:close]
                actual = actual[:-2] if actual.endswith(b'\r\n') else actual[:-1] if actual[-1:] in (b'\r', b'\n') else actual
                found['lengths'][int(indirect.group(1))] = len(actual)
            pos = close + len(b'endstream')
            tail = data.find(b'endobj', pos, pos + 64)
            if tail >= 0:
                pos = tail + len(b'endobj')
            if b'/ObjStm' in head:
                found['streams'].append(number)
            if b'/XRef' in head:
                found['trailers'].append((header.start(), head))
        found['objects'][number] = (header.start(), generation)
        found['end'] = pos

    for trailer in _TRAILER.finditer(data):
        found['trailers'].append((trailer.start(), data[trailer.end():trailer.end() + 4096]))
    found['trailers'].sort()
    return found


def _trailer_values(trailers):
    """/Root, /Info, /Encrypt and /ID as they would be written in a new trailer,
    taken from whatever trailers survived; a later one wins."""
    from pypdf.generic import IndirectObject, read_object
    values = {}
    context = PdfWriter()
    for _, raw in trailers:
        try:
            found = read_object(io.BytesIO(raw), context)
            for key in ('/Root', '/Info', '/Encrypt', '/ID'):
                if key not in found:
                    continue
                value = found.raw_get(key)
                if isinstance(value, IndirectObject):
                    values[key] = f'{value.idnum} {value.generation} R'.encode()
                elif key == '/ID':
                    parts = [getattr(part, 'original_bytes', None) for part in value]
                    if all(isinstance(part, bytes) for part in parts):
                        values[key] = b'[' + b' '.join(b'<' + part.hex().encode() + b'>' for part in parts) + b']'
                elif key == '/Encrypt':
                    out = io.BytesIO()
                    value.write_to_stream(out)
                    values[key] = out.getvalue()
        except Exception:
            continue
    return values


def _with_new_xref(base, entries, trailer, number):
    """`base` followed by a cross-reference stream for `entries`, which maps an
    object number to (1, offset, generation) or (2, object stream, position).
    The stream is object `number`, which nothing in the file may refer to: a
    reference to a lost object must stay unanswered, not find this."""
    entries = dict(entries)
    entries[0] = (0, 0, 65535)
    entries[number] = (1, len(base) + 1, 0)
    index, body, previous = [], bytearray(), None
    for n in sorted(entries):
        if previous is None or n != previous + 1:
            index += [n, 0]
        index[-1] += 1
        previous = n
        kind, first, second = entries[n]
        body += bytes([kind]) + first.to_bytes(4, 'big') + second.to_bytes(2, 'big')
    extra = b''.join(b' ' + key.encode() + b' ' + value for key, value in trailer.items())
    head = (f'\n{number} 0 obj\n<< /Type /XRef /Size {number + 1} /W [1 4 2] '
            f'/Index [{" ".join(map(str, index))}] /Length {len(body)}').encode()
    return b''.join((base, head, extra, b' >>\nstream\n', bytes(body), b'\nendstream\nendobj\n',
                     b'startxref\n', str(len(base) + 1).encode(), b'\n%%EOF\n'))


_OPERATOR_END = re.compile(rb'(?<![A-Za-z(/])(?:Tj|TJ|ET|Td|TD|Tm|T\*|Q|Do|re|f\*?|S|B\*?|n)(?=[\x00\t\n\x0c\r ])')


def _whole_instructions(head, data):
    """Trim page content that stops mid-instruction back to its last whole one,
    closing a text block left open. Anything that isn't page content (a font,
    an image, an object stream) is returned as it is."""
    if b'/Type' in head or b'/Subtype' in head or b'/Length1' in head:
        return data
    if not (b'BT' in data or re.search(rb' (?:re|cm|Do)[\x00\t\n\x0c\r ]', data)):
        return data
    ends = [match.end() for match in _OPERATOR_END.finditer(data)]
    if not ends:
        return data
    data = data[:ends[-1]]
    if data.rfind(b'BT') > data.rfind(b'ET'):
        data += b' ET'
    return data


def _open_rebuilt(data, password):
    """(reader, offsets, cut number) for a file rebuilt from its objects."""
    import zlib
    from pypdf.generic import IndirectObject

    start = data.find(b'%PDF-')
    data = data[start:] if 0 <= start <= 65536 else b'%PDF-1.7\n' + data
    found = _scan_objects(data)
    objects, cut = found['objects'], found['cut']
    if not objects and not cut:
        raise ValueError("No readable pages could be recovered.")
    trailer = _trailer_values(found['trailers'])
    base = data[:found['end']] + b'\n'
    entries = {n: (1, offset, generation) for n, (offset, generation) in objects.items()}
    position = {n: (offset, 0) for n, (offset, _) in objects.items()}
    highest = max([0, *entries, *(int(m.group(1)) for m in _REFERENCE.finditer(data))])

    # A stream whose length is kept in an object that was lost reads as empty.
    # The length is known from the stream itself, so supply the object.
    for number, length in found['lengths'].items():
        if 0 < number <= _HIGHEST_OBJECT and number not in entries:
            entries[number] = (1, len(base), 0)
            position[number] = (len(base), 0)
            base += b'%d 0 obj\n%d\nendobj\n' % (number, length)

    cut_number = None
    if cut and '/Encrypt' not in trailer:
        # Keep what there is of the stream the file stops in: usually a page's
        # text, most of which still decompresses.
        number, generation, head, body = cut
        try:
            if b'/FlateDecode' in head and b'/DCTDecode' not in head:
                body = zlib.compress(_whole_instructions(head, zlib.decompressobj().decompress(body, 50_000_000)))
            elif b'/Filter' not in head:
                body = _whole_instructions(head, body)
            head = _ANY_LENGTH.sub(b'', head)
            close = head.rindex(b'>>')
            head = head[:close] + b' /Length %d ' % len(body) + head[close:]
            entries[number] = (1, len(base), generation)
            position[number] = (len(base), 0)
            base += b'%d %d obj' % (number, generation) + head + b'stream\n' + body + b'\nendstream\nendobj\n'
            cut_number = number
            if b'/ObjStm' in head:
                found['streams'].append(number)
        except Exception:
            pass

    def open_now():
        spare = max([highest, *entries]) + 1
        reader = PdfReader(io.BytesIO(_with_new_xref(base, entries, trailer, spare)), strict=False)
        if reader.is_encrypted and reader.decrypt(password or "") == 0:
            raise ValueError("Incorrect password. Please enter the correct PDF password.")
        return reader

    if '/Encrypt' not in trailer:
        # The trailer is gone: look for the encryption dictionary itself.
        for number, (offset, generation) in objects.items():
            chunk = data[offset:offset + 2048].split(b'endobj')[0]
            if re.search(rb'/Filter' + _WS + rb'*/Standard', chunk) and b'/O' in chunk and b'/U' in chunk:
                trailer['/Encrypt'] = f'{number} {generation} R'.encode()

    reader = open_now()
    # Objects packed inside object streams have no header to find.
    for number in dict.fromkeys(found['streams']):
        try:
            offset, generation = position[number][0], entries[number][2]
            stream = reader.get_object(IndirectObject(number, generation, reader))
            payload = stream.get_data()
            highest = max([highest, *(int(m.group(1)) for m in _REFERENCE.finditer(payload))])
            numbers = payload[:int(stream['/First'])].split()[0::2][:int(stream['/N'])]
            if number == cut_number:
                numbers = numbers[:-1]              # the last one is likely cut short
            for index, member in enumerate(map(int, numbers)):
                if 0 < member <= _HIGHEST_OBJECT and (member not in position or position[member] < (offset, index)):
                    entries[member] = (2, number, index)
                    position[member] = (offset, index)
        except Exception:
            continue
    reader = open_now()

    if '/Root' not in trailer:
        for number in sorted(position, key=position.get, reverse=True):
            obj = _lookup(reader, number, entries)
            if obj is not None and obj.get('/Type') == '/Catalog':
                trailer['/Root'] = f'{number} {entries[number][2] if entries[number][0] == 1 else 0} R'.encode()
                reader = open_now()
                break
    return reader, entries, position, cut_number


def _lookup(reader, number, entries):
    """The dictionary numbered `number`, or None."""
    from pypdf.generic import DictionaryObject, IndirectObject
    try:
        kind, _, generation = entries[number]
        obj = reader.get_object(IndirectObject(number, generation if kind == 1 else 0, reader))
    except Exception:
        return None
    return obj if isinstance(obj, DictionaryObject) else None


# Links from a page to other pages or to things that don't show on it.
_NOT_DRAWN = ('/Parent', '/P', '/Dest', '/A', '/AA', '/B', '/StructParent', '/Metadata', '/PieceInfo')


def _lost(value, cut_number, seen, depth=0):
    """True if anything `value` refers to, at any depth, is gone or cut short."""
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NullObject
    if isinstance(value, IndirectObject):
        number = value.idnum
        if number == cut_number:
            return True
        if number in seen:
            return seen[number]
        seen[number] = False              # a loop back here is not a loss
        try:
            target = value.get_object()
            missing = target is None or isinstance(target, NullObject) or _lost(target, cut_number, seen, depth + 1)
        except Exception:
            missing = True
        seen[number] = missing
        return missing
    if depth > 40:
        return False
    if isinstance(value, DictionaryObject):
        return any([_lost(value.raw_get(k), cut_number, seen, depth + 1) for k in value if k not in _NOT_DRAWN])
    if isinstance(value, ArrayObject):
        return any([_lost(item, cut_number, seen, depth + 1) for item in value])
    return False


def _page_state(page, cut_number=None, seen=None):
    """(complete, has_content): is everything the page draws with still there?
    `seen` caches what has been checked, as pages share fonts and images."""
    from pypdf.generic import ArrayObject
    seen = {} if seen is None else seen
    complete, content = True, False
    try:
        if '/Contents' in page:
            parts = page['/Contents']
            for part in parts if isinstance(parts, ArrayObject) else [parts]:
                try:
                    stream = part.get_object()
                    decoded = stream.get_data()
                    content = bool(decoded.strip()) or content
                    # pypdf returns nothing, without complaint, for data it
                    # cannot unpack (encrypted, with the key lost). Even empty
                    # content packs to only a few bytes.
                    if not decoded and len(getattr(stream, '_data', b'')) > 16:
                        complete = False
                except Exception:
                    complete = False
        for key in ('/Contents', '/Resources', '/Annots'):
            if key in page and _lost(page.raw_get(key), cut_number, seen):
                complete = False
    except Exception:
        complete = False
    return complete, content


def _declared_page_count(reader):
    try:
        return int(reader.root_object['/Pages']['/Count'])
    except Exception:
        return 0


def _as_read(buf, password):
    """The repair pypdf manages by itself, or None."""
    try:
        reader = _open_reader(buf, password)
        pages = list(reader.pages)
    except ValueError as err:
        if 'Incorrect password' in str(err):
            raise
        return None
    except Exception:
        return None
    if not pages:
        return None
    seen = {}
    states = [_page_state(page, None, seen) for page in pages]
    return {'reader': reader, 'pages': pages, 'states': states, 'whole': True,
            'declared': _declared_page_count(reader), 'listed': _declared_page_count(reader) > 0}


def _salvaged(buf, password):
    """The repair made from the objects found in the file, or None."""
    from pypdf import PageObject
    from pypdf.generic import ArrayObject, IndirectObject, NameObject, NumberObject

    try:
        reader, entries, position, cut_number = _open_rebuilt(buf, password)
    except ValueError as err:
        if 'Incorrect password' in str(err):
            raise
        return None
    except Exception:
        return None

    page_objects, page_nodes = {}, {}
    for number in sorted(position, key=position.get):
        obj = _lookup(reader, number, entries)
        if obj is None:
            continue
        kind = obj.get('/Type')
        if kind == '/Page':
            page_objects[number] = obj
        elif kind == '/Pages':
            page_nodes[number] = obj

    def walk(node, seen, out):
        """Page numbers below `node`, in order; False if anything is missing."""
        whole = True
        try:
            kids = node['/Kids']
        except Exception:
            return False
        for kid in kids:
            number = getattr(kid, 'idnum', None)
            if number in seen:
                continue
            seen.add(number)
            if number in page_objects:
                out.append(number)
            elif number in page_nodes:
                whole = walk(page_nodes[number], seen, out) and whole
            else:
                whole = False
        return whole

    # Is the document's own list of pages complete? `listed` says whether the
    # top of it survived, which is what tells how many pages there were.
    order, intact, declared, listed = [], False, 0, False
    try:
        top = reader.root_object['/Pages']
        declared = int(top.get('/Count', 0))
        listed = declared > 0
        intact = walk(top, set(), order) and bool(order) and len(order) >= declared
    except Exception:
        pass

    if not intact:
        # Gather the pages from whichever parts of the list survived, and any
        # page no surviving part mentions; put them in the order they appear.
        seen, groups = set(), []
        children = {getattr(k, 'idnum', None) for n in page_nodes.values() for k in n.get('/Kids', [])}
        for number, node in page_nodes.items():
            if number in children:
                continue
            seen.add(number)
            run = []
            walk(node, seen, run)
            if run:
                groups.append(run)
        groups += [[number] for number in page_objects if number not in seen]
        groups.sort(key=lambda run: min(position[n] for n in run))
        order = [number for run in groups for number in run]
        declared = max([declared] + [int(n.get('/Count', 0) or 0) for n in page_nodes.values()])
    if not order:
        return None

    boxes = [tuple(page_objects[n]['/MediaBox']) for n in order if '/MediaBox' in page_objects[n]]
    usual = max(set(boxes), key=boxes.count) if boxes else (0, 0, 612, 792)
    pages = []
    for number in order:
        obj = page_objects[number]
        # Settings a page inherits from the list it sat in.
        for key in ('/Resources', '/MediaBox', '/CropBox', '/Rotate'):
            node, hops = obj, 0
            while key not in obj and hops < 32 and '/Parent' in node:
                hops += 1
                try:
                    node = node['/Parent']
                    if key in node:
                        obj[NameObject(key)] = node.raw_get(key)
                except Exception:
                    break
        if '/MediaBox' not in obj:
            obj[NameObject('/MediaBox')] = ArrayObject(NumberObject(int(v)) for v in usual)
        kind, _, generation = entries[number]
        page = PageObject(reader, IndirectObject(number, generation if kind == 1 else 0, reader))
        page.update(obj)
        pages.append(page)
    seen = {}
    states = [_page_state(page, cut_number, seen) for page in pages]
    return {'reader': reader, 'pages': pages, 'states': states, 'whole': intact,
            'declared': declared, 'listed': listed}


def _write_repaired(attempt):
    """(PDF bytes, states of the pages that went into it)."""
    def save(writer):
        _stamp_producer(writer)
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()

    if attempt['whole']:
        # The document holds together, so keep all of it: bookmarks, form
        # fields and title as well as the pages.
        try:
            writer = PdfWriter(clone_from=attempt['reader'])
            if len(writer.pages) == len(attempt['pages']):
                return save(writer), attempt['states']
        except Exception:
            pass
    writer = PdfWriter()
    states = []
    for page, state in zip(attempt['pages'], attempt['states']):
        try:
            writer.add_page(page)
            states.append(state)
        except Exception:
            pass
    return save(writer), states


def process_repair(js_buf, status_id="", password=""):
    """Attempt to recover pages from a corrupted or truncated PDF."""
    def rank(attempt):
        if attempt is None:
            return (-1, -1)
        return (sum(complete for complete, _ in attempt['states']), len(attempt['pages']))

    def finished(attempt):
        # A file that doesn't end where a PDF should has lost something, and
        # what pypdf reads from it may be an older, shorter list of pages.
        return (attempt is not None and all(complete for complete, _ in attempt['states'])
                and len(attempt['pages']) >= attempt['declared'] and not cut_off)

    _post_progress(status_id, 2, "Reading file data…")
    buf = bytes(_ensure_py(js_buf))
    cut_off = b'%%EOF' not in buf[-1024:]
    _post_progress(status_id, 10, "Reading the document structure…")
    attempt = _as_read(buf, password)
    declared = attempt['declared'] if attempt else 0
    if not finished(attempt):
        _post_progress(status_id, 35, "Searching the file for pages (may take a moment)…")
        rebuilt = _salvaged(buf, password)
        if rebuilt:
            declared = max(declared, rebuilt['declared'])
            if rank(rebuilt) > rank(attempt) or (attempt and rank(rebuilt) == rank(attempt) and rebuilt['listed'] > attempt['listed']):
                attempt = rebuilt
    if attempt is None:
        raise ValueError("No readable pages could be recovered.")

    _post_progress(status_id, 80, "Writing the repaired file…")
    result, states = _write_repaired(attempt)
    complete = sum(ok for ok, _ in states)
    if not states or (complete == 0 and not any(content for _, content in states)):
        raise ValueError("No readable pages could be recovered.")
    total = max(declared, len(states))
    import json
    _post_progress(status_id, 99, "__STATS__:" + json.dumps({
        "recovered": complete, "incomplete": len(states) - complete,
        "missing": total - len(states), "total": total,
        # Without the list of pages there is no knowing how many there were.
        "total_known": attempt['listed'], "cut_off": cut_off}))
    return result


def process_edit(js_buf, edits, status_id="", password=""):
    """Apply redaction boxes and free-form text annotations to specific pages.

    `edits` is a list of dicts, each shaped like one of:
      {"page": int, "type": "redact", "x": float, "y": float, "width": float, "height": float}
      {"page": int, "type": "text", "x": float, "y": float, "text": str, "size": float}
    Coordinates are points measured from the bottom-left corner of the page
    as it is displayed, so for a rotated or cropped page they are what the
    visitor saw, not the page's internal coordinates; _page_frame converts.
    The caller converts from canvas/screen pixels to points before sending.
    """
    try:
        import reportlab  # noqa: F401 — presence check only; _draw_overlay imports what it needs
    except ImportError:
        raise ImportError("Edit requires reportlab. Please reload the page.")

    reader = _open_reader(_ensure_py(js_buf), password)
    writer = _whole_document_writer(reader)
    total = len(writer.pages)

    edits_by_page = {}
    for edit in _ensure_py(edits) or []:
        edit = dict(edit)
        page_idx = int(edit.get("page", 0))
        edits_by_page.setdefault(page_idx, []).append(edit)

    for i in range(total):
        page_edits = edits_by_page.get(i)
        if page_edits:
            page = writer.pages[i]
            w, h, matrix = _page_frame(page)
            redacts = [e for e in page_edits if e.get("type") == "redact"]
            texts = [e for e in page_edits if e.get("type") == "text"]
            overlay_page = _draw_overlay(w, h, redacts=redacts, texts=texts)
            if overlay_page is not None:
                _stamp_page(page, overlay_page, matrix)

        _post_progress(status_id, int((i + 1) / total * 90), f"Editing page {i + 1} of {total}...")

    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def process_redact(js_buf, page_images, status_id="", password=""):
    """Securely rebuild the pages that were redacted, discarding everything the
    original page carried.

    `page_images` maps a page index (int, or a numeric string since it may
    arrive as JSON) to a base64-encoded PNG: that page rendered at high
    resolution in the browser with the redaction boxes and any notes already
    composited into the pixels. For each page with an entry, this function
    creates a brand new page containing only that image and nothing else. It
    never copies the original page's text, annotations, form fields, images,
    or any other content into the output, so nothing that was under a black
    box can be recovered by extracting text or inspecting the file. Pages
    without an entry are copied through unchanged.

    If an image fails to decode, this raises rather than silently keeping the
    original (unredacted) page. Falling back would defeat the purpose of a
    redaction tool: better to fail loudly than to ship a file the user
    believes is redacted when it is not.
    """
    import base64
    try:
        from reportlab.pdfgen import canvas as rl_canvas
        from reportlab.lib.utils import ImageReader
    except ImportError:
        raise ImportError("Redact requires reportlab. Please reload the page.")

    reader = _open_reader(_ensure_py(js_buf), password)
    writer = PdfWriter()
    total = len(reader.pages)

    images = {int(k): v for k, v in dict(_ensure_py(page_images) or {}).items()}

    for i in range(total):
        raw = images.get(i)
        if raw is not None:
            # The image is the page as the browser displayed it, so the new
            # page takes that shape. Using the media box squashed landscape
            # (rotated) pages into portrait and stretched cropped ones.
            w, h, _matrix = _page_frame(reader.pages[i])
            raw_str = str(raw)
            if raw_str.startswith("data:") and "," in raw_str:
                raw_str = raw_str.split(",", 1)[1]
            try:
                img = ImageReader(io.BytesIO(base64.b64decode(raw_str)))
                flat_buf = io.BytesIO()
                c = rl_canvas.Canvas(flat_buf, pagesize=(w, h))
                c.drawImage(img, 0, 0, width=w, height=h, preserveAspectRatio=False)
                c.save()
                flat_buf.seek(0)
                writer.add_page(PdfReader(flat_buf).pages[0])
            except Exception as e:
                raise ValueError(f"Could not rebuild redacted page {i + 1}: {e}")
        else:
            writer.add_page(reader.pages[i])
        _post_progress(status_id, int((i + 1) / total * 90), f"Rebuilding page {i + 1} of {total}...")

    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def process_sign(js_buf, signatures, status_id="", password=""):
    """Stamp one or more signature/initial images onto specific pages, flattened
    permanently into the page content (a visual mark, not a certificate-based
    digital signature).

    `signatures` is a list of dicts:
      {"page": int, "x": float, "y": float, "width": float, "height": float, "image": str}
    `image` is a base64-encoded PNG (with or without a "data:image/png;base64,"
    prefix); transparency is preserved. Coordinates are points measured from
    the bottom-left corner of the page as displayed (see process_edit). The
    caller converts from canvas/screen pixels before sending. A signature with
    unreadable image data is skipped rather than failing the whole document.
    """
    try:
        import reportlab  # noqa: F401 — presence check only; _draw_overlay imports what it needs
    except ImportError:
        raise ImportError("Sign requires reportlab. Please reload the page.")

    reader = _open_reader(_ensure_py(js_buf), password)
    writer = _whole_document_writer(reader)
    total = len(writer.pages)

    sigs_by_page = {}
    for sig in _ensure_py(signatures) or []:
        sig = dict(sig)
        page_idx = int(sig.get("page", 0))
        sigs_by_page.setdefault(page_idx, []).append(sig)

    for i in range(total):
        page_sigs = sigs_by_page.get(i)
        if page_sigs:
            page = writer.pages[i]
            w, h, matrix = _page_frame(page)
            overlay_page = _draw_overlay(w, h, signatures=page_sigs)
            if overlay_page is not None:
                _stamp_page(page, overlay_page, matrix)

        _post_progress(status_id, int((i + 1) / total * 90), f"Signing page {i + 1} of {total}...")

    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def process_fill_form(js_buf, field_values, flatten=False, status_id="", password=""):
    """Fill AcroForm field values and optionally flatten to a non-interactive PDF.

    `field_values` maps field name (/T) to the value to set: a plain string for
    text/choice fields, or the "on" export value (e.g. "/Yes") for checkboxes
    and radio buttons. When `flatten` is True the filled appearance is baked
    into each page's content stream and the interactive widgets/AcroForm are
    removed entirely, so the result is no longer editable as a form.
    """
    reader = _open_reader(_ensure_py(js_buf), password)
    writer = _whole_document_writer(reader)

    if "/AcroForm" not in writer._root_object:
        raise ValueError("This PDF has no fillable form fields.")

    _post_progress(status_id, 20, "Filling form fields...")
    values = _form_values(writer, dict(_ensure_py(field_values) or {}))
    try:
        writer.update_page_form_field_values(None, values, auto_regenerate=not flatten, flatten=bool(flatten))
    except Exception as exc:
        raise ValueError(f"Could not fill form fields: {exc}")

    if flatten:
        _post_progress(status_id, 70, "Flattening form...")
        _flatten_form_fields(writer)

    _post_progress(status_id, 95, "Writing output...")
    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def process_protect(js_buf, new_password, status_id="", password=""):
    """Encrypt a PDF with AES-256, or replace an existing password with a new one.

    `password` (if the source PDF is already encrypted) is used only to open
    it; `new_password` becomes both the user and owner password on the output,
    so anyone who can open the result can also do anything with it — NilPDF
    isn't in the business of enforcing print/copy restrictions.
    """
    new_password = str(new_password or "")
    if not new_password:
        raise ValueError("Enter a password to protect this PDF.")

    reader = _open_reader(_ensure_py(js_buf), password)
    _post_progress(status_id, 20, "Reading PDF...")
    writer = _whole_document_writer(reader)

    _stamp_producer(writer)
    _post_progress(status_id, 60, "Encrypting with AES-256...")
    writer.encrypt(user_password=new_password, owner_password=new_password, algorithm="AES-256")

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def process_unlock(js_buf, status_id="", password=""):
    """Permanently remove password encryption from a PDF, producing a
    genuinely unencrypted file — not a file that merely opens without a
    prompt for this one session.

    This only works with the correct password already in hand: NilPDF has
    no way to discover, crack, or otherwise bypass a password it wasn't
    given. Standard PDF encryption (RC4, AES-128, AES-256, including
    NilPDF's own Protect output) uses two passwords under the hood, a user
    password that just opens the file, and an owner password that also
    lifts permission restrictions like printing or copying. Supplying only
    the user password proves you can view the file, not that you're allowed
    to strip its restrictions, so if the two differ, the owner password is
    required before this will remove anything.
    """
    from pypdf import PasswordType

    reader = _open_pdf(_ensure_py(js_buf))

    if not reader.is_encrypted:
        raise ValueError("This PDF isn't password protected, there's nothing to unlock.")

    _post_progress(status_id, 15, "Checking password...")
    result = reader.decrypt(password or "")
    if result == PasswordType.NOT_DECRYPTED:
        raise ValueError("Incorrect password. Please enter the correct PDF password.")
    if result == PasswordType.USER_PASSWORD:
        raise ValueError(
            "That password only opens this PDF for viewing. It has a separate owner "
            "password restricting permissions like printing or copying, enter that "
            "owner password to remove the restrictions."
        )

    _post_progress(status_id, 40, "Removing encryption...")
    writer = _whole_document_writer(reader)

    total = max(len(writer.pages), 1)
    _post_progress(status_id, 80, f"Rebuilding {total} page(s)...")

    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def process_fill_and_sign(js_buf, field_values, edits, signatures, flatten=False, status_id="", password=""):
    """Combine form-filling, free text notes, and signature images in one pass.

    `field_values` maps AcroForm field name to value, same as process_fill_form
    — pass an empty dict if the PDF has no fields to fill, in which case the
    form-filling step (and its "no fillable fields" check) is skipped entirely
    rather than treated as an error, since this tool also serves flat PDFs with
    no form fields at all. `edits` is a list of
    {"page","type":"text","x","y","text","size"} dicts, the same shape
    process_edit takes. `signatures` is a list of
    {"page","x","y","width","height","image"} dicts, the same shape
    process_sign takes. `flatten` bakes filled field values into the page and
    removes the interactive AcroForm, same as process_fill_form; it only
    applies when `field_values` is non-empty. Text notes and signatures are
    always flattened into the page content — there's no non-flattened mode
    for those, matching process_edit and process_sign.
    """
    try:
        import reportlab  # noqa: F401 — presence check only; _draw_overlay imports what it needs
    except ImportError:
        raise ImportError("Fill & Sign requires reportlab. Please reload the page.")

    reader = _open_reader(_ensure_py(js_buf), password)
    writer = _whole_document_writer(reader)

    values = dict(_ensure_py(field_values) or {})
    if values:
        if "/AcroForm" not in writer._root_object:
            raise ValueError("This PDF has no fillable form fields.")
        values = _form_values(writer, values)
        _post_progress(status_id, 15, "Filling form fields...")
        try:
            writer.update_page_form_field_values(None, values, auto_regenerate=not flatten, flatten=bool(flatten))
        except Exception as exc:
            raise ValueError(f"Could not fill form fields: {exc}")

        if flatten:
            _flatten_form_fields(writer)

    edits_by_page = {}
    for edit in _ensure_py(edits) or []:
        edit = dict(edit)
        edits_by_page.setdefault(int(edit.get("page", 0)), []).append(edit)

    sigs_by_page = {}
    for sig in _ensure_py(signatures) or []:
        sig = dict(sig)
        sigs_by_page.setdefault(int(sig.get("page", 0)), []).append(sig)

    total = len(writer.pages)
    for i in range(total):
        page_edits = edits_by_page.get(i) or []
        page_texts = [e for e in page_edits if e.get("type") == "text"]
        page_sigs = sigs_by_page.get(i) or []
        if page_texts or page_sigs:
            page = writer.pages[i]
            w, h, matrix = _page_frame(page)
            overlay_page = _draw_overlay(w, h, texts=page_texts, signatures=page_sigs)
            if overlay_page is not None:
                _stamp_page(page, overlay_page, matrix)

        _post_progress(status_id, int((i + 1) / total * 90), f"Applying page {i + 1} of {total}...")

    _stamp_producer(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# ── Redaction checker ──────────────────────────────────────────────────────
#
# Answers "is this PDF really redacted?" without needing the original. The
# common failure is text that is still in the file but can't be seen on the
# page: copy, search and extraction all still find it. It looks for four ways
# text can survive:
#
#   covered_text          text painted first, then an opaque shape or image
#                         painted over it (black box, white-out, image patch)
#   same_colour_text      text painted on top of a box in the box's own colour:
#                         black on black is what "highlighting in black" in a
#                         word processor produces
#   unapplied_redaction   a /Redact annotation marked but never applied, or a
#                         filled annotation box sitting over live text
#   earlier_revision      text present in an earlier saved version of the file
#                         (incremental updates) but not in the final one
#
# The page is read as a stack of layers in paint order. A shape hides text
# drawn before it; text drawn after a shape sits on top and shows, unless it
# is the shape's colour. Getting any of the following wrong either misses
# redactions or cries wolf on ordinary documents, and each was a real defect
# found by running the checker on real files (tests/test_engine.py has a case
# for each; scripts/evaluate_checker.py measures the whole thing):
#
#   what covers     an upright rectangle, a thick straight line, or an image
#                   of one flat colour. Curves and outlines are mostly empty
#                   space. A picture over text is how a scan with OCR is
#                   built, so it gets a note, not a finding.
#   clipping        a shape only paints inside the current clip. A web page
#                   printed to PDF is one page-sized rectangle clipped to the
#                   printable area. Word shades a table cell with a rectangle
#                   clipped to a frame around the text.
#   fill rules      a rectangle inside another in one path is a border, not
#                   a filled box.
#   form XObjects   a reusable fragment has its own coordinates, resources and
#                   clip, placed on the page by the matrix in force where it
#                   is drawn. Flattened annotations arrive this way.
#   transparency    translucent fills, blend modes, soft masks, masked images,
#                   hatching patterns and text used as a stencil let what is
#                   underneath show through.
#   positions       each character is placed from where its text operator
#                   starts, using the font's widths and the kerning in the
#                   operator, so a box over one word reports that word.
#   repeats         words drawn again on top of whatever covers them (a
#                   shadow, a chart label set twice) aren't hidden.
#   labels          "Redacted", "Privileged", XXXXX or a date stamped in
#                   every box is the redaction tool's own marking.
#
# When in doubt a layer is treated as not hiding anything. A missed finding
# here is bad, but a checker that flags ordinary documents gets switched off.

_FILL_OPS = {b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"}
_STROKE_OPS = {b"S", b"s", b"B", b"B*", b"b", b"b*"}
_PAINT_OPS = _FILL_OPS | _STROKE_OPS | {b"n"}
_SHOW_OPS = {b"Tj", b"TJ", b"'", b'"'}
_IDENTITY = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
_NOTHING = (0.0, 0.0, 0.0, 0.0)   # a clip region with nothing left in it
_CHAR_WIDTH_EM = 0.5              # glyph advance when a font's own widths can't be read
_SAME_COLOUR = 0.1                # largest difference in any channel for two colours to look alike
_MIN_COVER = 2.0                  # points; anything thinner is a rule or an underline, not a box
_MARKER_WIDTH = 5.0               # points; a straight line at least this thick is a marker stroke, not a rule
_PATCH_BYTES = 4 << 20            # largest image whose pixels are read to see whether it is one flat colour
_ENCODED_IMAGES = {"/DCTDecode", "/JPXDecode", "/CCITTFaxDecode", "/JBIG2Decode"}
_UNDECODED = re.compile(r"(?:/[A-Za-z0-9._]+\s*){3,}")
_PLAIN_SPACES = {"/DeviceGray", "/DeviceRGB", "/DeviceCMYK", "/CalGray", "/CalRGB", "/ICCBased"}
_DARKENING_BLENDS = {"/Multiply", "/Darken", "/ColorBurn"}
_STAMP_REPEATS = 3                # the same date under this many boxes is a tool's stamp, not content
# What redaction tools write inside their own boxes. Finding it there means the
# redaction worked. The list follows Free Law Project's x-ray, which arrived
# at it from court filings.
_LABEL_WORDS = re.compile(r"redacted\s+and\s+publicly\s+filed|name\s+redacted|redact(?:ed|ion)?|confidential|"
                          r"privileged?|sealed|(?:filed\s+)?under\s+seal|withheld", re.IGNORECASE)
_DATE = re.compile(r"[0-3]?\d[/\-.][0-3]?\d[/\-.]\d{2,4}")


def _matmul(m1, m2):
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return [a1 * a2 + b1 * c2, a1 * b2 + b1 * d2, c1 * a2 + d1 * c2,
            c1 * b2 + d1 * d2, e1 * a2 + f1 * c2 + e2, e1 * b2 + f1 * d2 + f2]


def _apply(m, x, y):
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


def _bbox(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return (min(xs), min(ys), max(xs), max(ys))


def _inside(box, x, y):
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def _clip_to(box, clip):
    """`box` cut down to the clip region, or None if nothing of it is left.
    A clip of None means nothing has been clipped."""
    if clip is None:
        return box
    out = (max(box[0], clip[0]), max(box[1], clip[1]), min(box[2], clip[2]), min(box[3], clip[3]))
    return out if out[0] < out[2] and out[1] < out[3] else None


def _in_path(subpaths, even_odd, x, y):
    """Whether a point is inside a path, by the rule the path was used with."""
    crossings = winding = 0
    for pts in subpaths:
        for k in range(len(pts)):
            x1, y1 = pts[k]
            x2, y2 = pts[(k + 1) % len(pts)]
            if (y1 <= y) != (y2 <= y) and x1 + (y - y1) * (x2 - x1) / (y2 - y1) > x:
                crossings += 1
                winding += 1 if y2 > y1 else -1
    return crossings % 2 == 1 if even_odd else winding != 0


def _covers(layer, x, y):
    """Whether a layer paints the point: inside its box, and inside every
    clip path that wasn't a plain rectangle (those are already in the box)."""
    box = layer[1]
    return (box[0] <= x <= box[2] and box[1] <= y <= box[3]
            and all(_in_path(subpaths, even_odd, x, y) for even_odd, subpaths in layer[5]))


def _rectangle(points, curved):
    """The box a subpath fills, if it is an upright rectangle; None otherwise.
    Only rectangles count as covers: the bounding box of a circle, an arrow or
    a letter drawn as an outline is mostly empty space."""
    if curved:
        return None
    corners = []
    for p in points:
        if not corners or abs(p[0] - corners[-1][0]) > 0.01 or abs(p[1] - corners[-1][1]) > 0.01:
            corners.append(p)
    if len(corners) > 1 and abs(corners[0][0] - corners[-1][0]) <= 0.01 and abs(corners[0][1] - corners[-1][1]) <= 0.01:
        corners.pop()
    if len(corners) != 4:
        return None
    box = _bbox(corners)
    seen = set()
    for x, y in corners:
        left, right = abs(x - box[0]) <= 0.5, abs(x - box[2]) <= 0.5
        bottom, top = abs(y - box[1]) <= 0.5, abs(y - box[3]) <= 0.5
        if not (left or right) or not (bottom or top):
            return None
        seen.add((left, bottom))
    return box if len(seen) == 4 else None


def _color_name(rgb):
    if rgb is None:
        return "unknown"
    lum = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
    return "black" if lum < 0.2 else "white" if lum > 0.9 else "coloured"


def _to_rgb(args):
    vals = [float(a) for a in args if hasattr(a, "__float__")]
    if len(vals) == 1:
        return (vals[0],) * 3
    if len(vals) == 3:
        return tuple(vals)
    if len(vals) == 4:
        c, m, y, k = vals
        return ((1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k))
    return None


def _same_colour(a, b):
    return a is not None and b is not None and max(abs(x - y) for x, y in zip(a, b)) <= _SAME_COLOUR


def _resource_maps(holder, fallback=None):
    """The lookup tables drawing operators refer to by name, from a page or a
    form XObject. A form without resources of its own uses its parent's."""
    out = {"/ExtGState": {}, "/XObject": {}, "/ColorSpace": {}}
    try:
        res = holder.get("/Resources")
        if res is None:
            return fallback or out
        res = res.get_object()
        for key in out:
            val = res.get(key)
            if val is not None:
                out[key] = val.get_object()
    except Exception:
        pass
    return out


def _colour_space(name, spaces):
    """What numbers in a colour space mean, as far as hiding text goes:

        "plain"     grey, RGB or CMYK values: the colour is known
        "pattern"   a tiling or shading pattern, such as hatching. It may
                    leave most of the area unpainted, so it covers nothing.
        "other"     a spot colour or a palette index: solid paint, but how
                    light or dark it is can't be told from the number
    """
    try:
        name = str(name)
        if name not in _PLAIN_SPACES and name != "/Pattern":
            space = spaces.get(name)
            space = space.get_object() if space is not None else None
            name = str(space[0]) if isinstance(space, list) and space else str(space)
        return "plain" if name in _PLAIN_SPACES else "pattern" if name == "/Pattern" else "other"
    except Exception:
        return "other"


def _flat_colour(image, cache):
    """What an image looks like, for deciding whether it hides text:

        ("flat", rgb or None)   every pixel is the same colour: a patch, such
                                as a black rectangle pasted over a name
        ("picture", None)       anything else, or pixels that can't be read
                                here (JPEG and fax encodings need a decoder)

    Text behind a picture is nearly always the picture's own text: the
    words of a scan, or of a logo. Text behind a flat patch has been hidden."""
    ref = getattr(image, "indirect_reference", None)
    key = (ref.idnum, ref.generation) if ref is not None else id(image)
    if key in cache:
        return cache[key]
    found = ("picture", None)
    try:
        filters = image.get("/Filter", [])
        filters = {str(f) for f in (filters if isinstance(filters, list) else [filters])}
        width, height = int(image["/Width"]), int(image["/Height"])
        bits = int(image.get("/BitsPerComponent", 8))
        if not filters & _ENCODED_IMAGES and bits == 8 and 0 < width * height <= _PATCH_BYTES:
            data = image.get_data()
            channels = len(data) // (width * height)
            pixel = data[:channels]
            if channels in (1, 3, 4) and data[:width * height * channels] == pixel * (width * height):
                space = image.get("/ColorSpace")
                space = space.get_object() if hasattr(space, "get_object") else space
                name = str(space[0] if isinstance(space, list) and space else space)
                # An index into a palette is one byte too, but not a grey level.
                known = name in _PLAIN_SPACES and "/Decode" not in image
                found = ("flat", _to_rgb([b / 255.0 for b in pixel]) if known else None)
    except Exception:
        found = ("picture", None)
    cache[key] = found
    return found


def _char_widths(font_dict, cache):
    """(widths by character in thousandths of the font size, width of a space)
    for a font, or None when they can't be read and an average has to do."""
    if font_dict is None:
        return None
    ref = getattr(font_dict, "indirect_reference", None)
    key = (ref.idnum, ref.generation) if ref is not None else id(font_dict)
    if key not in cache:
        found = None
        try:
            # Not part of pypdf's public interface, but the same in pypdf 6 and
            # 7. If it moves, the average is used and the tests on character
            # positions say so.
            from pypdf.generic._font import Font
            font = Font.from_font_resource(font_dict)
            widths = getattr(font, "character_widths", None)
            if widths:
                found = (widths, float(getattr(font, "space_width", 0) or 250.0))
        except Exception:
            found = None
        cache[key] = found
    return cache[key]


def _page_paint_events(page):
    """Walk a page's content in paint order and return (texts, layers, the
    page's text as pypdf extracts it).

    texts:  [(order, text, [(x, y) at the middle of each character], colour, invisible, height)]
    layers: [(order, box, kind, colour, solid, clips)] for every fill, image
            and shading. `solid` means the layer is an opaque rectangle, or
            an image of one flat colour, that hides what is under it. The
            others are recorded because they change what is behind later
            text, which matters when deciding whether that text is the
            colour of its background. An opaque image that isn't one flat
            colour has the kind "picture".
            `clips` are the clip paths in force that weren't rectangles; use
            _covers() to ask whether a layer paints a point.
    """
    texts, layers = [], []
    order = [0]
    state = {"fill": (0.0, 0.0, 0.0), "space": "plain", "alpha": 1.0, "blend": "/Normal", "masked": False,
             "stroke": (0.0, 0.0, 0.0), "stroke_space": "plain", "stroke_alpha": 1.0, "width": 1.0,
             "clip": None, "clips": (), "lettering": False, "mode": 0, "tc": 0.0, "tw": 0.0, "tz": 1.0}
    stack = []
    path = []                  # subpaths: [points on the page, has a curve]
    clip_pending = [None]      # the clip operator waiting for its path to be finished
    shows = []                 # state at each text-showing operator not yet handed to on_text
    env = {"base": _IDENTITY, "res": _resource_maps(page), "floor": 0}
    frames = []                # what to restore when a form XObject ends
    entered = []               # per Do operator: did it start a form?
    width_cache, image_cache = {}, {}

    def opaque(stroke=False):
        colour, space, alpha = (("stroke", "stroke_space", "stroke_alpha") if stroke else ("fill", "space", "alpha"))
        # Text modes 4 to 7 turn the letters themselves into the clip. What is
        # painted next only fills their shapes, which is how lettering is
        # filled with an image or a gradient. It covers nothing.
        if state[alpha] < 0.99 or state["masked"] or state["lettering"] or state[space] == "pattern":
            return False
        if state["blend"] in ("/Normal", "/Compatible"):
            return True
        # Multiplying by black still gives black: a black "highlighter" hides text.
        return state["blend"] in _DARKENING_BLENDS and _color_name(state[colour]) == "black"

    def on_page(cm, x, y):
        return _apply(_matmul(cm, env["base"]), x, y)

    def before(op, args, cm, tm):
        order[0] += 1
        if op == b"q":
            stack.append(dict(state))
        elif op == b"Q":
            if len(stack) > env["floor"]:
                state.update(stack.pop())
        elif op in (b"g", b"rg", b"k"):
            state["fill"], state["space"] = _to_rgb(args), "plain"
        elif op == b"cs" and args:
            state["space"] = _colour_space(args[0], env["res"]["/ColorSpace"])
            state["fill"] = (0.0, 0.0, 0.0) if state["space"] == "plain" else None
        elif op in (b"sc", b"scn"):
            state["fill"] = _to_rgb(args) if state["space"] == "plain" else None
        elif op in (b"G", b"RG", b"K"):
            state["stroke"], state["stroke_space"] = _to_rgb(args), "plain"
        elif op == b"CS" and args:
            state["stroke_space"] = _colour_space(args[0], env["res"]["/ColorSpace"])
            state["stroke"] = (0.0, 0.0, 0.0) if state["stroke_space"] == "plain" else None
        elif op in (b"SC", b"SCN"):
            state["stroke"] = _to_rgb(args) if state["stroke_space"] == "plain" else None
        elif op == b"w" and args:
            # Line width is in the units of the matrix in force when the line is stroked.
            state["width"] = float(args[0])
        elif op == b"gs" and args:
            try:
                g = env["res"]["/ExtGState"][args[0]].get_object()
                if "/ca" in g:
                    state["alpha"] = float(g["/ca"])
                if "/CA" in g:
                    state["stroke_alpha"] = float(g["/CA"])
                if "/LW" in g:
                    state["width"] = float(g["/LW"])
                if "/BM" in g:
                    bm = g["/BM"]
                    state["blend"] = str(bm[0] if isinstance(bm, list) and bm else bm)
                if "/SMask" in g:
                    state["masked"] = str(g["/SMask"]) != "/None"
            except Exception:
                pass
        elif op == b"Tr" and args:
            state["mode"] = int(float(args[0]))
        elif op == b"Tc" and args:
            state["tc"] = float(args[0])
        elif op == b"Tw" and args:
            state["tw"] = float(args[0])
        elif op == b"Tz" and args:
            state["tz"] = float(args[0]) / 100.0
        elif op == b'"' and len(args) == 3:
            state["tw"], state["tc"] = float(args[0]), float(args[1])
        elif op == b"re" and len(args) == 4:
            x, y, w, h = (float(a) for a in args)
            path.append([[on_page(cm, x, y), on_page(cm, x + w, y), on_page(cm, x + w, y + h), on_page(cm, x, y + h)],
                         False])
        elif op == b"m" and len(args) == 2:
            path.append([[on_page(cm, float(args[0]), float(args[1]))], False])
        elif op == b"l" and len(args) == 2 and path:
            path[-1][0].append(on_page(cm, float(args[0]), float(args[1])))
        elif op in (b"c", b"v", b"y") and path:
            path[-1][1] = True
            nums = [float(a) for a in args]
            path[-1][0].extend(on_page(cm, nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2))
        elif op in (b"W", b"W*"):
            clip_pending[0] = op
        elif op in _PAINT_OPS:
            subpaths = [(pts, curved, _bbox(pts)) for pts, curved in path if pts]
            if op in _FILL_OPS and subpaths:
                rects = [_rectangle(pts, curved) for pts, curved, _box in subpaths]
                if len(subpaths) == 1:
                    shown, outline = _clip_to(subpaths[0][2], state["clip"]), ()
                else:
                    # Several outlines in one path fill by the winding rule: a
                    # rectangle inside another is usually a hole, which is how
                    # a border is drawn. The path itself says which points it
                    # paints, so it is kept alongside the clips.
                    everything = [p for pts, _curved, _box in subpaths for p in pts]
                    shown = _clip_to(_bbox(everything), state["clip"])
                    outline = ((op in (b"f*", b"B*", b"b*"), [pts for pts, _c, _b in subpaths]),)
                if shown is not None:
                    plain = all(r is not None for r in rects)
                    solid = (plain and opaque()
                             and shown[2] - shown[0] >= _MIN_COVER and shown[3] - shown[1] >= _MIN_COVER)
                    layers.append((order[0], shown, "shape", state["fill"] if plain else None, solid,
                                   state["clips"] + outline))
            if op in _STROKE_OPS and subpaths:
                # A thick straight line drawn with a line or marker tool
                # covers text as surely as a box does.
                m = _matmul(cm, env["base"])
                scale = (abs(m[0] * m[3] - m[1] * m[2]) ** 0.5) or 1.0
                half = state["width"] * scale / 2
                if 2 * half >= _MARKER_WIDTH and opaque(stroke=True):
                    for pts, curved, _box in subpaths:
                        if curved or len(pts) != 2:
                            continue
                        (x1, y1), (x2, y2) = pts
                        if abs(y1 - y2) <= 0.5:
                            box = (min(x1, x2), y1 - half, max(x1, x2), y1 + half)
                        elif abs(x1 - x2) <= 0.5:
                            box = (x1 - half, min(y1, y2), x1 + half, max(y1, y2))
                        else:
                            continue
                        shown = _clip_to(box, state["clip"])
                        if shown is not None:
                            layers.append((order[0], shown, "shape", state["stroke"], True, state["clips"]))
            if clip_pending[0]:
                everything = [p for pts, _curved, _box in subpaths for p in pts]
                state["clip"] = (_clip_to(_bbox(everything), state["clip"]) if everything else None) or _NOTHING
                # A rectangle is fully described by the box above. Anything
                # else keeps its outline: Word shades a table cell's padding
                # with a rectangle clipped to a frame around the text, and
                # only the outline shows that the paint never reaches it.
                if not (len(subpaths) == 1 and _rectangle(subpaths[0][0], subpaths[0][1]) is not None):
                    state["clips"] = (state["clips"] + ((clip_pending[0] == b"W*", [pts for pts, _c, _b in subpaths]),))[-8:]
            clip_pending[0] = None
            path.clear()
        elif op == b"sh":
            # A gradient fills the whole clip region. Its colour isn't known.
            if state["clip"] is not None and state["clip"] != _NOTHING:
                layers.append((order[0], state["clip"], "shading", None, False, state["clips"]))
        elif op == b"INLINE IMAGE":
            box = _clip_to(_bbox([on_page(cm, 0, 0), on_page(cm, 1, 0), on_page(cm, 0, 1), on_page(cm, 1, 1)]),
                           state["clip"])
            if box is not None:
                layers.append((order[0], box, "image", None, False, state["clips"]))
        elif op == b"Do" and args:
            started = False
            try:
                xobj = env["res"]["/XObject"][args[0]].get_object()
                if str(xobj.get("/Subtype")) == "/Image":
                    box = _clip_to(_bbox([on_page(cm, 0, 0), on_page(cm, 1, 0), on_page(cm, 0, 1), on_page(cm, 1, 1)]),
                                   state["clip"])
                    if box is not None:
                        see_through = "/SMask" in xobj or "/Mask" in xobj or bool(xobj.get("/ImageMask"))
                        if see_through or not opaque():
                            layers.append((order[0], box, "image", None, False, state["clips"]))
                        else:
                            look, rgb = _flat_colour(xobj, image_cache)
                            layers.append((order[0], box, "image" if look == "flat" else "picture", rgb,
                                           look == "flat", state["clips"]))
                else:
                    # pypdf walks into the form next and reports what is
                    # inside it in the form's own coordinates, until after().
                    frames.append((env["base"], env["res"], env["floor"], dict(state), len(stack)))
                    matrix = [float(v) for v in xobj.get("/Matrix", _IDENTITY)]
                    env["base"] = _matmul(_matmul(matrix, cm), env["base"])
                    env["res"] = _resource_maps(xobj, fallback=env["res"])
                    env["floor"] = len(stack)
                    path.clear()
                    clip_pending[0] = None
                    started = True
                    bbox = [float(v) for v in xobj.get("/BBox", [])]
                    if len(bbox) == 4:
                        corners = [_apply(env["base"], bbox[0], bbox[1]), _apply(env["base"], bbox[2], bbox[1]),
                                   _apply(env["base"], bbox[2], bbox[3]), _apply(env["base"], bbox[0], bbox[3])]
                        state["clip"] = _clip_to(_bbox(corners), state["clip"]) or _NOTHING
            except Exception:
                pass
            entered.append(started)

    def after(op, args, cm, tm):
        if op in _SHOW_OPS:
            # Recorded here, not in before(): pypdf may hand the text of the
            # previous operator to on_text while it processes this one.
            #
            # Each operator starts where the file put it (tm), which is exact.
            # What it shows is kept as a run of character-code counts and, for
            # TJ, the kerning between them, so on_text can lay the characters
            # out from that start instead of guessing along a whole line.
            operand = args[-1] if args else b""
            run = []
            for item in (operand if isinstance(operand, list) else [operand]):
                if hasattr(item, "__float__") and not isinstance(item, (str, bytes)):
                    run.append(("kern", float(item)))
                else:
                    raw = getattr(item, "original_bytes", item)
                    run.append(("codes", len(raw)))
            if state["mode"] >= 4:
                state["lettering"] = True
            anchored = op in (b"Tj", b"TJ")     # ' and " move to the next line first
            shows.append((order[0], state["fill"], state["mode"], state["tc"], state["tw"], state["tz"],
                          list(tm) if anchored else None, run))
        elif op == b"Do" and entered and entered.pop() and frames:
            env["base"], env["res"], env["floor"], saved, depth = frames.pop()
            del stack[depth:]
            state.clear()
            state.update(saved)
            path.clear()
            clip_pending[0] = None

    def on_text(text, cm, tm, font_dict, font_size):
        shown, shows[:] = shows[:], []
        text = text.rstrip("\n")
        if not text.strip():
            return
        order[0] += 1
        if not shown:
            shown = [(order[0], state["fill"], state["mode"], state["tc"], state["tw"], state["tz"], None, [])]
        first = shown[0][0]
        colours = {s[1] for s in shown}
        modes = {s[2] for s in shown}
        # Modes 1 and 5 only outline the glyphs, in the stroke colour, which
        # isn't tracked; text in several colours has no single answer either.
        colour = shown[0][1] if len(colours) == 1 and not modes & {1, 5} else None
        invisible = modes <= {3, 7}
        size = float(font_size or 12)
        widths = _char_widths(font_dict, width_cache)
        two_byte = False
        try:
            two_byte = str(font_dict.get("/Subtype")) == "/Type0"
        except Exception:
            pass

        def advance(ch):
            if widths is not None:
                w = widths[0].get(ch)
                return (w if w else widths[1] if ch == " " else 500.0) / 1000.0 * size
            return size * _CHAR_WIDTH_EM

        # `text` is what the operators in `shown` drew, in order, plus any
        # spaces and line breaks pypdf put between them. Walk both together.
        total = sum(n // 2 if two_byte else n for s in shown for kind, n in s[7] if kind == "codes")
        spare = len(text) - total
        points, i = [], 0
        m, x, tc, tw, tz = _matmul(_matmul(tm, cm), env["base"]), 0.0, shown[0][3], shown[0][4], shown[0][5]

        def place(count):
            nonlocal i, x
            while count > 0 and i < len(text):
                w = advance(text[i])
                points.append(_apply(m, x + w * tz / 2, size * 0.35))   # the middle of the glyph, about half-way up
                x += (w + tc + (tw if text[i] == " " else 0.0)) * tz
                i += 1
                count -= 1

        def added_space():
            nonlocal i, spare
            if spare > 0 and i < len(text) and text[i].isspace():
                points.append(_apply(m, x, size * 0.35))
                i += 1
                spare -= 1

        for _order, _fill, _mode, tc, tw, tz, start, run in shown:
            if start is not None:
                added_space()
                m, x = _matmul(_matmul(start, cm), env["base"]), 0.0
            for kind, n in run:
                if kind == "kern":
                    x -= n / 1000.0 * size * tz
                    added_space()
                else:
                    place(n // 2 if two_byte else n)
        place(len(text) - i)          # anything left over follows on from the last operator
        height = size * ((m[2] ** 2 + m[3] ** 2) ** 0.5 or 1.0)
        texts.append((first, text, points, colour, invisible, height))

    extracted = page.extract_text(visitor_operand_before=before, visitor_operand_after=after, visitor_text=on_text)
    return texts, layers, extracted or ""


def _spans(text, hidden):
    """The hidden runs of `text`, widened to whole words so a report reads
    'SECRET-123' and not 'CRET-12'. `hidden` has one flag per character.

    Runs with no letter or digit in them are dropped: a box over a space or a
    comma hides nothing. So is a lone hidden character in a longer piece of
    text, which is far more often a glyph that strayed under an edge than a
    one-letter redaction."""
    meaningful = [h and ch.isalnum() for ch, h in zip(text, hidden)]
    count = sum(meaningful)
    if count == 0 or (count == 1 and sum(ch.isalnum() for ch in text) > 1):
        return []
    spans, i = [], 0
    while i < len(text):
        if hidden[i]:
            j = i
            while j < len(text) and hidden[j]:
                j += 1
            keep, after = any(meaningful[i:j]), j
            # Widen from the run's first and last real characters. A run that
            # ends on a space must not reach into the word after it.
            while i < j and text[i].isspace():
                i += 1
            while j > i and text[j - 1].isspace():
                j -= 1
            while i > 0 and not text[i - 1].isspace():
                i -= 1
            while j < len(text) and not text[j].isspace():
                j += 1
            span = text[i:j].strip()
            if keep and span and (not spans or spans[-1] != span):
                spans.append(span)
            i = max(j, after)
        else:
            i += 1
    return spans


def _is_label(span):
    """Whether hidden text is only a redaction tool's own marking: a label
    such as "Redacted" or "Privileged", or a run of one repeated character
    such as XXXXXXXX."""
    rest = "".join(ch for ch in _LABEL_WORDS.sub("", span) if ch.isalnum()).lower()
    return not rest or (len(rest) > 1 and len(set(rest)) == 1)


def _is_date(span):
    return bool(_DATE.fullmatch(span.strip(" \t.,;:()[]")))


def _where(points, flags, height):
    """The box around the flagged characters, in page coordinates (points,
    origin at the bottom left), rounded for the report."""
    hit = [p for p, flag in zip(points, flags) if flag]
    if not hit:
        return None
    box = _bbox(hit)
    return [round(box[0] - 0.3 * height, 1), round(box[1] - 0.45 * height, 1),
            round(box[2] + 0.3 * height, 1), round(box[3] + 0.55 * height, 1)]


def _shown_on_top(texts, covers, after):
    """The text drawn on top of the layers that hide something, run together
    without spaces, in the order it is painted."""
    out = []
    for order, text, points, _colour, invisible, _height in texts:
        if order <= after or invisible or not points:
            continue
        on_top = sum(1 for x, y in points if any(_covers(layer, x, y) for layer in covers))
        if on_top * 2 >= len(points):
            out.append("".join(text.split()))
    return "".join(out)


def _text_findings(texts, layers, page_no):
    """Findings for text under an opaque layer, or in the colour of the box
    behind it. Also returns whether the page has text behind a picture,
    which is how a scan with OCR is built and is reported as a note."""
    findings, behind_picture = [], False
    for t_order, text, points, colour, invisible, height in texts:
        if invisible or _UNDECODED.fullmatch(text.strip()):
            continue        # the second is glyph names: text that couldn't be decoded, at positions that mean nothing
        box = _bbox(points)
        near = [layer for layer in layers
                if layer[1][0] <= box[2] and layer[1][2] >= box[0] and layer[1][1] <= box[3] and layer[1][3] >= box[1]]
        if not near:
            continue
        covered, camouflaged, covers, under_names = [], [], {}, set()
        for x, y in points:
            over = [layer for layer in near if layer[0] > t_order and _covers(layer, x, y)]
            if any(layer[2] == "picture" or (layer[2] == "image" and not layer[4]) for layer in over):
                # A picture, or an image with see-through parts such as a
                # stencil of lettering, lies over this text. Whatever flat
                # patch is under it is that picture's background, and the
                # text is most likely what the picture shows.
                behind_picture = True
                over = []
            over = [layer for layer in over if layer[4]]
            covered.append(bool(over))
            covers.update((layer[0], layer) for layer in over)
            behind = None
            if not over and colour is not None:
                for layer in near:
                    if layer[0] < t_order and (behind is None or layer[0] > behind[0]) and _covers(layer, x, y):
                        behind = layer
            same = (behind is not None and behind[4] and _same_colour(colour, behind[3]))
            camouflaged.append(same)
            if same:
                under_names.add(_color_name(behind[3]))
        spans = [span for span in _spans(text, covered) if not _is_label(span)]
        if spans:
            # Words that are drawn again on top of whatever hides them aren't
            # hidden: a title with a shadow, or a chart label that the chart
            # program sets once, blanks out and sets again.
            shown = _shown_on_top(texts, covers.values(), min(covers))
            spans = [span for span in spans if "".join(span.split()) not in shown]
        if spans:
            names = sorted({"an image" if layer[2] == "image" else
                            {"black": "a black shape", "white": "a white shape", "coloured": "a coloured shape"}
                            .get(_color_name(layer[3]), "a shape") for layer in covers.values()})
            findings.append({"kind": "covered_text", "page": page_no, "text": " ... ".join(spans), "_spans": spans,
                             "box": _where(points, covered, height),
                             "detail": f"Drawn over by {', '.join(names)} but still in the file: "
                                       "it can be selected, copied and searched."})
        spans = [span for span in _spans(text, camouflaged) if not _is_label(span)]
        if spans:
            how = (f"Written in {min(under_names)} on a {min(under_names)} box"
                   if under_names <= {"black"} or under_names <= {"white"}
                   else "Written in the same colour as the box behind it")
            findings.append({"kind": "same_colour_text", "page": page_no, "text": " ... ".join(spans), "_spans": spans,
                             "box": _where(points, camouflaged, height),
                             "detail": f"{how}, so it can't be seen, but it is still in the file: "
                                       "it can be selected, copied and searched."})
    return findings, behind_picture


def _without_date_stamps(findings):
    """Some redaction tools stamp a date inside every box they draw. A date
    hidden under one box may be a date of birth and is reported; the same
    date under three or more boxes is the stamp."""
    seen = {}
    for f in findings:
        spans = f.get("_spans")
        if spans and all(_is_date(span) for span in spans):
            for span in spans:
                key = span.strip(" \t.,;:()[]")
                seen[key] = seen.get(key, 0) + 1
    stamps = {date for date, count in seen.items() if count >= _STAMP_REPEATS}
    kept = []
    for f in findings:
        spans = f.pop("_spans", None)
        if spans and all(_is_date(span) and span.strip(" \t.,;:()[]") in stamps for span in spans):
            continue
        kept.append(f)
    return kept


def _annotation_findings(page, texts, page_no):
    findings = []
    annots = page.get("/Annots")
    if annots is None:
        return findings
    for ref in annots.get_object():
        try:
            a = ref.get_object()
            sub = str(a.get("/Subtype"))
            rect = [float(v) for v in a.get("/Rect", [0, 0, 0, 0])]
            box = (min(rect[0], rect[2]), min(rect[1], rect[3]), max(rect[0], rect[2]), max(rect[1], rect[3]))
            interior = _to_rgb(a.get("/IC") or [])
            colour = interior or _to_rgb(a.get("/C") or [])
            opaque = float(a.get("/CA", 1)) >= 0.99
            shown = not int(a.get("/F", 0)) & (2 | 32)      # not Hidden, not NoView
        except Exception:
            continue
        spans = []
        for _order, text, points, _colour, invisible, _height in texts:
            if not invisible:
                spans += _spans(text, [_inside(box, x, y) for x, y in points])
        name = sub[1:].lower()
        if sub == "/Redact":
            kind, detail = "unapplied_redaction", "A redaction was marked here but never applied, so the text underneath is still in the file."
        elif sub in ("/Square", "/Highlight", "/Polygon", "/FreeText") and opaque and shown and _color_name(colour) == "black":
            kind, detail = "unapplied_redaction", f"A black {name} annotation is drawn over this text; the text underneath is still in the file."
        elif sub in ("/Square", "/Polygon") and opaque and shown and interior is not None and spans:
            # White-out done with a filled shape annotation: the annotation can
            # be moved or deleted, and the text was never touched.
            kind, detail = "unapplied_redaction", (f"A {_color_name(interior)} {name} annotation is drawn over this text; "
                                                   "the text underneath is still in the file.")
        else:
            continue
        findings.append({"kind": kind, "page": page_no, "text": " ... ".join(spans) if spans else "",
                         "box": [round(v, 1) for v in box], "detail": detail})
    return findings


def _words(text):
    """The words of a text, keyed by their letters and digits alone, so the
    same word compares equal however the extractor split or punctuated it.
    The value is the word as written, for the report."""
    out = {}
    for raw in text.split():
        key = "".join(ch for ch in raw.lower() if ch.isalnum())
        if len(key) >= 3:
            out.setdefault(key, raw)
    return out


def _letters(text):
    """How many of each letter and digit a text has."""
    counts = {}
    for ch in text.lower():
        if ch.isalnum():
            counts[ch] = counts.get(ch, 0) + 1
    return counts


def _earlier_revision_findings(buf, final_pages):
    """Incremental saves append to a file rather than rewriting it, so every
    earlier version stays inside. Re-read each one and report words that were
    removed in a later version.

    Extraction splits, hyphenates and orders the same page differently from
    one version to the next, especially after a later save re-encodes its
    fonts. So both versions are read the same way and compared as bare
    letters and digits, and a word only counts as removed if:

      - it appears nowhere in the final text, even inside a longer word, and
      - the page's letters and digits really changed. When the two versions
        of a page have the same ones in a different order, nothing was
        removed.
    """
    ends, start = [], 0
    while True:
        i = buf.find(b"%%EOF", start)
        if i < 0:
            break
        ends.append(i + 5)
        start = i + 5
    if len(ends) < 2:
        return []
    final_text = " ".join(final_pages)
    final_words = _words(final_text)
    final_run = "".join(ch for ch in final_text.lower() if ch.isalnum())
    findings = []
    for rev, end in enumerate(ends[:-1], start=1):
        try:
            old = PdfReader(io.BytesIO(buf[:end]), strict=False)
            same_pages = len(old.pages) == len(final_pages)
            for page_no, pg in enumerate(old.pages, start=1):
                text = pg.extract_text() or ""
                gone = sorted(raw for key, raw in _words(text).items()
                              if key not in final_words and key not in final_run)
                if gone and same_pages:
                    was, now = _letters(text), _letters(final_pages[page_no - 1])
                    if sum(abs(was.get(ch, 0) - now.get(ch, 0)) for ch in set(was) | set(now)) < 3:
                        gone = []
                if gone:
                    findings.append({"kind": "earlier_revision", "page": page_no, "text": " ".join(gone[:40]),
                                     "detail": f"Present in saved version {rev} of {len(ends)}, removed later, but still in the file."})
        except Exception:
            continue
    return findings


def process_check_redaction(js_buf, status_id="", password=""):
    """Report text that is still in a PDF but hidden from view. Returns a JSON
    report as UTF-8 bytes. Nothing about the file is modified."""
    import json
    buf = bytes(_ensure_py(js_buf))
    reader = _open_reader(buf, password)
    total = max(len(reader.pages), 1)
    findings, final_text, invisible_pages, unchecked = [], [], [], []

    for page_no, page in enumerate(reader.pages, start=1):
        _post_progress(status_id, int(page_no / total * 80), f"Checking page {page_no} of {total}...")
        final_text.append("")
        try:
            texts, layers, final_text[-1] = _page_paint_events(page)
        except Exception:
            # Not the same as clean. Skipping it silently, as this did, let a
            # page nobody had looked at count towards "no hidden text found".
            unchecked.append(page_no)
            continue
        found, behind_picture = _text_findings(texts, layers, page_no)
        findings += found
        findings += _annotation_findings(page, texts, page_no)
        if behind_picture or any(t[4] for t in texts):
            invisible_pages.append(page_no)

    findings = _without_date_stamps(findings)
    _post_progress(status_id, 90, "Checking earlier saved versions...")
    findings += _earlier_revision_findings(buf, final_text)

    meta = {}
    try:
        for key in ("/Title", "/Author", "/Subject", "/Keywords", "/Creator"):
            val = (reader.metadata or {}).get(key)
            if val and str(val).strip():
                meta[key[1:].lower()] = str(val)[:200]
    except Exception:
        pass

    report = {
        "pages": len(reader.pages),
        "hidden_text_found": bool(findings),
        "findings": findings[:200],
        "metadata": meta,
        "invisible_text_pages": invisible_pages,
        "unchecked_pages": unchecked,
        "limitations": [
            "Text that was never in the file as text, such as a scanned image with a black bar burned into it, "
            "can't be checked this way; its pixels are simply gone or simply there.",
            "Text behind a picture, which is how a scan with OCR is built, is noted rather than reported: the "
            "checker can't see what the picture shows.",
            "Positions are worked out from each font's character widths, so a reported phrase can include a "
            "neighbouring word or miss one at the very edge of a box.",
        ],
    }
    _post_progress(status_id, 99, "Done.")
    return json.dumps(report, ensure_ascii=False).encode("utf-8")


# Every tool runs with the reading limits above, including any added later.
for _name, _tool in list(globals().items()):
    if _name.startswith("process_") and callable(_tool):
        globals()[_name] = _with_reading_limits(_tool)
del _name, _tool
