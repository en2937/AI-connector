"""DeepSeek Harness（Cordis 插件架构）原生适配资产生成与安全挂载模块。

严格遵循项目边界与安全铁律：
1. 只依赖标准库和本地轻量生成工具，不导入网关、通道或飞书 SDK；
2. 仅生成本地插件资产并合并指定 profile 的 `cordis.patch.yml`；
3. 严禁修改客户端安装目录、读写 `.credentials.yaml` 或写入密钥明文；
4. 修改任何已存在的 `cordis.patch.yml` 或资产文件前，必须先创建不覆盖历史的时间戳备份。
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

from ai_connector.delegation_contract import build_delegation_prompt_section
from ai_connector.deepseek_harness.dsh_adapter_template import build_agent_adapter_mjs
from ai_connector.install_utils import format_command_line, write_generated_text

DEFAULT_DSH_PROFILE = "desktop"
DSH_PLUGIN_ID_GATEWAY = "ai-connector-gateway"
DSH_PLUGIN_ID_AGENT_ADAPTER = "ai-connector-agent-adapter"
DSH_PLUGIN_ID_HOOKS = "ai-connector-hooks"
DSH_PLUGIN_ID_MCP = "ai-connector-mcp"
# 默认挂载网关、原生 adapter 和 MCP，外部 Hooks 桥接包按需启用。
DSH_PLUGIN_IDS: tuple[str, ...] = (
    DSH_PLUGIN_ID_GATEWAY,
    DSH_PLUGIN_ID_AGENT_ADAPTER,
    DSH_PLUGIN_ID_MCP,
)
# 旧版已安装的托管区块可能只有网关与 MCP；两者视为向后兼容必需项，
# adapter 缺失时仅给出可重装提示，不判定为损坏配置。
DSH_REQUIRED_PLUGIN_IDS: tuple[str, ...] = (
    DSH_PLUGIN_ID_GATEWAY,
    DSH_PLUGIN_ID_MCP,
)
# 用于识别历史配置与显式开启的 hooks 桥接项。
DSH_KNOWN_PLUGIN_IDS: tuple[str, ...] = (
    DSH_PLUGIN_ID_GATEWAY,
    DSH_PLUGIN_ID_HOOKS,
    DSH_PLUGIN_ID_AGENT_ADAPTER,
    DSH_PLUGIN_ID_MCP,
)
TASK_SESSION_ID_PREFIX = "aiconn-task-"
DSH_MANAGED_START = "# >>> ai-connector managed start <<<"
DSH_MANAGED_END = "# >>> ai-connector managed end <<<"
_ALLOWED_GATEWAY_CHANNELS = frozenset({"auto", "mock", "feishu", "none"})
_DSH_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_EMPTY_ARRAY_LINE_RE = re.compile(r"^\s*\[\s*\]\s*(?:#.*)?$")
_YAML_ID_LINE_RE = re.compile(r"^\s*(?:-\s*)?id\s*:\s*['\"]?([A-Za-z0-9._-]+)['\"]?\s*(?:#.*)?$")
_YAML_CONFIG_PATH_RE = re.compile(
    r'''^\s*configPath\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^"'].*?)\s*(?:\s+#.*)?$'''
)

_FEISHU_SUMMARY_PROMPT_SECTION = """AI-connector 飞书任务摘要与通知约定：
1. 每次完成任务并输出最终答复时，请在回复最末尾空一行并加分隔线 `---` 后，附带如下固定摘要块（仅提问澄清、尚未完成任务时可豁免）：
---

📋 **任务摘要**
<80–200 字、硬上限不超过 250 字的紧凑纯文本摘要>
2. 内容要求：首句凝练概括核心结论（用于提炼飞书卡片上 <=40 字的短摘要），随后简述关键变更、验证结果及建议下一步；摘要块内仅使用纯文本，严禁包含代码块、Markdown 链接、图片、复杂表格或任何 API Key/Token/密码/敏感绝对路径。
3. 普通回合结束时，AI-connector 插件会自动向手机飞书推送任务完成卡片，无需每次重复调用 `notify_progress` 汇报最终完成；仅在长耗时任务中途需要主动同步阶段进展时调用 `notify_progress`。"""

_DELEGATION_PROMPT_SECTION = build_delegation_prompt_section()


_GATEWAY_ATTACHMENT_HELPERS = r"""
// ===== 结果附件自动提取（工作区 / Artifact 目录内的图片与文档引用） =====
// 仅做路径存在性与目录边界过滤；敏感文件名黑名单、体积上限与 privacy_mode
// 仍由 Core Gateway 的 attachment_guard 统一审计，避免在客户端重复实现安全策略。
const ATTACHMENT_IMAGE_EXTENSIONS = new Set([
  ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".tiff", ".tif",
]);
const ATTACHMENT_DOCUMENT_EXTENSIONS = new Set([
  ".pdf", ".md", ".txt", ".csv", ".tsv", ".json", ".log", ".yaml", ".yml",
  ".xml", ".html", ".htm", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
  ".zip", ".tar", ".gz", ".tgz", ".svg",
]);

function isPathInsideRoot(candidate, root) {
  try {
    const rel = path.relative(root, candidate);
    return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
  } catch {
    return false;
  }
}

function safeResolveDirectory(raw, baseDir) {
  if (typeof raw !== "string" || !raw.trim()) return "";
  try {
    const rawText = raw.trim();
    const hasHome = rawText === "~" || rawText.startsWith("~/") || rawText.startsWith("~\\\\");
    const expanded = hasHome ? expandHome(rawText) : rawText;
    const resolved = baseDir && !path.isAbsolute(expanded)
      ? path.resolve(baseDir, expanded)
      : path.resolve(expanded);
    if (!fs.statSync(resolved).isDirectory()) return "";
    return resolved;
  } catch {
    return "";
  }
}

// 返回用于事件 metadata.allowed_roots 的权威根目录列表：
// 工作区 cwd、调用方显式传入的 Artifact 根目录，以及 cwd 下常见的 artifacts 子目录。
export function collectAllowedRoots(cwd, extraRoots = []) {
  const roots = [];
  const push = (resolved) => {
    if (!resolved) return;
    if (!roots.includes(resolved)) roots.push(resolved);
  };
  const cwdResolved = safeResolveDirectory(cwd, "");
  push(cwdResolved);
  if (Array.isArray(extraRoots)) {
    for (const item of extraRoots) {
      push(safeResolveDirectory(item, cwdResolved || ""));
    }
  }
  if (cwdResolved) {
    for (const sub of ["artifacts", "Artifact", ".artifacts"]) {
      push(safeResolveDirectory(sub, cwdResolved));
    }
  }
  return roots;
}

function attachmentExtensionAllowed(filePath) {
  const ext = path.extname(String(filePath || "")).toLowerCase();
  return ATTACHMENT_IMAGE_EXTENSIONS.has(ext) || ATTACHMENT_DOCUMENT_EXTENSIONS.has(ext);
}

function cleanAttachmentCandidate(raw) {
  let text = String(raw ?? "").trim();
  if (!text) return "";
  text = text.replace(/^<+/, "").replace(/>+$/, "");
  text = text.replace(/^['"`]+/, "").replace(/['"`]+$/, "");
  text = text.replace(/[)\]}>.,;:!?，。；：]+$/u, "");
  if (!text) return "";
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) {
    if (!/^file:\/\//i.test(text)) return "";
    try {
      text = fileURLToPath(text);
    } catch {
      return "";
    }
  }
  if (text.startsWith("#")) return "";
  if (/%[0-9a-f]{2}/i.test(text)) {
    try {
      text = decodeURIComponent(text);
    } catch {
      // 保持原始文本，后续存在性校验会自然过滤
    }
  }
  const cut = text.search(/[?#]/);
  if (cut >= 0) text = text.slice(0, cut);
  return text.trim();
}

// 从最终回复文本中提取最多 maxItems（硬上限 3）个工作区/Artifact 目录内
// 真实存在的图片或文档引用，返回协议 attachment 对象列表（path/kind）。
export function extractAttachmentReferences(replyText, options = {}) {
  if (typeof replyText !== "string" || !replyText.trim()) return [];
  const roots = [];
  if (Array.isArray(options.allowedRoots)) {
    for (const rawRoot of options.allowedRoots) {
      const resolved = safeResolveDirectory(rawRoot, "");
      if (resolved && !roots.includes(resolved)) roots.push(resolved);
    }
  }
  if (roots.length === 0) return [];
  const maxItems = Math.max(1, Math.min(3, Math.floor(Number(options.maxItems) || 3)));
  const rawCandidates = [];
  const push = (value) => {
    if (typeof value === "string" && value.trim()) rawCandidates.push(value.trim());
  };
  for (const match of replyText.matchAll(/!?\[[^\]]*\]\(([^)\n]+)\)/g)) {
    let dest = match[1].trim();
    if (dest.startsWith("<") && dest.includes(">")) {
      dest = dest.slice(1, dest.indexOf(">"));
    } else {
      const space = dest.search(/\s/);
      if (space > 0) dest = dest.slice(0, space);
    }
    push(dest);
  }
  for (const match of replyText.matchAll(/(?:src|href)\s*=\s*["']([^"']+)["']/gi)) {
    push(match[1]);
  }
  for (const match of replyText.matchAll(/`([^`\n]+)`/g)) push(match[1]);
  for (const match of replyText.matchAll(/["']([^"'\n]+)["']/g)) push(match[1]);
  const barePathRe = /(?:[A-Za-z]:[\\/][^\s"'<>`|*?]+|\/(?:[^\s"'<>`|*?]+\/)+[^\s"'<>`|*?]+|(?:\.{1,2}[\\/])?[\p{L}\p{N}_.-]+(?:[\\/][\p{L}\p{N}_.-]+)+\.[A-Za-z0-9]+)/gu;
  for (const match of replyText.matchAll(barePathRe)) push(match[0]);
  const bareFileRe = /(?:^|[\s(（"'`])([\p{L}\p{N}_.-]+\.(?:png|jpe?g|webp|gif|bmp|ico|tiff?|pdf|md|txt|csv|tsv|json|log|ya?ml|xml|html?|docx?|xlsx?|pptx?|zip|tar|gz|tgz|svg))(?=$|[\s)）"'`,.;:，。；：])/giu;
  for (const match of replyText.matchAll(bareFileRe)) push(match[1]);

  const seen = new Set();
  const results = [];
  for (const rawCandidate of rawCandidates) {
    const cleaned = cleanAttachmentCandidate(rawCandidate);
    if (!cleaned || !attachmentExtensionAllowed(cleaned)) continue;
    let resolvedPath = "";
    if (path.isAbsolute(cleaned)) {
      try {
        if (fs.statSync(cleaned).isFile()) resolvedPath = path.resolve(cleaned);
      } catch {
        resolvedPath = "";
      }
    } else {
      for (const root of roots) {
        try {
          const candidate = path.resolve(root, cleaned);
          if (!isPathInsideRoot(candidate, root)) continue;
          if (fs.statSync(candidate).isFile()) {
            resolvedPath = candidate;
            break;
          }
        } catch {
          // 继续尝试下一个根目录
        }
      }
    }
    if (!resolvedPath) continue;
    if (!roots.some((root) => isPathInsideRoot(resolvedPath, root))) continue;
    let realPath = resolvedPath;
    try {
      realPath = fs.realpathSync(resolvedPath);
    } catch {
      continue;
    }
    if (!roots.some((root) => isPathInsideRoot(realPath, root))) continue;
    try {
      if (!fs.statSync(realPath).isFile()) continue;
    } catch {
      continue;
    }
    if (seen.has(realPath)) continue;
    seen.add(realPath);
    const ext = path.extname(realPath).toLowerCase();
    results.push({
      path: realPath,
      kind: ATTACHMENT_IMAGE_EXTENSIONS.has(ext) ? "image" : "file",
    });
    if (results.length >= maxItems) break;
  }
  return results;
}
// __AI_CONNECTOR_ATTACHMENT_HELPERS_END__
"""


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def resolve_dsh_assets_dir(
    explicit: Path | None = None,
    *,
    home_dir: Path | None = None,
) -> Path:
    """解析 AI-connector 为 DeepSeek Harness 生成的本地插件资产目录。"""
    if explicit is not None:
        return explicit.expanduser().resolve()
    base_home = (home_dir or Path.home()).expanduser().resolve()
    return base_home / ".ai-connector" / "dsh"


def resolve_dsh_home(
    explicit: Path | None = None,
    *,
    home_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """按优先级解析 `$DSH_HOME` 数据目录：显式参数 -> 环境变量 -> `~/.dsh` -> `~/.dsh-beta`。"""
    if explicit is not None:
        return explicit.expanduser().resolve()
    env_map = env if env is not None else os.environ
    env_home = str(env_map.get("DSH_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()

    base_home = (home_dir or Path.home()).expanduser().resolve()
    primary = base_home / ".dsh"
    if _safe_exists(primary):
        return primary
    beta = base_home / ".dsh-beta"
    if _safe_exists(beta):
        return beta
    return primary


def resolve_cordis_patch_path(
    dsh_home: Path,
    *,
    profile: str | None = DEFAULT_DSH_PROFILE,
) -> Path:
    """解析目标 `cordis.patch.yml` 路径（支持指定 profile 或全局根目录）。"""
    resolved_home = dsh_home.expanduser().resolve()
    prof = (profile or "").strip()
    if not prof or prof.lower() == "global":
        return resolved_home / "cordis.patch.yml"
    if "/" in prof or "\\" in prof or ".." in prof:
        raise ValueError(f"非法的 DeepSeek Harness profile 名称: {profile!r}")
    return resolved_home / "profiles" / prof / "cordis.patch.yml"


def _resolve_command_prefix(
    binary_name: str,
    *,
    repo_dir: Path | None = None,
    uv_binary: str | None = None,
    explicit_binary: str | None = None,
    which_fn: Any = None,
) -> tuple[str, list[str]]:
    """解析可执行命令与前缀参数；优先独立全局命令，开发态回退 `uv run --no-sync`。"""
    which = which_fn or shutil.which
    resolved_cli = explicit_binary or which(binary_name)
    if resolved_cli:
        return str(resolved_cli), []

    resolved_uv = uv_binary or which("uv")
    if repo_dir is not None and resolved_uv:
        return str(resolved_uv), [
            "run",
            "--no-sync",
            "--quiet",
            "--directory",
            repo_dir.expanduser().resolve().as_posix(),
            binary_name,
        ]
    return binary_name, []


def build_dsh_plugin_package_json(*, include_agent_adapter: bool = True) -> dict[str, Any]:
    """生成 `~/.ai-connector/dsh/package.json` 局部 ESM 包元数据。"""
    exports = {".": "./gateway-autostart.mjs"}
    if include_agent_adapter:
        exports["./agent-adapter"] = "./agent-adapter.mjs"
    return {
        "name": "ai-connector-dsh-gateway",
        "version": "0.1.0",
        "private": True,
        "type": "module",
        "description": (
            "Zero-dependency Cordis plugins that auto-start AI-connector Core Gateway "
            "and run the native DeepSeek Harness Agent task adapter."
        ),
        "main": "./gateway-autostart.mjs",
        "exports": exports,
    }


def build_gateway_autostart_mjs(
    *,
    repo_dir: Path | None = None,
    config_path: Path | None = None,
    channel: str = "auto",
    uv_binary: str | None = None,
    ai_conn_binary: str | None = None,
    which_fn: Any = None,
    dsh_agent_id: str = "dsh",
) -> str:
    """生成纯 Node.js ESM Cordis 自启插件 `gateway-autostart.mjs`（零第三方依赖）。"""
    normalized_channel = (channel or "auto").strip().lower()
    if normalized_channel not in _ALLOWED_GATEWAY_CHANNELS:
        raise ValueError(
            f"不支持的 gateway 通道 {channel!r}，可选：{', '.join(sorted(_ALLOWED_GATEWAY_CHANNELS))}"
        )
    cleaned_agent_id = (dsh_agent_id or "").strip()
    if not _DSH_AGENT_ID_RE.match(cleaned_agent_id):
        raise ValueError(f"非法的 DSH Agent id: {dsh_agent_id!r}")

    cmd_bin, prefix_args = _resolve_command_prefix(
        "ai-conn",
        repo_dir=repo_dir,
        uv_binary=uv_binary,
        explicit_binary=ai_conn_binary,
        which_fn=which_fn,
    )
    default_args = [*prefix_args, "gateway", "--channel", normalized_channel]
    explicit_cfg_str: str | None = None
    if config_path is not None:
        explicit_cfg_str = str(config_path.expanduser().resolve())
        default_args.extend(["--config", explicit_cfg_str])

    cmd_literal = json.dumps(cmd_bin, ensure_ascii=False)
    args_literal = json.dumps(default_args, ensure_ascii=False)
    cfg_literal = json.dumps(explicit_cfg_str, ensure_ascii=False)
    channel_literal = json.dumps(normalized_channel, ensure_ascii=False)
    summary_prompt_literal = json.dumps(_FEISHU_SUMMARY_PROMPT_SECTION, ensure_ascii=False)
    delegation_prompt_literal = json.dumps(_DELEGATION_PROMPT_SECTION, ensure_ascii=False)
    agent_id_literal = json.dumps(cleaned_agent_id, ensure_ascii=False)

    template = f"""// AI-connector Core Gateway autostart plugin for DeepSeek Harness (Cordis ESM).
// Generated by AI-connector. Zero third-party npm dependencies; never stores secrets.

import {{ spawn }} from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import {{ fileURLToPath }} from "node:url";

export const name = {json.dumps(DSH_PLUGIN_ID_GATEWAY)};

// 零隐私运行态探针：与插件同目录的 runtime-status.json，仅记录加载时间、模式、
// 摘要提示词注册状态与最近一次事件上报结果，绝不写入密钥、提示词或聊天内容。
const RUNTIME_STATUS_PATH = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  "runtime-status.json"
);

const DEFAULT_COMMAND = {cmd_literal};
const DEFAULT_ARGS = {args_literal};
const DEFAULT_CONFIG_PATH = {cfg_literal};
const DEFAULT_CHANNEL = {channel_literal};
const DEFAULT_AGENT_ID = {agent_id_literal};
const FEISHU_SUMMARY_PROMPT_SECTION = {summary_prompt_literal};
const DELEGATION_PROMPT_SECTION = {delegation_prompt_literal};
const ALLOWED_LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1"]);
const MAX_VOICE_BRIEF_CHARS = 40;
const MAX_EXTRACTED_SUMMARY_CHARS = 350;
// 与 Python 侧 TASK_SESSION_ID_PREFIX 保持一致的 adapter 会话归属前缀：
// 原生完成监听据此跳过由 Agent adapter 管理的任务会话，避免重复推卡。
export const TASK_SESSION_ID_PREFIX = {json.dumps(TASK_SESSION_ID_PREFIX)};
const TASK_SESSION_MAP_PATH = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  "task-sessions.json"
);
// __AI_CONNECTOR_ATTACHMENT_HELPERS__
const SUMMARY_HEADER_RE = /^(?<quote>\\s*>\\s*)?(?:(?:(?:📋|📌|📝)\\s*)(?:\\*\\*)?(?:任务摘要|飞书摘要|完成摘要)(?:\\*\\*)?|#{{1,6}}\\s+(?:(?:📋|📌|📝)\\s*)?(?:\\*\\*)?(?:任务摘要|飞书摘要|完成摘要)(?:\\*\\*)?|\\*\\*(?:(?:📋|📌|📝)\\s*)?(?:任务摘要|飞书摘要|完成摘要)\\*\\*|(?:任务摘要|飞书摘要|完成摘要)(?=\\s*[:：]?\\s*$))\\s*(?:[:：]\\s*(?<inline>.*))?$/u;
const SUMMARY_END_RULE_RE = /^\\s*(?:-{{3,}}|\\*{{3,}}|_{{3,}})\\s*$/;
const SUMMARY_END_HEADING_RE = /^\\s*#{{1,6}}\\s+\\S/;
const FENCE_LINE_RE = /^\\s*(`{{3,}}|~{{3,}})/;
const BLOCKQUOTE_PREFIX_RE = /^\\s*>\\s?/;

function expandHome(rawPath) {{
  if (typeof rawPath !== "string" || !rawPath.trim()) return "";
  const trimmed = rawPath.trim();
  if (trimmed === "~") return os.homedir();
  if (trimmed.startsWith("~/") || trimmed.startsWith("~\\\\")) {{
    return path.join(os.homedir(), trimmed.slice(2));
  }}
  return path.resolve(trimmed);
}}

function parseTomlValue(raw) {{
  const cleaned = raw.trim();
  if (!cleaned) return "";
  if ((cleaned.startsWith('"') && cleaned.endsWith('"')) || (cleaned.startsWith("'") && cleaned.endsWith("'"))) {{
    const inner = cleaned.slice(1, -1);
    return cleaned.startsWith('"') ? inner.replace(/\\\\\\\\/g, "\\\\").replace(/\\\\"/g, '"') : inner;
  }}
  const num = Number(cleaned);
  if (Number.isInteger(num)) return num;
  return cleaned;
}}

function stripTomlInlineComment(line) {{
  let inSingle = false;
  let inDouble = false;
  let escaped = false;
  for (let i = 0; i < line.length; i += 1) {{
    const ch = line[i];
    if (escaped) {{
      escaped = false;
      continue;
    }}
    if (inDouble && ch === "\\\\") {{
      escaped = true;
      continue;
    }}
    if (!inSingle && ch === '"') {{
      inDouble = !inDouble;
      continue;
    }}
    if (!inDouble && ch === "'") {{
      inSingle = !inSingle;
      continue;
    }}
    if (!inSingle && !inDouble && ch === "#") {{
      return line.slice(0, i);
    }}
  }}
  return line;
}}

export function readGatewayIpcTarget(explicitConfigPath) {{
  const envCfg = String(process.env.AI_CONNECTOR_CONFIG || "").trim();
  const resolvedCfg = expandHome(
    explicitConfigPath || DEFAULT_CONFIG_PATH || envCfg || path.join(os.homedir(), ".ai-connector", "config.toml")
  );

  let ipcMode = "auto";
  let tcpHost = "127.0.0.1";
  let tcpPort = 19780;
  let unixSocketPath = path.join(os.homedir(), ".ai-connector", "gateway.sock");
  let tokenPath = path.join(os.homedir(), ".ai-connector", "gateway.token");
  let tokenEnv = "AI_CONNECTOR_IPC_TOKEN";

  try {{
    if (fs.existsSync(resolvedCfg)) {{
      const content = fs.readFileSync(resolvedCfg, "utf8");
      let inGatewaySection = false;
      for (const rawLine of content.split(/\\r?\\n/)) {{
        const line = stripTomlInlineComment(rawLine).trim();
        if (!line) continue;
        if (line.startsWith("[") && line.endsWith("]")) {{
          inGatewaySection = line.slice(1, -1).trim() === "gateway";
          continue;
        }}
        if (!inGatewaySection) continue;
        const eqIdx = line.indexOf("=");
        if (eqIdx <= 0) continue;
        const key = line.slice(0, eqIdx).trim();
        const val = parseTomlValue(line.slice(eqIdx + 1));
        if (key === "ipc_mode" && typeof val === "string") ipcMode = val;
        else if (key === "tcp_host" && typeof val === "string") tcpHost = val;
        else if (key === "tcp_port" && typeof val === "number") tcpPort = val;
        else if (key === "unix_socket_path" && typeof val === "string") unixSocketPath = expandHome(val);
        else if (key === "auth_token_path" && typeof val === "string") tokenPath = expandHome(val);
        else if (key === "auth_token_env" && typeof val === "string" && val.trim()) tokenEnv = val.trim();
      }}
    }}
  }} catch {{
    // Fallback cleanly to loopback defaults when config cannot be read.
  }}

  if (!ALLOWED_LOOPBACK_HOSTS.has(tcpHost)) {{
    tcpHost = "127.0.0.1";
  }}

  let token = String(process.env.AI_CONNECTOR_IPC_TOKEN || "").trim();
  if (!token && tokenEnv) {{
    token = String(process.env[tokenEnv] || "").trim();
  }}
  if (!token && tokenPath) {{
    try {{
      if (fs.existsSync(tokenPath)) {{
        token = fs.readFileSync(tokenPath, "utf8").trim();
      }}
    }} catch {{
      token = "";
    }}
  }}

  const useUnix =
    process.platform !== "win32" &&
    (ipcMode === "unix_socket" || (ipcMode === "auto" && fs.existsSync(unixSocketPath)));

  return {{
    configPath: resolvedCfg,
    ipcMode,
    tcpHost,
    tcpPort,
    unixSocketPath: useUnix ? unixSocketPath : null,
    token,
  }};
}}

export function probeGatewayHealth(ipc, timeoutMs = 1500) {{
  return new Promise((resolve) => {{
    let settled = false;
    const finish = (ok) => {{
      if (settled) return;
      settled = true;
      resolve(ok);
    }};

    const headers = {{ Accept: "application/json" }};
    if (ipc.token) {{
      headers.Authorization = `Bearer ${{ipc.token}}`;
    }}

    const reqOptions = ipc.unixSocketPath
      ? {{ socketPath: ipc.unixSocketPath, path: "/healthz", method: "GET", headers }}
      : {{ host: ipc.tcpHost, port: ipc.tcpPort, path: "/healthz", method: "GET", headers }};

    const req = http.request(reqOptions, (res) => {{
      const chunks = [];
      res.on("data", (chunk) => chunks.push(chunk));
      res.on("end", () => {{
        if (res.statusCode !== 200) {{
          finish(false);
          return;
        }}
        try {{
          const data = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{{}}");
          finish(Boolean(data && data.status === "ok"));
        }} catch {{
          finish(false);
        }}
      }});
    }});

    req.setTimeout(Math.max(200, Number(timeoutMs) || 1500), () => {{
      req.destroy();
      finish(false);
    }});
    req.on("error", () => finish(false));
    req.end();
  }});
}}

export function clampVoiceBrief(text, limit = MAX_VOICE_BRIEF_CHARS, fallback = "DeepSeek Harness 任务已完成。") {{
  const cleaned = String(text ?? "").replace(/\\s+/g, " ").trim();
  if (!cleaned) return fallback;
  const maxLen = Math.max(2, Number(limit) || MAX_VOICE_BRIEF_CHARS);
  if (cleaned.length <= maxLen) return cleaned;
  return cleaned.slice(0, maxLen - 1) + "…";
}}

function finalizeSummaryLines(collected, inQuote) {{
  const normalized = [];
  for (const raw of collected) {{
    let line = String(raw ?? "");
    if (inQuote || line.trimStart().startsWith(">")) {{
      line = line.replace(BLOCKQUOTE_PREFIX_RE, "");
    }}
    line = line.replace(/```/g, "'''").replace(/\\s+$/g, "");
    normalized.push(line);
  }}
  while (normalized.length > 0 && !normalized[0].trim()) normalized.shift();
  while (normalized.length > 0 && !normalized[normalized.length - 1].trim()) normalized.pop();
  if (normalized.length === 0) return "";
  return normalized.join("\\n").trim().replace(/\\n{{3,}}/g, "\\n\\n");
}}

export function extractTaskSummary(replyText, maxChars = MAX_EXTRACTED_SUMMARY_CHARS) {{
  if (typeof replyText !== "string" || !replyText.trim()) return null;
  const lines = replyText.split(/\\r?\\n/);
  const candidates = [];
  let inFence = false;
  let fenceChar = "";
  let fenceLen = 0;

  let idx = 0;
  while (idx < lines.length) {{
    const line = lines[idx];
    const fenceMatch = line.match(FENCE_LINE_RE);
    if (inFence) {{
      if (fenceMatch) {{
        const marker = fenceMatch[1];
        if (marker[0] === fenceChar && marker.length >= fenceLen && line.trim() === marker) {{
          inFence = false;
          fenceChar = "";
          fenceLen = 0;
        }}
      }}
      idx += 1;
      continue;
    }}
    if (fenceMatch) {{
      const marker = fenceMatch[1];
      inFence = true;
      fenceChar = marker[0];
      fenceLen = marker.length;
      idx += 1;
      continue;
    }}
    const headerMatch = line.match(SUMMARY_HEADER_RE);
    if (!headerMatch) {{
      idx += 1;
      continue;
    }}

    const inQuote = Boolean(headerMatch.groups?.quote);
    const collected = [];
    const inlineText = String(headerMatch.groups?.inline ?? "").trim();
    if (inlineText) collected.push(inlineText);

    idx += 1;
    while (idx < lines.length) {{
      const bodyLine = lines[idx];
      const bodyFence = bodyLine.match(FENCE_LINE_RE);
      if (bodyFence) {{
        const marker = bodyFence[1];
        inFence = true;
        fenceChar = marker[0];
        fenceLen = marker.length;
        idx += 1;
        break;
      }}
      if (SUMMARY_END_RULE_RE.test(bodyLine)) {{
        idx += 1;
        break;
      }}
      if (SUMMARY_END_HEADING_RE.test(bodyLine)) {{
        break;
      }}
      if (inQuote && bodyLine.trim() && !bodyLine.trimStart().startsWith(">")) {{
        break;
      }}
      collected.push(bodyLine);
      idx += 1;
    }}

    const cleaned = finalizeSummaryLines(collected, inQuote);
    if (cleaned) candidates.push(cleaned);
  }}

  if (candidates.length === 0) return null;
  const chosen = candidates[candidates.length - 1];
  const limit = Math.max(10, Number(maxChars) || MAX_EXTRACTED_SUMMARY_CHARS);
  if (chosen.length <= limit) return chosen;
  return chosen.slice(0, limit - 1).replace(/\\s+$/g, "") + "…";
}}

export function extractTextFromContent(content) {{
  if (typeof content === "string") return content.trim();
  if (!Array.isArray(content)) return "";
  const parts = [];
  for (const block of content) {{
    if (block && typeof block === "object" && block.type === "text" && typeof block.text === "string") {{
      if (block.text) parts.push(block.text);
    }}
  }}
  return parts.join("").trim();
}}

export function extractTextFromAssistantEvent(event) {{
  const data = event?.data;
  if (!data || typeof data !== "object") return "";
  const fromMsg = extractTextFromContent(data?.message?.content);
  if (fromMsg) return fromMsg;
  const fromContent = extractTextFromContent(data?.content);
  if (fromContent) return fromContent;
  if (typeof data?.text === "string" && data.text.trim()) return data.text.trim();
  if (!Array.isArray(data?.stream)) return "";
  const chunks = [];
  for (const record of data.stream) {{
    if (!record || typeof record !== "object") continue;
    if (record.type === "chunk" && record.chunk && typeof record.chunk === "object") {{
      const ch = record.chunk;
      if ((ch.type === "text-delta" || ch.type === "text") && typeof ch.text === "string") {{
        chunks.push(ch.text);
      }}
    }} else if ((record.type === "text-delta" || record.type === "text") && typeof record.text === "string") {{
      chunks.push(record.text);
    }}
  }}
  return chunks.join("").trim();
}}

export function getSessionEvents(session) {{
  if (!session || typeof session !== "object") return [];
  try {{
    if (typeof session.ownEvents === "function") {{
      const own = session.ownEvents();
      if (Array.isArray(own)) return own;
    }}
  }} catch {{
    // Fallback to raw session.events if ownEvents throws.
  }}
  return Array.isArray(session.events) ? session.events : [];
}}

export function extractLatestAssistantReply(session, afterSeq = null, afterIndex = 0) {{
  const events = getSessionEvents(session);
  const hasAfterSeq = typeof afterSeq === "number" && Number.isFinite(afterSeq);
  const minIndex = Number.isFinite(Number(afterIndex)) ? Math.max(0, Number(afterIndex)) : 0;
  for (let i = events.length - 1; i >= 0; i -= 1) {{
    const ev = events[i];
    if (!ev || typeof ev !== "object") continue;
    const evSeq = typeof ev.seq === "number" && Number.isFinite(ev.seq) ? ev.seq : null;
    if (hasAfterSeq && evSeq !== null) {{
      if (evSeq <= afterSeq) continue;
    }} else if (i < minIndex) {{
      break;
    }}
    if (ev.type !== "assistant/message") continue;
    const text = extractTextFromAssistantEvent(ev);
    if (text) {{
      return {{ text, seq: evSeq, index: i }};
    }}
  }}
  return null;
}}

export function isSubagentSession(agent) {{
  if (!agent || typeof agent !== "object") return false;
  const header = agent?.session?.header;
  const candidates = [
    header?.parentSession,
    header?.parentSessionId,
    agent?.parentId,
    agent?.parentSessionId,
  ];
  return candidates.some((val) => typeof val === "string" && val.trim().length > 0);
}}

function loadOwnedTaskSessionIds() {{
  const ids = new Set();
  try {{
    if (!fs.existsSync(TASK_SESSION_MAP_PATH)) return ids;
    const parsed = JSON.parse(fs.readFileSync(TASK_SESSION_MAP_PATH, "utf8") || "{{}}");
    const tasks = parsed && typeof parsed === "object" ? parsed.tasks : null;
    if (!tasks || typeof tasks !== "object") return ids;
    for (const entry of Object.values(tasks)) {{
      if (!entry || typeof entry !== "object") continue;
      // 仅活跃映射视为 adapter 归属：完成后释放该会话，后续用户在桌面端直接
      // 继续对话时仍能收到原生完成卡片（已终结的 adapter 任务映射不再长期屏蔽）。
      if (entry.status && entry.status !== "active") continue;
      if (typeof entry.session_id === "string" && entry.session_id.trim()) {{
        ids.add(entry.session_id.trim());
      }}
    }}
  }} catch {{
    // 映射文件暂不可读时仍可由确定性会话前缀识别归属，绝不影响原生监听。
  }}
  return ids;
}}

export function isAdapterOwnedSession(agent) {{
  if (!agent || typeof agent !== "object") return false;
  const ids = [
    agent.id,
    agent.session?.header?.id,
    agent.session?.id,
  ].filter((val) => typeof val === "string" && val.trim().length > 0);
  if (ids.length === 0) return false;
  for (const id of ids) {{
    if (id.startsWith(TASK_SESSION_ID_PREFIX)) return true;
  }}
  const owned = loadOwnedTaskSessionIds();
  return ids.some((id) => owned.has(id));
}}

function sanitizeSessionId(rawId) {{
  const text = String(rawId ?? "").trim();
  if (!text) return "default";
  const cleaned = text.replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 128);
  return cleaned || "default";
}}

export function postGatewayEvent(ipc, eventBody, timeoutMs = 2000) {{
  return new Promise((resolve) => {{
    let settled = false;
    const finish = (ok) => {{
      if (settled) return;
      settled = true;
      resolve(ok);
    }};

    let bodyStr = "";
    try {{
      bodyStr = JSON.stringify(eventBody);
    }} catch {{
      finish(false);
      return;
    }}
    const bodyBuf = Buffer.from(bodyStr, "utf8");
    const headers = {{
      "Content-Type": "application/json; charset=utf-8",
      Accept: "application/json",
      "Content-Length": String(bodyBuf.length),
    }};
    if (ipc?.token) {{
      headers.Authorization = `Bearer ${{ipc.token}}`;
    }}

    const reqOptions = ipc?.unixSocketPath
      ? {{ socketPath: ipc.unixSocketPath, path: "/v1/events", method: "POST", headers }}
      : {{ host: ipc?.tcpHost || "127.0.0.1", port: ipc?.tcpPort || 19780, path: "/v1/events", method: "POST", headers }};

    const req = http.request(reqOptions, (res) => {{
      res.resume();
      res.on("end", () => {{
        finish(res.statusCode >= 200 && res.statusCode < 300);
      }});
    }});
    req.setTimeout(Math.max(300, Number(timeoutMs) || 2000), () => {{
      req.destroy();
      finish(false);
    }});
    req.on("error", () => finish(false));
    req.write(bodyBuf);
    req.end();
  }});
}}

function resolveSpawnInvocation(command, args) {{
  if (process.platform === "win32" && /\\.(cmd|bat)$/i.test(command)) {{
    const comspec = process.env.ComSpec || "cmd.exe";
    return {{ cmd: comspec, cmdArgs: ["/d", "/s", "/c", command, ...args] }};
  }}
  return {{ cmd: command, cmdArgs: args }};
}}

function buildSpawnArgs(config) {{
  if (Array.isArray(config?.args) && config.args.length > 0) {{
    return config.args.map((item) => String(item));
  }}
  const args = [...DEFAULT_ARGS];
  const cfgChannel = typeof config?.channel === "string" ? config.channel.trim().toLowerCase() : "";
  if (cfgChannel && cfgChannel !== DEFAULT_CHANNEL) {{
    const idx = args.indexOf("--channel");
    if (idx >= 0 && idx + 1 < args.length) {{
      args[idx + 1] = cfgChannel;
    }}
  }}
  const cfgPath = typeof config?.configPath === "string" && config.configPath.trim() ? config.configPath.trim() : "";
  if (cfgPath) {{
    const idx = args.indexOf("--config");
    if (idx >= 0 && idx + 1 < args.length) {{
      args[idx + 1] = expandHome(cfgPath);
    }} else {{
      args.push("--config", expandHome(cfgPath));
    }}
  }}
  return args;
}}

function sleepMs(ms) {{
  return new Promise((resolve) => {{
    const t = setTimeout(resolve, ms);
    t.unref?.();
  }});
}}

function terminateChildProcess(child, timeoutMs = 3000) {{
  if (!child || child.exitCode !== null || child.killed) {{
    return Promise.resolve();
  }}
  return new Promise((resolve) => {{
    let finished = false;
    const done = () => {{
      if (finished) return;
      finished = true;
      clearTimeout(forceTimer);
      resolve();
    }};

    child.once("exit", done);
    const forceTimer = setTimeout(() => {{
      try {{
        if (process.platform === "win32" && child.pid) {{
          const killer = spawn("taskkill", ["/PID", String(child.pid), "/T", "/F"], {{
            stdio: "ignore",
            windowsHide: true,
          }});
          killer.on("error", () => {{
            try {{
              child.kill("SIGKILL");
            }} catch {{}}
          }});
          killer.on("exit", done);
        }} else {{
          child.kill("SIGKILL");
        }}
      }} catch {{
        done();
      }}
    }}, Math.max(200, Number(timeoutMs) || 3000));
    forceTimer.unref?.();

    try {{
      child.kill("SIGTERM");
    }} catch {{
      done();
    }}
  }});
}}

export function apply(ctx, config = {{}}) {{
  const logger = ctx?.logger?.("ai-connector-gateway") || null;
  const logInfo = (msg) => {{
    try {{
      logger?.info?.(msg);
    }} catch {{}}
  }};
  const logWarn = (msg) => {{
    try {{
      logger?.warn?.(msg);
    }} catch {{}}
  }};

  const state = {{
    mode: "starting",
    ownedByPlugin: false,
    disposing: false,
    restartAttempts: 0,
    child: null,
    restartTimer: null,
    readyPromise: null,
  }};

  const maxRestarts = Number.isFinite(Number(config?.maxRestarts)) ? Math.max(0, Number(config.maxRestarts)) : 5;
  const baseDelayMs = Number.isFinite(Number(config?.restartBaseDelayMs))
    ? Math.max(50, Number(config.restartBaseDelayMs))
    : 1000;
  const maxDelayMs = Number.isFinite(Number(config?.restartMaxDelayMs))
    ? Math.max(baseDelayMs, Number(config.restartMaxDelayMs))
    : 30000;
  const shutdownTimeoutMs = Number.isFinite(Number(config?.shutdownTimeoutMs))
    ? Math.max(200, Number(config.shutdownTimeoutMs))
    : 3000;
  const probeTimeoutMs = Number.isFinite(Number(config?.probeTimeoutMs))
    ? Math.max(200, Number(config.probeTimeoutMs))
    : 1200;
  const keepAliveOnExit = config?.keepAliveOnExit === true;
  const autoNotifyCompletion = config?.autoNotifyCompletion !== false;
  const injectSummaryPrompt = config?.injectSummaryPrompt !== false;
  const summaryPromptOrder = Number.isFinite(Number(config?.summaryPromptOrder))
    ? Number(config.summaryPromptOrder)
    : 120;
  const eventTimeoutMs = Number.isFinite(Number(config?.eventTimeoutMs))
    ? Math.max(300, Number(config.eventTimeoutMs))
    : 2000;
  const reportAgentId =
    typeof config?.agentId === "string" && config.agentId.trim()
      ? config.agentId.trim().slice(0, 128)
      : DEFAULT_AGENT_ID;

  const promptDisposers = [];
  const eventCleanups = [];
  const turnStates = new Map();
  const lastReportedKeys = new Map();
  // 串行化事件上报，保证完成/错误卡片按回合发生顺序抵达网关且便于去重。
  let eventPostChain = Promise.resolve();
  let promptRegistered = false;
  let delegationPromptRegistered = false;
  const loadedAt = new Date().toISOString();
  let lastEventReport = null;

  const persistRuntimeStatus = () => {{
    const snapshot = {{
      loaded_at: loadedAt,
      mode: state.mode,
      promptRegistered: Boolean(promptRegistered),
      delegationPromptRegistered: Boolean(delegationPromptRegistered),
      lastEventReport,
    }};
    try {{
      fs.writeFileSync(RUNTIME_STATUS_PATH, JSON.stringify(snapshot, null, 2) + "\\n", "utf8");
    }} catch {{
      // 运行态探针写入失败绝不能影响 Cordis 插件主流程。
    }}
  }};

  const setMode = (nextMode) => {{
    state.mode = nextMode;
    persistRuntimeStatus();
  }};

  // 插件被 DeepSeek Harness 真正加载后立即落盘初始运行态，便于确认是否已生效。
  persistRuntimeStatus();

  const scheduleRestart = () => {{
    if (state.disposing || !state.ownedByPlugin) return;
    if (state.restartAttempts >= maxRestarts) {{
      setMode("failed");
      logWarn(`Core Gateway exited repeatedly; reached maxRestarts=${{maxRestarts}}.`);
      return;
    }}
    const delayMs = Math.min(baseDelayMs * 2 ** state.restartAttempts, maxDelayMs);
    state.restartAttempts += 1;
    setMode("restarting");
    state.restartTimer = setTimeout(() => {{
      state.restartTimer = null;
      void startOrAttach();
    }}, delayMs);
    state.restartTimer.unref?.();
  }};

  const spawnGateway = async () => {{
    const command =
      typeof config?.command === "string" && config.command.trim() ? config.command.trim() : DEFAULT_COMMAND;
    const args = buildSpawnArgs(config);
    const {{ cmd, cmdArgs }} = resolveSpawnInvocation(command, args);

    state.ownedByPlugin = true;
    setMode("spawning");

    const child = spawn(cmd, cmdArgs, {{
      env: {{ ...process.env, PYTHONUTF8: "1" }},
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    }});
    state.child = child;

    child.stdout?.on("data", () => {{}});
    child.stderr?.on("data", () => {{}});

    child.on("error", (err) => {{
      if (state.child === child) state.child = null;
      if (!state.disposing) {{
        logWarn(`Failed to spawn AI-connector Core Gateway: ${{err?.message || err}}`);
        scheduleRestart();
      }}
    }});

    child.on("exit", async (code, signal) => {{
      if (state.child === child) state.child = null;
      if (state.disposing || !state.ownedByPlugin) return;
      const ipc = readGatewayIpcTarget(config?.configPath);
      const alive = await probeGatewayHealth(ipc, probeTimeoutMs);
      if (alive) {{
        state.ownedByPlugin = false;
        setMode("attached");
        logInfo("External AI-connector Core Gateway is active; switched to attached mode.");
        return;
      }}
      logWarn(`AI-connector Core Gateway exited (code=${{code}}, signal=${{signal}}); scheduling restart.`);
      scheduleRestart();
    }});

    // Brief readiness check so initial boot resets restart counter once healthy.
    const ipc = readGatewayIpcTarget(config?.configPath);
    for (let i = 0; i < 10; i += 1) {{
      if (state.disposing || state.child !== child || child.exitCode !== null) break;
      if (await probeGatewayHealth(ipc, 500)) {{
        setMode("running");
        state.restartAttempts = 0;
        logInfo("AI-connector Core Gateway started and healthy.");
        return;
      }}
      await sleepMs(150);
    }}
    if (!state.disposing && state.child === child && child.exitCode === null) {{
      setMode("running");
    }}
  }};

  const startOrAttach = async () => {{
    if (state.disposing) return;
    const ipc = readGatewayIpcTarget(config?.configPath);
    const alreadyRunning = await probeGatewayHealth(ipc, probeTimeoutMs);
    if (alreadyRunning) {{
      state.ownedByPlugin = false;
      setMode("attached");
      logInfo("Detected running AI-connector Core Gateway; reusing existing instance (attached).");
      return;
    }}
    if (config?.externalGatewayOnly === true) {{
      state.ownedByPlugin = false;
      setMode("waiting_external");
      return;
    }}
    await spawnGateway();
  }};

  const registerSummaryPromptSection = (spService) => {{
    if (typeof spService?.section !== "function") return;
    let changed = false;
    try {{
      if (!promptRegistered) {{
        const stopper = spService.section({{
          name: "ai-connector:feishu-summary",
          order: summaryPromptOrder,
          text: () => FEISHU_SUMMARY_PROMPT_SECTION,
        }});
        if (typeof stopper === "function") {{
          promptDisposers.push(stopper);
        }}
        promptRegistered = true;
        changed = true;
      }}
      if (!delegationPromptRegistered) {{
        const stopper = spService.section({{
          name: "ai-connector:agent-delegation",
          order: summaryPromptOrder + 1,
          text: () => DELEGATION_PROMPT_SECTION,
        }});
        if (typeof stopper === "function") {{
          promptDisposers.push(stopper);
        }}
        delegationPromptRegistered = true;
        changed = true;
      }}
      if (changed) persistRuntimeStatus();
    }} catch (err) {{
      logWarn(`Failed to register DeepSeek Harness prompt sections: ${{err?.message || err}}`);
    }}
  }};

  const setupNativeLifecycleListeners = () => {{
    if (injectSummaryPrompt) {{
      if (typeof ctx?.inject === "function") {{
        try {{
          const stopInject = ctx.inject(["systemPrompt"], (spCtx) => {{
            registerSummaryPromptSection(spCtx?.systemPrompt);
          }});
          if (typeof stopInject === "function") {{
            promptDisposers.push(stopInject);
          }}
        }} catch (err) {{
          logWarn(`ctx.inject(['systemPrompt']) failed: ${{err?.message || err}}`);
        }}
      }}
      // 注意：Cordis 严禁在未声明的 inject 之外直接读取服务属性（ctx.systemPrompt 会抛
      // "cannot get property without inject" 并中断整个 apply），因此只能在上方 ctx.inject
      // 创建的子 fiber 回调里注册摘要提示词，绝不能再直接访问 ctx.systemPrompt。
    }}

    if (!autoNotifyCompletion || typeof ctx?.on !== "function") {{
      return;
    }}

    const stopError = ctx.on("agent/error", (payload) => {{
      const agent = payload?.agent;
      const agentId = typeof agent?.id === "string" ? agent.id : "";
      if (!agentId || isSubagentSession(agent) || isAdapterOwnedSession(agent)) return;
      const prev = turnStates.get(agentId) || {{
        running: true,
        startLen: 0,
        startSeq: null,
        hadError: false,
        errorText: "",
      }};
      const rawErr = payload?.error;
      const errMsg =
        typeof rawErr?.message === "string" && rawErr.message.trim()
          ? rawErr.message.trim()
          : typeof rawErr === "string" && rawErr.trim()
            ? rawErr.trim()
            : "DeepSeek Harness 执行异常";
      turnStates.set(agentId, {{
        ...prev,
        hadError: true,
        errorText: errMsg,
      }});
    }});
    if (typeof stopError === "function") eventCleanups.push(stopError);

    const stopStatus = ctx.on("agent/status", (payload) => {{
      const agent = payload?.agent;
      const agentId = typeof agent?.id === "string" ? agent.id : "";
      const status = String(payload?.status ?? "").trim().toLowerCase();
      if (!agentId || !status || isSubagentSession(agent) || isAdapterOwnedSession(agent)) return;

      if (status === "running") {{
        const events = getSessionEvents(agent?.session);
        let maxSeq = null;
        for (const ev of events) {{
          if (typeof ev?.seq === "number" && Number.isFinite(ev.seq)) {{
            if (maxSeq === null || ev.seq > maxSeq) maxSeq = ev.seq;
          }}
        }}
        turnStates.set(agentId, {{
          running: true,
          startLen: events.length,
          startSeq: maxSeq,
          hadError: false,
          errorText: "",
        }});
        return;
      }}

      if (status !== "idle") return;
      const prev = turnStates.get(agentId);
      if (!prev || !prev.running) return;
      prev.running = false;

      const reply = extractLatestAssistantReply(agent?.session, prev.startSeq, prev.startLen);
      if (!prev.hadError && !reply) return;

      const replyKey = reply ? `${{reply.seq ?? "i" + reply.index}}` : "err";
      const dedupKey = `${{agentId}}:${{replyKey}}:${{prev.hadError ? "error" : "done"}}`;
      if (lastReportedKeys.get(agentId) === dedupKey) return;
      lastReportedKeys.set(agentId, dedupKey);

      const replyText = reply?.text || "";
      const extractedSummary = extractTaskSummary(replyText);

      let eventState = "Done";
      let eventType = "task_completed";
      let severity = "info";
      let voiceBrief = "";
      let summary = "";

      if (prev.hadError) {{
        eventState = "Error";
        eventType = "agent_error";
        severity = "error";
        const errHint = prev.errorText || "未知错误";
        voiceBrief = clampVoiceBrief(`DeepSeek Harness 异常终止：${{errHint}}`, MAX_VOICE_BRIEF_CHARS, "DeepSeek Harness 异常终止。");
        summary = (prev.errorText || extractedSummary || replyText || voiceBrief).slice(0, 500);
      }} else if (extractedSummary) {{
        if (/^(?:任务已完成|已完成|本轮已完成)/.test(extractedSummary)) {{
          voiceBrief = clampVoiceBrief(extractedSummary, MAX_VOICE_BRIEF_CHARS, "DeepSeek Harness 任务已完成。");
        }} else {{
          voiceBrief = clampVoiceBrief(`任务已完成：${{extractedSummary}}`, MAX_VOICE_BRIEF_CHARS, "DeepSeek Harness 任务已完成。");
        }}
        summary = extractedSummary.slice(0, 500);
      }} else {{
        voiceBrief = clampVoiceBrief(`任务已完成：${{replyText}}`, MAX_VOICE_BRIEF_CHARS, "DeepSeek Harness 任务已完成。");
        summary = replyText.slice(0, 500);
      }}

      const metadata = {{
        native_plugin: true,
        had_task_summary: Boolean(extractedSummary),
        agent_id: reportAgentId,
      }};
      const cwd = agent?.session?.header?.cwd;
      if (typeof cwd === "string" && cwd.trim()) {{
        metadata.cwd = cwd.trim().slice(0, 1024);
      }}
      // 结果附件自动提取（最多 3 个）：仅限工作区/Artifact 目录内存在的图片或文档，
      // 真正的敏感文件黑名单、越界与 privacy_mode 审计由网关 attachment_guard 执行。
      const allowedRoots = collectAllowedRoots(
        typeof cwd === "string" ? cwd : "",
        [],
      );
      let attachments = [];
      if (eventType === "task_completed" && allowedRoots.length > 0) {{
        try {{
          attachments = extractAttachmentReferences(replyText, {{
            allowedRoots,
            maxItems: 3,
          }});
        }} catch {{
          attachments = [];
        }}
      }}
      if (allowedRoots.length > 0) metadata.allowed_roots = allowedRoots;

      const eventBody = {{
        event_id: `dsh_${{crypto.randomBytes(8).toString("hex")}}`,
        session_id: sanitizeSessionId(agentId),
        source: "deepseek_harness_hook",
        event_type: eventType,
        state: eventState,
        severity,
        voice_brief: voiceBrief,
        summary,
        metadata,
        ...(attachments.length > 0 ? {{ attachments }} : {{}}),
      }};

      const ipc = readGatewayIpcTarget(config?.configPath);
      const postPromise = eventPostChain.then(() =>
        postGatewayEvent(ipc, eventBody, eventTimeoutMs)
      );
      eventPostChain = postPromise.catch(() => false);
      void postPromise.then((ok) => {{
        lastEventReport = {{
          at: new Date().toISOString(),
          eventType,
          state: eventState,
          ok: Boolean(ok),
        }};
        persistRuntimeStatus();
        if (!ok) {{
          logWarn("Failed to push native completion event to AI-connector Core Gateway.");
        }}
      }}).catch(() => {{}});
    }});
    if (typeof stopStatus === "function") eventCleanups.push(stopStatus);
  }};

  const dispose = async () => {{
    state.disposing = true;
    if (state.restartTimer) {{
      clearTimeout(state.restartTimer);
      state.restartTimer = null;
    }}
    while (eventCleanups.length > 0) {{
      const fn = eventCleanups.pop();
      try {{
        fn?.();
      }} catch {{}}
    }}
    while (promptDisposers.length > 0) {{
      const fn = promptDisposers.pop();
      try {{
        fn?.();
      }} catch {{}}
    }}
    turnStates.clear();
    const child = state.child;
    if (state.ownedByPlugin && !keepAliveOnExit && child && child.exitCode === null) {{
      await terminateChildProcess(child, shutdownTimeoutMs);
    }}
    state.child = null;
    setMode("disposed");
  }};

  setupNativeLifecycleListeners();

  if (typeof ctx?.effect === "function") {{
    ctx.effect(() => {{
      state.readyPromise = startOrAttach();
      return () => dispose();
    }});
  }} else {{
    state.readyPromise = startOrAttach();
    ctx?.on?.("dispose", dispose);
  }}

  return {{
    state,
    dispose,
    ready: () => state.readyPromise,
  }};
}}
"""
    return template.replace(
        "// __AI_CONNECTOR_ATTACHMENT_HELPERS__", _GATEWAY_ATTACHMENT_HELPERS
    )


def build_dsh_hooks_doc(
    *,
    repo_dir: Path | None = None,
    config_path: Path | None = None,
    uv_binary: str | None = None,
    hook_binary: str | None = None,
    which_fn: Any = None,
) -> dict[str, Any]:
    """生成 DeepSeek Harness 专用 `hooks.json`（不触碰 `~/.claude/settings.json`）。"""
    cmd_bin, prefix = _resolve_command_prefix(
        "ai-conn-claude-hook",
        repo_dir=repo_dir,
        uv_binary=uv_binary,
        explicit_binary=hook_binary,
        which_fn=which_fn,
    )
    cfg_args: list[str] = []
    if config_path is not None:
        cfg_args = ["--config", str(config_path.expanduser().resolve())]

    return {
        "hooks": {
            "PermissionRequest": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": format_command_line(
                                cmd_bin,
                                prefix,
                                [
                                    "--source",
                                    "deepseek_harness_hook",
                                    "--event",
                                    "PermissionRequest",
                                    "--timeout",
                                    "300",
                                    *cfg_args,
                                ],
                            ),
                            "timeout": 315,
                        }
                    ],
                }
            ],
            "Notification": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": format_command_line(
                                cmd_bin,
                                prefix,
                                [
                                    "--source",
                                    "deepseek_harness_hook",
                                    "--event",
                                    "Notification",
                                    "--timeout",
                                    "2",
                                    *cfg_args,
                                ],
                            ),
                            "timeout": 5,
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": format_command_line(
                                cmd_bin,
                                prefix,
                                [
                                    "--source",
                                    "deepseek_harness_hook",
                                    "--event",
                                    "Stop",
                                    "--timeout",
                                    "2",
                                    *cfg_args,
                                ],
                            ),
                            "timeout": 5,
                        }
                    ],
                }
            ],
        }
    }


def _yaml_scalar(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _format_cordis_plugin_path(path: Path) -> str:
    """返回 Cordis 可直接解析的纯绝对路径（POSIX 风格，不带 `file://` 协议前缀）。"""
    return path.expanduser().resolve().as_posix()


def build_cordis_managed_block(
    *,
    autostart_mjs_path: Path,
    hooks_json_path: Path,
    agent_adapter_mjs_path: Path | None = None,
    repo_dir: Path | None = None,
    config_path: Path | None = None,
    channel: str = "auto",
    keep_alive_on_exit: bool = False,
    include_hooks_bridge: bool = False,
    include_agent_adapter: bool = True,
    dsh_agent_id: str = "dsh",
    agent_adapter_poll_wait_seconds: float = 5.0,
    agent_adapter_heartbeat_seconds: float = 10.0,
    agent_adapter_approval_bridge_enabled: bool = True,
    agent_adapter_approval_timeout_seconds: float = 300.0,
    agent_adapter_approval_scope: str = "all",
    agent_adapter_delegated_approval_policy: str = "inherit",
    agent_adapter_question_bridge_enabled: bool = True,
    agent_adapter_question_timeout_seconds: float = 60.0,
    agent_adapter_continued_questions_enabled: bool = True,
    agent_adapter_continued_question_timeout_seconds: float = 1800.0,
    agent_adapter_attachments_enabled: bool = True,
    agent_adapter_max_attachments: int = 3,
    uv_binary: str | None = None,
    mcp_binary: str | None = None,
    which_fn: Any = None,
) -> str:
    """生成带起止托管标记的 Cordis `cordis.patch.yml` 插入区块（严禁写入密钥）。

    默认挂载内置自启网关、原生 Agent adapter 与 Stdio MCP；`include_hooks_bridge=True` 时才额外写入
    需要外部预装 `@deepseek-ai/dsh-hooks-claude-code` 的桥接项。
    """
    normalized_channel = (channel or "auto").strip().lower()
    if normalized_channel not in _ALLOWED_GATEWAY_CHANNELS:
        raise ValueError(
            f"不支持的 gateway 通道 {channel!r}，可选：{', '.join(sorted(_ALLOWED_GATEWAY_CHANNELS))}"
        )
    cleaned_agent_id = (dsh_agent_id or "").strip()
    if not _DSH_AGENT_ID_RE.match(cleaned_agent_id):
        raise ValueError(f"非法的 DSH Agent id: {dsh_agent_id!r}")
    normalized_approval_scope = (
        agent_adapter_approval_scope if agent_adapter_approval_scope in {"all", "delegated"} else "all"
    )
    normalized_delegated_policy = (
        agent_adapter_delegated_approval_policy
        if agent_adapter_delegated_approval_policy in {"inherit", "ask"}
        else "inherit"
    )

    # Cordis 期望纯绝对路径；Windows 下亦使用正斜杠形式（如 C:/Users/.../gateway-autostart.mjs）。
    plugin_path = _format_cordis_plugin_path(autostart_mjs_path)
    adapter_source_path = agent_adapter_mjs_path or (autostart_mjs_path.parent / "agent-adapter.mjs")
    adapter_plugin_path = _format_cordis_plugin_path(adapter_source_path)
    hooks_path_str = str(hooks_json_path.expanduser().resolve())
    mcp_cmd, mcp_prefix = _resolve_command_prefix(
        "ai-conn-mcp",
        repo_dir=repo_dir,
        uv_binary=uv_binary,
        explicit_binary=mcp_binary,
        which_fn=which_fn,
    )
    mcp_args = [*mcp_prefix]
    if config_path is not None:
        mcp_args.extend(["--config", str(config_path.expanduser().resolve())])

    lines: list[str] = [
        DSH_MANAGED_START,
        "- insert:",
        f"    - id: {DSH_PLUGIN_ID_GATEWAY}",
        f"      name: {_yaml_scalar(plugin_path)}",
        "      config:",
        f"        agentId: {_yaml_scalar(cleaned_agent_id)}",
        f"        channel: {_yaml_scalar(normalized_channel)}",
        f"        keepAliveOnExit: {'true' if keep_alive_on_exit else 'false'}",
        "        autoNotifyCompletion: true",
        "        injectSummaryPrompt: true",
    ]
    if config_path is not None:
        resolved_cfg = str(config_path.expanduser().resolve())
        lines.append(f"        configPath: {_yaml_scalar(resolved_cfg)}")

    if include_agent_adapter:
        lines.extend(
            [
                f"    - id: {DSH_PLUGIN_ID_AGENT_ADAPTER}",
                f"      name: {_yaml_scalar(adapter_plugin_path)}",
                "      config:",
                f"        agentId: {_yaml_scalar(cleaned_agent_id)}",
                f"        pollWaitSeconds: {float(agent_adapter_poll_wait_seconds)}",
                f"        heartbeatSeconds: {float(agent_adapter_heartbeat_seconds)}",
                f"        approvalBridge: {'true' if agent_adapter_approval_bridge_enabled else 'false'}",
                f"        approvalTimeoutSeconds: {float(agent_adapter_approval_timeout_seconds)}",
                f"        approvalScope: {_yaml_scalar(normalized_approval_scope)}",
                f"        delegatedApprovalPolicy: {_yaml_scalar(normalized_delegated_policy)}",
                f"        questionBridge: {'true' if agent_adapter_question_bridge_enabled else 'false'}",
                f"        questionTimeoutSeconds: {float(agent_adapter_question_timeout_seconds)}",
                f"        continuedQuestions: {'true' if agent_adapter_continued_questions_enabled else 'false'}",
                f"        continuedQuestionTimeoutSeconds: {float(agent_adapter_continued_question_timeout_seconds)}",
                f"        attachments: {'true' if agent_adapter_attachments_enabled else 'false'}",
                f"        maxAttachments: {max(1, min(3, int(agent_adapter_max_attachments)))}",
                "        enabled: true",
            ]
        )
        if config_path is not None:
            lines.append(f"        configPath: {_yaml_scalar(str(config_path.expanduser().resolve()))}")

    if include_hooks_bridge:
        lines.extend(
            [
                f"    - id: {DSH_PLUGIN_ID_HOOKS}",
                '      name: "@deepseek-ai/dsh-hooks-claude-code"',
                "      config:",
                f"        configPath: {_yaml_scalar(hooks_path_str)}",
            ]
        )

    lines.extend(
        [
            f"    - id: {DSH_PLUGIN_ID_MCP}",
            '      name: "@deepseek-ai/dsh-mcp-client"',
            "      config:",
            '        serverName: "ai-connector"',
            '        transport: "stdio"',
            f"        command: {_yaml_scalar(mcp_cmd)}",
        ]
    )
    if mcp_args:
        lines.append("        args:")
        for arg in mcp_args:
            lines.append(f"          - {_yaml_scalar(arg)}")
    else:
        lines.append("        args: []")
    lines.extend(
        [
            "        env:",
            '          PYTHONUTF8: "1"',
            f"          AI_CONNECTOR_AGENT_ID: {_yaml_scalar(cleaned_agent_id)}",
            "        failOnStartupError: false",
            DSH_MANAGED_END,
        ]
    )
    return "\n".join(lines) + "\n"


def _has_only_comments_or_empty_array(lines: Sequence[str]) -> bool:
    meaningful = []
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        meaningful.append(stripped)
    if not meaningful:
        return True
    return len(meaningful) == 1 and bool(_EMPTY_ARRAY_LINE_RE.match(meaningful[0]))


def _is_managed_insert_block(entry_text: str) -> bool:
    """判断顶层 YAML 条目是否为 ai-connector 托管的 `- insert:` 区块。"""
    lines = entry_text.splitlines()
    if not lines:
        return False
    if lines[0].strip() != "- insert:":
        return False
    for line in lines[1:]:
        id_match = _YAML_ID_LINE_RE.match(line)
        if id_match and (
            id_match.group(1) in DSH_PLUGIN_IDS
            or id_match.group(1).startswith("ai-connector-")
        ):
            return True
    return False


def _extract_stray_user_entries(managed_inner_text: str) -> list[str]:
    """提取被客户端意外插入托管标记内部的非托管用户配置条目。"""
    if not managed_inner_text.strip():
        return []

    top_blocks: list[list[str]] = []
    current: list[str] = []
    for line in managed_inner_text.splitlines():
        is_top_item = line.startswith("-") and (len(line) == 1 or line[1] in (" ", "\t"))
        if is_top_item:
            if current:
                top_blocks.append(current)
            current = [line]
        elif current:
            current.append(line)
        else:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                current = [line]
    if current:
        top_blocks.append(current)

    stray_entries: list[str] = []
    for block in top_blocks:
        trimmed = list(block)
        while trimmed and not trimmed[-1].strip():
            trimmed.pop()
        while trimmed and not trimmed[0].strip():
            trimmed.pop(0)
        if not trimmed:
            continue
        block_text = "\n".join(trimmed)
        if _is_managed_insert_block(block_text):
            continue
        stray_entries.append(block_text)
    return stray_entries


def merge_cordis_patch_text(existing_text: str, managed_block: str) -> str:
    """幂等合并托管区块到 `cordis.patch.yml`，完整保留用户已有条目、注释与 `!!js` 表达式。"""
    clean_block = managed_block.strip("\r\n")
    has_start = DSH_MANAGED_START in existing_text
    has_end = DSH_MANAGED_END in existing_text
    if has_start != has_end:
        raise ValueError("cordis.patch.yml 中的 ai-connector 托管标记不完整，已拒绝覆盖。")

    newline = "\r\n" if "\r\n" in existing_text else "\n"
    block_lines = clean_block.splitlines()

    if has_start and has_end:
        start_idx = existing_text.index(DSH_MANAGED_START)
        end_idx = existing_text.index(DSH_MANAGED_END)
        if end_idx < start_idx:
            raise ValueError("cordis.patch.yml 中的 ai-connector 托管标记顺序异常，已拒绝覆盖。")
        end_line_end = existing_text.find("\n", end_idx)
        if end_line_end == -1:
            end_line_end = len(existing_text)
        else:
            end_line_end += 1

        inner_text = existing_text[start_idx + len(DSH_MANAGED_START) : end_idx]
        stray_entries = _extract_stray_user_entries(inner_text)

        prefix = existing_text[:start_idx]
        suffix = existing_text[end_line_end:]
        replacement = newline.join(block_lines) + newline
        if stray_entries:
            stray_text = (newline + newline).join(
                newline.join(entry.splitlines()) for entry in stray_entries
            )
            prefix_clean = prefix.rstrip("\r\n")
            if prefix_clean:
                prefix = prefix_clean + newline + newline + stray_text + newline + newline
            else:
                prefix = stray_text + newline + newline
        merged = prefix + replacement + suffix
        if not merged.endswith(("\n", "\r\n")):
            merged += newline
        return merged

    lines = existing_text.splitlines()
    if _has_only_comments_or_empty_array(lines):
        kept = [ln for ln in lines if not _EMPTY_ARRAY_LINE_RE.match(ln)]
        while kept and not kept[-1].strip():
            kept.pop()
        if kept:
            out_lines = [*kept, "", *block_lines]
        else:
            out_lines = [*block_lines]
        return newline.join(out_lines) + newline

    kept = list(lines)
    while kept and not kept[-1].strip():
        kept.pop()
    out_lines = [*kept, "", *block_lines]
    return newline.join(out_lines) + newline


def remove_cordis_managed_block_text(existing_text: str) -> tuple[str, bool]:
    """从 `cordis.patch.yml` 安全移除 `ai-connector` 托管区块，保留其余用户配置。"""
    has_start = DSH_MANAGED_START in existing_text
    has_end = DSH_MANAGED_END in existing_text
    if not has_start and not has_end:
        return existing_text, False
    if has_start != has_end:
        raise ValueError("cordis.patch.yml 中的 ai-connector 托管标记不完整，已拒绝修改。")

    start_idx = existing_text.index(DSH_MANAGED_START)
    end_idx = existing_text.index(DSH_MANAGED_END)
    if end_idx < start_idx:
        raise ValueError("cordis.patch.yml 中的 ai-connector 托管标记顺序异常，已拒绝修改。")

    end_line_end = existing_text.find("\n", end_idx)
    if end_line_end == -1:
        end_line_end = len(existing_text)
    else:
        end_line_end += 1

    newline = "\r\n" if "\r\n" in existing_text else "\n"
    inner_text = existing_text[start_idx + len(DSH_MANAGED_START) : end_idx]
    stray_entries = _extract_stray_user_entries(inner_text)

    remaining = existing_text[:start_idx].rstrip("\r\n")
    suffix = existing_text[end_line_end:].lstrip("\r\n").rstrip("\r\n")
    parts: list[str] = []
    if remaining:
        parts.append(remaining)
    for entry in stray_entries:
        parts.append(newline.join(entry.splitlines()))
    if suffix:
        parts.append(suffix)

    if parts:
        combined = (newline + newline).join(parts) + newline
    else:
        combined = ""

    rem_lines = combined.splitlines()
    if _has_only_comments_or_empty_array(rem_lines):
        kept = [ln for ln in rem_lines if not _EMPTY_ARRAY_LINE_RE.match(ln)]
        while kept and not kept[-1].strip():
            kept.pop()
        if kept:
            return newline.join([*kept, "[]"]) + newline, True
        return "[]" + newline, True

    if not combined.endswith(("\n", "\r\n")):
        combined += newline
    return combined, True


def install_dsh_plugin(
    *,
    dsh_home: Path | None = None,
    profile: str = DEFAULT_DSH_PROFILE,
    assets_dir: Path | None = None,
    repo_dir: Path | None = None,
    config_path: Path | None = None,
    channel: str = "auto",
    keep_alive_on_exit: bool = False,
    include_hooks_bridge: bool = False,
    include_agent_adapter: bool = True,
    dsh_agent_id: str = "dsh",
    agent_adapter_poll_wait_seconds: float = 5.0,
    agent_adapter_heartbeat_seconds: float = 10.0,
    agent_adapter_max_concurrent_tasks: int = 4,
    agent_adapter_approval_bridge_enabled: bool = True,
    agent_adapter_approval_timeout_seconds: float = 300.0,
    agent_adapter_approval_scope: str = "all",
    agent_adapter_delegated_approval_policy: str = "inherit",
    agent_adapter_question_bridge_enabled: bool = True,
    agent_adapter_question_timeout_seconds: float = 60.0,
    agent_adapter_continued_questions_enabled: bool = True,
    agent_adapter_continued_question_timeout_seconds: float = 1800.0,
    agent_adapter_attachments_enabled: bool = True,
    agent_adapter_max_attachments: int = 3,
    uv_binary: str | None = None,
    ai_conn_binary: str | None = None,
    hook_binary: str | None = None,
    mcp_binary: str | None = None,
    backup_existing: bool = True,
    which_fn: Any = None,
) -> dict[str, Any]:
    """生成 `~/.ai-connector/dsh/` 插件与 Hook 资产，并带备份安全合并 `cordis.patch.yml`。"""
    resolved_assets = resolve_dsh_assets_dir(assets_dir)
    resolved_dsh_home = resolve_dsh_home(dsh_home)
    patch_path = resolve_cordis_patch_path(resolved_dsh_home, profile=profile)

    pkg_path = resolved_assets / "package.json"
    autostart_path = resolved_assets / "gateway-autostart.mjs"
    adapter_path = resolved_assets / "agent-adapter.mjs"
    hooks_path = resolved_assets / "hooks.json"

    # 多个 profile 可以共用同一资产目录，禁用当前 profile 时保留已有模块的导出。
    package = build_dsh_plugin_package_json(
        include_agent_adapter=include_agent_adapter or _safe_is_file(adapter_path)
    )
    pkg_text = json.dumps(package, ensure_ascii=False, indent=2) + "\n"
    autostart_text = build_gateway_autostart_mjs(
        repo_dir=repo_dir,
        config_path=config_path,
        channel=channel,
        uv_binary=uv_binary,
        ai_conn_binary=ai_conn_binary,
        which_fn=which_fn,
        dsh_agent_id=dsh_agent_id,
    )
    adapter_text = (
        build_agent_adapter_mjs(
            config_path=config_path,
            agent_id=dsh_agent_id,
            poll_wait_seconds=agent_adapter_poll_wait_seconds,
            heartbeat_seconds=agent_adapter_heartbeat_seconds,
            max_concurrent_tasks=agent_adapter_max_concurrent_tasks,
            approval_bridge_enabled=agent_adapter_approval_bridge_enabled,
            approval_timeout_seconds=agent_adapter_approval_timeout_seconds,
            approval_scope=agent_adapter_approval_scope,
            delegated_approval_policy=agent_adapter_delegated_approval_policy,
            question_bridge_enabled=agent_adapter_question_bridge_enabled,
            question_timeout_seconds=agent_adapter_question_timeout_seconds,
            continued_questions_enabled=agent_adapter_continued_questions_enabled,
            continued_question_timeout_seconds=agent_adapter_continued_question_timeout_seconds,
            attachments_enabled=agent_adapter_attachments_enabled,
            max_attachments=agent_adapter_max_attachments,
        )
        if include_agent_adapter
        else None
    )
    hooks_doc = build_dsh_hooks_doc(
        repo_dir=repo_dir,
        config_path=config_path,
        uv_binary=uv_binary,
        hook_binary=hook_binary,
        which_fn=which_fn,
    )
    hooks_text = json.dumps(hooks_doc, ensure_ascii=False, indent=2) + "\n"
    managed_block = build_cordis_managed_block(
        autostart_mjs_path=autostart_path,
        hooks_json_path=hooks_path,
        agent_adapter_mjs_path=adapter_path,
        repo_dir=repo_dir,
        config_path=config_path,
        channel=channel,
        keep_alive_on_exit=keep_alive_on_exit,
        include_hooks_bridge=include_hooks_bridge,
        include_agent_adapter=include_agent_adapter,
        dsh_agent_id=dsh_agent_id,
        agent_adapter_poll_wait_seconds=agent_adapter_poll_wait_seconds,
        agent_adapter_heartbeat_seconds=agent_adapter_heartbeat_seconds,
        agent_adapter_approval_bridge_enabled=agent_adapter_approval_bridge_enabled,
        agent_adapter_approval_timeout_seconds=agent_adapter_approval_timeout_seconds,
        agent_adapter_approval_scope=agent_adapter_approval_scope,
        agent_adapter_delegated_approval_policy=agent_adapter_delegated_approval_policy,
        agent_adapter_question_bridge_enabled=agent_adapter_question_bridge_enabled,
        agent_adapter_question_timeout_seconds=agent_adapter_question_timeout_seconds,
        agent_adapter_continued_questions_enabled=agent_adapter_continued_questions_enabled,
        agent_adapter_continued_question_timeout_seconds=agent_adapter_continued_question_timeout_seconds,
        agent_adapter_attachments_enabled=agent_adapter_attachments_enabled,
        agent_adapter_max_attachments=agent_adapter_max_attachments,
        uv_binary=uv_binary,
        mcp_binary=mcp_binary,
        which_fn=which_fn,
    )

    existing_patch = ""
    if _safe_is_file(patch_path):
        existing_patch = patch_path.read_text(encoding="utf-8")
    merged_patch = merge_cordis_patch_text(existing_patch, managed_block)

    _, pkg_backup = write_generated_text(
        pkg_path, pkg_text, backup_existing=backup_existing
    )
    _, autostart_backup = write_generated_text(
        autostart_path, autostart_text, backup_existing=backup_existing
    )
    adapter_backup: Path | None = None
    if adapter_text is not None:
        _, adapter_backup = write_generated_text(
            adapter_path, adapter_text, backup_existing=backup_existing
        )
    _, hooks_backup = write_generated_text(
        hooks_path, hooks_text, backup_existing=backup_existing
    )
    _, patch_backup = write_generated_text(
        patch_path, merged_patch, backup_existing=backup_existing
    )

    backups = [
        str(p)
        for p in (pkg_backup, autostart_backup, adapter_backup, hooks_backup, patch_backup)
        if p is not None
    ]
    plugin_ids: list[str] = [DSH_PLUGIN_ID_GATEWAY]
    if include_agent_adapter:
        plugin_ids.append(DSH_PLUGIN_ID_AGENT_ADAPTER)
    if include_hooks_bridge:
        plugin_ids.append(DSH_PLUGIN_ID_HOOKS)
    plugin_ids.append(DSH_PLUGIN_ID_MCP)
    return {
        "dsh_home": str(resolved_dsh_home),
        "profile": profile,
        "assets_dir": str(resolved_assets),
        "package_json_path": str(pkg_path),
        "autostart_mjs_path": str(autostart_path),
        "agent_adapter_mjs_path": str(adapter_path) if include_agent_adapter else None,
        "agent_adapter_backup_path": str(adapter_backup) if adapter_backup is not None else None,
        "hooks_json_path": str(hooks_path),
        "cordis_patch_path": str(patch_path),
        "patch_backup_path": str(patch_backup) if patch_backup is not None else None,
        "backups": backups,
        "plugin_ids": plugin_ids,
        "include_hooks_bridge": bool(include_hooks_bridge),
        "include_agent_adapter": bool(include_agent_adapter),
        "dsh_agent_id": dsh_agent_id,
        "mcp_agent_id": dsh_agent_id,
        "keep_alive_on_exit": bool(keep_alive_on_exit),
        "channel": channel,
    }


def uninstall_dsh_plugin(
    *,
    dsh_home: Path | None = None,
    profile: str = DEFAULT_DSH_PROFILE,
    backup_existing: bool = True,
) -> dict[str, Any]:
    """带时间戳备份地从 `cordis.patch.yml` 安全卸载 `ai-connector` 托管区块。"""
    resolved_dsh_home = resolve_dsh_home(dsh_home)
    patch_path = resolve_cordis_patch_path(resolved_dsh_home, profile=profile)
    if not _safe_is_file(patch_path):
        return {
            "dsh_home": str(resolved_dsh_home),
            "profile": profile,
            "cordis_patch_path": str(patch_path),
            "removed": False,
            "backup_path": None,
        }

    existing_text = patch_path.read_text(encoding="utf-8")
    updated_text, removed = remove_cordis_managed_block_text(existing_text)
    backup_path: Path | None = None
    if removed:
        _, backup_path = write_generated_text(
            patch_path, updated_text, backup_existing=backup_existing
        )
    return {
        "dsh_home": str(resolved_dsh_home),
        "profile": profile,
        "cordis_patch_path": str(patch_path),
        "removed": removed,
        "backup_path": str(backup_path) if backup_path is not None else None,
    }


def _strip_yaml_quotes(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and ((text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")):
        inner = text[1:-1]
        if text[0] == '"':
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return inner
        return inner
    return text


def _load_runtime_status_probe(path: Path) -> dict[str, Any] | None:
    """只读解析零隐私 `runtime-status.json`，仅保留约定字段，忽略任何额外内容。"""
    if not _safe_is_file(path):
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None

    last_event = raw.get("lastEventReport")
    if isinstance(last_event, dict):
        last_event = {
            key: last_event[key]
            for key in ("at", "eventType", "state", "ok")
            if key in last_event
        }
    else:
        last_event = None

    return {
        "loaded_at": raw.get("loaded_at") if isinstance(raw.get("loaded_at"), str) else None,
        "mode": raw.get("mode") if isinstance(raw.get("mode"), str) else None,
        "promptRegistered": bool(raw.get("promptRegistered")),
        "lastEventReport": last_event,
    }


def _load_adapter_status_probe(path: Path) -> dict[str, Any] | None:
    """只读解析 adapter 的零隐私运行态探针，忽略任何未约定字段。"""
    if not _safe_is_file(path):
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    active_tasks = raw.get("active_tasks")
    processed = raw.get("processed_count")
    return {
        "loaded_at": raw.get("loaded_at") if isinstance(raw.get("loaded_at"), str) else None,
        "mode": raw.get("mode") if isinstance(raw.get("mode"), str) else None,
        "agent_id": raw.get("agent_id") if isinstance(raw.get("agent_id"), str) else None,
        "registered": bool(raw.get("registered")),
        "active_tasks": active_tasks if isinstance(active_tasks, int) else 0,
        "processed_count": processed if isinstance(processed, int) else 0,
        "last_error": raw.get("last_error") if isinstance(raw.get("last_error"), str) else None,
    }


def inspect_dsh_integration(
    dsh_home: Path,
    *,
    profile: str = DEFAULT_DSH_PROFILE,
    assets_dir: Path | None = None,
) -> dict[str, Any]:
    """只读检查 DeepSeek Harness 的 `cordis.patch.yml` 挂载状态与本地插件/Hook 资产。"""
    resolved_assets = resolve_dsh_assets_dir(assets_dir)
    patch_path = resolve_cordis_patch_path(dsh_home, profile=profile)
    autostart_path = resolved_assets / "gateway-autostart.mjs"
    adapter_path = resolved_assets / "agent-adapter.mjs"
    hooks_path = resolved_assets / "hooks.json"
    runtime_status_path = resolved_assets / "runtime-status.json"
    adapter_status_path = resolved_assets / "adapter-status.json"
    runtime_status = _load_runtime_status_probe(runtime_status_path)
    details = {
        "cordis_patch_path": str(patch_path),
        "autostart_mjs_path": str(autostart_path),
        "agent_adapter_mjs_path": str(adapter_path),
        "hooks_json_path": str(hooks_path),
        "mounted_plugins": [],
        "missing_plugins": list(DSH_PLUGIN_IDS),
        "runtime_status_path": str(runtime_status_path),
        "runtime_status": runtime_status,
        "adapter_status_path": str(adapter_status_path),
        "adapter_status": _load_adapter_status_probe(adapter_status_path),
    }

    if not _safe_is_file(patch_path):
        return {**details, "status": "missing", "summary": f"未发现 {patch_path}"}
    try:
        patch_text = patch_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {**details, "status": "invalid", "summary": f"{patch_path} 读取失败: {exc}"}

    if (DSH_MANAGED_START in patch_text) != (DSH_MANAGED_END in patch_text):
        return {
            **details,
            "status": "invalid",
            "summary": f"{patch_path} 中的 ai-connector 托管标记不完整",
        }

    found_ids: set[str] = set()
    configured_hooks_path: Path | None = None
    in_hooks_block = False
    for line in patch_text.splitlines():
        id_match = _YAML_ID_LINE_RE.match(line)
        if id_match:
            pid = id_match.group(1)
            if pid in DSH_KNOWN_PLUGIN_IDS:
                found_ids.add(pid)
            in_hooks_block = pid == DSH_PLUGIN_ID_HOOKS
            continue
        if in_hooks_block:
            cp_match = _YAML_CONFIG_PATH_RE.match(line)
            if cp_match:
                raw_cp = _strip_yaml_quotes(cp_match.group(1))
                if raw_cp:
                    configured_hooks_path = Path(raw_cp).expanduser()

    mounted = [pid for pid in DSH_KNOWN_PLUGIN_IDS if pid in found_ids]
    if not mounted:
        return {
            **details,
            "status": "unconfigured",
            "summary": f"{patch_path} 存在，但未挂载 ai-connector 插件",
        }

    effective_hooks_path = configured_hooks_path or hooks_path
    details.update(
        hooks_json_path=str(effective_hooks_path),
        mounted_plugins=mounted,
        missing_plugins=[pid for pid in DSH_PLUGIN_IDS if pid not in found_ids],
    )
    required_missing = [pid for pid in DSH_REQUIRED_PLUGIN_IDS if pid not in found_ids]
    problems: list[str] = []
    if required_missing:
        problems.append(f"缺少托管条目: {', '.join(required_missing)}")
    if DSH_PLUGIN_ID_GATEWAY in found_ids and not _safe_is_file(autostart_path):
        problems.append(f"自启插件文件缺失: {autostart_path}")
    if DSH_PLUGIN_ID_AGENT_ADAPTER in found_ids and not _safe_is_file(adapter_path):
        problems.append(f"Agent adapter 文件缺失: {adapter_path}")

    if DSH_PLUGIN_ID_HOOKS in found_ids:
        if not _safe_is_file(effective_hooks_path):
            problems.append(f"Hook 配置文件缺失: {effective_hooks_path}")
        else:
            try:
                parsed_hooks = json.loads(effective_hooks_path.read_text(encoding="utf-8"))
                if not isinstance(parsed_hooks, dict) or not isinstance(
                    parsed_hooks.get("hooks"), dict
                ):
                    problems.append(f"{effective_hooks_path} 缺少有效的 hooks 对象")
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                problems.append(f"{effective_hooks_path} JSON 解析失败: {exc}")

    if problems:
        return {
            **details,
            "status": "invalid",
            "summary": "DeepSeek Harness 配置异常：" + "；".join(problems),
        }

    runtime_hint = (
        f"；运行态: mode={runtime_status.get('mode') or 'unknown'}"
        if runtime_status is not None
        else "；尚未检测到插件运行态（重启桌面端后生成 runtime-status.json）"
    )
    mcp_agent_match = re.search(
        r'AI_CONNECTOR_AGENT_ID:\s*["\']?([A-Za-z0-9][A-Za-z0-9._:-]{0,63})',
        patch_text,
    )
    mcp_agent_id = mcp_agent_match.group(1) if mcp_agent_match else None
    mcp_agent_hint = (
        f"；MCP Agent 身份: {mcp_agent_id}"
        if mcp_agent_id
        else "；MCP 未注入 AI_CONNECTOR_AGENT_ID（旧配置兼容）"
    )
    adapter_hint = (
        ""
        if DSH_PLUGIN_ID_AGENT_ADAPTER in found_ids
        else "；未挂载 Agent adapter（重新运行 install-dsh-plugin 可启用多 Agent 任务执行）"
    )
    return {
        **details,
        "status": "ok",
        "summary": (
            f"DeepSeek Harness 已挂载 ({', '.join(mounted)} @ {patch_path})"
            f"{runtime_hint}{mcp_agent_hint}{adapter_hint}"
        ),
        "mcp_agent_id": mcp_agent_id,
    }
