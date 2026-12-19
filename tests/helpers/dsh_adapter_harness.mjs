// DSH adapter 测试驱动：使用真实网关 IPC + 进程内 Fake Cordis 服务验证 adapter 闭环。
// 仅用于测试，不参与生产打包；零第三方依赖。
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const adapterDir = process.env.ADAPTER_DIR;
const configPath = process.env.CONFIG_PATH;
const scenario = process.env.SCENARIO || "success";
const fakeSessionFile = process.env.FAKE_SESSION_FILE;
const resultFile = process.env.RESULT_FILE;
const loadNativePlugin = process.env.LOAD_NATIVE_PLUGIN === "1";
const agentId = process.env.AGENT_ID || "deepseek-harness";

assert.ok(adapterDir && configPath && fakeSessionFile && resultFile, "缺少测试环境变量");
const adapterUrl = pathToFileURL(path.join(adapterDir, "agent-adapter.mjs")).href;
const gatewayUrl = pathToFileURL(path.join(adapterDir, "gateway-autostart.mjs")).href;

let sessions = {};
try {
  if (fs.existsSync(fakeSessionFile)) {
    sessions = JSON.parse(fs.readFileSync(fakeSessionFile, "utf8") || "{}");
  }
} catch {
  sessions = {};
}
function persistSessions() {
  fs.writeFileSync(fakeSessionFile, JSON.stringify(sessions, null, 2) + "\n", "utf8");
}

// Fake DSH 原生工作区注册表：与真实 ctx.workspaceRegistry 的 create / get / resolveByPath / list 语义保持一致。
const workspaces = new Map();
let workspaceSeq = 0;
try {
  const preseed = process.env.FAKE_WORKSPACES_JSON;
  if (preseed) {
    const parsed = JSON.parse(preseed);
    if (Array.isArray(parsed)) {
      for (const item of parsed) {
        if (!item || typeof item !== "object") continue;
        const id = String(item.id || "").trim();
        const wsPath = String(item.path || "").trim();
        if (!id || !wsPath) continue;
        workspaces.set(id, {
          id,
          title: String(item.title || path.basename(wsPath)),
          path: wsPath,
          sessionIds: Array.isArray(item.sessionIds) ? [...item.sessionIds] : [],
        });
      }
    }
  }
} catch {
  // 预置工作区数据损坏时按空注册表处理
}

function sameWorkspacePath(a, b) {
  try {
    const left = path.resolve(String(a));
    const right = path.resolve(String(b));
    return process.platform === "win32" ? left.toLowerCase() === right.toLowerCase() : left === right;
  } catch {
    return false;
  }
}

function workspaceView(ws) {
  return {
    id: ws.id,
    title: ws.title,
    path: ws.path,
    sessionIds: [...ws.sessionIds],
  };
}

const listeners = new Map();
const cleanups = [];
function emit(name, ...args) {
  for (const entry of [...(listeners.get(name) || [])]) {
    try {
      entry.fn(...args);
    } catch (err) {
      console.error("listener error", name, err);
    }
  }
}
function subscribe(name, handler, options = {}) {
  if (!listeners.has(name)) listeners.set(name, []);
  const entry = { fn: handler, options: options || {} };
  if (options && options.prepend) listeners.get(name).unshift(entry);
  else listeners.get(name).push(entry);
  return () => {
    const arr = listeners.get(name) || [];
    const idx = arr.indexOf(entry);
    if (idx >= 0) arr.splice(idx, 1);
  };
}

// 模拟 Cordis waterfall：按注册顺序（含 prepend）串行调用监听，未认领时调用 terminal。
async function dispatchWaterfall(name, payload, terminal) {
  const entries = [...(listeners.get(name) || [])].map((entry) => entry.fn);
  let index = 0;
  const next = () => {
    const fn = entries[index++];
    if (!fn) return Promise.resolve().then(() => terminal());
    return Promise.resolve(fn(payload, next));
  };
  return next();
}

function hasListener(name) {
  return (listeners.get(name) || []).length > 0;
}

const agentStore = new Map();
const cancelledSessions = [];
const createCalls = [];

function materializeAgent(rec) {
  if (agentStore.has(rec.id)) return agentStore.get(rec.id);
  const session = {
    id: rec.id,
    header: { id: rec.id, cwd: rec.cwd },
    events: rec.events,
    ownEvents() {
      return rec.events;
    },
  };
  const agent = {
    id: rec.id,
    session,
    status: "idle",
    ctx: null,
    model: {
      selections: [],
      select(selection) {
        this.selections.push(selection);
        rec.model_selection = selection;
        persistSessions();
      },
    },
    cancel() {
      cancelledSessions.push(rec.id);
      agent.status = "idle";
    },
  };
  agentStore.set(rec.id, agent);
  return agent;
}

function pushEvent(rec, type, data) {
  const seq = rec.events.length;
  rec.events.push({ seq, time: Date.now(), type, data });
  persistSessions();
}

function appendAssistantAndComplete(rec, agent, text) {
  pushEvent(rec, "assistant/message", {
    message: { role: "assistant", content: [{ type: "text", text }] },
  });
  pushEvent(rec, "turn/end", { reason: { kind: "completed" } });
  agent.status = "idle";
  emit("agent/status", { agent, status: "idle" });
}

const services = {
  agents: {
    get(id) {
      return agentStore.get(id);
    },
    list() {
      return [...agentStore.values()];
    },
  },
  approval: {
    policyCalls: [],
    setPolicy(agent, policy) {
      this.policyCalls.push({ agentId: agent?.id || null, policy });
    },
    overrideOf() {
      return undefined;
    },
  },
  userQuestions: {
    answered: [],
    answer(agent, callId, answer) {
      this.answered.push({ agentId: agent?.id || null, callId, answer });
      return true;
    },
  },
  sessionController: {
    async create({ sessionId, cwd, workspaceId, agentPreset }) {
      createCalls.push({
        sessionId,
        cwd: cwd ?? null,
        workspaceId: workspaceId ?? null,
        agentPreset: agentPreset || null,
      });
      let effectiveCwd = cwd;
      if (workspaceId) {
        const workspace = workspaces.get(workspaceId);
        if (!workspace) throw new Error(`workspace not found: ${workspaceId}`);
        effectiveCwd = workspace.path;
        if (!workspace.sessionIds.includes(sessionId)) workspace.sessionIds.unshift(sessionId);
      }
      if (!sessions[sessionId]) {
        sessions[sessionId] = {
          id: sessionId,
          cwd: effectiveCwd,
          events: [],
          agentPreset: agentPreset || null,
        };
        persistSessions();
      } else if (effectiveCwd) {
        sessions[sessionId].cwd = effectiveCwd;
      }
      const agent = materializeAgent(sessions[sessionId]);
      return { sessionId, ...(agentPreset ? { agentPreset } : {}) };
    },
    async prompt({ requestId, sessionId, content }, signal) {
      if (signal && signal.aborted) throw new Error("aborted");
      const rec = sessions[sessionId];
      if (!rec) throw new Error("session not found");
      const agent = materializeAgent(rec);
      rec.last_request_id = requestId;
      agent.status = "running";
      emit("agent/status", { agent, status: "running" });
      pushEvent(rec, "user/message", { text: content?.[0]?.text || "" });
      if (
        scenario === "success" ||
        scenario === "restart2" ||
        scenario === "continue_existing" ||
        scenario === "delegated_policy"
      ) {
        setTimeout(() => {
          appendAssistantAndComplete(
            rec,
            agent,
            scenario === "continue_existing"
              ? "已继续执行既有会话。\n\n---\n\n📋 **任务摘要**\n已完成 DSH 既有会话续跑测试。"
              : "已完成测试任务。\n\n---\n\n📋 **任务摘要**\n已完成 DSH adapter 测试任务，结果正常。",
          );
        }, 120);
      } else if (scenario === "attachments") {
        setTimeout(() => {
          appendAssistantAndComplete(
            rec,
            agent,
            "已完成图表与报告生成，请查看：\n" +
              "![准确率曲线](artifacts/chart.png)\n" +
              "[实验报告](artifacts/report.md)\n" +
              "[凭据文件](artifacts/credentials.json)\n" +
              "[环境配置](.env)\n" +
              "[越界文件](../outside/secret.txt)",
          );
        }, 120);
      } else if (scenario === "error") {
        setTimeout(() => {
          emit("agent/error", { agent, error: { message: "模拟 DSH 执行失败" } });
          pushEvent(rec, "turn/end", { reason: { kind: "error", error: { message: "模拟 DSH 执行失败" } } });
          agent.status = "idle";
          emit("agent/status", { agent, status: "idle" });
        }, 120);
      } else if (scenario === "restart1" || scenario === "cancel") {
        // 保持 running，等待重启或外部取消
      }
      return { accepted: true };
    },
    cancel({ sessionId }) {
      const agent = agentStore.get(sessionId);
      cancelledSessions.push(sessionId);
      if (agent) {
        agent.status = "idle";
        emit("agent/status", { agent, status: "idle" });
      }
      return { accepted: true };
    },
    async resolveAgent(sessionId) {
      const rec = sessions[sessionId];
      if (!rec) return { error: { code: "session/not-found", message: "session not found" } };
      return { agent: materializeAgent(rec) };
    },
  },
  workspaceRegistry: {
    list() {
      return [...workspaces.values()].map(workspaceView);
    },
    get(id) {
      return workspaces.get(String(id));
    },
    async resolveByPath(wsPath) {
      for (const workspace of workspaces.values()) {
        if (sameWorkspacePath(workspace.path, wsPath)) return workspace;
      }
      return undefined;
    },
    async create(wsPath, title) {
      for (const workspace of workspaces.values()) {
        if (sameWorkspacePath(workspace.path, wsPath)) return workspace;
      }
      const resolved = path.resolve(String(wsPath));
      const id = `ws-${++workspaceSeq}-${Date.now().toString(36)}`;
      const workspace = {
        id,
        title: String(title || "").trim() || path.basename(resolved),
        path: resolved,
        sessionIds: [],
      };
      workspaces.set(id, workspace);
      return workspace;
    },
  },
};

function makeCtx(extra = {}) {
  const effectFn = (fn) => {
    const cleanup = fn();
    if (typeof cleanup === "function") cleanups.push(cleanup);
    return cleanup;
  };
  const injectFn = (deps, cb, ownerCtx) => {
    if (deps.includes("systemPrompt")) {
      return () => {};
    }
    const child = {
      ...ownerCtx,
      _services: services,
    };
    const available = deps.every((dep) => {
      if (dep === "agents" || dep === "sessionController") return true;
      return Object.prototype.hasOwnProperty.call(services, dep);
    });
    if (!available) return () => {};
    for (const dep of deps) {
      if (dep === "agents") child.agents = services.agents;
      else if (dep === "sessionController") child.sessionController = services.sessionController;
      else child[dep] = services[dep];
    }
    cb(child);
    return () => {};
  };
  const rootCtx = {
    logger: () => ({ info: () => {}, warn: () => {} }),
    ...extra,
    on(name, handler, options) {
      return subscribe(name, handler, options);
    },
    effect: effectFn,
    inject: (deps, cb) => injectFn(deps, cb, rootCtx),
  };
  rootCtx.inject = (deps, cb) => {
    if (deps.includes("agents") && deps.includes("sessionController")) {
      const svcCtx = {
        agents: services.agents,
        sessionController: services.sessionController,
        on: (name, handler, options) => subscribe(name, handler, options),
        effect: effectFn,
        inject: (innerDeps, innerCb) => {
          const child = {
            ...svcCtx,
          };
          for (const dep of innerDeps) {
            if (dep === "agents") child.agents = services.agents;
            else if (dep === "sessionController") child.sessionController = services.sessionController;
            else if (Object.prototype.hasOwnProperty.call(services, dep)) child[dep] = services[dep];
            else return () => {};
          }
          innerCb(child);
          return () => {};
        },
      };
      cb(svcCtx);
      return () => {};
    }
    return injectFn(deps, cb, rootCtx);
  };
  const ctx = {
    logger: () => ({ info: () => {}, warn: () => {} }),
    ...extra,
    on: rootCtx.on,
    effect: rootCtx.effect,
    inject: rootCtx.inject,
  };
  return ctx;
}

function readMapping() {
  const mapFile = path.join(adapterDir, "task-sessions.json");
  try {
    return JSON.parse(fs.readFileSync(mapFile, "utf8") || "{}");
  } catch {
    return { tasks: {} };
  }
}

function writeResult(payload) {
  fs.writeFileSync(resultFile, JSON.stringify(payload, null, 2) + "\n", "utf8");
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitUntil(predicate, timeoutMs = 15000, label = "condition") {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await sleep(80);
  }
  throw new Error(`timeout waiting for ${label}`);
}

const adapterPlugin = await import(adapterUrl);
let extraAdapterConfig = {};
try {
  if (process.env.ADAPTER_CONFIG_JSON) {
    const parsed = JSON.parse(process.env.ADAPTER_CONFIG_JSON);
    if (parsed && typeof parsed === "object") extraAdapterConfig = parsed;
  }
} catch {
  extraAdapterConfig = {};
}
const adapterHandle = adapterPlugin.apply(makeCtx(), {
  configPath,
  agentId,
  pollWaitSeconds: 0.2,
  heartbeatSeconds: 1,
  taskStatusPollSeconds: 0.2,
  maxConcurrentTasks: 2,
  ...extraAdapterConfig,
});

let nativeHandle = null;
let nativeCtx = null;
if (loadNativePlugin) {
  const gatewayPlugin = await import(gatewayUrl);
  nativeCtx = makeCtx();
  nativeHandle = gatewayPlugin.apply(nativeCtx, {
    configPath,
    autoNotifyCompletion: true,
    injectSummaryPrompt: false,
  });
  if (nativeHandle && typeof nativeHandle.ready === "function") {
    await nativeHandle.ready();
  }
}

let outcome = "ok";
let errorMessage = null;
let interactionResult = null;
let interactionError = null;
let continuedAnswers = [];
try {
  if (
    scenario === "success" ||
    scenario === "restart2" ||
    scenario === "continue_existing" ||
    scenario === "delegated_policy" ||
    scenario === "attachments"
  ) {
    await waitUntil(() => {
      const map = readMapping();
      const entries = Object.values(map.tasks || {});
      return entries.some((e) => e.status === "completed") && adapterHandle.state.active.size === 0;
    }, 15000, "task completed");
  } else if (scenario === "error") {
    await waitUntil(() => {
      const map = readMapping();
      const entries = Object.values(map.tasks || {});
      return entries.some((e) => e.status === "failed") && adapterHandle.state.active.size === 0;
    }, 15000, "task failed");
  } else if (scenario === "restart1") {
    await waitUntil(() => {
      const map = readMapping();
      const entries = Object.values(map.tasks || {});
      return entries.some((e) => e.status === "active" && e.phase === "running");
    }, 10000, "task running before restart");
    await sleep(200);
  } else if (scenario === "cancel") {
    await waitUntil(() => {
      const map = readMapping();
      const entries = Object.values(map.tasks || {});
      return entries.some((e) => e.status === "cancelled") && adapterHandle.state.active.size === 0;
    }, 15000, "task cancelled");
  } else if (scenario === "approval") {
    await waitUntil(() => hasListener("approval/request"), 5000, "approval listener");
    const sid = "dsh-human-approval-session";
    if (!sessions[sid]) {
      sessions[sid] = {
        id: sid,
        cwd: process.env.WORKSPACE || "",
        events: [],
      };
      persistSessions();
    }
    const agent = materializeAgent(sessions[sid]);
    const controller = new AbortController();
    const abortAfterMs = Number(process.env.APPROVAL_ABORT_AFTER_MS || 0);
    if (abortAfterMs > 0) {
      setTimeout(() => controller.abort(new Error("ds aborted")), abortAfterMs);
    }
    interactionResult = await dispatchWaterfall(
      "approval/request",
      {
        agent,
        toolName: process.env.APPROVAL_TOOL_NAME || "bash",
        callId: "call-approval-1",
        reason: process.env.APPROVAL_REASON || "需要执行测试命令确认权限",
        signal: controller.signal,
      },
      () => "local-fallback",
    );
  } else if (scenario === "question") {
    await waitUntil(() => hasListener("user-questions/request"), 5000, "question listener");
    const mode = process.env.QUESTION_MODE || "single";
    const sid = "dsh-human-question-session";
    if (!sessions[sid]) {
      sessions[sid] = {
        id: sid,
        cwd: process.env.WORKSPACE || "",
        events: [],
      };
      persistSessions();
    }
    const agent = materializeAgent(sessions[sid]);
    let questions;
    let wait;
    if (mode === "single") {
      questions = [
        {
          id: "q1",
          question: "选择执行方案？",
          options: [
            { label: "方案A", description: "快速路径" },
            { label: "方案B", description: "稳妥路径" },
          ],
        },
      ];
    } else if (mode === "multi") {
      questions = [
        {
          id: "q1",
          question: "选择多个指标？",
          multiSelect: true,
          options: [{ label: "准确率" }, { label: "召回率" }, { label: "F1" }],
        },
        {
          id: "q2",
          question: "是否立刻运行？",
          options: [{ label: "是" }, { label: "否" }],
        },
      ];
    } else {
      questions = [
        {
          id: "q1",
          question: "timed 问题需要人工确认？",
          options: [{ label: "确认" }, { label: "拒绝" }],
        },
      ];
      wait = { callId: "call-q1", timed: true };
    }
    const controller = new AbortController();
    const abortAfterMs = Number(process.env.QUESTION_ABORT_AFTER_MS || 0);
    if (abortAfterMs > 0) {
      setTimeout(() => controller.abort(new Error("ds foreground timeout")), abortAfterMs);
    }
    const request = {
      questions,
      agent,
      signal: controller.signal,
      ...(wait ? { wait } : {}),
    };
    try {
      interactionResult = await dispatchWaterfall(
        "user-questions/request",
        request,
        () => ({
          answers: [{ id: "__local__", selected: ["local-fallback"] }],
        }),
      );
    } catch (err) {
      interactionError = String(err && err.message ? err.message : err);
    }
    if (mode === "timed") {
      await waitUntil(
        () => services.userQuestions.answered.length > 0,
        15000,
        "continued answer delivered",
      ).catch(() => {});
      continuedAnswers = services.userQuestions.answered;
    }
  } else {
    throw new Error(`unknown scenario ${scenario}`);
  }
} catch (err) {
  outcome = "error";
  errorMessage = String(err && err.message ? err.message : err);
}

// 可选地在场景结束后等待，覆盖至少一次后续心跳（用于验证心跳上报的工作区快照）。
const postScenarioWaitMs = Number(process.env.POST_SCENARIO_WAIT_MS || 0);
if (Number.isFinite(postScenarioWaitMs) && postScenarioWaitMs > 0) {
  await sleep(postScenarioWaitMs);
}

const result = {
  scenario,
  outcome,
  error: errorMessage,
  adapter_state: {
    registered: adapterHandle.state.registered,
    active: adapterHandle.state.active.size,
    processed: adapterHandle.state.processedCount,
    lastError: adapterHandle.state.lastError,
    mode: adapterHandle.state.mode,
  },
  mapping: readMapping(),
  cancelled_sessions: cancelledSessions,
  session_ids: Object.keys(sessions),
  create_calls: createCalls,
  workspaces: [...workspaces.values()].map(workspaceView),
  notifications: [],
  interaction_result: interactionResult,
  interaction_error: interactionError,
  continued_answers: continuedAnswers,
  approval_policy_calls: services.approval.policyCalls,
};
writeResult(result);

try {
  adapterHandle.stop?.();
} catch {}
try {
  nativeHandle?.dispose?.();
} catch {}
for (const cleanup of cleanups.reverse()) {
  try {
    await cleanup();
  } catch {}
}
// 给 Cordis/native dispose 留出清理时间
await sleep(100);
process.exit(outcome === "ok" ? 0 : 1);
