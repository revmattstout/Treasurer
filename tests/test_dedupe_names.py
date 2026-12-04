"""Same bank account under two names: 'Operating Checking' on uploaded
statements and 'CONVENIENCE DRFT 86-9 (9869)' from SimpleFIN (the case
reported from the live app)."""
import io
from datetime import datetime, timezone

import pytest

from treasurer import dedupe, simplefin
from treasurer.db import connect
from treasurer.reports import build_report
from test_simplefin import TOKEN, ts

BANK = "CONVENIENCE DRFT 86-9 (9869)"
STATEMENT = """Date,Description,Amount,Balance
11/24/2026,Deposit,250.00,15000.00
12/01/2026,MOSAIC UMC — MOSAIC UMC MOSAIC UMC,-660.00,14340.00
12/01/2026,MOSAIC UMC — MOSAIC UMC MOSAIC UMC,-3307.14,11032.86
12/02/2026,PIN Purchase — CITY OF VALDOSTA GA VALDOSTA GA US,-285.19,10747.67
12/02/2026,PIN Purchase — CITY OF VALDOSTA GA VALDOSTA GA US,-433.39,10314.28
"""


class Bridge:
    def __call__(self, method, url, auth=None):
        if method == "POST":
            return 200, "https://u:p@beta-bridge.simplefin.org/simplefin"
        import json, urllib.parse
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        lo, hi = int(q["start-date"]), int(q["end-date"])
        txns = [{"id": "a", "posted": ts("2026-12-01"), "amount": "-660.00", "description": "MOSAIC UMC MOSAIC UMC"},
                {"id": "b", "posted": ts("2026-12-01"), "amount": "-3307.14", "description": "MOSAIC UMC MOSAIC UMC"},
                {"id": "c", "posted": ts("2026-12-01"), "amount": "-1527.09", "description": "PHLYInsurance PHLYInsur"},
                {"id": "d", "posted": ts("2026-12-02"), "amount": "-285.19", "description": "CITY OF VALDOSTA GA VALDOSTA GA US"},
                {"id": "e", "posted": ts("2026-12-02"), "amount": "-433.39", "description": "CITY OF VALDOSTA GA VALDOSTA GA US"},
                {"id": "f", "posted": ts("2026-12-03"), "amount": "500.00", "description": "Deposit"}]
        return 200, json.dumps({"errors": [], "accounts": [{
            "org": {"name": "Bank"}, "id": "ACC", "name": BANK, "balance": "8853.19", "balance-date": ts("2026-12-03"),
            "transactions": [t for t in txns if lo <= t["posted"] < hi]}]})


@pytest.fixture
def setup(app, client, monkeypatch):
    monkeypatch.setattr(simplefin, "http", Bridge())
    conn = connect(app.config["DATABASE"])
    return conn


def upload_statement(client):
    client.post("/upload/bank", data={"files": (io.BytesIO(STATEMENT.encode()), "stmt.csv"),
                                      "account": "Operating Checking"}, content_type="multipart/form-data")


def make_legacy_duplicates(app, client, conn):
    """Reproduce the live data: statement first, receipts matched to it, then
    synced copies under the bank's name (created before this fix)."""
    upload_statement(client)
    for amt in (285.19, 433.39):
        tid = conn.execute("SELECT id FROM transactions WHERE amount=?", (-amt,)).fetchone()[0]
        conn.execute("INSERT INTO receipts(original_name, stored_name, amount, transaction_id) VALUES ('r','r',?,?)",
                     (amt, tid))
    conn.commit()
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    rows = [("2026-12-01", -660.00, "MOSAIC UMC MOSAIC UMC"), ("2026-12-01", -3307.14, "MOSAIC UMC MOSAIC UMC"),
            ("2026-12-01", -1527.09, "PHLYInsurance PHLYInsur"),
            ("2026-12-02", -285.19, "CITY OF VALDOSTA GA VALDOSTA GA US"),
            ("2026-12-02", -433.39, "CITY OF VALDOSTA GA VALDOSTA GA US"), ("2026-12-03", 500.00, "Deposit")]
    for i, (d, a, desc) in enumerate(rows):
        conn.execute("INSERT INTO transactions(date, amount, description, account, fingerprint) VALUES (?,?,?,?,?)",
                     (d, a, desc, BANK, f"sfin:legacy{i}"))
    conn.commit()


def test_finds_duplicates_across_different_account_names(app, client, setup):
    conn = setup
    make_legacy_duplicates(app, client, conn)
    pairs, aliases = dedupe.analyze(conn)
    assert sorted(round(-s["amount"], 2) for s, u in pairs) == [285.19, 433.39, 660.00, 3307.14]
    assert aliases == [(BANK, "Operating Checking", 4)]
    page = client.get("/duplicates").data.decode()
    assert "CITY OF VALDOSTA" in page and "are the same account" in page
    assert b"4 transactions appear twice" in client.get("/").data


def test_removing_duplicates_unifies_the_name_and_keeps_receipts(app, client, setup):
    conn = setup
    make_legacy_duplicates(app, client, conn)
    pairs, _ = dedupe.analyze(conn)
    r = client.post("/duplicates", data={"pair": [f"{s['id']}-{u['id']}" for s, u in pairs], "unify": "1"},
                    follow_redirects=True)
    assert b"Removed 4 duplicate transactions" in r.data and "is now called “Operating Checking”".encode() in r.data
    # Each transaction once, all under one name
    assert [tuple(x) for x in conn.execute("SELECT amount, account FROM transactions WHERE date >= '2026-12-01' "
                                           "ORDER BY date, amount")] == [
        (-3307.14, "Operating Checking"), (-1527.09, "Operating Checking"), (-660.0, "Operating Checking"),
        (-433.39, "Operating Checking"), (-285.19, "Operating Checking"), (500.0, "Operating Checking")]
    # Receipts moved to the kept copies
    assert conn.execute("SELECT COUNT(*) FROM receipts r JOIN transactions t ON t.id=r.transaction_id "
                        "WHERE t.fingerprint LIKE 'sfin:%'").fetchone()[0] == 2
    assert conn.execute("SELECT label FROM simplefin_accounts").fetchone()[0] == "Operating Checking"
    assert dedupe.analyze(conn) == ([], [])
    # One account in the report, not two
    assert [a["name"] for a in build_report(conn, "2026-12")["bank"]["accounts"]] == ["Operating Checking"]


def test_sync_after_differently_named_statement_merges_automatically(app, client, setup):
    conn = setup
    upload_statement(client)
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn.execute("UPDATE simplefin_accounts SET start_date='2026-11-20'")  # overlap the statement on purpose
    conn.commit()
    r = simplefin.sync(conn, client.application.secret_key, now=datetime(2026, 12, 4, tzinfo=timezone.utc))
    assert r["added"] == 2 and r["duplicates"] == 4  # only PHLY insurance and the Dec 3 deposit are new
    assert {x[0] for x in conn.execute("SELECT DISTINCT account FROM transactions")} == {"Operating Checking"}
    assert conn.execute("SELECT label FROM simplefin_accounts").fetchone()[0] == "Operating Checking"


def test_renaming_on_bank_page_renames_synced_transactions(app, client, setup):
    conn = setup
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    acct = conn.execute("SELECT id FROM simplefin_accounts").fetchone()[0]
    simplefin.sync(conn, client.application.secret_key, now=datetime(2026, 12, 4, tzinfo=timezone.utc))
    client.post("/bank", data={"action": "accounts", f"enabled_{acct}": "on", f"label_{acct}": "Operating Checking"})
    assert {x[0] for x in conn.execute("SELECT DISTINCT account FROM transactions")} == {"Operating Checking"}


def test_different_accounts_with_one_coincidence_are_not_merged(app, client, setup):
    conn = setup
    client.post("/upload/bank", data={"files": (io.BytesIO(
        b"Date,Description,Amount\n12/01/2026,A,-660.00\n12/02/2026,B,-10\n12/02/2026,C,-20\n12/03/2026,D,-30\n"),
        "savings.csv"), "account": "Savings"}, content_type="multipart/form-data")
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    simplefin.sync(conn, client.application.secret_key, now=datetime(2026, 12, 4, tzinfo=timezone.utc))
    assert dedupe.analyze(conn) == ([], [])
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE account='Savings'").fetchone()[0] == 4
