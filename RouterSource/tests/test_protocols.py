import sys
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from providers import invoke, plain


class WireTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from unittest.mock import patch
        from google.oauth2.credentials import Credentials

        adc = patch(
            "google.auth.default",
            return_value=(Credentials(token="fixture"), "fixture-project"),
        )
        refresh = patch.object(Credentials, "refresh", lambda self, request: None)
        refresh.start()
        self.addCleanup(refresh.stop)
        adc.start()
        self.addCleanup(adc.stop)
        app = web.Application()
        self.payload = None

        async def endpoint(request):
            self.headers = request.headers.copy()
            self.payload = await request.json()
            if request.path.endswith("/converse"):
                reply = {
                    "output": {
                        "message": {
                            "role": "assistant",
                            "content": [{"text": "received"}],
                        }
                    },
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 4, "outputTokens": 2, "totalTokens": 6},
                }
            elif request.path.endswith("/messages"):
                reply = {
                    "type": "message",
                    "id": "msg-1",
                    "model": "claude-sonnet-4-5",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "received"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 4, "output_tokens": 2},
                }
            elif "generateContent" in request.path:
                reply = {
                    "candidates": [
                        {
                            "content": {
                                "parts": [{"text": "received"}],
                                "role": "model",
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 4,
                        "candidatesTokenCount": 2,
                        "totalTokenCount": 6,
                    },
                }
            elif request.path.endswith("/embeddings"):
                reply = {
                    "object": "list",
                    "model": "test",
                    "data": [{"object": "embedding", "index": 0, "embedding": [1.0]}],
                    "usage": {"prompt_tokens": 2, "total_tokens": 2},
                }
            elif request.path.endswith("/responses"):
                reply = {
                    "id": "resp-1",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": "test",
                    "usage": {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6},
                    "output": [
                        {
                            "id": "msg1",
                            "status": "completed",
                            "role": "assistant",
                            "type": "message",
                            "content": [{"type": "output_text", "text": "received"}],
                        }
                    ],
                }
            else:
                reply = {
                    "id": "chat-1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "test",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "received"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 4,
                        "completion_tokens": 2,
                        "total_tokens": 6,
                    },
                }
            return web.json_response(reply)

        app.router.add_post("/{tail:.*}", endpoint)
        self.up = TestServer(app)
        await self.up.start_server()
        self.addAsyncCleanup(self.up.close)

    async def submit(self, provider, path, data, model):
        row = {
            "provider": provider,
            "config": {"model": model, "base_url": str(self.up.make_url("/v1"))},
        }
        options = {
            "openai": {"organization": "org-test", "project": "proj-test"},
            "anthropic": {"anthropic_version": "2023-06-01"},
            "openrouter": {"site_url": "https://example.com", "app_title": "CodeV"},
        }
        row["config"].update(options.get(provider, {}))
        creds = {"api_key": "fixture"}
        if provider == "bedrock":
            row["config"]["region"] = "us-east-1"
            creds = {"access_key_id": "fixture", "secret_access_key": "fixture"}
        return plain(await invoke(path, row, creds, data))

    async def test_cloud_chat(self):
        for provider, model in [
            ("openai", "gpt-4o"),
            ("openrouter", "openai/gpt-4o"),
            ("anthropic", "claude-sonnet-4-5"),
            ("gemini", "gemini-2.5-flash"),
            ("vertex", "gemini-2.5-flash"),
            ("azure-openai", "test-deploy"),
            ("bedrock", "anthropic.claude-3-5-sonnet-20240620-v1:0"),
        ]:
            with self.subTest(provider=provider):
                data = {
                    "messages": [{"role": "user", "content": "hello"}],
                    "max_tokens": 16,
                }
                resp = await self.submit(provider, "chat/completions", data, model)
                self.assertEqual(resp["choices"][0]["message"]["content"], "received")
                self.assertEqual(resp["usage"]["total_tokens"], 6)
                expected = {
                    "openai": {"OpenAI-Organization": "org-test", "OpenAI-Project": "proj-test"},
                    "anthropic": {"anthropic-version": "2023-06-01"},
                    "openrouter": {"HTTP-Referer": "https://example.com", "X-OpenRouter-Title": "CodeV"},
                }
                for header, value in expected.get(provider, {}).items():
                    self.assertEqual(self.headers.get(header), value)

    async def test_compatible_protocols(self):
        for path, data, field in [
            ("embeddings", {"input": "hello"}, "data"),
            ("responses", {"input": "hello"}, "output"),
            (
                "messages",
                {"max_tokens": 12, "messages": [{"role": "user", "content": "hello"}]},
                "content",
            ),
        ]:
            with self.subTest(path=path):
                response = await self.submit("openai-compatible", path, data, "gpt-4o")
                self.assertTrue(response[field])
