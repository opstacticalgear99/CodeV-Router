import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probes import agent_probe
from server import application


class AgentTest(unittest.IsolatedAsyncioTestCase):
    async def test_registry(self):
        with tempfile.TemporaryDirectory() as directory:
            app = application(directory)
            app["store"].authenticate = lambda header: {"role": "admin", "policy": {}}
            async with TestClient(TestServer(app)) as api:
                payload = dict(name="Copilot", type="agent", provider="github-copilot")
                response = await api.post("/admin/connections", json=payload)
                agent_id = (await response.json())["id"]
                url = "/admin/connections/" + agent_id
                async def entry():
                    return (await (await api.get("/admin/agents")).json())["data"][0]

                legacy = await entry()
                self.assertEqual((legacy["transport"], legacy["max_concurrency"],
                                  legacy["health_status"]), ("acp", 1, "unknown"))
                config = dict(transport="ssh", cli_path=sys.executable, launch_args=["worker"],
                              capabilities=["review"], allowed_directories=[directory],
                              cost_tier="low", max_concurrency=2, health_check="executable")
                self.assertEqual((await api.patch(url, json={"config": config})).status, 200)
                self.assertEqual((await api.post(url + "/test")).status, 200)
                current = await entry()
                self.assertEqual(current["health_status"], "healthy")
                self.assertEqual({k: current[k] for k in config}, config)
                response = await api.patch(url, json={"config": {"allowed_directories": ["relative"]}})
                self.assertEqual(response.status, 400)

    async def test_local_health_uses_inventory(self):
        with patch("probes.aiohttp.ClientSession") as factory:
            client = MagicMock()
            factory.return_value.__aenter__.return_value = client
            reply = client.get.return_value.__aenter__.return_value
            reply.status = 200
            reply.json = AsyncMock(return_value={"models": [{"name": "gpt-oss:20b"}]})
            self.assertEqual(await agent_probe({"provider": "local", "config": {}}), 200)
            client.get.assert_called_once_with("http://127.0.0.1:11434/api/tags", allow_redirects=False)
            client.post.assert_not_called()
