import io

import pdfplumber

from treasurer.board_pdf import build_board_pdf
from treasurer.db import connect
from conftest import sample


def test_monthly_report_has_no_prior_month_column(app, client):
    client.post("/upload/bank", data={"files": (io.BytesIO(sample("bank_statement_sample.csv")), "b.csv")},
                content_type="multipart/form-data")
    page = client.get("/reports/2026-10").data.decode()
    table = page.split("Statement of activities")[1].split("</table>")[0]
    assert "Prior month" not in table and "This month" in table and "Fiscal YTD" in table
    assert "$2,400.00" in table.split("Staff &amp; Payroll")[1].split("</tr>")[0]  # this month still there
    csv = client.get("/reports/2026-10.csv").data.decode()
    assert "Prior month" not in csv.splitlines()[2]
    conn = connect(app.config["DATABASE"])
    pdf, pages = build_board_pdf(conn, "2026-10", "VSU Wesley Foundation")
    with pdfplumber.open(io.BytesIO(pdf)) as d:
        text = "\n".join(p.extract_text() or "" for p in d.pages)
    header = next(l for l in text.splitlines() if "This month" in l)
    assert "Prior month" not in header and "Fiscal YTD" in header and pages <= 2
