import readline from "node:readline";

// ---------------------------------------------------------------
// 固定常量：地址、模型、后端 provider 不可配置，也不接受工具参数覆盖
// ---------------------------------------------------------------
const ROUTER_BASE = "http://127.0.0.1:4141";
const TARGET_MODEL = "Mac-CodeX";
const EXPECTED_PROVIDER = "mac-codex";

const SOFT_WAIT_MS = 45_000; // 单次工具调用最多等待时间，超过则返回 running
const STREAM_WINDOW_MS = 5 * 60 * 1000; // Rotate the subscription without ending the turn.
const PROGRESS_INTERVAL_MS = 15_000;
const KEEP_AFTER_DONE_MS = 60 * 60 * 1000;
const REQUEST_TIMEOUT_MS = 15_000;
const MAX_BACKOFF_MS = 15_000;
const MAX_OUTPUT_CHARS = 200_000;
const MAX_ERR_BODY = 500;
const PARTIAL_TAIL_CHARS = 2000;

const SUPPORTED_PROTOCOLS = ["2024-11-05", "2025-03-26", "2025-06-18"];
const SESSION_ID_RE = /^[A-Za-z0-9_-]{1,128}$/;
const TURN_ID_RE = /^[A-Za-z0-9_.-]{1,128}$/;
const PROJECT_RE = /^[A-Za-z0-9._-]+$/;

const ROUTER_KEY = process.env.ROUTER_KEY?.trim();
const ROUTER_PROJECT = process.env.ROUTER_PROJECT?.trim();

// session_id -> 最后收到的 SSE 事件 ID（断线续读）
const sessionLastEventId = new Map();
// 本进程创建或已校验过的会话
const trustedSessions = new Set();
// 正在执行一轮任务的会话
const busySessions = new Set();
// `${sessionId}:${turnId}` -> 本轮状态
const turns = new Map();

// ---------------------------------------------------------------
// 工具函数
// ---------------------------------------------------------------
function logError(msg) {
  process.stderr.write(`[mac-codex-bridge] ${msg}\n`);
}

function sendJsonRpc(payload) {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
}

function authHeaders(extra = {}) {
  return {
    Authorization: `Bearer ${ROUTER_KEY}`,
    "Content-Type": "application/json",
    ...extra,
  };
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function raceTimeout(promise, ms) {
  let timer;
  const timeout = new Promise((r) => {
    timer = setTimeout(r, ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

function clip(text, n) {
  const s = String(text ?? "");
  return s.length > n ? `${s.slice(0, n)}…(已截断)` : s;
}

async function bodyText(res) {
  return clip(await res.text().catch(() => ""), MAX_ERR_BODY);
}

function routerFetch(path, init = {}) {
  return fetch(`${ROUTER_BASE}${path}`, {
    ...init,
    signal: init.signal ?? AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  });
}

function checkConfig() {
  if (!ROUTER_KEY) {
    throw new Error("未配置 ROUTER_KEY，请在 Claude 扩展设置中填写专用 client key。");
  }
  if (!ROUTER_PROJECT) {
    throw new Error("未配置目标项目目录名（ROUTER_PROJECT）。");
  }
  if (!PROJECT_RE.test(ROUTER_PROJECT) || ROUTER_PROJECT.includes("..")) {
    throw new Error("项目名不合法：只允许字母、数字、点、下划线、连字符，且不能包含 '..'。");
  }
}

// ---------------------------------------------------------------
// 1. 核对 Router 状态与后端锁定
// ---------------------------------------------------------------
async function verifyBackend(signal) {
  checkConfig();

  let res;
  try {
    res = await routerFetch("/v1/models", { method: "GET", headers: authHeaders(), signal });
  } catch (err) {
    throw new Error(`无法连接本机 Router (${ROUTER_BASE})：${err.message}`);
  }
  if (!res.ok) {
    throw new Error(`Router /v1/models 校验失败 (HTTP ${res.status})`);
  }

  const body = await res.json().catch(() => null);
  const list = Array.isArray(body?.data) ? body.data : Array.isArray(body) ? body : [];
  const target = list.find(
    (m) => m.id === TARGET_MODEL && m.type === "agent" && m.provider === EXPECTED_PROVIDER
  );
  if (!target) {
    throw new Error(
      `未找到符合条件的后端（需 id=${TARGET_MODEL}, type=agent, provider=${EXPECTED_PROVIDER}），请检查 Router 状态或 key 权限。`
    );
  }
}

// ---------------------------------------------------------------
// 2. 会话：创建与校验
// ---------------------------------------------------------------
const PAYMENT_HINT =
  "Router 返回 402：当前 client key 配置了美元预算，请清空该 key 的美元预算限制后重试。";

async function createSession(signal) {
  const res = await routerFetch("/v1/sessions", {
    method: "POST",
    headers: authHeaders(),
    signal,
    body: JSON.stringify({ model: TARGET_MODEL, project: ROUTER_PROJECT }),
  });

  if (res.status === 402) throw new Error(PAYMENT_HINT);
  if (!res.ok) {
    throw new Error(`创建会话失败 (HTTP ${res.status}): ${await bodyText(res)}`);
  }

  const data = await res.json().catch(() => null);
  if (!data?.id || !SESSION_ID_RE.test(String(data.id))) {
    throw new Error("Router 返回的会话数据缺少合法的 id 字段。");
  }
  if (data.model !== undefined && data.model !== TARGET_MODEL) {
    throw new Error(`Router 创建的会话模型不是 ${TARGET_MODEL}（实际：${data.model}），已拒绝。`);
  }
  if (data.project !== undefined && data.project !== ROUTER_PROJECT) {
    throw new Error(`Router 创建的会话项目不是 ${ROUTER_PROJECT}（实际：${data.project}），已拒绝。`);
  }

  const id = String(data.id);
  trustedSessions.add(id);
  return id;
}

// 外部传入的 session_id：只接受本进程创建过的，或 Router 能确认 model/project 都匹配的
async function validateExistingSession(id, signal) {
  if (!SESSION_ID_RE.test(id)) {
    throw new Error("session_id 格式不合法。");
  }
  if (trustedSessions.has(id)) return;

  const refuse = () =>
    new Error("无法确认该 session_id 属于 Mac-CodeX 和当前项目（可能桥接进程已重启）。请不带 session_id 重新调用以新建会话。");

  let res;
  try {
    res = await routerFetch(`/v1/sessions/${encodeURIComponent(id)}/resume`, {
      method: "POST",
      signal,
      headers: authHeaders(),
    });
  } catch {
    throw refuse();
  }
  if (!res.ok) throw refuse();

  const data = await res.json().catch(() => null);
  if (data?.id !== id || data.model !== TARGET_MODEL || data.project !== ROUTER_PROJECT) throw refuse();
  trustedSessions.add(id);
}

// ---------------------------------------------------------------
// 3. 发送任务消息
// ---------------------------------------------------------------
async function postMessage(sessionId, content, signal) {
  const res = await routerFetch(`/v1/sessions/${encodeURIComponent(sessionId)}/messages`, {
    method: "POST",
    headers: authHeaders(),
    signal,
    body: JSON.stringify({ content }),
  });

  if (res.status === 402) throw new Error(PAYMENT_HINT);
  if (!res.ok) {
    throw new Error(`发送消息失败 (HTTP ${res.status}): ${await bodyText(res)}`);
  }

  const data = await res.json().catch(() => null);
  const turnId = data?.turn_id;
  if (typeof turnId !== "string" || !TURN_ID_RE.test(turnId)) {
    throw new Error(
      "Router 未返回合法的 turn_id，无法安全区分本轮与历史事件。消息可能已被接收，请勿直接重发，先检查 Router 日志。"
    );
  }
  return String(turnId);
}

// ---------------------------------------------------------------
// 4. 后台读取本轮 SSE 事件，累计到 entry
// ---------------------------------------------------------------
function newEntry(sessionId, turnId) {
  const entry = {
    sessionId,
    turnId,
    status: "running", // running | done | error
    text: "",
    error: null,
    events: 0,
    finishedAt: null,
    finish: null,
    finished: null,
  };
  entry.finished = new Promise((resolve) => {
    entry.finish = resolve;
  });
  return entry;
}

class FatalTurnError extends Error {}

// 读一次 SSE 连接，直到本轮 done / 流结束 / 被中断
async function consumeStream(body, entry) {
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let currentEvent = "message";
  let currentId = null;
  let dataLines = [];

  const dispatch = () => {
    if (currentId !== null) sessionLastEventId.set(entry.sessionId, currentId);
    const lines = dataLines;
    const evName = currentEvent;
    currentEvent = "message";
    currentId = null;
    dataLines = [];
    if (lines.length === 0) return;

    const rawData = lines.join("\n");
    let parsed = null;
    try {
      parsed = JSON.parse(rawData);
    } catch {
      // 非 JSON 载荷，后面按纯文本兜底
    }

    // 严格匹配：事件必须带 turn_id 且与本轮一致
    if (parsed?.turn_id !== entry.turnId) return;

    entry.events++;
    const type = parsed?.type || evName;

    if (type === "message.delta") {
      const chunk =
        parsed?.data?.text ?? parsed?.delta ?? parsed?.content ?? parsed?.text ?? (parsed === null ? rawData : "");
      entry.upstreamUnavailable = false;
      if (typeof chunk === "string") entry.text += chunk;
    } else if (type === "error") {
      const msg = parsed?.data?.message || parsed?.error?.message || parsed?.message || rawData;
      if (/超时|暂时不可用|网络中断|timed?\s*out|timeout|temporarily unavailable|connection (?:reset|refused)|network error|fetch failed|ECONN(?:RESET|REFUSED)|ETIMEDOUT/i.test(String(msg))) {
        entry.upstreamUnavailable = true;
        return;
      }
      throw new FatalTurnError("上游报告执行失败。");
    } else if (type === "done") {
      if (["failed", "cancelled", "interrupted"].includes(parsed?.data?.status)) {
        throw new FatalTurnError(`上游已确认本轮结束（${parsed.data.status}），无法继续轮询获取新结果。`);
      }
      if (typeof parsed?.content === "string" && !entry.text) entry.text = parsed.content;
      entry.status = "done";
    }
  };

  try {
    while (entry.status === "running") {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split(/\r?\n/);
      buffer = lines.pop() ?? "";

      for (const line of lines) {
        if (line === "") {
          dispatch();
          if (entry.status !== "running") return;
        } else if (line.startsWith(":")) {
          // 心跳注释行
        } else if (line.startsWith("event:")) {
          currentEvent = line.slice(6).trim();
        } else if (line.startsWith("id:")) {
          currentId = line.slice(3).trim();
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).replace(/^ /, ""));
        }
      }
    }
  } finally {
    reader.cancel().catch(() => {});
  }
}

async function runTurn(entry) {
  const { sessionId } = entry;

  let retries = 0;

  try {
    while (entry.status === "running") {
      const ac = new AbortController();
      const timer = setTimeout(() => ac.abort(), STREAM_WINDOW_MS);
      const eventsBefore = entry.events;


      try {
        const headers = authHeaders({ Accept: "text/event-stream" });
        const lastId = sessionLastEventId.get(sessionId);
        if (lastId) headers["Last-Event-ID"] = String(lastId);

        const res = await fetch(`${ROUTER_BASE}/v1/sessions/${encodeURIComponent(sessionId)}/events`, {
          method: "GET",
          headers,
          signal: ac.signal,
        });

        if (!res.ok || !res.body) {
          if ([408, 425, 429].includes(res.status) || res.status >= 500) {
            await res.body?.cancel();
          } else {
            throw new FatalTurnError(`订阅 SSE 事件流失败 (HTTP ${res.status})`);
          }
        } else {
          await consumeStream(res.body, entry);
        }
      } catch (err) {
        if (err instanceof FatalTurnError) throw err;
        // Reconnect from the last dispatched event.
      } finally {
        clearTimeout(timer);
        ac.abort(); // 确保连接被释放
      }

      if (entry.status !== "running") break;

      if (entry.events > eventsBefore) retries = 0;
      retries++;
      entry.upstreamUnavailable = true;
      await sleep(Math.min(500 * retries, MAX_BACKOFF_MS));
    }
  } catch (err) {
    entry.status = "error";
    entry.error = err.message;
  } finally {
    entry.finishedAt = Date.now();
    busySessions.delete(sessionId);
    entry.finish();
  }
}

// 定期清理已结束的轮次记录
setInterval(() => {
  const now = Date.now();
  for (const [key, e] of turns) {
    if (e.finishedAt && now - e.finishedAt > KEEP_AFTER_DONE_MS) turns.delete(key);
  }
}, 10 * 60 * 1000).unref();

// ---------------------------------------------------------------
// 5. 工具逻辑
// ---------------------------------------------------------------
function formatEntry(entry) {
  const head = `session_id: ${entry.sessionId}\nturn_id: ${entry.turnId}`;

  if (entry.status === "done") {
    const text = entry.text.trim() || "(任务已完成，无文本输出)";
    return { text: `${head}\n\n${clip(text, MAX_OUTPUT_CHARS)}`, isError: false };
  }
  if (entry.status === "error") {
    return { text: `${head}\n\n${entry.error}`, isError: true };
  }
  if (entry.upstreamUnavailable) {
    return {text: `${head}\nstatus: retryable\n上游无响应，尚未确认任务结束。请稍后使用相同 ID 再次 codex_poll，不要重发任务。`, isError:false};
  }
  const partial = entry.text.trim();
  const tail = partial.length > PARTIAL_TAIL_CHARS ? `…${partial.slice(-PARTIAL_TAIL_CHARS)}` : partial;
  return {
    text:
      `${head}\nstatus: running\n\n` +
      `Mac-CodeX 仍在执行。请调用 codex_poll（传入上面的 session_id 和 turn_id）继续获取结果，不要重新发送任务。` +
      (tail ? `\n\n已累计输出（末尾部分）：\n${tail}` : ""),
    isError: false,
  };
}

async function waitForEntry(entry, progressToken, waitMs = SOFT_WAIT_MS) {
  let n = 0;
  const pulse =
    progressToken !== undefined && progressToken !== null
      ? setInterval(() => {
          sendJsonRpc({
            jsonrpc: "2.0",
            method: "notifications/progress",
            params: { progressToken, progress: ++n, message: "Mac-CodeX 执行中" },
          });
        }, PROGRESS_INTERVAL_MS)
      : null;
  try {
    if (entry.status === "running" && !entry.upstreamUnavailable) await raceTimeout(entry.finished, Math.min(SOFT_WAIT_MS, waitMs));
  } finally {
    if (pulse) clearInterval(pulse);
  }
  return formatEntry(entry);
}

async function handleCodexRun(args, progressToken) {
  const content = args?.content;
  if (!content || typeof content !== "string" || !content.trim()) {
    throw new Error("参数 content 不能为空。");
  }

  const deadline = Date.now() + SOFT_WAIT_MS;
  const requestSignal = () =>
    AbortSignal.timeout(Math.max(0, Math.min(REQUEST_TIMEOUT_MS, deadline - Date.now())));
  await verifyBackend(requestSignal());

  const given = typeof args?.session_id === "string" ? args.session_id.trim() : "";
  let sessionId;
  if (given) {
    await validateExistingSession(given, requestSignal());
    sessionId = given;
  } else {
    sessionId = await createSession(requestSignal());
  }

  if (busySessions.has(sessionId)) {
    throw new Error("该会话上一轮仍在执行。请先用 codex_poll 取回上一轮结果，或不带 session_id 新建会话。");
  }
  busySessions.add(sessionId);

  let entry;
  try {
    const turnId = await postMessage(sessionId, content, requestSignal());
    entry = newEntry(sessionId, turnId);
    turns.set(`${sessionId}:${turnId}`, entry);
  } catch (err) {
    busySessions.delete(sessionId);
    throw err;
  }

  runTurn(entry); // 后台运行，不 await
  return waitForEntry(entry, progressToken, Math.max(0, deadline - Date.now()));
}

async function handleCodexPoll(args, progressToken) {
  const sessionId = typeof args?.session_id === "string" ? args.session_id.trim() : "";
  const turnId = typeof args?.turn_id === "string" ? args.turn_id.trim() : "";
  if (!SESSION_ID_RE.test(sessionId)) throw new Error("session_id 格式不合法。");
  if (!TURN_ID_RE.test(turnId)) throw new Error("turn_id 格式不合法。");

  const entry = turns.get(`${sessionId}:${turnId}`);
  if (!entry) {
    throw new Error("未找到该轮记录（可能桥接进程已重启或记录已过期）。请检查 Router 日志，或重新发起任务。");
  }
  return waitForEntry(entry, progressToken);
}

// ---------------------------------------------------------------
// MCP JSON-RPC 主循环（stdio）
// ---------------------------------------------------------------
async function taskRequest(method, path, payload, taskId) {
  if (!ROUTER_KEY) throw new Error("Router client key is required.");
  const res = await routerFetch(path, {
    method, headers: authHeaders(), redirect: "error",
    body: payload === undefined ? undefined : JSON.stringify(payload),
  });
  if (!res.ok) {
    const detail = await bodyText(res);
    throw new Error(JSON.stringify({ task_id: taskId, status: res.status, error: detail }));
  }
  return res.json();
}

function taskPath(id) {
  if (typeof id !== "string" || !SESSION_ID_RE.test(id)) throw new Error("Invalid task_id.");
  return `/v1/tasks/${id}`;
}

async function handleTask(name, args) {
  let output;
  if (name === "task_run") {
    const { prompt, directory } = args;
    if (typeof prompt !== "string" || !prompt.trim()) throw new Error("A nonempty prompt is required.");
    if (typeof directory !== "string" || !directory.startsWith("/")) throw new Error("An absolute directory is required.");
    const { id } = await taskRequest("POST", "/v1/tasks", { agent: TARGET_MODEL, prompt, directory });
    const { state } = await taskRequest("PATCH", taskPath(id), { state: "running" }, id);
    output = { id, state };
  } else {
    const id = args.task_id;
    const path = taskPath(id);
    if (name === "task_get") {
      const { state, result, error, slot_held } = await taskRequest("GET", path, undefined, id);
      output = { state, result: result ?? null, error: error ?? null, slot_held };
    } else {
      const { state } = await taskRequest("POST", path + "/cancel", undefined, id);
      output = { id, state, message: "A held slot stays held until an admin releases it." };
    }
  }
  return { text: JSON.stringify(output) };
}

const TOOLS = [
  {
    name: "codex_run",
    description:
      "向本机 Mac-CodeX Agent 发送任务。首次调用无需传 session_id；同一对话后续追问请回传上一轮返回的 session_id 以复用上下文。若返回 status: running，用 codex_poll 继续获取结果，不要重发任务。",
    inputSchema: {
      type: "object",
      properties: {
        content: { type: "string", description: "交给 Mac-CodeX 执行的具体任务指令" },
        session_id: { type: "string", description: "可选。同一对话中复用的会话 ID" },
      },
      required: ["content"],
    },
    annotations: { title: "Mac-CodeX 执行任务", readOnlyHint: false, openWorldHint: true },
  },
  {
    name: "codex_poll",
    description:
      "只读：使用相同 ID 轮询 running 或 retryable 的任务。需要传入 codex_run 返回的 session_id 和 turn_id，不会发送新任务。",
    inputSchema: {
      type: "object",
      properties: {
        session_id: { type: "string", description: "codex_run 返回的 session_id" },
        turn_id: { type: "string", description: "codex_run 返回的 turn_id" },
      },
      required: ["session_id", "turn_id"],
    },
    annotations: { title: "获取 Mac-CodeX 任务结果", readOnlyHint: true, openWorldHint: false },
  },
  {
    name: "task_run",
    description: "Create and dispatch a Mac-CodeX task without waiting for completion.",
    inputSchema: {
      type: "object",
      properties: { prompt: { type: "string" }, directory: { type: "string" } },
      required: ["prompt", "directory"],
    },
  },
  {
    name: "task_get",
    description: "Read the state, result, error, and slot status of a Router task.",
    inputSchema: {
      type: "object",
      properties: { task_id: { type: "string" } },
      required: ["task_id"],
    },
  },
  {
    name: "task_cancel",
    description: "Cancel a Router task. A held slot stays held until an admin releases it.",
    inputSchema: {
      type: "object",
      properties: { task_id: { type: "string" } },
      required: ["task_id"],
    },
  },
];

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on("line", async (line) => {
  if (!line.trim()) return;
  let req;
  try {
    req = JSON.parse(line);
  } catch {
    return;
  }

  const { id, method, params } = req;

  if (method === "initialize") {
    const asked = params?.protocolVersion;
    const protocolVersion = SUPPORTED_PROTOCOLS.includes(asked)
      ? asked
      : SUPPORTED_PROTOCOLS[SUPPORTED_PROTOCOLS.length - 1];
    sendJsonRpc({
      jsonrpc: "2.0",
      id,
      result: {
        protocolVersion,
        capabilities: { tools: {} },
        serverInfo: { name: "mac-codex-router-bridge", version: "1.1.0" },
      },
    });
    return;
  }

  if (method === "ping") {
    sendJsonRpc({ jsonrpc: "2.0", id, result: {} });
    return;
  }

  if (typeof method === "string" && method.startsWith("notifications/")) {
    return;
  }

  if (method === "tools/list") {
    sendJsonRpc({ jsonrpc: "2.0", id, result: { tools: TOOLS } });
    return;
  }

  if (method === "tools/call") {
    const name = params?.name;
    if (!TOOLS.some((tool) => tool.name === name)) {
      sendJsonRpc({
        jsonrpc: "2.0",
        id,
        error: { code: -32601, message: `未知工具: ${name}` },
      });
      return;
    }

    try {
      const progressToken = params?._meta?.progressToken;
      const handler = name === "codex_run" ? handleCodexRun : handleCodexPoll;
      const { text, isError } = name.startsWith("task_")
        ? await handleTask(name, params.arguments || {})
        : await handler(params.arguments || {}, progressToken);
      sendJsonRpc({
        jsonrpc: "2.0",
        id,
        result: { content: [{ type: "text", text }], ...(isError ? { isError: true } : {}) },
      });
    } catch (err) {
      sendJsonRpc({
        jsonrpc: "2.0",
        id,
        result: { isError: true, content: [{ type: "text", text: err.message }] },
      });
    }
    return;
  }

  if (id !== undefined) {
    sendJsonRpc({
      jsonrpc: "2.0",
      id,
      error: { code: -32601, message: `不支持的方法: ${method}` },
    });
  }
});

process.on("unhandledRejection", (err) => {
  logError(`unhandledRejection: ${err?.message ?? err}`);
});
