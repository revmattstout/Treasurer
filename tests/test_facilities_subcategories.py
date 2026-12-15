"""Facilities & Utilities is a heading with bill-by-bill lines, and each
report shows whether the monthly bills were paid."""
import io
import sqlite3

import pdfplumber

from treasurer.board_pdf import build_board_pdf
from treasurer.db import connect, groups, init_db, set_setting
from treasurer.reports import build_report, report_csv_text, top_level
from conftest import sample

KIDS = ["Mortgage", "Electric Bill", "Gas Bill", "City Utilities", "Internet", "Insurance", "Lawn Care",
        "Exterminator", "Repairs", "Other Facilities"]
KIDS = sorted(KIDS, key=str.lower)   # listed alphabetically under the heading


def load(client):
    client.post("/upload/bank", data={"files": (io.BytesIO(sample("bank_statement_sample.csv")), "b.csv")},
                content_type="multipart/form-data")


def test_new_database_has_the_subcategories(app):
    conn = connect(app.config["DATABASE"])
    assert groups(conn) == {"Facilities & Utilities": KIDS}
    bills = [r[0] for r in conn.execute("SELECT name FROM categories WHERE monthly_bill=1 ORDER BY name")]
    assert bills == ["City Utilities", "Electric Bill", "Gas Bill", "Insurance", "Internet", "Mortgage"]
    rules = dict(conn.execute("SELECT pattern, category FROM rules WHERE pattern IN "
                              "('GEORGIA POWER','CITY OF VALDOSTA','SPECTRUM','ATMOS','HOME DEPOT')").fetchall())
    assert rules == {"GEORGIA POWER": "Electric Bill", "CITY OF VALDOSTA": "City Utilities",
                     "SPECTRUM": "Internet", "ATMOS": "Gas Bill", "HOME DEPOT": "Repairs"}


def test_existing_data_is_refiled(app):
    conn = connect(app.config["DATABASE"])
    # Put the database back the way the earlier version had it
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DELETE FROM categories WHERE parent='Facilities & Utilities' AND name NOT IN ('Insurance','Repairs')")
    conn.execute("UPDATE categories SET name='Repairs & Maintenance' WHERE name='Repairs'")
    conn.execute("UPDATE rules SET category='Repairs & Maintenance' WHERE category='Repairs'")
    conn.execute("UPDATE categories SET parent=NULL, monthly_bill=0, sort=NULL")
    conn.execute("UPDATE categories SET kind='expense', monthly_budget=450 WHERE name='Facilities & Utilities'")
    conn.execute("UPDATE rules SET category='Facilities & Utilities' WHERE category IN "
                 "('Electric Bill','City Utilities','Internet','Other Facilities','Mortgage')")
    conn.execute("DELETE FROM rules WHERE pattern='MORTGAGE'")
    conn.execute("DELETE FROM settings WHERE key IN ('facilities_subcategories_v1','facilities_subcategories_v2')")
    for i, (desc, cat, src) in enumerate([("GEORGIA POWER BILL PAY", "Facilities & Utilities", "rule"),
                                          ("CITY OF VALDOSTA UTIL", "Facilities & Utilities", "rule"),
                                          ("FIRST BANK MORTGAGE PMT", "Facilities & Utilities", "manual"),
                                          ("LAWN SERVICE", "Facilities & Utilities", "manual"),
                                          ("HOME DEPOT 0123", "Repairs & Maintenance", "rule")]):
        conn.execute("INSERT INTO transactions(date, description, amount, category, category_source, fingerprint) "
                     "VALUES ('2026-11-05', ?, -100, ?, ?, ?)", (desc, cat, src, f"f{i}"))
    conn.execute("INSERT INTO receipts(original_name, stored_name, category) VALUES ('r.jpg','r.jpg','Facilities & Utilities')")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    init_db(conn)
    cats = dict(conn.execute("SELECT description, category FROM transactions").fetchall())
    assert cats == {"GEORGIA POWER BILL PAY": "Electric Bill", "CITY OF VALDOSTA UTIL": "City Utilities",
                    "FIRST BANK MORTGAGE PMT": "Mortgage", "LAWN SERVICE": "Lawn Care",
                    "HOME DEPOT 0123": "Repairs"}
    # Hand-picked categories stay hand-picked
    assert conn.execute("SELECT category_source FROM transactions WHERE description='LAWN SERVICE'").fetchone()[0] == "manual"
    assert conn.execute("SELECT category FROM receipts").fetchone()[0] == "Other Facilities"  # no transaction
    fu = conn.execute("SELECT kind, monthly_budget FROM categories WHERE name='Facilities & Utilities'").fetchone()
    assert tuple(fu) == ("group", None)
    assert conn.execute("SELECT monthly_budget FROM categories WHERE name='Other Facilities'").fetchone()[0] == 450
    assert not conn.execute("SELECT 1 FROM categories WHERE name='Repairs & Maintenance'").fetchone()
    assert groups(conn)["Facilities & Utilities"] == KIDS


def test_report_shows_the_heading_and_bills(app, client):
    load(client)
    conn = connect(app.config["DATABASE"])
    conn.execute("UPDATE categories SET monthly_budget=250 WHERE name='Electric Bill'")
    conn.commit()
    rep = build_report(conn, "2026-10")
    names = [l["name"] for l in rep["expenses"]]
    i = names.index("Facilities & Utilities")
    assert names[i + 1:i + 1 + len(KIDS)] == KIDS
    head = rep["expenses"][i]
    assert head["is_group"] and head["amount"] == 198.41 and head["budget"] == 250
    assert rep["expenses"][i + 2]["level"] == 1 and rep["expenses"][i + 2]["amount"] == 198.41
    # Totals count each dollar once
    assert round(sum(l["amount"] for l in top_level(rep["expenses"])), 2) == rep["summary"]["expense"]
    bills = {b["name"]: b["status"] for b in rep["bills"]}
    assert bills == {"Mortgage": "not paid", "Electric Bill": "paid", "Gas Bill": "not paid", "City Utilities": "not paid",
                     "Internet": "not paid", "Insurance": "not paid"}
    page = client.get("/reports/2026-10").data.decode()
    assert '<tr class="group"><td>Facilities &amp; Utilities</td>' in page
    assert '<tr class=" child"><td>Mortgage</td>' in page
    assert "Monthly bills" in page and "✓ paid" in page and "✗ not paid" in page
    csv = report_csv_text(conn, "2026-10")
    assert "Expense: subtotal,Facilities & Utilities,198.41" in csv
    assert "Expense,Facilities & Utilities: Electric Bill,198.41" in csv


def test_board_pdf_has_the_heading_and_bill_count(app, client):
    load(client)
    conn = connect(app.config["DATABASE"])
    pdf, _ = build_board_pdf(conn, "2026-10", "VSU Wesley Foundation")
    with pdfplumber.open(io.BytesIO(pdf)) as d:
        assert len(d.pages) <= 2
        text = "\n".join(p.extract_text() or "" for p in d.pages)
    for n in ["Facilities & Utilities"] + KIDS:
        assert n in text
    assert "Monthly bills paid 1 of 6" in text
    assert "GEORGIA POWER" not in text   # bill names only, no payees


def test_settings_monthly_bill_and_subcategory(app, client):
    page = client.get("/settings").data.decode()
    assert 'name="bill_Mortgage" checked' in page and "heading" in page
    form = {"action": "budgets"}
    for n in KIDS:
        if n not in ("Insurance", "Repairs", "Other Facilities"):
            form[f"bill_{n}"] = "on"
    client.post("/settings", data=form)
    conn = connect(app.config["DATABASE"])
    assert conn.execute("SELECT monthly_bill FROM categories WHERE name='Insurance'").fetchone()[0] == 0
    client.post("/settings", data={"action": "add_category", "name": "Lawn Care", "kind": "income",
                                   "parent": "Facilities & Utilities"})
    row = conn.execute("SELECT kind, parent FROM categories WHERE name='Lawn Care'").fetchone()
    assert tuple(row) == ("expense", "Facilities & Utilities")
    # A heading can't be picked for a transaction
    load(client)
    tx = client.get("/transactions").data.decode()
    assert "<option >Facilities &amp; Utilities</option>" not in tx and '<optgroup label="Facilities &amp; Utilities">' in tx
    # ...or deleted while it has lines under it
    client.post("/settings", data={"action": "delete_category", "name": "Facilities & Utilities"})
    assert conn.execute("SELECT 1 FROM categories WHERE name='Facilities & Utilities'").fetchone()


def test_bill_not_yet_due_in_current_month(app):
    from datetime import date
    conn = connect(app.config["DATABASE"])
    rep = build_report(conn, date.today().strftime("%Y-%m"))
    assert {b["status"] for b in rep["bills"]} == {"not yet"}


def test_added_subcategories_take_over_matching_rows(app):
    conn = connect(app.config["DATABASE"])
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DELETE FROM categories WHERE name IN ('Gas Bill','Lawn Care','Exterminator')")
    conn.execute("UPDATE rules SET category='Other Facilities' WHERE category IN ('Gas Bill','Lawn Care','Exterminator')")
    conn.execute("DELETE FROM settings WHERE key='facilities_subcategories_v2'")
    for i, desc in enumerate(("ATMOS ENERGY", "TERMINIX 555", "GREEN LAWN CO", "ACE HARDWARE")):
        conn.execute("INSERT INTO transactions(date, description, amount, category, fingerprint) "
                     "VALUES ('2026-11-05', ?, -50, 'Other Facilities', ?)", (desc, f"g{i}"))
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    init_db(conn)
    cats = dict(conn.execute("SELECT description, category FROM transactions").fetchall())
    assert cats == {"ATMOS ENERGY": "Gas Bill", "TERMINIX 555": "Exterminator", "GREEN LAWN CO": "Lawn Care",
                    "ACE HARDWARE": "Other Facilities"}
    assert groups(conn)["Facilities & Utilities"] == KIDS
    assert conn.execute("SELECT category FROM rules WHERE pattern='ATMOS'").fetchone()[0] == "Gas Bill"


def test_added_subcategory_listed_alphabetically(app, client):
    client.post("/settings", data={"action": "add_category", "name": "AC Loan", "kind": "expense",
                                   "parent": "Facilities & Utilities"})
    conn = connect(app.config["DATABASE"])
    kids = groups(conn)["Facilities & Utilities"]
    assert kids[0] == "AC Loan" and kids == sorted(kids, key=str.lower)
