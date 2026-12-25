"""Pull data from Plaid into the worker DB and record money-movement events."""
from datetime import datetime, timezone

from plaidproxy import crypto, ledger, recur, settings
from plaidproxy.plaid import Plaid, PlaidError, PlaidLimit

MUTATION_RESTARTS = 3          # how often one pull starts again when the bank's data changes while its pages are coming in (Plaid's advice for that error)

KIND = {"depository": "cash", "credit": "credit", "investment": "investment", "loan": "loan", "brokerage": "investment"}
CYCLE = {"WEEKLY": (1, "week"), "BIWEEKLY": (2, "week"), "SEMI_MONTHLY": (1, "month"), "MONTHLY": (1, "month"), "ANNUALLY": (1, "year")}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def money(v: float, cur: str = "USD") -> str:
    return f"{'-' if v < 0 else '+'}${abs(v):,.2f}" if cur == "USD" else f"{v:+,.2f} {cur}"


def record_balance(db, acct_id: str, name: str, balance: float | None, kind: str):
    """Snapshot a balance and emit an event when it changed."""
    if balance is None:
        return
    prev = db.one("SELECT balance FROM snapshots WHERE account_id=? ORDER BY ts DESC LIMIT 1", (acct_id,))
    if prev is not None and abs(prev["balance"] - balance) < 0.005:
        return
    ts = now()
    with db.tx() as c:
        c.execute("INSERT INTO snapshots VALUES(?,?,?)", (ts, acct_id, balance))
        if prev is not None:
            d = balance - prev["balance"]
            c.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?)",
                      (f"bal:{acct_id}:{ts}", ts, "balance", f"{name}: balance {money(d)}", d, acct_id,
                       f"{prev['balance']:,.2f} -> {balance:,.2f}"))


import logging
import time

from plaidproxy import plaidplan

_log = logging.getLogger("plaidproxy")

clock = time.time          # tests replace this


def pick_balance(db, account_id: str, kind: str, balances: dict) -> float | None:
    """The balance to keep for one account, from what Plaid already sent (no extra call).

    Cards, loans and investments: Plaid's `current`, as always (their `available` is the credit left, or 0 for an IRA).
    Cash accounts: `current` can lag. First take away the pending transactions we already hold for the account
    (stored signed, money in positive, so adding them does it). Then, only if `available` is present, not exactly 0
    (some banks send 0 for "not available"), and below that by more than a cent, trust `available`: `current` is stale
    in a way our pending transactions don't explain. An `available` above it (overdraft protection counted in) is ignored."""
    cur = balances.get("current")
    if kind != "cash" or cur is None:
        return cur
    pend = db.one("SELECT COALESCE(SUM(amount), 0) s FROM transactions WHERE account_id=? AND pending=1", (account_id,))["s"] or 0.0
    adjusted = round(float(cur) + float(pend), 2)
    avail = balances.get("available")
    if avail is not None and float(avail) != 0 and float(avail) < adjusted - 0.01:
        return round(float(avail), 2)
    return adjusted


def upsert_accounts(db, item_id: str, inst: str, accounts: list[dict], record: bool = True) -> None:
    """Store the accounts and their balances. Called once more after a sync's transactions are all in (record=True), so the
    pending ones count; the call made while pages are still arriving (record=False) only makes sure each account exists."""
    for a in accounts:
        kind = KIND.get(a["type"], "cash")
        bal = pick_balance(db, a["account_id"], kind, a["balances"])
        with db.tx() as c:
            c.execute("""INSERT INTO accounts(id,item_id,source,institution,name,kind,balance,currency,updated,subtype,mask) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                         ON CONFLICT(id) DO UPDATE SET balance=excluded.balance,name=excluded.name,updated=excluded.updated,subtype=excluded.subtype,mask=excluded.mask""",
                      (a["account_id"], item_id, "plaid", inst, a.get("official_name") or a["name"], KIND.get(a["type"], "cash"), bal,
                       a["balances"].get("iso_currency_code") or "USD", now(), a.get("subtype"), a.get("mask")))
        if record:
            record_balance(db, a["account_id"], a["name"], bal, kind)


def sync_item(db, plaid: Plaid, item_id: str, force: bool = False) -> dict:
    """Pull one bank. Unless `force` (first link, a Plaid webhook, or you pressing Sync now) a bank is skipped until its own schedule says it is due
    (daily for a checking account or card, weekly for savings, monthly for an investment account, or whatever you chose), and recurring payments
    are asked for at most weekly and only on banks where they are switched on."""
    row = db.one("SELECT * FROM plaid_items WHERE item_id=?", (item_id,))
    if not row:
        return {"item": item_id, "error": "unknown item"}
    t0 = clock()
    floor = float(settings.get(db, "plaid_min_minutes") or 0) * 60
    gap = plaidplan.interval(db, row, floor, t0)
    if not force and row.get("status") == "error" and row.get("last_try"):
        wait = max(plaidplan.SCHEDULES["daily"] if gap is None else gap, plaidplan.LOGIN_RETRY)
        if t0 - row["last_try"] < wait:                        # its sign-in needs repair: asking again every round only fails again
            return {"item": item_id, "skipped": "needs sign-in", "next_in_minutes": round((wait - (t0 - row["last_try"])) / 60)}
    if not force and row.get("last_sync"):
        if gap is None:
            return {"item": item_id, "skipped": "manual"}
        if t0 - row["last_sync"] < gap:
            return {"item": item_id, "skipped": "not due", "next_in_minutes": round((gap - (t0 - row["last_sync"])) / 60)}
    token = crypto.decrypt(row["token_enc"])
    inst = row["institution"] or "Bank"
    stats = {"item": item_id, "added": 0, "modified": 0, "removed": 0}

    got_accounts = False

    start = row["cursor"]
    cursor, more, restarts = start, True, 0
    while more:
        try:
            r = plaid.sync(token, cursor)
        except PlaidError as e:
            # the bank's data changed while the pages were coming in: Plaid says start this pull again from where it began. What the earlier
            # pages wrote is kept (the same rows come again and are updated in place, never added twice); the cursor was not saved yet.
            if "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION" in str(e) and restarts < MUTATION_RESTARTS:
                restarts += 1
                cursor, more = start, True
                continue
            raise
        if r.get("accounts"):                                 # Plaid returns the accounts and their balances with every sync, so a separate accounts call is not needed
            upsert_accounts(db, item_id, inst, r["accounts"], record=False)          # the accounts must exist before their transactions; the balance is set again below
            got_accounts = r["accounts"]
        for t in r.get("added", []) + r.get("modified", []):
            amt = round(-float(t["amount"]), 2)        # Plaid: positive = outflow. We store positive = inflow. In whole cents, as Firefly III keeps it (Plaid's sandbox sends -52.34218)
            is_new = db.one("SELECT 1 FROM transactions WHERE id=?", (t["transaction_id"],)) is None
            pfc = t.get("personal_finance_category") or {}
            pcat = pfc.get("detailed") or pfc.get("primary") or ""
            akind = (db.one("SELECT kind FROM accounts WHERE id=?", (t["account_id"],)) or {}).get("kind")
            cat = ledger.categorize(db, t.get("merchant_name") or t["name"], amt, pcat, akind)
            with db.tx() as c:
                c.execute("""INSERT INTO transactions(id,account_id,date,name,amount,currency,category,pending,source,plaid_category) VALUES(?,?,?,?,?,?,?,?,?,?)
                             ON CONFLICT(id) DO UPDATE SET account_id=excluded.account_id, date=excluded.date, name=excluded.name, amount=excluded.amount,
                               pending=excluded.pending, plaid_category=excluded.plaid_category,
                               category=CASE WHEN transactions.category_locked=1 THEN transactions.category ELSE excluded.category END""",
                          (t["transaction_id"], t["account_id"], t["date"], t.get("merchant_name") or t["name"], amt,
                           t.get("iso_currency_code") or "USD", cat, int(t.get("pending", False)), "plaid", pcat))
                if is_new:
                    c.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?)",
                              (f"tx:{t['transaction_id']}", f"{t['date']}T00:00:00+00:00", "transaction",
                               f"{inst}: {t.get('merchant_name') or t['name']} {money(amt)}", amt, t["account_id"],
                               "pending" if t.get("pending") else "posted"))
            stats["added" if is_new else "modified"] += 1
        for t in r.get("removed", []):
            with db.tx() as c:
                c.execute("UPDATE ff_tx SET state='deleted' WHERE tx_id=? AND ff_id IS NOT NULL", (t["transaction_id"],))      # Firefly III's copy goes at the next push
                c.execute("DELETE FROM ff_tx WHERE tx_id=? AND ff_id IS NULL", (t["transaction_id"],))
                c.execute("DELETE FROM transactions WHERE id=?", (t["transaction_id"],))
            stats["removed"] += 1
        cursor, more = r["next_cursor"], r.get("has_more", False)
    with db.tx() as c:
        c.execute("UPDATE plaid_items SET cursor=? WHERE item_id=?", (cursor, item_id))
    if got_accounts:                                          # every page is in, pending transactions included: now the balance
        upsert_accounts(db, item_id, inst, got_accounts)
    else:                                                     # an older or simpler server that does not include them
        upsert_accounts(db, item_id, inst, plaid.accounts(token)["accounts"])

    if db.one("SELECT 1 FROM accounts WHERE item_id=? AND kind='investment'", (item_id,)):
        try:
            stats["holdings"] = sync_holdings(db, plaid, token)
        except Exception as e:  # not every institution supports investments
            stats["holdings_error"] = str(e)[:120]
    row = db.one("SELECT * FROM plaid_items WHERE item_id=?", (item_id,))          # the accounts are stored now, so what the bank holds decides
    live = plaidplan.hook_live(row, t0)
    rec_due = plaidplan.recurring_on(db, row, settings.get(db, "plaid_use_recurring") != "off") and (not row.get("last_slow") or (not live and t0 - row["last_slow"] >= plaidplan.RECURRING_EVERY))   # live: a webhook says when it changed
    try:
        if rec_due:                                       # Plaid bills Recurring Transactions per bank per month; the app's own detection works without it
            sync_recurring(db, plaid, token, item_id)
    except Exception as e:  # recurring needs history; don't fail the whole sync
        stats["recurring_error"] = str(e)[:120]
    with db.tx() as c:
        c.execute("UPDATE plaid_items SET status=NULL, status_detail=NULL, last_sync=?" + (", last_slow=?" if rec_due else "") + " WHERE item_id=?", (t0, t0, item_id) if rec_due else (t0, item_id))
    return stats


def sync_holdings(db, plaid: Plaid, token: str) -> int:
    r = plaid.holdings(token)
    secs = {x["security_id"]: x for x in r.get("securities", [])}
    n = 0
    for h in r.get("holdings", []):
        sec = secs.get(h["security_id"], {})
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO holdings VALUES(?,?,?,?,?,?)",
                      (h["account_id"], sec.get("ticker_symbol") or sec.get("name") or h["security_id"], sec.get("name"),
                       float(h["quantity"]), float(h.get("institution_price") or 0), float(h.get("institution_value") or 0)))
        n += 1
    return n


def sync_recurring(db, plaid: Plaid, token: str, item_id: str | None = None):
    ids = [a["id"] for a in db.all("SELECT id FROM accounts WHERE source='plaid'" + (" AND item_id=?" if item_id else ""), (item_id,) if item_id else ())]
    r = plaid.recurring(token, ids)
    for s in r.get("outflow_streams", []):
        if not s.get("is_active", True) or s["frequency"] not in CYCLE:
            continue
        amt = abs(float((s.get("last_amount") or s.get("average_amount") or {}).get("amount", 0)))
        nxt = s.get("predicted_next_date") or s["last_date"]
        with db.tx() as c:
            ev, un = CYCLE[s["frequency"]]
            c.execute("""INSERT INTO subscriptions(name,amount,cycle,every,unit,next_date,category,source,plaid_stream_id,created)
                         VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(plaid_stream_id) DO UPDATE SET amount=excluded.amount,next_date=excluded.next_date""",
                      (s.get("merchant_name") or s["description"], amt, recur.label(ev, un), ev, un, nxt, "Subscriptions", "plaid", s["stream_id"], now()))


def mark_item(db, item_id: str, status: str | None, detail: str = "") -> None:
    with db.tx() as c:
        c.execute("UPDATE plaid_items SET status=?, status_detail=? WHERE item_id=?", (status, detail[:200] or None, item_id))


def note(db, item_id: str | None, what: str, ok: bool, detail: str) -> None:
    """One line in the pull log (the last 300 are kept). Counts and error codes only: no amounts, payees or balances."""
    with db.tx() as c:
        bank = (c.execute("SELECT institution FROM plaid_items WHERE item_id=?", (item_id,)).fetchone() or [None])[0] if item_id else None      # kept: the bank may be removed later
        c.execute("INSERT INTO pull_log(at, item_id, what, ok, detail, bank) VALUES(?,?,?,?,?,?)", (time.time(), item_id, what, int(ok), detail[:300], bank))
        c.execute("DELETE FROM pull_log WHERE id <= (SELECT MAX(id) FROM pull_log) - 2000")


def counts(stats: dict) -> str:
    return f"{stats.get('added', 0)} new, {stats.get('modified', 0)} changed, {stats.get('removed', 0)} removed"


def note_billed(db, plaid: Plaid, every: float = 86400) -> int:
    """What Plaid bills each bank for (item.billed_products from /item/get: free, never reaches the bank), kept for the cost estimate.
    Each bank is read at most once a day. A failure is left for the next round: the estimate keeps what it last knew."""
    n, t = 0, clock()
    for r in db.all("SELECT item_id, token_enc FROM plaid_items WHERE billed_at IS NULL OR billed_at <= ?", (t - every,)):
        try:
            got = plaid.post("/item/get", {"access_token": crypto.decrypt(r["token_enc"])}).get("item") or {}
        except PlaidError:
            continue
        with db.tx() as c:
            c.execute("UPDATE plaid_items SET billed_products=?, billed_at=? WHERE item_id=?",
                      (",".join(sorted(str(x) for x in got.get("billed_products") or [])), t, r["item_id"]))
        n += 1
    return n


def sync_all(db, plaid: Plaid, force: bool = False) -> list[dict]:
    """Every bank that is due. One bank failing (e.g. its login needs repair) is recorded on it and never stops the others."""
    out = []
    for r in db.all("SELECT item_id FROM plaid_items"):
        out.append(pull_one(db, plaid, r["item_id"], force, "pull"))
    return out


def pull_one(db, plaid: Plaid, item_id: str, force: bool, what: str) -> dict:
    """sync_item, with the outcome written to the pull log. A bank error is recorded on that bank and returned, not raised."""
    try:
        res = sync_item(db, plaid, item_id, force)
    except PlaidLimit as e:
        note(db, item_id, what, False, f"stopped by your Plaid limit: {e}")
        raise                                                      # our own cap or budget: stop the whole round, the banks are fine
    except PlaidError as e:
        row = db.one("SELECT institution FROM plaid_items WHERE item_id=?", (item_id,)) or {}
        _log.warning("%s (%s) %s failed: %s", row.get("institution") or "bank", item_id[:8], what, e)
        if str(e).startswith("ITEM_"):                             # the bank's login needs repair: say so on that bank only
            mark_item(db, item_id, "error", str(e))
            with db.tx() as c:
                c.execute("UPDATE plaid_items SET last_try=? WHERE item_id=?", (clock(), item_id))
        note(db, item_id, what, False, str(e))
        return {"item": item_id, "error": str(e)[:160]}
    if "skipped" not in res:
        note(db, item_id, what, "error" not in res, res.get("error") or counts(res))
    return res


def handle_webhook(db, plaid: Plaid, body: dict) -> dict:
    """What a verified Plaid webhook means. New transactions: pull that bank now (and only then). Recurring or holdings changed: fetch just that.
    A login problem: remember it so the app can ask you to sign in again. Anything else is ignored."""
    item_id, typ, code = body.get("item_id"), body.get("webhook_type"), body.get("webhook_code")
    row = db.one("SELECT * FROM plaid_items WHERE item_id=?", (item_id,)) if item_id else None
    if not row:
        return {"ignored": "unknown item"}
    t0 = clock()
    with db.tx() as c:
        c.execute("UPDATE plaid_items SET last_hook=? WHERE item_id=?", (t0, item_id))
    token = crypto.decrypt(row["token_enc"])
    if typ == "TRANSACTIONS":
        if code in ("SYNC_UPDATES_AVAILABLE", "DEFAULT_UPDATE", "INITIAL_UPDATE", "HISTORICAL_UPDATE"):
            return {"synced": sync_item(db, plaid, item_id, force=True)}
        if code == "RECURRING_TRANSACTIONS_UPDATE":
            if plaidplan.recurring_on(db, row, settings.get(db, "plaid_use_recurring") != "off"):
                sync_recurring(db, plaid, token, item_id)
                with db.tx() as c:
                    c.execute("UPDATE plaid_items SET last_slow=? WHERE item_id=?", (t0, item_id))
                return {"recurring": "updated"}
            return {"ignored": "recurring is off for this bank"}
    elif typ == "HOLDINGS" and code == "DEFAULT_UPDATE":
        return {"holdings": sync_holdings(db, plaid, token)}
    elif typ == "ITEM":
        err = body.get("error") or {}
        if code == "ERROR":
            mark_item(db, item_id, "error", (err.get("error_code") or "ERROR") + ": " + (err.get("error_message") or ""))
        elif code in ("PENDING_EXPIRATION", "PENDING_DISCONNECT"):
            mark_item(db, item_id, "expiring", "Plaid says this bank's sign-in is about to expire")
        elif code == "NEW_ACCOUNTS_AVAILABLE":
            note(db, item_id, "new account", True, "this bank has an account that is not linked yet: press Add account to link it")
        elif code == "USER_PERMISSION_REVOKED":
            mark_item(db, item_id, "revoked", "Access was revoked at the bank")
        elif code == "LOGIN_REPAIRED":
            mark_item(db, item_id, None)
        elif code == "WEBHOOK_UPDATE_ACKNOWLEDGED" and err:      # only says the new address is saved; it never means a broken sign-in is fixed
            mark_item(db, item_id, "error", (err.get("error_code") or "ERROR") + ": " + (err.get("error_message") or ""))
        return {"item": code}
    return {"ignored": f"{typ} {code}"}
