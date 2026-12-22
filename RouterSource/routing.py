import json
import random
import statistics
import time

from aiohttp import web
from storage import Failure

SCHEMA = """
CREATE TABLE IF NOT EXISTS route_aliases(alias TEXT PRIMARY KEY,rule TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS health_samples(connection_id TEXT,sampled REAL,status INTEGER,latency REAL,tps REAL);
CREATE INDEX IF NOT EXISTS samples_by_connection ON health_samples(connection_id,sampled);
"""


def metrics(db, cid):
    now = time.time()
    rows = db.execute(
        "SELECT * FROM health_samples WHERE connection_id=? AND sampled>? ORDER BY sampled DESC",
        (cid, now - 86400),
    ).fetchall()
    good = [r for r in rows if r["status"] < 400]
    lat = sorted(r["latency"] for r in good)
    tripped = len(rows) >= 3 and all(r["status"] >= 400 for r in rows[:3])
    return dict(
        connection_id=cid,
        status="unknown"
        if not rows
        else "unhealthy"
        if tripped
        else "healthy"
        if rows[0]["status"] < 400
        else "degraded",
        uptime_24h=len(good) / len(rows) if rows else None,
        p50_ms=statistics.median(lat) if lat else None,
        p95_ms=lat[min(len(lat) - 1, int(0.95 * len(lat)))] if lat else None,
        last_error=next((r["status"] for r in rows if r["status"] >= 400), None),
        throughput=next((r["tps"] for r in good if r["tps"]), None),
        cooldown=bool(tripped and now - rows[0]["sampled"] < 60),
    )


def sample(store, cid, status, elapsed, usage=None):
    with store.db() as db:
        db.execute(
            "INSERT INTO health_samples VALUES(?,?,?,?,?)",
            (
                cid,
                time.time(),
                status,
                elapsed * 1000,
                (usage or {}).get("completion_tokens", 0) / max(0.001, elapsed),
            ),
        )
        db.execute("DELETE FROM health_samples WHERE sampled<?", (time.time() - 86400,))


def targets(db, alias):
    rule = db.execute(
        "SELECT rule FROM route_aliases WHERE alias=?", (alias,)
    ).fetchone()
    if rule:
        return json.loads(rule["rule"])
    row = db.execute("SELECT id FROM connections WHERE name=?", (alias,)).fetchone()
    return {
        "alias": alias,
        "strategy": "priority",
        "targets": [{"connection_id": row["id"]}] if row else [],
    }


def select(db, aliases, policy, unpack, prices):
    if not isinstance(policy, dict) or set(policy) - {
        "order",
        "only",
        "ignore",
        "sort",
        "allow_fallbacks",
    }:
        raise Failure(400, "Invalid provider policy")
    for key in ("order", "only", "ignore"):
        if key in policy and (
            not isinstance(policy[key], list)
            or not all(isinstance(v, str) for v in policy[key])
        ):
            raise Failure(400, "Invalid provider filter")
    if (
        policy.get("sort") not in (None, "price", "latency", "throughput")
        or type(policy.get("allow_fallbacks", True)) != bool
    ):
        raise Failure(400, "Invalid provider sort or fallback flag")
    candidates = []
    known = False
    for alias in aliases:
        rule = targets(db, alias)
        known = known or bool(rule["targets"])
        group = []
        for dest in rule["targets"]:
            record = db.execute(
                "SELECT * FROM connections WHERE id=? AND enabled=1",
                (dest["connection_id"],),
            ).fetchone()
            if not record:
                continue
            row = unpack(record)
            if row["type"] != "model":
                raise Failure(400, "Agent requires a session")
            provider = row["provider"]
            if (
                "only" in policy
                and provider not in policy["only"]
                or provider in policy.get("ignore", [])
            ):
                continue
            stat = metrics(db, row["id"])
            if stat["cooldown"]:
                continue
            if dest.get("upstream_model"):
                row["config"]["model"] = dest["upstream_model"]
            rate = prices(row)
            rank = dest.get("priority", 0)
            strategy = policy.get("sort") or rule.get("strategy")
            if strategy in ("price", "lowest-cost"):
                rank = sum(rate.values()) if rate else float("inf")
            if strategy in ("latency", "lowest-latency"):
                rank = stat["p50_ms"] if stat["p50_ms"] is not None else float("inf")
            if strategy == "throughput":
                rank = -(stat["throughput"] or 0)
            if strategy == "weighted":
                rank = random.expovariate(dest.get("weight", 1))
            order = policy.get("order", [])
            group.append(
                (
                    (order.index(provider) if provider in order else len(order), rank),
                    row,
                    record["ref"],
                )
            )
        group.sort(key=lambda x: x[0])
        candidates.extend((row, ref) for _, row, ref in group)
    if not candidates:
        raise Failure(
            503 if known else 404,
            "No available connection" if known else "Unknown model",
        )
    return candidates if policy.get("allow_fallbacks", True) else candidates[:1]


async def routes(req):
    store = req.app["store"]
    alias = req.match_info.get("id")
    with store.db() as db:
        if req.method == "GET":
            if alias is None:
                return web.json_response(
                    {
                        "data": [
                            json.loads(r[0])
                            for r in db.execute("SELECT rule FROM route_aliases")
                        ]
                    }
                )
            row = db.execute(
                "SELECT rule FROM route_aliases WHERE alias=?", (alias,)
            ).fetchone()
            if not row:
                raise Failure(404, "Unknown route")
            return web.json_response(json.loads(row[0]))
        if req.method == "DELETE":
            if not db.execute(
                "DELETE FROM route_aliases WHERE alias=?", (alias,)
            ).rowcount:
                raise Failure(404, "Unknown route")
            return web.json_response({"id": alias})
        rule = await req.json()
        db.execute("BEGIN IMMEDIATE")
        if req.method == "PATCH":
            old = db.execute(
                "SELECT rule FROM route_aliases WHERE alias=?", (alias,)
            ).fetchone()
            if not old:
                raise Failure(404, "Unknown route")
            rule = {**json.loads(old[0]), **rule}
        name = rule.get("alias")
        if not isinstance(name, str) or not name.strip() or alias and name != alias:
            raise Failure(400, "Invalid alias")
        if db.execute("SELECT id FROM connections WHERE name=?", (name,)).fetchone():
            raise Failure(409, "Name already used")
        if rule.get("strategy", "priority") not in (
            "priority",
            "weighted",
            "lowest-latency",
            "lowest-cost",
        ):
            raise Failure(400, "Unknown strategy")
        if (
            not isinstance(rule.get("targets"), list)
            or not 1 <= len(rule["targets"]) <= 32
        ):
            raise Failure(400, "Invalid targets")
        for target in rule["targets"]:
            row = db.execute(
                "SELECT type FROM connections WHERE id=?", (target["connection_id"],)
            ).fetchone()
            if (
                not row
                or row[0] != "model"
                or type(target.get("priority", 0)) != int
                or type(target.get("weight", 1)) not in (int, float)
                or not 0 < target.get("weight", 1) <= 10000
            ):
                raise Failure(400, "Invalid model target")
        if req.method == "POST":
            db.execute(
                "INSERT INTO route_aliases VALUES(?,?)", (name, json.dumps(rule))
            )
        else:
            db.execute(
                "UPDATE route_aliases SET rule=? WHERE alias=?",
                (json.dumps(rule), alias),
            )
        return web.json_response(rule, status=201 if req.method == "POST" else 200)
