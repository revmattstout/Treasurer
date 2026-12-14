"""Security deposit refunds aren't check deposits; misfiled photos can be moved to Receipts."""
import io

from PIL import Image

from treasurer import ai, checks, mailbox
from treasurer.db import connect


def test_deposit_wording_that_isnt_checks():
    c = mailbox.classify
    assert c("Attachment0.jpeg", "Isabeau Davis security deposit refund", b"") == "receipt"
    assert c("Attachment0.jpeg", "Isabeau Davis security deposit refund receipt", b"") == "receipt"
    assert c("a.jpg", "Refunded deposit", b"") == "receipt"
    # Real check deposits still go to Checks
    assert c("IMG_1.jpg", "Deposit today", b"") == "check"
    assert c("IMG_1.jpg", "Check from Andy Harrison", b"") == "check"
    assert c("IMG_1.jpg", "checks deposited", b"") == "check"


def _jpg():
    buf = io.BytesIO()
    Image.new("RGB", (400, 300), "white").save(buf, "JPEG")
    return buf.getvalue()


def test_move_misfiled_photo_to_receipts(app, client, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    conn = connect(app.config["DATABASE"])
    # A deposit the bogus "check" got matched to
    conn.execute("INSERT INTO transactions(date, description, amount, fingerprint) "
                 "VALUES ('2026-12-12', 'DEPOSIT', 475, 'fp1')")
    monkeypatch.setattr(ai, "read_checks", lambda data, mime: ai.CheckPhoto(checks=[
        ai.CheckItem(payer="VSU Wesley Foundation", amount=475, date="2026-12-11", check_number="301", memo=None)]))
    r = checks.add_batch(conn, app.config["RECEIPTS_DIR"], "Attachment0.jpeg", _jpg(), "2026-12-12",
                         "emailed by x", note="Isabeau Davis security deposit refund")
    assert r["matched"] == 1
    assert conn.execute("SELECT category_source FROM transactions").fetchone()[0] == "check"
    # Claude reading the receipt would say "check"; moving it by hand files it anyway
    monkeypatch.setattr(ai, "read_receipt", lambda data, mime, cats: ai.ReceiptInfo(
        document_type="check", vendor=None, date="2026-12-11", total=475, category=None, purpose=None))
    resp = client.post(f"/checks/batch/{r['batch_id']}/to-receipt")
    assert resp.status_code == 302
    conn = connect(app.config["DATABASE"])
    assert conn.execute("SELECT COUNT(*) FROM check_batches").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM checks").fetchone()[0] == 0
    rec = conn.execute("SELECT purpose, amount FROM receipts").fetchone()
    assert rec["purpose"] == "Isabeau Davis security deposit refund" and rec["amount"] == 475
    tx = conn.execute("SELECT category_source FROM transactions").fetchone()
    assert tx["category_source"] != "check"
    import os
    assert len(os.listdir(app.config["RECEIPTS_DIR"])) == 1
