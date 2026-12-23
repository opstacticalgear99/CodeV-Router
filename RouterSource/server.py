"""CodeV Router. Run init once, then serve with the same --data directory."""

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from aiohttp import web
from providers import Failure, SECRETS, agent_settings, invoke, plain, public_error, validate_connection
from storage import Store, identifier
import routing
import sessions
from probes import probe


def safe_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def error_data(exc):
    return {"error": {"code": exc.code, "message": str(exc), "metadata": exc.metadata}}


@web.middleware
async def guard(req, handler):
    try:
        req["key"] = req.app["store"].authenticate(req.headers.get("Authorization", ""))
        if req.path.startswith("/admin/") and req["key"]["role"] != "admin":
            raise Failure(403, "Admin key required")
        return await handler(req)
    except Failure as exc:
        return web.json_response(error_data(exc), status=exc.code)
    except web.HTTPException as exc:
        return web.json_response(
            error_data(Failure(exc.status, exc.reason)), status=exc.status
        )
    except (ValueError, TypeError, KeyError):
        return web.json_response(
            error_data(Failure(400, "Invalid request")), status=400
        )
    except sqlite3.IntegrityError:
        return web.json_response(
            error_data(Failure(409, "Conflicting record")), status=409
        )
    except Exception:
        return web.json_response(
            error_data(Failure(500, "Router operation failed")), status=500
        )


async def body(req):
    data = json.loads(await req.text(), parse_constant=lambda _: None)
    if not isinstance(data, dict):
        raise Failure(400, "Expected JSON object")
    return data


def unpack(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "type": row["type"],
        "provider": row["provider"],
        "enabled": bool(row["enabled"]),
        "config": json.loads(row["config"]),
        "credential_mask": "••••" if row["ref"] else None,
    }


async def connections(req):
    store = req.app["store"]
    cid = req.match_info.get("id")
    changes = await body(req) if req.method in ("POST", "PATCH") else {}
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        old = (
            db.execute("SELECT * FROM connections WHERE id=?", (cid,)).fetchone()
            if cid
            else None
        )
        if cid and not old:
            raise Failure(404, "Unknown connection")
        if req.method == "GET":
            data = (
                unpack(old)
                if cid
                else {
                    "data": [
                        unpack(r)
                        for r in db.execute("SELECT * FROM connections ORDER BY name")
                    ]
                }
            )
            return web.json_response(data)
        if req.method == "DELETE":
            if any(
                cid == t["connection_id"]
                for r in db.execute("SELECT rule FROM route_aliases")
                for t in json.loads(r[0])["targets"]
            ):
                raise Failure(409, "Connection is used by a route")
            db.execute("DELETE FROM connections WHERE id=?", (cid,))
            db.commit()
            store.vault.delete(db, old["ref"])
            return web.json_response({"id": cid})
        if set(changes) - {
            "name",
            "type",
            "provider",
            "enabled",
            "config",
            "credentials",
        }:
            raise Failure(400, "Invalid connection fields")
        row = unpack(old) if old else dict(enabled=True, config={})
        row.update(changes)
        validate_connection(row)
        if db.execute(
            "SELECT 1 FROM route_aliases WHERE alias=?", (row["name"],)
        ).fetchone():
            raise Failure(409, "Name already used")
        if db.execute(
            "SELECT 1 FROM connections WHERE name=? AND id!=?", (row["name"], cid or "")
        ).fetchone():
            raise Failure(409, "Name already used")
        cid = cid or identifier()
        ref = old["ref"] if old else None
        if old and row["provider"] != old["provider"] and "credentials" not in changes:
            raise Failure(400, "Supply credentials when changing provider")
        if "credentials" in changes:
            creds = changes["credentials"]
            if (
                not isinstance(creds, dict)
                or set(creds) - SECRETS
                or not all(isinstance(v, str) for v in creds.values())
            ):
                raise Failure(400, "Invalid credential fields")
            if old and old["provider"] == row["provider"] and creds:
                creds = {**store.vault.get(db, old["ref"]), **creds}
            ref = store.vault.set(db, creds) if creds else None
        db.execute(
            """INSERT INTO connections VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name,type=excluded.type,provider=excluded.provider,config=excluded.config,
                   enabled=excluded.enabled,ref=excluded.ref""",
            (
                cid,
                row["name"],
                row["type"],
                row["provider"],
                safe_json(row["config"]),
                row["enabled"],
                ref,
            ),
        )
        if old and ref != old["ref"]:
            db.commit()
            store.vault.delete(db, old["ref"])
        return web.json_response(
            unpack(
                db.execute("SELECT * FROM connections WHERE id=?", (cid,)).fetchone()
            ),
            status=200 if old else 201,
        )


async def keys(req):
    store = req.app["store"]
    if req.method == "POST":
        return web.json_response(store.key(await body(req), actor=req["key"]["id"]), status=201)
    kid = req.match_info.get("id")
    with store.db() as db:
        if req.method == "DELETE":
            protected = db.execute("SELECT role FROM api_keys WHERE id=?", (kid,)).fetchone()
            if protected and protected[0] == "admin":
                raise Failure(403, "Admin keys are protected from deletion")
            if kid == req["key"]["id"]:
                raise Failure(403, "Cannot revoke current admin key")
            if not db.execute("DELETE FROM api_keys WHERE id=?", (kid,)).rowcount:
                raise Failure(404, "Unknown key")
            db.execute("DELETE FROM key_masks WHERE id=?", (kid,))
            db.execute("INSERT INTO key_audit VALUES (strftime('%s','now'),?,?,?)", (req["key"]["id"],"delete",kid))
            db.commit()
            store.forget_key(kid)
            return web.json_response({"id": kid})
        if kid:
            row = db.execute(
                "SELECT id,role,policy FROM api_keys WHERE id=?", (kid,)
            ).fetchone()
            if not row:
                raise Failure(404, "Unknown key")
            if req.method == "PATCH":
                updates = await body(req)
                if "role" in updates and updates["role"] != row["role"]:
                    raise Failure(400, "Key role is immutable")
                policy = {**json.loads(row["policy"]), **updates}
                store.validate_policy(policy)
                db.execute("INSERT INTO key_audit VALUES (strftime('%s','now'),?,?,?)", (req["key"]["id"],"edit",kid))
                db.execute(
                    "UPDATE api_keys SET policy=? WHERE id=?", (json.dumps(policy), kid)
                )
            else:
                policy = json.loads(row["policy"])
            return web.json_response({"id": kid, "role": row["role"], "policy": policy})
        return web.json_response(
            {
                "data": [
                    dict(id=r[0], role=r[1], policy=json.loads(r[2]), mask=r[3] or "****")
                    for r in db.execute("SELECT k.id,k.role,k.policy,m.mask FROM api_keys k LEFT JOIN key_masks m ON m.id=k.id")
                ]
            }
        )


async def catalog(req):
    key = req["key"]
    allowed = key["policy"].get("allowed_models")
    with req.app["store"].db() as db:
        rows = [
            unpack(r)
            for r in db.execute(
                "SELECT * FROM connections WHERE enabled=1 AND provider<>'ssh-codex' ORDER BY name"
            )
        ]
        for entry in db.execute("SELECT rule FROM route_aliases ORDER BY alias"):
            rule = json.loads(entry[0])
            for target in rule["targets"]:
                rec = db.execute(
                    "SELECT * FROM connections WHERE id=? AND enabled=1",
                    (target["connection_id"],),
                ).fetchone()
                if rec and rec["provider"] != "ssh-codex":
                    r = unpack(rec)
                    r["name"] = rule["alias"]
                    r["route_alias"] = True
                    rows.append(r)
                    break
        models = [
            dict(
                id=r["name"],
                object="model",
                type=r["type"],
                provider=r["provider"],
                connection_id=r["id"],
                route_alias=r.get("route_alias", False),
                context_length=r["config"].get("context_length"),
                pricing=price(req, r),
                capabilities=r["config"].get("capabilities", []),
                status=routing.metrics(db, r["id"])["status"],
            )
            for r in rows
            if allowed is None or r["name"] in allowed
        ]
    return web.json_response({"object": "list", "data": models})


async def agents(req):
    with req.app["store"].db() as db:
        entries = []
        for row in db.execute("SELECT * FROM connections WHERE type='agent' ORDER BY name"):
            config = json.loads(row["config"])
            status = routing.metrics(db, row["id"])["status"] if row["enabled"] else "disabled"
            entries.append(dict(id=row["id"], name=row["name"], provider=row["provider"],
                                cli_path=config.get("cli_path"), health_status=status,
                                **agent_settings(row["provider"], config)))
    return web.json_response({"data": entries})


async def diagnostics(req):
    store = req.app["store"]
    allowed = req["key"]["policy"].get("allowed_models")
    with store.db() as db:
        if req.method == "POST":
            row = db.execute(
                "SELECT * FROM connections WHERE id=?", (req.match_info["id"],)
            ).fetchone()
            if not row:
                raise Failure(404, "Unknown connection")
            cid = row["id"]
            status = await probe(store, unpack(row), row["ref"])
            if status == 401:
                raise Failure(502, "OpenRouter authentication failed (HTTP 401), update the API Key in connection settings")
            return web.json_response(routing.metrics(db, cid), status=status)
        if req.path.startswith("/v1/models/"):
            alias = req.match_info["id"]
            if allowed is not None and alias not in allowed:
                raise Failure(403, "Model unavailable for this key")
            group = routing.targets(db, alias)["targets"]
            if not group:
                raise Failure(404, "Unknown model")
            rows = [routing.metrics(db, t["connection_id"]) for t in group]
        else:
            ids = (
                None
                if allowed is None
                else {
                    t["connection_id"]
                    for m in allowed
                    for t in routing.targets(db, m)["targets"]
                }
            )
            connections = [
                r
                for r in db.execute(
                    "SELECT id,provider FROM connections WHERE enabled=1"
                )
                if ids is None or r["id"] in ids
            ]
            if req.path == "/v1/providers":
                rows = [{"id": p} for p in sorted({r["provider"] for r in connections})]
            else:
                rows = [routing.metrics(db, r["id"]) for r in connections]
        return web.json_response({"data": rows})


async def monitor(app):
    async def loop():
        while True:
            await asyncio.sleep(app["interval"])
            store = app["store"]
            with store.db() as db:
                rows = db.execute(
                    "SELECT * FROM connections WHERE enabled=1"
                ).fetchall()
            for row in rows:
                await probe(store, unpack(row), row["ref"])

    task = asyncio.create_task(loop())
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def price(req, row):
    if row["type"] != "model":
        return None
    from providers import PROVIDERS, litellm

    config = row["config"]
    model = config["model"]
    configured = config.get(
        "pricing", req.app["prices"].get(row["provider"] + "/" + model)
    )
    if configured is not None:
        return configured
    name = PROVIDERS[row["provider"]] + "/" + model
    rates = litellm.model_cost.get(name, {})
    if not rates and row["provider"] == "openai":
        rates = litellm.model_cost.get(model, {})
    if all(
        isinstance(rates.get(k), (int, float))
        for k in ("input_cost_per_token", "output_cost_per_token")
    ):
        return {
            "input_per_million": rates["input_cost_per_token"] * 1e6,
            "output_per_million": rates["output_cost_per_token"] * 1e6,
        }
    return None


def cost(prices, usage):
    if not prices or not usage:
        return None
    inp = usage.get("prompt_tokens", usage.get("input_tokens"))
    out = usage.get("completion_tokens", usage.get("output_tokens", 0))
    if not all(type(n) is int and n >= 0 for n in (inp, out)):
        return None
    return (
        inp * prices["input_per_million"] + out * prices["output_per_million"]
    ) / 1_000_000


async def inference(req):
    data = await body(req)
    path = req.path.removeprefix("/v1/")
    aliases = data.get("models", [data.get("model")])
    if (
        not isinstance(aliases, list)
        or not 1 <= len(aliases) <= 16
        or not all(isinstance(v, str) and v for v in aliases)
    ):
        raise Failure(400, "Model alias required")
    store = req.app["store"]
    policy = req["key"]["policy"]
    if policy.get("allowed_models") is not None and any(
        a not in policy["allowed_models"] for a in aliases
    ):
        raise Failure(403, "Model unavailable for this key")
    with store.db() as db:
        candidates = routing.select(
            db, aliases, data.get("provider", {}), unpack, lambda r: price(req, r)
        )
    reservation = (
        max(reserve(req, row, path, data) for row, _ in candidates)
        if policy.get("budget") is not None
        else 0
    )
    rid = store.start(req["key"], aliases[0], reservation)
    req["last_candidate"] = candidates[-1][0]
    attempts = []
    for row, ref in candidates:
        try:
            with store.db() as db:
                credentials = store.vault.get(db, ref)
        except Exception:
            store.finish(rid, row["id"], 503, {}, None, attempts)
            raise Failure(503, "Credential store unavailable") from None
        response, retry = await attempt(
            req, path, data, rid, row, credentials, attempts
        )
        if not retry:
            break
    return response


def reserve(req, row, path, data):
    prices = price(req, row)
    if not prices:
        raise Failure(402, "Budget requires known pricing")
    if sum(prices.values()) == 0:
        return 0
    output = (
        0
        if path == "embeddings"
        else data.get(
            "max_completion_tokens",
            data.get("max_output_tokens", data.get("max_tokens")),
        )
    )
    if type(output) != int or output < 0:
        raise Failure(402, "Budgeted requests require an explicit output limit")
    if path != "embeddings" and (
        not isinstance(data.get("messages", data.get("input")), (list, str))
        or any(k in data for k in ("tools", "thinking", "reasoning"))
    ):
        raise Failure(402, "Unsupported budget estimation")
    payload = data.get("messages", data.get("input"))
    if isinstance(payload, list) and any(
        not isinstance(m, str)
        and not (isinstance(m, dict) and isinstance(m.get("content"), str))
        for m in payload
    ):
        raise Failure(402, "Budgeted requests require text input")
    return (
        (len(safe_json(data).encode()) + 1024) * prices["input_per_million"]
        + output * prices["output_per_million"]
    ) / 1e6


async def attempt(req, path, data, rid, row, credentials, attempts):
    store = req.app["store"]
    prices = price(req, row)
    started = time.monotonic()
    usage = {}
    status = 500
    headers = {
        "x-codev-router-request-id": rid,
        "x-codev-router-connection": row["id"],
        "x-codev-router-attempts": str(len(attempts) + 1),
        "x-codev-router-fallback-used": "true" if attempts else "false",
    }
    stream = None
    try:
        result = await req.app["invoke"](path, row, credentials, data)
        if data.get("stream"):
            stream = web.StreamResponse(
                headers={
                    **headers,
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                }
            )
            async for part in result:
                if isinstance(part, (bytes, str)):
                    packet = part.encode() if isinstance(part, str) else part
                    for line in packet.splitlines():
                        if line.startswith(b"data:") and line[5:].strip() != b"[DONE]":
                            event = json.loads(line[5:])
                            if isinstance(event, dict):
                                usage.update(
                                    event.get("usage")
                                    or event.get("message", {}).get("usage")
                                    or {}
                                )
                else:
                    event = plain(part)
                    usage.update(
                        event.get("usage")
                        or (event.get("response") or {}).get("usage")
                        or {}
                    )
                    prefix = (
                        "event: " + event["type"] + "\n"
                        if path != "chat/completions" and event.get("type")
                        else ""
                    )
                    packet = (prefix + "data: " + safe_json(event) + "\n\n").encode()
                if not stream.prepared:
                    await stream.prepare(req)
                await stream.write(packet)
            if not stream.prepared:
                await stream.prepare(req)
            if path == "chat/completions":
                await stream.write(b"data: [DONE]\n\n")
            await stream.write_eof()
            status = 200
            return stream, False
        output = plain(result)
        usage = output.get("usage") or {}
        total = cost(prices, usage)
        if total is not None:
            headers["x-codev-router-cost"] = str(total)
        status = 200
        return web.json_response(output, headers=headers), False
    except Exception as exc:
        failed = public_error(exc)
        status = failed.code
        failed.metadata.update(connection_id=row["id"], provider=row["provider"])
        if stream is not None and stream.prepared:
            await stream.write(
                (
                    "event: error\ndata: " + safe_json(error_data(failed)) + "\n\n"
                ).encode()
            )
            return stream, False
        return web.json_response(
            error_data(failed), headers=headers, status=status
        ), status in (408, 429, 502, 503)
    finally:
        latency = time.monotonic() - started
        attempts.append(
            {
                "connection_id": row["id"],
                "status": status,
                "duration_ms": int(latency * 1000),
            }
        )
        routing.sample(store, row["id"], status, latency, usage)
        store.finish(
            rid,
            row["id"],
            status,
            usage,
            cost(prices, usage),
            attempts,
            final=status == 200
            or row is req.get("last_candidate")
            or status not in (408, 429, 502, 503)
            or stream is not None
            and stream.prepared,
        )


async def accounting(req):
    key = req["key"]
    with req.app["store"].db() as db:
        if req.path == "/v1/key":
            row = db.execute(
                "SELECT count(*) requests,sum(cost) cost,coalesce(sum(amount),0) held FROM requests LEFT JOIN budget_holds ON requests.id=budget_holds.request_id WHERE key_id=?",
                (key["id"],),
            ).fetchone()
            return web.json_response(
                {"id": key["id"], "policy": key["policy"], "usage": dict(row)}
            )
        if req.path == "/admin/usage":
            rows = db.execute(
                "SELECT model,count(*) AS requests,sum(cost) AS cost FROM requests GROUP BY model"
            )
            return web.json_response({"usage": {r["model"]: dict(r) for r in rows}})
        if req.path == "/admin/logs":
            q = "%" + req.query.get("q", "") + "%"
            rows = db.execute(
                "SELECT id,model,connection,status,started,cost FROM requests WHERE id LIKE ? OR model LIKE ? ORDER BY started DESC LIMIT 200",
                (q, q),
            )
            return web.json_response({"data": [dict(r) for r in rows]})
        row = db.execute(
            "SELECT * FROM requests WHERE id=?", (req.query.get("id"),)
        ).fetchone()
        if not row or row["key_id"] != key["id"] and key["role"] != "admin":
            raise Failure(404, "Unknown generation")
        return web.json_response(
            dict(
                id=row["id"],
                model=row["model"],
                status=row["status"],
                connection_id=row["connection"],
                duration_ms=int(
                    1000 * ((row["finished"] or time.time()) - row["started"])
                ),
                cost=row["cost"],
                usage=json.loads(row["usage"] or "{}"),
                native_usage=json.loads(row["usage"] or "{}"),
                attempts=json.loads(row["attempts"] or "[]"),
                fallback_used=len(json.loads(row["attempts"] or "[]")) > 1,
            )
        )


async def health(req):
    with req.app["store"].db() as db:
        db.execute("SELECT id FROM connections LIMIT 1").fetchone()
    return web.json_response({"status": "ok"})


TASK_TRANSITIONS = {
    "running": ("queued",),
    "completed": ("running",),
    "failed": ("running",),
    "canceled": ("queued", "running"),
}


PROJECTS = Path("/Volumes/Data/Projects")

TASK_QUERY = """SELECT t.id,t.state,d.agent_id,d.choice_reason,r.held AS slot_held,r.result,r.error
                FROM tasks t LEFT JOIN task_dispatch d ON d.task_id=t.id LEFT JOIN task_runs r ON r.task_id=t.id"""


def task_requirements(data):
    if set(data) - {"agent", "agent_id", "directory", "required_capabilities", "prompt"}:
        raise Failure(400, "Unknown task field")
    if "agent" in data and "agent_id" in data:
        raise Failure(400, "Specify one agent selector")
    for field in ("agent", "agent_id", "directory", "prompt"):
        if field in data and (not isinstance(data[field], str) or not data[field].strip()
                              or "\x00" in data[field]):
            raise Failure(400, "Invalid " + field)
    if "directory" in data and not Path(data["directory"]).is_absolute():
        raise Failure(400, "Task directory must be absolute")
    tags = data.get("required_capabilities", [])
    if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
        raise Failure(400, "Invalid required_capabilities")
    return data


def reserve_agent(db, task_id, policy):
    record = db.execute("SELECT requirements FROM task_dispatch WHERE task_id=?", (task_id,)).fetchone()
    needs = json.loads(record[0]) if record else {}
    if not needs.get("prompt") or not needs.get("directory"):
        raise Failure(409, "Executable tasks require a prompt and directory")
    try:
        path = Path(needs["directory"])
        project = path.relative_to(PROJECTS).parts[0]
        project_root = (PROJECTS / project).resolve(strict=True)
        directory = path.resolve(strict=True)
        if (project.startswith(".") or project_root.name != project or PROJECTS not in project_root.parents
                or not directory.is_relative_to(project_root) or not directory.is_dir()):
            raise ValueError()
    except (IndexError, OSError, ValueError, RuntimeError):
        raise Failure(409, "Invalid task project directory") from None
    tiers = ("free", "low", "medium", "high", "unknown")
    candidates = []
    allowed = policy.get("allowed_models")
    for row in db.execute("SELECT * FROM connections WHERE type='agent' AND enabled=1 AND provider!='ssh-codex'"):
        cid, name = row["id"], row["name"]
        if needs.get("agent", name) != name or needs.get("agent_id", cid) != cid:
            continue
        if allowed is not None and name not in allowed:
            continue
        if row["provider"] != "mac-codex" or name.casefold() not in ("mac-codex", "dev-codex"):
            continue
        config = json.loads(row["config"])
        settings = agent_settings(row["provider"], config)
        if not set(needs.get("required_capabilities", [])).issubset(settings["capabilities"]):
            continue
        if directory is not None:
            for root in settings["allowed_directories"]:
                try:
                    allowed_root = Path(root).resolve(strict=True)
                    if directory.is_relative_to(allowed_root):
                        break
                except (OSError, RuntimeError):
                    continue
            else:
                continue
        if routing.metrics(db, cid)["status"] != "healthy":
            continue
        busy = db.execute("""SELECT count(*) FROM task_dispatch d JOIN tasks t ON t.id=d.task_id
                             JOIN task_runs r ON r.task_id=t.id WHERE d.agent_id=? AND r.held=1""", (cid,)).fetchone()[0]
        if busy < settings["max_concurrency"]:
            candidates.append((tiers.index(settings["cost_tier"]), busy, cid, name, config, str(allowed_root)))
    if not candidates:
        raise Failure(409, "No eligible executable agent (tasks support Mac-CodeX and Dev-CodeX only)")
    cost, busy, cid, name, config, allowed_root = min(candidates)
    mode = "Requested agent" if "agent" in needs or "agent_id" in needs else "Ranked by cost, load, then ID"
    reason = f"{mode}: cost={tiers[cost]}, running={busy}, id={cid}"
    db.execute("""INSERT INTO task_dispatch(task_id,requirements,agent_id,choice_reason)
                  VALUES(?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET
                  agent_id=excluded.agent_id,choice_reason=excluded.choice_reason""",
               (task_id, safe_json(needs), cid, reason))

    return dict(project=project, task_cwd=str(directory), allowed_root=allowed_root,
                cli_path=config.get("cli_path"), model_override=config.get("model"),
                reasoning_effort=config.get("reasoning_effort")), cid, name, needs["prompt"]


async def execute_task(app, task_id, row, cid, prompt, rid):
    state, status, result, error = "failed", 502, None, "Agent turn failed"
    try:
        reply, _ = await asyncio.wait_for(app["agent_turn"](
            row, "mac-codex", [{"role": "user", "content": prompt}], {}), 1920)
        result = reply["answer"]
        if not isinstance(result, str):
            raise ValueError("Missing answer")
        state, status, error = "completed", 200, None
    except asyncio.CancelledError:
        if app["executor_shutdown"].is_set():
            state, status, error = "failed", 503, "Router interrupted the task"
        else:
            state, status, error = "canceled", 408, "Agent turn canceled"
    except asyncio.TimeoutError:
        status, error = 504, "Agent turn timed out"
    except Failure as exc:
        status, error = exc.code, str(exc)
    except Exception:
        pass
    finally:
        store = app["store"]
        with store.db() as db:
            if db.execute("UPDATE tasks SET state=? WHERE id=? AND state='running'",
                          (state, task_id)).rowcount:
                db.execute("UPDATE task_runs SET result=?,error=?,held=? WHERE task_id=?",
                           (result if state == "completed" else None, error, int(state != "completed"), task_id))
        store.finish(rid, cid, status, {}, None, [{"connection_id": cid, "status": status}])


async def release_task_slot(req):
    if (await body(req)).get("process_stopped") is not True:
        raise Failure(400, "Confirm process_stopped before releasing capacity")
    tid = req.match_info["id"]
    if tid in req.app["turn_tasks"]:
        raise Failure(409, "Session is still active")
    with req.app["store"].db() as db:
        if not db.execute("""UPDATE task_runs SET held=0 WHERE task_id=? AND held=1 AND
                          task_id IN (SELECT id FROM tasks WHERE state IN ('failed','canceled'))""",
                          (tid,)).rowcount:
            raise Failure(409, "No terminal task slot to release")
    return web.json_response({"id": tid, "slot_held": False})


async def router_tasks(req):
    owner = req["key"]["id"]
    task_id = req.match_info.get("id")
    state = None
    if req.method == "PATCH":
        state = (await body(req)).get("state")
        if not isinstance(state, str) or state not in TASK_TRANSITIONS:
            raise Failure(400, "Invalid target state")
    elif req.match_info.get("action") == "cancel":
        state = "canceled"

    requirements = {}
    if task_id is None and req.method == "POST" and req.can_read_body:
        requirements = task_requirements(await body(req))
    with req.app["store"].db() as db:
        if task_id is None:
            if req.method in ("GET", "HEAD"):
                rows = db.execute(TASK_QUERY + " WHERE owner=? ORDER BY t.rowid", (owner,))
                return web.json_response({"data": [dict(row) for row in rows]})
            task_id = identifier()
            db.execute("INSERT INTO tasks(id,owner,state) VALUES(?,?,'queued')", (task_id, owner))
            db.execute("INSERT INTO task_dispatch(task_id,requirements) VALUES(?,?)",
                       (task_id, safe_json(requirements)))
            return web.json_response({"id": task_id, "state": "queued"}, status=201)

        if state is not None:
            db.execute("BEGIN IMMEDIATE")
        row = db.execute(TASK_QUERY + " WHERE t.id=? AND owner=?", (task_id, owner)).fetchone()
        if row is None:
            raise Failure(404, "Unknown task")
        if state is None:
            return web.json_response(dict(row))
        if row["state"] != state:
            if row["state"] not in TASK_TRANSITIONS[state]:
                raise Failure(409, "Invalid task transition")
            if state == "running":
                policy = req["key"]["policy"]
                context, cid, name, prompt = reserve_agent(db, task_id, policy)
                if policy.get("budget") is not None:
                    raise Failure(402, "Agent billing unavailable")
                rid = req.app["store"].start(req["key"], name, transaction=db)
                db.execute("INSERT INTO task_runs(task_id,request_id,held) VALUES(?,?,1)", (task_id, rid))
            elif state in ("completed", "failed"):
                raise Failure(409, "Only the executor can finish a task")
            elif row["state"] == "running":
                db.execute("UPDATE task_runs SET error='Agent turn canceled' WHERE task_id=?", (task_id,))
                active = req.app["turn_tasks"].get(task_id)
                if active:
                    active.cancel()
            db.execute("UPDATE tasks SET state=? WHERE id=?", (state, task_id))
            if state == "running":
                db.commit()
                active = asyncio.create_task(execute_task(req.app, task_id, context, cid, prompt, rid))
                turns = req.app["turn_tasks"]
                turns[task_id] = active
                active.add_done_callback(lambda _: turns.pop(task_id, None))
        return web.json_response(dict(db.execute(TASK_QUERY + " WHERE t.id=?", (task_id,)).fetchone()))


async def task_status(req):
    from tasks import database, snapshot
    def read():
        with database() as db:
            return snapshot(db)
    return web.json_response(await asyncio.to_thread(read))


def application(directory, provider=invoke):
    app = web.Application(middlewares=[guard], client_max_size=8 * 1024 * 1024)
    config_file = Path(directory) / "config.json"
    config = json.loads(config_file.read_text()) if config_file.exists() else {}
    app["interval"] = max(10, int(config.get("health_interval_seconds", 300)))
    app.cleanup_ctx.extend([sessions.lifecycle, monitor])
    app["turn_tasks"] = {}
    app["executor_shutdown"] = asyncio.Event()
    app["agent_turn"] = sessions.native_turn
    for method, path in (
        ("GET", "/v1/sessions"),
        ("POST", "/v1/sessions"),
        ("GET", "/v1/sessions/{id}/{action:events}"),
        ("POST", "/v1/sessions/{id}/{action:messages|resume|cancel|approvals}"),
    ):
        app.router.add_route(method, path, sessions.handle)
    app.router.add_get("/v1/tasks", router_tasks)
    app.router.add_post("/v1/tasks", router_tasks)
    app.router.add_get("/v1/tasks/{id}", router_tasks)
    app.router.add_patch("/v1/tasks/{id}", router_tasks)
    app.router.add_post("/v1/tasks/{id}/{action:cancel}", router_tasks)
    app["store"] = Store(directory)
    with app["store"].db() as db:
        db.executescript(routing.SCHEMA)
    app["invoke"] = provider
    prices = Path(directory) / "pricing.json"
    app["prices"] = json.loads(
        (
            prices if prices.exists() else Path(__file__).with_name("pricing.json")
        ).read_text()
    )
    for path in ("chat/completions", "messages", "responses", "embeddings"):
        app.router.add_post("/v1/" + path, inference)
    for path in ("key", "generation"):
        app.router.add_get("/v1/" + path, accounting)
    app.router.add_get("/v1/models", catalog)
    for path, methods in (
        ("/admin/routes", ("GET", "POST")),
        ("/admin/routes/{id}", ("GET", "PATCH", "DELETE")),
    ):
        for method in methods:
            app.router.add_route(method, path, routing.routes)
    app.router.add_post("/admin/tasks/{id}/release", release_task_slot)
    app.router.add_get("/admin/agents", agents)
    app.router.add_get("/admin/logs", accounting)
    if sys.platform == "darwin" and Path(directory).resolve() == Path.home() / "Library/Application Support/CodeVRouter":
        app.router.add_get("/admin/tasks", task_status)
    app.router.add_get("/admin/usage", accounting)
    app.router.add_get("/admin/keys/{id}", keys)
    app.router.add_patch("/admin/keys/{id}", keys)
    for prefix, handler in (("connections", connections), ("keys", keys)):
        base = "/admin/" + prefix
        app.router.add_get(base, handler)
        app.router.add_post(base, handler)
        app.router.add_delete(base + "/{id}", handler)
    app.router.add_get("/admin/connections/{id}", connections)
    app.router.add_patch("/admin/connections/{id}", connections)
    app.router.add_post("/admin/connections/{id}/test", diagnostics)
    for path in ("/health/upstreams", "/v1/providers", "/v1/models/{id:.+}/endpoints"):
        app.router.add_get(path, diagnostics)
    for name in ("liveliness", "readiness"):
        app.router.add_get("/health/" + name, health)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init", "serve"])
    parser.add_argument(
        "--data",
        type=Path,
        default=Path.home()
        / (
            ".codetube/router"
            if sys.platform != "darwin"
            else "Library/Application Support/CodeVRouter"
        ),
    )
    parser.add_argument("--port", type=int, default=4141)
    parser.add_argument("--desktop", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "init":
        print(Store(args.data).key({"role": "admin"}, bootstrap=True)["key"])
    else:

        async def serve():
            runner = web.AppRunner(application(args.data), access_log=None)
            await runner.setup()
            try:
                await web.TCPSite(runner, "127.0.0.1", args.port).start()
                if args.desktop:
                    await web.UnixSite(runner, str(args.data / "desktop.sock")).start()
                await asyncio.Event().wait()
            finally:
                await runner.cleanup()

        asyncio.run(serve())
