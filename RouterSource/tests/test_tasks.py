import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import application


class TaskTest(unittest.IsolatedAsyncioTestCase):
    async def test_executor(self):
        with tempfile.TemporaryDirectory() as tmp, patch("server.PROJECTS", Path(tmp).resolve()):
            cwd = Path(tmp).resolve() / "Project" / "nested"
            cwd.mkdir(parents=True)
            app = application(tmp)
            app["store"].authenticate = lambda header: {"id": "owner", "role": header, "policy": {}}
            calls = []
            gate = asyncio.Event()

            async def fake(row, profile, messages, native):
                self.assertEqual(row["task_cwd"], str(cwd))
                prompt = messages[0]["content"]
                calls.append(prompt)
                if prompt == "wait":
                    await gate.wait()
                if prompt == "error":
                    raise ValueError()
                if prompt == "timeout":
                    raise asyncio.TimeoutError()
                return {"answer": "done"}, {}

            app["agent_turn"] = fake
            async with TestClient(TestServer(app)) as api:
                with app["store"].db() as db:
                    db.execute("INSERT INTO connections VALUES('a','Dev-CodeX','agent','mac-codex',?,1,NULL)",
                               (json.dumps({"allowed_directories": [str(cwd)]}),))
                    db.execute("INSERT INTO health_samples VALUES('a',strftime('%s','now'),200,1,NULL)")
                for prompt, state in [("ok", "completed"), ("wait", "canceled"),
                                      ("error", "failed"), ("timeout", "failed")]:
                    created = await api.post("/v1/tasks", json={"directory": str(cwd), "prompt": prompt})
                    tid = (await created.json())["id"]
                    url = "/v1/tasks/" + tid
                    start = {"state": "running"}
                    self.assertEqual((await api.patch(url, json=start)).status, 200)
                    if prompt == "wait":
                        self.assertEqual((await api.patch(url, json=start)).status, 200)
                        self.assertEqual((await api.post(url + "/cancel")).status, 200)
                    active = app["turn_tasks"].get(tid)
                    if active:
                        await asyncio.gather(active, return_exceptions=True)
                    record = await (await api.get(url)).json()
                    self.assertEqual(record["state"], state)
                    self.assertEqual(record["slot_held"], state != "completed")
                    self.assertEqual((await api.patch(url, json=start)).status, 409)
                    if record["slot_held"]:
                        self.assertTrue(record["error"])
                        release = "/admin/tasks/" + tid + "/release"
                        confirm = {"process_stopped": True}
                        self.assertEqual((await api.post(release, json=confirm)).status, 403)
                        response = await api.post(release, json=confirm, headers={"Authorization":"admin"})
                        self.assertEqual(response.status, 200)
                    else:
                        self.assertEqual(record["result"], "done")
                self.assertEqual(calls, ["ok", "wait", "error", "timeout"])
                with app["store"].db() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM requests WHERE finished IS NOT NULL").fetchone()[0], 4)
                    db.execute("UPDATE tasks SET state='running' WHERE id=?", (tid,))
                    db.execute("UPDATE task_runs SET held=1 WHERE task_id=?", (tid,))
            async with TestClient(TestServer(application(tmp))) as restarted:
                with restarted.server.app["store"].db() as db:
                    self.assertEqual(tuple(db.execute("SELECT state,held FROM tasks JOIN task_runs ON id=task_id WHERE id=?", (tid,)).fetchone()), ("failed", 1))
