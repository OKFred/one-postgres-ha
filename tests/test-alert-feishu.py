#!/usr/bin/env python3
"""Offline Feishu protocol checks. All bot credentials are generated in memory."""

import base64
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "alerts"))
import feishu


class FeishuTests(unittest.TestCase):
    def setUp(self):
        self.host = "open.feishu.cn"
        self.path = "/open-apis/bot/v2/hook/" + str(uuid.uuid4())
        self.hook = f"https://{self.host}{self.path}"
        self.secret = secrets.token_urlsafe()
        self.message = "集群告警\n节点离线"
        self.https = self.enterContext(patch("http.client.HTTPSConnection", autospec=True))
        self.conn = self.https.return_value
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"code":0}'

    def assert_failure(self, error):
        with self.assertRaises(RuntimeError) as caught:
            feishu.send(self.hook, self.secret, self.message)
        self.assertEqual(caught.exception.args, (error,))
        self.assertIsNone(caught.exception.__context__)

    def test_signed_post(self):
        with patch("time.time", return_value=1712345678.9):
            self.assertIsNone(feishu.send(self.hook, self.secret, self.message))
        self.https.assert_called_once_with(self.host, timeout=5)
        self.conn.request.assert_called_once()
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path, headers), ("POST", self.path, {"Content-Type": "application/json"}))
        mac = hmac.new(b"1712345678\n" + self.secret.encode(), digestmod=hashlib.sha256)
        self.assertEqual(json.loads(body), {
            "msg_type": "text", "content": {"text": self.message},
            "timestamp": "1712345678", "sign": base64.b64encode(mac.digest()).decode(),
        })
        self.conn.close.assert_called_once()

    def test_unsigned_current_and_legacy_success(self):
        for data in ({"code": 0}, {"StatusCode": 0}, {"code": 0, "StatusCode": 0}):
            self.response.read.return_value = json.dumps(data).encode()
            feishu.send(self.hook, None, self.message)
            body = self.conn.request.call_args.args[2]
            self.assertEqual(json.loads(body), {"msg_type": "text", "content": {"text": self.message}})

    def test_invalid_webhooks_do_not_connect(self):
        for hook in (
            None, "", self.hook.replace("https:", "http:"), self.hook.replace("/v2", ""),
            self.hook.replace(self.host, self.host + ".invalid"),
            self.hook.replace(self.host, "user@" + self.host),
            self.hook.replace(self.host, self.host + "@example.invalid"),
            self.hook.replace(self.host, self.host + ":443"),
            self.hook.rsplit("/", 1)[0] + "/", self.hook + "/..", self.hook + "%2F",
            self.hook + "?x", self.hook + "#x", self.hook + "\n", self.hook + "\\x",
        ):
            with self.assertRaisesRegex(ValueError, "^feishu_webhook$"):
                feishu.validate(hook, None)
            with self.assertRaisesRegex(RuntimeError, "^feishu_config$"):
                feishu.send(hook, None, self.message)
        self.https.assert_not_called()

    def test_invalid_secret_does_not_disable_signing(self):
        for secret in ("", " ", self.secret + "\r\n", self.secret + "\0", False):
            with self.assertRaisesRegex(ValueError, "^feishu_secret$"):
                feishu.validate(self.hook, secret)
            with self.assertRaisesRegex(RuntimeError, "^feishu_config$"):
                feishu.send(self.hook, secret, self.message)
        self.https.assert_not_called()

    def test_reject_empty_invalid_and_oversize_encoded_payloads(self):
        for self.message in ("", " ", "\ud800", "告" * 7000, "a" * (20 * 1024)):
            self.assert_failure("feishu_message")
        self.https.assert_not_called()

    def test_application_error_beats_http_success(self):
        for data in ({"code": 19021}, {"StatusCode": 1}, {"code": 1, "StatusCode": 0},
                     {"code": 0, "StatusCode": 1}):
            self.response.read.return_value = json.dumps({**data, "msg": self.hook}).encode()
            self.assert_failure("feishu_rejected")
        self.response.read.return_value = b'{"code":11232}'
        self.assert_failure("feishu_rate_limit")

    def test_missing_or_ambiguous_success(self):
        for data in (b"", b"[]", b"{}", b"\xff", b'{"code":"0"}', b'{"code":false}',
                     b'{"code":null}', b'{"code":0.0}', b'{"code":0,"StatusCode":null}'):
            self.response.read.return_value = data
            self.assert_failure("feishu_response")

    def test_response_read_is_bounded(self):
        self.response.read.return_value = b'{"code":0}' + b" " * 16384
        self.assert_failure("feishu_response")
        self.response.read.assert_called_once_with(16385)

    def test_http_failure_does_not_read_body_retry_or_follow_redirects(self):
        for self.response.status in (301, 302, 307, 308, 429, 500):
            self.assert_failure("feishu_rate_limit" if self.response.status == 429 else "feishu_http")
            self.https.assert_called_once()
            self.conn.request.assert_called_once()
            self.response.read.assert_not_called()
            self.conn.close.assert_called_once()
            self.https.reset_mock()

    def test_transport_errors_are_redacted_and_closed(self):
        self.conn.request.side_effect = TimeoutError(self.hook)
        self.assert_failure("feishu_timeout")
        self.conn.close.assert_called_once()
        self.conn.request.side_effect = None
        self.response.read.side_effect = OSError(self.hook + self.secret)
        self.assert_failure("feishu_transport")
        self.assertEqual(self.conn.close.call_count, 2)


if __name__ == "__main__":
    unittest.main()
