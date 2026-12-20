"""What Plaid charges on the pay-as-you-go plan (the list price you pasted), and an estimate of this worker's month from what it really uses.

Billed per linked item per month: Transactions $0.30, Recurring Transactions $0.15 (only if used), Investments Holdings $0.18 (only for items with an investment account),
Liabilities $0.20 (only on items Plaid bills it for: links made by an older app asked for it; this app never does).
Billed per call: Transactions Refresh $0.12 (successful), Balance $0.10. Auth, Identity, Income, Assets and the rest are not used by this app.
"""
PRICE = {"transactions": 0.30, "recurring": 0.15, "investments": 0.18, "liabilities": 0.20, "refresh_call": 0.12, "balance_call": 0.10}
PER_CALL = {"/transactions/refresh": 0.12, "/investments/refresh": 0.12, "/accounts/balance/get": 0.10, "/identity/get": 1.50, "/auth/get": 1.50}     # billed per use, so they are the ones a budget must stop
LIST_AS_OF = "pay-as-you-go list price you provided"


def estimate(db, use_recurring: bool, by_endpoint: dict) -> dict:
    from plaidproxy import plaidplan
    items = db.all("SELECT * FROM plaid_items")
    lines = []
    n = len(items)
    if n:
        lines.append({"label": "Transactions", "qty": n, "unit": "item / month", "rate": PRICE["transactions"], "cost": round(n * PRICE["transactions"], 2)})
    rec = [i for i in items if plaidplan.recurring_on(db, i, use_recurring)]
    if rec:
        lines.append({"label": "Recurring transactions", "qty": len(rec), "unit": "item / month", "rate": PRICE["recurring"], "cost": round(len(rec) * PRICE["recurring"], 2),
                      "optional": "Only on banks where it is switched on (by default: banks with a checking account or a card). Turn it off per bank to rely on this app's own detection."})
    billed = lambda i, prod: prod in (i.get("billed_products") or "").split(",")
    inv = [i for i in items if billed(i, "investments") or (not i.get("billed_products") and db.one("SELECT 1 FROM accounts WHERE item_id=? AND kind='investment'", (i["item_id"],)))]
    if inv:
        lines.append({"label": "Investments holdings", "qty": len(inv), "unit": "item / month", "rate": PRICE["investments"], "cost": round(len(inv) * PRICE["investments"], 2)})
    liab = [i for i in items if "liabilities" in (i.get("billed_products") or "").split(",")]
    if liab:
        lines.append({"label": "Liabilities", "qty": len(liab), "unit": "item / month", "rate": PRICE["liabilities"], "cost": round(len(liab) * PRICE["liabilities"], 2),
                      "optional": "Billed because these banks were first linked asking for it. This app never reads it; it goes away only if the bank is linked again from new."})
    for ep, key, label in (("/transactions/refresh", "refresh_call", "Transactions refresh"), ("/accounts/balance/get", "balance_call", "Balance")):
        calls = by_endpoint.get(ep, 0)
        if calls:
            lines.append({"label": label, "qty": calls, "unit": "call", "rate": PRICE[key], "cost": round(calls * PRICE[key], 2)})
    return {"lines": lines, "total": round(sum(x["cost"] for x in lines), 2), "per_item": round(PRICE["transactions"] + (PRICE["recurring"] if use_recurring else 0), 2)}
