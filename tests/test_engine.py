import io
import unittest
import zipfile
from pypdf import PdfWriter, PdfReader

from core.pdf_engine import (
    process_merge,
    process_split,
    process_split_ranges,
    process_reorder,
    process_anonymize,
    process_compress,
    process_rotate,
    process_remove_pages,
    process_extract_text,
    process_watermark,
    process_add_page_numbers,
    process_bulk,
    process_repair,
    process_add_footer,
    process_edit,
    process_redact,
    process_sign,
    process_fill_form,
    process_protect,
    process_unlock,
    process_fill_and_sign,
    process_check_redaction,
)


# ── Helpers ────────────────────────────────────────────────────────────────

def make_pdf(num_pages=1):
    """Return bytes of a minimal valid PDF with the given number of blank pages."""
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def make_pdf_with_text(text="Hello NilPDF"):
    """Return bytes of a PDF containing extractable text (via reportlab)."""
    from reportlab.pdfgen import canvas as rl_canvas
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf)
    c.drawString(72, 72, text)
    c.save()
    buf.seek(0)
    return buf.getvalue()


def make_encrypted_pdf(num_pages=1, password="secret"):
    """Return bytes of a password-protected PDF."""
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=72, height=72)
    writer.encrypt(password)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def make_encrypted_pdf_with_owner(num_pages=1, user_password="userpw", owner_password="ownerpw", algorithm=None):
    """Return bytes of a PDF with distinct user and owner passwords —
    opening it only proves the user password, not permission to strip
    restrictions, which requires the owner password."""
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=72, height=72)
    kwargs = {"algorithm": algorithm} if algorithm else {}
    writer.encrypt(user_password=user_password, owner_password=owner_password, **kwargs)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def make_form_pdf(password=None):
    """Return bytes of a PDF with a text field and a checkbox AcroForm field."""
    from reportlab.pdfgen import canvas as rl_canvas
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf)
    form = c.acroForm
    form.textfield(name="name_field", x=150, y=690, width=200, height=20, value="")
    form.checkbox(name="subscribe_cb", x=200, y=645, size=15, checked=False)
    c.showPage()
    c.save()
    buf.seek(0)

    if not password:
        return buf.getvalue()

    writer = PdfWriter()
    writer.append(PdfReader(buf))
    writer.encrypt(password)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def make_pdf_with_raw_image(width=300, height=200):
    """A page carrying an uncompressed (Flate, not JPEG) RGB image: the case
    Compress exists for, and the only one that reaches the Pillow path.
    Noise keeps JPEG from being larger than the raw pixels, which Compress
    would otherwise correctly skip."""
    import random
    from PIL import Image
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    rnd = random.Random(1)
    img = Image.new("RGB", (width, height))
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(width * height)])
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(width + 100, height + 100))
    c.drawImage(ImageReader(img), 50, 50, width=width, height=height)
    c.save()
    return buf.getvalue()


def image_filters(data):
    xobjects = read_pdf(data).pages[0]["/Resources"]["/XObject"]
    return [str(xobjects[k].get_object().get("/Filter")) for k in xobjects]


def read_pdf(data):
    return PdfReader(io.BytesIO(data))


def producer_of(data):
    return read_pdf(data).metadata.get("/Producer", "")


def make_signature_png_base64():
    """Return a small transparent PNG (a signature stand-in) as a base64 string,
    with the same 'data:image/png;base64,' prefix the browser would send."""
    import base64
    from PIL import Image
    img = Image.new("RGBA", (40, 20), (0, 0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def make_flat_page_png_base64(width=200, height=200):
    """Return an opaque PNG standing in for a browser-rendered, already-redacted
    page image (what renderFlattenedPage() would produce), as a base64 string."""
    import base64
    from PIL import Image
    img = Image.new("RGB", (width, height), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


# ── Merge ──────────────────────────────────────────────────────────────────

class TestMerge(unittest.TestCase):
    def test_merges_two_pdfs(self):
        result = process_merge([make_pdf(1), make_pdf(1)])
        self.assertEqual(len(read_pdf(result).pages), 2)

    def test_merges_three_pdfs(self):
        result = process_merge([make_pdf(2), make_pdf(3), make_pdf(1)])
        self.assertEqual(len(read_pdf(result).pages), 6)

    def test_stamps_producer(self):
        result = process_merge([make_pdf(1), make_pdf(1)])
        self.assertIn("NilPDF", producer_of(result))

    def test_wrong_password_raises(self):
        enc = make_encrypted_pdf(password="correct")
        with self.assertRaises(ValueError):
            process_merge([enc], password="wrong")

    def test_correct_password_works(self):
        enc = make_encrypted_pdf(password="secret")
        result = process_merge([enc, make_pdf(1)], password="secret")
        self.assertEqual(len(read_pdf(result).pages), 2)


# ── Compress ───────────────────────────────────────────────────────────────

class TestCompress(unittest.TestCase):
    def test_recompresses_raw_image_to_jpeg(self):
        """Every other Compress test uses blank pages, which never reach the
        image path, so a crash on any real image went unnoticed."""
        original = make_pdf_with_raw_image()
        self.assertNotIn("DCTDecode", " ".join(image_filters(original)), "fixture must start uncompressed")
        result = process_compress(original)
        self.assertEqual(image_filters(result), ["/DCTDecode"])
        self.assertLess(len(result), len(original))

    def test_recompressed_image_still_decodes(self):
        """The JPEG must be a real, readable image of the original size, not
        just bytes with a JPEG label on them."""
        result = process_compress(make_pdf_with_raw_image(width=300, height=200))
        images = read_pdf(result).pages[0].images
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].image.size, (300, 200))

    def test_produces_valid_pdf(self):
        result = process_compress(make_pdf(3))
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_stamps_producer(self):
        result = process_compress(make_pdf_with_raw_image())
        self.assertIn("NilPDF", producer_of(result))

    def test_never_returns_a_larger_file(self):
        """About one real PDF in ten is already packed more tightly than pypdf
        writes it. Those used to come back bigger, under the name
        "_compressed.pdf"."""
        objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
                   b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>"]
        original, offsets = b"%PDF-1.4\n", []
        for number, body in enumerate(objects, start=1):
            offsets.append(len(original))
            original += b"%d 0 obj%sendobj\n" % (number, body)
        xref = len(original)
        original += b"xref\n0 4\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
        original += b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % xref
        self.assertEqual(len(read_pdf(original).pages), 1, "fixture must be a readable PDF")

        writer = PdfWriter(clone_from=read_pdf(original))
        rewritten = io.BytesIO()
        writer.write(rewritten)
        self.assertGreater(len(rewritten.getvalue()), len(original), "fixture: rewriting it must make it bigger")

        result = process_compress(original)
        self.assertEqual(result, original, "a file that can't be made smaller is handed back untouched")

    def test_an_encrypted_file_is_rewritten_even_if_not_smaller(self):
        """The result is expected to open without the password, so the
        original can't be handed back."""
        result = process_compress(make_encrypted_pdf(password="x"), password="x")
        self.assertFalse(read_pdf(result).is_encrypted)

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_compress(make_encrypted_pdf(password="x"), password="wrong")


# ── Split ──────────────────────────────────────────────────────────────────

class TestSplit(unittest.TestCase):
    def test_extracts_correct_pages(self):
        result = process_split(make_pdf(5), [0, 2, 4])
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_single_page(self):
        result = process_split(make_pdf(5), [3])
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_out_of_range_raises(self):
        with self.assertRaises(ValueError) as ctx:
            process_split(make_pdf(3), [0, 99])
        self.assertIn("don't exist", str(ctx.exception))

    def test_stamps_producer(self):
        result = process_split(make_pdf(3), [0, 1])
        self.assertIn("NilPDF", producer_of(result))


# ── Split into multiple files ──────────────────────────────────────────────

class TestSplitRanges(unittest.TestCase):
    def test_returns_zip(self):
        result = process_split_ranges(make_pdf(6), [[0, 1, 2], [3, 4, 5]])
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(result)))

    def test_zip_contains_correct_file_count(self):
        result = process_split_ranges(make_pdf(6), [[0, 1], [2, 3], [4, 5]])
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            self.assertEqual(len(zf.namelist()), 3)

    def test_each_part_has_correct_page_count(self):
        result = process_split_ranges(make_pdf(4), [[0, 1], [2], [3]])
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            page_counts = []
            for name in sorted(zf.namelist()):
                part = read_pdf(zf.read(name))
                page_counts.append(len(part.pages))
        self.assertEqual(page_counts, [2, 1, 1])

    def test_out_of_range_raises(self):
        with self.assertRaises(ValueError):
            process_split_ranges(make_pdf(3), [[0, 1], [5, 6]])

    def test_parts_stamp_producer(self):
        result = process_split_ranges(make_pdf(2), [[0], [1]])
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            for name in zf.namelist():
                meta = read_pdf(zf.read(name)).metadata
                self.assertIn("NilPDF", meta.get("/Producer", ""))


# ── Reorder ────────────────────────────────────────────────────────────────

class TestReorder(unittest.TestCase):
    def test_preserves_page_count(self):
        result = process_reorder(make_pdf(3), [2, 1, 0])
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_out_of_bounds_index_raises(self):
        with self.assertRaises(ValueError):
            process_reorder(make_pdf(3), [0, 1, 99])

    def test_empty_order_raises(self):
        with self.assertRaises(ValueError):
            process_reorder(make_pdf(3), [])

    def test_stamps_producer(self):
        result = process_reorder(make_pdf(3), [0, 1, 2])
        self.assertIn("NilPDF", producer_of(result))


# ── Anonymize ──────────────────────────────────────────────────────────────

class TestAnonymize(unittest.TestCase):
    def test_clears_author(self):
        result = process_anonymize(make_pdf(1))
        self.assertEqual(read_pdf(result).metadata.get("/Author"), "")

    def test_resets_creation_date(self):
        result = process_anonymize(make_pdf(1))
        self.assertEqual(read_pdf(result).metadata.get("/CreationDate"), "D:19700101000000Z")

    def test_producer_is_private_marker(self):
        result = process_anonymize(make_pdf(1))
        self.assertEqual(read_pdf(result).metadata.get("/Producer"), "NilPDF (Private)")

    def test_does_not_stamp_nilpdf_url(self):
        result = process_anonymize(make_pdf(1))
        self.assertNotIn("nilpdf.com", read_pdf(result).metadata.get("/Producer", ""))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_anonymize(make_encrypted_pdf(password="x"), password="wrong")

    def test_reports_removed_fields(self):
        import core.pdf_engine as engine
        import json
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.add_metadata({"/Title": "Secret Report", "/Author": "Jane Doe"})
        buf = io.BytesIO()
        writer.write(buf)

        captured = []
        original = engine._post_progress
        engine._post_progress = lambda status_id, pct, msg: captured.append(msg)
        try:
            process_anonymize(buf.getvalue(), status_id="test")
        finally:
            engine._post_progress = original

        stats_msgs = [m for m in captured if m.startswith("__STATS__:")]
        self.assertEqual(len(stats_msgs), 1)
        stats = json.loads(stats_msgs[0][len("__STATS__:"):])
        self.assertIn("Title", stats["removedFields"])
        self.assertIn("Author", stats["removedFields"])
        self.assertEqual(stats["removedCount"], len(stats["removedFields"]))

    def test_reports_only_fields_actually_present(self):
        import core.pdf_engine as engine
        import json
        captured = []
        original = engine._post_progress
        engine._post_progress = lambda status_id, pct, msg: captured.append(msg)
        try:
            process_anonymize(make_pdf(1), status_id="test")
        finally:
            engine._post_progress = original
        stats_msg = next(m for m in captured if m.startswith("__STATS__:"))
        stats = json.loads(stats_msg[len("__STATS__:"):])
        # A freshly-written blank PDF has no Title/Author/etc, only a default Producer.
        self.assertNotIn("Title", stats["removedFields"])
        self.assertNotIn("Author", stats["removedFields"])


# ── Rotate ─────────────────────────────────────────────────────────────────

class TestRotate(unittest.TestCase):
    def test_all_pages_rotated(self):
        result = process_rotate(make_pdf(3), degrees=90, page_indices=[])
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_specific_pages_rotated(self):
        result = process_rotate(make_pdf(4), degrees=180, page_indices=[0, 2])
        self.assertEqual(len(read_pdf(result).pages), 4)

    def test_valid_rotation_values(self):
        for deg in [90, 180, 270]:
            result = process_rotate(make_pdf(1), degrees=deg, page_indices=[])
            self.assertIsNotNone(result)

    def test_stamps_producer(self):
        result = process_rotate(make_pdf(1), degrees=90, page_indices=[])
        self.assertIn("NilPDF", producer_of(result))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_rotate(make_encrypted_pdf(password="x"), degrees=90, page_indices=[], password="wrong")

    def test_out_of_range_index_raises_rather_than_silently_doing_nothing(self):
        with self.assertRaises(ValueError):
            process_rotate(make_pdf(3), degrees=90, page_indices=[99])


# ── Remove pages ───────────────────────────────────────────────────────────

class TestRemovePages(unittest.TestCase):
    def test_removes_specified_pages(self):
        result = process_remove_pages(make_pdf(5), [0, 4])
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_removes_single_page(self):
        result = process_remove_pages(make_pdf(3), [1])
        self.assertEqual(len(read_pdf(result).pages), 2)

    def test_cannot_remove_all_pages(self):
        with self.assertRaises(ValueError) as ctx:
            process_remove_pages(make_pdf(2), [0, 1])
        self.assertIn("Cannot remove all", str(ctx.exception))

    def test_out_of_range_raises(self):
        with self.assertRaises(ValueError):
            process_remove_pages(make_pdf(3), [0, 99])

    def test_stamps_producer(self):
        result = process_remove_pages(make_pdf(3), [0])
        self.assertIn("NilPDF", producer_of(result))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_remove_pages(make_encrypted_pdf(2, "x"), [0], password="wrong")


# ── Extract text ───────────────────────────────────────────────────────────

class TestExtractText(unittest.TestCase):
    def test_returns_bytes(self):
        result = process_extract_text(make_pdf(1))
        self.assertIsInstance(result, bytes)

    def test_blank_pdf_returns_no_text_message(self):
        result = process_extract_text(make_pdf(1))
        self.assertIn("No extractable text", result.decode("utf-8"))

    def test_extracts_actual_text(self):
        pdf = make_pdf_with_text("Hello NilPDF")
        result = process_extract_text(pdf)
        self.assertIn("Hello NilPDF", result.decode("utf-8"))

    def test_page_markers_present(self):
        pdf = make_pdf_with_text("test")
        result = process_extract_text(pdf)
        self.assertIn("Page 1", result.decode("utf-8"))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_extract_text(make_encrypted_pdf(password="x"), password="wrong")


# ── Watermark ──────────────────────────────────────────────────────────────

class TestWatermark(unittest.TestCase):
    def test_produces_valid_pdf(self):
        result = process_watermark(make_pdf(2), text="DRAFT", opacity=0.3)
        self.assertEqual(len(read_pdf(result).pages), 2)

    def test_stamps_producer(self):
        result = process_watermark(make_pdf(1), text="CONFIDENTIAL", opacity=0.3)
        self.assertIn("NilPDF", producer_of(result))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_watermark(make_encrypted_pdf(password="x"), text="W", opacity=0.3, password="wrong")


# ── Add page numbers ───────────────────────────────────────────────────────

class TestAddPageNumbers(unittest.TestCase):
    def test_produces_valid_pdf(self):
        result = process_add_page_numbers(make_pdf(3), position="bottom-center", start_num=1)
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_all_positions(self):
        positions = ["bottom-center", "bottom-right", "bottom-left",
                     "top-center", "top-right", "top-left"]
        for pos in positions:
            result = process_add_page_numbers(make_pdf(1), position=pos, start_num=1)
            self.assertIsNotNone(result, msg=f"Failed for position: {pos}")

    def test_custom_start_number(self):
        result = process_add_page_numbers(make_pdf(2), position="bottom-center", start_num=5)
        self.assertEqual(len(read_pdf(result).pages), 2)

    def test_stamps_producer(self):
        result = process_add_page_numbers(make_pdf(1), position="bottom-center", start_num=1)
        self.assertIn("NilPDF", producer_of(result))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_add_page_numbers(make_encrypted_pdf(password="x"), position="bottom-center", start_num=1, password="wrong")


# ── Bulk processing ────────────────────────────────────────────────────────

class TestBulk(unittest.TestCase):
    def test_bulk_compress_returns_zip(self):
        names = ["a.pdf", "b.pdf"]
        buffers = [make_pdf(1), make_pdf(2)]
        result = process_bulk("COMPRESS", names, buffers)
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(result)))

    def test_bulk_compress_file_count(self):
        names = ["a.pdf", "b.pdf", "c.pdf"]
        buffers = [make_pdf(1)] * 3
        result = process_bulk("COMPRESS", names, buffers)
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            self.assertEqual(len(zf.namelist()), 3)

    def test_bulk_anonymize_returns_zip(self):
        names = ["x.pdf", "y.pdf"]
        buffers = [make_pdf(1), make_pdf(1)]
        result = process_bulk("ANONYMIZE", names, buffers)
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(result)))

    def test_bulk_anonymize_clears_metadata(self):
        names = ["x.pdf"]
        buffers = [make_pdf(1)]
        result = process_bulk("ANONYMIZE", names, buffers)
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            part = read_pdf(zf.read(zf.namelist()[0]))
            self.assertEqual(part.metadata.get("/Author"), "")

    def test_bulk_output_filenames_use_suffix(self):
        names = ["report.pdf"]
        buffers = [make_pdf(1)]
        result = process_bulk("COMPRESS", names, buffers)
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            self.assertIn("report_compressed.pdf", zf.namelist())

    def test_one_bad_file_does_not_lose_the_rest_of_the_batch(self):
        # A wrong-password file in the middle of the batch used to raise and
        # discard the entire in-progress zip, including files already
        # successfully processed before it.
        names = ["good1.pdf", "wrong-password.pdf", "good2.pdf"]
        buffers = [make_pdf(1), make_encrypted_pdf(password="secret"), make_pdf(1)]
        result = process_bulk("COMPRESS", names, buffers, password="not-the-password")
        with zipfile.ZipFile(io.BytesIO(result)) as zf:
            names_in_zip = zf.namelist()
            self.assertIn("good1_compressed.pdf", names_in_zip)
            self.assertIn("good2_compressed.pdf", names_in_zip)
            self.assertIn("wrong-password_FAILED.txt", names_in_zip)

    def test_all_files_failing_raises(self):
        names = ["bad1.pdf", "bad2.pdf"]
        buffers = [make_encrypted_pdf(password="secret")] * 2
        with self.assertRaises(ValueError):
            process_bulk("COMPRESS", names, buffers, password="wrong")


# ── Repair ─────────────────────────────────────────────────────────────────

class TestRepair(unittest.TestCase):
    def test_repair_valid_pdf_preserves_page_count(self):
        result = process_repair(make_pdf(3))
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_repair_stamps_producer(self):
        result = process_repair(make_pdf(1))
        self.assertIn("NilPDF", producer_of(result))

    def test_repair_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_repair(make_encrypted_pdf(password="x"), password="wrong")

    def test_repair_correct_password_works(self):
        enc = make_encrypted_pdf(num_pages=2, password="abc")
        result = process_repair(enc, password="abc")
        self.assertEqual(len(read_pdf(result).pages), 2)

    def test_reports_page_counts(self):
        import core.pdf_engine as engine
        import json
        captured = []
        original = engine._post_progress
        engine._post_progress = lambda status_id, pct, msg: captured.append(msg)
        try:
            process_repair(make_pdf(3), status_id="test")
        finally:
            engine._post_progress = original
        stats_msgs = [m for m in captured if m.startswith("__STATS__:")]
        self.assertEqual(len(stats_msgs), 1)
        stats = json.loads(stats_msgs[0][len("__STATS__:"):])
        self.assertEqual(stats, {"recovered": 3, "incomplete": 0, "missing": 0, "total": 3,
                                 "total_known": True, "cut_off": False})


# ── Add footer ─────────────────────────────────────────────────────────────

class TestAddFooter(unittest.TestCase):
    def test_footer_preserves_page_count(self):
        result = process_add_footer(make_pdf(2))
        self.assertEqual(len(read_pdf(result).pages), 2)

    def test_footer_stamps_producer(self):
        result = process_add_footer(make_pdf(1))
        self.assertIn("NilPDF", producer_of(result))

    def test_footer_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_add_footer(make_encrypted_pdf(password="x"), password="wrong")


# ── Edit (redaction + text overlay) ──────────────────────────────────────────

class TestEdit(unittest.TestCase):
    def test_redact_produces_valid_pdf(self):
        edits = [{"page": 0, "type": "redact", "x": 0, "y": 0, "width": 20, "height": 20}]
        result = process_edit(make_pdf(2), edits)
        self.assertEqual(len(read_pdf(result).pages), 2)

    def test_text_edit_produces_valid_pdf(self):
        edits = [{"page": 0, "type": "text", "x": 10, "y": 10, "text": "Hello", "size": 14}]
        result = process_edit(make_pdf(1), edits)
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_empty_edits_preserves_page_count(self):
        result = process_edit(make_pdf(3), [])
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_targets_only_specified_page(self):
        edits = [{"page": 2, "type": "redact", "x": 0, "y": 0, "width": 10, "height": 10}]
        result = process_edit(make_pdf(3), edits)
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_multiple_edits_same_page(self):
        edits = [
            {"page": 0, "type": "redact", "x": 0, "y": 0, "width": 10, "height": 10},
            {"page": 0, "type": "text", "x": 20, "y": 20, "text": "Note", "size": 10},
        ]
        result = process_edit(make_pdf(1), edits)
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_stamps_producer(self):
        result = process_edit(make_pdf(1), [])
        self.assertIn("NilPDF", producer_of(result))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_edit(make_encrypted_pdf(password="x"), [], password="wrong")

    def test_correct_password_works(self):
        enc = make_encrypted_pdf(num_pages=2, password="secret")
        edits = [{"page": 1, "type": "text", "x": 5, "y": 5, "text": "X"}]
        result = process_edit(enc, edits, password="secret")
        self.assertEqual(len(read_pdf(result).pages), 2)


# ── Redact (secure: full-page rebuild, not a visual-only overlay) ────────────

class TestRedact(unittest.TestCase):
    def test_secret_string_not_extractable_after_redaction(self):
        secret = "SECRET-XK47-DO-NOT-SHARE"
        original = make_pdf_with_text(secret)
        self.assertIn(secret, read_pdf(original).pages[0].extract_text())  # sanity: it's really there first

        result = process_redact(original, {0: make_flat_page_png_base64()})

        self.assertNotIn(secret, read_pdf(result).pages[0].extract_text())
        self.assertNotIn(secret.encode(), result)  # not recoverable from the raw file bytes either

    def test_redacted_page_has_no_text_layer_at_all(self):
        original = make_pdf_with_text("Anything on this page should be gone")
        result = process_redact(original, {0: make_flat_page_png_base64()})
        self.assertEqual(read_pdf(result).pages[0].extract_text().strip(), "")

    def test_preserves_unaffected_pages(self):
        secret_page_0 = "KEEP-ME-VISIBLE-PAGE-0"
        writer = PdfWriter()
        writer.append(PdfReader(io.BytesIO(make_pdf_with_text(secret_page_0))))
        writer.append(PdfReader(io.BytesIO(make_pdf_with_text("redact this page instead"))))
        buf = io.BytesIO()
        writer.write(buf)
        original = buf.getvalue()

        result = process_redact(original, {1: make_flat_page_png_base64()})
        pages = read_pdf(result).pages
        self.assertEqual(len(pages), 2)
        self.assertIn(secret_page_0, pages[0].extract_text())  # untouched page keeps its real text
        self.assertNotIn("redact this page instead", pages[1].extract_text())

    def test_empty_page_images_preserves_everything(self):
        secret = "NOTHING-SHOULD-CHANGE-HERE"
        original = make_pdf_with_text(secret)
        result = process_redact(original, {})
        self.assertIn(secret, read_pdf(result).pages[0].extract_text())

    def test_output_page_count_matches_input(self):
        result = process_redact(make_pdf(3), {1: make_flat_page_png_base64()})
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_string_keys_are_accepted(self):
        # JSON round-tripping (JS -> worker -> Python) turns numeric dict keys into strings.
        result = process_redact(make_pdf(1), {"0": make_flat_page_png_base64()})
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_invalid_image_raises_instead_of_silently_keeping_original(self):
        # A redaction tool must fail loudly, not fall back to shipping the unredacted
        # page while the user believes it was removed.
        secret = "MUST-NOT-LEAK-ON-DECODE-FAILURE"
        original = make_pdf_with_text(secret)
        with self.assertRaises(ValueError):
            process_redact(original, {0: "not valid base64 image data!!"})

    def test_stamps_producer(self):
        result = process_redact(make_pdf(1), {})
        self.assertIn("NilPDF", producer_of(result))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_redact(make_encrypted_pdf(password="x"), {}, password="wrong")

    def test_correct_password_works(self):
        enc = make_encrypted_pdf(num_pages=2, password="secret")
        result = process_redact(enc, {0: make_flat_page_png_base64()}, password="secret")
        self.assertEqual(len(read_pdf(result).pages), 2)


# ── Sign ─────────────────────────────────────────────────────────────────────

class TestSign(unittest.TestCase):
    def test_stamps_signature_produces_valid_pdf(self):
        sigs = [{"page": 0, "x": 5, "y": 5, "width": 40, "height": 20, "image": make_signature_png_base64()}]
        result = process_sign(make_pdf(1), sigs)
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_targets_only_specified_page(self):
        sigs = [{"page": 2, "x": 5, "y": 5, "width": 40, "height": 20, "image": make_signature_png_base64()}]
        result = process_sign(make_pdf(3), sigs)
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_multiple_signatures_same_page(self):
        img = make_signature_png_base64()
        sigs = [
            {"page": 0, "x": 5, "y": 5, "width": 40, "height": 20, "image": img},
            {"page": 0, "x": 50, "y": 5, "width": 40, "height": 20, "image": img},
        ]
        result = process_sign(make_pdf(1), sigs)
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_empty_signatures_preserves_page_count(self):
        result = process_sign(make_pdf(3), [])
        self.assertEqual(len(read_pdf(result).pages), 3)

    def test_raw_base64_without_data_uri_prefix_works(self):
        raw = make_signature_png_base64().split(",", 1)[1]
        sigs = [{"page": 0, "x": 0, "y": 0, "width": 40, "height": 20, "image": raw}]
        result = process_sign(make_pdf(1), sigs)
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_invalid_image_data_is_skipped_not_fatal(self):
        sigs = [{"page": 0, "x": 0, "y": 0, "width": 40, "height": 20, "image": "not-valid-base64!!"}]
        result = process_sign(make_pdf(1), sigs)
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_stamps_producer(self):
        result = process_sign(make_pdf(1), [])
        self.assertIn("NilPDF", producer_of(result))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_sign(make_encrypted_pdf(password="x"), [], password="wrong")

    def test_correct_password_works(self):
        enc = make_encrypted_pdf(num_pages=2, password="secret")
        sigs = [{"page": 1, "x": 5, "y": 5, "width": 40, "height": 20, "image": make_signature_png_base64()}]
        result = process_sign(enc, sigs, password="secret")
        self.assertEqual(len(read_pdf(result).pages), 2)


# ── Fill Form ────────────────────────────────────────────────────────────────

class TestFillForm(unittest.TestCase):
    def test_fills_text_field_without_flatten(self):
        result = process_fill_form(make_form_pdf(), {"name_field": "Saqib Khan"}, flatten=False)
        fields = read_pdf(result).get_fields()
        self.assertEqual(fields["name_field"]["/V"], "Saqib Khan")

    def test_non_flatten_keeps_fields_editable(self):
        result = process_fill_form(make_form_pdf(), {"name_field": "Saqib Khan"}, flatten=False)
        reader = read_pdf(result)
        self.assertIsNotNone(reader.get_fields())
        self.assertIn("/Annots", reader.pages[0])

    def test_flatten_bakes_value_into_page_text(self):
        result = process_fill_form(make_form_pdf(), {"name_field": "Saqib Khan"}, flatten=True)
        self.assertIn("Saqib Khan", read_pdf(result).pages[0].extract_text())

    def test_flatten_removes_form_fields(self):
        result = process_fill_form(make_form_pdf(), {"name_field": "Saqib Khan"}, flatten=True)
        reader = read_pdf(result)
        self.assertIsNone(reader.get_fields())
        self.assertNotIn("/Annots", reader.pages[0])

    def test_fills_checkbox(self):
        result = process_fill_form(make_form_pdf(), {"subscribe_cb": "/Yes"}, flatten=False)
        fields = read_pdf(result).get_fields()
        self.assertEqual(fields["subscribe_cb"]["/V"], "/Yes")

    def test_empty_field_values_preserves_page_count(self):
        result = process_fill_form(make_form_pdf(), {}, flatten=False)
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_no_acroform_raises(self):
        with self.assertRaises(ValueError):
            process_fill_form(make_pdf(1), {"anything": "value"})

    def test_none_field_value_is_left_blank_not_stringified(self):
        result = process_fill_form(make_form_pdf(), {"name_field": None}, flatten=False)
        value = read_pdf(result).get_fields()["name_field"]["/V"]
        self.assertNotEqual(value, "None")

    def test_stamps_producer(self):
        result = process_fill_form(make_form_pdf(), {"name_field": "X"}, flatten=False)
        self.assertIn("NilPDF", producer_of(result))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_fill_form(make_form_pdf(password="secret"), {}, password="wrong")

    def test_correct_password_works(self):
        enc = make_form_pdf(password="secret")
        result = process_fill_form(enc, {"name_field": "Saqib"}, password="secret")
        self.assertEqual(read_pdf(result).get_fields()["name_field"]["/V"], "Saqib")


# ── Protect ──────────────────────────────────────────────────────────────────

class TestProtect(unittest.TestCase):
    def test_output_is_encrypted(self):
        result = process_protect(make_pdf(1), "correct-horse")
        self.assertTrue(read_pdf(result).is_encrypted)

    def test_opens_with_correct_password(self):
        result = process_protect(make_pdf(2), "correct-horse")
        reader = read_pdf(result)
        self.assertNotEqual(reader.decrypt("correct-horse"), 0)
        self.assertEqual(len(reader.pages), 2)

    def test_fails_with_incorrect_password(self):
        result = process_protect(make_pdf(1), "correct-horse")
        reader = read_pdf(result)
        self.assertEqual(reader.decrypt("wrong-guess"), 0)

    def test_uses_aes_256(self):
        result = process_protect(make_pdf(1), "correct-horse")
        reader = read_pdf(result)
        encrypt_dict = reader.trailer["/Encrypt"].get_object()
        cfm = encrypt_dict["/CF"]["/StdCF"]["/CFM"]
        self.assertEqual(cfm, "/AESV3")
        self.assertEqual(encrypt_dict["/V"], 5)

    def test_preserves_page_content(self):
        pdf = make_pdf_with_text("Sensitive contract terms")
        result = process_protect(pdf, "correct-horse")
        reader = read_pdf(result)
        reader.decrypt("correct-horse")
        self.assertIn("Sensitive contract terms", reader.pages[0].extract_text())

    def test_stamps_producer(self):
        result = process_protect(make_pdf(1), "correct-horse")
        reader = read_pdf(result)
        reader.decrypt("correct-horse")
        self.assertIn("NilPDF", reader.metadata.get("/Producer", ""))

    def test_blank_new_password_raises(self):
        with self.assertRaises(ValueError):
            process_protect(make_pdf(1), "")

    def test_whitespace_only_new_password_is_accepted_literally(self):
        # A password of spaces is unusual but not blank — NilPDF doesn't second-guess it.
        result = process_protect(make_pdf(1), "   ")
        reader = read_pdf(result)
        self.assertNotEqual(reader.decrypt("   "), 0)

    def test_wrong_current_password_raises(self):
        enc = make_encrypted_pdf(password="old-pw")
        with self.assertRaises(ValueError):
            process_protect(enc, "new-pw", password="wrong")

    def test_replaces_protection_on_already_encrypted_pdf(self):
        enc = make_encrypted_pdf(num_pages=2, password="old-pw")
        result = process_protect(enc, "new-pw", password="old-pw")
        reader = read_pdf(result)
        # The old password no longer works, only the new one does.
        self.assertEqual(reader.decrypt("old-pw"), 0)
        reader2 = read_pdf(result)
        self.assertNotEqual(reader2.decrypt("new-pw"), 0)
        self.assertEqual(len(reader2.pages), 2)


# ── Unlock ───────────────────────────────────────────────────────────────────

class TestUnlock(unittest.TestCase):
    def test_output_opens_without_a_password(self):
        enc = make_encrypted_pdf(password="secret")
        result = process_unlock(enc, password="secret")
        reader = read_pdf(result)
        self.assertFalse(reader.is_encrypted)
        self.assertEqual(len(reader.pages), 1)

    def test_output_reports_no_remaining_encryption(self):
        enc = make_encrypted_pdf(num_pages=2, password="secret")
        result = process_unlock(enc, password="secret")
        self.assertNotIn(b"/Encrypt", result)
        self.assertFalse(read_pdf(result).is_encrypted)

    def test_preserves_page_content(self):
        plain = make_pdf_with_text("Confidential clause 7")
        writer = PdfWriter()
        writer.append(PdfReader(io.BytesIO(plain)))
        writer.encrypt(user_password="secret", owner_password="secret")
        buf = io.BytesIO()
        writer.write(buf)
        result = process_unlock(buf.getvalue(), password="secret")
        self.assertIn("Confidential clause 7", read_pdf(result).pages[0].extract_text())

    def test_wrong_password_raises(self):
        enc = make_encrypted_pdf(password="secret")
        with self.assertRaises(ValueError):
            process_unlock(enc, password="wrong-guess")

    def test_blank_password_raises(self):
        enc = make_encrypted_pdf(password="secret")
        with self.assertRaises(ValueError):
            process_unlock(enc, password="")

    def test_unprotected_pdf_raises_a_clear_error(self):
        with self.assertRaises(ValueError):
            process_unlock(make_pdf(1))

    def test_stamps_producer(self):
        enc = make_encrypted_pdf(password="secret")
        result = process_unlock(enc, password="secret")
        self.assertIn("NilPDF", producer_of(result))

    def test_user_password_alone_is_rejected_when_owner_password_differs(self):
        enc = make_encrypted_pdf_with_owner(user_password="viewonly", owner_password="fullaccess")
        with self.assertRaises(ValueError):
            process_unlock(enc, password="viewonly")

    def test_owner_password_removes_restrictions(self):
        enc = make_encrypted_pdf_with_owner(num_pages=2, user_password="viewonly", owner_password="fullaccess")
        result = process_unlock(enc, password="fullaccess")
        reader = read_pdf(result)
        self.assertFalse(reader.is_encrypted)
        self.assertEqual(len(reader.pages), 2)

    def test_single_password_used_for_both_roles_unlocks_directly(self):
        # NilPDF's own Protect PDF sets the same password as both user and
        # owner, so the common case never hits the owner-password gate.
        enc = make_encrypted_pdf_with_owner(user_password="samepw", owner_password="samepw")
        result = process_unlock(enc, password="samepw")
        self.assertFalse(read_pdf(result).is_encrypted)

    def test_unlocks_nilpdf_protect_output(self):
        protected = process_protect(make_pdf_with_text("Round trip"), "roundtrip-pw")
        result = process_unlock(protected, password="roundtrip-pw")
        reader = read_pdf(result)
        self.assertFalse(reader.is_encrypted)
        self.assertIn("Round trip", reader.pages[0].extract_text())

    def test_supports_common_encryption_algorithms(self):
        for algorithm in ["RC4-40", "RC4-128", "AES-128", "AES-256-R5", "AES-256"]:
            with self.subTest(algorithm=algorithm):
                enc = make_encrypted_pdf_with_owner(user_password="pw", owner_password="pw", algorithm=algorithm)
                result = process_unlock(enc, password="pw")
                self.assertFalse(read_pdf(result).is_encrypted)


# ── Fill & Sign ──────────────────────────────────────────────────────────────

class TestFillAndSign(unittest.TestCase):
    def test_fills_field_only(self):
        result = process_fill_and_sign(make_form_pdf(), {"name_field": "Saqib Khan"}, [], [])
        self.assertEqual(read_pdf(result).get_fields()["name_field"]["/V"], "Saqib Khan")

    def test_adds_text_only_on_plain_pdf(self):
        edits = [{"page": 0, "type": "text", "x": 5, "y": 5, "text": "2026-08-24", "size": 12}]
        result = process_fill_and_sign(make_pdf(1), {}, edits, [])
        self.assertIn("2026-08-24", read_pdf(result).pages[0].extract_text())

    def test_adds_signature_only_on_plain_pdf(self):
        sigs = [{"page": 0, "x": 5, "y": 5, "width": 40, "height": 20, "image": make_signature_png_base64()}]
        result = process_fill_and_sign(make_pdf(1), {}, [], sigs)
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_malformed_text_edit_is_skipped_not_fatal(self):
        edits = [
            {"page": 0, "type": "text", "x": "not-a-number", "y": 5, "text": "bad", "size": 12},
            {"page": 0, "type": "text", "x": 5, "y": 5, "text": "good", "size": 12},
        ]
        result = process_fill_and_sign(make_pdf(1), {}, edits, [])
        self.assertIn("good", read_pdf(result).pages[0].extract_text())

    def test_none_field_value_is_left_blank_not_stringified(self):
        result = process_fill_and_sign(make_form_pdf(), {"name_field": None}, [], [])
        value = read_pdf(result).get_fields()["name_field"]["/V"]
        self.assertNotEqual(value, "None")

    def test_combines_fields_text_and_signature(self):
        edits = [{"page": 0, "type": "text", "x": 5, "y": 5, "text": "Signed on 2026-08-24", "size": 12}]
        sigs = [{"page": 0, "x": 50, "y": 50, "width": 40, "height": 20, "image": make_signature_png_base64()}]
        result = process_fill_and_sign(make_form_pdf(), {"name_field": "Saqib Khan"}, edits, sigs)
        reader = read_pdf(result)
        self.assertEqual(reader.get_fields()["name_field"]["/V"], "Saqib Khan")
        self.assertIn("Signed on 2026-08-24", reader.pages[0].extract_text())

    def test_flatten_removes_form_fields(self):
        result = process_fill_and_sign(make_form_pdf(), {"name_field": "Saqib"}, [], [], flatten=True)
        reader = read_pdf(result)
        self.assertIsNone(reader.get_fields())
        self.assertNotIn("/Annots", reader.pages[0])

    def test_no_flatten_keeps_fields_editable(self):
        result = process_fill_and_sign(make_form_pdf(), {"name_field": "Saqib"}, [], [], flatten=False)
        reader = read_pdf(result)
        self.assertIsNotNone(reader.get_fields())

    def test_field_values_on_pdf_without_acroform_raises(self):
        with self.assertRaises(ValueError):
            process_fill_and_sign(make_pdf(1), {"anything": "value"}, [], [])

    def test_empty_field_values_on_plain_pdf_does_not_raise(self):
        result = process_fill_and_sign(make_pdf(2), {}, [], [])
        self.assertEqual(len(read_pdf(result).pages), 2)

    def test_targets_only_specified_page(self):
        edits = [{"page": 2, "type": "text", "x": 5, "y": 5, "text": "note", "size": 12}]
        result = process_fill_and_sign(make_pdf(3), {}, edits, [])
        reader = read_pdf(result)
        self.assertEqual(len(reader.pages), 3)
        self.assertIn("note", reader.pages[2].extract_text())
        self.assertNotIn("note", reader.pages[0].extract_text())

    def test_invalid_signature_image_is_skipped_not_fatal(self):
        sigs = [{"page": 0, "x": 0, "y": 0, "width": 40, "height": 20, "image": "not-valid-base64!!"}]
        result = process_fill_and_sign(make_pdf(1), {}, [], sigs)
        self.assertEqual(len(read_pdf(result).pages), 1)

    def test_stamps_producer(self):
        result = process_fill_and_sign(make_pdf(1), {}, [], [])
        self.assertIn("NilPDF", producer_of(result))

    def test_wrong_password_raises(self):
        with self.assertRaises(ValueError):
            process_fill_and_sign(make_form_pdf(password="secret"), {}, [], [], password="wrong")

    def test_correct_password_works(self):
        enc = make_form_pdf(password="secret")
        result = process_fill_and_sign(enc, {"name_field": "Saqib"}, [], [], password="secret")
        self.assertEqual(read_pdf(result).get_fields()["name_field"]["/V"], "Saqib")


if __name__ == "__main__":
    unittest.main()


# ── Redaction checker ──────────────────────────────────────────────────────

SECRET = "SECRET-123-45-6789"


def make_line_pdf(draw=None, before=None, text=f"Page 1. SSN {SECRET}"):
    """A 400x300 page with one line of text at (40, 200). `before` paints
    things under the text; `draw` paints things on top of it."""
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(400, 300))
    if before:
        before(c)
    c.setFillColorRGB(0, 0, 0)
    c.drawString(40, 200, text)
    if draw:
        draw(c)
    c.showPage()
    c.drawString(40, 200, "Page 2. nothing sensitive here")
    c.save()
    return buf.getvalue()


def box(r, g, b, x=30, y=190, w=250, h=30, alpha=None):
    def paint(c):
        c.setFillColorRGB(r, g, b)
        if alpha is not None:
            c.setFillAlpha(alpha)
        c.rect(x, y, w, h, fill=1, stroke=0)
    return paint


def check(data, password=""):
    import json
    return json.loads(process_check_redaction(data, password=password))


def with_annotation(data, subtype, **extra):
    from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject
    writer = PdfWriter(clone_from=io.BytesIO(data))
    annot = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject(subtype),
        NameObject("/Rect"): ArrayObject([FloatObject(v) for v in (30, 190, 280, 220)]),
    })
    for k, v in extra.items():
        annot[NameObject("/" + k)] = ArrayObject([FloatObject(x) for x in v])
    writer.add_annotation(page_number=0, annotation=annot)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def make_drawn_pdf(content, xobjects=None, ext_gstates=None, annots=None, size=(400, 300)):
    """A one-page PDF whose drawing instructions are written out by hand, for
    the structures real programs produce and reportlab won't: clips shaped
    like frames, borders drawn as nested rectangles, text used as a stencil.

    The page has one font, /F1 (Helvetica). `xobjects` and `ext_gstates` map
    resource names to dictionaries; `annots` is a list of annotation
    dictionaries."""
    from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject

    def named(mapping, writer):
        return DictionaryObject({NameObject(k): writer._add_object(v) for k, v in mapping.items()})

    writer = PdfWriter()
    page = writer.add_blank_page(*size)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica"),
                             NameObject("/Encoding"): NameObject("/WinAnsiEncoding")})
    resources = DictionaryObject({NameObject("/Font"): named({"/F1": font}, writer)})
    if xobjects:
        resources[NameObject("/XObject")] = named(xobjects, writer)
    if ext_gstates:
        resources[NameObject("/ExtGState")] = named(ext_gstates, writer)
    page[NameObject("/Resources")] = resources
    stream = DecodedStreamObject()
    stream.set_data(content.encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    if annots:
        page[NameObject("/Annots")] = ArrayObject(writer._add_object(a) for a in annots)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def pdf_dict(**entries):
    """A PDF dictionary from keyword arguments: Subtype="/Square" becomes
    /Subtype /Square, and lists become arrays of numbers."""
    from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, NumberObject, TextStringObject
    out = DictionaryObject()
    for key, value in entries.items():
        if isinstance(value, str) and value.startswith("/"):
            value = NameObject(value)
        elif isinstance(value, str):
            value = TextStringObject(value)
        elif isinstance(value, (list, tuple)):
            value = ArrayObject(FloatObject(v) for v in value)
        elif isinstance(value, int):
            value = NumberObject(value)
        elif isinstance(value, float):
            value = FloatObject(value)
        out[NameObject("/" + key)] = value
    return out


def form_xobject(content, bbox=(0, 0, 200, 50), ext_gstates=None):
    """A form XObject with its own resources: the font /F1, and any graphics
    states given."""
    from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject
    form = DecodedStreamObject()
    form.set_data(content.encode("latin-1"))
    form[NameObject("/Type")] = NameObject("/XObject")
    form[NameObject("/Subtype")] = NameObject("/Form")
    form[NameObject("/BBox")] = ArrayObject(FloatObject(v) for v in bbox)
    font = pdf_dict(Type="/Font", Subtype="/Type1", BaseFont="/Helvetica", Encoding="/WinAnsiEncoding")
    resources = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    if ext_gstates:
        resources[NameObject("/ExtGState")] = DictionaryObject({NameObject(k): v for k, v in ext_gstates.items()})
    form[NameObject("/Resources")] = resources
    return form


# The line every hand-drawn page starts from: a label, then the secret in its
# own piece of text at x=100, so a test knows exactly where it is. In 12 pt
# Helvetica, SECRET runs from x=100 to about x=228.
LABEL = "BT /F1 12 Tf 40 200 Td (Name:) Tj ET "
HIDDEN = "BT /F1 12 Tf 100 200 Td (" + SECRET + ") Tj ET "
OVER_SECRET = "95 195 140 20 re "          # a rectangle that covers the secret and nothing else


class TestCheckRedaction(unittest.TestCase):
    """The checker must catch every way text survives under a "redaction", and
    must not cry wolf at ordinary layouts. A false all-clear is the worst
    outcome, so the leak cases are asserted as strictly as the clean ones."""

    # ---- the leaks it exists to catch ----

    def test_black_box_over_text_is_found(self):
        r = check(make_line_pdf(draw=box(0, 0, 0)))
        self.assertTrue(r["hidden_text_found"])
        f = r["findings"][0]
        self.assertEqual((f["kind"], f["page"]), ("covered_text", 1))
        self.assertIn(SECRET, f["text"])
        self.assertIn("black", f["detail"])

    def test_white_out_over_text_is_found(self):
        r = check(make_line_pdf(draw=box(1, 1, 1)))
        self.assertTrue(r["hidden_text_found"])
        self.assertIn(SECRET, r["findings"][0]["text"])
        self.assertIn("white", r["findings"][0]["detail"])

    def test_box_over_only_the_secret_reports_the_secret_not_the_whole_line(self):
        # Covers roughly x 112..236, where the secret sits; "Page 1." is left of it.
        r = check(make_line_pdf(draw=box(0, 0, 0, x=112, w=124)))
        self.assertTrue(r["hidden_text_found"])
        self.assertIn(SECRET, r["findings"][0]["text"])
        self.assertNotIn("Page", r["findings"][0]["text"])

    def test_image_pasted_over_text_is_found(self):
        from PIL import Image
        from reportlab.lib.utils import ImageReader
        patch = ImageReader(Image.new("RGB", (50, 10), "black"))
        r = check(make_line_pdf(draw=lambda c: c.drawImage(patch, 30, 190, width=250, height=30)))
        self.assertTrue(r["hidden_text_found"])
        self.assertIn("image", r["findings"][0]["detail"])

    def test_unapplied_redact_annotation_is_found(self):
        r = check(with_annotation(make_line_pdf(), "/Redact"))
        kinds = {f["kind"] for f in r["findings"]}
        self.assertIn("unapplied_redaction", kinds)
        self.assertIn(SECRET, next(f for f in r["findings"] if f["kind"] == "unapplied_redaction")["text"])

    def test_black_square_annotation_over_text_is_found(self):
        r = check(with_annotation(make_line_pdf(), "/Square", IC=(0, 0, 0), C=(0, 0, 0)))
        self.assertIn("unapplied_redaction", {f["kind"] for f in r["findings"]})

    def test_text_kept_in_an_earlier_saved_version_is_found(self):
        """Incremental saves append, so a secret deleted in a later save stays
        in the file. Here the second save replaces page 1 with harmless text."""
        from pypdf.generic import DecodedStreamObject, NameObject
        original = make_line_pdf()
        writer = PdfWriter(io.BytesIO(original), incremental=True)
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 40 200 Td (Page 1. nothing here now) Tj ET")
        writer.pages[0][NameObject("/Contents")] = writer._add_object(stream)
        out = io.BytesIO()
        writer.write(out)
        data = out.getvalue()
        self.assertGreater(data.count(b"%%EOF"), 1, "fixture must really be an incremental update")
        self.assertNotIn(SECRET, read_pdf(data).pages[0].extract_text())
        r = check(data)
        f = [f for f in r["findings"] if f["kind"] == "earlier_revision"]
        self.assertTrue(f, f"expected an earlier_revision finding, got {r['findings']}")
        self.assertIn(SECRET, f[0]["text"])

    # ---- ordinary layouts it must not flag ----

    def test_plain_text_is_clean(self):
        self.assertFalse(check(make_line_pdf())["hidden_text_found"])

    def test_background_painted_under_text_is_clean(self):
        """Table cells and highlighted rows paint the fill first, text second."""
        self.assertFalse(check(make_line_pdf(before=box(0.9, 0.9, 0.2)))["hidden_text_found"])

    def test_white_text_on_a_dark_bar_is_clean(self):
        """A dark header bar with light text on top is design, not redaction:
        the text is painted after the bar, so it is visible."""
        from reportlab.pdfgen import canvas
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(400, 300))
        c.setFillColorRGB(0, 0, 0)
        c.rect(30, 190, 250, 30, fill=1, stroke=0)
        c.setFillColorRGB(1, 1, 1)
        c.drawString(40, 200, "Quarterly report")
        c.save()
        self.assertFalse(check(buf.getvalue())["hidden_text_found"])

    def test_translucent_highlight_is_clean(self):
        """A highlighter lets the text show through, so nothing is hidden."""
        self.assertFalse(check(make_line_pdf(draw=box(1, 1, 0, alpha=0.35)))["hidden_text_found"])

    def test_box_in_empty_space_is_clean(self):
        self.assertFalse(check(make_line_pdf(draw=box(0, 0, 0, x=40, y=40, w=100, h=30)))["hidden_text_found"])

    def test_nilpdf_redaction_output_is_clean(self):
        """End to end: a file redacted by NilPDF passes NilPDF's own checker."""
        redacted = process_redact(make_line_pdf(), {0: make_flat_page_png_base64(800, 600)})
        self.assertFalse(check(redacted)["hidden_text_found"])

    # ---- plumbing ----

    def test_report_shape(self):
        r = check(make_line_pdf())
        self.assertEqual(r["pages"], 2)
        for key in ("hidden_text_found", "findings", "metadata", "invisible_text_pages", "limitations"):
            self.assertIn(key, r)

    def test_encrypted_pdf_needs_the_password(self):
        enc = make_encrypted_pdf(password="pw")
        with self.assertRaises(ValueError):
            process_check_redaction(enc, password="wrong")
        self.assertEqual(check(enc, password="pw")["pages"], 1)

    def test_file_is_not_modified_or_returned(self):
        """The checker only reads; its output is a JSON report, not a PDF."""
        out = process_check_redaction(make_line_pdf(draw=box(0, 0, 0)))
        self.assertFalse(out.startswith(b"%PDF"))


class TestCheckRedactionOnRealStructures(unittest.TestCase):
    """Each case here is a structure found in real documents that the checker
    once got wrong: a missed redaction from Free Law Project's x-ray test
    files, or an ordinary government PDF it flagged. scripts/evaluate_checker.py
    runs the real files; these pin down the cause of each in a few lines."""

    def check_drawn(self, content, **parts):
        return check(make_drawn_pdf(content, **parts))

    def assert_hidden(self, report, kind, text=SECRET):
        found = [f for f in report["findings"] if f["kind"] == kind and text in f["text"]]
        self.assertTrue(found, f"expected {kind} with {text!r}, got {report['findings']}")
        return found[0]

    def assert_clean(self, report):
        self.assertFalse(report["hidden_text_found"], report["findings"])

    # ---- text in the colour of the box behind it ----

    def test_black_text_on_a_black_box_is_found(self):
        """What "highlighting in black" in a word processor produces: the box
        is drawn first and the text on top of it, both black. Paint order
        says the text is on top; the eye says there is nothing there."""
        f = self.assert_hidden(self.check_drawn(LABEL + "0 g " + OVER_SECRET + "f " + HIDDEN), "same_colour_text")
        self.assertIn("black on a black box", f["detail"])

    def test_white_text_on_a_white_box_is_found(self):
        f = self.assert_hidden(self.check_drawn(LABEL + "1 g " + OVER_SECRET + "f 1 g " + HIDDEN), "same_colour_text")
        self.assertIn("white on a white box", f["detail"])

    def test_readable_text_on_a_box_is_clean(self):
        for label, content in {
            "white on black": "0 g " + OVER_SECRET + "f 1 g " + HIDDEN,
            "black on yellow": "1 1 0 rg " + OVER_SECRET + "f 0 g " + HIDDEN,
            "black on dark grey": "0.3 g " + OVER_SECRET + "f 0 g " + HIDDEN,
            "black on a black box that was whited out first": "0 g " + OVER_SECRET + "f 1 g " + OVER_SECRET + "f 0 g " + HIDDEN,
            "black on a hatched box": "/Pattern cs /P1 scn " + OVER_SECRET + "f 0 g " + HIDDEN,
        }.items():
            with self.subTest(case=label):
                self.assert_clean(self.check_drawn(LABEL + content))

    def test_the_finding_says_where_it_is(self):
        f = self.assert_hidden(self.check_drawn(LABEL + "0 g " + OVER_SECRET + "f " + HIDDEN), "same_colour_text")
        x0, y0, x1, y1 = f["box"]
        self.assertTrue(90 < x0 < 104 and 190 < y0 < 202, f["box"])
        self.assertTrue(215 < x1 < 240 and 205 < y1 < 215, f["box"])

    # ---- clipping ----

    def test_a_shape_clipped_away_from_the_text_is_clean(self):
        """A web page printed to PDF is one page-sized rectangle, clipped to
        the printable area. It doesn't cover the header above that area."""
        clipped = "q 0 0 400 150 re W n 1 g 0 0 400 300 re f Q "
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + clipped))
        self.assert_hidden(self.check_drawn(LABEL + HIDDEN + "1 g 0 0 400 300 re f "), "covered_text")

    def test_a_shape_clipped_onto_the_text_is_found(self):
        self.assert_hidden(self.check_drawn(LABEL + HIDDEN + "q 90 190 150 30 re W n 0 g 0 0 400 300 re f Q "), "covered_text")

    def test_word_table_shading_is_clean(self):
        """Word paints a cell's padding as one rectangle the size of the cell,
        clipped to a frame around the text. Only the frame's outline shows
        that the paint never touches the text."""
        frame = "q 90 190 m 90 220 l 240 220 l 240 190 l 236 190 l 236 216 l 94 216 l 94 190 l h W* n "
        self.assert_clean(self.check_drawn(LABEL + "0.9 g 94 190 142 26 re f 0 g " + HIDDEN
                                           + frame + "0.9 g 90 190 150 30 re f Q "))

    # ---- fill rules ----

    def test_a_border_drawn_as_nested_rectangles_is_clean(self):
        """A double border is four rectangles in one path, alternately
        clockwise and anticlockwise. The winding rule fills two thin rings
        and leaves the middle, where the text is, alone."""
        border = ("0 g 90 190 150 30 re 91 219 148 -28 re 92 192 146 26 re 93 217 144 -24 re f ")
        self.assert_clean(self.check_drawn(LABEL + border + "0 g " + HIDDEN))
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + border))

    def test_an_even_odd_frame_is_clean_and_a_filled_one_is_found(self):
        two = "90 190 150 30 re 94 194 142 22 re "
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + "0 g " + two + "f* "))
        # Both drawn the same way round and filled by the winding rule: solid.
        self.assert_hidden(self.check_drawn(LABEL + HIDDEN + "0 g " + two + "f "), "covered_text")

    # ---- form XObjects ----

    def test_a_box_inside_a_form_is_placed_where_the_form_is_drawn(self):
        """Flattened annotations arrive as a form: a fragment with its own
        coordinates, put on the page by the matrix in force at the time."""
        box = {"/Fm0": form_xobject("0 g 0 0 140 20 re f")}
        self.assert_hidden(self.check_drawn(LABEL + HIDDEN + "q 1 0 0 1 95 195 cm /Fm0 Do Q ", xobjects=box), "covered_text")
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + "q 1 0 0 1 95 40 cm /Fm0 Do Q ", xobjects=box))
        # Read in the form's own coordinates, the box would sit at the page's corner.
        self.assert_clean(self.check_drawn("BT /F1 12 Tf 5 5 Td (" + SECRET + ") Tj ET q 1 0 0 1 95 195 cm /Fm0 Do Q ", xobjects=box))

    def test_text_inside_a_form_is_placed_too(self):
        text = {"/Fm0": form_xobject("BT /F1 12 Tf 5 5 Td (" + SECRET + ") Tj ET")}
        self.assert_hidden(self.check_drawn("q 1 0 0 1 95 195 cm /Fm0 Do Q 0 g " + OVER_SECRET + "f ", xobjects=text), "covered_text")
        self.assert_clean(self.check_drawn("q 1 0 0 1 95 195 cm /Fm0 Do Q 0 g 0 0 140 20 re f ", xobjects=text))

    def test_a_form_is_clipped_to_its_bounding_box(self):
        big = {"/Fm0": form_xobject("0 g 0 0 400 300 re f", bbox=(0, 0, 400, 100))}
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + "/Fm0 Do ", xobjects=big))

    def test_graphics_state_set_inside_a_form_does_not_leak_out(self):
        """The form makes its own little box translucent. That ends with the
        form: the box drawn after it is as solid as ever."""
        translucent = {"/GS0": pdf_dict(Type="/ExtGState", ca=0.3)}
        form = {"/Fm0": form_xobject("/GS0 gs 0 g 0 0 10 10 re f", ext_gstates=translucent)}
        self.assert_hidden(self.check_drawn(LABEL + HIDDEN + "/Fm0 Do 0 g " + OVER_SECRET + "f ", xobjects=form), "covered_text")
        # Set on the page itself, the same state does make the box translucent.
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + "/GS0 gs 0 g " + OVER_SECRET + "f ", ext_gstates=translucent))
        # And a translucent box inside the form hides nothing either.
        see_through = {"/Fm0": form_xobject("/GS0 gs 0 g 0 0 140 20 re f", ext_gstates=translucent)}
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + "q 1 0 0 1 95 195 cm /Fm0 Do Q ", xobjects=see_through))

    # ---- transparency ----

    def test_blend_modes(self):
        gs = {"/GS0": pdf_dict(Type="/ExtGState", BM="/Multiply")}
        # A yellow highlighter multiplies: the text shows through.
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + "/GS0 gs 1 1 0 rg " + OVER_SECRET + "f ", ext_gstates=gs))
        # Multiplying by black gives black: a black highlighter hides it.
        self.assert_hidden(self.check_drawn(LABEL + HIDDEN + "/GS0 gs 0 g " + OVER_SECRET + "f ", ext_gstates=gs), "covered_text")

    def test_a_hatching_pattern_over_text_is_clean(self):
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + "/Pattern cs /P1 scn " + OVER_SECRET + "f "))

    def test_lettering_filled_through_a_text_stencil_is_clean(self):
        """Text mode 7 makes the letters the clip, and what is painted next
        only fills their shapes. It looks like a box over the text and is
        in fact a word."""
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + "q BT /F1 12 Tf 7 Tr 100 200 Td (Web) Tj ET 0 g " + OVER_SECRET + "f Q "))
        # The stencil ends with the saved state: a box after it is a box.
        self.assert_hidden(self.check_drawn(LABEL + HIDDEN + "q BT /F1 12 Tf 7 Tr 100 200 Td (Web) Tj ET Q 0 g "
                                            + OVER_SECRET + "f "), "covered_text")

    # ---- what counts as a cover ----

    def test_a_thick_line_over_text_is_found_and_a_rule_is_not(self):
        marker = "0 G {} w 95 204 m 235 204 l S "
        self.assert_hidden(self.check_drawn(LABEL + HIDDEN + marker.format(14)), "covered_text")
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + marker.format(1)))
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + "0 G 14 w 95 120 m 235 120 l S "))

    def test_a_curved_shape_is_not_a_cover(self):
        circle = "0 g 165 150 m 245 150 245 260 165 260 c 85 260 85 150 165 150 c f "
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + circle))

    def test_a_picture_over_text_is_a_note_not_a_finding(self):
        """Text behind a photograph or a scan is nearly always that picture's
        own text. It is reported as a text layer, the same as invisible OCR
        text, because it may still hold words the picture has blacked out."""
        import random
        from PIL import Image
        from reportlab.lib.utils import ImageReader
        rnd = random.Random(7)
        photo = Image.new("RGB", (60, 12))
        photo.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(60 * 12)])
        r = check(make_line_pdf(draw=lambda c: c.drawImage(ImageReader(photo), 30, 190, width=250, height=30)))
        self.assert_clean(r)
        self.assertEqual(r["invisible_text_pages"], [1])
        # A patch of one flat colour is a redaction box that happens to be an image.
        patch = ImageReader(Image.new("RGB", (60, 12), "white"))
        r = check(make_line_pdf(draw=lambda c: c.drawImage(patch, 30, 190, width=250, height=30)))
        self.assert_hidden(r, "covered_text")
        self.assertIn("an image", r["findings"][0]["detail"])

    # ---- hidden, but nothing is hidden ----

    def test_words_drawn_again_on_top_are_clean(self):
        """A chart program sets a label, blanks it with a white box and sets
        it again; a title with a shadow is drawn twice. The page shows what
        the box covers."""
        again = "BT /F1 14 Tf 98 199 Td (" + SECRET + ") Tj ET "
        self.assert_clean(self.check_drawn(LABEL + HIDDEN + "1 g " + OVER_SECRET + "f 0 g " + again))
        # Different words on top is white-out with something typed over it.
        other = "BT /F1 12 Tf 100 200 Td (see attached) Tj ET "
        self.assert_hidden(self.check_drawn(LABEL + HIDDEN + "1 g " + OVER_SECRET + "f 0 g " + other), "covered_text")

    def test_a_redaction_tools_own_labels_are_clean(self):
        for label in ("REDACTED", "Privileged", "Confidential", "FILED UNDER SEAL", "XXXXXXXXXX", "Name Redacted"):
            with self.subTest(label=label):
                content = LABEL + "0 g " + OVER_SECRET + "f BT /F1 12 Tf 100 200 Td (" + label + ") Tj ET "
                self.assert_clean(self.check_drawn(content))

    def test_a_date_stamped_in_every_box_is_clean_but_one_hidden_date_is_found(self):
        def boxed_date(y, date):
            return f"0 g 95 {y - 5} 140 20 re f BT /F1 12 Tf 100 {y} Td ({date}) Tj ET "
        self.assert_clean(self.check_drawn(boxed_date(200, "03/23/2019") + boxed_date(150, "03/23/2019") + boxed_date(100, "03/23/2019")))
        # One hidden date could be a date of birth.
        self.assert_hidden(self.check_drawn(boxed_date(200, "03/23/1984")), "same_colour_text", "03/23/1984")
        # Three different dates aren't a stamp.
        r = self.check_drawn(boxed_date(200, "03/23/1984") + boxed_date(150, "11/02/1979") + boxed_date(100, "07/14/1991"))
        self.assertEqual(len(r["findings"]), 3, r["findings"])

    def test_a_box_over_spaces_or_punctuation_is_clean(self):
        self.assert_clean(self.check_drawn(LABEL + "BT /F1 12 Tf 100 200 Td (a ,  b) Tj ET 0 g 104 195 10 20 re f "))

    # ---- positions ----

    def test_a_box_over_one_word_in_a_line_reports_that_word(self):
        """One line, three pieces of text placed by the file, with kerning in
        the first. The box is over the middle piece only. Estimating
        positions from an average width along the line used to drag
        neighbouring words into the report, or flag them instead."""
        line = ("BT /F1 12 Tf 1 0 0 1 40 200 Tm [(The cl) 30 (aimant is)] TJ 1 0 0 1 150 200 Tm (" + SECRET
                + ") Tj 1 0 0 1 290 200 Tm (of Leeds) Tj ET ")
        f = self.assert_hidden(self.check_drawn(line + "0 g 146 195 136 20 re f "), "covered_text")
        self.assertEqual(f["text"], SECRET)
        f = self.assert_hidden(self.check_drawn(line + "0 g 286 195 60 20 re f "), "covered_text", "of Leeds")
        self.assertEqual(f["text"], "of Leeds")
        self.assert_clean(self.check_drawn(line + "0 g 350 195 30 20 re f "))

    def test_kerning_inside_one_piece_of_text_moves_what_follows(self):
        """A TJ operator can push part of its text a long way along the line,
        which is how some programs set tabs and columns. The name here is
        drawn 72 points further right than the label's width suggests."""
        tabbed = "BT /F1 12 Tf 40 200 Td [(Name:) -6000 (" + SECRET + ")] TJ ET "
        # "Name:" ends at about x=71, so the secret starts near x=143.
        f = self.assert_hidden(self.check_drawn(tabbed + "0 g 140 195 130 20 re f "), "covered_text")
        self.assertEqual(f["text"], SECRET)
        # A box where the secret would be without the kerning covers nothing.
        self.assert_clean(self.check_drawn(tabbed + "0 g 74 195 60 20 re f "))

    def test_character_widths_come_from_the_font(self):
        """Twenty narrow letters and twenty wide ones are far from the same
        length. A box over where an average would put the end of the narrow
        word covers nothing."""
        word = "il" * 10
        narrow = "BT /F1 12 Tf 40 200 Td (" + word + ") Tj ET "
        self.assert_clean(self.check_drawn(narrow + "0 g 100 195 60 20 re f "))
        self.assert_hidden(self.check_drawn(narrow + "0 g 38 195 60 20 re f "), "covered_text", word)

    # ---- annotations ----

    def test_white_out_with_a_square_annotation_is_found(self):
        """The way a typo gets "corrected": a white square annotation over
        the words, and new ones typed on top. The annotation can be moved."""
        square = pdf_dict(Type="/Annot", Subtype="/Square", Rect=[95, 195, 235, 215], IC=[1, 1, 1], C=[1, 1, 1], F=4)
        r = self.check_drawn(LABEL + HIDDEN, annots=[square])
        f = self.assert_hidden(r, "unapplied_redaction")
        self.assertIn("white square annotation", f["detail"])

    def test_annotations_that_hide_nothing_are_clean(self):
        cases = {
            "a filled square over empty space": pdf_dict(Type="/Annot", Subtype="/Square", Rect=[95, 40, 235, 60], IC=[1, 1, 1]),
            "an outline with no fill": pdf_dict(Type="/Annot", Subtype="/Square", Rect=[95, 195, 235, 215], C=[1, 0, 0]),
            "a translucent square": pdf_dict(Type="/Annot", Subtype="/Square", Rect=[95, 195, 235, 215], IC=[1, 1, 0], CA=0.4),
            "a hidden annotation": pdf_dict(Type="/Annot", Subtype="/Square", Rect=[95, 195, 235, 215], IC=[1, 1, 1], F=2),
            "a yellow highlight": pdf_dict(Type="/Annot", Subtype="/Highlight", Rect=[95, 195, 235, 215], C=[1, 1, 0]),
        }
        for label, annot in cases.items():
            with self.subTest(case=label):
                self.assert_clean(self.check_drawn(LABEL + HIDDEN, annots=[annot]))

    # ---- earlier saved versions ----

    def test_a_page_re_encoded_by_a_later_save_is_clean(self):
        """A later save often rewrites a page's fonts and content without
        changing a word. The same text then extracts in different pieces,
        and nothing was removed."""
        from pypdf.generic import DecodedStreamObject, NameObject
        original = make_drawn_pdf("BT /F1 12 Tf 40 200 Td (Stat) Tj 200 0 Td (ement of the claim) Tj ET")
        writer = PdfWriter(io.BytesIO(original), incremental=True)
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 40 200 Td (Statement of the claim) Tj ET")
        writer.pages[0][NameObject("/Contents")] = writer._add_object(stream)
        out = io.BytesIO()
        writer.write(out)
        self.assertGreater(out.getvalue().count(b"%%EOF"), 1)
        self.assert_clean(check(out.getvalue()))

    def earlier_version(self, first, then):
        """A file saved twice: `first` is the page's content in the first
        save, `then` in the second, which is appended to the file."""
        from pypdf.generic import DecodedStreamObject, NameObject
        writer = PdfWriter(io.BytesIO(make_drawn_pdf(first)), incremental=True)
        stream = DecodedStreamObject()
        stream.set_data(then.encode("latin-1"))
        writer.pages[0][NameObject("/Contents")] = writer._add_object(stream)
        out = io.BytesIO()
        writer.write(out)
        self.assertGreater(out.getvalue().count(b"%%EOF"), 1, "fixture must really be an incremental update")
        return check(out.getvalue())

    def test_the_same_words_in_a_different_order_were_not_removed(self):
        """Seen in scanned documents whose text layer a later save rewrote:
        the pieces come out interleaved differently, so "alphabeta" is
        nowhere in the new text even as part of a longer word. But the page
        has exactly the letters it had."""
        before = "BT /F1 12 Tf 1 0 0 1 40 200 Tm (alphabeta) Tj 1 0 0 1 200 200 Tm (gamma) Tj ET"
        after = ("BT /F1 12 Tf 1 0 0 1 40 200 Tm (alp) Tj 1 0 0 1 100 200 Tm (gamma) Tj "
                 "1 0 0 1 200 200 Tm (habeta) Tj ET")
        self.assert_clean(self.earlier_version(before, after))

    def test_removed_words_are_reported_without_the_ones_that_were_only_split(self):
        """The second save removes one phrase. The first save also happens to
        have "Statement" in two pieces, which must not be reported as two
        removed words."""
        before = ("BT /F1 12 Tf 1 0 0 1 40 200 Tm (Stat) Tj 1 0 0 1 240 200 Tm (ement of the claim) Tj "
                  "1 0 0 1 40 150 Tm (Witness: Okonkwo) Tj ET")
        after = "BT /F1 12 Tf 1 0 0 1 40 200 Tm (Statement of the claim) Tj ET"
        r = self.earlier_version(before, after)
        found = [f for f in r["findings"] if f["kind"] == "earlier_revision"]
        self.assertEqual(len(found), 1, r["findings"])
        self.assertEqual(found[0]["text"].split(), ["Okonkwo", "Witness:"])

    # ---- text that can't be read ----

    def test_undecodable_text_is_skipped(self):
        """A font with no usable character map comes out as glyph names, at
        positions that mean nothing."""
        from core import pdf_engine as e
        points = [(100 + 3 * i, 200) for i in range(15)]
        texts = [(1, "/i0/i0/i0/i0/i0", points, (0.0, 0.0, 0.0), False, 12.0)]
        cover = (2, (90, 190, 250, 215), "shape", (0.0, 0.0, 0.0), True, ())
        self.assertEqual(e._text_findings(texts, [cover], 1)[0], [])
        readable = [(1, "fifteen letters", points, (0.0, 0.0, 0.0), False, 12.0)]
        self.assertEqual(len(e._text_findings(readable, [cover], 1)[0]), 1)



# ── What real documents carry besides their pages ─────────────────────────
#
# Every case below was found by running the tools on 268 PDFs nobody here
# made (court filings, pypdf's sample files, 200 US government documents) and
# looking at what came out.

def make_document(pages=3, with_image=False):
    """A document with what real ones have besides pages: bookmarks, a title
    and author, a form field, page labels and a language."""
    from pypdf.generic import NameObject, TextStringObject
    from reportlab.pdfgen import canvas as rl_canvas
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(612, 792), pageCompression=0 if with_image else 1)
    for n in range(pages):
        c.setFont("Helvetica", 12)
        c.drawString(72, 720, f"Body of page {n + 1}")
        if n == 0:
            c.acroForm.textfield(name="name_field", x=150, y=600, width=200, height=20, value="")
        if with_image:
            for k in range(400):                      # compressible content
                c.drawString(72, 700 - (k % 50) * 12, "filler " * 12)
        c.showPage()
    c.save()
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(buf.getvalue())))
    for n in range(pages):
        writer.add_outline_item(f"Chapter {n + 1}", n)
    writer.add_metadata({"/Title": "Annual report", "/Author": "Jane Roe", "/Company": "RoeCo Holdings"})
    writer.set_page_label(0, pages - 1, style="/r")
    writer._root_object[NameObject("/Lang")] = TextStringObject("en-GB")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def document_facts(data, password=None):
    reader = read_pdf(data)
    if reader.is_encrypted:
        reader.decrypt(password or "")

    def titles(items):
        out = []
        for item in items:
            out += titles(item) if isinstance(item, list) else [item.title]
        return out
    meta = reader.metadata or {}
    return {
        "bookmarks": titles(reader.outline),
        "fields": sorted((reader.get_fields() or {}).keys()),
        "title": meta.get("/Title"),
        "author": meta.get("/Author"),
        "labels": reader.page_labels,
        "language": reader.trailer["/Root"].get("/Lang"),
    }


class TestToolsKeepTheDocument(unittest.TestCase):
    """A tool that stamps a page number has no business removing the
    bookmarks. Every one of these used to copy the pages and nothing else."""

    WHOLE = {
        "bookmarks": ["Chapter 1", "Chapter 2", "Chapter 3"], "fields": ["name_field"],
        "title": "Annual report", "author": "Jane Roe", "labels": ["i", "ii", "iii"], "language": "en-GB",
    }

    def test_fixture_has_everything(self):
        self.assertEqual(document_facts(make_document()), self.WHOLE)

    def test_whole_document_tools_keep_bookmarks_fields_title_labels_and_language(self):
        doc = make_document()
        sig = {"page": 0, "x": 50, "y": 50, "width": 80, "height": 30, "image": make_signature_png_base64()}
        note = {"page": 0, "type": "text", "x": 60, "y": 100, "text": "note", "size": 12}
        tools = {
            "rotate": lambda: process_rotate(doc, 90, []),
            "watermark": lambda: process_watermark(doc, "DRAFT", 0.3),
            "page numbers": lambda: process_add_page_numbers(doc, "bottom-center", 1),
            "footer": lambda: process_add_footer(doc),
            "edit": lambda: process_edit(doc, [note]),
            "sign": lambda: process_sign(doc, [sig]),
            "fill form": lambda: process_fill_form(doc, {"name_field": "Ada"}),
            "fill and sign": lambda: process_fill_and_sign(doc, {"name_field": "Ada"}, [note], [sig]),
            "compress": lambda: process_compress(make_document(with_image=True)),
        }
        for name, run in tools.items():
            with self.subTest(tool=name):
                self.assertEqual(document_facts(run()), self.WHOLE)

    def test_compress_fixture_really_is_rewritten(self):
        """Otherwise the compress case above passes by returning its input."""
        doc = make_document(with_image=True)
        self.assertLess(len(process_compress(doc)), len(doc))

    def test_protect_and_unlock_keep_them_too(self):
        protected = process_protect(make_document(), "pw")
        self.assertEqual(document_facts(protected, "pw"), self.WHOLE)
        self.assertEqual(document_facts(process_unlock(protected, password="pw")), self.WHOLE)

    def test_taking_pages_out_keeps_the_bookmarks_of_the_pages_kept(self):
        doc = make_document()
        self.assertEqual(document_facts(process_remove_pages(doc, [0]))["bookmarks"], ["Chapter 2", "Chapter 3"])
        self.assertEqual(document_facts(process_split(doc, [1]))["bookmarks"], ["Chapter 2"])
        with zipfile.ZipFile(io.BytesIO(process_split_ranges(doc, [[0], [1, 2]]))) as z:
            self.assertEqual(document_facts(z.read("split_part_2.pdf"))["bookmarks"], ["Chapter 2", "Chapter 3"])

    def test_reordering_keeps_every_bookmark_pointing_at_its_page(self):
        result = process_reorder(make_document(), [2, 0, 1])
        reader = read_pdf(result)
        self.assertEqual([p.extract_text().strip() for p in reader.pages],
                         ["Body of page 3", "Body of page 1", "Body of page 2"])
        where = {item.title: reader.get_destination_page_number(item) for item in reader.outline}
        self.assertEqual(where, {"Chapter 3": 0, "Chapter 1": 1, "Chapter 2": 2})

    def test_a_page_asked_for_twice_still_appears_twice(self):
        self.assertEqual(len(read_pdf(process_split(make_document(), [0, 0, 1])).pages), 3)


# ── Stamps, notes and signatures on rotated, cropped and offset pages ─────

def make_framed_page(rotate=0, mediabox=(0, 0, 612, 792), cropbox=None):
    """One page with a rotation, a media box and optionally a crop box."""
    from pypdf.generic import ArrayObject, FloatObject, NameObject, NumberObject
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/MediaBox")] = ArrayObject(FloatObject(v) for v in mediabox)
    if cropbox:
        page[NameObject("/CropBox")] = ArrayObject(FloatObject(v) for v in cropbox)
    if rotate:
        page[NameObject("/Rotate")] = NumberObject(rotate)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def stamped_text(data, needle):
    """Where `needle` starts and which way it runs, in the page's own
    coordinates: ((x, y), (dx, dy))."""
    found = []

    def visit(text, cm, tm, _font, _size):
        if needle in text and not found:
            origin = (tm[4] * cm[0] + tm[5] * cm[2] + cm[4], tm[4] * cm[1] + tm[5] * cm[3] + cm[5])
            along = (tm[0] * cm[0] + tm[1] * cm[2], tm[0] * cm[1] + tm[1] * cm[3])
            scale = (along[0] ** 2 + along[1] ** 2) ** 0.5 or 1.0
            found.append((origin, (round(along[0] / scale, 3), round(along[1] / scale, 3))))
    read_pdf(data).pages[0].extract_text(visitor_text=visit)
    assert found, f"{needle!r} is not on the page"
    return found[0]


def stamped_image_box(data):
    """The box the last image drawn on the page covers, in the page's own
    coordinates: (x0, y0, x1, y1)."""
    boxes = []

    def before(op, _args, cm, _tm):
        if op == b"Do":
            corners = [(cm[4], cm[5]), (cm[0] + cm[4], cm[1] + cm[5]),
                       (cm[2] + cm[4], cm[3] + cm[5]), (cm[0] + cm[2] + cm[4], cm[1] + cm[3] + cm[5])]
            xs, ys = [c[0] for c in corners], [c[1] for c in corners]
            boxes.append((min(xs), min(ys), max(xs), max(ys)))
    read_pdf(data).pages[0].extract_text(visitor_operand_before=before)
    assert boxes, "no image was drawn on the page"
    return boxes[-1]


# Each case: the page, its size as a viewer shows it, and how to turn a point
# in the page's own coordinates into one measured from the bottom-left corner
# of the page as shown. Written out by hand per case, and checked against a
# real renderer, so it does not share a mistake with the code under test.
FRAMES = {
    "plain":            (dict(), (612, 792), lambda x, y: (x, y), lambda dx, dy: (dx, dy)),
    "rotated 90":       (dict(rotate=90), (792, 612), lambda x, y: (y, 612 - x), lambda dx, dy: (dy, -dx)),
    "rotated 180":      (dict(rotate=180), (612, 792), lambda x, y: (612 - x, 792 - y), lambda dx, dy: (-dx, -dy)),
    "rotated 270":      (dict(rotate=270), (792, 612), lambda x, y: (792 - y, x), lambda dx, dy: (-dy, dx)),
    "media box offset": (dict(mediabox=(100, 200, 712, 992)), (612, 792), lambda x, y: (x - 100, y - 200), lambda dx, dy: (dx, dy)),
    "cropped":          (dict(cropbox=(50, 100, 400, 500)), (350, 400), lambda x, y: (x - 50, y - 100), lambda dx, dy: (dx, dy)),
    "cropped, rotated": (dict(cropbox=(50, 100, 400, 500), rotate=90), (400, 350), lambda x, y: (y - 100, 400 - x), lambda dx, dy: (dy, -dx)),
}


class TestPlacementOnThePageAsDisplayed(unittest.TestCase):
    """About one real document in ten has a rotated page (a landscape table,
    a scan), and others are cropped or don't start at 0,0. The browser
    measures where the visitor clicked on the page as displayed; the engine
    used to draw at those numbers in the page's own coordinates, which put
    page numbers halfway up the side and signatures off the edge."""

    def assert_near(self, got, want, tolerance=1.0, msg=None):
        for g, w in zip(got, want):
            self.assertAlmostEqual(g, w, delta=tolerance, msg=f"{msg}: got {got}, want {want}")

    def test_page_number_sits_at_the_bottom_centre_of_what_is_shown(self):
        for name, (shape, (width, _height), shown, turned) in FRAMES.items():
            with self.subTest(page=name):
                result = process_add_page_numbers(make_framed_page(**shape), "bottom-center", 7)
                origin, along = stamped_text(result, "7")
                self.assert_near(shown(*origin), (width / 2, 28), tolerance=6, msg=name)
                self.assertEqual(turned(*along), (1.0, 0.0), f"{name}: the number must read upright")

    def test_page_number_in_a_corner(self):
        for name, (shape, (width, height), shown, _turned) in FRAMES.items():
            with self.subTest(page=name):
                result = process_add_page_numbers(make_framed_page(**shape), "top-left", 7)
                self.assert_near(shown(*stamped_text(result, "7")[0]), (28, height - 28), msg=name)

    def test_note_lands_where_the_visitor_clicked(self):
        for name, (shape, (_width, height), shown, turned) in FRAMES.items():
            with self.subTest(page=name):
                note = {"page": 0, "type": "text", "x": 40, "y": height - 60, "text": "NOTE", "size": 18}
                for run in (lambda: process_edit(make_framed_page(**shape), [note]),
                            lambda: process_fill_and_sign(make_framed_page(**shape), {}, [note], [])):
                    origin, along = stamped_text(run(), "NOTE")
                    self.assert_near(shown(*origin), (40, height - 60), msg=name)
                    self.assertEqual(turned(*along), (1.0, 0.0), f"{name}: the note must read upright")

    def test_signature_lands_where_the_visitor_dropped_it(self):
        for name, (shape, (width, _height), shown, _turned) in FRAMES.items():
            with self.subTest(page=name):
                sig = {"page": 0, "x": width - 200, "y": 40, "width": 160, "height": 50,
                       "image": make_signature_png_base64()}
                for run in (lambda: process_sign(make_framed_page(**shape), [sig]),
                            lambda: process_fill_and_sign(make_framed_page(**shape), {}, [], [sig])):
                    x0, y0, x1, y1 = stamped_image_box(run())
                    corners = [shown(x, y) for x in (x0, x1) for y in (y0, y1)]
                    got = (min(c[0] for c in corners), min(c[1] for c in corners),
                           max(c[0] for c in corners), max(c[1] for c in corners))
                    self.assert_near(got, (width - 200, 40, width - 40, 90), msg=name)

    def test_watermark_is_centred_and_rises_left_to_right(self):
        for name, (shape, (width, height), shown, turned) in FRAMES.items():
            with self.subTest(page=name):
                origin, along = stamped_text(process_watermark(make_framed_page(**shape), "DRAFT", 0.3), "DRAFT")
                du, dv = turned(*along)
                self.assertAlmostEqual(du, 0.707, delta=0.01, msg=name)
                self.assertAlmostEqual(dv, 0.707, delta=0.01, msg=name)
                u, v = shown(*origin)
                self.assertLess(u, width / 2, f"{name}: starts left of centre")
                self.assertLess(v, height / 2, f"{name}: starts below centre")
                # The start and the centre lie on one 45-degree line.
                self.assertAlmostEqual((width / 2 - u) - (height / 2 - v), 0, delta=12, msg=name)

    def test_footer_credit_sits_at_the_bottom_of_what_is_shown(self):
        for name, (shape, (width, _height), shown, turned) in FRAMES.items():
            with self.subTest(page=name):
                origin, along = stamped_text(process_add_footer(make_framed_page(**shape)), "NilPDF")
                u, v = shown(*origin)
                self.assertAlmostEqual(v, 10, delta=1, msg=name)
                self.assertLess(u, width / 2, name)
                self.assertGreater(u, 0, name)
                self.assertEqual(turned(*along), (1.0, 0.0), name)

    def test_redacted_page_keeps_the_shape_it_was_shown_in(self):
        """The image is the page as the browser drew it. Giving the new page
        the media box's shape squashed landscape pages into portrait."""
        for name, (shape, size, _shown, _turned) in FRAMES.items():
            with self.subTest(page=name):
                image = make_flat_page_png_base64(int(size[0]), int(size[1]))
                page = read_pdf(process_redact(make_framed_page(**shape), {0: image})).pages[0]
                self.assertEqual((float(page.mediabox.width), float(page.mediabox.height)), size)
                self.assertEqual(page.rotation, 0)

    def test_rotation_inherited_from_the_page_tree_counts(self):
        """Many producers set /Rotate once on the parent, not on each page."""
        from pypdf.generic import NameObject, NumberObject
        reader = read_pdf(make_framed_page())
        writer = PdfWriter(clone_from=reader)
        writer._root_object["/Pages"].get_object()[NameObject("/Rotate")] = NumberObject(90)
        self.assertNotIn("/Rotate", writer.pages[0], "fixture: rotation must come from the parent")
        out = io.BytesIO()
        writer.write(out)
        result = process_add_page_numbers(out.getvalue(), "bottom-center", 7)
        _shape, (width, _h), shown, _t = FRAMES["rotated 90"]
        self.assert_near(shown(*stamped_text(result, "7")[0]), (width / 2, 28), tolerance=6)


# ── Remove Metadata, everywhere metadata is kept ─────────────────────────

def make_commented_document():
    """A document as a reviewer leaves it: a comment carrying their name, XMP
    metadata on a page as well as on the document, the editing program's
    private data, a custom property and the file identifier it was first
    saved with."""
    from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject,
                               TextStringObject)
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_document())))
    page = writer.pages[0]

    def xmp(who, compressed=False):
        stream = DecodedStreamObject()
        stream.set_data(f'<?xpacket begin=""?><x:xmpmeta><dc:creator>{who}</dc:creator></x:xmpmeta>'.encode())
        stream[NameObject("/Type")] = NameObject("/Metadata")
        stream[NameObject("/Subtype")] = NameObject("/XML")
        return writer._add_object(stream.flate_encode() if compressed else stream)

    writer._root_object[NameObject("/Metadata")] = xmp("Jane Roe")
    page[NameObject("/Metadata")] = xmp("Scanner Operator Sam", compressed=True)
    page[NameObject("/PieceInfo")] = DictionaryObject({NameObject("/Illustrator"): DictionaryObject(
        {NameObject("/Private"): TextStringObject("C:\\Users\\jroe\\draft.ai")})})
    page[NameObject("/LastModified")] = TextStringObject("D:20240102030405Z")
    comment = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Text"),
        NameObject("/Rect"): ArrayObject(FloatObject(v) for v in (100, 700, 120, 720)),
        NameObject("/Contents"): TextStringObject("Check this figure"),
        NameObject("/T"): TextStringObject("Richard Reviewer"),
        NameObject("/M"): TextStringObject("D:20240102030405Z"),
        NameObject("/CreationDate"): TextStringObject("D:20240102030405Z"),
    })
    annots = page.get("/Annots") or ArrayObject()
    annots.append(writer._add_object(comment))
    page[NameObject("/Annots")] = annots
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class TestAnonymizeEverywhere(unittest.TestCase):
    """The page says this "erases all hidden identity data". It cleared the
    document's properties and left, in real files, the names of the people
    who wrote comments, XMP metadata on pages and images, and the editing
    program's private data."""

    LEAKS = (b"Richard Reviewer", b"Scanner Operator Sam", b"Jane Roe", b"jroe", b"RoeCo Holdings",
             b"20240102030405")

    def setUp(self):
        self.original = make_commented_document()
        self.result = process_anonymize(self.original)

    def uncompressed(self, data):
        """Every byte of the file, plus every stream in it inflated whether or
        not anything still says it is compressed, so a name can't hide in a
        stream that was unlinked but left behind."""
        import re
        import zlib
        out = [data]
        for body in re.findall(rb"stream\r?\n(.*?)\r?\n?endstream", data, re.S):
            try:
                out.append(zlib.decompress(body))
            except zlib.error:
                pass
        return b"\n".join(out)

    def test_fixture_carries_every_leak(self):
        everything = self.uncompressed(self.original)
        for leak in self.LEAKS:
            self.assertIn(leak, everything)

    def test_nothing_identifying_is_left_anywhere_in_the_file(self):
        everything = self.uncompressed(self.result)
        for leak in self.LEAKS:
            with self.subTest(leak=leak):
                self.assertNotIn(leak, everything)

    def test_the_file_identifier_is_not_carried_over(self):
        """It is the same in every copy saved from one original, which ties
        an anonymised copy back to it."""
        before = read_pdf(self.original).trailer["/ID"]
        self.assertEqual(read_pdf(process_rotate(self.original, 90, [])).trailer["/ID"][0], before[0],
                         "fixture: an ordinary tool carries the identifier over")
        after = read_pdf(self.result).trailer.get("/ID")
        self.assertTrue(after is None or after[0] != before[0])

    def test_the_comment_itself_and_the_form_field_name_stay(self):
        reader = read_pdf(self.result)
        comments = [a.get_object() for a in reader.pages[0]["/Annots"] if a.get_object().get("/Subtype") == "/Text"]
        self.assertEqual([c["/Contents"] for c in comments], ["Check this figure"])
        self.assertEqual(sorted(reader.get_fields()), ["name_field"], "a field's /T is its name, not an author")

    def test_bookmarks_and_page_labels_are_not_metadata(self):
        facts = document_facts(self.result)
        self.assertEqual(facts["bookmarks"], ["Chapter 1", "Chapter 2", "Chapter 3"])
        self.assertEqual(facts["labels"], ["i", "ii", "iii"])

    def test_the_report_names_what_was_removed(self):
        import json
        import core.pdf_engine as engine
        seen = []
        real = engine._post_progress
        engine._post_progress = lambda _id, _pct, msg: seen.append(msg)
        try:
            process_anonymize(self.original)
        finally:
            engine._post_progress = real
        stats = json.loads(next(m for m in seen if m.startswith("__STATS__:"))[len("__STATS__:"):])
        for label in ("Title", "Author", "Custom document properties", "Embedded XMP metadata",
                      "Comment author names", "Editing-program data", "Edit timestamps"):
            self.assertIn(label, stats["removedFields"])
        self.assertEqual(stats["removedCount"], len(stats["removedFields"]))


# ── Pages that can't be read, and files only a strict reader rejects ──────

def make_pdf_with_unreadable_page(draw=None):
    """make_line_pdf(), with its second page's content stored in an encoding
    no reader here supports, so that page cannot be read at all."""
    from pypdf.generic import NameObject, StreamObject
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_line_pdf(draw=draw))))
    stream = StreamObject()
    stream._data = b"not something anyone can decode"
    stream[NameObject("/Filter")] = NameObject("/NoSuchFilter")
    writer.pages[1][NameObject("/Contents")] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class TestUnreadablePages(unittest.TestCase):
    def two_pages(self, heavy_instructions=400):
        """Light pages, then a last page holding many drawing instructions."""
        from pypdf.generic import DecodedStreamObject, NameObject
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_line_pdf())))
        heavy = writer.add_blank_page(width=400, height=300)
        stream = DecodedStreamObject()
        stream.set_data(b"0 0 m 1 1 l S\n" * heavy_instructions + b"BT /F1 12 Tf 40 200 Td (Heavy page) Tj ET")
        heavy[NameObject("/Contents")] = writer._add_object(stream)
        heavy[NameObject("/Resources")] = writer.pages[0]["/Resources"]
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()

    def with_budget(self, budget):
        import core.pdf_engine as engine
        real = engine._PARSING_BUDGET
        engine._PARSING_BUDGET = budget
        self.addCleanup(setattr, engine, "_PARSING_BUDGET", real)

    def test_checker_says_which_pages_it_could_not_read(self):
        """It used to skip them silently, so a page nobody had looked at
        counted towards "no hidden text found"."""
        self.with_budget(300)
        data = self.two_pages()
        last = len(read_pdf(data).pages)
        report = check(data)
        self.assertEqual(report["unchecked_pages"], [last])
        self.assertEqual(report["pages"], last)

    def test_a_page_in_an_unsupported_encoding_is_unchecked_not_clean(self):
        report = check(make_pdf_with_unreadable_page())
        self.assertEqual(report["unchecked_pages"], [2])
        self.assertFalse(report["hidden_text_found"])

    def test_findings_on_other_pages_are_still_reported(self):
        report = check(make_pdf_with_unreadable_page(draw=box(0, 0, 0)))
        self.assertTrue(report["hidden_text_found"])
        self.assertEqual(report["unchecked_pages"], [2])

    def test_checker_reports_no_unchecked_pages_when_it_read_them_all(self):
        self.assertEqual(check(self.two_pages())["unchecked_pages"], [])

    def test_extract_text_keeps_the_pages_it_could_read(self):
        """One unreadable page used to lose the whole document."""
        self.with_budget(300)
        text = process_extract_text(self.two_pages()).decode()
        self.assertIn("SSN", text)
        last = len(read_pdf(self.two_pages()).pages)
        self.assertIn(f"--- Page {last} ---\n(This page could not be read.)", text)

    def test_extract_text_fails_when_no_page_could_be_read(self):
        self.with_budget(3)
        with self.assertRaises(ValueError):
            process_extract_text(make_drawn_pdf("BT /F1 12 Tf 40 200 Td (Only page) Tj ET"))

    def test_a_page_past_pypdfs_default_limit_is_still_read(self):
        """A real government PDF has a map page with over two million drawing
        instructions, pypdf's default limit. This page has 2.4 million."""
        data = self.two_pages(heavy_instructions=400_000)
        self.assertEqual(check(data)["unchecked_pages"], [])
        self.assertIn("Heavy page", process_extract_text(data).decode())

    def test_the_limit_is_restored_after_each_call(self):
        from pypdf import get_configuration
        before = get_configuration().stream_parsing_work_maximum_count
        process_extract_text(make_line_pdf())
        self.assertEqual(get_configuration().stream_parsing_work_maximum_count, before)

    def test_every_tool_runs_with_the_raised_limit(self):
        import core.pdf_engine as engine
        from pypdf import get_configuration
        seen = {}
        probe = engine._with_reading_limits(lambda: get_configuration().stream_parsing_work_maximum_count)
        self.assertEqual(probe(), engine._PARSING_BUDGET)
        for name in dir(engine):
            if name.startswith("process_"):
                seen[name] = hasattr(getattr(engine, name), "__wrapped__")
        self.assertGreater(len(seen), 20)
        self.assertEqual([n for n, wrapped in seen.items() if not wrapped], [])


class TestLenientOpening(unittest.TestCase):
    def test_a_bookmark_with_a_malformed_destination_does_not_stop_a_merge(self):
        """From a real government PDF: one bookmark's destination has a number
        where its type should be. Viewers shrug; a strict reader raised while
        the bookmarks were being copied, so Merge and Fill & Sign failed."""
        from pypdf.generic import ArrayObject, FloatObject, NameObject, NullObject, NumberObject
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_document())))
        first = writer._root_object["/Outlines"]["/First"].get_object()
        del first["/A"]
        first[NameObject("/Dest")] = ArrayObject([NullObject(), FloatObject(0.0), FloatObject(0.0), NumberObject(1)])
        out = io.BytesIO()
        writer.write(out)
        broken = out.getvalue()
        with self.assertRaises(Exception, msg="fixture: a strict reader must reject this"):
            strict = PdfWriter()
            strict.append(PdfReader(io.BytesIO(broken), strict=True))
        self.assertEqual(len(read_pdf(process_merge([broken, broken])).pages), 6)
        note = {"page": 0, "type": "text", "x": 60, "y": 100, "text": "note", "size": 12}
        self.assertEqual(len(read_pdf(process_fill_and_sign(broken, {}, [note], [])).pages), 3)


# ── Form values, as a browser reports them ───────────────────────────────

def make_full_form_pdf(rotate=0):
    """One page with every kind of field: a text box, a ticked and an empty
    tick box, a radio group with its first option chosen, a drop-down set to
    "B", a list box that takes several choices, and a button to press."""
    from pypdf.generic import NameObject, NumberObject
    from reportlab.pdfgen import canvas as rl_canvas
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(612, 792))
    form = c.acroForm
    form.textfield(name="name", x=100, y=700, width=200, height=20, value="")
    form.checkbox(name="cb_ticked", x=100, y=650, checked=True, buttonStyle="check")
    form.checkbox(name="cb_empty", x=100, y=620, checked=False, buttonStyle="check")
    form.radio(name="grp", value="optA", x=100, y=580, selected=True)
    form.radio(name="grp", value="optB", x=140, y=580, selected=False)
    form.choice(name="dd", value="B", options=["A", "B", "C"], x=100, y=540, width=100, height=20)
    form.listbox(name="lb", value=["B"], options=["A", "B", "C"], x=100, y=440, width=100, height=60,
                 fieldFlags="multiSelect")
    c.showPage()
    c.save()
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(buf.getvalue())))
    if rotate:
        writer.pages[0][NameObject("/Rotate")] = NumberObject(rotate)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def form_state(data):
    """Each field's value as the file stores it. Tick boxes and radio buttons
    are given as the state every one of their widgets shows."""
    state = {}
    for ref in read_pdf(data).pages[0]["/Annots"]:
        widget = ref.get_object()
        parent = widget["/Parent"].get_object() if "/Parent" in widget else {}
        name = str(widget.get("/T") or parent.get("/T"))
        if widget.get("/FT", parent.get("/FT")) == "/Btn":
            state.setdefault(name, []).append(str(widget.get("/AS")))
        else:
            value = widget.get("/V", parent.get("/V"))
            if int(widget.get("/Ff", parent.get("/Ff", 0))) & (1 << 21):      # takes several choices
                value = value if isinstance(value, list) else [value]
                state[name] = [str(v) for v in value]
            else:
                state[name] = str(value)
    return state


UNTOUCHED_FORM = {"name": "", "cb_ticked": ["/Yes"], "cb_empty": ["/Off"], "grp": ["/optA", "/Off"],
                  "dd": "B", "lb": ["B"]}


class TestFormValuesFromABrowser(unittest.TestCase):
    """The page shows a form with pdf.js and sends back what pdf.js told it:
    "Yes" for a ticked box where the PDF says "/Yes", and a list for a
    drop-down. Filling in only a name used to untick every box, clear every
    radio group, and fail outright on any form with a drop-down."""

    AS_PDFJS_REPORTS_IT = {"name": "", "cb_ticked": "Yes", "cb_empty": "Off", "grp": "optA", "dd": ["B"], "lb": ["B"]}

    def filled(self, values, flatten=False):
        return form_state(process_fill_form(make_full_form_pdf(), values, flatten))

    def test_fixture(self):
        self.assertEqual(form_state(make_full_form_pdf()), UNTOUCHED_FORM)

    def test_typing_a_name_changes_nothing_else(self):
        self.assertEqual(self.filled({**self.AS_PDFJS_REPORTS_IT, "name": "Ada"}), {**UNTOUCHED_FORM, "name": "Ada"})

    def test_ticking_and_unticking(self):
        got = self.filled({**self.AS_PDFJS_REPORTS_IT, "cb_ticked": "Off", "cb_empty": "Yes"})
        self.assertEqual((got["cb_ticked"], got["cb_empty"]), (["/Off"], ["/Yes"]))

    def test_choosing_the_other_radio_button(self):
        self.assertEqual(self.filled({**self.AS_PDFJS_REPORTS_IT, "grp": "optB"})["grp"], ["/Off", "/optB"])

    def test_names_with_their_slash_still_work(self):
        got = self.filled({"cb_empty": "/Yes", "cb_ticked": "/Off", "grp": "/optB"})
        self.assertEqual((got["cb_ticked"], got["cb_empty"], got["grp"]), (["/Off"], ["/Yes"], ["/Off", "/optB"]))

    def test_true_and_false_tick_and_untick(self):
        got = self.filled({"cb_empty": True, "cb_ticked": False})
        self.assertEqual((got["cb_ticked"], got["cb_empty"]), (["/Off"], ["/Yes"]))

    def test_a_drop_down_takes_a_string_or_a_one_item_list(self):
        self.assertEqual(self.filled({"dd": "C"})["dd"], "C")
        self.assertEqual(self.filled({"dd": ["C"]})["dd"], "C")
        self.assertEqual(self.filled({"dd": []})["dd"], "")

    def test_a_list_box_keeps_every_choice(self):
        self.assertEqual(self.filled({"lb": ["A", "C"]})["lb"], ["A", "C"])

    def test_a_field_the_form_does_not_have_is_ignored(self):
        self.assertEqual(self.filled({"no_such_field": "x"}), UNTOUCHED_FORM)

    def test_flattening_a_form_with_every_kind_of_field_works(self):
        result = process_fill_form(make_full_form_pdf(), {**self.AS_PDFJS_REPORTS_IT, "name": "Ada"}, True)
        reader = read_pdf(result)
        self.assertIsNone(reader.get_fields())
        self.assertIn("Ada", reader.pages[0].extract_text())

    def test_fill_and_sign_takes_the_same_values(self):
        result = process_fill_and_sign(make_full_form_pdf(), {**self.AS_PDFJS_REPORTS_IT, "name": "Ada"}, [], [])
        self.assertEqual(form_state(result), {**UNTOUCHED_FORM, "name": "Ada"})

    def test_a_button_to_press_is_left_alone(self):
        from pypdf.generic import NameObject, NumberObject
        writer = PdfWriter(clone_from=read_pdf(make_full_form_pdf()))
        for ref in writer.pages[0]["/Annots"]:
            widget = ref.get_object()
            if widget.get("/T") == "cb_empty":
                widget[NameObject("/Ff")] = NumberObject(1 << 16)        # now a push button
        out = io.BytesIO()
        writer.write(out)
        got = form_state(process_fill_form(out.getvalue(), {"cb_empty": "/Yes", "name": "Ada"}))
        self.assertEqual((got["cb_empty"], got["name"]), (["/Off"], "Ada"))


class TestCompressOnRestrictedFiles(unittest.TestCase):
    def owner_locked(self):
        """Encrypted only to restrict printing and copying: it opens without
        a password, as about one government PDF in twenty does."""
        writer = PdfWriter(clone_from=read_pdf(make_pdf(1)))
        writer.encrypt(user_password="", owner_password="owner")
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()

    def test_only_a_file_that_needs_a_password_must_be_rewritten(self):
        """Five of the 266 real PDFs measured came back larger because being
        encrypted at all was taken to mean "needs a password"."""
        import core.pdf_engine as engine
        original = self.owner_locked()
        self.assertTrue(read_pdf(original).is_encrypted)
        self.assertFalse(engine._needs_password(original))
        self.assertTrue(engine._needs_password(make_encrypted_pdf(password="x")))
        self.assertFalse(engine._needs_password(make_pdf(1)))
        self.assertLessEqual(len(process_compress(original)), len(original))

    def test_identical_objects_are_stored_once(self):
        """The same logo on every page, embedded once per page."""
        from PIL import Image
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen import canvas as rl_canvas
        import random
        rnd = random.Random(7)
        noise = Image.frombytes("RGB", (120, 120), bytes(rnd.randrange(256) for _ in range(120 * 120 * 3)))
        buf = io.BytesIO()
        c = rl_canvas.Canvas(buf)
        jpeg = io.BytesIO()
        noise.save(jpeg, "JPEG", quality=90)
        one_page = None
        writer = PdfWriter()
        for _ in range(6):                      # six separate copies of one image
            page_buf = io.BytesIO()
            c = rl_canvas.Canvas(page_buf)
            c.drawImage(ImageReader(io.BytesIO(jpeg.getvalue())), 72, 500, 120, 120)
            c.showPage()
            c.save()
            one_page = page_buf.getvalue()
            writer.append(PdfReader(io.BytesIO(one_page)))
        out = io.BytesIO()
        writer.write(out)
        original = out.getvalue()
        result = process_compress(original)
        self.assertLess(len(result), len(original) * 0.5, "five of the six copies should be gone")
        self.assertEqual(len(read_pdf(result).pages), 6)
        self.assertEqual(sum(len(p.images) for p in read_pdf(result).pages), 6)



# ── Repair on damaged files ────────────────────────────────────────────────
# The files are written by hand so each test can cut them exactly where a
# real download or a bad disk would: before the page list, inside a page's
# text, before the last page.

def _stream_object(data, extra=b""):
    return b"<< /Length %d%s >>\nstream\n" % (len(data), extra) + data + b"\nendstream"


def _page_object(contents, media_box=True):
    box = b" /MediaBox [0 0 300 300]" if media_box else b""
    return b"<< /Type /Page /Parent 2 0 R%s /Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (box, contents)


_FONT = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"


def _says(text):
    return _stream_object(b"BT /F1 12 Tf 20 150 Td (%s) Tj ET" % text.encode())


def raw_pdf(objects):
    """A PDF with `objects` written in the order given, [(number, body)], and a
    correct cross-reference table. Returns (bytes, {number: offset})."""
    out, offsets = bytearray(b"%PDF-1.7\n"), {}
    for number, body in objects:
        offsets[number] = len(out)
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    table, size = len(out), max(offsets) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    for number in range(1, size):
        out += (b"%010d 00000 n \n" % offsets[number]) if number in offsets else b"0000000000 65535 f \n"
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, table)
    return bytes(out), offsets


_CATALOG = b"<< /Type /Catalog /Pages 2 0 R >>"
_PAGE_LIST = b"<< /Type /Pages /Kids [11 0 R 21 0 R 31 0 R] /Count 3 >>"


def repair(data, password=""):
    """(output bytes, the counts the page is told)."""
    import core.pdf_engine as engine
    import json
    captured = []
    original = engine._post_progress
    engine._post_progress = lambda status_id, pct, msg: captured.append(msg)
    try:
        out = process_repair(data, status_id="t", password=password)
    finally:
        engine._post_progress = original
    (stats,) = [json.loads(m[len("__STATS__:"):]) for m in captured if m.startswith("__STATS__:")]
    return out, stats


def page_texts(data):
    return [p.extract_text().strip() for p in read_pdf(data).pages]


class TestRepairDamagedFiles(unittest.TestCase):
    def test_pages_are_found_when_the_page_list_was_cut_off(self):
        data, at = raw_pdf([(3, _FONT),
                            (10, _says("page one")), (11, _page_object(10)),
                            (20, _says("page two")), (21, _page_object(20)),
                            (30, _says("page three")), (31, _page_object(30, media_box=False)),
                            (2, _PAGE_LIST), (1, _CATALOG)])
        out, stats = repair(data[:at[2]])
        self.assertEqual(page_texts(out), ["page one", "page two", "page three"])
        self.assertEqual((stats["recovered"], stats["incomplete"]), (3, 0))
        self.assertFalse(stats["total_known"], "with the page list gone, there may have been more pages")
        # Page three lost the size it had; it takes its neighbours'.
        self.assertEqual([float(v) for v in read_pdf(out).pages[2].mediabox], [0, 0, 300, 300])

    def test_missing_pages_are_counted(self):
        data, at = raw_pdf([(1, _CATALOG), (2, _PAGE_LIST), (3, _FONT),
                            (10, _says("page one")), (11, _page_object(10)),
                            (20, _says("page two")), (21, _page_object(20)),
                            (30, _says("page three")), (31, _page_object(30))])
        out, stats = repair(data[:at[30]])
        self.assertEqual(page_texts(out), ["page one", "page two"])
        self.assertEqual(stats, {"recovered": 2, "incomplete": 0, "missing": 1, "total": 3,
                                 "total_known": True, "cut_off": True})

    def test_part_of_the_text_survives_a_cut_through_it(self):
        import zlib
        lines = b"BT /F1 8 Tf 20 290 Td " + b"".join(
            b"(line %d %d) Tj 0 -2 Td " % (i, i * 7919 % 100003) for i in range(400)) + b"ET"
        packed = zlib.compress(lines)
        data, at = raw_pdf([(1, _CATALOG), (2, b"<< /Type /Pages /Kids [11 0 R] /Count 1 >>"), (3, _FONT),
                            (11, _page_object(10)),
                            (10, _stream_object(packed, b" /Filter /FlateDecode"))])
        out, stats = repair(data[:at[10] + len(packed) // 2])
        self.assertIn("line 0 ", page_texts(out)[0])
        self.assertNotIn("line 399 ", page_texts(out)[0])
        # Reported as damaged, not as a page that came through whole.
        self.assertEqual(stats, {"recovered": 0, "incomplete": 1, "missing": 0, "total": 1,
                                 "total_known": True, "cut_off": True})

    def test_pages_packed_in_an_object_stream_are_found(self):
        import zlib
        packed = [(2, _PAGE_LIST.replace(b" 31 0 R", b"").replace(b"/Count 3", b"/Count 2")),
                  (3, _FONT), (11, _page_object(10)), (21, _page_object(20)), (1, _CATALOG)]
        header, body = b"", b""
        for number, obj in packed:
            header += b"%d %d " % (number, len(body))
            body += obj + b"\n"
        payload = zlib.compress(header + body)
        container = _stream_object(payload, b" /Type /ObjStm /N %d /First %d /Filter /FlateDecode"
                                   % (len(packed), len(header)))
        data, at = raw_pdf([(10, _says("page one")), (20, _says("page two")), (40, container), (50, _says("x"))])
        out, stats = repair(data[:at[50]])            # no cross-reference at all
        self.assertEqual(page_texts(out), ["page one", "page two"])
        self.assertEqual(stats["recovered"], 2)

    def test_an_encrypted_file_that_lost_its_end(self):
        writer = PdfWriter()
        for text in ("first", "second"):
            writer.add_page(PdfReader(io.BytesIO(make_pdf_with_text(text))).pages[0])
        writer.encrypt("pw", algorithm="AES-256")
        buf = io.BytesIO()
        writer.write(buf)
        cut = buf.getvalue()[:buf.getvalue().rfind(b"\nxref")]
        with self.assertRaisesRegex(ValueError, "Incorrect password"):
            process_repair(cut, password="wrong")
        out, stats = repair(cut, password="pw")
        self.assertEqual(page_texts(out), ["first", "second"])
        self.assertEqual(stats["recovered"], 2)

    def test_an_intact_file_keeps_its_bookmarks_and_title(self):
        out = process_repair(make_document(3))
        reader = read_pdf(out)
        self.assertEqual(len(reader.pages), 3)
        self.assertEqual(len(reader.outline), len(read_pdf(make_document(3)).outline))
        self.assertEqual(reader.metadata.title, read_pdf(make_document(3)).metadata.title)

    def test_a_file_with_nothing_left_says_so(self):
        for data in (b"%PDF-1.7\n" + bytes(range(256)) * 20, b"not a pdf at all", b""):
            with self.subTest(data=data[:12]), self.assertRaisesRegex(ValueError, "No readable pages"):
                process_repair(data)

    def test_a_damaged_file_full_of_false_object_headers(self):
        """Text that merely looks like objects must not stop the repair."""
        data, at = raw_pdf([(1, _CATALOG), (2, b"<< /Type /Pages /Kids [11 0 R] /Count 1 >>"), (3, _FONT),
                            (10, _says("5 0 obj endobj stream 99999999999 0 obj")), (11, _page_object(10))])
        out, stats = repair(data[:data.rfind(b"xref\n0 ")])
        self.assertEqual(page_texts(out), ["5 0 obj endobj stream 99999999999 0 obj"])
        self.assertEqual(stats["recovered"], 1)


class TestRepairDoesNotOverclaim(unittest.TestCase):
    def test_a_lost_object_is_not_filled_in_by_the_new_index(self):
        """The rebuilt cross-reference took the next free number, which was the
        number of the page's lost content: the page "had" it and passed."""
        data, at = raw_pdf([(1, _CATALOG), (2, b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>"), (3, _FONT),
                            (4, _page_object(5)), (5, _says("gone"))])
        with self.assertRaisesRegex(ValueError, "No readable pages"):
            process_repair(data[:at[5]])

    def test_content_that_cannot_be_unpacked_is_not_called_recovered(self):
        """As when a file was encrypted and the key was in the lost part:
        pypdf hands back nothing, without an error."""
        noise = bytes((i * 73 + 41) % 256 for i in range(200))
        data, at = raw_pdf([(1, _CATALOG), (2, b"<< /Type /Pages /Kids [11 0 R] /Count 1 >>"), (3, _FONT),
                            (10, _stream_object(noise, b" /Filter /FlateDecode")), (11, _page_object(10))])
        with self.assertRaisesRegex(ValueError, "No readable pages"):
            process_repair(data[:data.rfind(b"xref\n0 ")])

    def test_a_stream_whose_length_was_kept_in_a_lost_object(self):
        content = b"BT /F1 12 Tf 20 150 Td (still here) Tj ET"
        data, at = raw_pdf([(1, _CATALOG), (2, b"<< /Type /Pages /Kids [11 0 R] /Count 1 >>"), (3, _FONT),
                            (11, _page_object(10)),
                            (10, b"<< /Length 12 0 R >>\nstream\n" + content + b"\nendstream"),
                            (12, str(len(content)).encode())])
        out, stats = repair(data[:at[12]])
        self.assertEqual(page_texts(out), ["still here"])
        self.assertEqual(stats["recovered"], 1)

    def test_something_missing_deep_inside_a_page_is_noticed(self):
        """A font two levels down, inside a form drawn on the page."""
        form = _stream_object(b"BT /F9 12 Tf (x) Tj ET",
                              b" /Type /XObject /Subtype /Form /BBox [0 0 9 9] /Resources << /Font << /F9 30 0 R >> >>")
        page = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Contents 10 0 R "
                b"/Resources << /XObject << /Fm 20 0 R >> >> >>")
        data, at = raw_pdf([(1, _CATALOG), (2, b"<< /Type /Pages /Kids [11 0 R] /Count 1 >>"),
                            (10, _stream_object(b"/Fm Do")), (11, page), (20, form), (30, _FONT)])
        _, stats = repair(data[:at[30]])
        self.assertEqual((stats["recovered"], stats["incomplete"]), (0, 1))


class TestRepairScanTime(unittest.TestCase):
    def test_many_headers_that_never_close(self):
        """Quadratic, this took minutes; linear, well under a second."""
        import time
        data = b"%PDF-1.7\n" + b"1 0 obj\n<< " * 200_000 + b">> endobj"
        start = time.monotonic()
        with self.assertRaisesRegex(ValueError, "No readable pages"):
            process_repair(data)
        self.assertLess(time.monotonic() - start, 30)


class TestBulkFailures(unittest.TestCase):
    def test_the_files_that_failed_are_named(self):
        import core.pdf_engine as engine
        import json
        captured = []
        original = engine._post_progress
        engine._post_progress = lambda status_id, pct, msg: captured.append(msg)
        try:
            process_bulk("COMPRESS", ["good.pdf", "bad.pdf"], [make_pdf(1), b"not a pdf"], status_id="t")
        finally:
            engine._post_progress = original
        stats = json.loads([m for m in captured if m.startswith("__STATS__:")][-1][len("__STATS__:"):])
        self.assertEqual(stats, {"succeeded": 1, "failed": ["bad.pdf"]})
