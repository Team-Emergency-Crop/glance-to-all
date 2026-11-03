import unittest

import httpx

from glance_core.main import describe_failure
from glance_core.rag.schemas import RagAdapterError


class DescribeFailureTest(unittest.TestCase):
    def test_status_error_chain_shows_classes_and_status_only(self):
        request = httpx.Request("POST", "https://api.example/v1?key=secret-key", headers={"Authorization": "Bearer secret-key"})
        cause = httpx.HTTPStatusError("secret-key detail", request=request, response=httpx.Response(401, request=request))
        error = RagAdapterError("secret-key message")
        error.__cause__ = cause
        text = describe_failure(error)
        self.assertEqual(text, "RagAdapterError <- HTTPStatusError status=401")
        self.assertNotIn("secret", text)

    def test_plain_error_has_class_only(self):
        self.assertEqual(describe_failure(RagAdapterError("secret")), "RagAdapterError")

    def test_non_http_cause_chain_has_no_status(self):
        error = RagAdapterError("x")
        error.__cause__ = httpx.ConnectError("secret")
        self.assertEqual(describe_failure(error), "RagAdapterError <- ConnectError")
