# CodeV Router 4.8.124

CodeV Router is a local-first gateway that connects CodeV and external clients to native AI agents and model APIs. One endpoint provides connection routing, authenticated access, session management, task dispatch and asynchronous execution, health checks and usage accounting.

## Architecture

```mermaid
flowchart TD
    CD[Claude Desktop] --> MCP[MCP Bridge 1.1.0]
    MCP -->|Mac-CodeX scoped key| R[CodeV Router 4.8.124]
    CV[CodeV Desktop · Chat / Watcher / Operator] -->|Private Unix socket| R
    API[API Clients] -->|Loopback HTTP · Client Key| R
    R --- SEC[Access control · Model scope · RPM · Budget]
    R --- DB[(SQLite · Keychain / Encrypted Vault)]
    R --> S[Session API]
    R --> T[Task API]
    R --> M[Model API]
    S --> SM[Session manager · SSE · Resume · Cancel]
    T --> Q[Task state · Create / Start / Poll / Cancel]
    Q --> D[Agent dispatcher]
    D --> E[Capability · Directory · Health · Capacity]
    E --> RANK[Rank by cost tier, load, then ID]
    subgraph AG[Native Agent connectors]
        CX[Mac-CodeX · Codex CLI]
        DX[Dev-CodeX · Codex CLI / Dev VM]
        CC[Mac-Claude · Claude Code CLI]
        AGY[Mac-Antigravity · Antigravity CLI]
        CP[GitHub Copilot · ACP / Other Agents]
        CX --> TOOLS[Project files · Local tools]
        DX --> TOOLS
        CC --> TOOLS
        AGY --> TOOLS
        CP -.-> TOOLS
    end
    SM --> CX & DX & CC & AGY
    SM -.-> CP
    RANK --> CX & DX
    RANK --> RES[Async run · Result / Error · Capacity slot]
    M --> LM[LiteLLM · Routing / Usage]
    subgraph MD[Model providers]
        OL[Ollama] --> GPT[gpt-oss:20b]
        CLOUD[OpenAI · Anthropic · Gemini · Vertex AI]
        EXT[Azure OpenAI · Bedrock · OpenRouter · Compatible APIs]
    end
    LM --> OL
    LM -.-> CLOUD & EXT
    classDef core fill:#073356,stroke:#4885b2,color:#e5f0ff,stroke-width:2px;
    classDef agent fill:#123e5e,stroke:#3978a5,color:#e5f0ff;
    classDef task fill:#493876,stroke:#9d86d0,color:#f3edff;
    classDef model fill:#193e3e,stroke:#4c9190,color:#e5fff6;
    classDef storage fill:#343844,stroke:#798396,color:#f1f3f6;
    class R,CV,CD,MCP,API core;
    class S,SM,CX,DX,CC,AGY,CP,TOOLS agent;
    class T,Q,D,E,RANK,RES task;
    class M,LM,OL,GPT,CLOUD,EXT model;
    class SEC,DB storage;
```

The architecture shows three API paths. Session API manages native Agent conversations, Task API creates and dispatches asynchronous execution, and Model API routes inference to local or external model providers. Dashed arrows show additional configurable providers. The Task executor currently supports Mac-CodeX and Dev-CodeX only. Agent integrations use separately authorized host CLI accounts. The model API can run independently from CodeV Desktop.

### 4.8.124 changes

- Agent registry lists transport, launch arguments, capabilities, allowed directories, cost tier, concurrency limits and health check settings.
- Task dispatch checks key scope, Agent eligibility, required capabilities, allowed project directories, health and available concurrency. Automatic selection ranks eligible Agents by cost tier, active load and ID.
- Task state progresses from `queued` to `running` and then `completed`, `failed` or `canceled`. The executor records results, errors and usage. Failed or canceled tasks retain their capacity slot until an administrator confirms the process is stopped and releases it.
- MCP Bridge 1.1.0 adds `task_run`, `task_get` and `task_cancel` alongside session tools `codex_run` and `codex_poll`.

Task execution requires an Agent with an explicitly allowed directory, healthy status and available capacity. Refer to the source API and the corresponding desktop version for configuration.

## Repository contents

- `RouterSource/` — HTTP gateway, model adapters, routing and failover, credential storage, session and task APIs, Agent dispatch, desktop integration, and tests.
- `mcpb/mac-codex-router-bridge/` — Node.js MCP bridge 1.1.0 source for the Mac-CodeX session and task APIs, with asynchronous polling support. The bridge requires a dedicated client key and an explicitly configured project.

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

Native Agent sessions require the corresponding CodeV Desktop resources and authenticated CLI. By default a standalone checkout resolves the resources from the installed CodeV app, or from a compatible adjacent `DesktopSource/Resources` directory. Set `CODEV_DESKTOP_RESOURCES` to a trusted local resources directory if needed. Agent integrations and the optional desktop task service depend on the host application and its compatible environment; they are not standalone installers.

The MCP bridge uses a dedicated client key scoped to `Mac-CodeX`, and a configured project name. Its task tools additionally require an authorized absolute project directory. The bridge intentionally targets the local Router endpoint. See its `manifest.json` for configuration and tool definitions.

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
| `POST /v1/tasks` | Create a queued task |
| `PATCH /v1/tasks/{id}` | Start queued task with `{"state":"running"}` |
| `GET /v1/tasks/{id}` | Read status, result, error and capacity slot |
| `POST /v1/tasks/{id}/cancel` | Cancel task |
| `GET /admin/agents` | Agent registry and health |
| `POST /admin/tasks/{id}/release` | Release held capacity after process-stop confirmation |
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

Native session tests require compatible desktop resources and a test project environment. Protocol tests use mocked upstream responses. This source snapshot corresponds to the installed 4.8.124 Router, with a resource-discovery fallback for a separate checkout and deployment-specific identifiers removed. A personalized VM launcher and local runtime data are excluded; configure a trusted CLI on the host to enable Dev-CodeX.
