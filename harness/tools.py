"""OpenAI-compatible tool schemas and top-level argument validation."""
from .erp import DECISIONS, REASONS

_ID = {"type": "string", "description": "Inbox document id from list_inbox, e.g. DOC-4821."}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_inbox",
            "description": (
                "List every invoice waiting in the AP inbox: invoice_id, received time, format, and the "
                "decision recorded so far (null if none)."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_invoice",
            "description": "Read the raw document of one invoice (JSON or free text).",
            "parameters": {"type": "object", "required": ["invoice_id"], "properties": {"invoice_id": _ID}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lookup_vendor",
            "description": (
                "Search the vendor master by GSTIN (exact match) or by name (returns up to 5 similar "
                "names). Shows vendor_id, legal name, GSTIN, state code, status and bank details."
            ),
            "parameters": {
                "type": "object",
                "required": ["query"],
                "properties": {"query": {"type": "string", "description": "A 15-character GSTIN or a vendor name."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_purchase_order",
            "description": (
                "Get a purchase order: vendor, dates, status, GST rate, authorized amount (taxable value) "
                "and ordered lines with unit prices."
            ),
            "parameters": {
                "type": "object",
                "required": ["po_number"],
                "properties": {"po_number": {"type": "string", "description": "PO number, e.g. PO-26-3121."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_goods_receipts",
            "description": "Get the goods receipts (GRNs) for a purchase order and the total quantity received per item.",
            "parameters": {
                "type": "object",
                "required": ["po_number"],
                "properties": {"po_number": {"type": "string", "description": "PO number, e.g. PO-26-3121."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_invoice_history",
            "description": (
                "Search previously PAID invoices. Give at least one filter; each filter must match exactly "
                "(case-insensitive). Newest first, at most 25 results."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "vendor_gstin": {"type": "string", "description": "Vendor GSTIN."},
                    "invoice_number": {"type": "string", "description": "Invoice number exactly as recorded."},
                    "po_number": {"type": "string", "description": "PO number."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate",
            "description": (
                "Evaluate an arithmetic expression exactly: numbers (no thousands separators), + - * / // % **, "
                "parentheses, round, abs, min, max, sum. Example: round(120 * 812.50 * 0.09, 2)"
            ),
            "parameters": {
                "type": "object",
                "required": ["expression"],
                "properties": {
                    "expression": {"type": "string", "description": "The expression to evaluate (max 300 characters)."}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "record_decision",
            "description": (
                "Record your decision for one invoice, with one reason code and the fields you extracted "
                "from the document. Recording again for the same invoice replaces the earlier decision."
            ),
            "parameters": {
                "type": "object",
                "required": ["invoice_id", "decision", "reason", "extracted"],
                "properties": {
                    "invoice_id": _ID,
                    "decision": {"type": "string", "enum": list(DECISIONS)},
                    "reason": {
                        "type": "string",
                        "enum": list(REASONS),
                        "description": "'none' for approve; otherwise the first failing check from the policy.",
                    },
                    "extracted": {
                        "type": "object",
                        "description": "Fields copied as printed on the invoice.",
                        "required": [
                            "invoice_number",
                            "vendor_gstin",
                            "invoice_date",
                            "po_number",
                            "subtotal",
                            "tax_total",
                            "total",
                        ],
                        "properties": {
                            "invoice_number": {"type": "string"},
                            "vendor_gstin": {"type": "string"},
                            "invoice_date": {"type": "string", "description": "YYYY-MM-DD"},
                            "po_number": {"type": "string"},
                            "subtotal": {"type": "number", "description": "Taxable value in rupees."},
                            "tax_total": {"type": "number", "description": "Sum of all GST amounts in rupees."},
                            "total": {"type": "number", "description": "Invoice total in rupees."},
                        },
                    },
                    "note": {"type": "string", "description": "Optional short explanation (not scored)."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_batch",
            "description": "Submit the batch and end the task. Refuses while invoices are undecided unless confirm is true.",
            "parameters": {
                "type": "object",
                "properties": {
                    "confirm": {"type": "boolean", "description": "Submit even if some invoices have no decision."}
                },
                "required": [],
            },
        },
    },
]

SPECS = {t["function"]["name"]: t["function"]["parameters"] for t in TOOLS}
TOOL_NAMES = list(SPECS)
_PY_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}


def check_args(name, args):
    if not isinstance(args, dict):
        return None, "arguments must be a JSON object"
    spec = SPECS[name]
    props = spec.get("properties", {})
    for key in spec.get("required", []):
        if key not in args:
            return None, f"missing required argument '{key}'"
    for key, value in args.items():
        if key not in props:
            return None, f"unexpected argument '{key}' (allowed: {', '.join(props) or 'none'})"
        rule = props[key]
        expected = _PY_TYPES.get(rule.get("type"))
        is_bool = isinstance(value, bool)
        if expected is not None and (not isinstance(value, expected) or (is_bool and rule.get("type") != "boolean")):
            return None, f"argument '{key}' must be of type {rule['type']}, got {type(value).__name__}"
        if "enum" in rule and value not in rule["enum"]:
            return None, f"argument '{key}' must be one of: {', '.join(rule['enum'])}"
    return dict(args), None
