"""Student house: who lives in which room, and whether their rent is paid.

Rent is tracked as a running balance per resident:
  * Each month a resident lives in a room (any part of the month), that
    room's monthly rent is due.
  * Every rent payment from them counts toward it, in order, from their
    first month. So a lump sum at the start of the semester covers as many
    months as it pays for, and those months show as paid.
  * Payments are found by name: online payments counted as rent (Planning
    Center), photographed rent checks, and payments recorded by hand (cash,
    Venmo). A resident's "other names" (e.g. a parent who pays) count too.
"""
from datetime import date, timedelta

from .reports import month_bounds, shift_month

EARLY_PAYMENT_DAYS = 45   # payments this long before move-in still count (deposits / first month)


def _names(s):
    return {n.strip().lower() for n in (s or "").split(",") if n.strip()}


def month_of(d):
    return d[:7]


def months_between(first, last):
    out, m = [], first
    while m <= last:
        out.append(m)
        m = shift_month(m, 1)
    return out


def rooms(conn):
    return conn.execute("SELECT * FROM rooms ORDER BY sort, unit, room").fetchall()


def roster(conn, on=None):
    """{room_id: resident row} for who lives where on a given day."""
    on = on or date.today().isoformat()
    out = {}
    for r in conn.execute("SELECT * FROM residents WHERE move_in <= ? AND (move_out IS NULL OR move_out >= ?) "
                          "ORDER BY move_in", (on, on)):
        out[r["room_id"]] = r
    return out


def people(conn):
    """Residents grouped by person (the same name across room changes)."""
    groups = {}
    for r in conn.execute("SELECT r.*, rm.unit, rm.room, rm.rent FROM residents r JOIN rooms rm ON rm.id = r.room_id "
                          "ORDER BY r.move_in, r.id"):
        groups.setdefault(r["name"].strip().lower(), []).append(r)
    return groups


def _all_names(stays):
    names = set()
    for s in stays:
        names |= {s["name"].strip().lower()} | _names(s["other_names"])
    return names


def payments(conn, stays):
    """Every rent payment for this person: [{date, amount, how}], oldest first."""
    names = _all_names(stays)
    earliest = (date.fromisoformat(min(s["move_in"] for s in stays)) - timedelta(days=EARLY_PAYMENT_DAYS)).isoformat()
    out = []
    for d in conn.execute("SELECT date, gross, donor FROM donations WHERE kind='rent' AND date >= ?", (earliest,)):
        if (d["donor"] or "").strip().lower() in names:
            out.append({"date": d["date"], "amount": d["gross"], "how": "online"})
    for c in conn.execute(
            "SELECT c.amount, c.payer, COALESCE(t.date, b.received_date) AS date FROM checks c "
            "JOIN check_batches b ON b.id = c.batch_id LEFT JOIN transactions t ON t.id = c.transaction_id "
            "WHERE c.kind='rent' AND c.amount IS NOT NULL"):
        if (c["payer"] or "").strip().lower() in names and c["date"] >= earliest:
            out.append({"date": c["date"], "amount": c["amount"], "how": "check"})
    ids = [s["id"] for s in stays]
    for p in conn.execute(f"SELECT date, amount, note FROM rent_payments WHERE resident_id IN "
                          f"({','.join('?' * len(ids))})", ids):
        out.append({"date": p["date"], "amount": p["amount"], "how": p["note"] or "recorded by hand"})
    return sorted(out, key=lambda p: p["date"])


def dues(stays, through_month):
    """[(month, rent, stay)] for every month owed up to through_month."""
    out = []
    for s in stays:
        first = month_of(s["move_in"])
        last = month_of(s["move_out"]) if s["move_out"] else through_month
        for m in months_between(first, min(last, through_month)):
            out.append((m, s["rent"], s))
    return sorted(out, key=lambda x: x[0])


def ledger(conn, stays, month, today=None):
    """Rent status of one person for `month`, counting payments made to date."""
    today = today or date.today().isoformat()
    pays = [p for p in payments(conn, stays) if p["date"] <= today]
    paid = round(sum(p["amount"] for p in pays), 2)
    # Dues far enough ahead to show how far a lump sum reaches
    horizon = max(month, month_of(today))
    horizon_end = max([horizon] + [month_of(s["move_out"]) for s in stays if s["move_out"]])
    all_dues = dues(stays, shift_month(horizon_end, 12))
    remaining, paid_through, partial = paid, None, 0.0
    status_by_month = {}
    for m, rent, _ in all_dues:
        if remaining >= rent - 0.004:
            remaining = round(remaining - rent, 2)
            paid_through = m
            status_by_month[m] = "paid"
        elif remaining > 0.004:
            partial = remaining
            status_by_month[m] = "partial"
            remaining = 0.0
        else:
            status_by_month[m] = "unpaid"
    due_to_date = round(sum(r for m, r, _ in all_dues if m <= month), 2)
    this_month = [(r, s) for m, r, s in all_dues if m == month]
    lo, hi = month_bounds(month)
    return {
        "name": stays[-1]["name"],
        "stays": stays,
        "due_this_month": round(sum(r for r, _ in this_month), 2),
        "lives_here": bool(this_month),
        "status": status_by_month.get(month, "n/a"),
        "partial_amount": round(partial, 2) if status_by_month.get(month) == "partial" else 0.0,
        "paid_through": paid_through,
        "total_paid": paid,
        "balance": round(paid - due_to_date, 2),          # + credit / - owed, through this month
        "paid_in_month": round(sum(p["amount"] for p in pays if lo <= p["date"] <= hi), 2),
        "payments": pays,
    }


def rent_roll(conn, month, today=None):
    """Everyone who owes rent in `month`, with their status, plus totals."""
    rows = []
    for key, stays in people(conn).items():
        led = ledger(conn, stays, month, today)
        if led["lives_here"]:
            stay = next(s for s in reversed(stays) if month_of(s["move_in"]) <= month and
                        (not s["move_out"] or month_of(s["move_out"]) >= month))
            led["unit"], led["room"], led["rent"], led["resident_id"] = stay["unit"], stay["room"], stay["rent"], stay["id"]
            rows.append(led)
    order = {r["id"]: i for i, r in enumerate(rooms(conn))}
    rows.sort(key=lambda r: order.get(r["stays"][-1]["room_id"], 0))
    behind = [r for r in rows if r["status"] in ("unpaid", "partial")]
    room_count = len(rooms(conn))
    return {
        "month": month,
        "rows": rows,
        "expected": round(sum(r["due_this_month"] for r in rows), 2),
        "paid_count": sum(1 for r in rows if r["status"] == "paid"),
        "behind": behind,
        "owed": round(sum(-r["balance"] for r in rows if r["balance"] < 0), 2),
        "occupied": len(rows),
        "rooms": room_count,
    }


def unmatched_payments(conn, since=None):
    """Rent payments whose name doesn't belong to any resident (so they can be assigned)."""
    since = since or (date.today() - timedelta(days=200)).isoformat()
    known = set()
    for stays in people(conn).values():
        known |= _all_names(stays)
    out = []
    for d in conn.execute("SELECT date, gross AS amount, donor AS name FROM donations WHERE kind='rent' AND date >= ? "
                          "ORDER BY date DESC", (since,)):
        if (d["name"] or "").strip().lower() not in known:
            out.append({**dict(d), "how": "online"})
    for c in conn.execute(
            "SELECT COALESCE(t.date, b.received_date) AS date, c.amount, c.payer AS name FROM checks c "
            "JOIN check_batches b ON b.id=c.batch_id LEFT JOIN transactions t ON t.id=c.transaction_id "
            "WHERE c.kind='rent' AND c.amount IS NOT NULL ORDER BY date DESC"):
        if c["date"] >= since and (c["name"] or "").strip().lower() not in known:
            out.append({**dict(c), "how": "check"})
    return sorted(out, key=lambda p: p["date"], reverse=True)


def add_other_name(conn, resident_id, name):
    r = conn.execute("SELECT other_names FROM residents WHERE id=?", (resident_id,)).fetchone()
    names = [n.strip() for n in (r["other_names"] or "").split(",") if n.strip()]
    if name.strip().lower() not in {n.lower() for n in names}:
        names.append(name.strip())
    conn.execute("UPDATE residents SET other_names=? WHERE id=?", (", ".join(names), resident_id))


# ---------------------------------------------------------------- rent deposited at the bank

def rent_deposits(conn, start=None, end=None):
    """Bank deposits categorized Student Housing Rent, with how much of each is
    already accounted for (photographed rent checks, assignments to residents)."""
    from .db import RENT_CATEGORY
    sql = "SELECT * FROM transactions WHERE category=? AND amount > 0"
    params = [RENT_CATEGORY]
    if start:
        sql += " AND date >= ?"
        params.append(start)
    if end:
        sql += " AND date <= ?"
        params.append(end)
    out = []
    for t in conn.execute(sql + " ORDER BY date DESC, id DESC", params).fetchall():
        checks = conn.execute("SELECT payer, amount FROM checks WHERE transaction_id=? AND kind='rent' "
                              "AND amount IS NOT NULL", (t["id"],)).fetchall()
        assigned = conn.execute(
            "SELECT p.id, p.amount, r.name FROM rent_payments p JOIN residents r ON r.id = p.resident_id "
            "WHERE p.transaction_id=? ORDER BY p.id", (t["id"],)).fetchall()
        covered = round(sum(c["amount"] for c in checks) + sum(a["amount"] for a in assigned), 2)
        out.append({"tx": t, "checks": checks, "assigned": assigned,
                    "remaining": round(max(t["amount"] - covered, 0.0), 2)})
    return out


def assign_deposit(conn, tx_id, resident_id, amount=None):
    """Count all or part of a rent deposit as a resident's rent payment."""
    dep = next((d for d in rent_deposits(conn) if d["tx"]["id"] == tx_id), None)
    if dep is None:
        raise ValueError("That deposit isn't categorized as Student Housing Rent.")
    amount = dep["remaining"] if amount is None else round(abs(amount), 2)
    if amount <= 0:
        raise ValueError("This deposit is already fully assigned.")
    if amount > dep["remaining"] + 0.005:
        raise ValueError(f"Only {dep['remaining']:,.2f} of this deposit is left to assign.")
    conn.execute("INSERT INTO rent_payments(resident_id, date, amount, note, transaction_id) VALUES (?,?,?,?,?)",
                 (resident_id, dep["tx"]["date"], amount, "bank deposit", tx_id))
    return amount
