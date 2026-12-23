import json
import logging
import os
from urllib.parse import urlsplit

from storage import Failure

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
os.environ.setdefault("LITELLM_TELEMETRY", "False")
import litellm

litellm.suppress_debug_info = True
litellm.turn_off_message_logging = True
for name in (
    "LiteLLM",
    "LiteLLM Router",
    "LiteLLM Proxy",
    "httpx",
    "httpcore",
    "openai",
):
    logging.getLogger(name).disabled = True

PROVIDERS = {
    "openai": "openai",
    "openai-compatible": "openai",
    "openrouter": "openrouter",
    "anthropic": "anthropic",
    "gemini": "gemini",
    "vertex": "vertex_ai",
    "azure-openai": "azure",
    "bedrock": "bedrock",
}
AGENTS = {"mac-codex", "local", "mac-chatgpt", "mac-claude", "github-copilot", "agy"}
FIELDS = {
    "chat/completions": "messages stream temperature top_p max_tokens max_completion_tokens tools tool_choice response_format stop reasoning_effort stream_options",
    "messages": "messages system stream max_tokens tools tool_choice thinking temperature top_p stop_sequences",
    "responses": "input instructions stream max_output_tokens temperature top_p tools tool_choice reasoning text",
    "embeddings": "input dimensions encoding_format",
}
CONFIG = {
    "model",
    "base_url",
    "api_version",
    "project_id",
    "region",
    "anthropic_version",
    "site_url",
    "app_title",
    "organization",
    "project",
    "role_arn",
    "pricing",
    "context_length",
    "capabilities",
}
SECRETS = {
    "api_key",
    "service_account_json",
    "access_key_id",
    "secret_access_key",
    "session_token",
    "tenant_id",
    "client_id",
    "client_secret",
}


def agent_settings(provider, config):
    defaults = dict(transport="acp" if provider == "github-copilot" else "cli",
                    launch_args=[], capabilities=[], allowed_directories=[],
                    max_concurrency=1, cost_tier="unknown", health_check="adapter")
    return {field: config.get(field, value) for field, value in defaults.items()}


def validate_connection(row):
    config = row["config"]
    if (
        not isinstance(row["name"], str)
        or not row["name"].strip()
        or len(row["name"]) > 128
    ):
        raise Failure(400, "Invalid connection name")
    if not isinstance(config, dict) or type(row["enabled"]) is not bool:
        raise Failure(400, "Invalid connection settings")
    if row["type"] == "agent":
        settings = agent_settings(row["provider"], config)
        allowed = {"cli_path", *settings}
        if settings["transport"] not in ("cli", "acp", "ssh"):
            raise Failure(400, "Invalid agent transport")
        for field in ("launch_args", "capabilities", "allowed_directories"):
            values = settings[field]
            if not isinstance(values, list) or not all(
                isinstance(v, str) and "\x00" not in v and (field == "launch_args" or v.strip())
                for v in values
            ):
                raise Failure(400, "Expected a string array for " + field)
        if any(not os.path.isabs(v) for v in settings["allowed_directories"]):
            raise Failure(400, "Expected absolute allowed directories")
        if type(settings["max_concurrency"]) is not int or settings["max_concurrency"] < 1:
            raise Failure(400, "Expected positive max_concurrency")
        if settings["cost_tier"] not in ("unknown", "free", "low", "medium", "high"):
            raise Failure(400, "Invalid cost tier")
        if settings["health_check"] not in ("adapter", "executable"):
            raise Failure(400, "Invalid agent health check")
        if settings["health_check"] == "executable" and not config.get("cli_path"):
            raise Failure(400, "Executable health check requires cli_path")
        if row["provider"] == "mac-codex":
            allowed.update(("model", "reasoning_effort"))
            model = config.get("model", "default")
            if not isinstance(model, str) or not model.strip() or model.startswith("-") or "\x00" in model:
                raise Failure(400, "Invalid Codex model")
            if config.get("reasoning_effort", "medium") not in ("none", "minimal", "low", "medium", "high", "xhigh"):
                raise Failure(400, "Invalid Codex reasoning effort")
        if row["provider"] not in AGENTS or set(config) - allowed:
            raise Failure(400, "Unknown Agent adapter or setting")
        path = config.get("cli_path")
        if path is not None and (
            not isinstance(path, str)
            or not path.startswith("/")
            or "\x00" in path
        ):
            raise Failure(400, "Expected absolute Agent executable path")
        return
    if (
        row["type"] != "model"
        or row["provider"] not in PROVIDERS
        or set(config) - CONFIG
    ):
        raise Failure(400, "Unknown model adapter or setting")
    if not isinstance(config.get("model"), str) or not config["model"].strip():
        raise Failure(400, "Upstream model required")
    if row["provider"] in ("azure-openai", "openai-compatible") and not config.get(
        "base_url"
    ):
        raise Failure(400, "Upstream address required")
    if "base_url" in config:
        url = urlsplit(config["base_url"])
        if (
            not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or not (
                url.scheme == "https"
                or url.scheme == "http"
                and url.hostname in ("localhost", "127.0.0.1", "::1")
            )
        ):
            raise Failure(400, "Use HTTPS or a loopback HTTP address")
    prices = config.get("pricing")
    if prices is not None and (
        not isinstance(prices, dict)
        or set(prices) != {"input_per_million", "output_per_million"}
        or not all(type(v) in (float, int) and 0 <= v < 1e8 for v in prices.values())
    ):
        raise Failure(400, "Invalid price per million tokens")


def arguments(row, credentials):
    provider = row["provider"]
    config = row["config"]
    args = {
        "model": PROVIDERS[provider] + "/" + config["model"],
        "num_retries": 0,
        "timeout": 90,
    }
    names = {
        "base_url": "api_base",
        "region": "aws_region_name" if provider == "bedrock" else "vertex_location",
        "project_id": "vertex_project",
        "service_account_json": "vertex_credentials",
        "access_key_id": "aws_access_key_id",
        "secret_access_key": "aws_secret_access_key",
        "session_token": "aws_session_token",
        "role_arn": "aws_role_name",
        "project": "openai_project",
    }
    header_fields = {
        "openai": {"organization": "OpenAI-Organization", "project": "OpenAI-Project"},
        "anthropic": {"anthropic_version": "anthropic-version"},
        "openrouter": {"site_url": "HTTP-Referer", "app_title": "X-OpenRouter-Title"},
    }.get(provider, {})
    for key, value in {**config, **credentials}.items():
        if key in header_fields:
            args.setdefault("extra_headers", {})[header_fields[key]] = value
        elif key not in ("model", "pricing", "context_length", "capabilities"):
            args[names.get(key, key)] = value
    if config.get("role_arn"):
        args["aws_session_name"] = "CodeVRouter"
    if provider == "openai-compatible":
        args.setdefault("api_key", "local")
    return args


async def compatible(path, args, config, credentials):
    import aiohttp

    headers = {}
    if credentials.get("api_key"):
        headers["Authorization"] = "Bearer " + credentials["api_key"]
    url = config["base_url"].rstrip("/") + "/" + path
    client = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90))
    try:
        response = await client.post(
            url,
            json={**args, "model": config["model"]},
            headers=headers,
            allow_redirects=False,
        )
        if response.status >= 300:
            status = response.status
            raise Failure(
                status if status in (400, 408, 429) else 502,
                "Upstream request failed",
                upstream_status=status,
            )
        if not args.get("stream"):
            value = await response.json()
            if not isinstance(value, dict) or "error" in value:
                raise Failure(502, "Invalid upstream response")
            await client.close()
            return value

        async def events():
            try:
                async for line in response.content:
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        break
                    event = json.loads(data)
                    if "error" in event:
                        raise Failure(502, "Upstream stream failed")
                    yield event
            finally:
                await client.close()

        return events()
    except BaseException:
        await client.close()
        raise


async def invoke(path, row, credentials, body):
    allowed = FIELDS[path].split()
    unknown = set(body) - set(allowed) - {"model", "models", "provider"}
    if unknown:
        raise Failure(400, "Unsupported inference field")
    required = "input" if path in ("embeddings", "responses") else "messages"
    if required not in body:
        raise Failure(400, "Missing " + required)
    if not isinstance(body.get("stream", False), bool):
        raise Failure(400, "Invalid stream flag")
    args = {k: body[k] for k in allowed if k in body}
    if row["provider"] == "openai-compatible" and path != "messages":
        return await compatible(path, args, row["config"], credentials)
    args.update(arguments(row, credentials))
    funcs = {
        "chat/completions": litellm.acompletion,
        "responses": litellm.aresponses,
        "messages": litellm.anthropic_messages,
        "embeddings": litellm.aembedding,
    }
    return await funcs[path](**args)


def plain(result):
    if isinstance(result, dict):
        return result
    return result.model_dump(mode="json", exclude_none=True)


def public_error(exc):
    if isinstance(exc, Failure):
        return exc
    status = getattr(exc, "status_code", None)
    code = (
        status
        if status in (400, 408, 429)
        else 408
        if isinstance(exc, TimeoutError)
        else 502
    )
    return Failure(
        code,
        "Upstream authentication failed (HTTP 401), please check the connected API Key" if status == 401 else "Upstream request failed",
        upstream_status=status if isinstance(status, int) else None,
    )
