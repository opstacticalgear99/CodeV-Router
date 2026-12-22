import json
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from providers import PROVIDERS, arguments
from server import application


class RouterTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.received = []
        self.upstatus = 200

        async def upstream(req):
            payload = await req.json()
            self.received.append(payload)
            if self.upstatus != 200:
                return web.json_response(
                    {"error": {"message": "secret-needle"}}, status=self.upstatus
                )
            if payload.get("stream"):
                return web.Response(
                    text='data: {"id":"1","object":"chat.completion.chunk","created":1,"model":"gpt-4o","choices":[{"index":0,"delta":{"content":"yes"},"finish_reason":null}]}\n\ndata: [DONE]\n\n',
                    content_type="text/event-stream",
                )
            return web.json_response(
                {
                    "id": "reply",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gpt-4o",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "yes"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 2,
                        "total_tokens": 12,
                    },
                }
            )

        mock = web.Application()
        mock.router.add_post("/v1/chat/completions", upstream)
        self.up = TestServer(mock)
        await self.up.start_server()
        self.addAsyncCleanup(self.up.close)
        self.app = application(self.tmp.name)
        self.api = TestClient(TestServer(self.app))
        await self.api.start_server()
        self.addAsyncCleanup(self.api.close)
        self.token = self.app["store"].key({"role": "admin"})["key"]
        self.admin = {"Authorization": "Bearer " + self.token}
        self.payload = {
            "name": "test",
            "provider": "openai-compatible",
            "type": "model",
            "credentials": {"api_key": "secret-needle"},
            "config": {
                "model": "gpt-4o",
                "base_url": str(self.up.make_url("/v1")),
                "pricing": {"input_per_million": 1, "output_per_million": 2},
            },
        }
        response = await self.api.post(
            "/admin/connections", json=self.payload, headers=self.admin
        )
        self.assertEqual(response.status, 201, await response.text())
        self.connection = await response.json()
        self.addAsyncCleanup(self.drop_connections)
        self.chat = {"model": "test", "messages": [{"role": "user", "content": "hi"}]}

    async def drop_connections(self):
        with self.app["store"].db() as db:
            refs = db.execute(
                "SELECT ref FROM connections WHERE ref IS NOT NULL"
            ).fetchall()
            for row in refs:
                self.app["store"].vault.delete(db, row[0])

    async def test_routes_and_filtering(self):
        second = await (
            await self.api.post(
                "/admin/connections",
                headers=self.admin,
                json={**self.payload, "name": "backup"},
            )
        ).json()
        rule = {
            "alias": "both",
            "strategy": "priority",
            "targets": [
                {"connection_id": self.connection["id"], "priority": 1},
                {"connection_id": second["id"], "priority": 2},
            ],
        }
        self.assertEqual(
            (
                await self.api.post("/admin/routes", headers=self.admin, json=rule)
            ).status,
            201,
        )
        from storage import Failure
        from providers import invoke

        async def one_down(path, row, credentials, data):
            if row["id"] == self.connection["id"]:
                raise Failure(502, "Upstream failed")
            return await invoke(path, row, credentials, data)

        self.app["invoke"] = one_down
        for _ in range(3):
            result = await self.api.post(
                "/v1/chat/completions",
                json={**self.chat, "model": "both"},
                headers=self.admin,
            )
            self.assertEqual(result.status, 200, await result.text())
            self.assertEqual(result.headers["x-codev-router-attempts"], "2")
        health = await (
            await self.api.get("/v1/models/both/endpoints", headers=self.admin)
        ).json()
        self.assertEqual(health["data"][0]["status"], "unhealthy")
        result = await self.api.post(
            "/v1/chat/completions",
            json={
                **self.chat,
                "model": "both",
                "provider": {"ignore": ["openai-compatible"]},
            },
            headers=self.admin,
        )
        self.assertEqual(result.status, 503)
        catalog = await (await self.api.get("/v1/models", headers=self.admin)).json()
        self.assertIn("both", [m["id"] for m in catalog["data"]])

    async def test_mac_codex_cli_session(self):
        cli = Path(self.tmp.name) / "codex"
        cli.write_text('''#!/usr/bin/python3
import json, os, signal, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
thread = "01a281aa-0d88-7763-a95f-c176f600932c"
assert args[0] == "exec" and args[-1] == "-" and "--json" in args
assert "--dangerously-bypass-approvals-and-sandbox" in args and "--ephemeral" not in args
assert args[args.index("--model")+1] == "test-model"
assert 'model_reasoning_effort="high"' in args
if prompt == "first":
    assert "resume" not in args
else:
    assert args[1] == "resume" and args[-2] == thread
if prompt == "auth":
    print(json.dumps(dict(type="turn.failed", error=dict(message="401 unauthorized secret-needle"))))
    sys.exit(1)
if prompt == "crash":
    os.kill(os.getpid(), signal.SIGKILL)
print(json.dumps(dict(type="thread.started", thread_id=thread)))
print(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text="reply "+prompt))))
print(json.dumps(dict(type="turn.completed")))
''')
        cli.chmod(0o700)
        config = dict(cli_path=str(cli), model="test-model", reasoning_effort="high")
        res = await self.api.post("/admin/connections", headers=self.admin, json=dict(
            name="Mac-CodeX", type="agent", provider="mac-codex", config=config))
        self.assertEqual(res.status, 201, await res.text())
        session = await (await self.api.post("/v1/sessions", headers=self.admin,
                         json=dict(project="CodeV", model="Mac-CodeX"))).json()
        base = "/v1/sessions/" + session["id"]
        for prompt, expected in (("first", "reply first"), ("second", "reply second"),
                                 ("auth", "codex login"), ("crash", "signal 9")):
            res = await self.api.post(base + "/messages", headers=self.admin, json=dict(content=prompt))
            self.assertEqual(res.status, 200, await res.text())
            turn = (await res.json())["turn_id"]
            stream = await (await self.api.get(base + "/events", headers=self.admin)).text()
            events = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith("data: ")]
            events = [event for event in events if event["turn_id"] == turn]
            self.assertNotIn("secret-needle", stream)
            success = prompt in ("first", "second")
            self.assertEqual([e["type"] for e in events],
                             ["status", "message.delta" if success else "error", "done"])
            result = events[1]["data"]
            if success:
                self.assertEqual(result["text"], expected)
            else:
                self.assertIn(expected, result["message"])
            self.assertEqual(events[-1]["data"]["status"], "idle" if success else "failed")
            await self.api.post(base + "/resume", headers=self.admin)

    async def test_agent_session(self):
        agent = {
            "type": "agent",
            "name": "My Agent",
            "config": {},
            "provider": "mac-chatgpt",
        }
        self.assertEqual(
            (
                await self.api.post(
                    "/admin/connections", headers=self.admin, json=agent
                )
            ).status,
            201,
        )

        async def fake(row, profile, messages, native):
            self.assertEqual(profile, "mac-chatgpt")
            return {"answer": "test agent"}, {}

        self.app["agent_turn"] = fake
        session = await (
            await self.api.post(
                "/v1/sessions",
                headers=self.admin,
                json={"project": "CodeV", "model": "My Agent"},
            )
        ).json()
        base = "/v1/sessions/" + session["id"]
        res = await self.api.post(
            base + "/messages", headers=self.admin, json={"content": "test"}
        )
        self.assertEqual(res.status, 200, await res.text())
        events = await (await self.api.get(base + "/events", headers=self.admin)).text()
        self.assertIn("test agent", events)
        self.assertIn("event: done", events)
        resumed = await (
            await self.api.post(base + "/resume", headers=self.admin)
        ).json()
        self.assertEqual(resumed["status"], "idle")
        other = self.app["store"].key({"role": "client"})["key"]
        self.assertEqual(
            (
                await self.api.get(
                    base + "/events", headers={"Authorization": "Bearer " + other}
                )
            ).status,
            404,
        )

    async def test_proxy_and_metering(self):
        response = await self.api.post(
            "/v1/chat/completions", headers=self.admin, json=self.chat
        )
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(
            (await response.json())["choices"][0]["message"]["content"], "yes"
        )
        self.assertEqual(self.received[0]["model"], "gpt-4o")
        rid = response.headers["x-codev-router-request-id"]
        generation = await (
            await self.api.get("/v1/generation?id=" + rid, headers=self.admin)
        ).json()
        self.assertAlmostEqual(generation["cost"], 0.000014)
        self.assertEqual(generation["usage"]["total_tokens"], 12)
        self.assertNotIn("secret-needle", json.dumps(self.connection))
        for f in Path(self.tmp.name).glob("router.sqlite3*"):
            self.assertNotIn(b"secret-needle", f.read_bytes())

    async def test_stream(self):
        res = await self.api.post(
            "/v1/chat/completions",
            headers=self.admin,
            json={**self.chat, "stream": True},
        )
        self.assertEqual(res.status, 200, await res.text())
        self.assertIn('"content": "yes"', await res.text())
        self.assertEqual((await res.text()).count("[DONE]"), 1)

    async def test_errors(self):
        for upstream, expected in [(401, 502), (429, 429), (500, 502)]:
            self.upstatus = upstream
            res = await self.api.post(
                "/v1/chat/completions", headers=self.admin, json=self.chat
            )
            self.assertEqual(res.status, expected, await res.text())
            self.assertNotIn("secret-needle", await res.text())

    async def test_timeout_and_stream_interruption(self):
        async def timed_out(*args):
            raise TimeoutError("secret-needle")

        self.app["invoke"] = timed_out
        res = await self.api.post(
            "/v1/chat/completions", headers=self.admin, json=self.chat
        )
        self.assertEqual(res.status, 408)
        self.assertNotIn("secret-needle", await res.text())

        async def partial(*args):
            async def events():
                yield {"choices": [{"delta": {"content": "first"}}]}
                raise TimeoutError("secret-needle")

            return events()

        self.app["invoke"] = partial
        res = await self.api.post(
            "/v1/chat/completions",
            headers=self.admin,
            json={**self.chat, "models": ["test", "test"], "stream": True},
        )
        data = await res.text()
        self.assertIn("event: error", data)
        self.assertNotIn("secret-needle", data)
        rid = res.headers["x-codev-router-request-id"]
        gen = await (
            await self.api.get("/v1/generation?id=" + rid, headers=self.admin)
        ).json()
        self.assertEqual(len(gen["attempts"]), 1)

    async def test_cancel(self):
        import asyncio

        started = asyncio.Event()
        stopped = asyncio.Event()

        async def wait_forever(*_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.app["agent_turn"] = wait_forever
        await self.api.post(
            "/admin/connections",
            headers=self.admin,
            json={
                "name": "slow agent",
                "type": "agent",
                "provider": "local",
                "config": {},
            },
        )
        session = await (
            await self.api.post(
                "/v1/sessions",
                headers=self.admin,
                json={"model": "slow agent", "project": "CodeV"},
            )
        ).json()
        base = "/v1/sessions/" + session["id"]
        await self.api.post(
            base + "/messages", headers=self.admin, json={"content": "hello"}
        )
        await asyncio.wait_for(started.wait(), 3)
        self.assertEqual(
            (await self.api.post(base + "/cancel", headers=self.admin)).status, 200
        )
        await asyncio.wait_for(stopped.wait(), 3)
        res = await self.api.get(base + "/events", headers=self.admin)
        self.assertIn('"status": "cancelled"', await res.text())

    async def test_key_policy(self):
        self.assertEqual((await self.api.get("/health/readiness")).status, 401)
        for policy, expected in [
            ({"allowed_models": []}, 403),
            ({"rpm": 0}, 429),
            ({"budget": 0}, 402),
        ]:
            token = (
                await (
                    await self.api.post("/admin/keys", headers=self.admin, json=policy)
                ).json()
            )["key"]
            auth = {"Authorization": "Bearer " + token}
            self.assertEqual(
                (await self.api.get("/admin/connections", headers=auth)).status, 403
            )
            self.assertEqual(
                (
                    await self.api.post(
                        "/v1/chat/completions", headers=auth, json=self.chat
                    )
                ).status,
                expected,
            )

    async def test_provider_dispatch(self):
        for name, prefix in PROVIDERS.items():
            with self.subTest(name=name):
                args = arguments(
                    {"provider": name, "config": {"model": "upstream"}},
                    {"api_key": "example"},
                )
                self.assertEqual(args["model"], prefix + "/upstream")
                self.assertEqual(args["api_key"], "example")
        res = await self.api.post(
            "/v1/chat/completions",
            headers=self.admin,
            json={**self.chat, "api_base": "http://example.com"},
        )
        self.assertEqual(res.status, 400)


if __name__ == "__main__":
    unittest.main()
