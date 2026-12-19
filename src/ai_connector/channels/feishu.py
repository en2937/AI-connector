"""飞书（Lark/Feishu）WebSocket 长连接与双向交互式卡片适配器。

基于官方 `lark-oapi` SDK 实现：
1. 纯出站 WebSocket 长连接，免公网 IP 穿透校园/实验室网络；
2. Card JSON 2.0 四色状态顶栏（blue / green / orange / red）；
3. 按钮回调 3 秒内秒回 `P2CardActionTriggerResponse`（Toast + 原地刷新卡片）；
4. 支持直接回复卡片文本作为拒绝/纠偏原因回传给 Agent；
5. 惰性导入 `lark_oapi`，确保轻量 CLI 与 Hook 入口冷启动零额外开销。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from ai_connector.channels.base import (
    CardActionAck,
    CardActionCallback,
    ChannelDelivery,
    ChannelHandlers,
    IncomingMessage,
    InteractionChannel,
    LauncherActionCallback,
    MediaUploadResult,
)
from ai_connector.config import MobileConfig, read_env_var
from ai_connector.gateway.info_generator import DualLayerPayload, format_source_label
from ai_connector.protocol import AgentState

_AT_MENTION_RE = re.compile(r"@_user_\d+")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")


def build_feishu_card_json(
    payload: DualLayerPayload,
    *,
    interactive: bool = True,
) -> dict[str, Any]:
    """将双层载荷渲染为飞书 Card JSON 2.0 交互卡片结构。"""
    card = payload.card_payload
    source_label = format_source_label(card.source)
    subtitle_text = card.subtitle or ""
    if card.source and f"[{source_label}]" not in subtitle_text:
        subtitle_text = f"[{source_label}] {subtitle_text}".strip()
    privacy_labels = {
        "strict": "strict（本地强脱敏）",
        "blind": "blind（零明文盲推）",
        "debug": "debug（调试-仍脱敏密钥）",
    }
    detail_lines = [f"- **{k}**：{v}" for k, v in card.detail_fields]
    if not any(k == "隐私模式" for k, _ in card.detail_fields):
        detail_lines.append(
            f"- **隐私模式**：{privacy_labels.get(card.privacy_mode, card.privacy_mode)}"
        )
    if card.plan_hash:
        detail_lines.append(f"- **PlanHash**：`{card.plan_hash}`")

    kind = card.interaction_kind
    if kind == "ask_question":
        detail_heading = "**待人工判断的问题**"
    elif kind in {"task_followup", "task_result"}:
        detail_heading = "**任务完成情况**"
    else:
        detail_heading = "**执行细节 / 事件摘要**"

    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": f"**摘要**：{card.voice_brief}",
        },
        {
            "tag": "markdown",
            "content": "\n".join(detail_lines),
        },
        {
            "tag": "markdown",
            "content": f"{detail_heading}\n```text\n{card.command_or_summary}\n```",
        },
    ]

    if card.detail_url:
        elements.append(
            {
                "tag": "markdown",
                "content": f"[🔗 查看本机只读详情（需 Bearer 鉴权）]({card.detail_url})",
            }
        )

    if card.risk_reason:
        elements.append(
            {
                "tag": "markdown",
                "content": f"**风险判定说明**：{card.risk_reason}",
            }
        )

    if card.embedded_images:
        for img_key, alt_text in card.embedded_images:
            elements.append(
                {
                    "tag": "img",
                    "img_key": img_key,
                    "preview": True,
                    "alt": {
                        "tag": "plain_text",
                        "content": (alt_text or "结果图片")[:100],
                    },
                }
            )

    if card.attachment_notes:
        elements.append(
            {
                "tag": "markdown",
                "content": "**结果附件与审计**\n" + "\n".join(card.attachment_notes),
            }
        )

    if kind == "task_followup":
        show_actions = interactive and bool(card.approval_id) and bool(card.plan_hash)
    else:
        show_actions = (
            interactive
            and payload.state == AgentState.NEED_APPROVAL
            and bool(card.approval_id)
            and bool(card.plan_hash)
        )

    if show_actions:
        elements.append({"tag": "hr"})
        if kind == "task_followup":
            elements.append(
                {
                    "tag": "button",
                    "element_id": "btn_finish_turn",
                    "type": "default",
                    "size": "medium",
                    "width": "fill",
                    "text": {
                        "tag": "plain_text",
                        "content": "✅ 知道了，结束本轮",
                    },
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": {
                                "approval_id": card.approval_id,
                                "plan_hash": card.plan_hash,
                                "action": "deny",
                            },
                        }
                    ],
                }
            )
            elements.append(
                {
                    "tag": "markdown",
                    "content": "💬 *提示：直接回复本卡片消息，即可发送下一步运行指令让 Agent 继续执行。*",
                }
            )
        elif kind == "ask_question":
            desktop_question = (card.approval_id or "").startswith("apr_codex_async_")
            if desktop_question and not card.options:
                elements.append({"tag": "markdown", "content": "请直接回复本卡片输入答案。"})
            elif card.options:
                if desktop_question and any(len(opt) > 50 for opt in card.options):
                    full_options = "\n".join(f"{i}. {opt}" for i, opt in enumerate(card.options, 1))
                    elements.append({"tag": "markdown", "content": f"```text\n{full_options}\n```"})
                for idx, opt in enumerate(card.options[:8 if desktop_question else 6]):
                    elements.append(
                        {
                            "tag": "button",
                            "element_id": f"btn_opt_{idx}",
                            "type": "primary" if idx == 0 else "default",
                            "size": "medium",
                            "width": "fill",
                            "text": {
                                "tag": "plain_text",
                                "content": (f"{idx + 1}. {opt}" if desktop_question else opt)[:50],
                            },
                            "behaviors": [
                                {
                                    "type": "callback",
                                    "value": {
                                        "approval_id": card.approval_id,
                                        "plan_hash": card.plan_hash,
                                        "action": "allow",
                                        "selected_option": opt,
                                    },
                                }
                            ],
                        }
                    )
            else:
                elements.append(
                    {
                        "tag": "column_set",
                        "flex_mode": "none",
                        "background_style": "default",
                        "columns": [
                            {
                                "tag": "column",
                                "width": "weighted",
                                "weight": 1,
                                "elements": [
                                    {
                                        "tag": "button",
                                        "element_id": "btn_approve",
                                        "type": "primary",
                                        "size": "medium",
                                        "width": "fill",
                                        "text": {
                                            "tag": "plain_text",
                                            "content": "✅ 确认继续",
                                        },
                                        "behaviors": [
                                            {
                                                "type": "callback",
                                                "value": {
                                                    "approval_id": card.approval_id,
                                                    "plan_hash": card.plan_hash,
                                                    "action": "allow",
                                                },
                                            }
                                        ],
                                    }
                                ],
                            },
                            {
                                "tag": "column",
                                "width": "weighted",
                                "weight": 1,
                                "elements": [
                                    {
                                        "tag": "button",
                                        "element_id": "btn_deny",
                                        "type": "danger",
                                        "size": "medium",
                                        "width": "fill",
                                        "text": {
                                            "tag": "plain_text",
                                            "content": "⛔ 取消",
                                        },
                                        "behaviors": [
                                            {
                                                "type": "callback",
                                                "value": {
                                                    "approval_id": card.approval_id,
                                                    "plan_hash": card.plan_hash,
                                                    "action": "deny",
                                                },
                                            }
                                        ],
                                    }
                                ],
                            },
                        ],
                    }
                )
            elements.append(
                {
                    "tag": "markdown",
                    "content": "💬 *提示：请点击上方选项，或直接回复本卡片消息输入自定义答案。*",
                }
            )
        else:
            elements.append(
                {
                    "tag": "column_set",
                    "flex_mode": "none",
                    "background_style": "default",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "weighted",
                            "weight": 1,
                            "elements": [
                                {
                                    "tag": "button",
                                    "element_id": "btn_approve",
                                    "type": "primary",
                                    "size": "medium",
                                    "width": "fill",
                                    "text": {
                                        "tag": "plain_text",
                                        "content": "✅ 批准执行",
                                    },
                                    "behaviors": [
                                        {
                                            "type": "callback",
                                            "value": {
                                                "approval_id": card.approval_id,
                                                "plan_hash": card.plan_hash,
                                                "action": "allow",
                                            },
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            "tag": "column",
                            "width": "weighted",
                            "weight": 1,
                            "elements": [
                                {
                                    "tag": "button",
                                    "element_id": "btn_deny",
                                    "type": "danger",
                                    "size": "medium",
                                    "width": "fill",
                                    "text": {
                                        "tag": "plain_text",
                                        "content": "⛔ 拒绝执行",
                                    },
                                    "behaviors": [
                                        {
                                            "type": "callback",
                                            "value": {
                                                "approval_id": card.approval_id,
                                                "plan_hash": card.plan_hash,
                                                "action": "deny",
                                            },
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                }
            )

            for idx, opt in enumerate(card.options[:4]):
                prefix = f"✅ 批准执行预案 {idx + 1}："
                remaining = 50 - len(prefix.encode("utf-16-le")) // 2
                visible = opt.encode("utf-16-le", errors="replace")[:remaining * 2].decode(
                    "utf-16-le", errors="ignore"
                )
                elements.append(
                    {
                        "tag": "button",
                        "element_id": f"btn_opt_{idx}",
                        "type": "default",
                        "size": "small",
                        "width": "fill",
                        "text": {
                            "tag": "plain_text",
                            "content": prefix + visible,
                        },
                        "behaviors": [
                            {
                                "type": "callback",
                                "value": {
                                    "approval_id": card.approval_id,
                                    "plan_hash": card.plan_hash,
                                    "action": "allow",
                                    "selected_option": opt,
                                },
                            }
                        ],
                    }
                )

            elements.append(
                {
                    "tag": "markdown",
                    "content": "💡 *点击预案 = 批准原操作并按该预案执行；拒绝请点红色「⛔ 拒绝执行」按钮；直接回复本卡片文本可作为拒绝/纠偏原因。*",
                }
            )
    elif card.status_note or card.reply_hint:
        elements.append({"tag": "hr"})
        if card.status_note:
            elements.append(
                {
                    "tag": "markdown",
                    "content": f"**状态回执**：{card.status_note}",
                }
            )
        if card.reply_hint:
            elements.append(
                {
                    "tag": "markdown",
                    "content": card.reply_hint,
                }
            )

    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "header": {
            "template": card.header_template,
            "title": {
                "tag": "plain_text",
                "content": card.title,
            },
            "subtitle": {
                "tag": "plain_text",
                "content": subtitle_text,
            },
        },
        "body": {
            "elements": elements,
        },
    }


def _truncate_option_text(text: str, max_len: int = 48) -> str:
    cleaned = " ".join((text or "").split()).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1] + "…"


def build_launcher_card_json(
    *,
    panel_id: str,
    projects: list[tuple[str, str]],
    selected_project_id: str,
    conversations: list[tuple[str, str]],
    selected_conversation_id: str = "__NEW__",
    selected_mode: str = "default",
    prefill_prompt: str = "",
    workspace_summary: str = "",
    agents: list[tuple[str, str]] | None = None,
    selected_agent_id: str = "",
) -> dict[str, Any]:
    """渲染飞书 Card JSON 2.0 远程任务启动器面板（支持工作区->对话级联选择）。"""
    proj_options = [
        {
            "text": {"tag": "plain_text", "content": _truncate_option_text(label)},
            "value": pid,
        }
        for pid, label in projects[:50]
    ]
    if not proj_options:
        proj_options = [
            {
                "text": {"tag": "plain_text", "content": "暂无工作区（请先点击下方新建）"},
                "value": "__EMPTY__",
            }
        ]
        effective_project_id = "__EMPTY__"
    else:
        valid_pids = {opt["value"] for opt in proj_options}
        effective_project_id = (
            selected_project_id
            if selected_project_id in valid_pids
            else proj_options[0]["value"]
        )

    conv_options = [
        {
            "text": {"tag": "plain_text", "content": "✨ 开启新对话"},
            "value": "__NEW__",
        }
    ]
    for cid, label in conversations[:20]:
        conv_options.append(
            {
                "text": {"tag": "plain_text", "content": _truncate_option_text(label)},
                "value": cid,
            }
        )
    valid_cids = {opt["value"] for opt in conv_options}
    effective_conv_id = (
        selected_conversation_id if selected_conversation_id in valid_cids else "__NEW__"
    )

    mode_choices = [
        ("default", "默认模式 (default)"),
        ("plan", "先做计划 (plan)"),
        ("accept-edits", "自动编辑 (accept-edits)"),
        ("auto", "全自动 (auto)"),
    ]
    mode_options = [
        {"text": {"tag": "plain_text", "content": label}, "value": val}
        for val, label in mode_choices
    ]
    effective_mode = (
        selected_mode
        if selected_mode in {m[0] for m in mode_choices}
        else "default"
    )

    agent_choices = list(agents or [])
    agent_options: list[dict[str, Any]] = []
    effective_agent_id = ""
    if agent_choices:
        agent_options = [
            {
                "text": {"tag": "plain_text", "content": _truncate_option_text(label)},
                "value": aid,
            }
            for aid, label in agent_choices[:30]
        ]
        valid_aids = {opt["value"] for opt in agent_options}
        effective_agent_id = (
            selected_agent_id if selected_agent_id in valid_aids else agent_options[0]["value"]
        )

    prompt_input: dict[str, Any] = {
        "tag": "input",
        "element_id": "input_task_prompt",
        "name": "prompt",
        "required": True,
        "max_length": 1000,
        "width": "fill",
        "label": {"tag": "plain_text", "content": "任务指令"},
        "label_position": "top",
        "placeholder": {"tag": "plain_text", "content": "输入要让 Agent 执行的任务指令..."},
    }
    if prefill_prompt.strip():
        prompt_input["default_value"] = prefill_prompt.strip()[:1000]

    elements: list[dict[str, Any]] = []
    if workspace_summary:
        elements.append(
            {
                "tag": "markdown",
                "content": workspace_summary,
            }
        )

    if agent_options:
        elements.extend(
            [
                {
                    "tag": "select_static",
                    "element_id": "select_agent",
                    "name": "agent_select",
                    "width": "fill",
                    "initial_option": effective_agent_id,
                    "placeholder": {"tag": "plain_text", "content": "选择执行 Agent"},
                    "options": agent_options,
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": {
                                "kind": "remote_launcher",
                                "action": "select_agent",
                                "panel_id": panel_id,
                            },
                        }
                    ],
                },
                {
                    "tag": "markdown",
                    "content": "🤖 *执行 Agent 来自 AgentRegistry；标签展示启用状态与能力，未启用或未授权目标会被网关拒绝。*",
                },
            ]
        )

    # 需要即时级联回调的 select_static 必须置于 form 外部
    elements.extend(
        [
            {
                "tag": "select_static",
                "element_id": "select_project",
                "name": "project_select",
                "width": "fill",
                "initial_option": effective_project_id,
                "placeholder": {"tag": "plain_text", "content": "选择工作区"},
                "options": proj_options,
                "behaviors": [
                    {
                        "type": "callback",
                        "value": {
                            "kind": "remote_launcher",
                            "action": "select_project",
                            "panel_id": panel_id,
                        },
                    }
                ],
            },
            {
                "tag": "select_static",
                "element_id": "select_conversation",
                "name": "conversation_select",
                "width": "fill",
                "initial_option": effective_conv_id,
                "placeholder": {"tag": "plain_text", "content": "选择对话或开启新对话"},
                "options": conv_options,
                "behaviors": [
                    {
                        "type": "callback",
                        "value": {
                            "kind": "remote_launcher",
                            "action": "select_conversation",
                            "panel_id": panel_id,
                        },
                    }
                ],
            },
            {
                "tag": "select_static",
                "element_id": "select_mode",
                "name": "mode_select",
                "width": "fill",
                "initial_option": effective_mode,
                "placeholder": {"tag": "plain_text", "content": "选择执行模式"},
                "options": mode_options,
                "behaviors": [
                    {
                        "type": "callback",
                        "value": {
                            "kind": "remote_launcher",
                            "action": "select_mode",
                            "panel_id": panel_id,
                        },
                    }
                ],
            },
            {
                "tag": "column_set",
                "flex_mode": "none",
                "background_style": "default",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "elements": [
                            {
                                "tag": "button",
                                "element_id": "btn_open_new_ws",
                                "type": "default",
                                "size": "small",
                                "width": "fill",
                                "text": {"tag": "plain_text", "content": "➕ 新建工作区"},
                                "behaviors": [
                                    {
                                        "type": "callback",
                                        "value": {
                                            "kind": "remote_launcher",
                                            "action": "open_new_workspace",
                                            "panel_id": panel_id,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "elements": [
                            {
                                "tag": "button",
                                "element_id": "btn_refresh_panel",
                                "type": "default",
                                "size": "small",
                                "width": "fill",
                                "text": {"tag": "plain_text", "content": "🔄 刷新列表"},
                                "behaviors": [
                                    {
                                        "type": "callback",
                                        "value": {
                                            "kind": "remote_launcher",
                                            "action": "refresh_panel",
                                            "panel_id": panel_id,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            },
            {"tag": "hr"},
            {
                "tag": "form",
                "element_id": "form_launch_task",
                "name": "form_launch_task",
                "direction": "vertical",
                "elements": [
                    prompt_input,
                    {
                        "tag": "button",
                        "element_id": "btn_submit_task",
                        "name": "btn_submit_task",
                        "form_action_type": "submit",
                        "type": "primary",
                        "size": "medium",
                        "width": "fill",
                        "text": {"tag": "plain_text", "content": "🚀 开始执行"},
                        "behaviors": [
                            {
                                "type": "callback",
                                "value": {
                                    "kind": "remote_launcher",
                                    "action": "submit_task",
                                    "panel_id": panel_id,
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "tag": "markdown",
                "content": "💡 *提示：也可直接回复本卡片消息发送文字指令。*",
            },
        ]
    )

    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": "AI-connector · 发起远程任务"},
            "subtitle": {
                "tag": "plain_text",
                "content": f"面板 {panel_id} · 选择工作区与对话后下发指令",
            },
        },
        "body": {"elements": elements},
    }


def build_new_workspace_card_json(
    *,
    panel_id: str,
    base_dir_display: str,
) -> dict[str, Any]:
    """渲染飞书 Card JSON 2.0 新建工作区表单卡片。"""
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": f"将在 `{base_dir_display}` 下创建独立目录并自动登记为可用工作区。",
        },
        {
            "tag": "form",
            "element_id": "form_new_workspace",
            "name": "form_new_workspace",
            "direction": "vertical",
            "elements": [
                {
                    "tag": "input",
                    "element_id": "in_ws_name",
                    "name": "workspace_name",
                    "required": True,
                    "max_length": 64,
                    "width": "fill",
                    "label": {"tag": "plain_text", "content": "工作区名称"},
                    "label_position": "top",
                    "placeholder": {
                        "tag": "plain_text",
                        "content": "例如：paper-ablation-2026（禁止路径分隔符）",
                    },
                },
                {
                    "tag": "input",
                    "element_id": "in_init_prompt",
                    "name": "initial_prompt",
                    "required": False,
                    "max_length": 1000,
                    "width": "fill",
                    "label": {"tag": "plain_text", "content": "初始任务指令（可选）"},
                    "label_position": "top",
                    "placeholder": {
                        "tag": "plain_text",
                        "content": "留空则创建后返回选择；填写则立即开始执行",
                    },
                },
                {
                    "tag": "button",
                    "element_id": "btn_create_ws",
                    "name": "btn_create_ws",
                    "form_action_type": "submit",
                    "type": "primary",
                    "size": "medium",
                    "width": "fill",
                    "text": {"tag": "plain_text", "content": "✅ 创建工作区"},
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": {
                                "kind": "remote_launcher",
                                "action": "create_workspace",
                                "panel_id": panel_id,
                            },
                        }
                    ],
                },
            ],
        },
        {"tag": "hr"},
        {
            "tag": "button",
            "element_id": "btn_back_launcher",
            "type": "default",
            "size": "small",
            "width": "fill",
            "text": {"tag": "plain_text", "content": "↩️ 返回任务启动器"},
            "behaviors": [
                {
                    "type": "callback",
                    "value": {
                        "kind": "remote_launcher",
                        "action": "back_to_launcher",
                        "panel_id": panel_id,
                    },
                }
            ],
        },
    ]

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": "AI-connector · 新建工作区"},
            "subtitle": {
                "tag": "plain_text",
                "content": f"安全父目录：{base_dir_display}",
            },
        },
        "body": {"elements": elements},
    }


def build_remote_task_running_card_json(
    *,
    task_id: str,
    project_name: str,
    conversation_label: str,
    mode: str,
    prompt_preview: str,
    status_note: str = "任务正在本地后台执行中，完成后将自动推送任务摘要卡片...",
    interactive: bool = True,
    header_template: str = "blue",
    title: str = "AI-connector · 远程任务运行中",
) -> dict[str, Any]:
    """渲染远程任务执行中状态卡片（含中止按钮；终结后刷新去除按钮）。"""
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": (
                f"- **任务 ID**：`{task_id}`\n"
                f"- **工作区**：{project_name}\n"
                f"- **对话**：{conversation_label}\n"
                f"- **执行模式**：{mode}"
            ),
        },
        {
            "tag": "markdown",
            "content": f"**指令预览**\n```text\n{prompt_preview}\n```",
        },
        {"tag": "hr"},
    ]

    if interactive:
        elements.append(
            {
                "tag": "button",
                "element_id": "btn_cancel_task",
                "type": "danger",
                "size": "small",
                "width": "fill",
                "text": {"tag": "plain_text", "content": "⏹ 中止任务"},
                "behaviors": [
                    {
                        "type": "callback",
                        "value": {
                            "kind": "remote_launcher",
                            "action": "cancel_task",
                            "task_id": task_id,
                        },
                    }
                ],
            }
        )
    else:
        elements.append(
            {
                "tag": "markdown",
                "content": f"**状态回执**：{status_note}",
            }
        )

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": header_template,
            "title": {"tag": "plain_text", "content": title},
            "subtitle": {"tag": "plain_text", "content": f"任务 {task_id} · {project_name}"},
        },
        "body": {"elements": elements},
    }


def build_remote_task_result_card_json(
    *,
    task_id: str,
    project_name: str,
    conversation_id: str | None,
    mode: str,
    voice_brief: str,
    summary_text: str,
    success: bool,
    privacy_mode: str = "strict",
    error_text: str | None = None,
    status_label: str = "已完成",
) -> dict[str, Any]:
    """渲染远程任务完成/异常结果卡片，支持直接回复继续同一对话。"""
    conv_short = f"`{conversation_id[:8]}`" if conversation_id else "未返回"
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": f"**摘要**：{voice_brief}",
        },
        {
            "tag": "markdown",
            "content": (
                f"- **任务 ID**：`{task_id}`\n"
                f"- **工作区**：{project_name}\n"
                f"- **对话 ID**：{conv_short}\n"
                f"- **执行模式**：{mode}\n"
                f"- **隐私模式**：{privacy_mode}"
            ),
        },
        {
            "tag": "markdown",
            "content": f"**任务完成情况**\n```text\n{summary_text}\n```",
        },
    ]
    if error_text:
        elements.append(
            {
                "tag": "markdown",
                "content": f"**异常详情**：{error_text}",
            }
        )

    elements.append({"tag": "hr"})
    elements.append(
        {
            "tag": "markdown",
            "content": "💬 *直接回复本卡片消息，即可在同一对话中继续下发后续任务（无 300 秒超时限制）。*",
        }
    )

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": "green" if success else "red",
            "title": {"tag": "plain_text", "content": f"AI-connector · 远程任务{status_label}"},
            "subtitle": {"tag": "plain_text", "content": f"任务 {task_id} · 工作区 {project_name}"},
        },
        "body": {"elements": elements},
    }


def _clean_extracted_text(text: str) -> str:
    """清理飞书 @ 占位符、零宽字符与不间断空格。"""
    cleaned = _AT_MENTION_RE.sub("", text)
    cleaned = _ZERO_WIDTH_RE.sub("", cleaned)
    cleaned = cleaned.replace("\u00a0", " ")
    return cleaned.strip()


def _extract_reply_text(raw_content: str | None) -> str:
    """解析飞书文本消息 JSON 并清理 @机器人 占位符与零宽字符。"""
    if not raw_content:
        return ""
    try:
        parsed = json.loads(raw_content)
        text = str(parsed.get("text", ""))
    except (json.JSONDecodeError, TypeError, AttributeError):
        text = str(raw_content)
    return _clean_extracted_text(text)


def _extract_post_text(raw_content: str | None) -> str:
    """解析飞书富文本 post 消息 JSON，提取纯文本并清理 @ 占位符与零宽字符。"""
    if not raw_content:
        return ""
    try:
        parsed = json.loads(raw_content)
    except (json.JSONDecodeError, TypeError, AttributeError):
        return ""
    if not isinstance(parsed, dict):
        return ""

    body = parsed
    if "content" not in body:
        for val in parsed.values():
            if isinstance(val, dict) and "content" in val:
                body = val
                break

    parts: list[str] = []
    title = body.get("title")
    if isinstance(title, str) and title.strip():
        parts.append(title.strip())

    rows = body.get("content")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, list):
                continue
            line_buf: list[str] = []
            for elem in row:
                if not isinstance(elem, dict):
                    continue
                if elem.get("tag") == "text":
                    t = elem.get("text")
                    if isinstance(t, str):
                        line_buf.append(t)
            line_text = "".join(line_buf).strip()
            if line_text:
                parts.append(line_text)
    return _clean_extracted_text("\n".join(parts))


class FeishuChannel(InteractionChannel):
    """基于 lark-oapi WebSocket 长连接与交互卡片的飞书通道适配器。"""

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        receive_id: str,
        receive_id_type: str = "chat_id",
        domain: str = "https://open.feishu.cn",
        api_client: Any = None,
        ws_client_factory: Callable[..., Any] | None = None,
    ) -> None:
        if not app_id or not app_secret:
            raise ValueError("FeishuChannel 需要有效的 app_id 与 app_secret")
        if not receive_id:
            raise ValueError("FeishuChannel 需要有效的 receive_id")

        self._app_id = app_id
        self._app_secret = app_secret
        self._receive_id = receive_id
        self._receive_id_type = receive_id_type
        self._domain = domain
        self._api_client = api_client
        self._ws_client_factory = ws_client_factory

        self._lock = threading.RLock()
        self._handlers: ChannelHandlers | None = None
        self._connected = False
        self._stopping = False
        self._last_error: str | None = None
        self._ws_thread: threading.Thread | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._ws_client: Any = None

    @classmethod
    def from_config(cls, config: MobileConfig) -> FeishuChannel:
        """从 MobileConfig 及对应环境变量构建飞书通道实例（不落盘明文密钥）。"""
        app_id = read_env_var(config.feishu_app_id_env)
        app_secret = read_env_var(config.feishu_app_secret_env)
        if not app_id or not app_secret:
            raise ValueError(
                f"缺少飞书凭据环境变量: {config.feishu_app_id_env} / {config.feishu_app_secret_env}"
            )
        if not config.feishu_receive_id:
            raise ValueError("mobile.feishu_receive_id 不能为空")
        return cls(
            app_id=app_id,
            app_secret=app_secret,
            receive_id=config.feishu_receive_id,
            receive_id_type=config.feishu_receive_id_type,
            domain=config.feishu_domain,
        )

    @property
    def name(self) -> str:
        return "feishu"

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def last_error(self) -> str | None:
        """返回最近一次后台长连接异常信息（如有）。"""
        with self._lock:
            return self._last_error

    def _get_api_client(self) -> Any:
        if self._api_client is None:
            import lark_oapi as lark

            self._api_client = (
                lark.Client.builder()
                .app_id(self._app_id)
                .app_secret(self._app_secret)
                .domain(self._domain)
                .build()
            )
        return self._api_client

    def start(self, handlers: ChannelHandlers) -> None:
        """在后台守护线程中启动 lark-oapi WebSocket 长连接监听。"""
        import lark_oapi as lark
        import lark_oapi.ws.client as lark_ws_client

        with self._lock:
            self._handlers = handlers
            self._stopping = False
            self._last_error = None
            self._connected = True

        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_card_action_trigger(self.handle_card_action_trigger)
            .register_p2_im_message_receive_v1(self.handle_message_receive)
            .build()
        )

        if self._ws_client_factory is not None:
            ws_client = self._ws_client_factory(
                app_id=self._app_id,
                app_secret=self._app_secret,
                event_handler=event_handler,
                domain=self._domain,
            )
        else:
            ws_client = lark.ws.Client(
                app_id=self._app_id,
                app_secret=self._app_secret,
                event_handler=event_handler,
                domain=self._domain,
                log_level=lark.LogLevel.INFO,
                auto_reconnect=True,
            )
        self._ws_client = ws_client

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            # lark_oapi.ws.client 模块在 import 时绑定了全局 loop，需切换至工作线程独立事件循环
            lark_ws_client.loop = loop
            with self._lock:
                self._ws_loop = loop
            disconnect_reason = "feishu_ws_stopped"
            try:
                ws_client.start()
            except Exception as exc:
                disconnect_reason = f"feishu_ws_error: {exc}"
                with self._lock:
                    self._last_error = str(exc)
                print(
                    f"[FeishuChannel] WebSocket 长连接异常退出: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            finally:
                with self._lock:
                    was_stopping = self._stopping
                    self._connected = False
                    cb = self._handlers.on_disconnect if self._handlers else None
                try:
                    loop.close()
                except Exception:
                    pass
                if not was_stopping and cb is not None:
                    cb(disconnect_reason)

        thread = threading.Thread(
            target=_runner,
            name="ai-connector-feishu-ws",
            daemon=True,
        )
        self._ws_thread = thread
        thread.start()

    def stop(self) -> None:
        """关闭飞书 WebSocket 长连接并释放工作线程事件循环。"""
        with self._lock:
            self._stopping = True
            self._connected = False
            loop = self._ws_loop
            ws_client = self._ws_client

        if loop is not None and loop.is_running():
            try:
                if ws_client is not None and hasattr(ws_client, "_disconnect"):
                    asyncio.run_coroutine_threadsafe(ws_client._disconnect(), loop)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)

        if self._ws_thread is not None and self._ws_thread.is_alive():
            self._ws_thread.join(timeout=2.0)

    def send_approval_card(self, payload: DualLayerPayload) -> ChannelDelivery:
        """通过飞书 IM OpenAPI 下发带交互按钮的 Card JSON 2.0 审批卡片。"""
        return self._create_card_message(build_feishu_card_json(payload, interactive=True))

    def send_event_card(self, payload: DualLayerPayload) -> ChannelDelivery:
        """通过飞书 IM OpenAPI 下发状态通知卡片（无交互按钮）。"""
        return self._create_card_message(build_feishu_card_json(payload, interactive=False))

    def update_approval_card(
        self, message_id: str, payload: DualLayerPayload
    ) -> ChannelDelivery:
        """通过 PatchMessageRequest 原地更新既有审批卡片内容。"""
        return self._patch_card_message(
            message_id, build_feishu_card_json(payload, interactive=False)
        )

    def send_raw_card(
        self,
        card_dict: dict[str, Any],
        *,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
    ) -> ChannelDelivery:
        """通过飞书 IM OpenAPI 发送原生 Card JSON 2.0 卡片。"""
        return self._create_card_message(
            card_dict,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
        )

    def update_raw_card(
        self, message_id: str, card_dict: dict[str, Any]
    ) -> ChannelDelivery:
        """原地更新既有原生 Card JSON 2.0 卡片。"""
        return self._patch_card_message(message_id, card_dict)

    def send_text_message(
        self,
        text: str,
        *,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
    ) -> ChannelDelivery:
        """向飞书目标会话发送纯文本提示消息。"""
        return self._send_im_message(
            msg_type="text",
            content_dict={"text": text},
            receive_id=receive_id,
            receive_id_type=receive_id_type,
        )

    def _patch_card_message(
        self, message_id: str, card_dict: dict[str, Any]
    ) -> ChannelDelivery:
        """通过 PatchMessageRequest 原地更新飞书卡片内容。"""
        if not message_id:
            return ChannelDelivery(ok=False, error="missing message_id")
        try:
            from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

            req = (
                PatchMessageRequest.builder()
                .message_id(message_id)
                .request_body(
                    PatchMessageRequestBody.builder()
                    .content(json.dumps(card_dict, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            resp = self._get_api_client().im.v1.message.patch(req)
            if not resp.success():
                return ChannelDelivery(
                    ok=False,
                    error=f"feishu patch failed code={resp.code} msg={resp.msg}",
                )
            return ChannelDelivery(ok=True, message_id=message_id)
        except Exception as exc:
            return ChannelDelivery(ok=False, error=str(exc))

    def _create_card_message(
        self,
        card_dict: dict[str, Any],
        *,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
    ) -> ChannelDelivery:
        return self._send_im_message(
            msg_type="interactive",
            content_dict=card_dict,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
        )

    def _send_im_message(
        self,
        *,
        msg_type: str,
        content_dict: dict[str, Any],
        receive_id: str | None = None,
        receive_id_type: str | None = None,
    ) -> ChannelDelivery:
        """通过飞书 IM OpenAPI 发送指定类型的消息（卡片/文本/图片/文件）。"""
        with self._lock:
            connected = self._connected
        if not connected:
            return ChannelDelivery(ok=False, error="feishu channel disconnected")

        target_id = (receive_id or self._receive_id).strip()
        target_id_type = (
            receive_id_type if receive_id else self._receive_id_type
        ) or self._receive_id_type

        try:
            from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

            req = (
                CreateMessageRequest.builder()
                .receive_id_type(target_id_type)
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(target_id)
                    .msg_type(msg_type)
                    .content(json.dumps(content_dict, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            resp = self._get_api_client().im.v1.message.create(req)
            if not resp.success():
                return ChannelDelivery(
                    ok=False,
                    error=f"feishu send failed code={resp.code} msg={resp.msg}",
                )
            msg_id = getattr(getattr(resp, "data", None), "message_id", None)
            return ChannelDelivery(ok=True, message_id=msg_id)
        except Exception as exc:
            return ChannelDelivery(ok=False, error=str(exc))

    def upload_image(self, image_path: Path) -> MediaUploadResult:
        """上传本地图片到飞书开放平台，返回可用于卡片或消息的 image_key。"""
        with self._lock:
            connected = self._connected
        if not connected:
            return MediaUploadResult(ok=False, error="feishu channel disconnected")

        try:
            from lark_oapi.api.im.v1 import CreateImageRequest, CreateImageRequestBody

            with image_path.open("rb") as fp:
                req = (
                    CreateImageRequest.builder()
                    .request_body(
                        CreateImageRequestBody.builder()
                        .image_type("message")
                        .image(fp)
                        .build()
                    )
                    .build()
                )
                resp = self._get_api_client().im.v1.image.create(req)
            if not resp.success():
                return MediaUploadResult(
                    ok=False,
                    error=(
                        f"feishu image upload failed code={resp.code} msg={resp.msg}"
                        "（请确认已开通 im:resource 权限并发布版本）"
                    ),
                )
            image_key = getattr(getattr(resp, "data", None), "image_key", None)
            if not image_key:
                return MediaUploadResult(
                    ok=False, error="feishu image upload missing image_key"
                )
            return MediaUploadResult(ok=True, media_key=str(image_key))
        except Exception as exc:
            return MediaUploadResult(ok=False, error=str(exc))

    def send_image(
        self, image_path: Path, *, caption: str | None = None
    ) -> ChannelDelivery:
        """上传本地图片并以原生图片消息发送至飞书。"""
        del caption
        upload = self.upload_image(image_path)
        if not upload.ok or not upload.media_key:
            return ChannelDelivery(
                ok=False, error=upload.error or "image upload failed"
            )
        return self._send_im_message(
            msg_type="image",
            content_dict={"image_key": upload.media_key},
        )

    def send_file(
        self, file_path: Path, *, display_name: str | None = None
    ) -> ChannelDelivery:
        """上传本地文件并以原生文件消息发送至飞书（支持手机在线预览与下载）。"""
        with self._lock:
            connected = self._connected
        if not connected:
            return ChannelDelivery(ok=False, error="feishu channel disconnected")

        fname = (display_name or file_path.name).strip() or "attachment.bin"
        ext = file_path.suffix.lower()
        file_type = "opus" if ext == ".opus" else ("mp4" if ext == ".mp4" else "stream")

        try:
            from lark_oapi.api.im.v1 import CreateFileRequest, CreateFileRequestBody

            with file_path.open("rb") as fp:
                req = (
                    CreateFileRequest.builder()
                    .request_body(
                        CreateFileRequestBody.builder()
                        .file_type(file_type)
                        .file_name(fname)
                        .file(fp)
                        .build()
                    )
                    .build()
                )
                resp = self._get_api_client().im.v1.file.create(req)
            if not resp.success():
                return ChannelDelivery(
                    ok=False,
                    error=(
                        f"feishu file upload failed code={resp.code} msg={resp.msg}"
                        "（请确认已开通 im:resource 权限并发布版本）"
                    ),
                )
            file_key = getattr(getattr(resp, "data", None), "file_key", None)
            if not file_key:
                return ChannelDelivery(
                    ok=False, error="feishu file upload missing file_key"
                )
        except Exception as exc:
            return ChannelDelivery(ok=False, error=str(exc))

        return self._send_im_message(
            msg_type="file",
            content_dict={"file_key": str(file_key)},
        )

    def handle_card_action_trigger(self, data: Any) -> Any:
        """处理飞书 card.action.trigger 回调并在 3 秒内返回 ACK + 刷新卡片。"""
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            P2CardActionTriggerResponse,
        )

        event = getattr(data, "event", None)
        action_obj = getattr(event, "action", None)
        value = getattr(action_obj, "value", None) or {}
        if not isinstance(value, dict):
            return P2CardActionTriggerResponse(
                {"toast": {"type": "error", "content": "审批回调载荷格式非法"}}
            )

        operator = getattr(event, "operator", None)
        operator_id = getattr(operator, "open_id", None) or getattr(
            operator, "user_id", None
        )
        context = getattr(event, "context", None)
        open_message_id = getattr(context, "open_message_id", None)

        with self._lock:
            handlers = self._handlers

        if handlers is None:
            return P2CardActionTriggerResponse(
                {"toast": {"type": "error", "content": "网关尚未就绪"}}
            )

        if value.get("kind") == "remote_launcher":
            if handlers.on_launcher_action is None:
                return P2CardActionTriggerResponse(
                    {"toast": {"type": "error", "content": "远程任务启动器尚未启用"}}
                )
            raw_form = getattr(action_obj, "form_value", None)
            form_value = dict(raw_form) if isinstance(raw_form, dict) else {}
            raw_opt = getattr(action_obj, "option", None)
            if raw_opt is None:
                raw_opt = value.get("selected_option")
            selected_opt = str(raw_opt).strip() if raw_opt is not None else None
            ack = handlers.on_launcher_action(
                LauncherActionCallback(
                    action=str(value.get("action") or "").strip(),
                    panel_id=(
                        str(value.get("panel_id")).strip()
                        if value.get("panel_id") is not None
                        else None
                    ),
                    task_id=(
                        str(value.get("task_id")).strip()
                        if value.get("task_id") is not None
                        else None
                    ),
                    selected_option=selected_opt,
                    form_value=form_value,
                    operator_id=operator_id,
                    open_message_id=open_message_id,
                )
            )
            resp_dict: dict[str, Any] = {
                "toast": {
                    "type": ack.toast_type,
                    "content": ack.toast_content,
                }
            }
            if ack.refreshed_raw_card is not None:
                resp_dict["card"] = {"type": "raw", "data": ack.refreshed_raw_card}
            elif ack.refreshed_payload is not None:
                resp_dict["card"] = {
                    "type": "raw",
                    "data": build_feishu_card_json(
                        ack.refreshed_payload, interactive=False
                    ),
                }
            return P2CardActionTriggerResponse(resp_dict)

        approval_id = str(value.get("approval_id") or "").strip()
        plan_hash = str(value.get("plan_hash") or "").strip()
        action = str(value.get("action") or "").strip()
        selected_option = value.get("selected_option")
        if selected_option is not None:
            selected_option = str(selected_option)

        if not approval_id or not plan_hash or action not in {"allow", "deny"}:
            return P2CardActionTriggerResponse(
                {"toast": {"type": "error", "content": "缺少必要审批参数"}}
            )

        form_value = getattr(action_obj, "form_value", None) or {}
        input_value = getattr(action_obj, "input_value", None)
        instruction: str | None = None
        if isinstance(form_value, dict):
            raw_inst = form_value.get("instruction") or form_value.get("reject_reason")
            if isinstance(raw_inst, str) and raw_inst.strip():
                instruction = raw_inst.strip()
        if instruction is None and isinstance(input_value, str) and input_value.strip():
            instruction = input_value.strip()

        ack: CardActionAck = handlers.on_card_action(
            CardActionCallback(
                approval_id=approval_id,
                plan_hash=plan_hash,
                action=action,
                operator_id=operator_id,
                instruction=instruction,
                selected_option=selected_option,
                open_message_id=open_message_id,
            )
        )

        resp_dict = {
            "toast": {
                "type": ack.toast_type,
                "content": ack.toast_content,
            }
        }
        if ack.refreshed_payload is not None:
            resp_dict["card"] = {
                "type": "raw",
                "data": build_feishu_card_json(ack.refreshed_payload, interactive=False),
            }
        return P2CardActionTriggerResponse(resp_dict)

    def handle_message_receive(self, data: Any) -> None:
        """处理用户消息：有 parent_id 走卡片回复路由，无 parent_id 走顶层消息触发器。"""
        event = getattr(data, "event", None)
        message = getattr(event, "message", None)
        if message is None:
            return

        message_type = getattr(message, "message_type", None)
        raw_content = getattr(message, "content", None)
        if message_type == "text":
            cleaned = _extract_reply_text(raw_content)
        elif message_type == "post":
            cleaned = _extract_post_text(raw_content)
        else:
            return

        if not cleaned:
            return

        sender = getattr(event, "sender", None)
        sender_id_obj = getattr(sender, "sender_id", None)
        operator_id = getattr(sender_id_obj, "open_id", None) or getattr(
            sender_id_obj, "user_id", None
        )
        parent_id = getattr(message, "parent_id", None)
        chat_type = getattr(message, "chat_type", None)
        op_short = f"{str(operator_id)[:10]}..." if operator_id else "unknown"
        preview = " ".join(cleaned.split())[:30]
        print(
            f"[FeishuChannel] 收到消息 type={message_type} chat_type={chat_type} "
            f"has_parent={bool(parent_id)} operator={op_short} text={preview!r}",
            file=sys.stderr,
            flush=True,
        )

        with self._lock:
            handlers = self._handlers
        if handlers is None:
            return

        if parent_id:
            if handlers.on_reply_message is not None:
                reply_id = str(getattr(message, "message_id", None) or "").strip() or None
                handlers.on_reply_message(str(parent_id), cleaned, operator_id, reply_id)
            else:
                handlers.on_reply_text(str(parent_id), cleaned, operator_id)
            return

        if handlers.on_incoming_message is not None:
            msg_id = str(getattr(message, "message_id", None) or "").strip()
            chat_id = getattr(message, "chat_id", None)
            handlers.on_incoming_message(
                IncomingMessage(
                    message_id=msg_id,
                    chat_id=str(chat_id) if chat_id is not None else None,
                    chat_type=str(chat_type) if chat_type is not None else None,
                    text=cleaned,
                    operator_id=operator_id,
                )
            )
