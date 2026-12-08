import base64
import json
import tempfile
from pathlib import Path
import os
import unittest
import urllib.error
from unittest.mock import patch

import gateway


class GatewayTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"NVIDIA_API_KEY": "dummy-nvidia",
                                      "OPENROUTER_API_KEY": "dummy-openrouter"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        opener = patch("gateway.urllib.request.build_opener")
        self.request = opener.start().return_value.open
        self.addCleanup(opener.stop)

    def reply(self, model):
        self.request.return_value.__enter__.return_value.read.return_value = json.dumps({
            "model": model,
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 2},
        }).encode("utf-8")

    def test_no_consent(self):
        with self.assertRaises(ValueError):
            gateway.call("test")
        self.request.assert_not_called()

    def test_blank_or_oversize_prompt(self):
        for prompt in (" ", "x" * 50_001):
            with self.subTest(length=len(prompt)), self.assertRaises(ValueError):
                gateway.call(prompt, True)
        self.request.assert_not_called()

    def test_no_key(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, "NVIDIA_API_KEY"):
            gateway.call("test", True)
        self.request.assert_not_called()

    def test_nvidia_request(self):
        self.reply(gateway.NVIDIA_MODEL)
        result = gateway.call("test", True)
        self.assertEqual(result["content"], "ok")
        self.assertEqual(result["usage"], {"prompt_tokens": 2})
        self.request.assert_called_once()
        req = self.request.call_args.args[0]
        self.assertEqual(req.full_url, gateway.NVIDIA_URL)
        self.assertEqual(req.get_header("Authorization"), "Bearer dummy-nvidia")
        self.assertEqual(json.loads(req.data)["model"], gateway.NVIDIA_MODEL)

    def test_kimi_text_uses_nvidia_key_and_low_reasoning(self):
        self.reply(gateway.NVIDIA_KIMI_MODEL)
        result = gateway.call("test", True, model="kimi")
        self.assertEqual(result["model"], gateway.NVIDIA_KIMI_MODEL)
        self.request.assert_called_once()
        req = self.request.call_args.args[0]
        self.assertEqual(req.full_url, gateway.NVIDIA_URL)
        self.assertEqual(req.get_header("Authorization"), "Bearer dummy-nvidia")
        body = json.loads(req.data)
        self.assertEqual(body["model"], gateway.NVIDIA_KIMI_MODEL)
        self.assertEqual(body["messages"], [{"role": "user", "content": "test"}])
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertIs(body["stream"], False)

    def test_kimi_public_image_url_and_exact_model_id(self):
        self.reply(gateway.NVIDIA_KIMI_MODEL)
        url = "https://assets.ngc.nvidia.com/example.jpg"
        gateway.call("describe", True, model=gateway.NVIDIA_KIMI_MODEL, image_url=url)
        self.request.assert_called_once()
        self.assertEqual(json.loads(self.request.call_args.args[0].data)["messages"], [{
            "role": "user",
            "content": [
                {"type": "text", "text": "describe"},
                {"type": "image_url", "image_url": {"url": url}},
            ],
        }])

    def test_kimi_rejects_nonpublic_or_unsafe_image_urls(self):
        for url in ("http://example.com/image.jpg", "https://127.0.0.1/image.jpg",
                    "https://private.internal/image.jpg", "https://secret@example.com/i.jpg"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                gateway.call("test", True, model="kimi", image_url=url)
        self.request.assert_not_called()

    def test_kimi_local_image(self):
        self.reply(gateway.NVIDIA_KIMI_MODEL)
        raw = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRfcAAAAASUVORK5CYII=")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.png"
            path.write_bytes(raw)
            gateway.call("describe", True, model="kimi", image_file=path)
        req = self.request.call_args.args[0]
        uri = json.loads(req.data)["messages"][0]["content"][1]["image_url"]["url"]
        mime, encoded = uri.split(",", 1)
        self.assertEqual(mime, "data:image/png;base64")
        self.assertEqual(base64.b64decode(encoded), raw)
        self.request.assert_called_once()

    def test_local_image_requires_consent_before_reading(self):
        with patch("gateway.image_data_uri") as load:
            with self.assertRaisesRegex(ValueError, "authorization"):
                gateway.call("test", model="kimi", image_file="unapproved.png")
            load.assert_not_called()
        self.request.assert_not_called()

    def test_large_or_unsupported_local_image_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.png"
            path.write_bytes(b"not an image")
            with self.assertRaises(ValueError):
                gateway.call("test", True, model="kimi", image_file=path)
            with path.open("wb") as file:
                file.truncate(gateway.MAX_IMAGE_BYTES + 1)
            with self.assertRaisesRegex(ValueError, "5 MiB"):
                gateway.call("test", True, model="kimi", image_file=path)
        self.request.assert_not_called()

    def test_image_selection_is_exclusive_and_requires_a_vision_model(self):
        url = "https://example.com/image.jpg"
        for options in ({"model": "kimi", "image_url": url, "image_file": "local.png"},
                        {"image_url": url},
                        {"provider": "openrouter", "model": "example/model",
                         "upstream": "example", "image_url": url}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                gateway.call("test", True, **options)
        self.request.assert_not_called()

    def test_mistral_text_accepts_alias_and_model_id(self):
        self.reply(gateway.NVIDIA_MISTRAL_MODEL)
        for name in ("mistral", gateway.NVIDIA_MISTRAL_MODEL):
            with self.subTest(model=name):
                self.request.reset_mock()
                result = gateway.call("check", True, model=name)
                self.assertEqual(result["model"], gateway.NVIDIA_MISTRAL_MODEL)
                self.request.assert_called_once()
                req = self.request.call_args.args[0]
                self.assertEqual(req.full_url, gateway.NVIDIA_URL)
                self.assertEqual(req.get_header("Authorization"), "Bearer dummy-nvidia")
                data = json.loads(req.data)
                self.assertEqual(data["model"], gateway.NVIDIA_MISTRAL_MODEL)
                self.assertEqual(data["messages"], [{"role": "user", "content": "check"}])
                self.assertEqual(data["reasoning_effort"], "none")
                self.assertIs(data["stream"], False)

    def test_mistral_accepts_an_image_with_the_text(self):
        self.reply(gateway.NVIDIA_MISTRAL_MODEL)
        url = "https://example.com/image.jpg"
        gateway.call("describe", True, model="mistral", image_url=url)
        self.request.assert_called_once()
        data = json.loads(self.request.call_args.args[0].data)
        self.assertEqual(data["model"], gateway.NVIDIA_MISTRAL_MODEL)
        self.assertEqual(data["messages"][0]["content"], [
            {"type": "text", "text": "describe"},
            {"type": "image_url", "image_url": {"url": url}},
        ])

    def test_added_nvidia_models_use_documented_ids_and_token_limit(self):
        expected_ids = {
            "bolt": "nvidia/nemotron-3.5-bolt-e4b",
            "lightning": "nvidia/nemotron-3.5-lightning-30b-a3b",
            "laguna": "poolside/laguna-xs-2.1",
            "minimax-flash": "minimaxai/minimax-m3.1-flash",
            "glm-flash": "z-ai/glm-5.3-flash",
            "nano-omni": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
            "super-vl": "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "step-5": "stepfun-ai/step-5-preview",
        }
        for alias, model_id in expected_ids.items():
            with self.subTest(model=alias):
                self.request.reset_mock()
                self.reply(model_id)
                result = gateway.call("check", True, model=alias, max_tokens=128)
                self.assertEqual(result["model"], model_id)
                self.request.assert_called_once()
                req = self.request.call_args.args[0]
                self.assertEqual(req.full_url, gateway.NVIDIA_URL)
                self.assertEqual(req.get_header("Authorization"), "Bearer dummy-nvidia")
                data = json.loads(req.data)
                self.assertEqual(data["model"], model_id)
                self.assertEqual(data["max_tokens"], 128)
                self.assertIs(data["stream"], False)
                if alias in ("bolt", "lightning"):
                    self.assertIs(data["chat_template_kwargs"]["enable_thinking"], False)

    def test_added_nvidia_models_enforce_image_capabilities(self):
        url = "https://example.com/image.jpg"
        for alias in ("minimax-flash", "glm-flash", "nano-omni", "super-vl", "step-5"):
            with self.subTest(model=alias):
                self.request.reset_mock()
                self.reply(gateway.NVIDIA_MODELS[alias])
                gateway.call("describe", True, model=alias, image_url=url)
                self.request.assert_called_once()
                data = json.loads(self.request.call_args.args[0].data)
                self.assertEqual(data["messages"][0]["content"][1]["image_url"]["url"], url)
        self.request.reset_mock()
        for alias in ("bolt", "lightning", "laguna"):
            with self.subTest(model=alias), self.assertRaises(ValueError):
                gateway.call("describe", True, model=alias, image_url=url)
        self.request.assert_not_called()

    def test_invalid_budget_or_unlisted_model_does_not_send(self):
        for limit in (0, 8193, 2.5, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                gateway.call("check", True, model="bolt", max_tokens=limit)
        with self.assertRaises(ValueError):
            gateway.call("check", True, model="deepseek-ai/deepseek-v4.1-flash")
        self.request.assert_not_called()

    def test_public_nvidia_approval_uses_lightweight_routes_and_default_cap(self):
        for alias in ("bolt", "lightning", "laguna"):
            with self.subTest(alias=alias):
                self.request.reset_mock()
                self.reply(gateway.NVIDIA_MODELS[alias])
                gateway.call("Synthetic smoke test", model=alias, approved_public_nvidia=True)
                self.request.assert_called_once()
                req = self.request.call_args.args[0]
                self.assertEqual(req.full_url, gateway.NVIDIA_URL)
                self.assertEqual(json.loads(req.data)["max_tokens"], 256)

    def test_public_nvidia_approval_rejects_other_routes_and_images(self):
        for options in ({"model": "mistral"}, {"provider": "openrouter", "model": "example/model",
                                               "upstream": "example"},
                        {"model": "bolt", "image_file": "unknown.png"},
                        {"model": "bolt", "image_url": "https://example.com/image.jpg"}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "standing public-text"):
                gateway.call("test", approved_public_nvidia=True, **options)
        self.request.assert_not_called()

    def test_public_nvidia_approval_rejects_over_budget_or_mixed_scopes(self):
        with self.assertRaisesRegex(ValueError, "standing public-text"):
            gateway.call("x" * 4001, model="bolt", approved_public_nvidia=True)
        with self.assertRaisesRegex(ValueError, "standing public-text"):
            gateway.call("test", model="bolt", max_tokens=513, approved_public_nvidia=True)
        with self.assertRaisesRegex(ValueError, "one authorization scope"):
            gateway.call("test", True, model="bolt", approved_public_nvidia=True)
        self.request.assert_not_called()

    def test_openrouter_request(self):
        self.reply("example/test-model")
        gateway.call("test", True, provider="openrouter", model="example/test-model", upstream="example")
        self.request.assert_called_once()
        req = self.request.call_args.args[0]
        self.assertEqual(req.full_url, gateway.OPENROUTER_URL)
        self.assertEqual(req.get_header("Authorization"), "Bearer dummy-openrouter")
        body = json.loads(req.data)
        self.assertEqual(body["model"], "example/test-model")
        self.assertEqual(body["provider"], {"order": ["example"], "allow_fallbacks": False})

    def test_openrouter_requires_selected_model_and_upstream(self):
        for model, upstream in ((None, "example"), ("openrouter/auto", "example"), ("example/model", None)):
            with self.subTest(model=model, upstream=upstream), self.assertRaises(ValueError):
                gateway.call("test", True, provider="openrouter", model=model, upstream=upstream)
        self.request.assert_not_called()

    def test_http_errors_do_not_retry(self):
        for code in (302, 401, 429):
            with self.subTest(code=code):
                self.request.reset_mock()
                self.request.side_effect = urllib.error.HTTPError(gateway.NVIDIA_URL, code, "", {}, None)
                with self.assertRaises(urllib.error.HTTPError):
                    gateway.call("test", True)
                self.request.assert_called_once()

    def test_redirect_handler_rejects_another_host(self):
        self.assertIsNone(gateway.NoRedirect().redirect_request(
            None, None, 302, "", {}, "https://example.invalid"
        ))
