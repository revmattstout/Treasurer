"""Automatic bank transactions through SimpleFIN Bridge (simplefin.org).

How it works (the SimpleFIN protocol):
  1. The treasurer links the Wesley's bank on the SimpleFIN Bridge website
     and gets a one-time *setup token*.
  2. The app "claims" the token: the token is a base64-encoded https URL;
     POSTing to it returns an *access URL* with credentials in it. That access
     URL is stored encrypted (with the app's SECRET_KEY) in the database.
  3. GET {access URL}/accounts?start-date=..&end-date=.. returns every linked
     account with its balance and transactions (read-only).

Sync runs a couple of times a day from the background jobs process and on
"Sync now". Transactions go through the same pipeline as uploaded statements
(rules, receipt and check matching). Each SimpleFIN transaction has a stable
id, so re-fetching overlapping dates never duplicates anything; transactions
in the date range of a previously *uploaded* statement for the same account
are skipped when an identical one is already there.
"""
import base64
import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from .db import get_setting, set_setting

TIMEOUT_SECONDS = 60
MAX_DAYS_PER_REQUEST = 60       # keep each request well inside the Bridge's limits
FIRST_SYNC_DAYS = 90            # how far back the first sync reaches by default
OVERLAP_DAYS = 10               # re-read recent days each sync to catch late postings
SYNC_EVERY_HOURS = float(os.environ.get("SIMPLEFIN_SYNC_HOURS", "12"))


class SimpleFINError(RuntimeError):
    pass


# ---------------------------------------------------------------- secret storage

def _fernet(secret):
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(("simplefin:" + secret).encode()).digest())
    return Fernet(key)


def save_access_url(conn, secret, access_url):
    set_setting(conn, "simplefin_access", _fernet(secret).encrypt(access_url.encode()).decode())
    conn.commit()


def access_url(conn, secret):
    env = os.environ.get("SIMPLEFIN_ACCESS_URL")
    if env:
        return env
    token = get_setting(conn, "simplefin_access")
    if not token:
        return None
    try:
        return _fernet(secret).decrypt(token.encode()).decode()
    except Exception:
        raise SimpleFINError("The saved bank connection can't be read (the app's SECRET_KEY changed). "
                             "Disconnect and connect again with a new setup token.")


def connected(conn):
    return bool(os.environ.get("SIMPLEFIN_ACCESS_URL") or get_setting(conn, "simplefin_access"))


# ---------------------------------------------------------------- HTTP

def _check_url(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme != "https" or not p.hostname:
        raise SimpleFINError("That doesn't look like a SimpleFIN setup token.")
    if not (p.hostname == "simplefin.org" or p.hostname.endswith(".simplefin.org")) \
            and os.environ.get("SIMPLEFIN_ALLOW_ANY_HOST") != "1":
        raise SimpleFINError("That setup token points somewhere other than SimpleFIN Bridge (simplefin.org).")
    return p


def http(method, url, auth=None):
    """Make a request; returns (status, body text). Replaced in tests."""
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    req.add_header("User-Agent", "wesley-treasurer")
    if auth:
        req.add_header("Authorization", "Basic " + base64.b64encode(auth.encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as e:
        raise SimpleFINError(f"Couldn't reach SimpleFIN: {getattr(e, 'reason', e)}")


def claim(setup_token):
    """Exchange a one-time setup token for the access URL."""
    token = "".join((setup_token or "").split())
    try:
        claim_url = base64.b64decode(token + "=" * (-len(token) % 4)).decode()
    except Exception:
        raise SimpleFINError("That doesn't look like a SimpleFIN setup token. Copy the whole token from SimpleFIN Bridge.")
    _check_url(claim_url)
    status, body = http("POST", claim_url)
    if status == 403:
        raise SimpleFINError("SimpleFIN says that setup token was already used or has expired. "
                             "Create a new one on SimpleFIN Bridge and paste it again.")
    if status != 200 or not body.strip().startswith("https://"):
        raise SimpleFINError(f"SimpleFIN didn't accept the setup token (HTTP {status}).")
    return body.strip()


def fetch_accounts(url, start, end):
    """GET /accounts for a date range. Returns the parsed JSON."""
    p = urllib.parse.urlsplit(url)
    auth = None
    if p.username:
        auth = f"{urllib.parse.unquote(p.username)}:{urllib.parse.unquote(p.password or '')}"
        netloc = p.hostname + (f":{p.port}" if p.port else "")
        p = p._replace(netloc=netloc)
    base = urllib.parse.urlunsplit(p).rstrip("/")
    q = urllib.parse.urlencode({"start-date": int(start.timestamp()), "end-date": int(end.timestamp())})
    status, body = http("GET", f"{base}/accounts?{q}", auth)
    if status == 403:
        raise SimpleFINError("SimpleFIN refused access. The connection may have been revoked: "
                             "disconnect and connect again with a new setup token.")
    if status == 402:
        raise SimpleFINError("SimpleFIN says the subscription needs payment.")
    if status != 200:
        raise SimpleFINError(f"SimpleFIN returned an error (HTTP {status}).")
    try:
        return json.loads(body)
    except ValueError:
        raise SimpleFINError("SimpleFIN sent a response that couldn't be read.")


def _errors(data):
    errs = list(data.get("errors") or [])
    for e in data.get("errlist") or []:
        errs.append(e.get("msg") if isinstance(e, dict) else str(e))
    return [str(e) for e in errs if e]


def _num(v):
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _day(ts):
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone().date().isoformat()


# ---------------------------------------------------------------- accounts

def _upsert_accounts(conn, data):
    for a in data.get("accounts") or []:
        org = (a.get("org") or {}).get("name") or (a.get("org") or {}).get("domain") or ""
        bal_date = _day(a["balance-date"]) if a.get("balance-date") else None
        name = a.get("name") or a["id"]
        conn.execute(
            "INSERT INTO simplefin_accounts(id, bank, name, label, balance, balance_date) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET bank=excluded.bank, name=excluded.name, "
            "balance=excluded.balance, balance_date=excluded.balance_date",
            (a["id"], org, name, default_label(conn, {"name": name}), _num(a.get("balance")), bal_date))
    conn.commit()


def connect_with_token(conn, secret, setup_token):
    """Claim a setup token, save the connection, and list the accounts."""
    url = claim(setup_token)
    save_access_url(conn, secret, url)
    now = datetime.now(timezone.utc)
    data = fetch_accounts(url, now - timedelta(days=3), now)
    _upsert_accounts(conn, data)
    set_setting(conn, "simplefin_last_error", "; ".join(_errors(data)) or "")
    conn.commit()
    return conn.execute("SELECT * FROM simplefin_accounts ORDER BY bank, name").fetchall()


def disconnect(conn):
    set_setting(conn, "simplefin_access", "")
    conn.execute("DELETE FROM simplefin_accounts")
    conn.commit()


def default_label(conn, acct):
    """Suggest the app account name for a bank account: an existing account
    name if the bank's name contains it (e.g. 'Checking'), else the bank's name."""
    existing = [r[0] for r in conn.execute("SELECT DISTINCT account FROM transactions WHERE account IS NOT NULL")]
    for e in existing:
        if e.lower() in (acct["name"] or "").lower():
            return e
    return acct["name"]


# ---------------------------------------------------------------- sync

def _first_start(conn, label, chosen=None):
    """Where the first sync for an account starts: the chosen date, else the day
    after the latest uploaded statement for that account (including statements
    uploaded without an account name), else FIRST_SYNC_DAYS ago."""
    from .dedupe import _compatible
    if chosen:
        return date.fromisoformat(chosen)
    bank_name = conn.execute("SELECT name FROM simplefin_accounts WHERE label=?", (label,)).fetchone()
    last = None
    for r in conn.execute("SELECT account, MAX(date) d FROM transactions WHERE fingerprint NOT LIKE 'sfin:%' "
                          "GROUP BY account"):
        if _compatible(r["account"], label, bank_name[0] if bank_name else None):
            last = max(last or r["d"], r["d"])
    if last:
        return date.fromisoformat(last) + timedelta(days=1)
    return date.today() - timedelta(days=FIRST_SYNC_DAYS)


def _recompute_balances(conn, label, current_balance, balance_date):
    """Running balances for synced transactions, worked backwards from the
    balance the bank reports today, so monthly reports show month-end balances."""
    if current_balance is None:
        return
    rows = conn.execute(
        "SELECT id, amount FROM transactions WHERE account=? AND fingerprint LIKE 'sfin:%' "
        "AND (? IS NULL OR date <= ?) ORDER BY date DESC, id DESC", (label, balance_date, balance_date)).fetchall()
    bal = current_balance
    for r in rows:
        conn.execute("UPDATE transactions SET balance=? WHERE id=?", (round(bal, 2), r["id"]))
        bal -= r["amount"]


STALE_AFTER_DAYS = 3   # bank data older than this means SimpleFIN isn't getting updates


def sync(conn, secret, now=None, lookback_days=None):
    """Fetch new transactions for every enabled account. Returns a summary dict.

    lookback_days re-reads that many days for every account (transactions
    already on file are recognized and skipped)."""
    from .services import store_bank_records
    url = access_url(conn, secret)
    if not url:
        raise SimpleFINError("No bank is connected.")
    accounts = {a["id"]: a for a in conn.execute("SELECT * FROM simplefin_accounts WHERE enabled=1")}
    if not accounts:
        return {"added": 0, "accounts": 0, "errors": [], "message": "No bank accounts are turned on for import."}
    now = now or datetime.now(timezone.utc)
    starts = []
    for a in accounts.values():
        if lookback_days:
            starts.append(now.date() - timedelta(days=lookback_days))
        elif a["last_synced"]:
            starts.append(date.fromisoformat(a["last_synced"]) - timedelta(days=OVERLAP_DAYS))
        else:
            starts.append(_first_start(conn, a["label"] or a["name"], a["start_date"]))
    start = min(starts)
    records, errors, seen_accounts = [], [], {}
    returned, newest = {}, {}   # per account: transactions SimpleFIN sent, newest posted date
    chunk_start = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc)
    while chunk_start < now:
        chunk_end = min(chunk_start + timedelta(days=MAX_DAYS_PER_REQUEST), now)
        data = fetch_accounts(url, chunk_start, chunk_end)
        errors += _errors(data)
        _upsert_accounts(conn, data)
        for a in data.get("accounts") or []:
            if a["id"] not in accounts:
                continue
            seen_accounts[a["id"]] = a
            acct = accounts[a["id"]]
            label = acct["label"] or acct["name"]
            if lookback_days:
                first_day = (now.date() - timedelta(days=lookback_days)).isoformat()
            elif acct["last_synced"]:
                first_day = (date.fromisoformat(acct["last_synced"]) - timedelta(days=OVERLAP_DAYS)).isoformat()
            else:
                first_day = _first_start(conn, label, acct["start_date"]).isoformat()
            for t in a.get("transactions") or []:
                if t.get("pending"):
                    continue
                amt = _num(t.get("amount"))
                if amt is None or not t.get("posted"):
                    continue
                d = _day(t["posted"])
                returned[a["id"]] = returned.get(a["id"], 0) + 1
                newest[a["id"]] = max(newest.get(a["id"], d), d)
                if d < first_day:
                    continue
                desc = " ".join(str(t.get("description") or t.get("payee") or "").split()) or "(no description)"
                memo = " ".join(str(t.get("memo") or "").split())
                if memo and memo.upper() not in desc.upper():
                    desc = f"{desc} — {memo}"
                fp = "sfin:" + hashlib.sha256(f"{a['id']}|{t['id']}".encode()).hexdigest()[:32]
                if conn.execute("SELECT 1 FROM transactions WHERE fingerprint=?", (fp,)).fetchone():
                    continue
                # (a copy already on an uploaded statement is merged after saving: see dedupe)
                records.append({"date": d, "amount": amt, "description": desc, "balance": None,
                                "account": label, "fingerprint": fp})
        chunk_start = chunk_end
    result = store_bank_records(conn, records, "SimpleFIN bank sync", "downloaded automatically from the bank") \
        if records else {"added": 0, "categorized": 0, "matched": 0, "checks_matched": 0}
    today = now.date().isoformat()
    for acct_id, a in seen_accounts.items():
        acct = accounts[acct_id]
        conn.execute("UPDATE simplefin_accounts SET last_synced=? WHERE id=?", (today, acct_id))
        _recompute_balances(conn, acct["label"] or acct["name"], _num(a.get("balance")),
                            _day(a["balance-date"]) if a.get("balance-date") else None)
    # Is SimpleFIN still getting fresh data from the bank? Bridge updates an
    # account's balance date each time it hears from the bank; if that (and the
    # newest transaction) is days old, the bank connection on SimpleFIN's side
    # has stalled, usually because the bank wants the user to sign in again.
    details = []
    for acct_id, a in seen_accounts.items():
        name = accounts[acct_id]["label"] or accounts[acct_id]["name"]
        bal_date = _day(a["balance-date"]) if a.get("balance-date") else None
        fresh = max(x for x in (bal_date, newest.get(acct_id)) if x) if (bal_date or newest.get(acct_id)) else None
        conn.execute("UPDATE simplefin_accounts SET newest_txn=?, returned_count=? WHERE id=?",
                     (newest.get(acct_id), returned.get(acct_id, 0), acct_id))
        details.append(f"{name}: {returned.get(acct_id, 0)} returned, newest {newest.get(acct_id) or 'none'}, "
                       f"bank data as of {bal_date or 'unknown'}")
        if fresh and (now.date() - date.fromisoformat(fresh)).days > STALE_AFTER_DAYS:
            errors.append(f"No new data from the bank for “{name}” since "
                          f"{date.fromisoformat(fresh).strftime('%B ') + str(date.fromisoformat(fresh).day)}. SimpleFIN isn't getting updates: sign in "
                          "to SimpleFIN Bridge and check the bank connection (it usually needs you to log in to "
                          "the bank again), then click Sync now.")
    missing = [accounts[i]["label"] or accounts[i]["name"] for i in accounts if i not in seen_accounts]
    if missing:
        errors.append("SimpleFIN didn't return: " + ", ".join(missing))
    set_setting(conn, "simplefin_last_sync", datetime.now().strftime("%Y-%m-%d %H:%M"))
    set_setting(conn, "simplefin_last_error", "; ".join(dict.fromkeys(errors)))
    conn.commit()
    msg = f"Bank sync: {result['added']} new transaction{'s' if result['added'] != 1 else ''}"
    if result.get("categorized"):
        msg += f", {result['categorized']} auto-categorized"
    if result.get("matched"):
        msg += f", {result['matched']} receipts matched"
    if result.get("checks_matched"):
        msg += f", {result['checks_matched']} checks matched"
    if result.get("duplicates"):
        msg += f", {result['duplicates']} already on an uploaded statement (merged)"
    return {**result, "accounts": len(seen_accounts), "errors": errors, "message": msg + ".",
            "details": details}


def due(conn, now=None):
    last = get_setting(conn, "simplefin_last_sync")
    if not last:
        return True
    try:
        return (now or datetime.now()) - datetime.strptime(last, "%Y-%m-%d %H:%M") >= timedelta(hours=SYNC_EVERY_HOURS)
    except ValueError:
        return True


def start_sync_thread(app):
    """Background sync when the app runs as one process (python run.py)."""
    import threading
    import time

    def loop():
        from .db import connect
        while True:
            conn = connect(app.config["DATABASE"])
            try:
                if connected(conn) and due(conn):
                    app.logger.info(sync(conn, app.secret_key)["message"])
            except SimpleFINError as e:
                set_setting(conn, "simplefin_last_error", str(e))
                conn.commit()
                app.logger.warning("Bank sync failed: %s", e)
            except Exception:
                app.logger.exception("Bank sync crashed")
            finally:
                conn.close()
            time.sleep(30 * 60)

    t = threading.Thread(target=loop, name="bank-sync", daemon=True)
    t.start()
    return t
