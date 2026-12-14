"""Emails with photos of checks are moved to Gmail's Trash once imported."""
import pytest

from treasurer import ai, mailbox
from treasurer.db import connect, init_db
from test_mailbox import FakeIMAP, PNG, make_email


@pytest.fixture
def setup(app, monkeypatch):
    monkeypatch.setenv("TREASURER_EMAIL_ADDRESS", "treasurer@example.com")
    monkeypatch.setenv("TREASURER_EMAIL_APP_PASSWORD", "x")
    monkeypatch.setenv("TREASURER_EMAIL_ALLOWED_SENDERS", "matt@gmail.com")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(ai, "read_checks", lambda data, mime: ai.CheckPhoto(checks=[
        ai.CheckItem(payer="Mary Smith", amount=60, date="2026-11-01", check_number="1", memo=None)]))
    monkeypatch.setattr(ai, "read_receipt", lambda data, mime, cats: ai.ReceiptInfo(
        document_type="receipt", vendor="Publix", date="2026-11-01", total=12.5, category=None, purpose=None))
    return connect(app.config["DATABASE"])


def test_check_email_moved_to_trash_receipt_kept(app, setup):
    conn = setup
    msgs = [make_email("matt@gmail.com", "Deposit", [("IMG_2.png", PNG, "image", "png")], mid="<chk1@x>"),
            make_email("matt@gmail.com", "Publix receipt", [("r.png", PNG, "image", "png")], mid="<rcpt@x>")]
    imap = FakeIMAP(msgs)
    s = mailbox.fetch_and_import(conn, app.config["RECEIPTS_DIR"], imap_factory=imap)
    assert s.checks == 1 and s.trashed == 1 and "moved to Trash" in s.message()
    assert imap.trashed == [(b"1", '"[Gmail]/Trash"')]
    # Next check: nothing more to move
    s = mailbox.fetch_and_import(conn, app.config["RECEIPTS_DIR"], imap_factory=imap)
    assert s.trashed == 0 and imap.trashed == [(b"1", '"[Gmail]/Trash"')]


def test_check_emails_imported_before_are_cleaned_up(app, setup):
    conn = setup
    msgs = [make_email("matt@gmail.com", "Deposit", [("IMG_2.png", PNG, "image", "png")], mid="<old@x>")]
    # Imported by the earlier version: logged without the has_checks flag
    conn.execute("INSERT INTO email_log(message_id, status, detail) VALUES "
                 "('<old@x>', 'imported', 'IMG_2.png: photo of checks, 1 check read, deposit not found yet')")
    conn.execute("INSERT INTO email_log(message_id, status, detail) VALUES "
                 "('<gone@x>', 'imported', 'IMG_9.png: photo of checks, 2 checks read, matched to a bank deposit')")
    # Simulate the upgrade on an old database
    conn.execute("UPDATE email_log SET has_checks=0")
    conn.execute("UPDATE email_log SET has_checks=1 WHERE detail LIKE '%photo of checks,%'")
    conn.commit()
    imap = FakeIMAP(msgs)
    s = mailbox.fetch_and_import(conn, app.config["RECEIPTS_DIR"], imap_factory=imap)
    assert s.emails == 0 and s.trashed == 1   # <gone@x> was already deleted by hand
    assert "No new email; moved 1" in s.message()
    assert conn.execute("SELECT COUNT(*) FROM email_log WHERE trashed_at IS NULL AND has_checks=1").fetchone()[0] == 0


def test_upgrade_flags_old_check_emails(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "old.db")
    db.execute("CREATE TABLE email_log (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT NOT NULL UNIQUE, "
               "checked_at TEXT NOT NULL DEFAULT (datetime('now')), sender TEXT, subject TEXT, status TEXT NOT NULL, "
               "detail TEXT)")
    db.execute("INSERT INTO email_log(message_id, status, detail) VALUES ('<a>', 'imported', "
               "'x.jpg: photo of checks, 1 check read, deposit not found yet')")
    db.execute("INSERT INTO email_log(message_id, status, detail) VALUES ('<b>', 'imported', 'r.jpg: receipt, matched')")
    db.commit()
    db.close()
    conn = connect(str(tmp_path / "old.db"))
    init_db(conn)
    assert dict(conn.execute("SELECT message_id, has_checks FROM email_log").fetchall()) == {"<a>": 1, "<b>": 0}


def test_can_keep_check_emails(app, setup, monkeypatch):
    monkeypatch.setenv("TREASURER_EMAIL_KEEP_CHECK_EMAILS", "1")
    msgs = [make_email("matt@gmail.com", "Deposit", [("IMG_2.png", PNG, "image", "png")], mid="<k@x>")]
    imap = FakeIMAP(msgs)
    s = mailbox.fetch_and_import(setup, app.config["RECEIPTS_DIR"], imap_factory=imap)
    assert s.checks == 1 and s.trashed == 0 and imap.trashed is None
