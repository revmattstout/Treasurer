import io

from treasurer.db import connect, init_db

BANK = """Date,Description,Amount
12/09/2026,PLANNING CENTER PAYMENTS DEPOSIT,1230.55
12/10/2026,ACH CREDIT PLANNINGCENTER PAYOUT,410.12
12/11/2026,Deposit PLANNING CTR INC,99.70
12/12/2026,STRIPE TRANSFER ST-ABC,301.10
12/15/2026,PLANNING CENTER SUBSCRIPTION,-59.00
"""


def test_planning_center_payouts_and_charges(app, client):
    client.post("/upload/bank", data={"files": (io.BytesIO(BANK.encode()), "b.csv")},
                content_type="multipart/form-data")
    conn = connect(app.config["DATABASE"])
    cats = dict(conn.execute("SELECT description, category FROM transactions").fetchall())
    assert cats["PLANNING CENTER PAYMENTS DEPOSIT"] == "Online Giving Payout"
    assert cats["ACH CREDIT PLANNINGCENTER PAYOUT"] == "Online Giving Payout"
    assert cats["Deposit PLANNING CTR INC"] == "Online Giving Payout"
    assert cats["STRIPE TRANSFER ST-ABC"] == "Online Giving Payout"   # Stripe still pays out for a while
    assert cats["PLANNING CENTER SUBSCRIPTION"] == "Software & Subscriptions"


def test_existing_site_gets_new_rules(app, client):
    conn = connect(app.config["DATABASE"])
    conn.execute("DELETE FROM rules WHERE pattern IN ('PLANNINGCENTER','PLANNING CTR','PLANNING CNTR','PCO PAYMENTS',"
                 "'PCO GIVING') OR (pattern='PLANNING CENTER' AND category='Software & Subscriptions')")
    conn.execute("DELETE FROM settings WHERE key='planning_center_rules_v1'")
    conn.execute("INSERT INTO transactions(date, amount, description, fingerprint) "
                 "VALUES ('2026-12-10', 410.12, 'ACH CREDIT PLANNINGCENTER PAYOUT', 'x')")
    conn.commit()
    init_db(conn)
    assert conn.execute("SELECT category FROM transactions").fetchone()[0] == "Online Giving Payout"
    init_db(conn)  # runs once
    assert conn.execute("SELECT COUNT(*) FROM rules WHERE pattern='PLANNINGCENTER'").fetchone()[0] == 1
