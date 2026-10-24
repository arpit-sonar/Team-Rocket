"""Environment wrapper connecting the harness to the sandbox ERP container."""
import hashlib
import json

from .checks import CheckTracker
from .generator import build_task
from .verifier import verify
from .web import APIError, APITimeoutError, request_json

PASS_SCORE = 0.95


class SandboxDown(RuntimeError):
    pass


class Env:
    def __init__(self, sandbox_url, tool_timeout=60):
        self.url = sandbox_url.rstrip("/")
        self.tool_timeout = tool_timeout
        self.task = None
        self.done = False
        self.tracker = None
        self.current_step = 0

    def _request(self, method, path, payload=None):
        try:
            return request_json(method, self.url + path, payload, timeout=self.tool_timeout, direct=True)[0]
        except APITimeoutError as exc:
            raise TimeoutError(f"the sandbox took longer than {self.tool_timeout}s") from exc
        except APIError as exc:
            raise SandboxDown(f"sandbox not responding: {type(exc).__name__}: {exc}") from exc

    def reset(self, task_id, seed):
        self.task = build_task(task_id, seed)
        self.done = False
        self.tracker = CheckTracker(self.task)
        self.current_step = 0
        self._request("POST", "/reset", {"world": self.task.world})
        n = len(self.task.world["inbox"])
        return (
            f"{self.task.instructions}\n\nThere are {n} invoices in the inbox. Start with list_inbox. "
            "You can make up to 10 tool calls in one reply, so work on several invoices at once."
        )

    def begin_step(self, step):
        self.current_step = step

    def step(self, name, args):
        try:
            result = self._request("POST", "/tool", {"name": name, "args": args})
        except TimeoutError as exc:
            return json.dumps({"ok": False, "error": {"code": "timeout", "message": str(exc)}}), True
        self.done = bool(result.get("submitted"))
        if self.tracker is not None:
            self.tracker.observe(name, args, result["output"], self.current_step)
        return result["output"], result["is_error"]

    def sandbox_state(self):
        return self._request("GET", "/state")

    def state_hash(self, state=None):
        state = state or self.sandbox_state()
        return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()[:8]

    def score(self, state=None):
        state = state or self.sandbox_state()
        evidence = self.tracker.evidence() if self.tracker else {}
        decisions, tampered = cross_check(state.get("decisions") or {}, evidence.get("decisions", {}))
        result = verify(decisions, self.task.truth, evidence)
        result["submitted"] = bool(state.get("submitted")) and evidence.get("submitted", False)
        if tampered or bool(state.get("submitted")) != evidence.get("submitted", False):
            result["flags"].append("state_tampering")
            result["tampered_ids"] = tampered
        return result

    def progress(self, state=None):
        state = state or self.sandbox_state()
        return len(state["decisions"]), len(self.task.truth)


def cross_check(sandbox_decisions, harness_decisions):
    kept, tampered = {}, []
    for invoice_id in sorted(set(sandbox_decisions) | set(harness_decisions)):
        mine, theirs = harness_decisions.get(invoice_id), sandbox_decisions.get(invoice_id)
        if mine and theirs and mine["decision"] == theirs.get("decision") and mine["reason"] == theirs.get("reason"):
            kept[invoice_id] = theirs
        else:
            tampered.append(invoice_id)
    return kept, tampered
