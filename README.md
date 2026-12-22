# CodeV Router

CodeV Router is a local-first gateway that connects CodeV and external clients to native AI agents and model APIs. One endpoint provides connection routing, authenticated access, session management, health checks and usage accounting.

## Architecture

```mermaid
flowchart TD
    CD[Claude Desktop] --> MCP[Mac-CodeX MCP Bridge]
    MCP -->|Mac-CodeX scoped key| R[CodeV Router]
    CV[CodeV Desktop] -->|Client / Admin Key| R
    API[API Clients] -->|Router Client Key| R
    R --- SEC[Access control · Model scope · Rate limits · Budget]
    R --> A[Agent Session API]
    R --> M[Model API / LiteLLM]
    R --- DB[(Local SQLite · Keychain / Encrypted Vault)]
    subgraph AG[Native Agent connectors]
        direction TB
        A --> CX[Mac-CodeX / Dev-CodeX]
        A --> CC[Mac-Claude]
        A --> AGY[Mac-Antigravity]
        A -.-> CP[GitHub Copilot / Other Agents]
        CX --> TOOLS[Project files · Local tools]
        CC --> TOOLS
        AGY --> TOOLS
        CP -.-> TOOLS
    end
    subgraph MD[Model providers]
        M --> OL[Ollama]
        OL --> GPT[gpt-oss:20b]
        M -.-> CLOUD[OpenAI · Anthropic · Gemini · Vertex AI]
        M -.-> EXT[Azure OpenAI · Bedrock · OpenRouter · Compatible APIs]
    end
    classDef core fill:#073356,stroke:#4885b2,color:#e5f0ff,stroke-width:2px;
    classDef agent fill:#123e5e,stroke:#3978a5,color:#e5f0ff;
    classDef model fill:#193e3e,stroke:#4c9190,color:#e5fff6;
    classDef storage fill:#343844,stroke:#798396,color:#f1f3f6;
    class R,CV,CD,MCP,API core;
    class A,CX,CC,AGY,CP,TOOLS agent;
    class M,OL,GPT,CLOUD,EXT model;
    class SEC,DB storage;
```

Solid arrows show example request paths; dashed arrows show additional configurable providers. Agent integrations use the host application's native CLI adapters and their separately authorized accounts. The model API can run independently from the desktop app. The diagram describes architecture and supported connections; no live account or machine inventory is included.

## Repository contents

- `RouterSource/` — HTTP gateway, model adapters, routing and failover, credential storage, session APIs, desktop integration, and tests.
- `mcpb/mac-codex-router-bridge/` — Node.js MCP bridge source for the Mac-CodeX session API, with asynchronous polling support. The bridge requires a dedicated client key and an explicitly configured project.

## Running the model gateway

Requires Python 3.12 and the dependencies in `RouterSource/requirements.txt`. Run the service on a trusted local machine.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r RouterSource/requirements.txt
```

Use a new private data directory outside the repository. The following initialization creates an administrator credential and captures it in the current shell without printing it.

```bash
umask 077
ROUTER_DATA="$HOME/.local/share/codev-router-data"
ROUTER_ADMIN_KEY="$(python RouterSource/server.py init --data "$ROUTER_DATA")"
# Save ROUTER_ADMIN_KEY in a trusted secret store without printing it.
python RouterSource/server.py serve --data "$ROUTER_DATA" --port 4141
```

The server listens on `127.0.0.1:4141`. To use the captured administrator credential, store it securely before starting the service and load it into a trusted client process as needed. Use the admin endpoints to add provider connections and issue scoped client keys. Keep administrator credentials restricted to administration.

Example local Ollama connection definition for `POST /admin/connections`:

```json
{
  "name": "ollama/gpt-oss-20b",
  "type": "model",
  "provider": "openai-compatible",
  "config": {
    "model": "gpt-oss:20b",
    "base_url": "http://127.0.0.1:11434/v1",
    "capabilities": ["streaming"]
  },
  "enabled": true
}
```

Issue a client key with `POST /admin/keys` and a policy such as:

```json
{"role":"client","allowed_models":["ollama/gpt-oss-20b"],"rpm":30}
```

Use the resulting client key via an environment variable in a trusted process. This example reads the model catalog without putting the key into source code or command-line arguments.

```python
import json
import os
from urllib.request import Request, urlopen

req = Request(
    "http://127.0.0.1:4141/v1/models",
    headers={"Authorization": "Bearer " + os.environ["CODEV_ROUTER_KEY"]},
)
with urlopen(req) as response:
    print(json.load(response))
```

### CodeV desktop and Agent integration

Native Agent sessions require the corresponding CodeV Desktop resources and authenticated CLI. By default a standalone checkout resolves the resources from the installed CodeV app, or from a compatible adjacent `DesktopSource/Resources` directory. Set `CODEV_DESKTOP_RESOURCES` to a trusted local resources directory if needed. Agent integrations and the optional desktop task/window services depend on the host application and its compatible environment; they are not standalone installers.

The MCP bridge uses a dedicated client key scoped to `Mac-CodeX`, and a configured project name. The bridge intentionally targets the local Router endpoint. See its `manifest.json` for configuration and tool definitions.

### API overview

| Endpoint | Purpose |
|---|---|
| `GET /v1/models` | Model and Agent catalog |
| `POST /v1/chat/completions` | OpenAI-compatible chat |
| `POST /v1/messages` | Messages API adapter |
| `POST /v1/responses` | Responses API adapter |
| `POST /v1/embeddings` | Embeddings |
| `POST /v1/sessions` | Create Agent session |
| `POST /v1/sessions/{id}/messages` | Start a session turn |
| `GET /v1/sessions/{id}/events` | Stream session events |
| `GET /v1/generation?id=…` | Request usage and routing information |
| `/admin/connections`, `/admin/routes`, `/admin/keys` | Administrator configuration |
| `GET /health/readiness` | Gateway and upstream readiness |

## Security and privacy

- The gateway binds to loopback. Keep it local; remote exposure requires a separate authenticated and encrypted access design.
- Router credentials are generated locally with cryptographic randomness. The database stores their SHA-256 digests; on macOS retrievable credentials use the login Keychain.
- Provider credentials use macOS Keychain or an AES-256-GCM vault on other systems. Protect the runtime data directory and any vault master key.
- Use scoped client keys, allowed-model policies and rate limits. Native Agents may execute commands and operate on files with the local user's permissions. Grant Agent access only to trusted clients and projects. Token-accounting budgets do not substitute for operating-system access controls.
- Keep API keys, OAuth credentials, private endpoints, request histories, database files, backups, exported keys and local configuration outside version control. See [SECURITY.md](SECURITY.md).

## Tests

```bash
python -m unittest discover -s RouterSource/tests -v
node --test mcpb/mac-codex-router-bridge/poll.test.mjs
```

Native session tests require compatible desktop resources and a test project environment. Protocol tests use mocked upstream responses. The source is provided in this private repository for development and review.
