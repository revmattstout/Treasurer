import io
from email.message import EmailMessage

import pytest

from treasurer import ai, mailbox
from treasurer.db import connect
from conftest import sample
from test_mailbox import FakeIMAP, PNG

AUTH = "mx.google.com; dkim=pass header.i=@gmail.com; dmarc=pass header.from=gmail.com"
ORDER_HTML = """<html><head><style>.x{color:red}</style><script>alert(1)</script></head><body>
<div>Supplies for fall retreat</div><br>
<div>---------- Forwarded message ---------<br>From: Amazon.com &lt;auto-confirm@amazon.com&gt;<br>
Date: Fri, Sep 11, 2026 at 3:02 PM<br>Subject: Your Amazon.com order #112-555</div>
<img src="cid:logo123" alt="Amazon">
<table><tr><td>Craft paper, 6 rolls</td><td>$39.99</td></tr><tr><td>Tax</td><td>$6.00</td></tr>
<tr><td><b>Order Total:</b></td><td><b>$45.99</b></td></tr></table></body></html>"""
ORDER_TEXT = ("Supplies for fall retreat\n\n---------- Forwarded message ---------\n"
              "From: Amazon.com <auto-confirm@amazon.com>\nDate: Fri, Sep 11, 2026 at 3:02 PM\n"
              "Subject: Your Amazon.com order #112-555\n\nCraft paper, 6 rolls  $39.99\nTax $6.00\n"
              "Order Total: $45.99\n")


def forwarded_order(mid="<order@x>", with_logo=True, plain=True):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "Matt <matt@gmail.com>", "t@example.com", "Fwd: Your Amazon.com order #112-555"
    m["Message-ID"], m["Authentication-Results"] = mid, AUTH
    m["Date"] = "Mon, 14 Sep 2026 09:00:00 -0400"
    if plain:
        m.set_content(ORDER_TEXT)
        m.add_alternative(ORDER_HTML, subtype="html")
        html_part = m.get_payload()[1]
    else:
        m.set_content(ORDER_HTML, subtype="html")
        html_part = m
    if with_logo:
        html_part.add_related(b"\x89PNG" + b"L" * 40_000, maintype="image", subtype="png", cid="<logo123>",
                              filename="logo.png")
    return m.as_bytes()


@pytest.fixture
def setup(app, client, monkeypatch):
    monkeypatch.setenv("TREASURER_EMAIL_ADDRESS", "t@example.com")
    monkeypatch.setenv("TREASURER_EMAIL_APP_PASSWORD", "x")
    monkeypatch.setenv("TREASURER_EMAIL_ALLOWED_SENDERS", "matt@gmail.com")
    client.post("/upload/bank", data={"files": (io.BytesIO(sample("bank_statement_sample.csv")), "b.csv")},
                content_type="multipart/form-data")
    return connect(app.config["DATABASE"])


@pytest.fixture
def claude(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    seen = []

    def fake(text, cats):
        seen.append(text)
        if "Order Total" in text:
            return ai.ReceiptInfo(document_type="receipt", vendor="Amazon.com", date="2026-09-11", total=45.99,
                                  category="Student Ministry Supplies", purpose="Craft paper")
        return ai.ReceiptInfo(document_type="other", vendor=None, date=None, total=None, category=None, purpose=None)
    monkeypatch.setattr(ai, "read_receipt_text", fake)
    return seen


def run(app, conn, *msgs):
    return mailbox.fetch_and_import(conn, app.config["RECEIPTS_DIR"], imap_factory=FakeIMAP(list(msgs)))


def test_html_to_text_keeps_rows_and_drops_scripts():
    t = mailbox.html_to_text(ORDER_HTML)
    assert "alert(1)" not in t and "color:red" not in t
    assert "Order Total: $45.99" in t and "Craft paper, 6 rolls $39.99" in t


def test_forwarded_order_email_becomes_receipt(app, client, setup, claude):
    s = run(app, setup, forwarded_order())
    assert (s.receipts, s.errors) == (1, [])
    r = setup.execute("SELECT * FROM receipts").fetchone()
    assert (r["vendor"], r["amount"], r["date"]) == ("Amazon.com", 45.99, "2026-09-11")
    assert r["purpose"] == "Your Amazon.com order #112-555 — Supplies for fall retreat"
    assert r["stored_name"].endswith(".html")
    # Matched to the AMAZON MKTPLACE charge of $45.99 on 2026-09-12
    tx = setup.execute("SELECT description FROM transactions WHERE id=?", (r["transaction_id"],)).fetchone()
    assert tx["description"] == "AMAZON MKTPLACE PMTS"
    # The embedded logo is not a receipt of its own
    assert setup.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 1
    assert "email body read as a receipt, matched" in setup.execute("SELECT detail FROM email_log").fetchone()[0]
    # Viewing the saved email can't run scripts or load remote content
    resp = client.get(f"/receipts/{r['id']}/file")
    assert resp.status_code == 200 and "sandbox" in resp.headers["Content-Security-Policy"]
    assert "Email · open" in client.get("/receipts").data.decode()


def test_html_only_forward(app, setup, claude):
    s = run(app, setup, forwarded_order(plain=False, with_logo=False))
    assert s.receipts == 1
    assert "Order Total: $45.99" in claude[0]


def test_forward_as_attachment(app, setup, claude):
    outer = EmailMessage()
    outer["From"], outer["To"], outer["Subject"] = "Matt <matt@gmail.com>", "t@example.com", "receipt"
    outer["Message-ID"], outer["Authentication-Results"] = "<outer@x>", AUTH
    outer.set_content("Retreat supplies")
    inner = EmailMessage()
    inner["From"], inner["Subject"] = "Amazon <a@amazon.com>", "Your order"
    inner.set_content("Craft paper\nOrder Total: $45.99")
    outer.add_attachment(inner)
    s = run(app, setup, outer.as_bytes())
    assert s.receipts == 1 and "Order Total: $45.99" in claude[0]
    assert setup.execute("SELECT purpose FROM receipts").fetchone()[0] == "Retreat supplies"


def test_ordinary_email_is_not_a_receipt(app, setup, claude):
    m = EmailMessage()
    m["From"], m["Subject"], m["Message-ID"], m["Authentication-Results"] = "matt@gmail.com", "Hi", "<hi@x>", AUTH
    m.set_content("Just a note to say the retreat is booked and everyone had a great time this weekend.")
    s = run(app, setup, m.as_bytes())
    assert s.receipts == 0
    assert setup.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 0
    row = setup.execute("SELECT status, detail FROM email_log").fetchone()
    assert row["status"] == "no_attachments" and "didn't look like a receipt" in row["detail"]


def test_without_claude_forward_is_kept_for_manual_entry(app, setup, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    s = run(app, setup, forwarded_order())
    assert s.receipts == 1
    r = setup.execute("SELECT amount, stored_name FROM receipts").fetchone()
    assert r["amount"] is None and r["stored_name"].endswith(".html")
    assert "enter the total and date" in setup.execute("SELECT detail FROM email_log").fetchone()[0]


def test_phone_photo_still_counts_as_attachment(app, setup, claude, monkeypatch):
    """iPhone Mail shows attached photos inline (cid) in the HTML body; a
    non-forwarded email's photo must still be read as the receipt."""
    monkeypatch.setattr(ai, "read_receipt", lambda d, m, c: ai.ReceiptInfo(
        document_type="receipt", vendor="Publix", date="2026-09-23", total=112.05, category=None, purpose=None))
    m = EmailMessage()
    m["From"], m["Subject"], m["Message-ID"], m["Authentication-Results"] = "matt@gmail.com", "Publix", "<ph@x>", AUTH
    m.set_content("Dinner")
    m.add_alternative('<div>Dinner</div><img src="cid:photo1">', subtype="html")
    m.get_payload()[1].add_related(PNG, maintype="image", subtype="png", cid="<photo1>", filename="IMG_1.png")
    s = run(app, setup, m.as_bytes())
    assert s.receipts == 1 and claude == []  # read as a photo, not as body text
    assert setup.execute("SELECT vendor FROM receipts").fetchone()[0] == "Publix"
