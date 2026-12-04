import io
from datetime import datetime, timezone

import pytest

from treasurer import dedupe, simplefin
from treasurer.db import connect
from conftest import sample
from test_simplefin import TOKEN, FakeBridge, ts

NOV_CSV = """Date,Description,Amount
11/03/2026,PUBLIX 1234 VALDOSTA,-54.20
11/06/2026,TITHELY DEPOSIT,975.30
11/08/2026,GUSTO PAYROLL,-2400.00
11/12/2026,HOME DEPOT 0123,-31.10
"""


@pytest.fixture
def bridge(monkeypatch):
    b = FakeBridge()
    monkeypatch.setattr(simplefin, "http", b)
    return b


def upload(client, data, name, account=""):
    return client.post("/upload/bank", data={"files": (io.BytesIO(data), name), "account": account},
                       content_type="multipart/form-data", follow_redirects=True)


def sync(app, conn):
    return simplefin.sync(conn, app.secret_key, now=datetime(2026, 12, 1, tzinfo=timezone.utc))


def test_statement_uploaded_after_sync_is_not_duplicated(app, client, bridge):
    """The reported problem: a statement covering days the bank connection
    already synced, uploaded without an account name."""
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn = connect(app.config["DATABASE"])
    conn.execute("UPDATE simplefin_accounts SET label='Checking', start_date='2026-11-01'")
    conn.commit()
    assert sync(app, conn)["added"] == 3            # Publix, Tithe.ly, Gusto
    upload(client, NOV_CSV.encode(), "nov.csv")      # no account name; dates/descriptions differ slightly
    rows = conn.execute("SELECT amount, fingerprint LIKE 'sfin:%' AS synced FROM transactions ORDER BY date").fetchall()
    assert [r["amount"] for r in rows] == [-54.20, 975.30, -2400.00, -31.10]  # each once
    assert [r["synced"] for r in rows] == [1, 1, 1, 0]  # Home Depot only on the statement
    assert dedupe.find_pairs(conn) == []


def test_sync_after_unnamed_statement_starts_after_it(app, client, bridge):
    upload(client, sample("bank_statement_sample.csv"), "sept-oct.csv")  # no account name
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn = connect(app.config["DATABASE"])
    conn.execute("UPDATE simplefin_accounts SET label='Checking'")
    conn.commit()
    sync(app, conn)
    # The Oct 31 service charge is on the statement; the sync starts Nov 1
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE amount=-12 AND date='2026-10-31'").fetchone()[0] == 1
    assert dedupe.find_pairs(conn) == []


def _legacy_duplicates(app, client, bridge):
    """Recreate data from before the fix: synced copies of statement rows."""
    upload(client, NOV_CSV.encode(), "nov.csv")
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn = connect(app.config["DATABASE"])
    for i, (d, amt, desc) in enumerate([("2026-11-03", -54.20, "PUBLIX #1234 VALDOSTA GA"),
                                        ("2026-11-05", 975.30, "TITHE.LY PAYOUT 110526"),
                                        ("2026-11-08", -2400.00, "GUSTO PAYROLL")]):
        conn.execute("INSERT INTO transactions(date, amount, description, account, fingerprint) "
                     "VALUES (?,?,?, 'Checking', ?)", (d, amt, desc, f"sfin:legacy{i}"))
    conn.commit()
    return conn


def test_cleanup_page_merges_and_keeps_hand_work(app, client, bridge):
    conn = _legacy_duplicates(app, client, bridge)
    assert b"3 transactions appear twice" in client.get("/").data
    pairs = dedupe.find_pairs(conn)
    assert len(pairs) == 3
    # Hand work on the statement copy of the Publix charge
    stmt_publix = next(u for s, u in pairs if s["amount"] == -54.20)
    conn.execute("UPDATE transactions SET category='Retreats & Travel', category_source='manual', notes='retreat food' "
                 "WHERE id=?", (stmt_publix["id"],))
    conn.execute("INSERT INTO receipts(original_name, stored_name, amount, transaction_id) VALUES ('r.jpg','r.jpg',54.20,?)",
                 (stmt_publix["id"],))
    conn.commit()
    page = client.get("/duplicates").data.decode()
    assert "PUBLIX 1234 VALDOSTA" in page and "Remove selected duplicates" in page
    r = client.post("/duplicates", data={"pair": [f"{s['id']}-{u['id']}" for s, u in pairs]}, follow_redirects=True)
    assert b"Removed 3 duplicate transactions" in r.data
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 4
    kept = conn.execute("SELECT * FROM transactions WHERE amount=-54.20").fetchone()
    assert kept["fingerprint"].startswith("sfin:")
    assert (kept["category"], kept["category_source"], kept["notes"]) == ("Retreats & Travel", "manual", "retreat food")
    assert conn.execute("SELECT transaction_id FROM receipts").fetchone()[0] == kept["id"]
    assert b"appear twice" not in client.get("/").data


def test_unchecked_pairs_are_left_alone(app, client, bridge):
    conn = _legacy_duplicates(app, client, bridge)
    pairs = dedupe.find_pairs(conn)
    client.post("/duplicates", data={"pair": [f"{pairs[0][0]['id']}-{pairs[0][1]['id']}"]})
    assert len(dedupe.find_pairs(conn)) == 2


def test_two_real_identical_charges_stay_two(app, client, bridge):
    conn = connect(app.config["DATABASE"])
    upload(client, b"Date,Description,Amount\n11/03/2026,COFFEE,-5.00\n11/03/2026,COFFEE,-5.00\n11/10/2026,X,-1\n", "s.csv")
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn.execute("INSERT INTO transactions(date, amount, description, account, fingerprint) "
                 "VALUES ('2026-11-03', -5, 'COFFEE SHOP', 'Checking', 'sfin:c1')")
    conn.execute("INSERT INTO transactions(date, amount, description, account, fingerprint) "
                 "VALUES ('2026-11-11', -1, 'X', 'Checking', 'sfin:c2')")
    conn.commit()
    assert len([p for p in dedupe.find_pairs(conn) if p[0]["amount"] == -5]) == 1  # one of the two coffees is unmatched


def test_no_pairs_when_sources_dont_overlap(app, client, bridge):
    """Statement ends Oct 31; bank starts Nov 1. A weekly $50 on Oct 30 and
    Nov 3 are two different payments."""
    conn = connect(app.config["DATABASE"])
    upload(client, b"Date,Description,Amount\n10/23/2026,WEEKLY,-50\n10/30/2026,WEEKLY,-50\n", "oct.csv", "Checking")
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn.execute("INSERT INTO transactions(date, amount, description, account, fingerprint) "
                 "VALUES ('2026-11-03', -50, 'WEEKLY', 'Checking', 'sfin:w1')")
    conn.commit()
    assert dedupe.find_pairs(conn) == []


def test_account_number_digits_are_the_same_account():
    assert dedupe._compatible("4321", "Checking", "Business Checking ...4321")
    assert dedupe._compatible(None, "Checking", "Business Checking ...4321")
    assert dedupe._compatible("checking", "Checking", "x")
    assert not dedupe._compatible("Savings", "Checking", "Business Checking ...4321")
    assert not dedupe._compatible("9999", "Checking", "Business Checking ...4321")
