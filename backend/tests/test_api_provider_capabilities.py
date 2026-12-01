"""AD contracts and the current inference wire boundary."""

import ast
from dataclasses import FrozenInstanceError, replace
from datetime import date
from pathlib import Path
import unittest

from fastapi import HTTPException

from backend.api_provider_capabilities import ProviderInferenceCapability, provider_inference_capability
from backend.provider_settings import api_config_fields
from backend.usage_ledger_capture import RouteProfile


_ROOT = Path(__file__).resolve().parents[2]
_BASE = "https://provider.invalid/tenant/v1"


def _contract(**overrides):
    fields = {
        "provider_id": "synthetic-fixture",
        "base_endpoint": _BASE,
        "protocol": "chat",
        "endpoint_path": "/chat/completions",
        "method": "POST",
        "revision": "fixture-v1",
        "evidence_source": "provider_documentation",
        "evidence_reference": "synthetic offline contract section 1",
        "checked_at": date(2026, 12, 2),
        "header_name": "Idempotency-Key",
        "key_format": "ASCII letters, digits, and hyphens",
        "key_min_length": 16,
        "key_max_length": 64,
        "scope": "account and exact inference endpoint",
        "retention_seconds": 3600,
        "same_request_replay": "Return the first response for the same payload.",
        "changed_body_behavior": "Reject a changed body.",
        "in_flight_behavior": "Report the original request as in progress.",
        "lost_response_retry": "Within retention, resend the same key and body.",
        "response_conflict_semantics": "HTTP 409 for key conflict.",
        "streaming_applicable": False,
    }
    return ProviderInferenceCapability(**(fields | overrides))


class InferenceCapabilityTests(unittest.TestCase):
    def test_exact_trusted_endpoint_protocol_and_stream_mode(self):
        contract = _contract(base_endpoint="https://PROVIDER.invalid:443/tenant/v1///")
        self.assertEqual(contract.base_endpoint, _BASE)
        self.assertEqual(contract.idempotency_status, "verified")
        verified = provider_inference_capability(_BASE, "chat", streaming=False, trusted_contracts=(contract,))
        self.assertEqual((verified.idempotency, verified.safe_retry_uncertain), ("verified", False))
        for base, protocol, streaming in (
            (_BASE, "responses", False),
            (_BASE, "chat", True),
            ("https://provider.invalid/tenant/V1", "chat", False),
            ("https://provider.invalid/other/v1", "chat", False),
            ("https://provider.invalid:8443/tenant/v1", "chat", False),
            ("https://sub.provider.invalid/tenant/v1", "chat", False),
            (_BASE + "/chat/completions", "chat", False),
        ):
            with self.subTest(base=base, protocol=protocol, streaming=streaming):
                result = provider_inference_capability(base, protocol, streaming=streaming, trusted_contracts=(contract,))
                self.assertEqual((result.idempotency, result.safe_retry_uncertain), ("unverified", False))
        responses = replace(contract, protocol="responses", endpoint_path="/responses", streaming_applicable=True)
        self.assertEqual(provider_inference_capability(_BASE, "responses", streaming=True,
                                                       trusted_contracts=(contract, responses)).idempotency, "verified")

    def test_ambiguous_trusted_contracts_are_unverified(self):
        first = _contract()
        second = replace(first, revision="fixture-v2")
        self.assertEqual(provider_inference_capability(_BASE, "chat", streaming=False,
                                                       trusted_contracts=(first, second)).idempotency, "unverified")

    def test_contract_and_projection_are_immutable(self):
        contract = _contract()
        with self.assertRaises(FrozenInstanceError):
            contract.retention_seconds = 0
        projection = provider_inference_capability(_BASE, "chat", streaming=False)
        with self.assertRaises(FrozenInstanceError):
            projection.idempotency = "verified"

    def test_incomplete_or_ambiguous_contracts_cannot_be_verified(self):
        for field, value in (
            ("base_endpoint", ""), ("base_endpoint", "https://*.provider.invalid/v1"),
            ("base_endpoint", "https://provider.invalid/*"), ("base_endpoint", "https://[v1.ab]/v1"),
            ("base_endpoint", "https://user:fixture@provider.invalid/v1"),
            ("base_endpoint", _BASE + "?fixture=private"), ("base_endpoint", _BASE + "/../v1"),
            ("base_endpoint", _BASE + "/%2F"), ("protocol", "compatible"),
            ("endpoint_path", ""), ("endpoint_path", "/*"), ("endpoint_path", "/responses"),
            ("method", "GET"), ("evidence_source", ""), ("evidence_source", "tracing_header"),
            ("evidence_reference", ""), ("checked_at", None), ("revision", ""),
            ("header_name", ""), ("header_name", "X-Client-Request-Id"), ("header_name", "x-request-id"),
            ("key_format", ""), ("key_max_length", 0), ("key_min_length", True), ("scope", "unknown"),
            ("retention_seconds", 0), ("retention_seconds", -1), ("retention_seconds", True),
            ("same_request_replay", ""), ("lost_response_retry", ""), ("in_flight_behavior", ""),
            ("response_conflict_semantics", ""), ("changed_body_behavior", ""),
            ("streaming_applicable", None),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                _contract(**{field: value})

    def test_model_host_and_usage_dialect_leave_current_routes_unverified(self):
        route = {"url": "https://api.openai.com/v1", "key": "fixture-private-material", "model": "gpt-fixture"}
        for protocol, dialect in (("chat", "openai_chat"), ("responses", "openai_responses")):
            profile = RouteProfile(route["url"], route["model"], protocol, "openai-like", dialect, "fixture-v1")
            for streaming in (False, True):
                with self.subTest(dialect=dialect, streaming=streaming):
                    status = provider_inference_capability(profile.endpoint, protocol, streaming=streaming)
                    self.assertEqual((status.idempotency, status.safe_retry_uncertain), ("unverified", False))
                    self.assertEqual(status, provider_inference_capability(profile.endpoint, protocol,
                                                                          streaming=streaming, trusted_contracts=(profile,)))
                    self.assertNotIn(route["key"], repr(status))
                    self.assertNotIn(route["url"], repr(status))

    def test_settings_accept_route_fields_only(self):
        route = {"url": _BASE, "key": "fixture-material", "model": "gpt-fixture"}
        self.assertEqual(api_config_fields(route), (_BASE, "gpt-fixture", "fixture-material"))
        for extra in ("idempotency_enabled", "idempotency_ttl", "dedupe_scope"):
            with self.subTest(extra=extra), self.assertRaises(HTTPException):
                api_config_fields({**route, extra: True})


class InferenceSourceAuditTests(unittest.TestCase):
    def test_five_application_sends_only_supply_auth_and_content_type(self):
        for file, names in (
            ("examples/api_loop.py", ("stream_chat", "complete_chat", "stream_responses", "complete_responses")),
            ("backend/api_mcp_model.py", ("round_trip",)),
        ):
            tree = ast.parse((_ROOT / file).read_text(encoding="utf-8"))
            functions = {node.name: node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)}
            for name in names:
                with self.subTest(file=file, function=name):
                    calls = [node for node in ast.walk(functions[name])
                             if isinstance(node, ast.Call) and ast.unparse(node.func) == "attempt.post"]
                    self.assertEqual(len(calls), 1)
                    kwargs = {keyword.arg: keyword.value for keyword in calls[0].keywords}
                    self.assertEqual(set(kwargs), {"headers", "json"})
                    headers = kwargs["headers"]
                    self.assertIsInstance(headers, ast.Dict)
                    self.assertEqual([ast.literal_eval(key).lower() for key in headers.keys],
                                     ["authorization", "content-type"])

    def test_ab_forwarders_pass_current_arguments_without_injecting_headers(self):
        tree = ast.parse((_ROOT / "backend/api_provider_dispatch_attempts.py").read_text(encoding="utf-8"))
        classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
        for name in ("_NoAttempt", "_Attempt"):
            with self.subTest(forwarder=name):
                post = next(node for node in classes[name].body
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "post")
                calls = [node for node in ast.walk(post)
                         if isinstance(node, ast.Call) and ast.unparse(node.func) == "client.stream"]
                self.assertEqual(len(calls), 1)
                self.assertEqual(ast.unparse(calls[0]), "client.stream('POST', url, **kwargs)")
