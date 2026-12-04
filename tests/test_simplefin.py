import base64
import io
import urllib.parse
from datetime import datetime, timezone

import pytest

from treasurer import simplefin
from treasurer.db import connect, get_setting
from conftest import sample

CLAIM_URL = "https://beta-bridge.simplefin.org/simplefin/claim/DEMO"
ACCESS_URL = "https://user123:secretpw@beta-bridge.simplefin.org/simplefin"
TOKEN = base64.b64encode(CLAIM_URL.encode()).decode()


def ts(d):
    return int(datetime.fromisoformat(d + "T12:00:00+00:00").timestamp())


class FakeBridge:
    """Minimal SimpleFIN Bridge: claim once, then serve /accounts by date range."""
    def __init__(self):
        self.claimed = False
        self.requests = []
        self.balance = "9470.42"
        self.txns = [  # checking
            {"id": "T1", "posted": ts("2026-10-31"), "amount": "-12.00", "description": "SERVICE CHARGE"},
            {"id": "T2", "posted": ts("2026-11-03"), "amount": "-54.20", "description": "PUBLIX #1234 VALDOSTA GA"},
            {"id": "T3", "posted": ts("2026-11-05"), "amount": "975.30", "description": "TITHE.LY PAYOUT 110526"},
            {"id": "T4", "posted": ts("2026-11-08"), "amount": "-2400.00", "description": "GUSTO PAYROLL"},
            {"id": "T5", "posted": ts("2026-11-09"), "amount": "-20.00", "description": "PENDING THING", "pending": True},
        ]

    def __call__(self, method, url, auth=None):
        self.requests.append((method, url, auth))
        if method == "POST":
            assert url == CLAIM_URL
            if self.claimed:
                return 403, "already claimed"
            self.claimed = True
            return 200, ACCESS_URL
        assert auth == "user123:secretpw" and "user123" not in url
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        lo, hi = int(q["start-date"]), int(q["end-date"])
        import json
        return 200, json.dumps({"errors": [], "accounts": [{
            "org": {"name": "Ameris Bank", "domain": "amerisbank.com"},
            "id": "ACT-CHK", "name": "Business Checking ...4321", "currency": "USD",
            "balance": self.balance, "balance-date": ts("2026-11-30"),
            "transactions": [t for t in self.txns if lo <= t["posted"] < hi]}]})


@pytest.fixture
def bridge(monkeypatch):
    b = FakeBridge()
    monkeypatch.setattr(simplefin, "http", b)
    return b


def test_connect_stores_access_url_encrypted(app, client, bridge):
    r = client.post("/bank", data={"action": "connect", "token": TOKEN}, follow_redirects=True)
    assert b"Connected. SimpleFIN found 1 account" in r.data
    conn = connect(app.config["DATABASE"])
    stored = get_setting(conn, "simplefin_access")
    assert stored and "secretpw" not in stored  # encrypted at rest
    assert simplefin.access_url(conn, app.secret_key) == ACCESS_URL
    a = conn.execute("SELECT * FROM simplefin_accounts").fetchone()
    assert (a["bank"], a["name"], a["balance"]) == ("Ameris Bank", "Business Checking ...4321", 9470.42)
    page = client.get("/bank").data.decode()
    assert "✓ Connected" in page and "Business Checking ...4321" in page and "secretpw" not in page


def test_used_token_and_bad_token(app, client, bridge):
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    client.post("/bank", data={"action": "disconnect"})
    r = client.post("/bank", data={"action": "connect", "token": TOKEN}, follow_redirects=True)
    assert b"already used or has expired" in r.data
    evil = base64.b64encode(b"https://evil.example.com/claim").decode()
    r = client.post("/bank", data={"action": "connect", "token": evil}, follow_redirects=True)
    assert b"points somewhere other than SimpleFIN" in r.data
    r = client.post("/bank", data={"action": "connect", "token": "not a token!!"}, follow_redirects=True)
    assert b"look like a SimpleFIN setup token" in r.data


def test_sync_continues_after_uploaded_statements(app, client, bridge):
    # Uploaded statement covers Sep-Oct for "Checking" (ends 2026-10-31 with SERVICE CHARGE -12.00)
    client.post("/upload/bank", data={"files": (io.BytesIO(sample("bank_statement_sample.csv")), "b.csv"),
                                      "account": "Checking"}, content_type="multipart/form-data")
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn = connect(app.config["DATABASE"])
    a = conn.execute("SELECT * FROM simplefin_accounts").fetchone()
    assert a["label"] == "Checking"  # matched the existing account name automatically
    r = simplefin.sync(conn, app.secret_key, now=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert r["added"] == 3  # T2-T4; T1 already on the uploaded statement; T5 pending
    assert r["categorized"] == 3
    rows = conn.execute("SELECT date, amount, description, category, account, balance FROM transactions "
                        "WHERE fingerprint LIKE 'sfin:%' ORDER BY date").fetchall()
    assert [r["category"] for r in rows] == ["Food & Fellowship", "Online Giving Payout", "Staff & Payroll"]
    assert {r["account"] for r in rows} == {"Checking"}
    # Running balances worked back from the bank's current balance
    assert rows[-1]["balance"] == 9470.42 and rows[0]["balance"] == round(9470.42 + 2400 - 975.30, 2)
    from treasurer.reports import build_report
    assert build_report(conn, "2026-11")["bank"]["ending_balance"] == 9470.42
    # Syncing again adds nothing
    assert simplefin.sync(conn, app.secret_key, now=datetime(2026, 12, 1, 18, tzinfo=timezone.utc))["added"] == 0
    # Credentials go in the Authorization header, never in the URL
    assert all("secretpw" not in url for _, url, _ in bridge.requests)


def test_first_sync_without_uploads_reaches_back_and_respects_start_date(app, client, bridge):
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn = connect(app.config["DATABASE"])
    acct = conn.execute("SELECT id FROM simplefin_accounts").fetchone()["id"]
    client.post("/bank", data={"action": "accounts", f"enabled_{acct}": "on", f"label_{acct}": "Operating",
                               f"start_{acct}": "2026-11-04"})
    r = simplefin.sync(conn, app.secret_key, now=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert r["added"] == 2  # T3, T4 (on/after Nov 4)
    assert {r[0] for r in conn.execute("SELECT account FROM transactions")} == {"Operating"}


def test_disabled_account_not_imported(app, client, bridge):
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    conn = connect(app.config["DATABASE"])
    acct = conn.execute("SELECT id FROM simplefin_accounts").fetchone()["id"]
    client.post("/bank", data={"action": "accounts", f"label_{acct}": "Checking"})  # checkbox off
    r = simplefin.sync(conn, app.secret_key, now=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert r["added"] == 0 and "No bank accounts are turned on" in r["message"]


def test_revoked_access_shows_on_dashboard(app, client, bridge, monkeypatch):
    client.post("/bank", data={"action": "connect", "token": TOKEN})
    monkeypatch.setattr(simplefin, "http", lambda m, u, auth=None: (403, "forbidden"))
    r = client.post("/bank", data={"action": "sync"}, follow_redirects=True)
    assert b"refused access" in r.data
    assert b"Bank connection needs attention" in client.get("/").data


def test_due():
    conn = connect(":memory:")
    from treasurer.db import init_db, set_setting
    init_db(conn)
    assert simplefin.due(conn)
    set_setting(conn, "simplefin_last_sync", datetime.now().strftime("%Y-%m-%d %H:%M"))
    assert not simplefin.due(conn)
