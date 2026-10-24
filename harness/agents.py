"""OpenAI-compatible chat client, tool-call parser, and baseline plans."""
import json
import re
from dataclasses import dataclass, field

_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)
MAX_ARGUMENT_CHARS = 4000


def _reject_constant(name):
    raise ValueError(f"{name} is not allowed; use a normal number")


def _finite_float(text):
    value = float(text)
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"{text} is too large; use a normal number")
    return value


def _loads(text):
    return json.loads(text, parse_constant=_reject_constant, parse_float=_finite_float)


def strip_fences(text):
    match = _FENCE.search(text)
    return match.group(1).strip() if match else text.strip()


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: object

    def clean_name(self):
        name = (self.name or "").strip()
        return name[len("functions.") :] if name.startswith("functions.") else name

    def parse(self):
        raw = self.arguments
        if isinstance(raw, dict):
            try:
                size = len(json.dumps(raw, allow_nan=False))
            except (ValueError, TypeError, RecursionError):
                return None, "arguments contain values that are not plain JSON"
            if size > MAX_ARGUMENT_CHARS:
                return None, f"arguments are too large ({size} characters; at most {MAX_ARGUMENT_CHARS})"
            return raw, None
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return {}, None
        if not isinstance(raw, str):
            return None, "arguments must be a JSON object"
        if len(raw) > MAX_ARGUMENT_CHARS:
            return None, f"arguments are too large ({len(raw)} characters; at most {MAX_ARGUMENT_CHARS})"
        try:
            value = _loads(strip_fences(raw))
            if isinstance(value, str):
                value = _loads(value)
        except json.JSONDecodeError as exc:
            return None, f"arguments are not valid JSON ({exc.msg} at position {exc.pos})"
        except (ValueError, RecursionError, OverflowError) as exc:
            return None, f"arguments are not valid JSON ({str(exc)[:120]})"
        if not isinstance(value, dict):
            return None, "arguments must be a JSON object"
        return value, None

    def history_arguments(self):
        args, error = self.parse()
        return json.dumps(args) if error is None else "{}"


@dataclass
class Reply:
    text: str | None
    tool_calls: list = field(default_factory=list)
    raw: str = ""
    tokens: int = 0
    recovered: bool = False


def _calls_from_value(value):
    if isinstance(value, dict) and isinstance(value.get("tool_calls"), list):
        value = value["tool_calls"]
    objects = value if isinstance(value, list) else [value]
    calls = []
    for index, obj in enumerate(objects):
        if not isinstance(obj, dict):
            return []
        if isinstance(obj.get("function"), dict):
            obj = obj["function"]
        name = obj.get("name") or obj.get("tool") or obj.get("tool_name")
        if not isinstance(name, str) or not name.strip():
            return []
        args = obj.get("arguments", obj.get("args", obj.get("parameters", {})))
        if not isinstance(args, (dict, str)):
            args = json.dumps(args)
        calls.append(ToolCall(f"text-call-{index}", name, args))
    return calls


def recover_text_tool_calls(text):
    if not text or "{" not in text:
        return []
    candidates = [m.group(1) for m in _FENCE.finditer(text)] + [text]
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if 0 <= start < end:
            candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            value = _loads(candidate.strip())
        except (ValueError, RecursionError, OverflowError):
            continue
        calls = _calls_from_value(value)
        if calls:
            return calls
    return []


class OpenAIClient:
    DEFAULT_BASE = "https://api.openai.com/v1"

    def __init__(self, model, api_key, base_url=None, max_tokens=None):
        self.url = (base_url or self.DEFAULT_BASE).rstrip("/") + "/chat/completions"
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.model = model
        self.max_tokens = max_tokens

    def start(self, task):
        pass

    def complete(self, messages, tools, timeout):
        from .web import request_json

        payload = {"model": self.model, "messages": messages}
        if tools:
            payload["tools"] = tools
        if self.max_tokens:
            payload["max_tokens"] = self.max_tokens
        response, raw = request_json("POST", self.url, payload, self.headers, timeout=timeout)
        return parse_completion(response, raw)


def parse_completion(response, raw=""):
    response = response if isinstance(response, dict) else {}
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
    tokens = usage.get("total_tokens") if isinstance(usage.get("total_tokens"), int) else 0
    raw = raw or json.dumps(response)
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return Reply(text=None, raw=raw, tokens=tokens)
    message = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
    calls = []
    raw_calls = message.get("tool_calls") if isinstance(message.get("tool_calls"), list) else []
    for index, call in enumerate(raw_calls):
        call = call if isinstance(call, dict) else {}
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = function.get("name") if isinstance(function.get("name"), str) else ""
        arguments = function.get("arguments")
        calls.append(
            ToolCall(
                id=call.get("id") if isinstance(call.get("id"), str) and call.get("id") else f"call_{index}",
                name=name,
                arguments="" if arguments is None else arguments,
            )
        )
    content = message.get("content") if isinstance(message.get("content"), str) else None
    return Reply(text=content, tool_calls=calls, raw=raw, tokens=tokens)


def oracle_plan():
    from .oracle import plan

    return plan()


def noop_plan():
    yield [("submit_batch", {"confirm": True})]


class OfflineSolverClient:
    """Offline smoke-test client (MODEL=mock/solver) driving the reference plan in 10-call turns."""

    def __init__(self):
        self.start(None)

    def start(self, task):
        self.turn = 0
        self.plan = oracle_plan()
        self.pending = None
        self.sent = 0
        self.results = []

    @staticmethod
    def _last_results(messages):
        results = []
        for m in reversed(messages):
            if m["role"] == "assistant":
                break
            if m["role"] == "tool":
                text = m["content"].split("\n[", 1)[0]
                try:
                    results.append(json.loads(text))
                except json.JSONDecodeError:
                    results.append({"ok": False, "raw": text})
        return list(reversed(results))

    def complete(self, messages, tools, timeout):
        self.turn += 1
        if self.pending is None:
            self.pending = next(self.plan)
        else:
            self.results += self._last_results(messages)
            if self.sent >= len(self.pending):
                try:
                    self.pending = self.plan.send(self.results)
                except StopIteration:
                    self.pending = []
                self.sent = 0
                self.results = []
        chunk = self.pending[self.sent : self.sent + 10]
        self.sent += len(chunk)
        calls = [ToolCall(f"mock-{self.turn}-{i}", n, json.dumps(a)) for i, (n, a) in enumerate(chunk)]
        raw = json.dumps({"mock": "solver", "turn": self.turn})
        return Reply(None if calls else "Done.", calls, raw)


def make_client(model, api_key, base_url, max_tokens=None):
    if model == "mock/solver":
        return OfflineSolverClient()
    if not api_key:
        raise ValueError("API_KEY is not set")
    return OpenAIClient(model, api_key, base_url, max_tokens)
