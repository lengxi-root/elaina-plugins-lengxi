"""外部工具的请求校验和 function calling 描述。"""

import re
from dataclasses import dataclass, field
from typing import Callable


class OperationError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def string(max_length=2000, **options):
    return {"type": "string", "maxLength": max_length, **options}


def integer(minimum, maximum):
    return {"type": "integer", "minimum": minimum, "maximum": maximum}


def choices(*values):
    return string(max(map(len, values)), enum=list(values))


def array(items, maximum=100):
    return {"type": "array", "items": items, "maxItems": maximum}


BOOL = {"type": "boolean"}
OBJECT = {"type": "object"}
OPENID = string(128, minLength=1, pattern=r"^[A-Za-z0-9_-]+$")
APPID = OPENID
DATE = string(10, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
NAME = string(128, minLength=1)

_TYPES = {
    "string": str,
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
    "null": type(None),
}


def valid(value, schema):
    kind = schema["type"]
    kinds = kind if isinstance(kind, list) else [kind]
    if type(value) not in tuple(_TYPES[item] for item in kinds):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if isinstance(value, str):
        pattern = schema.get("pattern")
        return schema.get("minLength", 0) <= len(value) <= schema.get(
            "maxLength", 2000
        ) and (pattern is None or re.fullmatch(pattern, value) is not None)
    if type(value) is int:
        return schema.get("minimum", value) <= value <= schema.get("maximum", value)
    if isinstance(value, list):
        return len(value) <= schema["maxItems"] and all(
            valid(item, schema["items"]) for item in value
        )
    return True


@dataclass(frozen=True)
class Tool:
    handler: Callable
    description: str
    required: dict = field(default_factory=dict)
    optional: dict = field(default_factory=dict)
    interfaces: tuple = ()

    def schema(self, name):
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": {**self.required, **self.optional},
                    "required": list(self.required),
                    "additionalProperties": False,
                },
            },
        }

    def validate(self, args):
        fields = self.required | self.optional
        if (
            not isinstance(args, dict)
            or not self.required.keys() <= args.keys() <= fields.keys()
        ):
            raise OperationError("工具参数与定义不匹配")
        for key, value in args.items():
            if not valid(value, fields[key]):
                raise OperationError(f"参数 {key} 不符合工具定义")
