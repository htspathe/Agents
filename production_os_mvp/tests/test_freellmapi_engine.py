"""FreeLLMAPI text-provider tests; all HTTP calls are mocked."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine_manager
import smart_router


class FakeResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=-1):
        return self.payload[:limit]


class FreeLLMAPIEngineTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {
            "FREELLMAPI_URL": "http://127.0.0.1:3001",
            "FREELLMAPI_API_KEY": "test-key-not-real",
            "FREELLMAPI_FREE_TEXT_MODELS": "qwen3-free,deepseek-free",
        }, clear=False)
        self.env.start()
        engine_manager.invalidate_status_cache()

    def tearDown(self):
        self.env.stop()
        engine_manager.invalidate_status_cache()

    def test_provider_is_registered_for_routing(self):
        self.assertIn("freellmapi", engine_manager.PROVIDERS)
        self.assertIn("freellmapi", smart_router.PROVIDERS)
        order = smart_router.provider_order(
            {"selection_mode": "manual", "primary": "codex",
             "fallbacks": ["freellmapi"], "auto_fallback": True},
            "clipping", "clipping",
        )
        self.assertEqual(order, ["codex", "freellmapi"])

    def test_status_discovers_models_but_requires_explicit_free_allowlist(self):
        payload = {"data": [{"id": "qwen3-free"}, {"id": "gpt-metered"}]}
        with mock.patch.object(engine_manager.urllib.request, "urlopen", return_value=FakeResponse(payload)):
            status = engine_manager._freellmapi_info("", {
                "freellmapi_model": "", "allow_paid_calls": False,
            })
        self.assertTrue(status["ready"])
        self.assertEqual(status["model"], "qwen3-free")
        self.assertEqual(status["models"], ["qwen3-free", "gpt-metered"])
        self.assertNotIn("test-key-not-real", json.dumps(status))

    def test_missing_api_key_keeps_provider_not_ready(self):
        payload = {"data": [{"id": "qwen3-free"}]}
        with mock.patch.dict(os.environ, {"FREELLMAPI_API_KEY": ""}, clear=False), \
             mock.patch.object(engine_manager.urllib.request, "urlopen", return_value=FakeResponse(payload)):
            status = engine_manager._freellmapi_info("qwen3-free", {
                "freellmapi_model": "qwen3-free", "allow_paid_calls": False,
            })
        self.assertFalse(status["ready"])
        self.assertIn("FREELLMAPI_API_KEY manquante", status["note"])

    def test_paid_or_unlisted_model_is_blocked_in_zero_budget_mode(self):
        payload = {"data": [{"id": "gpt-metered"}]}
        with mock.patch.object(engine_manager.urllib.request, "urlopen", return_value=FakeResponse(payload)):
            status = engine_manager._freellmapi_info("gpt-metered", {
                "freellmapi_model": "gpt-metered", "allow_paid_calls": False,
            })
        self.assertFalse(status["ready"])
        self.assertIn("budget zéro", status["note"])

    def test_remote_endpoint_is_rejected(self):
        with mock.patch.dict(os.environ, {"FREELLMAPI_URL": "https://example.com"}, clear=False):
            status = engine_manager._freellmapi_info("", {
                "freellmapi_model": "", "allow_paid_calls": False,
            })
        self.assertFalse(status["ready"])
        self.assertIn("service HTTP local", status["note"])

    def test_chat_completion_uses_selected_model_and_bearer_key(self):
        models = FakeResponse({"data": [{"id": "qwen3-free"}]})
        completion = FakeResponse({
            "choices": [{"message": {"content": "Réponse FreeLLMAPI"}}]
        })
        settings = {"freellmapi_model": "qwen3-free", "allow_paid_calls": False}
        with mock.patch.object(engine_manager, "get_settings", return_value=settings), \
             mock.patch.object(engine_manager.urllib.request, "urlopen", side_effect=[models, completion]) as urlopen:
            answer = engine_manager._generate_freellmapi("Dis bonjour")
        self.assertEqual(answer, "Réponse FreeLLMAPI")
        request = urlopen.call_args_list[1].args[0]
        self.assertTrue(request.full_url.endswith("/v1/chat/completions"))
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key-not-real")
        self.assertIn(b'"model": "qwen3-free"', request.data)

    def test_settings_persist_model_without_persisting_api_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(engine_manager, "ROOT", Path(tmp)):
                settings = engine_manager.save_settings({
                    "primary": "freellmapi", "fallbacks": ["codex"],
                    "freellmapi_model": "qwen3-free",
                })
                saved = json.loads((Path(tmp) / engine_manager.SETTINGS_FILE).read_text(encoding="utf-8"))
        self.assertEqual(settings["primary"], "freellmapi")
        self.assertEqual(saved["freellmapi_model"], "qwen3-free")
        self.assertNotIn("test-key-not-real", json.dumps(saved))
        self.assertNotIn("FREELLMAPI_API_KEY", json.dumps(saved))


if __name__ == "__main__":
    unittest.main()
