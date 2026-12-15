"""Gifts and rent straight from Planning Center Giving (no CSV exports).

Uses the Planning Center API with a Personal Access Token (an application ID
and secret the treasurer creates at api.planningcenteronline.com), sent as
HTTP Basic auth. The token is stored encrypted with the app's SECRET_KEY
(or set PCO_APP_ID / PCO_SECRET in the environment). Only reads.

How a donation becomes rows in the app:
  * one row per designation (a gift split across two funds becomes two rows),
    with that designation's amount and fee (Planning Center gives fees as
    negative cents);
  * dated by `received_at`, converted to the local date (TREASURER_TIMEZONE);
  * the donor's name comes from Planning Center's person record (cached);
  * only succeeded, non-refunded gifts count. Pending ACH gifts come in once
    they succeed; a gift later refunded or failed is removed.

Each designation has a stable id, so re-syncing never duplicates, and a gift
already imported from an uploaded CSV (same date, name and gross amount) is
recognized and adopted instead of added again.
"""
import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from .db import deposit_patterns, fund_kind, get_setting, rent_patterns, set_setting

API = "https://api.planningcenteronline.com"
TIMEOUT_SECONDS = 60
SYNC_EVERY_HOURS = float(os.environ.get("PCO_SYNC_HOURS", "6"))
OVERLAP_DAYS = 3          # re-read recently updated gifts (pending -> succeeded, refunds)
PLATFORM = "Planning Center"


class PCOError(RuntimeError):
    pass


# ---------------------------------------------------------------- credentials

def _fernet(secret):
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("pco:" + secret).encode()).digest()))


def credentials(conn, secret):
    if os.environ.get("PCO_APP_ID") and os.environ.get("PCO_SECRET"):
        return os.environ["PCO_APP_ID"], os.environ["PCO_SECRET"]
    token = get_setting(conn, "pco_credentials")
    if not token:
        return None
    try:
        app_id, sec = _fernet(secret).decrypt(token.encode()).decode().split(":", 1)
        return app_id, sec
    except Exception:
        raise PCOError("The saved Planning Center connection can't be read (the app's SECRET_KEY changed). "
                       "Disconnect and connect again.")


def connected(conn):
    return bool((os.environ.get("PCO_APP_ID") and os.environ.get("PCO_SECRET")) or get_setting(conn, "pco_credentials"))


# ---------------------------------------------------------------- HTTP

def http_get(url, auth):
    """GET a Planning Center API URL; returns parsed JSON. Replaced in tests."""
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "wesley-treasurer")
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode())
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:   # rate limited: wait as asked
                time.sleep(min(int(e.headers.get("Retry-After", "20") or 20), 60))
                continue
            if e.code == 401:
                raise PCOError("Planning Center rejected the application ID or secret.")
            if e.code == 403:
                raise PCOError("That Planning Center login doesn't have access to Giving. Create the token as a "
                               "person with Giving administrator access.")
            raise PCOError(f"Planning Center returned an error (HTTP {e.code}).")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise PCOError(f"Couldn't reach Planning Center: {getattr(e, 'reason', e)}")
    raise PCOError("Planning Center is rate limiting requests; try again in a few minutes.")


def _pages(url, auth, limit_pages=200):
    """Yield each page of a list endpoint, following links.next."""
    n = 0
    while url and n < limit_pages:
        data = http_get(url, auth)
        yield data
        url = (data.get("links") or {}).get("next")
        n += 1


# ---------------------------------------------------------------- connect

def organization_name(auth):
    """The Planning Center organization a token belongs to. A person can belong
    to several organizations (e.g. a church and the Wesley Foundation), and a
    personal access token acts for the one they were signed in to."""
    for path in ("/giving/v2", "/people/v2"):
        try:
            data = http_get(f"{API}{path}", auth)
        except PCOError:
            continue
        name = ((data.get("data") or {}).get("attributes") or {}).get("name")
        if name:
            return name
    return None


def looks_right(conn, org):
    """Does the Planning Center organization look like this ministry?"""
    ours = (get_setting(conn, "org_name", "VSU Wesley Foundation") or "").lower()
    key = "wesley" if "wesley" in ours else (ours.split()[-1] if ours else "")
    return bool(org) and key in org.lower()


def connect(conn, secret, app_id, token_secret):
    """Save the token. Returns the Planning Center organization's name."""
    app_id, token_secret = (app_id or "").strip(), (token_secret or "").strip()
    if not app_id or not token_secret:
        raise PCOError("Enter both the Application ID and the Secret.")
    auth = (app_id, token_secret)
    http_get(f"{API}/giving/v2/funds?per_page=1", auth)  # raises if not accepted
    org = organization_name(auth)
    set_setting(conn, "pco_credentials", _fernet(secret).encrypt(f"{app_id}:{token_secret}".encode()).decode())
    set_setting(conn, "pco_org_name", org or "")
    # Another organization's donors must never land in these books: sync waits
    # for the treasurer to confirm unless the name clearly matches.
    set_setting(conn, "pco_org_confirmed", "1" if looks_right(conn, org) else "")
    set_setting(conn, "pco_last_error", "")
    conn.commit()
    return org


def disconnect(conn):
    set_setting(conn, "pco_credentials", "")
    set_setting(conn, "pco_org_name", "")
    set_setting(conn, "pco_org_confirmed", "")
    set_setting(conn, "pco_last_sync", "")
    set_setting(conn, "pco_synced_through", "")
    conn.commit()


# ---------------------------------------------------------------- sync

def _local_date(ts):
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    try:
        from zoneinfo import ZoneInfo
        dt = dt.astimezone(ZoneInfo(os.environ.get("TREASURER_TIMEZONE", "America/New_York")))
    except Exception:
        pass
    return dt.date().isoformat()


def _funds(auth):
    names = {}
    for page in _pages(f"{API}/giving/v2/funds?per_page=100", auth):
        for f in page.get("data") or []:
            names[f["id"]] = f["attributes"].get("name") or "General"
    return names


def _person_name(conn, auth, person_id):
    if not person_id:
        return "Anonymous"
    row = conn.execute("SELECT name FROM pco_people WHERE id=?", (person_id,)).fetchone()
    if row:
        return row["name"]
    data = http_get(f"{API}/giving/v2/people/{person_id}", auth)
    a = (data.get("data") or {}).get("attributes") or {}
    name = " ".join(x for x in (a.get("first_name"), a.get("last_name")) if x).strip() or "Anonymous"
    conn.execute("INSERT OR REPLACE INTO pco_people(id, name) VALUES (?,?)", (person_id, name))
    return name


def default_start(conn):
    """First sync: a month before the newest gift already on file (overlap is
    recognized), else January 1."""
    newest = conn.execute("SELECT MAX(date) FROM donations").fetchone()[0]
    if newest:
        return (date.fromisoformat(newest) - timedelta(days=30)).isoformat()
    return f"{date.today().year}-01-01"


def sync(conn, secret, now=None):
    auth = credentials(conn, secret)
    if not auth:
        raise PCOError("Planning Center isn't connected.")
    if not get_setting(conn, "pco_org_confirmed"):
        org = get_setting(conn, "pco_org_name") or "an organization whose name couldn't be read"
        raise PCOError(f"The token belongs to “{org}”, which doesn't look like {get_setting(conn, 'org_name')}. "
                       "Nothing was imported. Confirm it on the Planning Center connection page, or disconnect and "
                       "create the token while signed in to the Wesley Foundation's Planning Center.")
    now = now or datetime.now(timezone.utc)
    through = get_setting(conn, "pco_synced_through")
    params = {"per_page": "100", "include": "designations", "order": "updated_at"}
    if through:
        since = (datetime.fromisoformat(through) - timedelta(days=OVERLAP_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        params["where[updated_at][gte]"] = since
    else:
        start = get_setting(conn, "pco_start_date") or default_start(conn)
        params["where[received_at][gte]"] = f"{start}T00:00:00Z"
    funds = _funds(auth)
    rp, dp = rent_patterns(conn), deposit_patterns(conn)
    imp = conn.execute("INSERT INTO imports(kind, filename, note) VALUES ('giving', 'Planning Center sync', "
                       "'downloaded automatically from Planning Center')").lastrowid
    added = updated = removed = adopted = rent = 0
    url = f"{API}/giving/v2/donations?" + urllib.parse.urlencode(params)
    for page in _pages(url, auth):
        desig = {i["id"]: i for i in page.get("included") or [] if i.get("type") == "Designation"}
        for d in page.get("data") or []:
            a = d["attributes"]
            ok = a.get("payment_status") == "succeeded" and not a.get("refunded")
            d_ids = [x["id"] for x in ((d.get("relationships") or {}).get("designations") or {}).get("data") or []]
            if not ok:
                for did in d_ids:
                    removed += conn.execute("DELETE FROM donations WHERE fingerprint=?", (f"pco:{did}",)).rowcount
                continue
            day = _local_date(a["received_at"])
            person = (((d.get("relationships") or {}).get("person") or {}).get("data") or {}).get("id")
            name = _person_name(conn, auth, person)
            covered = 1 if a.get("fee_covered") else 0
            for did in d_ids:
                des = desig.get(did)
                if not des:
                    continue
                da = des["attributes"]
                gross = round((da.get("amount_cents") or 0) / 100, 2)
                fee = round(abs(da.get("fee_cents") or 0) / 100, 2)
                fund_id = (((des.get("relationships") or {}).get("fund") or {}).get("data") or {}).get("id")
                fund = funds.get(fund_id, "General")
                fp = f"pco:{did}"
                if conn.execute("SELECT 1 FROM donations WHERE fingerprint=?", (fp,)).fetchone():
                    conn.execute("UPDATE donations SET date=?, gross=?, fee=?, net=?, donor=?, fund=?, method=?, "
                                 "fee_covered=? WHERE fingerprint=?", (day, gross, fee, round(gross - fee, 2), name,
                                                                       fund, a.get("payment_method"), covered, fp))
                    updated += 1
                    continue
                # Already imported from an uploaded export? Adopt that row.
                match = conn.execute(
                    "SELECT id FROM donations WHERE date=? AND lower(trim(donor))=? AND ROUND(gross,2)=? "
                    "AND fingerprint NOT LIKE 'pco:%' ORDER BY id LIMIT 1", (day, name.strip().lower(), gross)).fetchone()
                if match:
                    conn.execute("UPDATE donations SET fingerprint=?, fee=?, net=?, platform=?, fee_covered=? WHERE id=?",
                                 (fp, fee, round(gross - fee, 2), PLATFORM, covered, match["id"]))
                    adopted += 1
                    continue
                kind = fund_kind(fund, rp, dp)
                conn.execute(
                    "INSERT INTO donations(date, gross, fee, net, donor, fund, method, platform, kind, import_id, "
                    "fingerprint, fee_covered) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (day, gross, fee, round(gross - fee, 2), name, fund, a.get("payment_method"), PLATFORM, kind,
                     imp, fp, covered))
                added += 1
                rent += kind != "gift"
        conn.commit()
    conn.execute("UPDATE imports SET rows_added=?, rows_skipped=? WHERE id=?", (added, updated + adopted, imp))
    set_setting(conn, "pco_synced_through", now.replace(tzinfo=None).isoformat(timespec="seconds"))
    set_setting(conn, "pco_last_sync", datetime.now().strftime("%Y-%m-%d %H:%M"))
    set_setting(conn, "pco_last_error", "")
    conn.commit()
    msg = f"Planning Center: {added} new payment{'s' if added != 1 else ''}"
    if adopted:
        msg += f", {adopted} already on file from an export"
    if removed:
        msg += f", {removed} refunded or failed (removed)"
    return {"added": added, "updated": updated, "adopted": adopted, "removed": removed, "message": msg + "."}


def due(conn, now=None):
    last = get_setting(conn, "pco_last_sync")
    if not last:
        return True
    try:
        return (now or datetime.now()) - datetime.strptime(last, "%Y-%m-%d %H:%M") >= timedelta(hours=SYNC_EVERY_HOURS)
    except ValueError:
        return True


def run_if_due(conn, secret, log):
    """For the background jobs: sync when due, recording any error for the dashboard."""
    if not (connected(conn) and due(conn)):
        return
    try:
        log(sync(conn, secret)["message"])
    except PCOError as e:
        set_setting(conn, "pco_last_error", str(e))
        conn.commit()
        log(f"Planning Center sync failed: {e}")


def start_sync_thread(app):
    """Background sync when the app runs as one process (python run.py)."""
    import threading

    def loop():
        from .db import connect as db_connect
        while True:
            conn = db_connect(app.config["DATABASE"])
            try:
                run_if_due(conn, app.secret_key, app.logger.info)
            except Exception:
                app.logger.exception("Planning Center sync crashed")
            finally:
                conn.close()
            time.sleep(30 * 60)

    threading.Thread(target=loop, name="pco-sync", daemon=True).start()
