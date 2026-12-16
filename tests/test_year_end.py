import io

import pdfplumber
import pytest

from treasurer import year_end
from treasurer.db import connect, set_setting
from conftest import sample


@pytest.fixture
def conn(app, client):
    for url, f in [("/upload/bank", "bank_statement_sample.csv"), ("/upload/giving", "giving_sample_tithely.csv"),
                   ("/upload/giving", "planning_center_sample.csv")]:
        client.post(url, data={"files": (io.BytesIO(sample(f)), f)}, content_type="multipart/form-data")
    return connect(app.config["DATABASE"])


def test_calendar_year_totals_add_up(conn):
    assert year_end.fiscal_years(conn) == [("2026-01", "2026")]
    d = year_end.year_data(conn, "2026-01")
    s = d["summary"]
    assert round(sum(t["income"] for t in d["monthly_totals"]), 2) == s["income"]
    assert round(sum(t["expense"] for t in d["monthly_totals"]), 2) == s["expense"]
    for l in d["income"] + d["expenses"]:
        assert round(sum(l["by_month"]), 2) == l["amount"], l["name"]
    assert round(sum(l["amount"] for l in d["income"]), 2) == s["income"]
    from treasurer.reports import top_level
    assert round(sum(l["amount"] for l in top_level(d["expenses"])), 2) == s["expense"]
    assert d["rent"]["total"] == 1800.0


def test_fiscal_year_label(conn):
    set_setting(conn, "fiscal_year_start_month", "7")
    conn.commit()
    assert year_end.fiscal_years(conn) == [("2026-07", "FY 2026–27")]
    d = year_end.year_data(conn, "2026-07")
    assert d["period"] == {"start": "2026-07-01", "end": "2027-06-30"} and len(d["months"]) == 12


def test_pdf_and_csv(app, client, conn):
    page = client.get("/reports/2026-10").data.decode()
    assert "Year-end report" in page
    y = client.get("/reports/year").data.decode()
    assert "Year-end report: 2026" in y and "Detail spreadsheet (CSV)" in y
    r = client.get("/reports/year/2026-01.pdf")
    assert r.status_code == 200 and r.mimetype == "application/pdf"
    with pdfplumber.open(io.BytesIO(r.data)) as doc:
        text = "\n".join(p.extract_text() or "" for p in doc.pages)
    assert "Year-End Financial Report: 2026" in text and "Month by month" in text
    for (name,) in conn.execute("SELECT name FROM categories WHERE kind IN ('income','expense')"):
        assert name in text, name
    for person in ("Jordan Lee", "Riley Patel", "Sam Rivera"):
        assert person not in text
    c = client.get("/reports/year/2026-01.csv")
    body = c.data.decode()
    assert c.status_code == 200 and "GUSTO PAYROLL" in body and "Riley Patel" in body
    assert "Month-end balance" in body


def test_annual_budget_shown(app, client, conn):
    conn.execute("UPDATE categories SET annual_budget=1200 WHERE name='Electric Bill'")
    conn.execute("UPDATE categories SET annual_budget=6000 WHERE name='Student Housing Rent'")
    conn.commit()
    d = year_end.year_data(conn, "2026-01")
    elec = next(l for l in d["expenses"] if l["name"] == "Electric Bill")
    head = next(l for l in d["expenses"] if l["name"] == "Facilities & Utilities")
    assert elec["annual"] == 1200 and head["annual"] == 1200
    assert d["annual_totals"]["expense_budget"] == 1200 and d["annual_totals"]["net_budget"] == 4800
    page = client.get("/reports/year?year=2026-01").get_data(as_text=True)
    assert "Annual budget" in page and "$1,200.00" in page and "$4,800.00" in page
    csv_text = year_end.year_csv(conn, "2026-01")
    assert "Annual budget" in csv_text.splitlines()[2]
    text = "\n".join(p.extract_text() for p in pdfplumber.open(io.BytesIO(year_end.year_pdf(conn, "2026-01"))).pages)
    assert "Annual budget" in text and "1,200.00" in text
