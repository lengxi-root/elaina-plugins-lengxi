"""统一识别框架里主动发送、普通回复和媒体回复的回执。"""

from __future__ import annotations


def confirmed(result: object) -> bool | None:
    """True 已确认，False 明确失败，None 未提供可验证的回执。"""
    if isinstance(result, tuple) and result and isinstance(result[0], bool):
        # send_to_user / send_to_group 返回 (ok, data, payload)。
        return result[0]
    if isinstance(result, bool):
        return result
    if not isinstance(result, dict):
        return None
    if result.get("code") not in (None, 0, "0") or result.get("error"):
        return False
    flags = (result.get("ok"), result.get("success"))
    if any(flag is False for flag in flags):
        return False
    if result.get("id") or result.get("message_id") or any(flag is True for flag in flags):
        return True
    return None
