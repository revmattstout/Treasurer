"""Black out bank account and routing numbers on photos of checks.

Every check carries a line of magnetic-ink numbers along its bottom edge: the
routing number, the writer's account number and the check number. Those are
all someone needs to draft money from the account, so they're painted over
before a photo is saved:

  1. The photo is opened (HEIC from iPhones too), turned upright, and saved
     without its hidden metadata (which can include where it was taken).
  2. Claude finds each check and its number line. A solid black band is
     painted across the check over that line, with room to spare.
  3. Claude looks again at the blacked-out photo. If digits still show, those
     spots are blacked out too and it checks once more. If it still can't
     confirm, the bottom quarter of each check is blacked out and the photo is
     marked for the treasurer to look at.

Only the blacked-out version is kept. Photos already on file are done a few at
a time by the background jobs (backfill).
"""
import io
import logging
import os

from . import ai

log = logging.getLogger("treasurer.redact")

MAX_EDGE = 2400        # stored photo, long edge in pixels
AI_EDGE = 1568         # copy sent to Claude
MAX_PDF_PAGES = 10
MAX_ATTEMPTS = 3       # give up retrying after this many failed tries

# check_batches.redacted
PENDING, NEEDS_REVIEW, DONE = None, 0, 1


class RedactError(Exception):
    pass


def _pil():
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    return Image, ImageOps


def load_pages(data, mime):
    """The photo (or each PDF page) as upright RGB images with no metadata."""
    Image, ImageOps = _pil()
    pages = []
    try:
        if mime == "application/pdf":
            import pypdfium2 as pdfium
            pdf = pdfium.PdfDocument(data)
            for i in range(min(len(pdf), MAX_PDF_PAGES)):
                pages.append(pdf[i].render(scale=2).to_pil().convert("RGB"))
        else:
            img = Image.open(io.BytesIO(data))
            img = ImageOps.exif_transpose(img)
            pages.append(img.convert("RGB"))
    except Exception as e:
        raise RedactError(f"couldn't open the file ({e.__class__.__name__})")
    out = []
    for p in pages:
        if max(p.size) > MAX_EDGE:
            p = p.copy()
            p.thumbnail((MAX_EDGE, MAX_EDGE))
        # A fresh image carries no EXIF/GPS or other metadata
        clean = Image.new("RGB", p.size)
        clean.paste(p)
        out.append(clean)
    if not out:
        raise RedactError("the file has no pages")
    return out


def _jpeg(img, quality=85):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _for_ai(img):
    small = img.copy()
    small.thumbnail((AI_EDGE, AI_EDGE))
    return _jpeg(small, 80)


def encode(pages):
    """(bytes, extension): one JPEG, or a PDF for several pages."""
    if len(pages) == 1:
        return _jpeg(pages[0]), ".jpg"
    buf = io.BytesIO()
    pages[0].save(buf, "PDF", save_all=True, append_images=pages[1:], resolution=144)
    return buf.getvalue(), ".pdf"


def _px(box, w, h):
    x0, x1 = sorted((box.x0, box.x1))
    y0, y1 = sorted((box.y0, box.y1))
    clamp = lambda v: min(max(v, 0.0), 1.0)
    return clamp(x0) * w, clamp(y0) * h, clamp(x1) * w, clamp(y1) * h


def bands(loc, w, h):
    """Rectangles (in pixels) to paint black for what Claude located."""
    rects = []
    for c in loc.checks:
        cx0, cy0, cx1, cy1 = _px(c.check, w, h)
        cw, ch = max(cx1 - cx0, 1), max(cy1 - cy0, 1)
        if c.micr is None:
            continue
        mx0, my0, mx1, my1 = _px(c.micr, w, h)
        if (mx1 - mx0) >= (my1 - my0):
            # Number line runs across: black out the full width of the check
            pad = max((my1 - my0) * 0.6, ch * 0.04, 6)
            rects.append((min(cx0, mx0) - 4, my0 - pad, max(cx1, mx1) + 4, my1 + pad))
        else:
            # Check is turned sideways: the line runs up and down
            pad = max((mx1 - mx0) * 0.6, cw * 0.04, 6)
            rects.append((mx0 - pad, min(cy0, my0) - 4, mx1 + pad, max(cy1, my1) + 4))
    for b in loc.other:
        rects.append(_padded(b, w, h))
    return rects


def _padded(b, w, h):
    x0, y0, x1, y1 = _px(b, w, h)
    pad = max(min(w, h) * 0.015, 6)
    return x0 - pad, y0 - pad, x1 + pad, y1 + pad


def _bottom_quarter(loc, w, h):
    rects = []
    for c in loc.checks:
        x0, y0, x1, y1 = _px(c.check, w, h)
        rects.append((x0 - 4, y1 - (y1 - y0) * 0.27, x1 + 4, y1 + 4))
    return rects


def _paint(img, rects):
    from PIL import ImageDraw
    d = ImageDraw.Draw(img)
    w, h = img.size
    for x0, y0, x1, y1 in rects:
        d.rectangle([max(0, int(x0)), max(0, int(y0)), min(w, int(x1 + 1)), min(h, int(y1 + 1))], fill="black")


def redact_page(img):
    """Black out the bank numbers on one image, in place.
    Returns (confirmed, note)."""
    w, h = img.size
    loc = ai.locate_bank_numbers(_for_ai(img))
    _paint(img, bands(loc, w, h))
    for _ in range(2):
        v = ai.verify_redacted(_for_ai(img))
        if not v.numbers_visible:
            found = loc.checks or loc.other
            return True, None if found else "no account numbers found"
        rects = [_padded(b, w, h) for b in v.remaining]
        if not rects:
            break
        _paint(img, rects)
    # Couldn't confirm: cover the bottom of each check as a fallback
    _paint(img, _bottom_quarter(loc, w, h))
    return False, "Couldn't confirm every account number is covered. Look at the photo, and delete it if any show."


def redact(data, mime):
    """Returns (bytes, extension, redacted_status, note) for the file to keep.
    Raises RedactError if the file can't be opened, ai.AIError if Claude fails."""
    pages = load_pages(data, mime)
    confirmed, notes = True, []
    for p in pages:
        ok, note = redact_page(p)
        confirmed = confirmed and ok
        if note and note not in notes:
            notes.append(note)
    out, ext = encode(pages)
    return out, ext, DONE if confirmed else NEEDS_REVIEW, "; ".join(notes) or None


def readable(data, mime):
    """(bytes, mime) Claude can read: HEIC and others converted to JPEG.
    Falls back to the original when the file can't be opened."""
    if mime in ("image/jpeg", "image/png", "image/webp", "image/gif", "application/pdf"):
        return data, mime
    try:
        pages = load_pages(data, mime)
    except RedactError:
        return data, mime
    out, ext = encode(pages)
    return out, "image/jpeg" if ext == ".jpg" else "application/pdf"


def _replace_file(folder, old_name, data, ext):
    import uuid
    new_name = f"{uuid.uuid4().hex}{ext}"
    path = os.path.join(folder, new_name)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return new_name


def _remove(folder, name):
    try:
        os.remove(os.path.join(folder, name))
    except (FileNotFoundError, TypeError):
        pass


def redact_batch(conn, folder, batch_id):
    """Black out one stored check photo. Returns the new status, or None if it
    has to wait (Claude off or a temporary error)."""
    from .receipts import mime_for
    b = conn.execute("SELECT * FROM check_batches WHERE id=?", (batch_id,)).fetchone()
    if not b:
        return None
    path = os.path.join(folder, b["stored_name"])
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        conn.execute("UPDATE check_batches SET redacted=?, redaction_note=? WHERE id=?",
                     (DONE, "photo no longer on file", batch_id))
        conn.commit()
        return DONE
    if not ai.enabled():
        return None
    try:
        out, ext, status, note = redact(data, mime_for(b["stored_name"]) or "image/jpeg")
    except RedactError as e:
        conn.execute("UPDATE check_batches SET redacted=?, redaction_note=? WHERE id=?",
                     (NEEDS_REVIEW, f"Couldn't black out the account numbers: {e}. "
                                    "Look at the photo, and delete it if they show.", batch_id))
        conn.commit()
        return NEEDS_REVIEW
    except ai.AIError as e:
        attempts = (b["redact_attempts"] or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            conn.execute("UPDATE check_batches SET redacted=?, redact_attempts=?, redaction_note=? WHERE id=?",
                         (NEEDS_REVIEW, attempts, f"Couldn't black out the account numbers ({e}). "
                                                  "Look at the photo, and delete it if they show.", batch_id))
        else:
            conn.execute("UPDATE check_batches SET redact_attempts=?, redaction_note=? WHERE id=?",
                         (attempts, f"Waiting to try again: {e}", batch_id))
        conn.commit()
        return NEEDS_REVIEW if attempts >= MAX_ATTEMPTS else None
    new_name = _replace_file(folder, b["stored_name"], out, ext)
    conn.execute("UPDATE check_batches SET stored_name=?, redacted=?, redaction_note=? WHERE id=?",
                 (new_name, status, note, batch_id))
    conn.commit()
    _remove(folder, b["stored_name"])
    return status


def backfill(conn, folder, limit=3):
    """Black out photos still waiting (older photos, or ones that arrived while
    Claude was off or busy). Returns how many were processed."""
    if not ai.enabled():
        return 0
    rows = conn.execute("SELECT id FROM check_batches WHERE redacted IS NULL "
                        "AND COALESCE(redact_attempts, 0) < ? ORDER BY id LIMIT ?",
                        (MAX_ATTEMPTS, limit)).fetchall()
    done = 0
    for r in rows:
        if redact_batch(conn, folder, r["id"]) is not None:
            done += 1
    return done


def pending_count(conn):
    return conn.execute("SELECT COUNT(*) FROM check_batches WHERE redacted IS NULL").fetchone()[0]


def run_backfill_once(app, logger=log):
    from .db import connect
    if not ai.enabled():
        return 0
    conn = connect(app.config["DATABASE"])
    try:
        n = backfill(conn, app.config["RECEIPTS_DIR"])
        if n:
            logger.info("Blacked out account numbers on %d check photo(s); %d still waiting",
                        n, pending_count(conn))
        return n
    finally:
        conn.close()


def start_thread(app, every_seconds=600):
    """Local runs (no separate jobs process): black out waiting photos in the background."""
    import threading
    import time

    def loop():
        time.sleep(30)
        while True:
            try:
                n = run_backfill_once(app)
            except Exception:
                log.exception("Check photo blackout crashed")
                n = 0
            time.sleep(60 if n else every_seconds)

    t = threading.Thread(target=loop, name="check-redaction", daemon=True)
    t.start()
    return t
