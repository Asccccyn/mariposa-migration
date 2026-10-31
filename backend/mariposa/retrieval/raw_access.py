"""原文层访问的共用前提（R3 裁定②，2026-10-30）。

手动 round2 与自动 surface 补查共用**同一份**规则——不复制两份规则，
也不给自动任务伪造手动回执。会话/预算/首轮回执类条件属于手动路径
自己的状态（round2 门禁其余部分），不在此处；此处只放两边都适用的
"原文开关 + 判断层外发许可"。
"""
from __future__ import annotations

from .. import config


def judge_outbound_authorization(policy: dict) -> tuple[bool, str]:
    """判断层外发许可（§4.4 政策分形，与 round2 同一语义）：

    - mode=off：无外发，不要求 provider 许可（bypassed_by_user）；
    - mode=on：当前所选 provider 自己的 source_excerpt 许可
      （provider 无关，不绑具体实现）；
    - unconfigured：无许可（fail-closed）。
    返回 (allowed, basis)。
    """
    from .judges import base as judge_base
    from .judges import factory as judge_factory
    if policy["mode"] == "off":
        return True, "bypassed_by_user"
    if policy["mode"] == "on":
        provider = judge_base.apply_policy_overrides(
            judge_factory.get_provider_by_name(policy["provider"]),
            model_id=policy.get("model_id"),
            allowed_data=(policy.get("allowed_data") or None))
        return "source_excerpt" in provider.outbound_grants(), "provider_grant"
    return False, "unconfigured"


def raw_search_authorized() -> bool:
    """原文开关：recall 运行时总开关 + raw 通道开关（手动/自动同权）。"""
    return bool(config.RECALL_RUNTIME_ENABLED
                and config.RECALL_RAW_FALLBACK_ENABLED)
