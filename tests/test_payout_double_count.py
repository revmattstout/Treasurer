"""Stripe / Planning Center payouts must not be counted as income on top of
the online gifts and rent they contain."""
import io

from treasurer.db import _payout_rules_first, connect
from treasurer.reports import build_report, payout_suspects

PC = "Date,Name,Fund,Amount,Fee,Net\n2026-12-01,Addeline Wright,Rent,375,8.36,366.64\n2026-12-01,Jeanne Lindsey,General,100,0.30,99.70\n"
BANK = "Date,Description,Amount\n12/03/2026,Deposit STRIPE TRANSFER ST-X1Y2,466.34\n12/04/2026,MOBILE DEPOSIT,200.00\n"


def upload(client, url, text, name):
    client.post(url, data={"files": (io.BytesIO(text.encode()), name)}, content_type="multipart/form-data")


def test_stripe_deposit_is_a_payout_not_income(app, client):
    upload(client, "/upload/giving", PC, "pc.csv")
    upload(client, "/upload/bank", BANK, "bank.csv")
    conn = connect(app.config["DATABASE"])
    cats = dict(conn.execute("SELECT description, category FROM transactions").fetchall())
    assert cats["Deposit STRIPE TRANSFER ST-X1Y2"] == "Online Giving Payout"
    assert cats["MOBILE DEPOSIT"] == "Donations - Cash & Check"
    rep = build_report(conn, "2026-12")
    assert rep["summary"]["income"] == 375 + 100 + 200  # online rent + gift + cash deposit, once each
    assert rep["giving"]["payouts_deposited"] == 466.34 and rep["payout_suspects"] == []


def test_upgrade_refiles_rule_categorized_payouts(app, client):
    conn = connect(app.config["DATABASE"])
    # The old priorities: DEPOSIT (income) ahead of STRIPE (payout)
    conn.execute("UPDATE rules SET priority=94 WHERE pattern='STRIPE'")
    conn.execute("INSERT INTO transactions(date, amount, description, category, category_source, fingerprint) "
                 "VALUES ('2026-12-03', 466.34, 'Deposit STRIPE TRANSFER', 'Donations - Cash & Check', 'rule', 'x')")
    conn.commit()
    _payout_rules_first(conn)
    conn.commit()
    assert conn.execute("SELECT category FROM transactions").fetchone()[0] == "Online Giving Payout"
    assert conn.execute("SELECT priority FROM rules WHERE pattern='STRIPE'").fetchone()[0] == 5


def test_hand_categorized_payout_is_flagged_and_fixed(app, client):
    upload(client, "/upload/giving", PC, "pc.csv")
    conn = connect(app.config["DATABASE"])
    conn.execute("INSERT INTO transactions(date, amount, description, category, category_source, fingerprint) "
                 "VALUES ('2026-12-03', 466.34, 'STRIPE TRANSFER', 'Student Housing Rent', 'manual', 'm')")
    conn.commit()
    assert len(payout_suspects(conn)) == 1
    assert build_report(conn, "2026-12")["summary"]["income"] == round(375 + 100 + 466.34, 2)  # counted twice
    assert b"giving-platform payout ($466.34) is counted as income" in client.get("/").data
    assert b"Categorize as Online Giving Payout" in client.get("/reports/2026-12").data
    client.post("/transactions/fix-payouts", data={})
    assert payout_suspects(conn) == []
    assert build_report(conn, "2026-12")["summary"]["income"] == 375 + 100
