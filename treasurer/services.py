"""Import operations shared by web uploads and the email inbox."""
from . import ai
from .db import deposit_patterns, fund_kind, is_rent_fund, rent_patterns
from .categorize import apply_rules
from .importers import (ImportError_, _with_occurrence, decode, parse_bank_file, parse_date,
                        parse_giving_csv)
from .receipts import auto_match, auto_match_all, mime_for, store_file


def _record_import(conn, kind, filename, note=None):
    cur = conn.execute("INSERT INTO imports(kind, filename, note) VALUES (?,?,?)", (kind, filename, note))
    return cur.lastrowid


def import_bank(conn, filename, data, account=None, source_note=None):
    """Import a bank statement. Raises ImportError_ / ai.AIError / ValueError."""
    note = None
    if filename.lower().endswith(".pdf"):
        if not ai.enabled():
            raise ImportError_("PDF statements need the Claude integration (set ANTHROPIC_API_KEY), "
                               "or download a CSV/OFX export from online banking instead.")
        stmt = ai.read_pdf_statement(data)
        records = [{"date": parse_date(t.date), "amount": round(t.amount, 2),
                    "description": t.description, "balance": t.balance,
                    "account": account or stmt.account_last4} for t in stmt.transactions]
        if stmt.ending_balance is not None and records:
            max(records, key=lambda r: r["date"])["balance"] = stmt.ending_balance
        _with_occurrence(records, lambda r: (r["date"], r["amount"], r["description"].upper()), "bank")
        note = "read from PDF by Claude — please spot-check against the statement"
    else:
        records = parse_bank_file(filename, data, account)
    note = "; ".join(x for x in (source_note, note) if x) or None
    return store_bank_records(conn, records, filename, note)


def store_bank_records(conn, records, filename, note=None):
    """Save bank transactions (skipping ones already on file), then
    categorize them and match receipts and check photos."""
    import_id = _record_import(conn, "bank", filename, note)
    added = 0
    new_ids = set()
    for r in records:
        cur = conn.execute(
            "INSERT OR IGNORE INTO transactions(date, amount, description, balance, account, import_id, fingerprint) "
            "VALUES (?,?,?,?,?,?,?)",
            (r["date"], r["amount"], r["description"], r["balance"], r["account"], import_id, r["fingerprint"]))
        added += cur.rowcount
        if cur.rowcount:
            new_ids.add(cur.lastrowid)
    # A statement row and a bank-connection row for the same transaction:
    # keep one (whichever arrived first, the other is merged into it)
    from .dedupe import analyze, merge_pairs, unify_names
    dupes = 0
    if new_ids:
        pairs, aliases = analyze(conn, only_ids=new_ids)
        dupes = merge_pairs(conn, pairs)
        unify_names(conn, aliases)  # one name per account (only if still the bank's default name)
    added -= dupes
    conn.execute("UPDATE imports SET rows_added=?, rows_skipped=? WHERE id=?",
                 (added, len(records) - added, import_id))
    conn.commit()
    from .checks import match_all as match_checks
    return {"added": added, "skipped": len(records) - added, "duplicates": dupes,
            "categorized": apply_rules(conn), "matched": auto_match_all(conn),
            "checks_matched": match_checks(conn)}


def import_giving(conn, filename, data, platform=None, source_note=None):
    """Import an online giving CSV. Raises ImportError_."""
    records = parse_giving_csv(decode(data), platform)
    import_id = _record_import(conn, "giving", filename, source_note)
    pats, dpats = rent_patterns(conn), deposit_patterns(conn)
    added = rent = updated = 0
    # A payment already on file is the same date, name and gross amount, whatever
    # platform was picked, fund or fees (exports from the same platform can differ
    # on fees). Counted one-to-one, so two identical payments in a file stay two.
    existing, seen = {}, {}
    for r in records:
        key = (r["date"], (r["donor"] or "").strip().lower(), round(r["gross"], 2))
        if key not in existing:
            existing[key] = [x["id"] for x in conn.execute(
                "SELECT id FROM donations WHERE date=? AND lower(trim(donor))=? AND ROUND(gross, 2)=? ORDER BY id",
                key)]
        n = seen.get(key, 0)
        seen[key] = n + 1
        if n < len(existing[key]):
            # Already have it: refresh fees and details from the newer file, keep the rest
            # (including a Gift/Rent choice made by hand)
            conn.execute("UPDATE donations SET fee=?, net=?, method=COALESCE(?, method), "
                         "platform=COALESCE(platform, ?) WHERE id=?",
                         (r["fee"], r["net"], r["method"], r["platform"], existing[key][n]))
            updated += 1
            continue
        kind = fund_kind(r["fund"], pats, dpats)
        cur = conn.execute(
            "INSERT OR IGNORE INTO donations(date, gross, fee, net, donor, fund, method, platform, kind, import_id, fingerprint) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (r["date"], r["gross"], r["fee"], r["net"], r["donor"], r["fund"], r["method"],
             r["platform"], kind, import_id, r["fingerprint"]))
        added += cur.rowcount
        rent += cur.rowcount if kind in ("rent", "deposit") else 0
    conn.execute("UPDATE imports SET rows_added=?, rows_skipped=? WHERE id=?",
                 (added, len(records) - added, import_id))
    from .db import infer_fee_covered
    infer_fee_covered(conn)
    conn.commit()
    return {"added": added, "skipped": len(records) - added, "rent": rent, "already": updated}


def add_receipt_or_check(conn, receipts_dir, filename, data, use_ai=True, purpose=None,
                         received_date=None, source=None):
    """Add a photo as a receipt, unless Claude sees it's a photo of checks."""
    res = add_receipt(conn, receipts_dir, filename, data, use_ai, purpose)
    if res.get("is_check"):
        from .checks import add_batch
        b = add_batch(conn, receipts_dir, filename, data, received_date, source, note=purpose)
        return {**b, "is_check": True}
    return res


def add_receipt(conn, receipts_dir, filename, data, use_ai=True, purpose=None, force=False):
    """Store a receipt, read it with Claude if enabled, and try to match it.

    Raises ImportError_ for unsupported file types. Returns a dict with the
    receipt id, whether Claude read it, any reading error, and whether it
    matched; or {"is_check": True} (nothing stored) if it's a photo of checks.
    """
    mime = mime_for(filename)
    if not mime:
        raise ImportError_("unsupported file type (use JPG, PNG, PDF, WEBP or HEIC)")
    fields = {"date": None, "amount": None, "vendor": None, "category": None, "purpose": purpose}
    read, error = False, None
    if use_ai and ai.enabled() and mime != "image/heic":
        cats = [r["name"] for r in conn.execute("SELECT name FROM categories WHERE kind='expense' ORDER BY name")]
        try:
            info = ai.read_receipt(data, mime, cats)
            if info.document_type == "check" and not force:
                return {"is_check": True}
            fields.update(vendor=info.vendor, amount=abs(info.total) if info.total is not None else None,
                          category=info.category, purpose=purpose or info.purpose)
            try:
                fields["date"] = parse_date(info.date) if info.date else None
            except ValueError:
                pass
            read = True
        except ai.AIError as e:
            error = str(e)
    stored = store_file(receipts_dir, filename, data)
    cur = conn.execute(
        "INSERT INTO receipts(original_name, stored_name, date, amount, vendor, category, purpose) "
        "VALUES (?,?,?,?,?,?,?)",
        (filename, stored, fields["date"], fields["amount"], fields["vendor"], fields["category"],
         fields["purpose"]))
    conn.commit()
    rid = cur.lastrowid
    return {"id": rid, "read": read, "error": error, "matched": bool(auto_match(conn, rid))}


RECEIPT_WORDS = ("receipt", "order", "invoice", "purchase", "payment", "paid", "total", "confirmation")


def add_receipt_from_email(conn, receipts_dir, subject, text, html=None, purpose=None, forwarded=False):
    """Make a receipt from an email's body (no attachment), e.g. a forwarded
    order confirmation. Returns the add_receipt result, or {"not_receipt": True}."""
    info, read, error = None, False, None
    if ai.enabled():
        cats = [r["name"] for r in conn.execute("SELECT name FROM categories WHERE kind='expense' ORDER BY name")]
        try:
            info = ai.read_receipt_text(text, cats)
            read = True
        except ai.AIError as e:
            error = str(e)
        if info is not None and info.document_type != "receipt":
            return {"not_receipt": True}
    elif not (forwarded or any(w in f"{subject} {text[:3000]}".lower() for w in RECEIPT_WORDS)):
        return {"not_receipt": True}
    if info is None and not forwarded and error:
        # Couldn't read it and nothing suggests it's a receipt: don't guess
        return {"not_receipt": True, "error": error}
    # Keep the email so it can be viewed later (served with scripts/remote content blocked)
    if html:
        stored = store_file(receipts_dir, "email-receipt.html", html.encode("utf-8"))
    else:
        stored = store_file(receipts_dir, "email-receipt.txt", text.encode("utf-8"))
    fields = {"date": None, "amount": None, "vendor": None, "category": None, "purpose": purpose}
    if info is not None:
        fields.update(vendor=info.vendor, amount=abs(info.total) if info.total is not None else None,
                      category=info.category, purpose=purpose or info.purpose)
        try:
            fields["date"] = parse_date(info.date) if info.date else None
        except ValueError:
            pass
    name = (f"Email: {subject}"[:120]) if subject else "Email receipt"
    cur = conn.execute(
        "INSERT INTO receipts(original_name, stored_name, date, amount, vendor, category, purpose) "
        "VALUES (?,?,?,?,?,?,?)",
        (name, stored, fields["date"], fields["amount"], fields["vendor"], fields["category"], fields["purpose"]))
    conn.commit()
    rid = cur.lastrowid
    return {"id": rid, "read": read, "error": error, "matched": bool(auto_match(conn, rid))}
