import io

import pdfplumber

from treasurer.board_pdf import build_board_pdf
from treasurer.db import connect
from treasurer.reports import build_report
from treasurer.year_end import year_data
from conftest import sample


def setup(app, client):
    client.post("/upload/bank", data={"files": (io.BytesIO(sample("bank_statement_sample.csv")), "b.csv")},
                content_type="multipart/form-data")
    conn = connect(app.config["DATABASE"])
    for name, b in (("Staff & Payroll", 2400), ("Food & Fellowship", 250), ("Electric Bill", 300),
                    ("Student Housing Rent", 6750), ("Grants", 500)):   # Grants: budgeted but no activity
        conn.execute("UPDATE categories SET monthly_budget=? WHERE name=?", (b, name))
    conn.commit()
    return conn


def test_monthly_report_totals_the_budget_column(app, client):
    conn = setup(app, client)
    s = build_report(conn, "2026-10")["summary"]
    assert (s["income_budget"], s["expense_budget"], s["net_budget"]) == (7250.0, 2950.0, 4300.0)
    page = client.get("/reports/2026-10").data.decode()
    for row, amount in (("Total income", "$7,250.00"), ("Total expenses", "$2,950.00"), ("Net income (loss)", "$4,300.00")):
        assert amount in page.split(row, 1)[1].split("</tr>")[0], row
    assert "Grants" in page  # budgeted income line shown even with no activity
    csv = client.get("/reports/2026-10.csv").data.decode()
    assert "Total,Income," in csv and ",7250.0" in csv and ",2950.0" in csv and ",4300.0" in csv


def test_board_pdf_totals_the_budget_column(app, client):
    conn = setup(app, client)
    pdf, _ = build_board_pdf(conn, "2026-10", "VSU Wesley Foundation")
    with pdfplumber.open(io.BytesIO(pdf)) as d:
        text = "\n".join(p.extract_text() or "" for p in d.pages)
    line = lambda start: next(l for l in text.splitlines() if l.startswith(start))
    assert "$7,250.00" in line("Total income") and "$2,950.00" in line("Total expenses")
    assert "$4,300.00" in line("Net income (loss)")


def test_year_end_totals_use_budget_for_the_period(app, client):
    conn = setup(app, client)
    d = year_data(conn, "2026-01")
    months = d["budget_months"]
    assert d["budget_totals"]["expense_budget"] == round(2950 * months, 2)
    csv = client.get("/reports/year/2026-01.csv").data.decode()
    assert str(round(2950.0 * months, 2)) in csv


def test_no_budgets_no_totals(app, client):
    client.post("/upload/bank", data={"files": (io.BytesIO(sample("bank_statement_sample.csv")), "b.csv")},
                content_type="multipart/form-data")
    conn = connect(app.config["DATABASE"])
    s = build_report(conn, "2026-10")["summary"]
    assert s["income_budget"] is None and s["net_budget"] is None


def test_better_worse_totals(app, client):
    conn = setup(app, client)
    rep = build_report(conn, "2026-10")
    s = rep["summary"]
    # Income: rent 0 vs 6,750 and grants 0 vs 500 -> worse by 7,250
    # Expenses: payroll on budget, food 15.30 under, utilities 101.59 under -> better by 116.89
    assert (s["income_variance"], s["expense_variance"], s["net_variance"]) == (-7250.0, 116.89, -7133.11)
    rent = next(l for l in rep["other_income"] if l["name"] == "Student Housing Rent")
    assert rent["variance"] == -6750.0  # income below budget is worse
    page = client.get("/reports/2026-10").data.decode()
    assert "Under / (over)" not in page and "Better / (worse)" in page
    assert "($7,250.00)" in page.split("Total income", 1)[1].split("</tr>")[0]
    assert "$116.89" in page.split("Total expenses", 1)[1].split("</tr>")[0]
    assert "($7,133.11)" in page.split("Net income (loss)", 1)[1].split("</tr>")[0]
    csv = client.get("/reports/2026-10.csv").data.decode()
    assert "Better / (worse)" in csv and ",-7250.0" in csv and ",116.89" in csv and ",-7133.11" in csv
    pdf, _ = build_board_pdf(conn, "2026-10", "VSU Wesley Foundation")
    with pdfplumber.open(io.BytesIO(pdf)) as d:
        text = "\n".join(p.extract_text() or "" for p in d.pages)
    line = lambda start: next(l for l in text.splitlines() if l.startswith(start))
    assert "($7,250.00)" in line("Total income") and "$116.89" in line("Total expenses")
    assert "($7,133.11)" in line("Net income (loss)")


def test_year_end_better_worse_totals(app, client):
    conn = setup(app, client)
    d = year_data(conn, "2026-01")
    vt = d["variance_totals"]
    assert vt["net_variance"] == round((vt["income_variance"] or 0) + (vt["expense_variance"] or 0), 2)
    from treasurer.reports import top_level
    assert vt["expense_variance"] == round(sum(l["variance"] for l in top_level(d["expenses"]) if l["variance"] is not None), 2)
    assert "Better / (worse)" in client.get("/reports/year/2026-01.csv").data.decode()
