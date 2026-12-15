import io

from treasurer.db import connect
from treasurer.reports import build_report
from conftest import sample


def load(client):
    client.post("/upload/bank", data={"files": (io.BytesIO(sample("bank_statement_sample.csv")), "b.csv")},
                content_type="multipart/form-data")


def missing_names(conn, month="2026-10"):
    return [m["description"] for m in build_report(conn, month)["receipts"]["missing"]]


def test_payroll_not_flagged_for_missing_receipt(app, client):
    load(client)
    conn = connect(app.config["DATABASE"])
    rep = build_report(conn, "2026-10")
    assert "GUSTO PAYROLL" not in missing_names(conn)
    assert "PUBLIX #1234 VALDOSTA GA" in missing_names(conn)
    assert rep["receipts"]["exempt_categories"] == ["City Utilities", "Electric Bill", "Gas Bill", "Internet", "Mortgage",
                                                    "Other Facilities", "Staff & Payroll"]
    assert rep["receipts"]["expense_count"] == 6  # 8 withdrawals minus payroll and the power bill
    page = client.get("/reports/2026-10").data.decode()
    assert "Not counted (no receipts needed): City Utilities, Electric Bill" in page
    tx = client.get("/transactions?filter=no_receipt&month=2026-10").data.decode()
    assert "GUSTO PAYROLL" not in tx and "PUBLIX" in tx


def test_receipt_needed_checkbox_in_settings(app, client):
    load(client)
    conn = connect(app.config["DATABASE"])
    cats = [r[0] for r in conn.execute("SELECT name FROM categories")]
    # Check payroll back on, uncheck Food & Fellowship
    form = {"action": "budgets"}
    form.update({f"receipt_{c}": "on" for c in cats if c != "Food & Fellowship"})
    client.post("/settings", data=form)
    names = missing_names(conn)
    assert "GUSTO PAYROLL" in names and "PUBLIX #1234 VALDOSTA GA" not in names
    assert "Receipt needed" in client.get("/settings").data.decode()


def test_board_pdf_counts_exclude_payroll(app, client):
    import pdfplumber
    from treasurer.board_pdf import build_board_pdf
    load(client)
    conn = connect(app.config["DATABASE"])
    pdf, _ = build_board_pdf(conn, "2026-10", "VSU Wesley Foundation")
    with pdfplumber.open(io.BytesIO(pdf)) as d:
        text = "\n".join(p.extract_text() or "" for p in d.pages)
    assert "0 of 6" in text  # withdrawals with a receipt, payroll and utilities not counted
