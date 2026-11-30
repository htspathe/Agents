"""Tests for user-added OpenAI-compatible engines and local secret storage."""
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


class CustomEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root_patch = mock.patch.object(engine_manager, "ROOT", Path(self.temp.name))
        self.root_patch.start()
        self.env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        engine_manager._sync_custom_providers()
        engine_manager.invalidate_status_cache()

    def tearDown(self):
        self.env_patch.stop()
        self.root_patch.stop()
        engine_manager._sync_custom_providers()
        engine_manager.invalidate_status_cache()
        self.temp.cleanup()

    def add_test_engine(self, **overrides):
        data = {
            "name": "Test Provider",
            "base_url": "https://api.example.test/v1",
            "model": "test-chat",
            "api_key": "sk-test-secret-value",
            "free_models": ["test-chat"],
        }
        data.update(overrides)
        return engine_manager.add_custom_engine(data)

    def test_api_key_is_written_to_env_local_not_metadata(self):
        saved = self.add_test_engine()
        env_name = "PRODUCTION_OS_ENGINE_CUSTOM_TEST_PROVIDER_API_KEY"
        env_text = (Path(self.temp.name) / ".env.local").read_text(encoding="utf-8")
        metadata_text = (Path(self.temp.name) / engine_manager.CUSTOM_ENGINES_FILE).read_text(encoding="utf-8")

        self.assertEqual(saved["id"], "custom_test_provider")
        self.assertNotIn("api_key", saved)
        self.assertIn(env_name + "=sk-test-secret-value", env_text)
        self.assertNotIn("sk-test-secret-value", metadata_text)
        self.assertEqual(os.environ[env_name], "sk-test-secret-value")
        self.assertIn(saved["id"], engine_manager.PROVIDERS)
        self.assertIn(saved["id"], smart_router.PROVIDERS)

    def test_custom_engine_can_be_selected_as_primary_and_in_zone_routes(self):
        saved = self.add_test_engine()
        settings = engine_manager.save_settings({
            "primary": saved["id"],
            "fallbacks": ["codex", "freellmapi"],
            "zone_priorities": {"clipping": [saved["id"], "codex", "freellmapi"]},
            "task_priorities": {},
            "selection_mode": "auto",
            "performance_learning": False,
        })
        self.assertEqual(settings["primary"], saved["id"])
        self.assertIn(saved["id"], settings["zone_priorities"]["clipping"])
        self.assertEqual(engine_manager.provider_order(settings, {"workflow": "clipping", "active_agent": "clipping"})[0], saved["id"])

    def test_status_discovers_model_and_applies_zero_budget_allowlist(self):
        saved = self.add_test_engine()
        payload = {"data": [{"id": "test-chat"}, {"id": "paid-model"}]}
        with mock.patch.object(engine_manager.urllib.request, "urlopen", return_value=FakeResponse(payload)):
            status = engine_manager._custom_engine_info(saved["id"], saved, engine_manager.get_settings())
        self.assertTrue(status["ready"])
        self.assertEqual(status["model"], "test-chat")
        self.assertEqual(status["models"], ["test-chat", "paid-model"])
        self.assertNotIn("sk-test-secret-value", json.dumps(status))

    def test_unlisted_model_is_blocked_when_paid_calls_are_disabled(self):
        saved = self.add_test_engine(free_models=[])
        payload = {"data": [{"id": "test-chat"}]}
        with mock.patch.object(engine_manager.urllib.request, "urlopen", return_value=FakeResponse(payload)):
            status = engine_manager._custom_engine_info(saved["id"], saved, engine_manager.get_settings())
        self.assertFalse(status["ready"])
        self.assertIn("budget zéro", status["note"])

    def test_generation_uses_custom_key_and_openai_compatible_endpoint(self):
        saved = self.add_test_engine()
        models = FakeResponse({"data": [{"id": "test-chat"}]})
        completion = FakeResponse({"choices": [{"message": {"content": "Réponse du moteur personnalisé"}}]})
        with mock.patch.object(
            engine_manager.urllib.request, "urlopen", side_effect=[models, completion]
        ) as urlopen:
            answer = engine_manager._generate_custom_engine(saved["id"], "Dis bonjour")

        self.assertEqual(answer, "Réponse du moteur personnalisé")
        model_request = urlopen.call_args_list[0].args[0]
        chat_request = urlopen.call_args_list[1].args[0]
        self.assertTrue(model_request.full_url.endswith("/v1/models"))
        self.assertTrue(chat_request.full_url.endswith("/v1/chat/completions"))
        self.assertEqual(chat_request.get_header("Authorization"), "Bearer sk-test-secret-value")
        self.assertIn(b'"model": "test-chat"', chat_request.data)

    def test_http_remote_endpoint_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "HTTP non chiffré"):
            self.add_test_engine(base_url="http://api.example.test/v1")

    def test_delete_removes_provider_and_secret_from_env_local(self):
        saved = self.add_test_engine()
        env_name = "PRODUCTION_OS_ENGINE_CUSTOM_TEST_PROVIDER_API_KEY"
        engine_manager.delete_custom_engine(saved["id"])
        env_text = (Path(self.temp.name) / ".env.local").read_text(encoding="utf-8")
        self.assertNotIn(saved["id"], engine_manager.PROVIDERS)
        self.assertNotIn(saved["id"], smart_router.PROVIDERS)
        self.assertNotIn(env_name, env_text)
        self.assertNotIn(env_name, os.environ)
        saved_settings = engine_manager.get_settings()
        self.assertNotEqual(saved_settings["primary"], saved["id"])


if __name__ == "__main__":
    unittest.main()
