"""AI-connector (`ai-conn`) 极轻 CLI 入口。

仅使用 Python 标准库，保障冷启动时间控制在数毫秒级。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Sequence

from ai_connector import __version__
from ai_connector.config import (
    ConfigError,
    config_to_safe_dict,
    ensure_config,
    load_config,
    read_env_var,
    write_example_config,
)
from ai_connector.jcs import (
    JCSValidationError,
    canonicalize_jcs,
    compute_plan_hash,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-conn",
        description="AI-connector Local-First 异步科研与 AI Agent 中枢网关 CLI",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command")

    # ai-conn setup ...
    setup_parser = subparsers.add_parser(
        "setup",
        help="3 分钟一键引导初始化 config.toml、SQLite 与 Hook/MCP 配置",
    )
    setup_parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="指定配置文件路径（默认 ~/.ai-connector/config.toml）",
    )
    setup_parser.add_argument(
        "--target",
        action="append",
        dest="targets",
        choices=["claude-code", "antigravity", "deepseek-harness", "dsh", "mcp", "all"],
        help="接入对象（可多次指定，可选 claude-code / antigravity / deepseek-harness(dsh) / mcp / all）",
    )
    setup_parser.add_argument(
        "--channel",
        choices=["feishu", "mock"],
        default=None,
        help="交互通道模式（feishu 或 mock）",
    )
    setup_parser.add_argument(
        "--feishu-receive-id",
        type=str,
        default=None,
        help="可选飞书接收 ID（群聊 oc_xxx 或用户 ou_xxx）",
    )
    setup_parser.add_argument(
        "--feishu-receive-id-type",
        choices=["chat_id", "open_id", "user_id"],
        default="chat_id",
        help="飞书接收 ID 类型（默认 chat_id）",
    )
    setup_parser.add_argument(
        "--write",
        action="store_true",
        help="自动备份原有 Hook/MCP JSON 并安全合并写入（绝不覆盖无关配置）",
    )
    setup_parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="非交互模式（结合 --target / --channel / --write 使用）",
    )
    setup_parser.add_argument(
        "--auto-targets",
        action="store_true",
        help="根据本机 `ai-conn scan` 自动检测并选择可用接入目标（显式指定 --target 时以 --target 为准）",
    )
    setup_parser.add_argument(
        "--claude-settings",
        type=Path,
        default=None,
        help="指定 Claude Code settings.json 路径（默认 ~/.claude/settings.json）",
    )
    setup_parser.add_argument(
        "--antigravity-hooks",
        type=Path,
        default=None,
        help="指定 Antigravity hooks.json 路径（默认全局 ~/.gemini/config/hooks.json，含权限审查与工作区自动避让）",
    )
    setup_parser.add_argument(
        "--antigravity-sidecars-dir",
        type=Path,
        default=None,
        help="指定 Antigravity sidecars 根目录（默认 ~/.gemini/config/sidecars）",
    )
    setup_parser.add_argument(
        "--no-antigravity-sidecars",
        action="store_true",
        help="配置 antigravity 时跳过自动生成 Gateway / Desktop Bridge Sidecar",
    )
    setup_parser.add_argument(
        "--mcp-config",
        type=Path,
        default=None,
        help="指定 MCP 配置文件路径（默认 ./.agents/mcp_config.json）",
    )
    setup_parser.add_argument(
        "--mcp-agent-id",
        type=str,
        default=None,
        help=(
            "写入 MCP 配置 env.AI_CONNECTOR_AGENT_ID 的调用者身份"
            "（Antigravity 工作区/全局配置默认自动注入 antigravity；其他 MCP 客户端可省略）"
        ),
    )
    setup_parser.add_argument(
        "--dsh-home",
        type=Path,
        default=None,
        help="指定 DeepSeek Harness 数据目录（默认优先 DSH_HOME，回退 ~/.dsh）",
    )
    setup_parser.add_argument(
        "--dsh-profile",
        type=str,
        default="desktop",
        help="指定 DeepSeek Harness profile 名称（默认 desktop）",
    )
    setup_parser.add_argument(
        "--dsh-assets-dir",
        type=Path,
        default=None,
        help="指定 DeepSeek Harness 插件资产目录（默认 ~/.ai-connector/dsh）",
    )
    setup_parser.add_argument(
        "--dsh-keep-alive-on-exit",
        action="store_true",
        help="退出 DeepSeek Harness 时保留由插件拉起的 Core Gateway（默认随客户端自动退出）",
    )
    setup_parser.add_argument(
        "--dsh-hooks-bridge",
        action="store_true",
        help=(
            "显式挂载 @deepseek-ai/dsh-hooks-claude-code 桥接项"
            "（需预先安装该包；默认仅挂载内置自启网关与 Stdio MCP）"
        ),
    )

    # ai-conn doctor ...
    doctor_parser = subparsers.add_parser(
        "doctor",
        help="全链路离线+在线自检（Python、配置基线、IPC、网关、飞书凭据、Hook/MCP、PlanHash）",
    )
    doctor_parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="指定配置文件路径（默认 ~/.ai-connector/config.toml）",
    )
    doctor_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以脱敏 JSON 格式输出自检报告",
    )
    doctor_parser.add_argument(
        "--claude-settings",
        type=Path,
        default=None,
        help="指定要检查的 Claude Code settings.json 路径",
    )
    doctor_parser.add_argument(
        "--antigravity-hooks",
        type=Path,
        default=None,
        help="指定要检查的 Antigravity hooks.json 路径（默认优先检查全局 ~/.gemini/config/hooks.json，兼容工作区 ./.agents/hooks.json）",
    )
    doctor_parser.add_argument(
        "--antigravity-sidecars-dir",
        type=Path,
        default=None,
        help="指定要检查的 Antigravity sidecars 根目录",
    )
    doctor_parser.add_argument(
        "--mcp-config",
        type=Path,
        default=None,
        help="指定要检查的 MCP 配置文件路径",
    )
    doctor_parser.add_argument(
        "--dsh-home",
        type=Path,
        default=None,
        help="指定要检查的 DeepSeek Harness 数据目录（默认优先 DSH_HOME，回退 ~/.dsh）",
    )
    doctor_parser.add_argument(
        "--dsh-profile",
        type=str,
        default="desktop",
        help="指定要检查的 DeepSeek Harness profile 名称（默认 desktop）",
    )
    doctor_parser.add_argument(
        "--dsh-assets-dir",
        type=Path,
        default=None,
        help="指定要检查的 DeepSeek Harness 插件资产目录（默认 ~/.ai-connector/dsh）",
    )

    # ai-conn scan ...
    scan_parser = subparsers.add_parser(
        "scan",
        help="只读扫描本机可用 AI Harness、GPU/SLURM 环境及工作区候选实验脚本",
    )
    scan_parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="指定要扫描的工作区目录（默认当前工作目录）",
    )
    scan_parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="指定要检查的配置文件路径（默认 ~/.ai-connector/config.toml）",
    )
    scan_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以脱敏 JSON 格式输出扫描结果（便于 Agent 解析）",
    )
    scan_parser.add_argument(
        "--no-runtime-probes",
        action="store_true",
        help="跳过 nvidia-smi / rocm-smi / squeue 运行时子进程探测，纯静态快速扫描",
    )

    # ai-conn init
    init_parser = subparsers.add_parser(
        "init", help="生成示例 ~/.ai-connector/config.toml 并初始化 SQLite 数据库"
    )
    init_parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="指定配置文件路径（默认 ~/.ai-connector/config.toml）",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="覆盖已存在的配置文件",
    )

    # ai-conn config ...
    config_parser = subparsers.add_parser("config", help="配置文件校验与脱敏查看")
    config_sub = config_parser.add_subparsers(dest="config_action")

    cfg_validate = config_sub.add_parser("validate", help="校验配置文件语法与安全基线")
    cfg_validate.add_argument("--config", type=Path, default=None)

    cfg_show = config_sub.add_parser("show", help="以脱敏 JSON 格式显示当前配置")
    cfg_show.add_argument("--config", type=Path, default=None)

    # ai-conn plan-hash ...
    hash_parser = subparsers.add_parser(
        "plan-hash", help="按 RFC 8785 (JCS) 规范化 JSON 并计算 SHA-256 PlanHash"
    )
    group = hash_parser.add_mutually_exclusive_group(required=True)
    group.add_argument("json_text", nargs="?", help="待规范化的 JSON 字符串")
    group.add_argument("--file", type=Path, help="从 JSON 文件读取待计算对象")

    # ai-conn gateway ...
    gw_parser = subparsers.add_parser(
        "gateway", help="启动 Local-First Core Gateway 常驻守护进程"
    )
    gw_parser.add_argument("--config", type=Path, default=None, help="指定配置文件路径")
    gw_parser.add_argument(
        "--channel",
        choices=["auto", "mock", "feishu", "none"],
        default="auto",
        help="交互通道模式（默认 auto 读取 config.toml 中 mobile.provider）",
    )
    gw_parser.add_argument("--host", type=str, default=None, help="覆盖回环监听地址")
    gw_parser.add_argument("--port", type=int, default=None, help="覆盖回环监听端口")

    # ai-conn status ...
    status_parser = subparsers.add_parser(
        "status", help="通过本地 IPC 查询运行中的 Core Gateway 状态"
    )
    status_parser.add_argument("--config", type=Path, default=None, help="指定配置文件路径")

    # ai-conn mcp ...
    mcp_parser = subparsers.add_parser(
        "mcp", help="以独立 Stdio 进程模式启动 AI-connector MCP Server"
    )
    mcp_parser.add_argument("--config", type=Path, default=None, help="指定配置文件路径")

    # ai-conn agent-worker ...
    worker_parser = subparsers.add_parser(
        "agent-worker",
        help="启动 Mock Agent Worker（经本地回环长轮询拉取并完成网关任务）",
    )
    worker_parser.add_argument("--config", type=Path, default=None, help="指定配置文件路径")
    worker_parser.add_argument(
        "--agent-id", type=str, required=True, help="Worker 对应的已声明 Agent id"
    )
    worker_parser.add_argument(
        "--wait-seconds",
        type=float,
        default=1.0,
        help="每次长轮询等待秒数（0..30，默认 1.0）",
    )
    worker_parser.add_argument(
        "--heartbeat-seconds",
        type=float,
        default=10.0,
        help="心跳间隔秒数（默认 10.0）",
    )
    worker_parser.add_argument(
        "--work-delay-seconds",
        type=float,
        default=0.0,
        help="模拟任务执行耗时秒数（默认 0.0）",
    )
    worker_parser.add_argument(
        "--max-tasks",
        type=int,
        default=None,
        help="处理指定数量任务后退出（默认持续运行）",
    )
    worker_parser.add_argument(
        "--once",
        action="store_true",
        help="注册后仅尝试拉取并处理一个任务，然后退出",
    )

    codex_register = subparsers.add_parser("codex-register", help="登记本地 Codex 桌面线程并推送结果卡")
    codex_register.add_argument("thread", help="Codex 线程 UUID 或 codex://threads/ 链接")
    codex_register.add_argument("--workspace", required=True, type=Path, help="线程的本地工作区")
    codex_register.add_argument("--operator-id", required=True, help="远程启动白名单内的操作者 ID")
    codex_register.add_argument("--config", type=Path, default=None, help="指定配置文件路径")

    codex_wait = subparsers.add_parser("codex-wait", help="在当前 Codex 桌面轮次内等待飞书回答")
    codex_wait.add_argument("--question", required=True, help="刚发出的第一题完整标题")
    codex_wait.add_argument("--config", type=Path, default=None, help="指定配置文件路径")

    # ai-conn test-feishu ...
    feishu_parser = subparsers.add_parser(
        "test-feishu", help="校验飞书凭据并发送交互式测试卡片（支持 --dry-run 与 --wait 联调）"
    )
    feishu_parser.add_argument("--config", type=Path, default=None, help="指定配置文件路径")
    feishu_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅离线校验凭据/配置并输出 Card JSON 2.0 预览，不发起网络请求",
    )
    feishu_parser.add_argument(
        "--wait",
        action="store_true",
        help="启动临时 WebSocket 长连接并阻塞等待手机飞书按钮或回复回调",
    )
    feishu_parser.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="--wait 模式等待人工反馈的超时秒数（默认 120）",
    )

    # ai-conn desktop-bridge ...
    bridge_parser = subparsers.add_parser(
        "desktop-bridge",
        help="启动 Antigravity 桌面端桥接 Sidecar 或执行一次本地端点注册",
    )
    bridge_parser.add_argument("--config", type=Path, default=None, help="指定配置文件路径")
    bridge_parser.add_argument(
        "--register-once",
        action="store_true",
        help="读取当前环境 ANTIGRAVITY_LS_ADDRESS/CSRF 注册一次后退出",
    )
    bridge_parser.add_argument(
        "--heartbeat-seconds",
        type=float,
        default=10.0,
        help="Sidecar 常驻心跳上报间隔秒数（默认 10.0）",
    )

    # ai-conn install-desktop-bridge ...
    install_bridge_parser = subparsers.add_parser(
        "install-desktop-bridge",
        help="在 ~/.gemini/config/sidecars 下生成 AI-connector Desktop Bridge 的 sidecar.json",
    )
    install_bridge_parser.add_argument(
        "--sidecar-dir",
        type=Path,
        default=Path("~/.gemini/config/sidecars/ai-connector-bridge"),
        help="目标 Sidecar 目录（默认 ~/.gemini/config/sidecars/ai-connector-bridge）",
    )
    install_bridge_parser.add_argument(
        "--repo-dir",
        type=Path,
        default=None,
        help="可选 AI-connector 仓库目录（用于 uv run --directory 启动 Sidecar）",
    )

    # ai-conn install-gateway-sidecar ...
    install_gw_sidecar_parser = subparsers.add_parser(
        "install-gateway-sidecar",
        help="在 ~/.gemini/config/sidecars 下生成随 Antigravity 自动启动的 Core Gateway sidecar.json",
    )
    install_gw_sidecar_parser.add_argument(
        "--sidecar-dir",
        type=Path,
        default=Path("~/.gemini/config/sidecars/ai-connector-gateway"),
        help="目标 Sidecar 目录（默认 ~/.gemini/config/sidecars/ai-connector-gateway）",
    )
    install_gw_sidecar_parser.add_argument(
        "--repo-dir",
        type=Path,
        default=None,
        help="可选 AI-connector 仓库目录（用于 uv run --directory 启动 Core Gateway）",
    )
    install_gw_sidecar_parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="可选指定 ~/.ai-connector/config.toml 路径（仅显式传入时写入 Sidecar 参数）",
    )
    install_gw_sidecar_parser.add_argument(
        "--channel",
        choices=["auto", "mock", "feishu", "none"],
        default="auto",
        help="交互通道模式（默认 auto 读取 config.toml 中 mobile.provider）",
    )

    # ai-conn install-dsh-plugin ...
    install_dsh_parser = subparsers.add_parser(
        "install-dsh-plugin",
        help=(
            "为 DeepSeek Harness 生成自启 Cordis 插件与专用 hooks.json，"
            "并安全合并 cordis.patch.yml（默认挂载自启网关、原生 Agent adapter 与 Stdio MCP）"
        ),
    )
    install_dsh_parser.add_argument(
        "--dsh-home",
        type=Path,
        default=None,
        help="指定 DeepSeek Harness 数据目录（默认优先 DSH_HOME，回退 ~/.dsh）",
    )
    install_dsh_parser.add_argument(
        "--dsh-profile",
        type=str,
        default="desktop",
        help="指定 DeepSeek Harness profile 名称（默认 desktop）",
    )
    install_dsh_parser.add_argument(
        "--assets-dir",
        type=Path,
        default=None,
        help="指定插件与 Hook 资产输出目录（默认 ~/.ai-connector/dsh）",
    )
    install_dsh_parser.add_argument(
        "--repo-dir",
        type=Path,
        default=None,
        help="可选 AI-connector 仓库目录（用于开发态 uv run --directory 回退）",
    )
    install_dsh_parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="可选指定 ~/.ai-connector/config.toml 路径",
    )
    install_dsh_parser.add_argument(
        "--channel",
        choices=["auto", "mock", "feishu", "none"],
        default="auto",
        help="交互通道模式（默认 auto 读取 config.toml 中 mobile.provider）",
    )
    install_dsh_parser.add_argument(
        "--keep-alive-on-exit",
        action="store_true",
        help="关闭 DeepSeek Harness 时保留由插件启动的 Core Gateway（默认自动退出）",
    )
    install_dsh_parser.add_argument(
        "--with-hooks-bridge",
        action="store_true",
        help=(
            "显式挂载 @deepseek-ai/dsh-hooks-claude-code 桥接项"
            "（需预先安装该包；默认不挂载，避免启动日志出现 MODULE_NOT_FOUND）"
        ),
    )
    install_dsh_parser.add_argument(
        "--dsh-agent-id",
        type=str,
        default="dsh",
        help=(
            "DSH 原生 Agent adapter 与 MCP 进程使用的 [[agents]].id"
            "（默认 dsh；旧配置的 deepseek-harness 仍通过别名兼容）"
        ),
    )
    install_dsh_parser.add_argument(
        "--no-agent-adapter",
        action="store_true",
        help="不生成/不挂载 DSH 原生 Agent adapter（保留旧版仅网关与 MCP 的托管区块）",
    )
    install_dsh_parser.add_argument(
        "--no-approval-bridge",
        action="store_true",
        help="关闭 DSH approval/request → 飞书审批卡片桥接（关闭后交由本地 DSH UI）",
    )
    install_dsh_parser.add_argument(
        "--approval-timeout",
        type=float,
        default=300.0,
        help="DSH 审批卡片等待人类决策的超时秒数（超时 Fail-Closed，默认 300）",
    )
    install_dsh_parser.add_argument(
        "--approval-scope",
        choices=["all", "delegated"],
        default="all",
        help="权限审批桥接范围：all=所有 DSH 会话，delegated=仅 adapter 委派任务会话",
    )
    install_dsh_parser.add_argument(
        "--delegated-approval-policy",
        choices=["inherit", "ask"],
        default="inherit",
        help="委派任务是否显式设置 DSH 审批策略（inherit 尊重会话策略，ask 启用人工审批）",
    )
    install_dsh_parser.add_argument(
        "--no-question-bridge",
        action="store_true",
        help="关闭 DSH ask_user_question → 飞书问答卡片桥接（关闭后直接本地交互）",
    )
    install_dsh_parser.add_argument(
        "--question-timeout",
        type=float,
        default=60.0,
        help="远程问答等待超时秒数，超时/离线自动回退本地 DSH 交互（默认 60）",
    )
    install_dsh_parser.add_argument(
        "--no-continued-questions",
        action="store_true",
        help="禁用 timed/continued 问答迟到的远程回答回传（userQuestions.answer）",
    )
    install_dsh_parser.add_argument(
        "--continued-question-timeout",
        type=float,
        default=1800.0,
        help="continued 问答审批卡片的最长等待秒数（默认 1800）",
    )
    install_dsh_parser.add_argument(
        "--no-attachments",
        action="store_true",
        help="关闭 DSH 完成回复中的图片/文档引用自动推送（最多 3 个）",
    )
    install_dsh_parser.add_argument(
        "--uninstall",
        action="store_true",
        help="从 cordis.patch.yml 安全移除 ai-connector 托管区块并保留时间戳备份",
    )

    # ai-conn run -- <command...>
    run_parser = subparsers.add_parser(
        "run",
        help="包装运行科研实验命令并实时监测 GPU OOM / Loss NaN / SLURM / 指标突破",
    )
    run_parser.add_argument("--config", type=Path, default=None, help="指定配置文件路径")
    run_parser.add_argument(
        "--session-id",
        type=str,
        default=None,
        help="指定实验会话标识（默认自动生成 probe_xxx）",
    )
    run_parser.add_argument(
        "--name",
        type=str,
        default=None,
        help="显式指定实验友好名称（默认从命令脚本自动推断）",
    )
    run_parser.add_argument(
        "--tail-lines",
        type=int,
        default=50,
        help="异常退出时保留并附带的末尾日志行数（1..200，默认 50）",
    )
    run_parser.add_argument(
        "--no-start-event",
        action="store_true",
        help="禁止在命令启动时发送 session_started 事件",
    )
    run_parser.add_argument(
        "--quiet-probe",
        action="store_true",
        help="网关不可达时不向 stderr 打印降级提示",
    )
    run_parser.add_argument(
        "--auto-diagnose",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="实验因 OOM / Loss NaN / 非零退出码崩溃时自动生成修复预案并发起 L3 审批（默认关闭）",
    )
    run_parser.add_argument(
        "--diagnose-timeout",
        type=int,
        default=None,
        help="崩溃自动诊断发起 L3 审批等待超时秒数（默认读取配置 probe.diagnose_timeout_seconds）",
    )
    run_parser.add_argument(
        "cmd",
        nargs=argparse.REMAINDER,
        help="待执行的实验命令（建议使用 -- 分隔，如 ai-conn run -- python train.py）",
    )

    return parser


def _cmd_setup(args: argparse.Namespace) -> int:
    from ai_connector.setup_doctor import run_setup

    write_hooks: bool | None = True if args.write else None
    return run_setup(
        config_path=args.config,
        targets=args.targets,
        channel=args.channel,
        feishu_receive_id=args.feishu_receive_id,
        feishu_receive_id_type=args.feishu_receive_id_type,
        write_hooks=write_hooks,
        non_interactive=bool(args.non_interactive),
        auto_targets=bool(args.auto_targets),
        claude_settings_path=args.claude_settings,
        antigravity_hooks_path=args.antigravity_hooks,
        antigravity_sidecars_dir=args.antigravity_sidecars_dir,
        install_antigravity_sidecars=not bool(args.no_antigravity_sidecars),
        mcp_config_path=args.mcp_config,
        mcp_agent_id=args.mcp_agent_id,
        dsh_home=args.dsh_home,
        dsh_profile=args.dsh_profile,
        dsh_assets_dir=args.dsh_assets_dir,
        dsh_keep_alive_on_exit=bool(args.dsh_keep_alive_on_exit),
        dsh_hooks_bridge=bool(args.dsh_hooks_bridge),
    )


def _cmd_scan(args: argparse.Namespace) -> int:
    from ai_connector.scanner import run_scan

    return run_scan(
        workspace_dir=args.workspace,
        config_path=args.config,
        as_json=bool(args.as_json),
        skip_runtime_probes=bool(args.no_runtime_probes),
    )


def _cmd_doctor(args: argparse.Namespace) -> int:
    from ai_connector.setup_doctor import run_doctor

    return run_doctor(
        config_path=args.config,
        claude_settings_path=args.claude_settings,
        antigravity_hooks_path=args.antigravity_hooks,
        antigravity_sidecars_dir=args.antigravity_sidecars_dir,
        mcp_config_path=args.mcp_config,
        dsh_home=args.dsh_home,
        dsh_profile=args.dsh_profile,
        dsh_assets_dir=args.dsh_assets_dir,
        as_json=bool(args.as_json),
    )


def _cmd_init(args: argparse.Namespace) -> int:
    from ai_connector.storage import SQLiteStorage

    if args.force:
        written = write_example_config(args.config, overwrite=True)
        cfg = load_config(written)
        created = True
    else:
        cfg, created = ensure_config(args.config)

    with SQLiteStorage(cfg.gateway.db_path) as storage:
        storage.initialize()

    status = "已创建配置" if created else "配置已存在，已加载并校验"
    print(f"{status}: {cfg.source_path}")
    print(f"SQLite 数据库已初始化: {cfg.gateway.db_path}")
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    if args.config_action == "validate":
        cfg = load_config(args.config)
        print(f"配置校验通过: {cfg.source_path}")
        return 0
    if args.config_action == "show":
        cfg = load_config(args.config)
        print(json.dumps(config_to_safe_dict(cfg), ensure_ascii=False, indent=2))
        return 0
    print("请指定 config 子命令：validate 或 show", file=sys.stderr)
    return 2


def _cmd_plan_hash(args: argparse.Namespace) -> int:
    if args.file is not None:
        raw_text = args.file.read_text(encoding="utf-8")
    else:
        raw_text = args.json_text

    data = json.loads(raw_text)
    canonical = canonicalize_jcs(data)
    plan_hash = compute_plan_hash(data)
    print(
        json.dumps(
            {
                "canonical_json": canonical,
                "plan_hash": plan_hash,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_gateway(args: argparse.Namespace) -> int:
    # 延迟导入重量级网关与通道模块，保证 --version / plan-hash 等极速冷启动
    from ai_connector.gateway.daemon import CoreGatewayDaemon

    cfg, _ = ensure_config(args.config)
    gw_cfg = cfg.gateway
    if args.host is not None:
        gw_cfg = replace(gw_cfg, tcp_host=args.host)
    if args.port is not None:
        gw_cfg = replace(gw_cfg, tcp_port=args.port)
    if gw_cfg != cfg.gateway:
        cfg = replace(cfg, gateway=gw_cfg)

    daemon = CoreGatewayDaemon(cfg, channel_mode=args.channel)
    print(
        f"AI-connector Core Gateway 启动中: ipc={daemon.ipc_address}, "
        f"channel={daemon.channel.name if daemon.channel else 'none'}"
    )
    daemon.serve_forever()
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    from ai_connector.ipc_client import IPCClientError, LocalIPCClient

    cfg = load_config(args.config)
    client = LocalIPCClient.from_config(cfg)
    try:
        status = client.get_status()
    except IPCClientError as exc:
        print(f"网关不可达或鉴权失败: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    from ai_connector.mcp.server import main as mcp_main

    mcp_argv = ["--config", str(args.config)] if args.config is not None else []
    return mcp_main(mcp_argv)


def _cmd_agent_worker(args: argparse.Namespace) -> int:
    """Mock Agent Worker CLI：延迟导入网关模块，保持 CLI 冷启动隔离。"""
    from ai_connector.gateway.agent_worker import MockAgentWorker
    from ai_connector.ipc_client import IPCClientError, LocalIPCClient

    cfg = load_config(args.config)
    client = LocalIPCClient.from_config(cfg)
    worker = MockAgentWorker(
        client,
        args.agent_id,
        poll_wait_seconds=args.wait_seconds,
        heartbeat_interval_seconds=args.heartbeat_seconds,
        work_delay_seconds=args.work_delay_seconds,
    )
    try:
        if args.once:
            processed = worker.run_once(wait_seconds=args.wait_seconds)
            print(
                json.dumps(
                    {
                        "agent_id": args.agent_id,
                        "processed": worker.processed_count,
                        "task_available": processed,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        worker.run_forever(max_tasks=args.max_tasks)
    except KeyboardInterrupt:
        return 0
    except IPCClientError as exc:
        print(f"Mock Agent Worker 通信失败: {exc}", file=sys.stderr)
        return 1
    if worker.last_error:
        print(f"Mock Agent Worker 通信失败: {worker.last_error}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {"agent_id": args.agent_id, "processed": worker.processed_count},
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_codex_wait(args: argparse.Namespace) -> int:
    """只接收当前 Codex 会话的选择，不允许指定其他线程。"""
    from ai_connector.ipc_client import IPCClientError, LocalIPCClient

    thread = os.environ.get("CODEX_THREAD_ID", "")
    if not thread or str(uuid.UUID(thread)) != thread:
        raise ValueError("请在 Codex 当前工作区执行，缺少有效的 CODEX_THREAD_ID")
    client = LocalIPCClient.from_config(load_config(args.config))
    try:
        answer = client.wait_codex_answer(thread, str(Path.cwd().resolve()), args.question)
    except IPCClientError as exc:
        sys.stderr.buffer.write((str(exc) + "\n").encode("utf-8"))
        return 1
    sys.stdout.buffer.write((canonicalize_jcs(answer) + "\n").encode("utf-8"))
    return 0


def _cmd_codex_register(args: argparse.Namespace) -> int:
    """通过本地 IPC 登记用户指定的桌面线程。"""
    from ai_connector.ipc_client import IPCClientError, LocalIPCClient

    client = LocalIPCClient.from_config(load_config(args.config))
    try:
        result = client.register_codex_thread(
            args.thread.removeprefix("codex://threads/"), str(args.workspace.resolve()), args.operator_id
        )
    except IPCClientError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_test_feishu(args: argparse.Namespace) -> int:
    from ai_connector.channels.feishu import FeishuChannel, build_feishu_card_json
    from ai_connector.gateway.info_generator import DualLayerInfoGenerator
    from ai_connector.gateway.risk_engine import RiskEngine
    from ai_connector.jcs import compute_approval_plan_hash
    from ai_connector.protocol import AgentState

    cfg = load_config(args.config)
    mob = cfg.mobile
    app_id = read_env_var(mob.feishu_app_id_env)
    app_secret = read_env_var(mob.feishu_app_secret_env)

    missing: list[str] = []
    if not app_id:
        missing.append(f"环境变量 {mob.feishu_app_id_env}")
    if not app_secret:
        missing.append(f"环境变量 {mob.feishu_app_secret_env}")
    if not mob.feishu_receive_id:
        missing.append("配置项 [mobile].feishu_receive_id")

    if missing:
        print(
            "飞书联调配置不完整，请先补齐以下项：\n  - " + "\n  - ".join(missing),
            file=sys.stderr,
        )
        return 1

    session_id = "feishu-smoke-test"
    tool_name = "run_command"
    tool_input = {"CommandLine": "python train.py --resume checkpoints/latest.pt"}
    test_options = ["开启梯度检查点续跑"]
    plan_hash = compute_approval_plan_hash(
        session_id=session_id,
        tool_name=tool_name,
        tool_input=tool_input,
        options=test_options,
    )
    gen = DualLayerInfoGenerator(
        cfg.semantic,
        privacy_mode=mob.privacy_mode,
        detail_web_base_url=mob.detail_web_base_url,
    )
    assessment = RiskEngine(cfg.approval).evaluate(
        tool_name=tool_name,
        tool_input=tool_input,
    )
    test_req_id = f"fstest_{uuid.uuid4().hex[:10]}"
    dual = gen.generate_for_approval(
        approval_id=test_req_id,
        session_id=session_id,
        source="cli_probe",
        tool_name=tool_name,
        tool_input=tool_input,
        plan_hash=plan_hash,
        assessment=assessment,
        timeout_seconds=max(1, args.timeout),
        context={"host": "local-test", "options": test_options},
    )

    if args.dry_run:
        card_json = build_feishu_card_json(dual, interactive=True)
        print(
            json.dumps(
                {
                    "ok": True,
                    "dry_run": True,
                    "app_id_env": mob.feishu_app_id_env,
                    "app_secret_configured": True,
                    "receive_id_type": mob.feishu_receive_id_type,
                    "receive_id": mob.feishu_receive_id,
                    "domain": mob.feishu_domain,
                    "voice_brief": dual.voice_brief,
                    "plan_hash": plan_hash,
                    "card_preview": card_json,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    channel = FeishuChannel.from_config(mob)
    if not args.wait:
        evt_dual = gen.generate_for_event(
            event_id=f"fsevt_{uuid.uuid4().hex[:8]}",
            session_id=session_id,
            source="cli_probe",
            event_type="session_started",
            state=AgentState.RUNNING,
            severity="info",
            voice_brief="AI-connector 飞书真机连通测试成功。",
            summary="本卡片由 `ai-conn test-feishu` 发出，表明 OpenAPI 推送链路正常。",
        )
        channel._connected = True
        delivery = channel.send_event_card(evt_dual)
        if not delivery.ok:
            print(f"发送飞书测试卡片失败: {delivery.error}", file=sys.stderr)
            return 1
        print(f"飞书测试卡片发送成功: message_id={delivery.message_id}")
        return 0

    from ai_connector.gateway.daemon import CoreGatewayDaemon

    gw_cfg = replace(cfg.gateway, tcp_port=0)
    live_cfg = replace(cfg, gateway=gw_cfg)
    daemon = CoreGatewayDaemon(live_cfg, channel=channel)
    with daemon:
        # 预留短暂窗口让后台 ws.Client 完成长连接握手
        time.sleep(1.0)
        if not channel.is_connected:
            err_detail = getattr(channel, "last_error", None) or "WebSocket 长连接未建立"
            print(
                f"飞书长连接启动失败，无法发送交互卡片: {err_detail}",
                file=sys.stderr,
            )
            return 1

        print(
            f"正在下发 L3 交互审批测试卡片 (request_id={test_req_id})，请在 {args.timeout}s 内于手机飞书点击按钮或回复文本...",
            flush=True,
        )
        decision = daemon.approval_engine.submit_approval_request(
            {
                "request_id": test_req_id,
                "session_id": session_id,
                "source": "cli_probe",
                "tool_name": tool_name,
                "tool_input": tool_input,
                "plan_hash": plan_hash,
                "timeout_seconds": max(1, args.timeout),
                "context": {"host": "local-test", "options": test_options},
            },
            wait=True,
        )
        print(json.dumps(decision, ensure_ascii=False, indent=2))
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    # 延迟导入科研探针模块，保障其他轻量 CLI 命令毫秒级冷启动
    from ai_connector.probe import run_monitored_command

    cmd = list(args.cmd or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print(
            "请提供待监控的实验命令，例如: ai-conn run -- python train.py",
            file=sys.stderr,
        )
        return 2

    result = run_monitored_command(
        cmd,
        config_path=args.config,
        session_id=args.session_id,
        experiment_name=args.name,
        tail_lines=args.tail_lines,
        emit_start_event=not bool(args.no_start_event),
        quiet_probe=bool(args.quiet_probe),
        auto_diagnose=args.auto_diagnose,
        diagnose_timeout=args.diagnose_timeout,
    )
    return result.exit_code


def _cmd_desktop_bridge(args: argparse.Namespace) -> int:
    from ai_connector.antigravity.desktop_bridge_sidecar import main as bridge_main

    bridge_argv: list[str] = []
    if args.config is not None:
        bridge_argv.extend(["--config", str(args.config)])
    if args.register_once:
        bridge_argv.append("--register-once")
    if args.heartbeat_seconds is not None:
        bridge_argv.extend(["--heartbeat-seconds", str(args.heartbeat_seconds)])
    return bridge_main(bridge_argv)


def _cmd_install_desktop_bridge(args: argparse.Namespace) -> int:
    from ai_connector.antigravity.desktop_bridge_sidecar import generate_sidecar_config
    from ai_connector.install_utils import detect_repo_dir

    repo_dir = detect_repo_dir(args.repo_dir)
    written = generate_sidecar_config(
        args.sidecar_dir,
        repo_dir=repo_dir,
        backup_existing=True,
    )
    print(f"已生成 Antigravity Sidecar 配置文件: {written}")
    print(
        "请在 Antigravity 的 Automations 面板中启用 \"AI-connector Desktop Bridge\" "
        "（[Open Automations Dashboard](sidecar://dashboard)）。"
    )
    return 0


def _cmd_install_gateway_sidecar(args: argparse.Namespace) -> int:
    from ai_connector.antigravity.desktop_bridge_sidecar import generate_gateway_sidecar_config
    from ai_connector.install_utils import detect_repo_dir

    repo_dir = detect_repo_dir(args.repo_dir)
    written = generate_gateway_sidecar_config(
        args.sidecar_dir,
        repo_dir=repo_dir,
        config_path=args.config,
        channel=args.channel,
        backup_existing=True,
    )
    print(f"已生成 Antigravity Core Gateway Sidecar 配置文件: {written}")
    print(
        "请在 Google Antigravity 的 Automations 面板中启用 \"AI-connector Core Gateway\" "
        "（[Open Automations Dashboard](sidecar://dashboard)），启用后将随 Antigravity 自动启动与保活。"
    )
    if args.channel in {"auto", "feishu"}:
        print(
            "提示：若使用 feishu 通道，请将 AI_CONNECTOR_FEISHU_APP_ID 与 AI_CONNECTOR_FEISHU_APP_SECRET "
            "配置为系统/用户级持久化环境变量并重启 Antigravity（切勿写入 sidecar.json 或 config.toml）。"
        )
    return 0


def _cmd_install_dsh_plugin(args: argparse.Namespace) -> int:
    from ai_connector.deepseek_harness.dsh_plugin import install_dsh_plugin, uninstall_dsh_plugin
    from ai_connector.install_utils import detect_repo_dir

    if args.uninstall:
        res = uninstall_dsh_plugin(
            dsh_home=args.dsh_home,
            profile=args.dsh_profile,
            backup_existing=True,
        )
        if res["removed"]:
            print(f"已从 DeepSeek Harness 配置移除 ai-connector 托管区块: {res['cordis_patch_path']}")
            if res.get("backup_path"):
                print(f"原文件备份: {res['backup_path']}")
        else:
            print(f"未发现 ai-connector 托管区块，无需修改: {res['cordis_patch_path']}")
        return 0

    repo_dir = detect_repo_dir(args.repo_dir)
    res = install_dsh_plugin(
        dsh_home=args.dsh_home,
        profile=args.dsh_profile,
        assets_dir=args.assets_dir,
        repo_dir=repo_dir,
        config_path=args.config,
        channel=args.channel,
        keep_alive_on_exit=bool(args.keep_alive_on_exit),
        include_hooks_bridge=bool(args.with_hooks_bridge),
        include_agent_adapter=not bool(args.no_agent_adapter),
        dsh_agent_id=args.dsh_agent_id,
        agent_adapter_approval_bridge_enabled=not bool(args.no_approval_bridge),
        agent_adapter_approval_timeout_seconds=float(args.approval_timeout),
        agent_adapter_approval_scope=args.approval_scope,
        agent_adapter_delegated_approval_policy=args.delegated_approval_policy,
        agent_adapter_question_bridge_enabled=not bool(args.no_question_bridge),
        agent_adapter_question_timeout_seconds=float(args.question_timeout),
        agent_adapter_continued_questions_enabled=not bool(args.no_continued_questions),
        agent_adapter_continued_question_timeout_seconds=float(args.continued_question_timeout),
        agent_adapter_attachments_enabled=not bool(args.no_attachments),
        backup_existing=True,
    )
    print(f"已生成 DeepSeek Harness 自启插件: {res['autostart_mjs_path']}")
    if res.get("agent_adapter_mjs_path"):
        print(f"已生成 DeepSeek Harness 原生 Agent adapter: {res['agent_adapter_mjs_path']}")
    print(f"已生成 DeepSeek Harness 专用 Hooks: {res['hooks_json_path']}")
    print(f"已安全合并 Cordis 配置: {res['cordis_patch_path']}")
    print(f"Cordis 已挂载插件: {', '.join(res['plugin_ids'])}")
    if res.get("patch_backup_path"):
        print(f"原 cordis.patch.yml 已备份至: {res['patch_backup_path']}")
    print(
        "请重启 DeepSeek Harness 桌面端使配置生效："
        "打开客户端将自动启用 Core Gateway，关闭客户端默认自动退出。"
    )
    if args.channel in {"auto", "feishu"}:
        print(
            "提示：若使用 feishu 通道，请将 AI_CONNECTOR_FEISHU_APP_ID 与 AI_CONNECTOR_FEISHU_APP_SECRET "
            "配置为系统/用户级持久化环境变量并重启 DeepSeek Harness（切勿写入 cordis.patch.yml 或 config.toml）。"
        )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口函数。"""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    try:
        if args.command == "setup":
            return _cmd_setup(args)
        if args.command == "scan":
            return _cmd_scan(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "init":
            return _cmd_init(args)
        if args.command == "config":
            return _cmd_config(args)
        if args.command == "plan-hash":
            return _cmd_plan_hash(args)
        if args.command == "gateway":
            return _cmd_gateway(args)
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "mcp":
            return _cmd_mcp(args)
        if args.command == "agent-worker":
            return _cmd_agent_worker(args)
        if args.command == "codex-register":
            return _cmd_codex_register(args)
        if args.command == "codex-wait":
            return _cmd_codex_wait(args)
        if args.command == "test-feishu":
            return _cmd_test_feishu(args)
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "desktop-bridge":
            return _cmd_desktop_bridge(args)
        if args.command == "install-desktop-bridge":
            return _cmd_install_desktop_bridge(args)
        if args.command == "install-gateway-sidecar":
            return _cmd_install_gateway_sidecar(args)
        if args.command == "install-dsh-plugin":
            return _cmd_install_dsh_plugin(args)
    except (
        ConfigError,
        FileNotFoundError,
        json.JSONDecodeError,
        JCSValidationError,
        OSError,
        RuntimeError,
        ValueError,
    ) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
