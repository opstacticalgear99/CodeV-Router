import asyncio
import json
from unittest.mock import patch
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import application


class DispatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_selection_and_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "allowed"
            root.mkdir()
            (root / "escape").symlink_to(tmp)
            patcher = patch("server.PROJECTS", Path(tmp).resolve())
            patcher.start()
            self.addCleanup(patcher.stop)
            app = application(tmp)
            async def fake_turn(*args):
                await asyncio.Event().wait()
            app["agent_turn"] = fake_turn
            app["store"].authenticate = lambda _: {"id": "test", "policy": {"allowed_models": ["Mac-CodeX", "Dev-CodeX", "c", "cold"]}}
            async with TestClient(TestServer(app)) as api:
                with app["store"].db() as db:
                    for name in ("a", "b", "c", "denied", "cold"):
                        config = dict(cost_tier="high" if name == "c" else "low",
                                      max_concurrency=2, capabilities=["review"],
                                      allowed_directories=[str(root)])
                        db.execute("INSERT INTO connections VALUES(?,?,'agent','mac-codex',?,1,NULL)",
                                   (name, {"a":"Mac-CodeX", "b":"Dev-CodeX"}.get(name, name), json.dumps(config)))
                        if name != "cold":
                            db.execute("INSERT INTO health_samples VALUES(?,strftime('%s','now'),200,1,NULL)", (name,))

                async def dispatch(**needs):
                    created = await api.post("/v1/tasks", json={"prompt":"test", "directory": str(root), **needs})
                    url = "/v1/tasks/" + (await created.json())["id"]
                    response = await api.patch(url, json={"state": "running"})
                    task = await (await api.get(url)).json()
                    if response.status == 409:
                        self.assertEqual(task["state"], "queued")
                    else:
                        self.assertEqual(response.status, 200)
                        self.assertTrue(task["choice_reason"])
                    return task["agent_id"]

                for invalid in (dict(agent="denied"), dict(agent="cold"), dict(agent="missing"),
                                dict(agent="Mac-CodeX", directory=str(root / "escape")),
                                dict(required_capabilities=["missing"])):
                    self.assertIsNone(await dispatch(**invalid))
                for expected in ("a", "b", "a"):
                    self.assertEqual(await dispatch(required_capabilities=["review"]), expected)
                self.assertIsNone(await dispatch(agent="Mac-CodeX"))
                self.assertIsNone(await dispatch(agent_id="c"))
