"""服务器时间查询工具。"""

from __future__ import annotations

import re
from datetime import datetime, timezone

_TIME_QUERY = re.compile(
    r"(?:距离|还[有剩差]|再过|倒计时).{0,12}(?:几天|多少天|几个月)|"
    r"(?:今天|明天|后天|昨天|今年).{0,8}生日(?:吗|嘛|么|[？?]|过了)|"
    r"(?:今天|明天|后天|昨天)是(?:不是)?你的?生日|"
    r"生日.{0,10}(?:今天|明天|后天|昨天|今年|过了[吗没]|快到了)|"
    r"几点|几时|几号|几月|哪天|星期几|周几|礼拜几|哪一年|哪年|今天是?什么日子|"
    r"日期|时区|时间戳|报时|北京时间|当地时间|服务器时间|"
    r"(?:现在|当前|此刻|今天|明天|昨天).{0,8}(?:时间|星期|周[一二三四五六日天]|[几哪]年)|"
    r"^时间[?？]?$|(?:查|报|告诉我)(?:一下|下)?时间|现在是什么时候|what (?:time|day|date)|"
    r"\b(?:time ?zone|timestamp|current time|time now|today's date)\b",
    re.IGNORECASE,
)

_CALENDAR_EVENT = re.compile(r"生日|纪念日|假期|过年|放假|开学|春节|国庆|元旦")
_COUNTDOWN = re.compile(r"还[有剩差]多久|几天后|倒计时|多久才到|多久就到")
# 去掉固定日期问法，保留同一条消息中独立的时间问题。
_BIRTH_DATE = re.compile(
    r"生日(?:是|在|定在|到底是)?\s*(?:几月(?:几[号日])?|几号|哪天|哪一天|日期)|"
    r"(?:几月(?:几[号日])?|几号|哪天|哪一天)(?:是你的?|过)生日"
)
_GREETING = re.compile(
    r"(?:早|早安|早上好|上午好|中午好|午安|下午好|晚上好|晚安)[呀啊哇哦啦嘛~～!！。?？…\s]*"
)


def greeting_context(text: str, name: str, timestamp: str | None) -> str:
    """只给时段问候补充当时的时间，不触发报时工具或指定答法。"""
    greeting = text.strip().removeprefix(name).lstrip(" ，,、")
    if not _GREETING.fullmatch(greeting):
        return ""
    try:
        moment = datetime.fromisoformat(timestamp) if timestamp else datetime.now()
    except (TypeError, ValueError):
        moment = datetime.now()
    return (
        f"这边收到问候时是 {moment:%H:%M}。问候和时段明显对不上时，可以顺口打趣。"
        "不必报时、纠正对方或假定对方刚起床。"
    )


def should_offer(text: str) -> bool:
    if _COUNTDOWN.search(text) and _CALENDAR_EVENT.search(text):
        return True
    if "生日" in text:
        text = _BIRTH_DATE.sub("生日", text)
    return bool(_TIME_QUERY.search(text))


TOOL = {
    "type": "function",
    "function": {
        "name": "get_server_time",
        "description": "查询服务器当前时间、日期、星期、时区和时间戳。",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
}


def run() -> dict:
    """返回服务器本地时间和 UTC 时间。"""
    local = datetime.now().astimezone()
    utc = local.astimezone(timezone.utc)
    offset = local.strftime("%z")
    offset_display = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
    return {
        "ok": True,
        "server_time": local.strftime("%Y-%m-%d %H:%M:%S"),
        "date": local.strftime("%Y-%m-%d"),
        "time": local.strftime("%H:%M:%S"),
        "weekday": local.strftime("%A"),
        "weekday_cn": (
            "星期一",
            "星期二",
            "星期三",
            "星期四",
            "星期五",
            "星期六",
            "星期日",
        )[local.weekday()],
        "timezone": str(local.tzinfo),
        "utc_offset": offset_display,
        "utc_time": utc.strftime("%Y-%m-%d %H:%M:%S"),
        "unix_timestamp": int(local.timestamp()),
    }
