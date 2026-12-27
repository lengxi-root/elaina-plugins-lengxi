"""供模型按需读取的人物集工具。"""

from __future__ import annotations

import json
import re

_BACKGROUND_QUERY = re.compile(
    r"人物集|人物关系|世界观|身世|出身|故乡|往事|角色设定|人物背景|什么关系|"
    r"详细地?介绍(?:一?下)?(?:你|自己)|你是谁.{0,5}(?:详细|展开)|"
    r"你.{0,10}(?:故事|过去|背景|经历|过往|冒险|旅途|旅行|去过|"
    r"到过|见过|遇到过|认识(?!你)|师父|师傅|老师|徒弟|家人|父母|朋友|"
    r"(?:为什么|什么时候|怎么)(?:想|要)?(?:当|成为|骑)|横坐|跨坐)|"
    r"怎么认识|谁教你|旅行经历|冒险经历|师父是谁|老师是谁|"
    r"\b(?:backstory|your past|your travels|your family|your teacher)\b",
    re.IGNORECASE,
)
# 单问“你是谁”靠人格本身回答。具体个人资料可直接预取本人的条目。
_PERSONAL_FACT = re.compile(
    r"你(?:今年|现在|的|是)?(?:几岁|多大(?=了|[呢呀啊?？]|$)|"
    r"年龄|来自|家乡|故乡|老家|出生|哪[里儿]人|从哪[里儿]?来)|"
    r"你.{0,8}(?:身高|多高|星座|外貌|长什么样|发色|瞳色|(?:头发|眼睛).{0,5}颜色|"
    r"过敏|爱好|喜好|擅长什么|(?:喜欢|讨厌|爱)(?:吃什么|吃啥|.{0,3}食物))"
)
_BIRTHDAY_QUESTION = re.compile(
    r"你.{0,8}生日(?!快乐|礼物|派对)|生日.{0,6}(?:哪天|几月|几号|什么时候)"
)
_KNOWN_BIRTHDAY = re.compile(r"生日.{0,6}\d{1,2}\s*月\s*\d{1,2}\s*[日号]")


def _rows(config: dict, personality: dict | None = None) -> list[tuple[str, dict]]:
    sets = config.get("character_sets", {})
    if not isinstance(sets, dict):
        return []
    personality_id = str(
        (personality or {}).get("_id") or config.get("active_personality") or ""
    ).strip()
    return [
        (str(set_id), item)
        for set_id, item in sets.items()
        if isinstance(item, dict)
        and item.get("enabled", True)
        and str(item.get("personality_id") or personality_id) == personality_id
    ]


def _matches(name: str, text: str) -> bool:
    return any(
        part.strip() and part.strip().casefold() in text
        for part in re.split(r"[（）()]", name)
    )


def _mentions_character(text: str, rows: list[tuple[str, dict]], persona: str) -> bool:
    """称呼当前人格很常见，仅命中称呼时不需要查阅人物集。"""
    text = text.casefold()
    for set_id, item in rows:
        names = [set_id, item.get("name")]
        names.extend(person.get("name") for person in item.get("characters", []))
        for link in item.get("relationships", []):
            names.extend((link.get("source"), link.get("target")))
        for name in names:
            if not name or name == persona:
                continue
            # 人物名可能以“本名（别名）”保存。
            if _matches(name, text):
                return True
    return False


def related_context(config: dict, personality: dict, query: str) -> str:
    """仅在单一人物集明确命中时预取完整条目。跨集、泛问和超长资料沿用工具。"""
    rows = _rows(config, personality)
    if len(rows) != 1 or re.search(r"人物集|所有人|全部|人物关系图|世界观", query):
        return ""
    _, item = rows[0]
    persona = personality.get("name")
    text = query.casefold()
    people = item.get("characters", [])
    subjects = [
        person
        for person in people
        if person.get("name")
        and person["name"] != persona
        and _matches(person["name"], text)
    ]
    if not subjects and (
        _PERSONAL_FACT.search(text) or _BIRTHDAY_QUESTION.search(text)
    ):
        subjects = [person for person in people if person.get("name") == persona]
    if not subjects or len(subjects) > 3:
        return ""
    names = {person["name"] for person in subjects}
    names.add(persona)
    links = [
        link
        for link in item.get("relationships", [])
        if link.get("source") in names and link.get("target") in names
    ]
    if not links and not all(
        any(person.get(k) for k in ("identity", "personality", "background", "notes"))
        for person in subjects
    ):
        return ""
    if not links and re.search(r"关系|怎么认识|什么人|师徒|亲戚", text):
        return ""
    facts = json.dumps(
        {"人物": subjects, "关系": links}, ensure_ascii=False, separators=(",", ":")
    )
    return facts if len(facts) <= 1800 else ""


def tools(
    config: dict, personality: dict | None = None, *, query: str | None = None
) -> list[dict]:
    rows = _rows(config, personality)
    if not rows:
        return []
    if query is not None and not (
        _BACKGROUND_QUERY.search(query) or _PERSONAL_FACT.search(query)
    ):
        persona = personality or {}
        missing_birthday = _BIRTHDAY_QUESTION.search(
            query
        ) and not _KNOWN_BIRTHDAY.search(persona.get("prompt", ""))
        if not missing_birthday and not _mentions_character(
            query, rows, persona.get("name", "")
        ):
            return []
    # 唯一人物集可由服务端直接定位，无需先查目录或让模型复述 ID。
    single = query is not None and len(rows) == 1
    parameters: dict = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    if not single:
        parameters["properties"]["character_set_id"] = {
            "type": "string",
            "enum": [set_id for set_id, _ in rows],
        }
        parameters["required"] = ["character_set_id"]
    read_tool = {
        "type": "function",
        "function": {
            "name": "get_character_set",
            "description": "读取人物背景、经历和关系，不补写资料外的事实。",
            "parameters": parameters,
        },
    }
    if single:
        return [read_tool]
    return [
        {
            "type": "function",
            "function": {
                "name": "list_character_sets",
                "description": "列出当前人格可用的人物集及简介。",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
        },
        read_tool,
    ]


def run(
    name: str, arguments: dict, config: dict, personality: dict | None = None
) -> dict:
    rows = dict(_rows(config, personality))
    if name == "list_character_sets":
        return {
            "ok": True,
            "character_sets": [
                {
                    "id": set_id,
                    "name": str(item.get("name") or set_id),
                    "description": str(item.get("description") or ""),
                }
                for set_id, item in rows.items()
            ],
        }
    if name == "get_character_set":
        set_id = str(arguments.get("character_set_id") or "").strip()
        if not set_id and len(rows) == 1:
            set_id = next(iter(rows))
        item = rows.get(set_id)
        if item is None:
            return {"ok": False, "error": "人物集不可用"}
        return {
            "ok": True,
            "character_set": {
                "id": set_id,
                "name": str(item.get("name") or set_id),
                "description": str(item.get("description") or ""),
                "characters": item.get("characters")
                if isinstance(item.get("characters"), list)
                else [],
                "relationships": item.get("relationships")
                if isinstance(item.get("relationships"), list)
                else [],
            },
        }
    return {"ok": False, "error": "未知人物集工具"}
