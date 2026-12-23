import asyncio
import json
import os
import time
from pathlib import Path
from urllib.parse import quote

import aiohttp
import routing
from storage import Failure


def resources():
    module = Path(__file__).resolve().parent
    if (module.parent / "connection-session.py").exists():
        return module.parent
    override = os.environ.get("CODEV_DESKTOP_RESOURCES")
    if override:
        return Path(override).expanduser()
    source = module.parent / "DesktopSource/Resources"
    if source.is_dir():
        return source
    return Path("/Applications/CodeV.app/Contents/Resources")


async def agent_probe(row):
    folder = resources()
    provider = row["provider"]
    if row["config"].get("health_check") == "executable":
        path = row["config"]["cli_path"]
        return 200 if os.path.isfile(path) and os.access(path, os.X_OK) else 503
    if provider == "local":
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as client:
            async with client.get("http://127.0.0.1:11434/api/tags", allow_redirects=False) as reply:
                if reply.status != 200:
                    return 503
                models = (await reply.json())["models"]
                return 200 if any(model.get("name") == "gpt-oss:20b" for model in models) else 503
    if provider == "agy":
        args = ["/usr/bin/python3", "-B", str(folder / "agy_peer.py")]
        payload = {"action": "health"}
    else:
        args = ["/usr/bin/python3", "-B", str(folder / "connection-session.py")]
        payload = {"action": "health", "profile": provider}
    env = os.environ.copy()
    if row["config"].get("cli_path"):
        env[
            "CODETUBE_AGY_PATH" if provider == "agy" else "CODETUBE_ROUTER_AGENT_CLI"
        ] = row["config"]["cli_path"]
    proc = await asyncio.create_subprocess_exec(
        *args,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(
            proc.communicate(json.dumps(payload).encode() if payload else None), 25
        )
        return 200 if proc.returncode == 0 else 503
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def probe(store, row, ref):
    start = time.monotonic()
    provider = row["provider"]
    try:
        if row["type"] == "agent":
            status = await agent_probe(row)
        else:
            config = row["config"]
            with store.db() as db:
                creds = store.vault.get(db, ref)
            headers = {}
            key = creds.get("api_key")
            if provider == "bedrock":
                import boto3

                kwargs = {
                    k: creds[v]
                    for k, v in (
                        ("aws_access_key_id", "access_key_id"),
                        ("aws_secret_access_key", "secret_access_key"),
                        ("aws_session_token", "session_token"),
                    )
                    if v in creds
                }

                def discover():
                    boto3.client(
                        "bedrock", region_name=config.get("region"), **kwargs
                    ).list_foundation_models()

                await asyncio.wait_for(asyncio.to_thread(discover), 15)
                status = 200
            elif provider == "vertex":
                import google.auth
                from google.auth.transport.requests import Request
                from google.oauth2.service_account import Credentials

                def token():
                    scopes = ["https://www.googleapis.com/auth/cloud-platform"]
                    cred = (
                        Credentials.from_service_account_info(
                            json.loads(creds["service_account_json"]), scopes=scopes
                        )
                        if creds.get("service_account_json")
                        else google.auth.default(scopes=scopes)[0]
                    )
                    cred.refresh(Request())
                    return cred.token

                bearer = await asyncio.to_thread(token)
                headers["Authorization"] = "Bearer " + bearer
                region = config.get("region", "us-central1")
                url = f"https://{region}-aiplatform.googleapis.com/v1/projects/{quote(config['project_id'], safe='')}/locations/{region}/models"
            elif provider == "gemini":
                url = "https://generativelanguage.googleapis.com/v1beta/models"
                headers["x-goog-api-key"] = key
            elif provider == "anthropic":
                url = "https://api.anthropic.com/v1/models"
                headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
            elif provider == "azure-openai":
                url = (
                    config["base_url"].rstrip("/")
                    + "/openai/models?api-version="
                    + quote(config.get("api_version", "2024-10-21"), safe="")
                )
                headers["api-key"] = key
            else:
                base = (
                    config.get(
                        "base_url",
                        {"openrouter": "https://openrouter.ai/api/v1"}.get(
                            provider, "https://api.openai.com/v1"
                        ),
                    ).rstrip("/")
                )
                url = base + ("/key" if base.lower() == "https://openrouter.ai/api/v1" else "/models")
                if key:
                    headers["Authorization"] = "Bearer " + key
            if provider != "bedrock":
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=10)
                ) as client:
                    async with client.get(
                        url, headers=headers, allow_redirects=False
                    ) as reply:
                        if reply.status == 401 and url.lower() == "https://openrouter.ai/api/v1/key":
                            routing.sample(store, row["id"], 401, time.monotonic() - start)
                            return 401
                        status = 200 if reply.status == 200 else 503
        if status != 200:
            raise Failure(503, "Connection probe failed")
    except Exception:
        routing.sample(store, row["id"], 503, time.monotonic() - start)
        return 503
    routing.sample(store, row["id"], 200, time.monotonic() - start)
    return 200
