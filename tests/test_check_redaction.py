"""Account and routing numbers are blacked out on check photos."""
import io
import os

import pytest
from PIL import Image

from treasurer import ai, checks, redact
from treasurer.db import connect

B = ai.Box


def photo(fmt="JPEG", size=(1000, 500), exif_gps=False):
    """A white 'check' with a dark number line along the bottom (y 0.85-0.92)."""
    img = Image.new("RGB", size, "white")
    px = img.load()
    w, h = size
    for x in range(int(w * 0.05), int(w * 0.95)):
        for y in range(int(h * 0.85), int(h * 0.92)):
            px[x, y] = (40, 40, 40) if x % 7 else (255, 255, 255)
    buf = io.BytesIO()
    kw = {}
    if exif_gps:
        exif = Image.Exif()
        exif[0x010F] = "PhoneMaker"          # Make
        exif[0x8825] = {1: "N", 2: (30.0, 50.0, 0.0)}   # GPS
        kw["exif"] = exif
    img.save(buf, fmt, **kw)
    return buf.getvalue()


ONE_CHECK = ai.NumberLocations(checks=[ai.CheckRegion(check=B(x0=0.02, y0=0.05, x1=0.98, y1=0.97),
                                                      micr=B(x0=0.1, y0=0.86, x1=0.9, y1=0.91))])


@pytest.fixture
def claude_on(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(ai, "read_checks", lambda data, mime: ai.CheckPhoto(checks=[
        ai.CheckItem(payer="Mary Smith", amount=50, date="2026-11-01", check_number="12", memo=None)]))
    monkeypatch.setattr(ai, "locate_bank_numbers", lambda jpeg: ONE_CHECK)


def number_line_is_black(path):
    img = Image.open(path).convert("L")
    w, h = img.size
    px = img.load()
    for x in range(int(w * 0.05), int(w * 0.95), 5):
        for y in range(int(h * 0.85), int(h * 0.92), 3):
            if px[x, y] > 40:
                return False
    return True


def stored(app, conn, batch_id):
    name = conn.execute("SELECT stored_name FROM check_batches WHERE id=?", (batch_id,)).fetchone()[0]
    return os.path.join(app.config["RECEIPTS_DIR"], name)


def test_new_photo_is_blacked_out_and_metadata_removed(app, claude_on):
    conn = connect(app.config["DATABASE"])
    data = photo(exif_gps=True)
    assert Image.open(io.BytesIO(data)).getexif()
    r = checks.add_batch(conn, app.config["RECEIPTS_DIR"], "IMG_1.jpg", data, "2026-11-02", "uploaded")
    assert r["checks"] == 1 and r["redacted"] == redact.DONE
    path = stored(app, conn, r["batch_id"])
    assert number_line_is_black(path)
    img = Image.open(path)
    assert not img.getexif() and "exif" not in img.info
    # The top of the check (name, amount) is untouched
    assert img.convert("L").getpixel((500, 100)) > 200
    # Only the blacked-out copy is on disk
    assert os.listdir(app.config["RECEIPTS_DIR"]) == [os.path.basename(path)]


def test_heic_photo_is_read_and_converted(app, claude_on, monkeypatch):
    pillow_heif = pytest.importorskip("pillow_heif")
    pillow_heif.register_heif_opener()
    buf = io.BytesIO()
    Image.open(io.BytesIO(photo())).save(buf, "HEIF")
    seen = {}

    def read(data, mime):
        seen["mime"] = mime
        return ai.CheckPhoto(checks=[])
    monkeypatch.setattr(ai, "read_checks", read)
    conn = connect(app.config["DATABASE"])
    r = checks.add_batch(conn, app.config["RECEIPTS_DIR"], "IMG_2.HEIC", buf.getvalue(), "2026-11-02", "emailed")
    assert seen["mime"] == "image/jpeg"
    path = stored(app, conn, r["batch_id"])
    assert path.endswith(".jpg") and number_line_is_black(path)


def test_digits_still_visible_get_a_second_pass(app, claude_on, monkeypatch):
    # First look misses the number line; the check afterwards finds it
    monkeypatch.setattr(ai, "locate_bank_numbers", lambda jpeg: ai.NumberLocations(
        checks=[ai.CheckRegion(check=B(x0=0.02, y0=0.05, x1=0.98, y1=0.97), micr=None)]))
    answers = [ai.RedactionCheck(numbers_visible=True, remaining=[B(x0=0.04, y0=0.84, x1=0.96, y1=0.93)]),
               ai.RedactionCheck(numbers_visible=False, remaining=[])]
    monkeypatch.setattr(ai, "verify_redacted", lambda jpeg: answers.pop(0))
    conn = connect(app.config["DATABASE"])
    r = checks.add_batch(conn, app.config["RECEIPTS_DIR"], "c.jpg", photo(), "2026-11-02", "uploaded")
    assert r["redacted"] == redact.DONE
    assert number_line_is_black(stored(app, conn, r["batch_id"]))


def test_unconfirmed_photo_is_covered_and_flagged(app, claude_on, client, monkeypatch):
    monkeypatch.setattr(ai, "verify_redacted", lambda jpeg: ai.RedactionCheck(numbers_visible=True, remaining=[]))
    conn = connect(app.config["DATABASE"])
    r = checks.add_batch(conn, app.config["RECEIPTS_DIR"], "c.png", photo("PNG"), "2026-11-02", "uploaded")
    assert r["redacted"] == redact.NEEDS_REVIEW
    path = stored(app, conn, r["batch_id"])
    assert number_line_is_black(path)   # bottom quarter blacked out as a fallback
    page = client.get("/checks").get_data(as_text=True)
    assert "check the photo" in page and "try blacking out again" in page


def test_existing_photos_are_backfilled(app, monkeypatch):
    # Photo saved before this feature (or while Claude was off): kept as-is, waiting
    conn = connect(app.config["DATABASE"])
    r = checks.add_batch(conn, app.config["RECEIPTS_DIR"], "old.jpg", photo(exif_gps=True), "2026-10-01", "uploaded")
    assert r["redacted"] is None
    old = stored(app, conn, r["batch_id"])
    assert not number_line_is_black(old)
    assert redact.backfill(conn, app.config["RECEIPTS_DIR"]) == 0   # Claude still off
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(ai, "locate_bank_numbers", lambda jpeg: ONE_CHECK)
    assert redact.backfill(conn, app.config["RECEIPTS_DIR"]) == 1
    new = stored(app, conn, r["batch_id"])
    assert new != old and not os.path.exists(old)
    assert number_line_is_black(new) and not Image.open(new).getexif()
    assert redact.pending_count(conn) == 0
    assert redact.backfill(conn, app.config["RECEIPTS_DIR"]) == 0


def test_backfill_gives_up_after_repeated_errors(app, monkeypatch):
    conn = connect(app.config["DATABASE"])
    r = checks.add_batch(conn, app.config["RECEIPTS_DIR"], "old.jpg", photo(), "2026-10-01", "uploaded")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")

    def boom(jpeg):
        raise ai.AIError("Rate limited")
    monkeypatch.setattr(ai, "locate_bank_numbers", boom)
    for _ in range(redact.MAX_ATTEMPTS):
        redact.backfill(conn, app.config["RECEIPTS_DIR"])
    row = conn.execute("SELECT redacted, redaction_note FROM check_batches WHERE id=?", (r["batch_id"],)).fetchone()
    assert row["redacted"] == redact.NEEDS_REVIEW and "Rate limited" in row["redaction_note"]
    assert redact.backfill(conn, app.config["RECEIPTS_DIR"]) == 0


def test_multi_page_pdf_scan(app, claude_on):
    pages = [Image.open(io.BytesIO(photo())) for _ in range(2)]
    buf = io.BytesIO()
    pages[0].save(buf, "PDF", save_all=True, append_images=pages[1:])
    conn = connect(app.config["DATABASE"])
    r = checks.add_batch(conn, app.config["RECEIPTS_DIR"], "scan.pdf", buf.getvalue(), "2026-11-02", "uploaded")
    assert r["redacted"] == redact.DONE
    path = stored(app, conn, r["batch_id"])
    assert path.endswith(".pdf")
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(path)
    assert len(pdf) == 2
    for i in range(2):
        img = pdf[i].render(scale=1).to_pil()
        tmp = path + f".{i}.png"
        img.save(tmp)
        assert number_line_is_black(tmp)


def test_sideways_check_band_runs_vertically():
    loc = ai.NumberLocations(checks=[ai.CheckRegion(check=B(x0=0.1, y0=0.0, x1=0.5, y1=1.0),
                                                    micr=B(x0=0.42, y0=0.1, x1=0.46, y1=0.9))])
    (x0, y0, x1, y1), = redact.bands(loc, 1000, 1000)
    assert y0 <= 0 and y1 >= 1000 and x0 < 420 and x1 > 460 and x1 - x0 < 150
