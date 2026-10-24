"""Minimal JSON-over-HTTP client built on urllib."""
import json
import socket
import urllib.error
import urllib.request

USER_AGENT = "TeamRocket-rl-env/1.0"


class APIError(Exception):
    def __init__(self, message, status=None, body=""):
        super().__init__(message)
        self.status = status
        self.body = body


class APIConnectionError(APIError):
    pass


class APITimeoutError(APIError):
    pass


class RateLimitError(APIError):
    pass


class InternalServerError(APIError):
    pass


class APIResponseError(APIError):
    pass


_STATUS_ERRORS = {429: RateLimitError}
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_DEFAULT = urllib.request.build_opener()


def request_json(method, url, payload=None, headers=None, timeout=60, direct=False):
    data = None if payload is None else json.dumps(payload).encode()
    head = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        head["Content-Type"] = "application/json"
    head.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=head)
    opener = _DIRECT if direct else _DEFAULT
    try:
        with opener.open(req, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        cls = _STATUS_ERRORS.get(exc.code) or (InternalServerError if exc.code >= 500 else APIError)
        raise cls(f"HTTP {exc.code} from {url}: {body[:300]}", exc.code, body) from None
    except (socket.timeout, TimeoutError) as exc:
        raise APITimeoutError(f"no answer from {url} within {timeout:.0f}s") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise APITimeoutError(f"no answer from {url} within {timeout:.0f}s") from exc
        raise APIConnectionError(f"cannot reach {url}: {exc.reason}") from exc
    except (ConnectionError, OSError) as exc:
        raise APIConnectionError(f"cannot reach {url}: {exc}") from exc
    try:
        return json.loads(body), body
    except (ValueError, RecursionError) as exc:
        raise APIResponseError(f"reply from {url} is not JSON: {body[:200]}", 200, body) from exc
