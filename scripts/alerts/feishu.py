"""One direct delivery to a Feishu V2 custom bot. Never log request or response data."""

import base64
from contextlib import closing
import hmac
import http.client
import json
import re
import time

_HOST = "open.feishu.cn"
_ORIGIN = f"https://{_HOST}"
_WEBHOOK = re.compile(re.escape(_ORIGIN) + r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]{1,128}")
_MAX_REQUEST = 20 * 1024
_MAX_RESPONSE = 16 * 1024


def validate(webhook: str, secret: str | None) -> None:
    """Accept only a single V2 hook path. None explicitly disables signing."""
    if not isinstance(webhook, str) or not _WEBHOOK.fullmatch(webhook):
        raise ValueError("feishu_webhook")
    if secret is not None and (
        not isinstance(secret, str) or not re.fullmatch(r"[!-~]{1,256}", secret)
    ):
        raise ValueError("feishu_secret")


def _payload(secret: str | None, message: str) -> bytes:
    if not isinstance(message, str) or len(message) > _MAX_REQUEST or not message.strip():
        raise ValueError("feishu_message")
    data = {"msg_type": "text", "content": {"text": message}}
    if secret is not None:
        # Feishu signs an empty string with timestamp + newline + secret as the key.
        timestamp = str(int(time.time()))
        key = f"{timestamp}\n{secret}".encode()
        data["timestamp"] = timestamp
        data["sign"] = base64.b64encode(hmac.digest(key, b"", "sha256")).decode("ascii")
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    if len(body) > _MAX_REQUEST:
        raise ValueError("feishu_message")
    return body


def _result(raw: bytes) -> str | None:
    if len(raw) > _MAX_RESPONSE:
        return "feishu_response"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return "feishu_response"
    if not isinstance(data, dict):
        return "feishu_response"
    # Older replies only carry StatusCode. A contradictory reply is never success.
    codes = [data[key] for key in ("code", "StatusCode") if key in data]
    if not codes or any(type(code) is not int for code in codes):
        return "feishu_response"
    if 11232 in codes:
        return "feishu_rate_limit"
    return "feishu_rejected" if any(codes) else None


def _post(path: str, body: bytes) -> str | None:
    # HTTPSConnection verifies TLS by default, ignores proxy variables and
    # never follows redirects. Send the credential only in the origin-form path.
    with closing(http.client.HTTPSConnection(_HOST, timeout=5)) as conn:
        conn.request("POST", path, body, {"Content-Type": "application/json"})
        with conn.getresponse() as response:
            if response.status == 429:
                return "feishu_rate_limit"
            if response.status != 200:
                return "feishu_http"
            return _result(response.read(_MAX_RESPONSE + 1))


def _deliver(webhook: str, secret: str | None, message: str) -> str | None:
    try:
        validate(webhook, secret)
    except ValueError:
        return "feishu_config"
    try:
        body = _payload(secret, message)
    except ValueError:
        return "feishu_message"
    try:
        return _post(webhook.removeprefix(_ORIGIN), body)
    except TimeoutError:
        return "feishu_timeout"
    except Exception:
        return "feishu_transport"


def send(webhook: str, secret: str | None, message: str) -> None:
    """Deliver once or raise RuntimeError containing only a stable error code."""
    # Raise outside the handler so no exception chain exposes sensitive data.
    error = _deliver(webhook, secret, message)
    if error:
        raise RuntimeError(error)
