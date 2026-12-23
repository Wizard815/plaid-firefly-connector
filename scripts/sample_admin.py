#!/usr/bin/env python3
"""The admin page with made-up banks, for screenshots and for trying the page out. Nothing here talks to Plaid, a bank or a real Firefly III.

    python3 scripts/sample_admin.py             # http://127.0.0.1:9304/admin, password: sample
    python3 scripts/sample_admin.py --trouble   # one bank needs signing in again, one account waits for approval

The bank names are the pretend banks of Plaid's own Sandbox. A "Sample data" line is added to the top of the page."""
import hashlib
import json
import os
import random
import sys
import tempfile
import threading
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
import httpx  # noqa: E402
import uvicorn  # noqa: E402
from cryptography.fernet import Fernet  # noqa: E402

GATEWAY, WORKERS = 9304, {"alex": 9305, "sam": 9306}
RIBBON = '<div style="background:#14232b;color:#fff;text-align:center;padding:7px 12px;font:600 14px system-ui,sans-serif">Sample data: made-up banks, accounts and people</div>'
sha = lambda s: hashlib.sha256(s.encode()).hexdigest()                                                                       # noqa: E731
BANKS = {
    "alex": [("First Platypus Bank", "12h", 2.1, True, [("Everyday Checking", "4821", "cash", "checking", 2145.85), ("Bills Checking", "7730", "cash", "checking", 812.40)]),
             ("Tartan Bank", "daily", 5.4, True, [("Rewards Card", "0182", "credit", "credit card", 952.80)]),
             ("Tattersall Federal Credit Union", "weekly", 40, True, [("High Yield Savings", "0099", "cash", "savings", 8374.63), ("Car Loan", "6204", "loan", "auto", 11250.00)]),
             ("Houndstooth Bank", "weekly", 63, False, [("Retirement 401k", "5555", "investment", "401k", 48250.00)])],
    "sam": [("Royal Bank of Plaid", "daily", 7, True, [("Checking", "3390", "cash", "checking", 1630.12)])]}
SHOPS = ["Grocery Store", "Gas Station", "Coffee Shop", "Pharmacy", "Hardware Store", "Bookshop", "Electric Company", "Streaming Service"]


def plaid(req: httpx.Request) -> httpx.Response:
    path = req.url.path
    if path == "/item/get":
        return httpx.Response(200, json={"item": {"institution_id": "ins_sample", "billed_products": ["transactions"]}})
    if path == "/institutions/get_by_id":
        return httpx.Response(200, json={"institution": {"status": {"item_logins": {"status": "HEALTHY"}, "transactions_updates": {"status": "HEALTHY"}, "health_incidents": []}}})
    if path == "/link/token/create":
        return httpx.Response(200, json={"link_token": "link-sandbox-sample"})
    return httpx.Response(200, json={"added": [], "modified": [], "removed": [], "next_cursor": "c", "has_more": False, "accounts": [], "request_id": "sample"})


def seed(db, person: str, trouble: bool):
    from plaidproxy import crypto
    rnd, now = random.Random(5), time.time()
    with db.tx() as c:
        for n, (bank, schedule, hours, live, accounts) in enumerate(BANKS[person]):
            item, bad = f"{person}-item-{n}", trouble and n == 1
            c.execute("INSERT INTO plaid_items(item_id, institution, token_enc, cursor, last_sync, last_try, schedule, last_hook, institution_id, billed_products, billed_at, hook_url, status, status_detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (item, bank, crypto.encrypt("access-sandbox-sample"), "c", now - hours * 3600, now - hours * 3600, schedule, now - 3600 if live else None, "ins_sample", json.dumps(["transactions"]), now, "https://bank.example.com/webhooks/plaid",
                       "error" if bad else None, "ITEM_LOGIN_REQUIRED: the login details of this item have changed" if bad else None))
            for name, mask, kind, subtype, balance in accounts:
                acct = f"{item}-{mask}"
                c.execute("INSERT INTO accounts(id, item_id, source, institution, name, kind, subtype, mask, balance, updated) VALUES(?,?,'plaid',?,?,?,?,?,?,?)", (acct, item, bank, name, kind, subtype, mask, balance, date.today().isoformat()))
                c.execute("INSERT INTO ff_accounts(account_id, mode) VALUES(?,?)", (acct, "pending" if trouble and mask == "5555" else "create"))
                if kind in ("cash", "credit"):
                    for k in range(60):
                        c.execute("INSERT INTO transactions(id, account_id, date, name, amount, source) VALUES(?,?,?,?,?,'plaid')", (f"{acct}-{k}", acct, (date.today() - timedelta(days=k * 1.5)).isoformat(), rnd.choice(SHOPS), -round(rnd.uniform(4, 90), 2)))
        for k in range(9, 0, -1):
            for n, (bank, _, hours, _, _) in enumerate(BANKS[person]):
                at, item, bad = now - hours * 3600 - (k - 1) * 43200, f"{person}-item-{n}", trouble and n == 1 and k == 1
                new = rnd.randint(1, 9)
                c.execute("INSERT INTO pull_log(at, item_id, what, ok, detail, bank) VALUES(?,?,'pull',?,?,?)", (at, item, int(not bad), "ITEM_LOGIN_REQUIRED: the login details of this item have changed" if bad else f"{new} new, 0 changed, 0 removed", bank))
                if not bad:
                    c.execute("INSERT INTO pull_log(at, item_id, what, ok, detail, bank) VALUES(?,NULL,'firefly',1,?,NULL)", (at + 20, f"{new} sent"))
        rows = c.execute("SELECT at, item_id, what, ok, detail, bank FROM pull_log ORDER BY at").fetchall()
        c.execute("DELETE FROM pull_log")
        c.executemany("INSERT INTO pull_log(at, item_id, what, ok, detail, bank) VALUES(?,?,?,?,?,?)", [tuple(r) for r in rows])
        c.execute("INSERT INTO plaid_usage(day, endpoint, calls) VALUES(?, '/transactions/sync', ?)", (date.today().isoformat(), 6 if person == "alex" else 2))


def serve(app, port: int) -> threading.Thread:
    t = threading.Thread(target=uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning", access_log=False)).run, daemon=True)
    t.start()
    for _ in range(80):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                return t
        except httpx.HTTPError:
            time.sleep(0.1)
    raise SystemExit(f"port {port} did not come up")


def main(trouble: bool):
    tmp = Path(tempfile.mkdtemp(prefix="sample-admin-"))
    ui = tmp / "ui"
    ui.mkdir()
    for f in ("admin.html", "link.html"):
        (ui / f).write_text((ROOT / "ui" / f).read_text().replace("<body>", "<body>" + RIBBON, 1))
    os.environ.update({"FIELD_KEY": Fernet.generate_key().decode(), "INTERNAL_SECRET": "sample", "UI_DIR": str(ui), "GATEWAY_STATE": str(tmp / "state.json")})
    os.environ.pop("PLAID_BASE_URL", None)
    from plaidproxy import gateway, worker
    from plaidproxy.db import DB
    from tests.fake_firefly import FakeFirefly
    app = gateway.create_app({"people": [{"name": n, "url": f"http://127.0.0.1:{p}", "internal_secret": "sample", "user_token_sha256": sha(n)} for n, p in WORKERS.items()], "admin_token_sha256": sha("sample")})
    threads = [serve(app, GATEWAY)]
    admin, token = {"Authorization": "Bearer sample"}, "sample-firefly-token-000000000000"
    base = f"http://127.0.0.1:{GATEWAY}"
    httpx.put(base + "/admin/policy", headers=admin, json={
        "default": {"plaid_client_id": "sampleclientid0000", "plaid_secret": "samplesecret0000", "plaid_env": "sandbox", "public_url": "https://bank.example.com"},
        "people": {n: {"firefly_url": "https://firefly.example.com", "firefly_token": token} for n in WORKERS}}).raise_for_status()
    os.environ["GATEWAY_URL"] = base
    for n, port in WORKERS.items():
        os.environ["PERSON_NAME"] = n
        db, ff = DB(str(tmp / n / "proxy.db")), FakeFirefly(token)
        seed(db, n, trouble)
        threads.append(serve(worker.create_app(db=db, plaid_transport=httpx.MockTransport(plaid), firefly_transport=ff.transport()), port))
        httpx.get(f"{base}/admin/p/{n}/api/firefly/status", headers=admin).raise_for_status()       # the worker fetches its limits and connection
        httpx.post(f"{base}/admin/p/{n}/api/firefly/sync", headers=admin, timeout=60).raise_for_status()
    print(f"ready {base}/admin  password: sample", flush=True)
    try:
        threads[0].join()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main("--trouble" in sys.argv)
