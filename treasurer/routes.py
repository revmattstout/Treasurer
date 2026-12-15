import csv
import hmac
import io
import os
import re
import time
from datetime import date

from flask import (Blueprint, Response, abort, current_app, flash, redirect, render_template,
                   request, send_from_directory, session, url_for)

from . import ai, services
from .categorize import apply_rules, rule_pattern_from_description
from .db import get_db, get_setting, reclassify_rent, set_setting
from .importers import ImportError_, parse_date, parse_amount
from .receipts import auto_match, candidates
from .reports import available_months, build_report, month_bounds, report_csv_text, report_for_ai, shift_month

bp = Blueprint("main", __name__)
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


@bp.app_context_processor
def inject_globals():
    conn = get_db()
    return {"org_name": get_setting(conn, "org_name", "VSU Wesley Foundation"),
            "ai_enabled": ai.enabled(),
            "login_required": bool(current_app.config.get("APP_PASSWORD"))}


def _categories(conn):
    return conn.execute(
        # Subcategories follow their heading (kind 'group'), in the heading's order
        "SELECT * FROM categories ORDER BY CASE kind WHEN 'income' THEN 0 WHEN 'payout' THEN 1 "
        "WHEN 'transfer' THEN 2 WHEN 'deposit' THEN 3 ELSE 4 END, COALESCE(parent, name), "
        "parent IS NOT NULL, COALESCE(sort, 999), name").fetchall()


def _back():
    b = request.form.get("back") or ""
    return b if b.startswith("/") and not b.startswith("//") else None


def _check_month(month):
    if not MONTH_RE.match(month or ""):
        abort(404)
    return month


# ---------------------------------------------------------------- auth

_failed_logins = {}  # ip -> list of failure timestamps
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 10


def _too_many_failures(ip):
    now = time.time()
    recent = [t for t in _failed_logins.get(ip, []) if now - t < LOGIN_WINDOW_SECONDS]
    _failed_logins[ip] = recent
    return len(recent) >= LOGIN_MAX_FAILURES


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if _too_many_failures(ip):
            flash("Too many incorrect attempts. Wait 15 minutes and try again.", "error")
            return render_template("login.html"), 429
        pw = current_app.config.get("APP_PASSWORD") or ""
        if pw and hmac.compare_digest(request.form.get("password", "").encode(), pw.encode()):
            _failed_logins.pop(ip, None)
            session.clear()
            session.permanent = True
            session["ok"] = True
            nxt = request.args.get("next") or ""
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("main.index"))
        _failed_logins.setdefault(ip, []).append(time.time())
        flash("Incorrect password.", "error")
    return render_template("login.html")


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("main.login"))


# ---------------------------------------------------------------- dashboard

@bp.route("/")
def index():
    conn = get_db()
    months = available_months(conn)
    latest = build_report(conn, months[0]) if months else None
    counts = {
        "transactions": conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0],
        "uncategorized": conn.execute("SELECT COUNT(*) FROM transactions WHERE category IS NULL").fetchone()[0],
        "donations": conn.execute("SELECT COUNT(*) FROM donations").fetchone()[0],
        "receipts": conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0],
        "unmatched_receipts": conn.execute("SELECT COUNT(*) FROM receipts WHERE transaction_id IS NULL").fetchone()[0],
    }
    imports = conn.execute("SELECT * FROM imports ORDER BY id DESC LIMIT 8").fetchall()
    bank_error = get_setting(conn, "simplefin_last_error") if get_setting(conn, "simplefin_access") else None
    pco_error = get_setting(conn, "pco_last_error") if get_setting(conn, "pco_credentials") else None
    from .reports import payout_suspects
    suspects = payout_suspects(conn)
    from .dedupe import find_pairs, giving_duplicates
    from .housing import rent_roll
    rent_now = rent_roll(conn, date.today().strftime("%Y-%m"))
    from .housing import deposits_overview
    deposits = deposits_overview(conn)
    return render_template("index.html", months=months, latest=latest, counts=counts, imports=imports,
                           bank_error=bank_error, pco_error=pco_error, rent_now=rent_now, deposits=deposits, suspects=suspects,
                           duplicate_count=len(find_pairs(conn)) + sum(len(g["remove"]) for g in giving_duplicates(conn)))


# ---------------------------------------------------------------- uploads

@bp.route("/upload")
def upload():
    from . import mailbox
    conn = get_db()
    return render_template("upload.html", mail=mailbox.config_status(),
                           mail_log=conn.execute("SELECT * FROM email_log ORDER BY id DESC LIMIT 15").fetchall())


@bp.route("/upload/bank", methods=["POST"])
def upload_bank():
    conn = get_db()
    account = request.form.get("account", "").strip() or None
    files = [f for f in request.files.getlist("files") if f.filename]
    if not files:
        flash("Choose at least one file.", "error")
        return redirect(url_for("main.upload"))
    for f in files:
        try:
            res = services.import_bank(conn, f.filename, f.read(), account)
        except (ImportError_, ai.AIError, ValueError) as e:
            flash(f"{f.filename}: {e}", "error")
            continue
        msg = f"{f.filename}: imported {res['added']} transactions"
        if res["skipped"]:
            msg += f" ({res['skipped']} already imported, skipped)"
        msg += f"; {res['categorized']} auto-categorized"
        if res["matched"]:
            msg += f"; {res['matched']} receipts matched"
        if res.get("checks_matched"):
            msg += f"; {res['checks_matched']} checks matched to deposits"
        flash(msg + ".", "success")
    return redirect(url_for("main.transactions", filter="uncategorized"))


@bp.route("/upload/giving", methods=["POST"])
def upload_giving():
    conn = get_db()
    platform = request.form.get("platform", "").strip() or None
    files = [f for f in request.files.getlist("files") if f.filename]
    if not files:
        flash("Choose at least one file.", "error")
        return redirect(url_for("main.upload"))
    for f in files:
        try:
            res = services.import_giving(conn, f.filename, f.read(), platform)
        except ImportError_ as e:
            flash(f"{f.filename}: {e}", "error")
            continue
        flash(f"{f.filename}: imported {res['added'] - res['rent']} gifts"
              + (f" and {res['rent']} rent payments" if res["rent"] else "")
              + (f"; {res['already']} already on file (fees updated from this file)" if res.get("already") else "")
              + (f" ({res['skipped']} already imported, skipped)" if res["skipped"] else "") + ".",
              "success")
    return redirect(url_for("main.donations"))


@bp.route("/upload/receipts", methods=["POST"])
def upload_receipts():
    conn = get_db()
    files = [f for f in request.files.getlist("files") if f.filename]
    if not files:
        flash("Choose at least one file.", "error")
        return redirect(url_for("main.upload"))
    use_ai = request.form.get("read_with_ai", "on") == "on"
    added = read = matched = 0
    for f in files:
        try:
            res = services.add_receipt_or_check(conn, current_app.config["RECEIPTS_DIR"], f.filename, f.read(),
                                                use_ai, source="uploaded")
        except ImportError_ as e:
            flash(f"{f.filename}: {e}", "error")
            continue
        if res.get("is_check"):
            flash(f"{f.filename} looks like a photo of checks, so it was added under Checks instead.", "success")
            continue
        added += 1
        read += res["read"]
        matched += res["matched"]
        if res["error"]:
            flash(f"{f.filename}: couldn't read automatically ({res['error']}). Fill it in by hand below.", "error")
    if added:
        msg = f"Uploaded {added} receipt(s)"
        if read:
            msg += f"; Claude read {read}"
        msg += f"; {matched} matched to bank transactions."
        flash(msg, "success")
    return redirect(url_for("main.receipts", filter="unmatched"))


@bp.route("/upload/checks", methods=["POST"])
def upload_checks():
    from .checks import add_batch
    conn = get_db()
    files = [f for f in request.files.getlist("files") if f.filename]
    if not files:
        flash("Choose at least one file.", "error")
        return redirect(url_for("main.upload"))
    try:
        deposited = parse_date(request.form["deposited"]) if request.form.get("deposited") else None
    except ValueError:
        deposited = None
    for f in files:
        try:
            r = add_batch(conn, current_app.config["RECEIPTS_DIR"], f.filename, f.read(), deposited, "uploaded")
        except ValueError as e:
            flash(f"{f.filename}: {e}", "error")
            continue
        msg = f"{f.filename}: read {r['checks']} check(s)"
        msg += "; matched to a bank deposit." if r["matched"] else "; the deposit isn't on a bank statement yet."
        if r.get("redacted") == 1:
            msg += " Account numbers blacked out."
        flash(msg, "success")
        if r["error"]:
            flash(f"{f.filename}: {r['error']}", "error")
        if r.get("redacted") == 0:
            flash(f"{f.filename}: {r['redaction_note']}", "error")
    return redirect(url_for("main.checks_page"))


@bp.route("/checks")
def checks_page():
    from .checks import deposit_candidates
    conn = get_db()
    flt = request.args.get("filter") or ""
    sql = "SELECT * FROM check_batches"
    if flt == "unmatched":
        sql += (" WHERE id IN (SELECT batch_id FROM checks WHERE transaction_id IS NULL) "
                "OR id NOT IN (SELECT batch_id FROM checks)")
    batches = conn.execute(sql + " ORDER BY received_date DESC, id DESC LIMIT 200").fetchall()
    items = {}
    for c in conn.execute(
            "SELECT c.*, t.date AS tx_date, t.description AS tx_description, t.amount AS tx_amount "
            "FROM checks c LEFT JOIN transactions t ON t.id = c.transaction_id ORDER BY c.id"):
        items.setdefault(c["batch_id"], []).append(c)
    cands = {b["id"]: deposit_candidates(conn, b["id"]) for b in batches
             if any(c["transaction_id"] is None for c in items.get(b["id"], []))}
    return render_template("checks.html", batches=batches, items=items, cands=cands, flt=flt)


@bp.route("/checks/<int:check_id>", methods=["POST"])
def update_check(check_id):
    from .checks import match_batch
    conn = get_db()
    f = request.form
    row = conn.execute("SELECT batch_id FROM checks WHERE id=?", (check_id,)).fetchone()
    if not row:
        abort(404)
    if f.get("delete"):
        conn.execute("DELETE FROM checks WHERE id=?", (check_id,))
        conn.commit()
        flash("Check removed.", "success")
        return redirect(_back() or url_for("main.checks_page"))
    try:
        amt = parse_amount(f.get("amount"))
        d = parse_date(f["check_date"]) if f.get("check_date") else None
    except ValueError as e:
        flash(str(e), "error")
        return redirect(_back() or url_for("main.checks_page"))
    kind = f.get("kind") if f.get("kind") in ("gift", "rent", "deposit", "other") else "gift"
    conn.execute("UPDATE checks SET payer=?, amount=?, check_date=?, check_number=?, memo=?, kind=? WHERE id=?",
                 (f.get("payer") or None, abs(amt) if amt is not None else None, d,
                  f.get("check_number") or None, f.get("memo") or None, kind, check_id))
    conn.commit()
    match_batch(conn, row["batch_id"])
    flash("Check saved.", "success")
    return redirect(_back() or url_for("main.checks_page"))


@bp.route("/checks/batch/<int:batch_id>/add", methods=["POST"])
def add_check_line(batch_id):
    from .checks import match_batch
    conn = get_db()
    f = request.form
    try:
        amt = parse_amount(f.get("amount"))
    except ValueError as e:
        flash(str(e), "error")
        return redirect(_back() or url_for("main.checks_page"))
    kind = f.get("kind") if f.get("kind") in ("gift", "rent", "deposit", "other") else "gift"
    conn.execute("INSERT INTO checks(batch_id, payer, amount, check_number, memo, kind) VALUES (?,?,?,?,?,?)",
                 (batch_id, f.get("payer") or None, abs(amt) if amt is not None else None,
                  f.get("check_number") or None, f.get("memo") or None, kind))
    conn.commit()
    match_batch(conn, batch_id)
    flash("Check added.", "success")
    return redirect(_back() or url_for("main.checks_page"))


@bp.route("/checks/batch/<int:batch_id>/match", methods=["POST"])
def match_check_batch(batch_id):
    conn = get_db()
    tx_id = request.form.get("transaction_id", type=int)
    if tx_id:
        from .checks import _link
        tx = conn.execute("SELECT * FROM transactions WHERE id=?", (tx_id,)).fetchone()
        ids = [r[0] for r in conn.execute("SELECT id FROM checks WHERE batch_id=?", (batch_id,))]
        if tx and ids:
            _link(conn, ids, tx)
            flash("Matched to the deposit.", "success")
    else:
        conn.execute("UPDATE checks SET transaction_id=NULL WHERE batch_id=?", (batch_id,))
        flash("Unmatched.", "success")
    conn.commit()
    return redirect(_back() or url_for("main.checks_page"))


@bp.route("/checks/batch/<int:batch_id>/file")
def check_file(batch_id):
    r = get_db().execute("SELECT stored_name FROM check_batches WHERE id=?", (batch_id,)).fetchone()
    if not r:
        abort(404)
    return send_from_directory(current_app.config["RECEIPTS_DIR"], r["stored_name"])


@bp.route("/checks/batch/<int:batch_id>/redact", methods=["POST"])
def redact_check_batch(batch_id):
    from . import ai, redact
    conn = get_db()
    if not ai.enabled():
        flash("Claude isn't turned on, so the account numbers can't be blacked out.", "error")
        return redirect(_back() or url_for("main.checks_page"))
    conn.execute("UPDATE check_batches SET redact_attempts=0 WHERE id=?", (batch_id,))
    status = redact.redact_batch(conn, current_app.config["RECEIPTS_DIR"], batch_id)
    if status == redact.DONE:
        flash("Account numbers blacked out.", "success")
    else:
        flash("Still couldn't confirm the account numbers are covered. Open the photo, and delete it if they show.",
              "error")
    return redirect(_back() or url_for("main.checks_page"))


@bp.route("/checks/batch/<int:batch_id>/to-receipt", methods=["POST"])
def check_batch_to_receipt(batch_id):
    from .checks import move_to_receipts
    r = move_to_receipts(get_db(), current_app.config["RECEIPTS_DIR"], batch_id)
    if r is None:
        abort(404)
    if r.get("id"):
        flash("Moved to Receipts" + (", and matched to the bank charge." if r["matched"] else "."), "success")
        return redirect(url_for("main.receipts"))
    flash("Removed from Checks, but the photo file was missing, so no receipt was added.", "error")
    return redirect(url_for("main.checks_page"))


@bp.route("/checks/batch/<int:batch_id>/delete", methods=["POST"])
def delete_check_batch(batch_id):
    conn = get_db()
    r = conn.execute("SELECT stored_name FROM check_batches WHERE id=?", (batch_id,)).fetchone()
    if r:
        try:
            os.remove(os.path.join(current_app.config["RECEIPTS_DIR"], r["stored_name"]))
        except FileNotFoundError:
            pass
        conn.execute("DELETE FROM checks WHERE batch_id=?", (batch_id,))
        conn.execute("DELETE FROM check_batches WHERE id=?", (batch_id,))
        conn.commit()
        flash("Check photo deleted.", "success")
    return redirect(url_for("main.checks_page"))


@bp.route("/upload/check-email", methods=["POST"])
def check_email():
    from . import mailbox
    conn = get_db()
    try:
        summary = mailbox.fetch_and_import(conn, current_app.config["RECEIPTS_DIR"])
    except mailbox.MailboxError as e:
        flash(str(e), "error")
        return redirect(url_for("main.upload"))
    flash(summary.message(), "success" if not summary.errors else "error")
    for err in summary.errors[:10]:
        flash(err, "error")
    return redirect(url_for("main.upload"))


# ---------------------------------------------------------------- transactions

@bp.route("/transactions")
def transactions():
    conn = get_db()
    month = request.args.get("month") or ""
    flt = request.args.get("filter") or ""
    q = request.args.get("q", "").strip()
    sql = ("SELECT t.*, r.id AS receipt_id, "
           "(SELECT COUNT(*) FROM checks c WHERE c.transaction_id = t.id) AS check_count FROM transactions t "
           "LEFT JOIN receipts r ON r.transaction_id = t.id WHERE 1=1")
    params = []
    if MONTH_RE.match(month):
        sql += " AND substr(t.date,1,7)=?"
        params.append(month)
    if flt == "uncategorized":
        sql += " AND t.category IS NULL"
    elif flt == "no_receipt":
        sql += (" AND r.id IS NULL AND t.amount < 0 AND COALESCE((SELECT receipt_required FROM categories "
                "WHERE name = t.category), 1) = 1")
    cat = request.args.get("cat") or ""
    if cat:
        # A heading (like Facilities & Utilities) includes everything under it
        sql += " AND (t.category=? OR t.category IN (SELECT name FROM categories WHERE parent=?))"
        params += [cat, cat]
    if q:
        sql += " AND t.description LIKE ?"
        params.append(f"%{q}%")
    sql += " ORDER BY t.date DESC, t.id DESC LIMIT 1000"
    rows = conn.execute(sql, params).fetchall()
    total = round(sum(r["amount"] for r in rows), 2) if (cat or q) else None
    return render_template("transactions.html", rows=rows, categories=_categories(conn),
                           months=available_months(conn), month=month, flt=flt, q=q, cat=cat, total=total)


@bp.route("/transactions/<int:tx_id>/category", methods=["POST"])
def set_category(tx_id):
    conn = get_db()
    cat = request.form.get("category") or None
    tx = conn.execute("SELECT * FROM transactions WHERE id=?", (tx_id,)).fetchone()
    if not tx:
        abort(404)
    conn.execute("UPDATE transactions SET category=?, category_source=? WHERE id=?",
                 (cat, "manual" if cat else None, tx_id))
    if cat and request.form.get("remember"):
        pattern = rule_pattern_from_description(tx["description"])
        conn.execute("INSERT INTO rules(pattern, category, priority) VALUES (?,?,?)", (pattern, cat, 10))
        conn.commit()
        n = apply_rules(conn)
        flash(f"Saved rule “{pattern}” → {cat}; applied to {n} more transaction(s).", "success")
    conn.commit()
    return redirect(_back() or url_for("main.transactions"))


@bp.route("/transactions/<int:tx_id>/notes", methods=["POST"])
def set_notes(tx_id):
    conn = get_db()
    conn.execute("UPDATE transactions SET notes=? WHERE id=?", (request.form.get("notes") or None, tx_id))
    conn.commit()
    return redirect(_back() or url_for("main.transactions"))


@bp.route("/transactions/fix-payouts", methods=["POST"])
def fix_payouts():
    from .reports import payout_suspects
    conn = get_db()
    ids = [t["id"] for t in payout_suspects(conn)]
    conn.executemany("UPDATE transactions SET category='Online Giving Payout', category_source='manual' WHERE id=?",
                     [(i,) for i in ids])
    conn.commit()
    flash(f"{len(ids)} payout deposit{'s are' if len(ids) != 1 else ' is'} now categorized Online Giving Payout, "
          "so that money is counted once (from the giving records).", "success")
    return redirect(_back() or url_for("main.index"))


@bp.route("/transactions/apply-rules", methods=["POST"])
def run_rules():
    n = apply_rules(get_db(), only_uncategorized=not request.form.get("all"))
    flash(f"Rules categorized {n} transaction(s).", "success")
    return redirect(_back() or url_for("main.transactions"))


@bp.route("/transactions/suggest", methods=["POST"])
def suggest():
    conn = get_db()
    if not ai.enabled():
        flash("Set ANTHROPIC_API_KEY to use Claude suggestions.", "error")
        return redirect(url_for("main.transactions"))
    rows = conn.execute("SELECT id, date, description, amount FROM transactions WHERE category IS NULL "
                        "ORDER BY date DESC LIMIT 200").fetchall()
    if not rows:
        flash("Nothing to categorize.", "success")
        return redirect(url_for("main.transactions"))
    cats = _categories(conn)
    income = [c["name"] for c in cats if c["kind"] in ("income", "payout", "transfer", "deposit")]
    expense = [c["name"] for c in cats if c["kind"] in ("expense", "transfer", "deposit")]
    try:
        result = ai.suggest_categories([dict(r) for r in rows], income, expense)
    except ai.AIError as e:
        flash(str(e), "error")
        return redirect(url_for("main.transactions"))
    for tx_id, cat in result.items():
        conn.execute("UPDATE transactions SET category=?, category_source='ai' WHERE id=? AND category IS NULL",
                     (cat, tx_id))
    conn.commit()
    flash(f"Claude suggested categories for {len(result)} of {len(rows)} transactions. "
          "They're marked “AI” — please review them.", "success")
    return redirect(_back() or url_for("main.transactions"))


# ---------------------------------------------------------------- donations

@bp.route("/donations")
def donations():
    conn = get_db()
    month = request.args.get("month") or ""
    kind = request.args.get("kind") if request.args.get("kind") in ("gift", "rent", "deposit") else ""
    sql, params = "SELECT * FROM donations WHERE 1=1", []
    if MONTH_RE.match(month):
        sql += " AND substr(date,1,7)=?"
        params.append(month)
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    rows = conn.execute(sql + " ORDER BY date DESC, id DESC LIMIT 2000", params).fetchall()
    from .housing import rent_deposits
    lo, hi = month_bounds(month) if MONTH_RE.match(month) else (None, None)
    deposits = rent_deposits(conn, lo, hi) if kind != "gift" else []
    residents = conn.execute("SELECT r.id, r.name, rm.unit, rm.room, r.move_out FROM residents r "
                             "JOIN rooms rm ON rm.id = r.room_id ORDER BY r.move_out IS NOT NULL, r.name").fetchall()
    # Names that belong to residents (or someone who pays for them): a "gift" from
    # one of these is often rent paid to the General fund
    resident_names = set()
    for r in conn.execute("SELECT name, other_names FROM residents"):
        resident_names.add(r["name"].strip().lower())
        resident_names |= {n.strip().lower() for n in (r["other_names"] or "").split(",") if n.strip()}
    return render_template("donations.html", rows=rows, months=available_months(conn), month=month, kind=kind,
                           deposits=deposits, residents=residents, resident_names=resident_names)


@bp.route("/rent-deposits/<int:tx_id>/assign", methods=["POST"])
def assign_rent_deposit(tx_id):
    from .housing import assign_deposit
    conn = get_db()
    try:
        amt = parse_amount(request.form.get("amount")) if request.form.get("amount") else None
        res = conn.execute("SELECT name FROM residents WHERE id=?", (request.form.get("resident_id", type=int),)).fetchone()
        if not res:
            raise ValueError("Choose a resident.")
        kind = request.form.get("kind")
        n = assign_deposit(conn, tx_id, request.form.get("resident_id", type=int), amt, kind)
        conn.commit()
        what = "security deposit" if kind == "deposit" else "rent"
        flash(f"{n:,.2f} of that deposit now counts as {res['name']}'s {what}.", "success")
    except ValueError as e:
        flash(str(e), "error")
    return redirect(_back() or url_for("main.donations", kind="rent"))


@bp.route("/rent-payments/<int:pid>/delete", methods=["POST"])
def delete_rent_payment(pid):
    conn = get_db()
    conn.execute("DELETE FROM rent_payments WHERE id=?", (pid,))
    conn.commit()
    flash("Assignment removed.", "success")
    return redirect(_back() or url_for("main.donations", kind="rent"))


@bp.route("/donations/<int:don_id>/kind", methods=["POST"])
def set_donation_kind(don_id):
    """Count an online payment as a gift or as rent, e.g. a resident who paid
    rent but picked the General fund in Planning Center."""
    conn = get_db()
    d = conn.execute("SELECT * FROM donations WHERE id=?", (don_id,)).fetchone()
    if not d:
        abort(404)
    choice = request.form.get("kind")
    if choice == "auto":
        from .db import deposit_patterns, fund_kind, rent_patterns
        kind = fund_kind(d["fund"], rent_patterns(conn), deposit_patterns(conn))
        conn.execute("UPDATE donations SET kind=?, kind_source=NULL WHERE id=?", (kind, don_id))
        flash(f"{d['donor']}'s {d['date']} payment is back to being sorted by its fund ({d['fund']}).", "success")
    elif choice in ("gift", "rent", "deposit"):
        conn.execute("UPDATE donations SET kind=?, kind_source='manual' WHERE id=?", (choice, don_id))
        label = {"rent": "rent", "gift": "a gift", "deposit": "a security deposit"}[choice]
        flash(f"{d['donor']}'s {d['date']} payment of {d['gross']:,.2f} now counts as {label}.", "success")
    from .db import infer_fee_covered
    infer_fee_covered(conn)
    conn.commit()
    return redirect(_back() or url_for("main.donations"))


# ---------------------------------------------------------------- housing

def _date_or_none(v):
    return parse_date(v) if v else None


@bp.route("/housing", methods=["GET", "POST"])
def housing():
    from . import housing as h
    conn = get_db()
    if request.method == "POST":
        f, action = request.form, request.form.get("action")
        try:
            if action == "assign":
                name = (f.get("name") or "").strip()
                if not name:
                    raise ValueError("Enter the student's name.")
                move_in = _date_or_none(f.get("move_in")) or date.today().isoformat()
                room_id = f.get("room_id", type=int)
                rent = conn.execute("SELECT rent FROM rooms WHERE id=?", (room_id,)).fetchone()[0]
                # New residents owe a security deposit of one month's rent
                conn.execute("INSERT INTO residents(name, room_id, move_in, other_names, deposit_due) VALUES (?,?,?,?,?)",
                             (name, room_id, move_in, (f.get("other_names") or "").strip() or None, rent))
                flash(f"{name} added, moving in {move_in}. Security deposit due: {rent:,.2f}.", "success")
            elif action == "edit_resident":
                name = (f.get("name") or "").strip()
                move_in = _date_or_none(f.get("move_in"))
                move_out = _date_or_none(f.get("move_out"))
                if not name or not move_in:
                    raise ValueError("A name and move-in date are required.")
                if move_out and move_out < move_in:
                    raise ValueError("The move-out date is before the move-in date.")
                rid = f.get("id", type=int)
                current = conn.execute("SELECT room_id FROM residents WHERE id=?", (rid,)).fetchone()
                room_id = f.get("room_id", type=int) or current["room_id"]
                if not conn.execute("SELECT 1 FROM rooms WHERE id=?", (room_id,)).fetchone():
                    raise ValueError("Choose a room.")
                ob = parse_amount(f.get("opening_balance")) if (f.get("opening_balance") or "").strip() else None
                dep = parse_amount(f.get("deposit_due")) if (f.get("deposit_due") or "").strip() else 0.0
                conn.execute("UPDATE residents SET name=?, room_id=?, move_in=?, move_out=?, other_names=?, "
                             "opening_balance=?, deposit_due=?, deposit_prepaid=? WHERE id=?",
                             (name, room_id, move_in, move_out, (f.get("other_names") or "").strip() or None,
                              ob, abs(dep or 0), 1 if f.get("deposit_prepaid") else 0, rid))
                flash(f"{name} saved.", "success")
            elif action == "move_out":
                when = _date_or_none(f.get("move_out")) or date.today().isoformat()
                conn.execute("UPDATE residents SET move_out=? WHERE id=?", (when, f.get("id", type=int)))
                flash(f"Moved out as of {when}. Their history and payments are kept. If they paid a security "
                      "deposit, it's now listed under Security deposits as a refund due.", "success")
            elif action == "delete_resident":
                conn.execute("DELETE FROM residents WHERE id=?", (f.get("id", type=int),))
                flash("Resident removed (entered by mistake).", "success")
            elif action == "edit_room":
                conn.execute("UPDATE rooms SET unit=?, room=?, rent=? WHERE id=?",
                             (f.get("unit").strip(), f.get("room").strip(), abs(parse_amount(f.get("rent")) or 0),
                              f.get("id", type=int)))
                flash("Room saved. The new rent applies to every month, including past ones.", "success")
            elif action == "add_room":
                srt = conn.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM rooms").fetchone()[0]
                conn.execute("INSERT INTO rooms(unit, room, rent, sort) VALUES (?,?,?,?)",
                             (f.get("unit").strip(), f.get("room").strip(), abs(parse_amount(f.get("rent")) or 0), srt))
                flash("Room added.", "success")
            elif action == "delete_room":
                rid = f.get("id", type=int)
                if conn.execute("SELECT 1 FROM residents WHERE room_id=?", (rid,)).fetchone():
                    flash("That room has residents on record, so it can't be deleted.", "error")
                else:
                    conn.execute("DELETE FROM rooms WHERE id=?", (rid,))
                    flash("Room deleted.", "success")
            conn.commit()
        except (ValueError, AttributeError) as e:
            flash(str(e) or "Please check the form.", "error")
        return redirect(_back() or url_for("main.housing"))

    as_of = request.args.get("as_of") or date.today().isoformat()
    try:
        as_of = parse_date(as_of)
    except ValueError:
        as_of = date.today().isoformat()
    month = as_of[:7]
    roll = {r["resident_id"]: r for r in h.rent_roll(conn, month)["rows"]}
    units = {}
    occupants = h.roster(conn, as_of)
    for rm in h.rooms(conn):
        units.setdefault(rm["unit"], []).append((rm, occupants.get(rm["id"])))
    past = conn.execute("SELECT r.*, rm.unit, rm.room FROM residents r JOIN rooms rm ON rm.id = r.room_id "
                        "WHERE r.move_out IS NOT NULL AND r.move_out < ? ORDER BY r.move_out DESC LIMIT 30",
                        (as_of,)).fetchall()
    upcoming = conn.execute("SELECT r.*, rm.unit, rm.room FROM residents r JOIN rooms rm ON rm.id = r.room_id "
                            "WHERE r.move_in > ? ORDER BY r.move_in", (as_of,)).fetchall()
    return render_template("housing.html", units=units, roll=roll, as_of=as_of, past=past, upcoming=upcoming,
                           all_rooms=h.rooms(conn),
                           total_rooms=sum(len(v) for v in units.values()), occupied=len(occupants))


@bp.route("/housing/rent", methods=["GET", "POST"])
def housing_rent():
    from . import housing as h
    conn = get_db()
    month = request.args.get("month") or date.today().strftime("%Y-%m")
    if not MONTH_RE.match(month):
        month = date.today().strftime("%Y-%m")
    if request.method == "POST":
        f, action = request.form, request.form.get("action")
        try:
            if action == "record":
                amt = abs(parse_amount(f.get("amount")) or 0)
                if not amt:
                    raise ValueError("Enter the amount.")
                conn.execute("INSERT INTO rent_payments(resident_id, date, amount, note) VALUES (?,?,?,?)",
                             (f.get("resident_id", type=int), _date_or_none(f.get("date")) or date.today().isoformat(),
                              amt, (f.get("note") or "").strip() or None))
                flash(f"Recorded a {amt:,.2f} rent payment. If it was deposited in the bank, categorize that "
                      "deposit as Student Housing Rent so the report's totals include it.", "success")
            elif action == "tracking_start":
                v = (f.get("start") or "").strip()
                if v and not MONTH_RE.match(v):
                    raise ValueError("Pick a month.")
                set_setting(conn, "rent_tracking_start", v)
                flash(f"Rent is now tracked from {v}." if v else
                      "Rent tracking now starts with the earliest rent payment on record.", "success")
            elif action == "summer_policy":
                picked = sorted({m for m in f.getlist("months") if m.isdigit() and 1 <= int(m) <= 12})
                last = (f.get("through") or "").strip()
                if last and not (last.isdigit() and len(last) == 4):
                    raise ValueError("Enter the last year summers were half price, like 2026.")
                set_setting(conn, "summer_half_months", ",".join(m.zfill(2) for m in picked))
                set_setting(conn, "summer_half_through", last)
                flash("Saved the half-price summer months." if picked and last else
                      "Summers are now charged full rent in every year.", "success")
            elif action == "assign_name":
                h.add_other_name(conn, f.get("resident_id", type=int), f.get("name", ""))
                flash(f"Payments from “{f.get('name')}” now count toward that resident's rent.", "success")
            conn.commit()
        except ValueError as e:
            flash(str(e), "error")
        return redirect(url_for("main.housing_rent", month=month))
    roll = h.rent_roll(conn, month)
    residents = conn.execute("SELECT r.id, r.name, rm.unit, rm.room FROM residents r JOIN rooms rm ON rm.id=r.room_id "
                             "ORDER BY r.name").fetchall()
    months = sorted({month, date.today().strftime("%Y-%m")} |
                    {shift_month(date.today().strftime("%Y-%m"), d) for d in range(-11, 4)}, reverse=True)
    unassigned = [d for d in h.rent_deposits(conn) if d["remaining"] > 0.004]
    return render_template("housing_rent.html", roll=roll, month=month, months=months, residents=residents,
                           unmatched=h.unmatched_payments(conn), unassigned=unassigned,
                           start_chosen=get_setting(conn, "rent_tracking_start"),
                           summer=h.summer_policy(conn))


@bp.route("/housing/deposits", methods=["GET", "POST"])
def housing_deposits():
    from . import housing as h
    conn = get_db()
    if request.method == "POST":
        f, action = request.form, request.form.get("action")
        rid = f.get("resident_id", type=int)
        try:
            if action == "refund":
                amt = parse_amount(f.get("amount"))
                if amt is None:
                    raise ValueError("Enter the amount refunded (0 if all of it was kept).")
                conn.execute("UPDATE residents SET deposit_refund_date=?, deposit_refund_amount=?, deposit_refund_note=? "
                             "WHERE id=?", (_date_or_none(f.get("date")) or date.today().isoformat(), abs(amt),
                                            (f.get("note") or "").strip() or None, rid))
                flash("Refund recorded. If you wrote a check, categorize it as Security Deposits on the Transactions "
                      "page so it isn't counted as an expense.", "success")
            elif action == "undo_refund":
                conn.execute("UPDATE residents SET deposit_refund_date=NULL, deposit_refund_amount=NULL, "
                             "deposit_refund_note=NULL WHERE id=?", (rid,))
                flash("Refund removed.", "success")
            elif action == "record":
                amt = abs(parse_amount(f.get("amount")) or 0)
                if not amt:
                    raise ValueError("Enter the amount.")
                conn.execute("INSERT INTO rent_payments(resident_id, date, amount, note, kind) VALUES (?,?,?,?, 'deposit')",
                             (rid, _date_or_none(f.get("date")) or date.today().isoformat(), amt,
                              (f.get("note") or "").strip() or None))
                flash(f"Recorded a {amt:,.2f} security deposit.", "success")
            conn.commit()
        except ValueError as e:
            flash(str(e), "error")
        return redirect(url_for("main.housing_deposits"))
    overview = h.deposits_overview(conn)
    residents = conn.execute("SELECT r.id, r.name, rm.unit, rm.room FROM residents r JOIN rooms rm ON rm.id=r.room_id "
                             "WHERE r.move_out IS NULL OR r.move_out >= ? ORDER BY r.name",
                             (date.today().isoformat(),)).fetchall()
    return render_template("housing_deposits.html", o=overview, residents=residents, today=date.today().isoformat())


# ---------------------------------------------------------------- receipts

@bp.route("/receipts")
def receipts():
    conn = get_db()
    flt = request.args.get("filter") or ""
    sql = ("SELECT r.*, t.date AS tx_date, t.description AS tx_description, t.amount AS tx_amount "
           "FROM receipts r LEFT JOIN transactions t ON t.id = r.transaction_id")
    if flt == "unmatched":
        sql += " WHERE r.transaction_id IS NULL"
    rows = conn.execute(sql + " ORDER BY COALESCE(r.date, r.uploaded_at) DESC, r.id DESC").fetchall()
    cands = {r["id"]: candidates(conn, r["amount"], r["date"]) for r in rows if not r["transaction_id"]}
    return render_template("receipts.html", rows=rows, cands=cands, flt=flt,
                           categories=[c["name"] for c in _categories(conn) if c["kind"] == "expense"])


@bp.route("/receipts/<int:rid>/file")
def receipt_file(rid):
    r = get_db().execute("SELECT stored_name FROM receipts WHERE id=?", (rid,)).fetchone()
    if not r:
        abort(404)
    resp = send_from_directory(current_app.config["RECEIPTS_DIR"], r["stored_name"])
    if r["stored_name"].endswith((".html", ".txt")):
        # A saved email: show it, but never run its scripts, submit its forms
        # or load remote content (tracking pixels).
        resp.headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        if r["stored_name"].endswith(".txt"):
            resp.mimetype = "text/plain"
            resp.charset = "utf-8"
    return resp


@bp.route("/receipts/<int:rid>", methods=["POST"])
def update_receipt(rid):
    conn = get_db()
    f = request.form
    try:
        d = parse_date(f["date"]) if f.get("date") else None
        amt = abs(parse_amount(f.get("amount")) or 0) or None
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("main.receipts"))
    conn.execute("UPDATE receipts SET date=?, amount=?, vendor=?, category=?, purpose=? WHERE id=?",
                 (d, amt, f.get("vendor") or None, f.get("category") or None, f.get("purpose") or None, rid))
    conn.commit()
    if auto_match(conn, rid):
        flash("Receipt saved and matched to a bank transaction.", "success")
    else:
        flash("Receipt saved.", "success")
    return redirect(_back() or url_for("main.receipts"))


@bp.route("/receipts/<int:rid>/match", methods=["POST"])
def match_receipt(rid):
    conn = get_db()
    tx_id = request.form.get("transaction_id", type=int)
    if tx_id:
        conn.execute("UPDATE receipts SET transaction_id=NULL WHERE transaction_id=?", (tx_id,))
    conn.execute("UPDATE receipts SET transaction_id=? WHERE id=?", (tx_id, rid))
    r = conn.execute("SELECT category FROM receipts WHERE id=?", (rid,)).fetchone()
    if tx_id and r and r["category"]:
        conn.execute("UPDATE transactions SET category=?, category_source='manual' "
                     "WHERE id=? AND category IS NULL", (r["category"], tx_id))
    conn.commit()
    flash("Receipt matched." if tx_id else "Receipt unmatched.", "success")
    return redirect(_back() or url_for("main.receipts"))


@bp.route("/receipts/<int:rid>/delete", methods=["POST"])
def delete_receipt(rid):
    conn = get_db()
    r = conn.execute("SELECT stored_name FROM receipts WHERE id=?", (rid,)).fetchone()
    if r:
        try:
            os.remove(os.path.join(current_app.config["RECEIPTS_DIR"], r["stored_name"]))
        except FileNotFoundError:
            pass
        conn.execute("DELETE FROM receipts WHERE id=?", (rid,))
        conn.commit()
        flash("Receipt deleted.", "success")
    return redirect(url_for("main.receipts"))


# ---------------------------------------------------------------- reports

@bp.route("/reports")
def reports():
    months = available_months(get_db())
    if months:
        return redirect(url_for("main.report", month=months[0]))
    flash("Upload a bank statement or giving records first.", "error")
    return redirect(url_for("main.upload"))


@bp.route("/reports/<month>")
def report(month):
    conn = get_db()
    _check_month(month)
    rep = build_report(conn, month)
    narrative = conn.execute("SELECT * FROM narratives WHERE month=?", (month,)).fetchone()
    return render_template("report.html", r=rep, months=available_months(conn), narrative=narrative,
                           rent_funds=get_setting(conn, "rent_funds", "Rent"))


@bp.route("/reports/<month>/narrative", methods=["POST"])
def report_narrative(month):
    conn = get_db()
    _check_month(month)
    if request.form.get("text") is not None:
        text = request.form["text"].strip()
        if text:
            conn.execute("INSERT INTO narratives(month, text) VALUES (?,?) ON CONFLICT(month) "
                         "DO UPDATE SET text=excluded.text, created_at=datetime('now')", (month, text))
        else:
            conn.execute("DELETE FROM narratives WHERE month=?", (month,))
        conn.commit()
        flash("Narrative saved.", "success")
        return redirect(url_for("main.report", month=month))
    if not ai.enabled():
        flash("Set ANTHROPIC_API_KEY to have Claude draft a narrative, or write one yourself.", "error")
        return redirect(url_for("main.report", month=month))
    try:
        text = ai.write_narrative(report_for_ai(build_report(conn, month)), get_setting(conn, "org_name"))
    except ai.AIError as e:
        flash(str(e), "error")
        return redirect(url_for("main.report", month=month))
    conn.execute("INSERT INTO narratives(month, text) VALUES (?,?) ON CONFLICT(month) "
                 "DO UPDATE SET text=excluded.text, created_at=datetime('now')", (month, text))
    conn.commit()
    flash("Claude drafted a narrative. Review and edit it before sharing.", "success")
    return redirect(url_for("main.report", month=month))


@bp.route("/reports/<month>/email", methods=["POST"])
def report_email(month):
    from . import mailer
    conn = get_db()
    _check_month(month)
    try:
        mailer.send_report(current_app._get_current_object(), conn, month)
    except mailer.MailerError as e:
        flash(f"Couldn't email the report: {e}", "error")
    else:
        flash(f"Emailed the {month} report to {', '.join(mailer.recipients(conn))}.", "success")
    return redirect(url_for("main.report", month=month))


@bp.route("/reports/year")
def year_end():
    from .year_end import fiscal_years, year_data
    conn = get_db()
    years = fiscal_years(conn)
    if not years:
        flash("Upload a bank statement or giving records first.", "error")
        return redirect(url_for("main.upload"))
    first = request.args.get("year") or years[0][0]
    if not MONTH_RE.match(first):
        abort(404)
    return render_template("year_end.html", years=years, first=first, d=year_data(conn, first))


@bp.route("/reports/year/<first>.<fmt>")
def year_end_file(first, fmt):
    from .year_end import year_csv, year_label, year_pdf
    conn = get_db()
    _check_month(first)
    name = f"Wesley Year-End Report {year_label(first)}"
    if fmt == "pdf":
        logo = os.path.join(current_app.static_folder, "logo.png")
        disp = "attachment" if request.args.get("download") else "inline"
        return Response(year_pdf(conn, first, logo if os.path.exists(logo) else None), mimetype="application/pdf",
                        headers={"Content-Disposition": f'{disp}; filename="{name}.pdf"'})
    if fmt == "csv":
        return Response(year_csv(conn, first), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})
    abort(404)


@bp.route("/reports/<month>/board.pdf")
def report_board_pdf(month):
    from .board_pdf import build_board_pdf
    conn = get_db()
    _check_month(month)
    logo = os.path.join(current_app.static_folder, "logo.png")
    pdf, _ = build_board_pdf(conn, month, get_setting(conn, "org_name", "VSU Wesley Foundation"),
                             logo if os.path.exists(logo) else None)
    disp = "attachment" if request.args.get("download") else "inline"
    return Response(pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": f'{disp}; filename="Wesley Treasurer\'s Report {month}.pdf"'})


@bp.route("/reports/<month>.csv")
def report_csv(month):
    conn = get_db()
    _check_month(month)
    return Response(report_csv_text(conn, month), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=wesley-report-{month}.csv"})



# ---------------------------------------------------------------- duplicates

@bp.route("/duplicates", methods=["GET", "POST"])
def duplicates():
    from .dedupe import analyze, giving_duplicates, merge_pairs, remove_giving_duplicates, unify_names
    conn = get_db()
    pairs, aliases = analyze(conn)
    giving = giving_duplicates(conn)
    if request.method == "POST" and request.form.get("what") == "giving":
        chosen = {int(x) for x in request.form.getlist("gift")}
        n = remove_giving_duplicates(conn, giving, chosen)
        flash(f"Removed {n} duplicate online payment{'s' if n != 1 else ''}.", "success")
        return redirect(url_for("main.duplicates"))
    if request.method == "POST":
        chosen = set(request.form.getlist("pair"))
        selected = [(s_, u) for s_, u in pairs if f"{s_['id']}-{u['id']}" in chosen]
        n = merge_pairs(conn, selected)
        msg = (f"Removed {n} duplicate transaction{'s' if n != 1 else ''}. Categories, notes, receipts and checks "
               "from the removed copies were kept on the remaining ones.")
        if request.form.get("unify"):
            for old, new in unify_names(conn, aliases, only_default=False):
                msg += f" The bank account “{old}” is now called “{new}”."
        flash(msg, "success")
        return redirect(url_for("main.duplicates"))
    return render_template("duplicates.html", pairs=pairs, aliases=aliases, giving=giving)


# ---------------------------------------------------------------- bank connection (SimpleFIN)

@bp.route("/bank", methods=["GET", "POST"])
def bank():
    from . import simplefin
    conn = get_db()
    secret = current_app.secret_key
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action == "connect":
                accts = simplefin.connect_with_token(conn, secret, request.form.get("token", ""))
                flash(f"Connected. SimpleFIN found {len(accts)} account(s). Check the names below, then "
                      "click Sync now (or wait: it syncs automatically twice a day).", "success")
            elif action == "accounts":
                for a in conn.execute("SELECT id FROM simplefin_accounts").fetchall():
                    key = a["id"]
                    label = (request.form.get(f"label_{key}") or "").strip() or None
                    start = request.form.get(f"start_{key}") or None
                    if start:
                        start = parse_date(start)
                    before = conn.execute("SELECT label, name FROM simplefin_accounts WHERE id=?", (key,)).fetchone()
                    new_label = label or before["name"]
                    if before["label"] and new_label != before["label"]:
                        from .dedupe import rename_synced_account
                        rename_synced_account(conn, before["label"], new_label)  # past transactions too
                    conn.execute("UPDATE simplefin_accounts SET enabled=?, label=?, start_date=? WHERE id=?",
                                 (1 if request.form.get(f"enabled_{key}") else 0, new_label, start, key))
                conn.commit()
                flash("Account settings saved.", "success")
            elif action in ("sync", "resync"):
                r = simplefin.sync(conn, secret, lookback_days=45 if action == "resync" else None)
                flash(r["message"], "success")
                for e in r["errors"]:
                    flash(f"SimpleFIN: {e}", "error")
            elif action == "disconnect":
                simplefin.disconnect(conn)
                flash("Bank disconnected. Transactions already imported are kept. To stop SimpleFIN entirely, "
                      "also cancel the connection on the SimpleFIN Bridge website.", "success")
        except simplefin.SimpleFINError as e:
            set_setting(conn, "simplefin_last_error", str(e))
            conn.commit()
            flash(str(e), "error")
        except ValueError as e:
            flash(str(e), "error")
        return redirect(url_for("main.bank"))
    accounts = conn.execute("SELECT * FROM simplefin_accounts ORDER BY bank, name").fetchall()
    labels = [r[0] for r in conn.execute(
        "SELECT DISTINCT account FROM transactions WHERE account IS NOT NULL ORDER BY account")]
    return render_template("bank.html", connected=simplefin.connected(conn), accounts=accounts, labels=labels,
                           last_sync=get_setting(conn, "simplefin_last_sync"),
                           last_error=get_setting(conn, "simplefin_last_error"),
                           every=simplefin.SYNC_EVERY_HOURS)


# ---------------------------------------------------------------- Planning Center connection

@bp.route("/planning-center", methods=["GET", "POST"])
def planning_center_page():
    from . import planning_center as pco
    conn = get_db()
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action == "connect":
                org = pco.connect(conn, current_app.secret_key, request.form.get("app_id"), request.form.get("secret"))
                start = request.form.get("start")
                set_setting(conn, "pco_start_date", parse_date(start) if start else "")
                conn.commit()
                if pco.looks_right(conn, org):
                    flash(f"Connected to {org} in Planning Center. Click Sync now to bring in gifts and rent (the "
                          "first sync can take a few minutes while donor names are looked up).", "success")
                else:
                    flash(f"Connected, but the token belongs to “{org or 'an unknown organization'}”. Check that "
                          "below before syncing.", "error")
            elif action == "confirm_org":
                set_setting(conn, "pco_org_confirmed", "1")
                conn.commit()
                flash("Confirmed. Click Sync now to bring in gifts and rent.", "success")
            elif action == "sync":
                flash(pco.sync(conn, current_app.secret_key)["message"], "success")
            elif action == "start":
                v = request.form.get("start")
                set_setting(conn, "pco_start_date", parse_date(v) if v else "")
                set_setting(conn, "pco_synced_through", "")  # re-read from the new start date
                conn.commit()
                flash("Start date saved. The next sync reads from that date (payments already on file are skipped).",
                      "success")
            elif action == "disconnect":
                pco.disconnect(conn)
                flash("Disconnected from Planning Center. Payments already imported are kept. You can also delete "
                      "the personal access token in Planning Center.", "success")
        except pco.PCOError as e:
            set_setting(conn, "pco_last_error", str(e))
            conn.commit()
            flash(str(e), "error")
        except ValueError as e:
            flash(str(e), "error")
        return redirect(url_for("main.planning_center_page"))
    return render_template("planning_center.html", connected=pco.connected(conn),
                           org=get_setting(conn, "pco_org_name"), org_confirmed=bool(get_setting(conn, "pco_org_confirmed")),
                           last_sync=get_setting(conn, "pco_last_sync"), last_error=get_setting(conn, "pco_last_error"),
                           start=get_setting(conn, "pco_start_date") or pco.default_start(conn),
                           every=pco.SYNC_EVERY_HOURS,
                           count=conn.execute("SELECT COUNT(*) FROM donations WHERE fingerprint LIKE 'pco:%'").fetchone()[0])


# ---------------------------------------------------------------- settings

@bp.route("/settings", methods=["GET", "POST"])
def settings():
    conn = get_db()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "general":
            set_setting(conn, "org_name", request.form.get("org_name", "").strip() or "VSU Wesley Foundation")
            fy = request.form.get("fiscal_year_start_month", type=int) or 1
            set_setting(conn, "fiscal_year_start_month", str(min(max(fy, 1), 12)))
            thr = request.form.get("receipt_required_over", type=float)
            set_setting(conn, "receipt_required_over", str(thr if thr is not None else 25))
            flash("Settings saved.", "success")
        elif action == "report_email":
            raw = request.form.get("report_recipients", "")
            addrs = [a.strip() for a in raw.replace(";", ",").split(",") if a.strip()]
            bad = [a for a in addrs if not re.fullmatch(r"[^@\s,]+@[^@\s,]+\.[^@\s,]+", a)]
            if bad:
                flash("Not a valid email address: " + ", ".join(bad), "error")
                return redirect(url_for("main.settings"))
            set_setting(conn, "report_recipients", ", ".join(addrs))
            set_setting(conn, "report_schedule_enabled", "1" if request.form.get("enabled") else "0")
            hour = request.form.get("report_send_hour", type=int)
            set_setting(conn, "report_send_hour", str(min(max(hour if hour is not None else 8, 0), 23)))
            flash("Report email settings saved.", "success")
        elif action == "rent_funds":
            set_setting(conn, "rent_funds", request.form.get("rent_funds", "").strip())
            reclassify_rent(conn)
            n = conn.execute("SELECT COUNT(*) FROM donations WHERE kind='rent'").fetchone()[0]
            flash(f"Saved. {n} online payment(s) are now counted as rent.", "success")
        elif action == "budgets":
            for c in _categories(conn):
                v = request.form.get(f"budget_{c['name']}", "").strip()
                try:
                    b = parse_amount(v) if v else None
                except ValueError:
                    b = None
                # Annual budget: blank, or equal to monthly x 12, means "follow the monthly
                # budget" (stored as NULL); any other amount is kept as chosen.
                av = request.form.get(f"annual_{c['name']}", "").strip()
                try:
                    a = parse_amount(av) if av else None
                except ValueError:
                    a = None
                if a is not None and b is not None and abs(a - b * 12) < 0.005:
                    a = None
                conn.execute("UPDATE categories SET monthly_budget=?, annual_budget=? WHERE name=?",
                             (b, a, c["name"]))
                if c["kind"] == "expense":
                    conn.execute("UPDATE categories SET receipt_required=?, monthly_bill=? WHERE name=?",
                                 (1 if request.form.get(f"receipt_{c['name']}") else 0,
                                  1 if request.form.get(f"bill_{c['name']}") else 0, c["name"]))
            flash("Budgets, receipt and bill settings saved.", "success")
        elif action == "add_category":
            name = request.form.get("name", "").strip()
            kind = request.form.get("kind")
            parent = request.form.get("parent") or None
            if parent and not conn.execute("SELECT 1 FROM categories WHERE name=? AND kind='group'",
                                           (parent,)).fetchone():
                parent = None
            if parent:
                kind = "expense"   # lines under a heading are expenses
            if name and kind in ("income", "expense", "payout", "transfer", "deposit"):
                conn.execute("INSERT OR IGNORE INTO categories(name, kind, parent) VALUES (?,?,?)",
                             (name, kind, parent))
                flash(f"Added category “{name}”" + (f" under {parent}." if parent else "."), "success")
        elif action == "rename_category":
            old, new = request.form.get("old"), request.form.get("new", "").strip()
            if old and new and old != new:
                conn.execute("UPDATE categories SET name=? WHERE name=?", (new, old))
                conn.execute("UPDATE receipts SET category=? WHERE category=?", (new, old))
                conn.execute("UPDATE categories SET parent=? WHERE parent=?", (new, old))
                flash(f"Renamed “{old}” to “{new}”.", "success")
        elif action == "delete_category":
            name = request.form.get("name")
            used = conn.execute("SELECT COUNT(*) FROM transactions WHERE category=?", (name,)).fetchone()[0]
            kids = conn.execute("SELECT COUNT(*) FROM categories WHERE parent=?", (name,)).fetchone()[0]
            if used:
                flash(f"“{name}” is used by {used} transaction(s); recategorize them first.", "error")
            elif kids:
                flash(f"“{name}” is a heading with {kids} categories under it; delete or move those first.",
                      "error")
            else:
                conn.execute("DELETE FROM rules WHERE category=?", (name,))
                conn.execute("DELETE FROM categories WHERE name=?", (name,))
                flash(f"Deleted “{name}”.", "success")
        elif action == "add_rule":
            pattern = request.form.get("pattern", "").strip()
            cat = request.form.get("category")
            if pattern and cat:
                conn.execute("INSERT INTO rules(pattern, category, priority) VALUES (?,?,?)",
                             (pattern, cat, 10))
                conn.commit()
                n = apply_rules(conn)
                flash(f"Added rule; categorized {n} transaction(s).", "success")
        elif action == "delete_rule":
            conn.execute("DELETE FROM rules WHERE id=?", (request.form.get("id", type=int),))
            flash("Rule deleted.", "success")
        conn.commit()
        return redirect(url_for("main.settings"))
    from . import mailer
    rules = conn.execute("SELECT * FROM rules ORDER BY category, pattern").fetchall()
    st = {k: get_setting(conn, k) for k in ("org_name", "fiscal_year_start_month", "receipt_required_over",
                                            "report_recipients", "report_schedule_enabled", "report_send_hour",
                                            "rent_funds")}
    next_date, next_month = mailer.next_send(conn)
    sends = conn.execute("SELECT * FROM report_sends ORDER BY id DESC LIMIT 12").fetchall()
    return render_template("settings.html", categories=_categories(conn), rules=rules, st=st,
                           mail_ok=mailer.configured(), next_date=next_date, next_month=next_month, sends=sends)


# ---------------------------------------------------------------- import history

@bp.route("/imports")
def imports():
    rows = get_db().execute("SELECT * FROM imports ORDER BY id DESC").fetchall()
    return render_template("imports.html", rows=rows)


@bp.route("/imports/<int:import_id>/undo", methods=["POST"])
def undo_import(import_id):
    conn = get_db()
    imp = conn.execute("SELECT * FROM imports WHERE id=?", (import_id,)).fetchone()
    if not imp:
        abort(404)
    if imp["kind"] == "bank":
        conn.execute("UPDATE receipts SET transaction_id=NULL WHERE transaction_id IN "
                     "(SELECT id FROM transactions WHERE import_id=?)", (import_id,))
        n = conn.execute("DELETE FROM transactions WHERE import_id=?", (import_id,)).rowcount
    else:
        n = conn.execute("DELETE FROM donations WHERE import_id=?", (import_id,)).rowcount
    conn.execute("DELETE FROM imports WHERE id=?", (import_id,))
    conn.commit()
    flash(f"Removed {n} row(s) from “{imp['filename']}”.", "success")
    return redirect(url_for("main.imports"))
