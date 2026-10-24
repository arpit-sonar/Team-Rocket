"""Scripted reference AP solver using only public ERP tools."""
import json
import re
from datetime import date

from .erp import parse_date, parse_money
from .policy import evaluate

MONEY = r"([\d,]+\.\d{2})"


def _money(value):
    paise = parse_money(value)
    if paise is None:
        raise ValueError(f"unreadable amount {value!r}")
    return paise


def _rate(text):
    return float(str(text).replace("%", "").strip())


def _date(text):
    parsed = parse_date(text)
    if parsed is None:
        raise ValueError(f"unreadable date {text!r}")
    return parsed


def _finish(inv):
    inv["tax_total"] = sum(t["amount"] for t in inv["taxes"])
    inv["po_number"] = inv["po_number"].strip()
    inv["invoice_number"] = inv["invoice_number"].strip()
    inv["vendor_gstin"] = inv["vendor_gstin"].strip().upper()
    return inv


def parse_document(fmt, content):
    if fmt == "json":
        doc = json.loads(content)
        if "seller" in doc:
            return _finish(
                {
                    "vendor_name": doc["seller"]["name"],
                    "vendor_gstin": doc["seller"]["gstin"],
                    "invoice_number": doc["invoice_number"],
                    "invoice_date": _date(doc["invoice_date"]),
                    "po_number": doc["po_number"],
                    "lines": [
                        {
                            "item_code": l["item_code"],
                            "qty": int(l["qty"]),
                            "unit_price": _money(l["unit_price"]),
                            "amount": _money(l["amount"]),
                        }
                        for l in doc["lines"]
                    ],
                    "subtotal": _money(doc["taxable_value"]),
                    "taxes": [
                        {"type": t["type"], "rate": _rate(t["rate"]), "amount": _money(t["amount"])}
                        for t in doc["taxes"]
                    ],
                    "total": _money(doc["total"]),
                }
            )
        return _finish(
            {
                "vendor_name": doc["supplier"]["legal_name"],
                "vendor_gstin": doc["supplier"]["gst_no"],
                "invoice_number": doc["inv_no"],
                "invoice_date": _date(doc["inv_date"]),
                "po_number": doc["order_ref"],
                "lines": [
                    {
                        "item_code": l["code"],
                        "qty": int(l["quantity"]),
                        "unit_price": _money(l["rate"]),
                        "amount": _money(l["value"]),
                    }
                    for l in doc["items"]
                ],
                "subtotal": _money(doc["sub_total"]),
                "taxes": [
                    {"type": k, "rate": _rate(v["rate"]), "amount": _money(v["amount"])}
                    for k, v in doc["tax"].items()
                ],
                "total": _money(doc["grand_total"]),
            }
        )

    lines = [l.rstrip() for l in content.splitlines()]
    if lines and lines[0].strip() == "TAX INVOICE":
        field = lambda label: next(
            re.match(rf"^{label}\s*:\s*(.+)$", l).group(1).strip()
            for l in lines
            if re.match(rf"^{label}\s*:", l)
        )
        rows = [re.match(rf"^\d+\s+([A-Z]{{2}}-\d{{3}})\s+(.*?)\s+(\d+)\s+{MONEY}\s+{MONEY}$", l) for l in lines]
        taxes = [re.match(rf"^(CGST|SGST|IGST) @ ([\d.]+)%\s*:\s*₹\s*{MONEY}$", l) for l in lines]
        return _finish(
            {
                "vendor_name": field("Seller"),
                "vendor_gstin": field("GSTIN"),
                "invoice_number": field("Invoice No"),
                "invoice_date": _date(field("Invoice Date")),
                "po_number": field("PO Reference"),
                "lines": [
                    {"item_code": m[1], "qty": int(m[3]), "unit_price": _money(m[4]), "amount": _money(m[5])}
                    for m in rows
                    if m
                ],
                "subtotal": _money(field("Taxable Value").replace("₹", "")),
                "taxes": [{"type": m[1], "rate": float(m[2]), "amount": _money(m[3])} for m in taxes if m],
                "total": _money(field("Total Amount").replace("₹", "")),
            }
        )

    head = re.match(r"^(.+) \| GSTIN ([0-9A-Za-z]{15})$", lines[0])
    bill = re.match(r"^Bill No\. (.+) dated (.+)$", lines[1])
    order = re.search(r"Your Order: (\S+)", lines[2])
    items = [re.match(rf"^([A-Z]{{2}}-\d{{3}}) (.+) - (\d+) nos @ Rs\. {MONEY} = Rs\. {MONEY}$", l) for l in lines]
    footer = next(l for l in lines if l.startswith("Sub-total Rs."))
    parts = [p.strip() for p in footer.split("|")]
    taxes = [re.match(rf"^(CGST|SGST|IGST) ([\d.]+)% Rs\. {MONEY}$", p) for p in parts]
    return _finish(
        {
            "vendor_name": head[1],
            "vendor_gstin": head[2],
            "invoice_number": bill[1],
            "invoice_date": _date(bill[2]),
            "po_number": order[1],
            "lines": [
                {"item_code": m[1], "qty": int(m[3]), "unit_price": _money(m[4]), "amount": _money(m[5])}
                for m in items
                if m
            ],
            "subtotal": _money(re.match(rf"^Sub-total Rs\. {MONEY}$", parts[0])[1]),
            "taxes": [{"type": m[1], "rate": float(m[2]), "amount": _money(m[3])} for m in taxes if m],
            "total": _money(re.match(rf"^Grand Total Rs\. {MONEY}$", parts[-1])[1]),
        }
    )


def _po_from_tool(result):
    if not result.get("ok"):
        return None
    po = dict(result["purchase_order"])
    po["po_date"] = date.fromisoformat(po["po_date"])
    po["valid_until"] = date.fromisoformat(po["valid_until"])
    po["authorized_amount"] = _money(po["authorized_amount"])
    po["lines"] = [{**l, "unit_price": _money(l["unit_price"])} for l in po["lines"]]
    return po


def _history_from_tool(result):
    if not result.get("ok"):
        return []
    return [{**h, "subtotal": _money(h["subtotal"]), "total": _money(h["total"])} for h in result["results"]]


def plan():
    inbox = (yield [("list_inbox", {})])[0]
    metas = inbox["invoices"]
    docs = yield [("read_invoice", {"invoice_id": m["invoice_id"]}) for m in metas]
    batch = []
    for meta, doc in zip(metas, docs):
        inv = parse_document(doc["format"], doc["content"])
        inv.update(invoice_id=meta["invoice_id"], received_at=meta["received_at"])
        batch.append(inv)

    calls = {}

    def want(tool, **args):
        key = tool + json.dumps(args, sort_keys=True)
        calls.setdefault(key, (tool, args))
        return key

    keys = []
    for inv in batch:
        keys.append(
            {
                "vendor": want("lookup_vendor", query=inv["vendor_gstin"]),
                "candidates": want("lookup_vendor", query=inv["vendor_name"]),
                "po": want("get_purchase_order", po_number=inv["po_number"]),
                "grn": want("get_goods_receipts", po_number=inv["po_number"]),
                "hist_vendor": want("search_invoice_history", vendor_gstin=inv["vendor_gstin"]),
                "hist_po": want("search_invoice_history", po_number=inv["po_number"]),
            }
        )
    order = list(calls)
    results = dict(zip(order, (yield [calls[k] for k in order])))

    decisions = []
    for inv, k in zip(batch, keys):
        by_gstin = results[k["vendor"]].get("matches", [])
        ctx = {
            "vendor": next((v for v in by_gstin if v["gstin"] == inv["vendor_gstin"]), None),
            "candidates": results[k["candidates"]].get("matches", []),
            "po": _po_from_tool(results[k["po"]]),
            "received": results[k["grn"]].get("total_received", {}) if results[k["grn"]].get("ok") else {},
            "history_vendor": _history_from_tool(results[k["hist_vendor"]]),
            "history_po": _history_from_tool(results[k["hist_po"]]),
        }
        decision, reason = evaluate(inv, ctx, batch)
        decisions.append(
            (
                "record_decision",
                {
                    "invoice_id": inv["invoice_id"],
                    "decision": decision,
                    "reason": reason,
                    "extracted": {
                        "invoice_number": inv["invoice_number"],
                        "vendor_gstin": inv["vendor_gstin"],
                        "invoice_date": inv["invoice_date"].isoformat(),
                        "po_number": inv["po_number"],
                        "subtotal": inv["subtotal"] / 100,
                        "tax_total": inv["tax_total"] / 100,
                        "total": inv["total"] / 100,
                    },
                },
            )
        )
    yield decisions
    yield [("submit_batch", {"confirm": True})]


def solve_in_process(erp, observe=None):
    steps = plan()
    results, step = None, 0
    try:
        while True:
            batch = steps.send(results) if results is not None else next(steps)
            results = []
            for tool, args in batch:
                step += 1
                result = erp.call(tool, args)[0]
                if observe is not None:
                    observe(tool, args, json.dumps(result), step)
                results.append(result)
    except StopIteration:
        pass
    return erp.decisions
