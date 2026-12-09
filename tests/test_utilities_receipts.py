import io

from treasurer.db import connect, init_db
from treasurer.reports import build_report
from conftest import sample


def test_utilities_not_flagged_but_receipts_still_match(app, client):
    client.post("/upload/bank", data={"files": (io.BytesIO(sample("bank_statement_sample.csv")), "b.csv")},
                content_type="multipart/form-data")
    conn = connect(app.config["DATABASE"])
    rep = build_report(conn, "2026-10")
    missing = [m["description"] for m in rep["receipts"]["missing"]]
    assert "GEORGIA POWER BILL PAY" not in missing and "PUBLIX #1234 VALDOSTA GA" in missing
    assert "Facilities & Utilities" in rep["receipts"]["exempt_categories"]
    # A utility receipt that does come in is matched to its charge
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    client.post("/upload/receipts", data={"files": (io.BytesIO(png), "power.png")}, content_type="multipart/form-data")
    rid = conn.execute("SELECT id FROM receipts").fetchone()[0]
    client.post(f"/receipts/{rid}", data={"vendor": "Georgia Power", "date": "2026-10-05", "amount": "198.41"})
    tx = conn.execute("SELECT t.description FROM receipts r JOIN transactions t ON t.id = r.transaction_id").fetchone()
    assert tx[0] == "GEORGIA POWER BILL PAY"


def test_setting_applied_once_and_can_be_turned_back_on(app, client):
    conn = connect(app.config["DATABASE"])
    conn.execute("UPDATE categories SET receipt_required=1 WHERE name='Facilities & Utilities'")
    conn.commit()
    init_db(conn)  # the one-time change doesn't override the treasurer's later choice
    assert conn.execute("SELECT receipt_required FROM categories WHERE name='Facilities & Utilities'").fetchone()[0] == 1
