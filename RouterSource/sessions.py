"""Persist Agent turns, completion events and native thread handles per Router key."""

import asyncio
import contextlib
import json
import os
import signal
import sys
import time
from pathlib import Path

from aiohttp import web
from probes import resources
from storage import Failure, identifier

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
    id TEXT PRIMARY KEY, owner TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','completed','failed','canceled')));
CREATE TABLE IF NOT EXISTS task_dispatch(
    task_id TEXT PRIMARY KEY, requirements TEXT NOT NULL, agent_id TEXT, choice_reason TEXT);
CREATE INDEX IF NOT EXISTS dispatch_by_agent ON task_dispatch(agent_id);
CREATE TABLE IF NOT EXISTS task_runs(
    task_id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, held INTEGER NOT NULL,
    result TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,owner TEXT,model TEXT,project TEXT,connection_id TEXT,
    state TEXT,turn_id TEXT,history TEXT,native TEXT);
CREATE TABLE IF NOT EXISTS approvals(id TEXT PRIMARY KEY,session_id TEXT,turn_id TEXT,expires REAL,decision TEXT);
CREATE TABLE IF NOT EXISTS session_events(session_id TEXT,seq INTEGER,turn_id TEXT,type TEXT,data TEXT,
    PRIMARY KEY(session_id,seq));
"""


def emit(db, sid, turn, kind, data):
    db.execute(
        "INSERT INTO session_events SELECT ?,coalesce(max(seq),0)+1,?,?,? FROM session_events WHERE session_id=?",
        (sid, turn, kind, json.dumps(data), sid),
    )


def public(row):
    return {
        "id": row["id"],
        "model": row["model"],
        "project": row["project"],
        "status": row["state"],
        "turn_id": row["turn_id"],
    }


class CodexFailure(Failure):
    pass


async def native_turn(row, profile, messages, native):
    folder = resources()
    env = os.environ.copy()
    cli = row.get("cli_path")
    if cli:
        env[
            "CODETUBE_AGY_PATH" if profile == "agy" else "CODETUBE_ROUTER_AGENT_CLI"
        ] = cli
    if profile == "agy":
        cmd = ["/usr/bin/python3", "-B", str(folder / "agy_peer.py")]
        stdin = json.dumps(
            {
                "action": "review",
                "project": "/Volumes/Data/Projects/" + row["project"],
                "prompt": json.dumps(messages, ensure_ascii=False),
            }
        ).encode()
    else:
        cmd = ["/usr/bin/python3", "-B", str(folder / "connection-session.py")]
        stdin = json.dumps(
            {
                "action": "turn",
                "profile": profile,
                **({"task_cwd": row["task_cwd"], "allowed_root": row["allowed_root"]} if "task_cwd" in row else {}),
                "project": row["project"],
                "messages": messages,
                **native,
                **({"routerAgent": True, "model": row.get("model_override"),
                    "reasoning_effort": row.get("reasoning_effort")} if profile == "mac-codex" else {}),
            }
        ).encode()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )
    try:
        try:
            output, _ = await asyncio.wait_for(proc.communicate(stdin), 1920)
        except asyncio.TimeoutError:
            if profile == "mac-codex":
                raise CodexFailure(504, "Mac-CodeX session timed out (1920 seconds)") from None
            raise
        if proc.returncode:
            if profile == "mac-codex":
                raise CodexFailure(502, f"Mac-CodeX connection process exited unexpectedly ({proc.returncode})")
            raise Failure(502, "Agent process failed", upstream_status=proc.returncode)
        reply = json.loads(output)
        if profile == "mac-codex" and reply.get("codexError"):
            message = reply["codexError"]
            raise CodexFailure(504 if any(term in message.lower() for term in ("timed out", "timeout", "超时")) else 502, message)
        if profile == "agy":
            reply = {"answer": reply["output"]}
        if not isinstance(reply.get("answer"), str):
            raise Failure(502, "Agent returned no reply")
        return reply, {
            k: reply[k] for k in ("copilotSession", "localThread") if reply.get(k)
        }
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


async def execute(app, row, profile, messages, rid):
    sid, turn = row["id"], row["turn_id"]
    store = app["store"]
    state = "failed"
    status = 502
    try:
        reply, native = await app["agent_turn"](
            row, profile, messages, json.loads(row["native"])
        )
        with store.db() as db:
            messages.append({"role": "assistant", "content": reply["answer"]})
            db.execute(
                "UPDATE sessions SET native=?,history=? WHERE id=?",
                (json.dumps(native), json.dumps(messages), sid),
            )
            emit(db, sid, turn, "message.delta", {"text": reply["answer"]})
            if reply.get("command") or reply.get("patch"):
                approval = identifier()
                db.execute(
                    "INSERT INTO approvals VALUES(?,?,?,?,NULL)",
                    (approval, sid, turn, time.time() + 3600),
                )
                proposal = {
                    k: reply[k] for k in ("command", "identity", "patch") if k in reply
                }
                emit(
                    db,
                    sid,
                    turn,
                    "approval_request",
                    dict(proposal, approval_id=approval),
                )
        state = "idle"
        status = 200
    except asyncio.CancelledError:
        state = "cancelled"
        status = 408
    except Exception as exc:
        message = "Agent turn failed"
        if isinstance(exc, CodexFailure):
            status, message = exc.code, str(exc)
        with store.db() as db:
            emit(db, sid, turn, "error", {"message": message})
    finally:
        with store.db() as db:
            db.execute("UPDATE sessions SET state=? WHERE id=?", (state, sid))
            emit(db, sid, turn, "done", {"status": state})
        store.finish(
            rid,
            row["connection_id"],
            status,
            {},
            None,
            [{"connection_id": row["connection_id"], "status": status}],
        )
        app["turn_tasks"].pop(sid, None)


async def handle(req):
    key = req["key"]
    store = req.app["store"]
    sid = req.match_info.get("id")
    action = req.match_info.get("action")
    with store.db() as db:
        if not sid and req.method == "GET":
            return web.json_response(
                {
                    "data": [
                        public(r)
                        for r in db.execute(
                            "SELECT * FROM sessions WHERE owner=?", (key["id"],)
                        )
                    ]
                }
            )
        if not sid:
            data = await req.json()
            model = data["model"]
            if (
                key["policy"].get("allowed_models") is not None
                and model not in key["policy"]["allowed_models"]
            ):
                raise Failure(403, "Agent unavailable for key")
            conn = db.execute(
                "SELECT id FROM connections WHERE name=? AND type='agent' AND enabled=1 AND provider<>'ssh-codex'",
                (model,),
            ).fetchone()
            if not conn:
                raise Failure(404, "Unknown Agent")
            project = data["project"]
            if (
                not isinstance(project, str)
                or not project
                or project.startswith(".")
                or Path(project).name != project
            ):
                raise Failure(400, "Invalid project")
            if sys.platform == "darwin":
                source = str(resources())
                if source not in sys.path:
                    sys.path.insert(0, source)
                from local_editor import project_folder

                project_folder(Path("/Volumes/Data/Projects"), project)
            sid = identifier()
            db.execute(
                "INSERT INTO sessions VALUES(?,?,?,?,?,'idle',NULL,'[]','{}')",
                (sid, key["id"], model, project, conn[0]),
            )
            row = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
            return web.json_response(public(row), status=201)
        row = db.execute(
            "SELECT * FROM sessions WHERE id=? AND owner=?", (sid, key["id"])
        ).fetchone()
        if not row:
            raise Failure(404, "Unknown session")
        if action == "resume":
            return web.json_response(public(row))
        if action == "approvals":
            import socket

            if req.transport.get_extra_info("socket").family != socket.AF_UNIX:
                raise Failure(403, "Native review receipt required")
            payload = await req.json()
            aid = payload.get("approval_id")
            decision = payload.get("decision")
            if decision not in ("allow", "deny"):
                raise Failure(400, "Invalid review decision")
            if not db.execute(
                "UPDATE approvals SET decision=? WHERE id=? AND session_id=? AND decision IS NULL AND expires>?",
                (decision, aid, sid, time.time()),
            ).rowcount:
                raise Failure(409, "Expired or completed approval")
            turn = db.execute(
                "SELECT turn_id FROM approvals WHERE id=?", (aid,)
            ).fetchone()[0]
            emit(
                db, sid, turn, "tool_result", {"approval_id": aid, "decision": decision}
            )
            return web.json_response({"status": "recorded", "turn_id": turn})
        if action == "cancel":
            task = req.app["turn_tasks"].get(sid)
            if task:
                task.cancel()
            return web.json_response(
                {
                    "status": "cancelling" if task else row["state"],
                    "turn_id": row["turn_id"],
                }
            )
        if action == "messages":
            data = await req.json()
            content = data["content"]
            if not isinstance(content, str) or not content.strip():
                raise Failure(400, "Message text required")
            if row["state"] == "running":
                raise Failure(409, "Turn already running")
            conn = db.execute(
                "SELECT * FROM connections WHERE id=? AND enabled=1 AND provider<>'ssh-codex'",
                (row["connection_id"],),
            ).fetchone()
            if not conn:
                raise Failure(503, "Agent unavailable")
            if key["policy"].get("budget") is not None:
                raise Failure(402, "Agent billing unavailable")
            rid = store.start(key, row["model"])
            turn = identifier()
            history = json.loads(row["history"]) + [
                {"role": "user", "content": content}
            ]
            db.execute(
                "UPDATE sessions SET turn_id=?,state='running' WHERE id=?", (turn, sid)
            )
            emit(db, sid, turn, "status", {"status": "running"})
            profile = conn["provider"]
            config = json.loads(conn["config"])
            task = asyncio.create_task(
                execute(
                    req.app,
                    dict(
                        row,
                        turn_id=turn,
                        cli_path=config.get("cli_path"),
                        model_override=config.get("model"),
                        reasoning_effort=config.get("reasoning_effort"),
                    ),
                    profile,
                    history,
                    rid,
                )
            )
            req.app["turn_tasks"][sid] = task
            return web.json_response(
                {"status": "running", "turn_id": turn, "request_id": rid}
            )
        if action != "events":
            raise Failure(404, "Unknown session operation")
    seq = int(req.headers.get("Last-Event-ID", "0"))
    if seq < 0:
        raise Failure(400, "Invalid event cursor")
    stream = web.StreamResponse(
        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"}
    )
    await stream.prepare(req)
    while True:
        with store.db() as db:
            events = db.execute(
                "SELECT * FROM session_events WHERE session_id=? AND seq>? ORDER BY seq LIMIT 100",
                (sid, seq),
            ).fetchall()
            state = db.execute(
                "SELECT state FROM sessions WHERE id=?", (sid,)
            ).fetchone()[0]
        for event in events:
            seq = event["seq"]
            value = dict(
                session_id=sid,
                seq=seq,
                turn_id=event["turn_id"],
                type=event["type"],
                data=json.loads(event["data"]),
            )
            await stream.write(
                f"id: {seq}\nevent: {event['type']}\ndata: {json.dumps(value)}\n\n".encode()
            )
        if state != "running" and len(events) < 100:
            break
        await asyncio.sleep(0.15)
    return stream


async def lifecycle(app):
    import fcntl

    guard = (app["store"].root / "server.lock").open("a")
    try:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        guard.close()
        raise RuntimeError("Router already running for this data directory") from None
    with app["store"].db() as db:
        db.executescript(SCHEMA)
        db.execute("""UPDATE task_runs SET error='Router interrupted the task'
                      WHERE task_id IN (SELECT id FROM tasks WHERE state='running')""")
        db.execute("UPDATE tasks SET state='failed' WHERE state='running'")
        for row in db.execute(
            "SELECT id,turn_id FROM sessions WHERE state='running'"
        ).fetchall():
            emit(db, row["id"], row["turn_id"], "done", {"status": "interrupted"})
        db.execute("UPDATE sessions SET state='interrupted' WHERE state='running'")
        db.execute(
            "UPDATE requests SET status=503,finished=? WHERE finished IS NULL",
            (time.time(),),
        )
    yield
    app["executor_shutdown"].set()
    tasks = list(app["turn_tasks"].values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    guard.close()
