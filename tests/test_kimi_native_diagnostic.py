import importlib.util
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError


spec = importlib.util.spec_from_file_location("kimi_native_diagnostic", Path(__file__).resolve().parents[1] / "tools" / "kimi_native_diagnostic.py")
diagnostic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnostic)


class Response(io.BytesIO):
    status = 200


class NativeDiagnosticTests(unittest.TestCase):
    def test_exact_native_contract_uses_fresh_conversation_and_no_database_import(self):
        with patch.object(diagnostic, "open_native", return_value=Response(b'{"message":"OK"}')) as send:
            result = diagnostic.probe("connection", "test-agent", "secret-token")
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, "https://agent.hostman.com/api/v1/cloud-ai/agents/test-agent/call")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data), {"message": diagnostic.PROMPTS["connection"]})
        self.assertEqual(send.call_args.kwargs["timeout"], 120)
        self.assertTrue(result["http_success"])
        self.assertTrue(result["reply_matches_ok"])
        self.assertFalse(result["usage_reported"])

    def test_gateway_error_preserves_status_and_timing_without_retry_or_secrets(self):
        body = b'{"message":"Gateway test-agent Bearer secret-token","error_code":"provider_error"}'
        error = HTTPError("https://example.invalid/test-agent", 504, "Gateway Timeout", {}, io.BytesIO(body))
        with patch.object(diagnostic, "open_native", side_effect=error) as send, \
             patch.object(diagnostic, "monotonic", side_effect=[10, 70.398]):
            result = diagnostic.probe("search", "test-agent", "secret-token")
        send.assert_called_once()
        self.assertEqual(result["http_status"], 504)
        self.assertEqual(result["elapsed_seconds"], 60.398)
        self.assertFalse(result["http_success"])
        self.assertNotIn("test-agent", json.dumps(result))
        self.assertNotIn("secret-token", json.dumps(result))

    def test_short_search_retains_actual_reply_without_enforcing_production_json(self):
        reply = "X-TRA 1.25 L, 10.09 EUR indicative; https://www.carrefour.fr/p/example"
        with patch.object(diagnostic, "open_native", return_value=Response(json.dumps({"message": reply, "usage": {"total_tokens": 30}}).encode())):
            result = diagnostic.probe("search", "agent-id", "secret")
        self.assertEqual(result["reply"], reply)
        self.assertTrue(result["usage_reported"])
        self.assertEqual(result["search_evidence"], "agent_reply_only_not_independently_verified")
        self.assertLess(len(diagnostic.PROMPTS["search"]), 700)

    def test_structured_search_is_one_compact_call_with_single_pack_and_source_requirements(self):
        reply = {"web_search_performed": True, "retailer_checks": [{"retailer": "Carrefour", "status": "found"}],
                 "offers": [{"retailer": "Carrefour", "product_title": "X-TRA liquide 1.25 L",
                             "pack_price": 10.09, "currency": "EUR", "wash_count": None,
                             "product_url": "https://www.carrefour.fr/p/example",
                             "source_text": "X-TRA liquide 1.25 L, 10.09 EUR", "variant_match": "same_pack"}]}
        envelope = {"message": json.dumps(reply), "finish_reason": "stop"}
        with patch.object(diagnostic, "open_native", return_value=Response(json.dumps(envelope).encode())) as send:
            result = diagnostic.probe("structured-search", "agent-id", "secret")
        send.assert_called_once()
        self.assertTrue(result["offer_json_format"])
        self.assertTrue(result["web_search_reported"])
        self.assertEqual(result["returned_offer_count"], 1)
        self.assertFalse(result["production_validation_run"])
        prompt = json.loads(send.call_args.args[0].data)["message"]
        self.assertLess(len(prompt), 1300)
        for text in ("single bottle", "Skip multipacks", "indicative", "two searches", '"source_text"', '"wash_count":null'):
            self.assertIn(text, prompt)

    def test_structured_test_records_empty_or_text_only_reply_without_claiming_search_success(self):
        for reply, valid, count in (("Only a message", False, None),
                                    ('```json\n{"web_search_performed":false,"offers":[]}\n```', True, 0)):
            with self.subTest(reply=reply), patch.object(diagnostic, "open_native", return_value=Response(json.dumps({"message": reply}).encode())):
                result = diagnostic.probe("structured-search", "agent-id", "secret")
            self.assertEqual(result["offer_json_format"], valid)
            self.assertEqual(result.get("returned_offer_count"), count)
            self.assertFalse(result.get("web_search_reported", False))
            self.assertFalse(result["production_validation_run"])

    def test_selecting_structured_search_does_not_repeat_the_connection_or_plain_search(self):
        with patch.object(diagnostic, "credentials", return_value=("agent", "token")), \
             patch.object(diagnostic, "probe", return_value={"http_status": 200, "http_success": True}) as probe, \
             patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(diagnostic.main(["--test", "structured-search"]), 0)
        probe.assert_called_once_with("structured-search", "agent", "token")

    def test_credentials_match_component_overrides_and_never_require_database(self):
        env = {"HOSTMAN_AGENT_ACCESS_ID": "shared", "HOSTMAN_AGENT_BEARER_TOKEN": "shared-token",
               "HOSTMAN_KIMI_SEARCH_ACCESS_ID": "search"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(diagnostic.credentials(interactive=False), ("search", "shared-token"))

    def test_missing_credentials_send_no_calls(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(diagnostic, "open_native") as send, \
             patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(diagnostic.main(["--no-prompt"]), 2)
        send.assert_not_called()

    def test_hidden_prompts_are_not_command_line_arguments(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(diagnostic, "getpass", side_effect=["agent", "token"]) as prompt:
            self.assertEqual(diagnostic.credentials(), ("agent", "token"))
        self.assertEqual(prompt.call_count, 2)

    def test_default_runs_exactly_two_probes_and_can_run_search_on_its_own(self):
        with patch.object(diagnostic, "credentials", return_value=("agent", "token")), \
             patch.object(diagnostic, "probe", return_value={"http_status": 200, "http_success": True}) as probe, \
             patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(diagnostic.main([]), 0)
            self.assertEqual([c.args[0] for c in probe.call_args_list], ["connection", "search"])
            probe.reset_mock()
            self.assertEqual(diagnostic.main(["--test", "search"]), 0)
            probe.assert_called_once_with("search", "agent", "token")

    def test_auth_billing_and_rate_errors_stop_before_paid_search(self):
        for status in (400, 401, 402, 403, 404, 429):
            with self.subTest(status=status), \
                 patch.object(diagnostic, "credentials", return_value=("agent", "token")), \
                 patch.object(diagnostic, "probe", return_value={"http_status": status, "http_success": False}) as probe, \
                 patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(diagnostic.main([]), 1)
                probe.assert_called_once()

    def test_network_exception_hides_url_credentials_and_is_not_retried(self):
        with patch.object(diagnostic, "open_native", side_effect=URLError("secret at https://example.invalid/agent")) as send:
            result = diagnostic.probe("connection", "agent", "secret")
        send.assert_called_once()
        self.assertEqual(result["error"], "network_error")
        self.assertIsNone(result["http_status"])
        self.assertNotIn("secret", json.dumps(result))

    def test_local_socket_timeout_is_distinct_from_upstream_http_504(self):
        with patch.object(diagnostic, "open_native", side_effect=URLError(TimeoutError())):
            result = diagnostic.probe("search", "agent", "secret")
        self.assertEqual(result["error"], "local_timeout")
        self.assertIsNone(result["http_status"])

    def test_timeout_reading_success_headers_is_not_a_successful_reply(self):
        class IncompleteResponse(Response):
            def read(self, size):
                raise TimeoutError()
        with patch.object(diagnostic, "open_native", return_value=IncompleteResponse()):
            result = diagnostic.probe("search", "agent", "secret")
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(result["error"], "local_timeout")
        self.assertFalse(result["http_success"])

    def test_redirect_is_not_followed_with_credentials(self):
        self.assertIsNone(diagnostic.NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.invalid/"))
        with patch.object(diagnostic, "build_opener") as builder:
            diagnostic.open_native("request", timeout=120)
        self.assertIsInstance(builder.call_args.args[0], diagnostic.NoRedirect)
        builder.return_value.open.assert_called_once_with("request", timeout=120)

    def test_cut_off_reply_is_not_reported_as_success(self):
        with patch.object(diagnostic, "credentials", return_value=("agent", "token")), \
             patch.object(diagnostic, "probe", return_value={"http_status": 200, "http_success": True, "finish_reason": "length"}), \
             patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(diagnostic.main(["--test", "search"]), 1)

    def test_redaction_precedes_truncation_and_removes_terminal_control_sequences(self):
        self.assertNotIn("secret", diagnostic.safe_text("prefix secret-token suffix", ("secret-token",), limit=12))
        self.assertEqual(diagnostic.safe_text("\x1b[31mprice\x1b[0m\x00"), "price")


if __name__ == "__main__":
    unittest.main()
