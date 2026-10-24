"""In-memory ERP service implementing the 9 Accounts Payable domain tools."""
import ast
import hashlib
import json
import operator
import re
from datetime import date

DECISIONS = ("approve", "reject", "flag_for_review")
REJECT_REASONS = (
    "duplicate",
    "math_error",
    "tax_error",
    "po_not_found",
    "vendor_mismatch",
    "po_closed",
    "dated_before_po",
)
FLAG_REASONS = (
    "lookalike_vendor",
    "vendor_not_approved",
    "price_variance",
    "qty_not_received",
    "exceeds_po_balance",
    "split_invoice",
    "over_limit",
)
REASONS = ("none",) + REJECT_REASONS + FLAG_REASONS
FIELDS = ("invoice_number", "vendor_gstin", "invoice_date", "po_number", "subtotal", "tax_total", "total")
MONEY_FIELDS = ("subtotal", "tax_total", "total")
SUFFIX_WORDS = {"PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "CO"}
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z]$")
MONTHS = {
    m: i
    for i, m in enumerate(
        ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], start=1
    )
}
MAX_RESULTS = 25
MAX_RUPEES = 10 ** 12

_BINARY = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"round": round, "abs": abs, "min": min, "max": max, "sum": sum}
GROUPING_HINT = " (write numbers without thousands separators: 123456.50, not 1,23,456.50)"


def rupees(paise):
    return round(paise / 100, 2)


def norm_invoice_number(text):
    text = re.sub(r"\d+", lambda m: str(int(m.group())), str(text).upper())
    return re.sub(r"[\s\-/._]", "", text)


def norm_name(text):
    words = re.sub(r"[.,&]", " ", str(text).upper()).split()
    while words and words[-1] in SUFFIX_WORDS:
        words.pop()
    return " ".join(words)


def edit_distance(a, b):
    if a == b:
        return 0
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def parse_date(text):
    text = str(text).strip()
    try:
        if m := re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text):
            return date(int(m[1]), int(m[2]), int(m[3]))
        if m := re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})", text):
            return date(int(m[3]), int(m[2]), int(m[1]))
        if m := re.fullmatch(r"(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})", text):
            return date(int(m[3]), MONTHS[m[2][:3].upper()], int(m[1]))
        if m := re.fullmatch(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})", text):
            return date(int(m[3]), MONTHS[m[1][:3].upper()], int(m[2]))
    except (KeyError, ValueError):
        return None
    return None


def parse_money(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value != value or abs(value) > MAX_RUPEES:
            return None
        return round(value * 100)
    if not isinstance(value, str):
        return None
    text = value.replace("₹", "").replace("INR", "").replace("Rs.", "").replace("Rs", "")
    text = text.replace(",", "").replace(" ", "").strip()
    if len(text) > 20 or not re.fullmatch(r"-?\d+(\.\d+)?", text):
        return None
    whole, _, frac = text.lstrip("-").partition(".")
    paise = int(whole) * 100 + int((frac + "00")[:2]) + (1 if len(frac) > 2 and frac[2] >= "5" else 0)
    return -paise if text.startswith("-") else paise


def _calc(node):
    if isinstance(node, ast.Expression):
        return _calc(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_calc(e) for e in node.elts]
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return _UNARY[type(node.op)](_calc(node.operand))
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        left, right = _calc(node.left), _calc(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 10 or abs(left) > 1e6):
            raise ValueError("exponent too large")
        return _BINARY[type(node.op)](left, right)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _FUNCS
        and not node.keywords
    ):
        return _FUNCS[node.func.id](*[_calc(a) for a in node.args])
    raise ValueError("only numbers, + - * / // % **, parentheses, round, abs, min, max, sum are allowed")


def calculate(expression):
    expression = str(expression).replace("₹", "")
    if len(expression) > 300:
        raise ValueError("expression longer than 300 characters")
    grouped = re.search(r"\d,\d{2,3}\b", expression) is not None
    try:
        value = _calc(ast.parse(expression, mode="eval"))
    except SyntaxError as exc:
        raise ValueError(f"not a valid expression: {exc.msg}" + (GROUPING_HINT if grouped else "")) from None
    if isinstance(value, list):
        raise ValueError("the expression must evaluate to a single number" + (GROUPING_HINT if grouped else ""))
    if abs(value) > 1e15:
        raise ValueError("result too large")
    return round(value, 6) if isinstance(value, float) else value


def _error(code, message, hint=None):
    error = {"code": code, "message": message}
    if hint:
        error["hint"] = hint
    return {"ok": False, "error": error}, True


class ERP:
    def __init__(self, world):
        self.world = world
        self.world_hash = hashlib.sha256(json.dumps(world, sort_keys=True).encode()).hexdigest()
        self.vendors = world["vendors"]
        self.pos = world["purchase_orders"]
        self.grns = world["goods_receipts"]
        self.history = world["history"]
        self.inbox = sorted(world["inbox"], key=lambda d: (d["received_at"], d["invoice_id"]))
        self.docs = {d["invoice_id"]: d for d in self.inbox}
        self.decisions = {}
        self.submitted = False

    def call(self, name, args):
        handler = getattr(self, "tool_" + str(name), None)
        if handler is None:
            return _error("unknown_tool", f"unknown tool '{name}'")
        if self.submitted and name != "list_inbox":
            return _error("episode_over", "the batch was already submitted")
        if not isinstance(args, dict):
            return _error("bad_arguments", "arguments must be a JSON object")
        try:
            return handler(**args)
        except TypeError as exc:
            return _error("bad_arguments", f"wrong arguments for {name}: {exc}")
        except Exception as exc:
            return _error("tool_failed", f"{type(exc).__name__}: {exc}")

    def state(self):
        return {"world_hash": self.world_hash, "decisions": self.decisions, "submitted": self.submitted}

    def tool_list_inbox(self):
        rows = [
            {
                "invoice_id": d["invoice_id"],
                "received_at": d["received_at"],
                "format": d["format"],
                "decision": (self.decisions.get(d["invoice_id"]) or {}).get("decision"),
            }
            for d in self.inbox
        ]
        return {"ok": True, "invoices": rows, "total": len(rows), "decided": len(self.decisions)}, False

    def tool_read_invoice(self, invoice_id):
        doc = self.docs.get(str(invoice_id).strip())
        if doc is None:
            return _error(
                "not_found",
                f"no invoice with id '{invoice_id}' in the inbox",
                "call list_inbox to see the valid invoice ids",
            )
        return {
            "ok": True,
            "invoice_id": doc["invoice_id"],
            "format": doc["format"],
            "content": doc["content"][:4000],
        }, False

    def _vendor_view(self, v):
        return {
            k: v[k]
            for k in (
                "vendor_id",
                "name",
                "gstin",
                "state_code",
                "status",
                "bank_account_last4",
                "payment_terms",
            )
        }

    def tool_lookup_vendor(self, query):
        raw = str(query).strip()
        if not raw:
            return _error("bad_arguments", "query must be a vendor name or GSTIN")
        compact = raw.upper().replace(" ", "")
        if GSTIN_RE.fullmatch(compact):
            matches = [self._vendor_view(v) for v in self.vendors if v["gstin"] == compact]
            return {"ok": True, "query": raw, "matched_by": "gstin", "matches": matches}, False
        wanted = norm_name(raw)
        scored = []
        for v in self.vendors:
            name = norm_name(v["name"])
            distance = edit_distance(wanted, name)
            first_word = wanted.split()[:1] == name.split()[:1]
            if distance <= 3 or (wanted and (wanted in name or name in wanted)) or first_word:
                scored.append((distance, v["name"], v))
        matches = [self._vendor_view(v) for _, _, v in sorted(scored, key=lambda s: (s[0], s[1]))[:5]]
        return {"ok": True, "query": raw, "matched_by": "name", "matches": matches}, False

    def tool_get_purchase_order(self, po_number):
        po = self.pos.get(str(po_number).strip().upper())
        if po is None:
            return _error(
                "not_found",
                f"no purchase order '{po_number}'",
                "check the PO number printed on the invoice",
            )
        view = {
            k: po[k]
            for k in ("po_number", "vendor_id", "vendor_name", "po_date", "valid_until", "status", "gst_rate")
        }
        view["authorized_amount"] = rupees(po["authorized_amount"])
        view["lines"] = [
            {
                "item_code": l["item_code"],
                "description": l["description"],
                "qty": l["qty"],
                "unit_price": rupees(l["unit_price"]),
            }
            for l in po["lines"]
        ]
        return {"ok": True, "purchase_order": view}, False

    def tool_get_goods_receipts(self, po_number):
        key = str(po_number).strip().upper()
        if key not in self.pos:
            return _error(
                "not_found",
                f"no purchase order '{po_number}'",
                "check the PO number printed on the invoice",
            )
        receipts = self.grns.get(key, [])
        totals = {}
        for r in receipts:
            totals[r["item_code"]] = totals.get(r["item_code"], 0) + r["qty"]
        return {"ok": True, "po_number": key, "receipts": receipts, "total_received": totals}, False

    def tool_search_invoice_history(self, vendor_gstin=None, invoice_number=None, po_number=None):
        filters = {"vendor_gstin": vendor_gstin, "invoice_number": invoice_number, "po_number": po_number}
        filters = {k: str(v).strip().upper() for k, v in filters.items() if v not in (None, "")}
        if not filters:
            return _error("bad_arguments", "give at least one of vendor_gstin, invoice_number, po_number")
        rows = [h for h in self.history if all(str(h[k]).upper() == v for k, v in filters.items())]
        rows.sort(key=lambda h: (h["invoice_date"], h["invoice_number"]), reverse=True)
        out = [
            {
                "invoice_number": h["invoice_number"],
                "vendor_gstin": h["vendor_gstin"],
                "vendor_name": h["vendor_name"],
                "invoice_date": h["invoice_date"],
                "po_number": h["po_number"],
                "subtotal": rupees(h["subtotal"]),
                "tax_total": rupees(h["tax_total"]),
                "total": rupees(h["total"]),
                "status": h["status"],
            }
            for h in rows[:MAX_RESULTS]
        ]
        return {"ok": True, "filters": filters, "results": out, "count": len(rows), "shown": len(out)}, False

    def tool_calculate(self, expression):
        try:
            return {"ok": True, "expression": str(expression), "result": calculate(expression)}, False
        except (SyntaxError, ValueError, TypeError, ZeroDivisionError, OverflowError) as exc:
            return _error(
                "bad_expression",
                str(exc) or type(exc).__name__,
                "example: round(120 * 812.00 * 0.09, 2)",
            )

    def tool_record_decision(self, invoice_id=None, decision=None, reason=None, extracted=None, note=None):
        invoice_id = str(invoice_id or "").strip()
        if invoice_id not in self.docs:
            return _error(
                "not_found",
                f"no invoice with id '{invoice_id}' in the inbox",
                "call list_inbox to see the valid invoice ids",
            )
        if decision not in DECISIONS:
            return _error("bad_decision", f"decision must be one of {', '.join(DECISIONS)}")
        if reason not in REASONS:
            return _error("bad_reason", f"unknown reason '{reason}'", "valid reasons: " + ", ".join(REASONS))
        if decision == "approve" and reason != "none":
            return _error("bad_reason", "an approval takes reason 'none'")
        if decision != "approve" and reason == "none":
            return _error("bad_reason", f"'{decision}' needs a reason code", "valid reasons: " + ", ".join(REASONS[1:]))
        if not isinstance(extracted, dict):
            return _error("bad_extracted", "extracted must be an object with: " + ", ".join(FIELDS))
        missing = [f for f in FIELDS if f not in extracted]
        if missing:
            return _error(
                "bad_extracted",
                "extracted is missing: " + ", ".join(missing),
                "use an empty string for a field you cannot find",
            )
        clean = {}
        for field in ("invoice_number", "vendor_gstin", "po_number"):
            value = extracted[field]
            if not isinstance(value, str) or len(value) > 40:
                return _error("bad_extracted", f"'{field}' must be text (at most 40 characters)")
            clean[field] = value.strip()
        parsed = parse_date(extracted["invoice_date"]) if extracted["invoice_date"] != "" else None
        if extracted["invoice_date"] != "" and parsed is None:
            return _error(
                "bad_extracted",
                f"cannot read invoice_date '{extracted['invoice_date']}'",
                "use YYYY-MM-DD, e.g. 2026-10-05",
            )
        clean["invoice_date"] = parsed.isoformat() if parsed else ""
        for field in MONEY_FIELDS:
            paise = parse_money(extracted[field])
            if paise is None:
                return _error("bad_extracted", f"'{field}' must be a number of rupees, e.g. 141600.00")
            clean[field] = paise
        previous = self.decisions.get(invoice_id)
        self.decisions[invoice_id] = {
            "decision": decision,
            "reason": reason,
            "extracted": clean,
            "note": str(note)[:300] if note else "",
            "revisions": (previous or {}).get("revisions", -1) + 1,
        }
        undecided = len(self.docs) - len(self.decisions)
        return {
            "ok": True,
            "invoice_id": invoice_id,
            "recorded": decision,
            "reason": reason,
            "revised": previous is not None,
            "decided": len(self.decisions),
            "undecided": undecided,
        }, False

    def tool_submit_batch(self, confirm=False):
        undecided = [i for i in self.docs if i not in self.decisions]
        if undecided and confirm is not True:
            return _error(
                "undecided_invoices",
                f"{len(undecided)} invoice(s) have no decision: " + ", ".join(undecided[:15]),
                "record a decision for each, or call submit_batch with confirm=true to submit anyway",
            )
        self.submitted = True
        return {"ok": True, "submitted": True, "decided": len(self.decisions), "undecided": len(undecided)}, False
