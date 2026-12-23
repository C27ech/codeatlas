"""Each adapter produces a Program. JSON is also an external adapter protocol."""
import json
from pathlib import Path

from ..core import Function, Program, require
from . import c, python


def as_dict(program):
    return {
        "version": 1, "domain": program.domain, "assumptions": program.assumptions,
        "functions": {name: {"params": list(fn.params.items()), "body": fn.body,
                             "line": fn.line}
                      for name, fn in program.functions.items()}
    }


def from_json(text):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "JSON 有重复字段")
        return result

    data = json.loads(text, object_pairs_hook=unique)
    require(isinstance(data, dict) and type(data.get("version")) is int
            and data["version"] == 1, "需要版本 1 的 IR")
    require(set(data) <= {"domain", "version", "functions", "assumptions"},
            "未知的 IR 字段，请先声明该字段的语义")
    require(isinstance(data.get("functions"), dict), "缺少 functions 对象")
    functions = {}
    for name, fn in data["functions"].items():
        require(isinstance(fn, dict) and isinstance(fn.get("params"), list)
                and "body" in fn, "函数缺少 params 或 body")
        require(set(fn) <= {"params", "body", "line"}, "存在无法解释的函数字段")
        require(fn.get("line") is None or (type(fn["line"]) is int and fn["line"] > 0),
                "line 应为正整数")
        pairs = fn["params"]
        require(all(isinstance(p, list) and len(p) == 2 and
                    all(isinstance(s, str) for s in p) for p in pairs), "参数应为名称和类型对")
        require(len(dict(pairs)) == len(pairs), "参数名重复")
        functions[name] = Function(dict(pairs), fn["body"], fn.get("line"))
    notes = data.get("assumptions", [])
    require(isinstance(notes, list) and all(isinstance(n, str) for n in notes),
            "assumptions 需要字符串列表")
    return Program(data.get("domain"), functions, notes)


ADAPTERS = {".c": c.parse, ".py": python.parse, ".json": from_json}


def load(path):
    path = Path(path)
    adapter = ADAPTERS.get(path.suffix.lower())
    require(adapter, "未注册此格式。可通过 JSON IR 接入新的前端")
    return adapter(path.read_text(encoding="utf-8"))
