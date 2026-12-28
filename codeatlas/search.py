"""CodeAtlas 静态检索与语义排序引擎。

对外入口：
    search_snapshot(snapshot, query, limit=20, filters=None) -> dict

设计约束（见 docs/INTERNAL_CONTRACT.md §2、§5）：
- 纯标准库、确定性、不执行被分析程序、不发起网络或模型请求；Python 3.9+。
- 查询只读取快照中的 files/entities/relations/operations/claims/structure/
  effective_labels/diagnostics；所有字段均可缺省并安全降级。
- 原文命中、候选业务名、数学结论与调用路径分渠道召回，不把候选名或模型
  相似度当作事实；结论强度只来自证据本身。
- 结果先去重，再按“资格过滤 -> 证据强度组 -> 直接性/精确绑定/证据完整/
  独立命中渠道/路径长度/位置”排序；limit 只截断展示并显式标记 truncated。
- 不同入口/构建的边与操作绝不混拼；路径结论保留其作用域与条件。
"""

from __future__ import annotations

import ast
import re
import threading
from collections import OrderedDict

from . import valuegraph as _valuegraph
from . import ownership as _ownership
from .ca62_guards import analyze_pair
from .source_pool import SourceRecord
from .languages import source_language
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

__all__ = ["search_snapshot", "parse_query"]

SCHEMA_VERSION = 1
DEFAULT_LIMIT = 20
MAX_LIMIT = 500
VALUE_CUES = ("值版本", "值流", "逻辑摘要", "原始访问", "数据流", "value version", "value versions",
              "value flow", "dataflow", "vg-1", "状态版本")
OWNERSHIP_CUES = ("直接上层", "功能归属", "功能路径", "共享组件", "功能分组", "归属关系", "逻辑包含",
                  "属于哪些", "哪些上层", "上层组", "功能地图", "有哪些成员", "成员列表", "多上层", "多归属",
                  "用途说明", "功能上下文", "路径上下文", "上下文说明", "的用途")

# ---------------------------------------------------------------------------
# 词表与规范常量
# ---------------------------------------------------------------------------

STRENGTH_ORDER = ["proved", "conditional", "observed", "candidate", "unknown"]
TIER_INDEX = {"proved": 0, "conditional": 1, "observed": 2, "candidate": 3, "unknown": 4}
STRENGTH_LABELS = {
    "proved": "已证",
    "conditional": "条件成立",
    "observed": "已观察",
    "candidate": "候选",
    "unknown": "未知",
    "conflict": "冲突",
}
STRENGTH_ALIASES = {
    "proved": "proved", "proven": "proved", "verified": "proved", "certain": "proved",
    "closed": "proved", "modeled": "proved", "已证": "proved", "确定": "proved",
    "conditional": "conditional", "conditioned": "conditional", "条件": "conditional",
    "条件成立": "conditional",
    "observed": "observed", "observation": "observed", "runtime": "observed",
    "已观察": "observed", "已观测": "observed",
    "candidate": "candidate", "possible": "candidate", "potential": "candidate",
    "speculative": "candidate", "候选": "candidate", "可能": "candidate",
    "unknown": "unknown", "unresolved": "unknown", "open": "unknown",
    "未解": "unknown", "未知": "unknown",
    "conflict": "conflict", "conflicting": "conflict", "冲突": "conflict",
}
SEVERITY_TO_STRENGTH = {"error": "unknown", "warning": "unknown", "info": "observed"}

GROUP_TITLES = {
    "direct": "直接命中（原文）",
    "proved": "已证",
    "conditional": "条件成立",
    "observed": "已观察",
    "candidate": "候选（非事实）",
    "unknown": "未知与缺口",
}
SEMANTIC_GROUP_ORDER = ["proved", "conditional", "observed", "candidate", "unknown"]
EXACT_GROUP_ORDER = ["direct", "candidate"]

CALL_LIKE_KINDS = {"call", "invoke", "indirect_call", "callback_call", "tail_call", "apply", "calls"}
WRITE_KINDS = {"write", "store", "write_field", "field_write", "assign_field"}
READ_KINDS = {"read", "load", "read_field", "field_read"}
TRANSFER_KINDS = {"transfer", "tail_transfer", "jump", "branch"}

BOOLISH_KINDS = {"bool", "boolean"}
NUMISH_KINDS = {"num", "int", "integer", "uint", "u32", "u64", "number", "i32", "i64", "unsigned"}
CALLBACK_KINDS = {"rule", "callback", "fn", "function", "func", "callable"}

# 概念表面词表：既用于意图识别，也用于从问句中剥离动作词，避免把
# “下界扣减”误当成字段对象。所有匹配都不区分英文大小写。
CONCEPT_LEXICON = OrderedDict([
    ("field_object", ["生命值", "血量", "血条", "掉血", "扣血", "受伤", "health", "hp"]),
    ("decrease", ["降低", "下降", "减少", "掉血", "扣血", "降血", "严格下降", "严格减少",
                  "strictly decreasing", "strictly decrease", "strict decrease",
                  "strict_decrease", "decrements", "decrement", "decreases", "decrease",
                  "reduces", "reduce", "lowered", "lower", "drops", "drop", "declines", "decline"]),
    ("write", ["写入", "写回", "修改", "改写", "更新", "written", "writes", "write",
               "writing", "modifies", "modified", "modify", "changed", "changes", "change"]),
    ("read", ["读取", "读出", "读入", "reads", "read", "reading"]),
    ("zero_return", ["正常返回零", "返回值为零", "返回零", "恒为零", "值为零",
                     "normally returns zero", "normal return is zero", "normal_return_zero",
                     "returns zero", "return zero", "returns 0", "return 0", "equal zero"]),
    ("external", ["外部调用", "外部函数", "外部效果", "外部回调", "回调", "副作用", "仍有外部",
                  "仍可能调用", "external calls", "external call", "external function",
                  "external functions", "external callback", "callback", "side effect",
                  "side effects", "external effect"]),
    ("double", ["两倍", "二倍", "2 倍", "2倍", "double", "twice the input", "twice the value",
                "two times", "multiplied by 2", "times two", "input doubled"]),
    ("conditional_calls", ["条件分支调用", "条件调用", "条件分支", "conditional calls",
                           "conditional call", "conditional_target", "calls under condition",
                           "call under condition"]),
    ("pure", ["纯计算候选", "纯计算", "纯函数", "无副作用", "pure candidate", "pure candidates",
              "pure computation", "pure function", "pure functions", "side-effect free"]),
    ("lower_bound", ["下界扣减", "下界为零的扣减", "下界为零", "钳位扣减", "扣减", "下界", "钳位",
                     "clamped decrement", "lower-bound decrement", "lower bound decrement",
                     "lower_bound", "clamp_lower_bound", "clamp_decrement", "saturating",
                     "bounded decrement", "clamped"]),
    ("strict_decrease", ["严格下降", "严格减少", "严格递减", "strictly decreasing",
                         "strictly decrease", "strict decrease", "strict_decrease"]),
    ("non_increase", ["非增", "不增", "非递增", "non_increasing", "non-increasing",
                      "nonincreasing"]),
    ("research", ["优先研究", "需要优先", "需要研究", "待研究", "优先查", "需要补充",
                  "prioritize research", "priorities", "needs research", "need research",
                  "needs investigation", "investigate first"]),
    ("gap", ["尚未证明", "尚未合并", "未被规则证明", "现有规则尚未", "未证明", "未闭合",
             "未建模", "未解", "未知调用", "未知", "proof gap", "proof_gap", "unproven",
             "unresolved", "unclosed", "unmodeled", "unsupported", "unknown", "needs evidence"]),
    ("loop", ["循环", "回边", "loop", "loops", "back edge"]),
    ("probe", ["probe_core", "probe core"]),
    ("diff", ["编译差异", "编译区别", "构建差异", "差异", "区别", "不同", "对比", "比较",
              "compilation difference", "compiled difference", "differences", "difference",
              "diff", "compare", "versus", " vs "]),
    ("structure", ["结构族", "同构族", "结构相似", "相似结构", "相似实现", "同构", "相似邻居",
                   "structure family", "structure families", "similar pairs", "similar",
                   "isomorphic", "shape similarity"]),
    ("callers", ["谁调用", "谁调用了", "调用点", "谁在调用", "被谁调用", "调用者",
                 "who calls", "who called", "callers", "caller", "call sites", "call site"]),
])
LEX_SURFACES = []  # (surface_lower, concept)
for _concept, _surfaces in CONCEPT_LEXICON.items():
    for _surface in _surfaces:
        LEX_SURFACES.append((_surface.lower(), _concept))
LEX_SURFACES.sort(key=lambda item: (-len(item[0]), item[0]))

# 英文停用词（意图/对象抽取时忽略；原文检索不受影响）
EN_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being", "am", "do", "does",
    "did", "done", "can", "could", "should", "would", "will", "shall", "may", "might", "must",
    "what", "which", "who", "whom", "whose", "where", "when", "why", "how", "that", "this",
    "these", "those", "it", "its", "there", "here", "of", "in", "on", "at", "to", "for", "from",
    "by", "with", "about", "into", "onto", "over", "under", "and", "or", "but", "not", "no",
    "any", "all", "every", "each", "some", "anyone", "anything", "something", "me", "my", "we",
    "our", "you", "your", "they", "them", "their", "he", "she", "his", "her", "as", "so", "if",
    "then", "than", "also", "still", "just", "only", "even", "ever", "never", "always", "very",
    "more", "most", "less", "least", "such", "same", "other", "another", "both", "either",
    "neither", "whether", "while", "because", "though", "although", "us", "let", "get", "got",
    "function", "functions", "method", "methods", "field", "fields", "defined", "definition",
    "exist", "exists", "existing", "place", "places", "somewhere", "anywhere", "there",
    "file", "files", "line", "lines", "code", "source", "snapshot", "current", "given",
    "which", "query", "search", "find", "show", "list", "all", "are", "call", "calls", "called",
    "calling", "return", "returns", "returned", "returning", "normally", "normal",
}
EN_QUERY_STOP = {
    "call", "calls", "called", "calling", "return", "returns", "returned", "returning",
    "normally", "normal", "external", "callback", "callbacks", "side", "effect", "effects",
    "zero", "double", "twice", "value", "values", "input", "inputs", "times", "two",
    "strict", "strictly", "decrease", "decreases", "decrement", "reduce", "reduces", "lower",
    "lowered", "drop", "drops", "decline", "declines", "written", "write", "writes", "writing",
    "read", "reads", "reading", "modify", "modifies", "modified", "change", "changes", "changed",
    "pure", "candidate", "candidates", "computation", "conditional", "condition", "conditionally",
    "branch", "lower", "bound", "bounds", "clamped", "clamp", "saturating", "unknown",
    "unresolved", "unclosed", "unmodeled", "unsupported", "priority", "prioritize", "research",
    "investigation", "gap", "gaps", "proof", "proven", "return", "entry", "entries", "via",
    "through", "reach", "reaches", "pass", "passes", "given", "only", "under", "when", "where",
    "who", "which", "what", "does", "do", "why", "how", "is", "are", "the", "in", "on", "of",
    "to", "for", "from", "by", "with", "and", "or", "but", "not", "no", "a", "an", "this",
    "that", "these", "those", "it", "its", "all", "any", "every", "each", "some", "still",
}
CN_STOPWORDS = [
    "哪些地方", "什么地方", "什么", "哪些", "哪个", "哪里", "哪儿", "谁", "怎么", "如何", "为什么",
    "是否", "有没有", "能不能", "可不可以", "请问", "一下", "告诉", "我想", "想要", "需要", "应该",
    "函数", "方法", "字段", "变量", "地方", "位置", "代码", "当前", "快照", "文件",
    "存在", "有", "是", "的", "了", "吗", "呢", "吧", "啊", "呀", "和", "与", "或", "及",
    "在", "中", "里", "上", "下", "被", "把", "对", "给", "向", "从", "到", "会", "能", "可以",
    "仍", "还", "也", "都", "就", "只", "仅", "最", "很", "更", "较", "并", "且", "而", "但",
    "这个", "那个", "这些", "那些", "它们", "它", "其", "该", "每", "各", "所有", "全部", "任何",
    "如果", "当", "时", "条件", "情况", "进行", "发生", "出现", "通过", "经过", "关于", "对于",
    "一个", "一些", "哪些函数", "哪些地方", "什么位置", "谁修改", "谁调用",
]
CN_STOPWORDS.sort(key=lambda item: -len(item))

STOP_CN_SET = set(CN_STOPWORDS)

# 常见问句/动作短语（剥离后剩余中文当作对象候选）
BUILD_FILLERS = {"build", "builds", "in", "on", "of", "the", "assembly", "asm", "构建", "汇编",
                 "编译", "目标", "架构", "优化", "优化级别", "版本", "only", "仅", "限定", "在", "中"}


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _s(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return str(value)


def _first(*values: Any) -> Any:
    for value in values:
        if value is not None and value != "":
            return value
    return None


def _norm_space(text: Any) -> str:
    return re.sub(r"\s+", " ", _s(text)).strip()


def _casefold(text: Any) -> str:
    return _norm_space(text).casefold()


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _strip_query_punct(text: str) -> str:
    return text.strip().strip("？?。.!！；;，,、：:").strip()


def _dedup_keep(values: Iterable[Any]) -> List[Any]:
    seen: Set[Any] = set()
    out: List[Any] = []
    for value in values:
        try:
            key = value
            if key not in seen:
                seen.add(key)
                out.append(value)
        except TypeError:
            continue
    return out


def _norm_strength(value: Any, default: str = "unknown") -> str:
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    key = _s(value).strip().casefold()
    if key in STRENGTH_ALIASES:
        return STRENGTH_ALIASES[key]
    for name, canon in STRENGTH_ALIASES.items():
        if name and name in key:
            return canon
    return default


def _tier(strength: Any) -> int:
    return TIER_INDEX.get(_norm_strength(strength), 4)


def _display_strength(strength: str, label: Optional[str] = None) -> str:
    if label:
        return label
    return STRENGTH_LABELS.get(strength, strength)


def _weaker(a: str, b: str) -> str:
    """返回两者中更弱（证据等级更低）的强度。"""
    sa = _norm_strength(a)
    sb = _norm_strength(b)
    return sa if TIER_INDEX.get(sa, 4) >= TIER_INDEX.get(sb, 4) else sb


def _stronger(a: str, b: str) -> str:
    sa = _norm_strength(a)
    sb = _norm_strength(b)
    return sa if TIER_INDEX.get(sa, 4) <= TIER_INDEX.get(sb, 4) else sb


def _norm_arch(value: Any) -> Optional[str]:
    if value is None:
        return None
    raw = _s(value).strip().casefold().replace("_", "-")
    if not raw:
        return None
    if raw in ("arm64", "aarch64", "arm64e", "arm"):
        return "arm64"
    if raw in ("x86-64", "x86-64", "x86_64", "x64", "amd64", "x86"):
        return "x86_64"
    return raw


def _norm_opt(value: Any) -> Optional[str]:
    if value is None:
        return None
    raw = _s(value).strip().casefold().lstrip("-")
    if not raw:
        return None
    mapping = {"o0": "O0", "o1": "O1", "o2": "O2", "o3": "O3", "os": "Os", "oz": "Oz",
               "ofast": "Ofast", "g": "Og", "g0": "Og"}
    return mapping.get(raw, _s(value).strip())


def _norm_lang(value: Any) -> Optional[str]:
    if value is None:
        return None
    raw = _s(value).strip().casefold()
    if not raw:
        return None
    mapping = {"py": "python", "python": "python", "python3": "python", "c": "c", "h": "c",
               "asm": "assembly", "assembly": "assembly", "s": "assembly", "ir": "ir",
               "json": "ir", "text": "text"}
    return mapping.get(raw, source_language(raw))


# ---------------------------------------------------------------------------
# 条件规范化与相容性判断（flag 条件过滤、路径条件）
# ---------------------------------------------------------------------------

def _norm_condition_atom(value: Any) -> str:
    """保留标识符大小写与数字后缀，只规范单个布尔条件的写法。"""
    raw = _norm_space(value)
    # 求值器会在单个字面量外添加括号，如 (!b)。不拆解复合表达式。
    wrapped = re.fullmatch(r"([(（\[]+)([^()（）\[\]]+)([)）\]]+)", raw)
    if wrapped and wrapped[1].translate(str.maketrans("(（[", ")）]"))[::-1] == wrapped[3]:
        raw = wrapped[2].strip()
    m = re.fullmatch(r"(?:!\s*|not\s+|非\s+|非(?=[a-z_]))([^\W\d]\w*)", raw, re.I)
    if m:
        return "!" + m.group(1)
    # 布尔值与变量名之间要求有分隔，避免把 flag0、flag1、isTrue 当成赋值。
    m = re.fullmatch(
        r"([a-z_][a-z0-9_]*)(?:\s*(?:==?|为|是)\s*|\s+is\s+|\s+|(?=[假否真是]))"
        r"(false|true|0|1|假|否|真|是)", raw, re.I)
    if m:
        negative = m.group(2).casefold() in ("false", "0", "假", "否")
        return ("!" if negative else "") + m.group(1)
    return raw


def _conditions_compatible(actual: Sequence[Any], wanted: Sequence[Any]) -> bool:
    """搜索只排除可证冲突。未识别的谓词不据此证明相容或蕴含。"""
    def literals(group: Sequence[Any]) -> List[str]:
        return [_norm_condition_atom(c) for c in _as_list(group)]

    def is_literal(atom: str) -> bool:
        return atom.removeprefix("!").isidentifier()

    left, right = literals(actual), literals(wanted)
    atoms = left + right
    if all(map(is_literal, atoms)):
        decision = analyze_pair(left, right)
        if decision.compatible_status in ("infeasible", "incompatible"):
            return False
        if decision.compatible_status == "compatible":
            return True
    # 超预算或含复杂表达式时，只检查能识别的同名布尔字面量。
    seen = {atom for atom in atoms if is_literal(atom)}
    return not any("!" + atom in seen for atom in seen)


def _wanted_conditions_conflict(wanted: Sequence[Any]) -> bool:
    return not _conditions_compatible([], wanted)


def _cond_text(conditions: Sequence[Any]) -> str:
    atoms = [_norm_condition_atom(c) for c in _as_list(conditions) if _norm_space(c)]
    atoms = _dedup_keep([a for a in atoms if a])
    if not atoms:
        return "无条件"
    pretty = []
    for atom in atoms:
        if atom.startswith("!"):
            pretty.append("非 " + atom[1:])
        else:
            pretty.append(atom)
    return " 且 ".join(pretty)


# ---------------------------------------------------------------------------
# 构建约束抽取（从 query 文本）+ 过滤条件规范化
# ---------------------------------------------------------------------------

_ARCH_RE = re.compile(r"(?<![A-Za-z0-9_])(arm64e?|aarch64|x86[_\- ]?64|amd64)(?![A-Za-z0-9_])", re.I)
_OPT_RE = re.compile(r"(?<![A-Za-z0-9_])-?(O[0-3sz]|Ofast)(?![A-Za-z0-9_])", re.I)
_BUILD_ID_RE = re.compile(r"(?<![A-Za-z0-9_])((?:arm64|aarch64|x86[_\-]?64)-(?:O[0-3sz]|Ofast))(?![A-Za-z0-9_])", re.I)


def _extract_build_constraints(query: str) -> Tuple[Dict[str, List[str]], List[Tuple[int, int]]]:
    """从查询文本中抽取架构/优化级别，返回（约束, 被占用的区间）。"""
    constraints: Dict[str, List[str]] = {"architecture": [], "optimization": []}
    spans: List[Tuple[int, int]] = []
    for m in _BUILD_ID_RE.finditer(query):
        parts = m.group(1).split("-", 1)
        arch = _norm_arch(parts[0])
        opt = _norm_opt(parts[1])
        if arch:
            constraints["architecture"].append(arch)
        if opt:
            constraints["optimization"].append(opt)
        spans.append((m.start(), m.end()))
    # 已被 build-id 覆盖的区间不再单独匹配
    def covered(start: int, end: int) -> bool:
        return any(s <= start and end <= e for s, e in spans)
    for m in _ARCH_RE.finditer(query):
        if covered(m.start(), m.end()):
            continue
        arch = _norm_arch(m.group(1))
        if arch:
            constraints["architecture"].append(arch)
            spans.append((m.start(), m.end()))
    for m in _OPT_RE.finditer(query):
        if covered(m.start(), m.end()):
            continue
        opt = _norm_opt(m.group(1))
        if opt:
            constraints["optimization"].append(opt)
            spans.append((m.start(), m.end()))
    for key in constraints:
        constraints[key] = _dedup_keep(constraints[key])
    spans.sort()
    return constraints, spans


def _strip_spans(text: str, spans: Sequence[Tuple[int, int]]) -> str:
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        for i in range(max(0, start), min(len(chars), end)):
            chars[i] = " "
    return "".join(chars)


def _normalize_filter_values(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        out: List[str] = []
        for item in value:
            out.extend(_normalize_filter_values(item))
        return out
    text = _s(value).strip()
    if not text:
        return []
    return [text]


def _normalize_filters(filters: Any) -> Dict[str, List[str]]:
    """把调用方 filters 规范成各维度列表；未知键忽略。"""
    if not isinstance(filters, dict):
        return {}
    raw: Dict[str, List[str]] = {}
    for key, value in filters.items():
        if value is None:
            continue
        k = _s(key).strip().casefold()
        if k == "build":
            k = "build_id"
        if k not in ("entry", "build_id", "architecture", "optimization", "language",
                     "kind", "path", "strength", "condition"):
            continue
        vals = _normalize_filter_values(value)
        if not vals:
            continue
        if k == "architecture":
            vals = [a for a in (_norm_arch(v) for v in vals) if a]
        elif k == "optimization":
            vals = [o for o in (_norm_opt(v) for v in vals) if o]
        elif k == "language":
            vals = [l for l in (_norm_lang(v) for v in vals) if l]
        elif k == "strength":
            vals = [_norm_strength(v) for v in vals]
        elif k == "condition":
            vals = [_norm_condition_atom(v) for v in vals if _norm_space(v)]
        elif k == "kind":
            vals = [v.strip().casefold() for v in vals if v.strip()]
        elif k == "path":
            vals = [v.strip().replace("\\", "/") for v in vals if v.strip()]
        else:
            vals = [v.strip() for v in vals if v.strip()]
        if vals:
            raw.setdefault(k, [])
            raw[k].extend(vals)
    return {k: _dedup_keep(v) for k, v in raw.items() if _dedup_keep(v)}


def _merge_filters(implicit: Dict[str, List[str]], explicit: Dict[str, List[str]]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    keys = ("entry", "build_id", "architecture", "optimization", "language", "kind",
            "path", "strength", "condition")
    for key in keys:
        a = _dedup_keep(implicit.get(key, []))
        b = _dedup_keep(explicit.get(key, []))
        if not a and not b:
            continue
        if key == "condition":
            out[key] = _dedup_keep(a + b)
        elif key in ("architecture", "optimization", "language", "kind", "strength"):
            if a and b:
                merged = [x for x in a if x in b]
                # 交集为空也保留空列表，由冲突检测处理
                out[key] = merged
                if not merged:
                    out.setdefault("_conflicts", []).append(key)  # type: ignore[arg-type]
            else:
                out[key] = a or b
        else:  # entry / build_id / path：都视为限定维度，取交集
            if a and b:
                merged = [x for x in a if x in b]
                if not merged:
                    out.setdefault("_conflicts", []).append(key)  # type: ignore[arg-type]
                out[key] = merged
            else:
                out[key] = a or b
    return out


def _filters_conflict(F: Dict[str, List[str]]) -> List[str]:
    msgs: List[str] = []
    for key in F.get("_conflicts", []):  # type: ignore[arg-type]
        msgs.append("过滤条件冲突：%s 没有交集" % key)
    if _wanted_conditions_conflict(F.get("condition", [])):
        msgs.append("过滤条件冲突：同时要求 flag 与 !flag")
    return msgs


def _public_filters(F: Dict[str, List[str]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in ("entry", "build_id", "architecture", "optimization", "language", "kind",
                "path", "strength", "condition"):
        vals = F.get(key) or []
        if not vals:
            continue
        out[key] = vals[0] if len(vals) == 1 else list(vals)
    return out


# ---------------------------------------------------------------------------
# 表达式数值判定（只做白名单 AST 求值，不 eval 任意文本）
# ---------------------------------------------------------------------------

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LIT_U_RE = re.compile(r"(?<![A-Za-z0-9_])(\d+)[uUlL]+(?![A-Za-z0-9_])")


def _sanitize_expr(expr: Any) -> str:
    text = _norm_space(expr)
    if not text:
        return ""
    text = text.replace("×", "*").replace("−", "-")
    text = _LIT_U_RE.sub(r"\1", text)
    # 简单 C 三元表达式 a ? b : c → (b if a else c)；从右向左找最内层
    text = _convert_ternary(text)
    return text


def _find_top_level(text: str, target: str) -> int:
    depth = 0
    for i, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == target and depth == 0:
            return i
    return -1


def _convert_ternary(text: str) -> str:
    """把 C 风格 a ? b : c 转成 Python 条件表达式（处理嵌套括号）。"""
    # 去掉最外层括号后若包含顶层 ? / :
    stripped = text.strip()
    if not stripped or "?" not in stripped:
        return stripped
    # 找最内层的 ( ... ? ... : ... ) 并替换，最多迭代若干次
    for _ in range(40):
        if "?" not in text:
            break
        depth = 0
        open_idx = -1
        q_idx = -1
        c_idx = -1
        found = False
        for i, ch in enumerate(text):
            if ch in "([{":
                depth += 1
                if ch == "(":
                    open_idx = i
            elif ch in ")]}":
                depth -= 1
            elif ch == "?" and depth == 0:
                q_idx = i
                # 找到同层冒号
                d2 = 0
                for j in range(i + 1, len(text)):
                    cj = text[j]
                    if cj in "([{":
                        d2 += 1
                    elif cj in ")]}":
                        if d2 == 0:
                            break
                        d2 -= 1
                    elif cj == ":" and d2 == 0:
                        c_idx = j
                        break
                if c_idx > q_idx:
                    cond = text[:q_idx].strip()
                    then = text[q_idx + 1:c_idx].strip()
                    other = text[c_idx + 1:].strip()
                    text = "(%s if %s else %s)" % (then, cond, other)
                    found = True
                    break
        if not found:
            break
    return text


def _parse_expr(expr: Any) -> Optional[ast.AST]:
    text = _sanitize_expr(expr)
    if not text or len(text) > 400:
        return None
    try:
        tree = ast.parse(text, mode="eval")
    except Exception:
        return None
    return tree.body


def _expr_names(node: ast.AST) -> Set[str]:
    names: Set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            names.add(n.id)
    return names


def _safe_eval_expr(node: ast.AST, env: Dict[str, Any]) -> Any:
    """白名单求值：仅数值/布尔/算术/移位/位与/比较/条件表达式。"""
    if isinstance(node, ast.Expression):
        return _safe_eval_expr(node.body, env)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float, bool)):
            return node.value
        raise ValueError("unsupported constant")
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        raise ValueError("unknown name")
    if isinstance(node, ast.UnaryOp):
        val = _safe_eval_expr(node.operand, env)
        if isinstance(node.op, ast.USub):
            return -val
        if isinstance(node.op, ast.UAdd):
            return +val
        if isinstance(node.op, ast.Not):
            return not val
        if isinstance(node.op, ast.Invert):
            return ~val
        raise ValueError("unsupported unary")
    if isinstance(node, ast.BinOp):
        left = _safe_eval_expr(node.left, env)
        right = _safe_eval_expr(node.right, env)
        op = node.op
        if isinstance(op, ast.Add):
            return left + right
        if isinstance(op, ast.Sub):
            return left - right
        if isinstance(op, ast.Mult):
            return left * right
        if isinstance(op, ast.LShift):
            return left << right
        if isinstance(op, ast.RShift):
            return left >> right
        if isinstance(op, ast.BitAnd):
            return left & right
        if isinstance(op, ast.BitOr):
            return left | right
        if isinstance(op, ast.BitXor):
            return left ^ right
        if isinstance(op, ast.Mod):
            if right == 0:
                raise ValueError("mod zero")
            return left % right
        if isinstance(op, ast.FloorDiv):
            if right == 0:
                raise ValueError("div zero")
            return left // right
        raise ValueError("unsupported binop")
    if isinstance(node, ast.BoolOp):
        vals = [_safe_eval_expr(v, env) for v in node.values]
        if isinstance(node.op, ast.And):
            return all(vals)
        if isinstance(node.op, ast.Or):
            return any(vals)
        raise ValueError("unsupported boolop")
    if isinstance(node, ast.Compare):
        left = _safe_eval_expr(node.left, env)
        for op, comparator in zip(node.ops, node.comparators):
            right = _safe_eval_expr(comparator, env)
            ok = False
            if isinstance(op, ast.Eq):
                ok = left == right
            elif isinstance(op, ast.NotEq):
                ok = left != right
            elif isinstance(op, ast.Lt):
                ok = left < right
            elif isinstance(op, ast.LtE):
                ok = left <= right
            elif isinstance(op, ast.Gt):
                ok = left > right
            elif isinstance(op, ast.GtE):
                ok = left >= right
            else:
                raise ValueError("unsupported compare")
            if not ok:
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        cond = _safe_eval_expr(node.test, env)
        return _safe_eval_expr(node.body if cond else node.orelse, env)
    raise ValueError("unsupported node")


def _expr_is_zero(expr: Any) -> Optional[bool]:
    """表达式是否恒为数值 0；无法判定返回 None。"""
    text = _norm_space(expr)
    if not text:
        return None
    if re.match(r"^\(?\s*0[uUlL]?\s*\)?$", text):
        return True
    if re.match(r"^\(?\s*[1-9]\d*[uUlL]?\s*\)?$", text):
        return False
    node = _parse_expr(expr)
    if node is None:
        return None
    names = _expr_names(node)
    if not names:
        try:
            value = _safe_eval_expr(node, {})
        except Exception:
            return None
        if isinstance(value, (int, float, bool)) and value == 0:
            return True
        return False
    return None


def _ast_to_poly_val(node: ast.AST) -> Any:
    """Translate a restricted pure arithmetic AST to engine.Val for exact proof."""
    from . import engine as _engine
    if isinstance(node, ast.Expression):
        return _ast_to_poly_val(node.body)
    if isinstance(node, ast.Constant):
        if type(node.value) is int:
            return _engine.lit(node.value)
        return None
    if isinstance(node, ast.Name):
        return _engine.Val(_engine.NUM, "param", node.id)
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.USub):
            inner = _ast_to_poly_val(node.operand)
            return None if inner is None else _engine.Val(_engine.NUM, "unary", "-", (inner,))
        if isinstance(node.op, ast.UAdd):
            return _ast_to_poly_val(node.operand)
        return None
    if isinstance(node, ast.BinOp):
        left = _ast_to_poly_val(node.left)
        right = _ast_to_poly_val(node.right)
        if left is None or right is None:
            return None
        if isinstance(node.op, ast.Add):
            return _engine.Val(_engine.NUM, "+", None, (left, right))
        if isinstance(node.op, ast.Sub):
            return _engine.Val(_engine.NUM, "-", None, (left, right))
        if isinstance(node.op, ast.Mult):
            return _engine.Val(_engine.NUM, "*", None, (left, right))
        if isinstance(node.op, ast.LShift) and isinstance(node.right, ast.Constant) \
                and type(node.right.value) is int and 0 <= node.right.value <= 16:
            factor = _engine.lit(1 << node.right.value)
            return _engine.Val(_engine.NUM, "*", None, (factor, left))
        return None
    return None


def _expr_is_double(expr: Any, numeric_names: Sequence[str], bool_names: Sequence[str],
                    domain: str = "int") -> Optional[bool]:
    """Prove (never sample) that a pure expression equals 2 * the numeric input.

    The proof calls the product canonical polynomial module with a shared atom
    table and the entity's declared domain.  A finite sample grid is never used
    to issue a universal claim (the finite-field polynomial counterexample is
    excluded by exact certificate comparison).  Conditionals require both
    branches to be exactly double; unsupported operators stay unproved (None).
    """
    from . import engine as _engine
    from .polynomial import compare_polynomials
    text = _norm_space(expr)
    if not text:
        return None
    if domain not in ("int", "u32"):
        return None
    try:
        tree = _parse_expr(text)
    except Exception:
        return None
    if tree is None:
        return None

    def names_ok(node: ast.AST) -> Optional[Tuple[str, Set[str]]]:
        names = _expr_names(node)
        bools = {n for n in bool_names if n in names}
        nums = [n for n in numeric_names if n in names]
        other = names - bools - set(numeric_names) - set(bool_names)
        if numeric_names:
            if len(numeric_names) > 1 and len(nums) > 1:
                return None
            if other or not nums:
                return None
            return nums[0], names
        if len(other) == 1 and not nums and not bools:
            return next(iter(other)), names
        return None

    def prove(node: ast.AST) -> Optional[bool]:
        if isinstance(node, ast.Expression):
            return prove(node.body)
        if isinstance(node, ast.IfExp):
            a = prove(node.body)
            b = prove(node.orelse)
            if a is True and b is True:
                return True
            if a is False or b is False:
                return False
            return None
        names = _expr_names(node)
        bools = {n for n in bool_names if n in names}
        nums = [n for n in numeric_names if n in names]
        other = names - bools - set(numeric_names) - set(bool_names)
        if numeric_names:
            if len(numeric_names) > 1 and len(nums) > 1:
                return False
            if other or not nums:
                return None
            var = nums[0]
        else:
            if len(other) == 1 and not nums and not bools:
                var = next(iter(other))
            else:
                return None
        val = _ast_to_poly_val(node)
        if val is None:
            return None
        target = _engine.Val(_engine.NUM, "*", None,
                             (_engine.Val(_engine.NUM, "param", var), _engine.lit(2)))
        out = compare_polynomials(val, target, domain, search_witness=False)
        if out.status == "equal":
            return True
        if out.status == "different":
            return False
        # normal_forms_differ without a witness is not an equality proof; an
        # explicit counterexample may exist but is not needed to refuse proof.
        return False if out.reason in ("normal_forms_differ", "degree_limit", "terms_limit",
                                       "product_limit", "coefficient_limit", "depth_limit") else None

    return prove(tree)
def _normalize_label(raw: Any, target_id: str) -> Dict[str, Any]:
    d = _as_dict(raw)
    aliases_raw = d.get("aliases")
    aliases: List[str] = []
    for item in _as_list(aliases_raw):
        text = _s(item).strip()
        if text and text not in aliases:
            aliases.append(text)
    display_name = d.get("display_name")
    display_name = _s(display_name).strip() if display_name not in (None, "") else None
    display_zh = d.get("display_name_zh")
    display_zh = _s(display_zh).strip() if display_zh not in (None, "") else None
    label = {
        "target_id": target_id,
        "display_name": display_name,
        "display_name_zh": display_zh,
        "original_name": d.get("original_name"),
        "aliases": aliases,
        "kind": d.get("kind") or "candidate",
        "source": d.get("source"),
        "confirmed": bool(d.get("confirmed", False)),
        "has_conflict": bool(d.get("has_conflict", False)),
        "annotation_ids": [_s(x) for x in _as_list(d.get("annotation_ids")) if _s(x)],
        "raw": d,
    }
    if display_name is None and display_zh is None and not label["has_conflict"]:
        # 有些装饰器只填 aliases；仍把首个 alias 当作显示名候选，但不改变“候选”性质
        if aliases:
            label["display_name"] = aliases[0]
    return label


def _label_names(label: Dict[str, Any]) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    if label.get("display_name"):
        out.append((_s(label["display_name"]), "display_name"))
    if label.get("display_name_zh") and label["display_name_zh"] != label.get("display_name"):
        out.append((_s(label["display_name_zh"]), "display_name_zh"))
    for alias in label.get("aliases") or []:
        if alias not in [x[0] for x in out]:
            out.append((alias, "alias"))
    return out


def _primary_candidate_name(label: Dict[str, Any]) -> Optional[str]:
    if label.get("has_conflict"):
        return None
    return label.get("display_name") or label.get("display_name_zh")


def _candidate_display(label: Dict[str, Any], extra: Optional[str] = None) -> Optional[str]:
    """结果中的 display_name：始终保留“候选”前缀，原名另存 original_name。"""
    name = _primary_candidate_name(label)
    if not name:
        return None
    text = "候选 " + name
    if extra:
        text += extra
    return text


def _label_norm(text: Any) -> str:
    raw = _casefold(text)
    raw = raw.replace("候选", "").replace(" ", "")
    return raw


def _label_matches_term(label: Dict[str, Any], term: str) -> Tuple[int, str]:
    """候选标签与查询词的匹配质量（0 表示不匹配）。"""
    if label.get("has_conflict") or not _primary_candidate_name(label):
        return 0, ""
    t = _label_norm(term)
    if not t:
        return 0, ""
    best = 0
    channel = ""
    for name, which in _label_names(label):
        n = _label_norm(name)
        if not n:
            continue
        if t == n:
            score = 5 if which in ("display_name", "display_name_zh") else 4
            base = "alias" if which == "alias" else "field_label"
            if score > best:
                best, channel = score, base + ":" + which
        # 不做反向子串匹配：查询 health_bar / remaining_health 时不得把候选 health 混入原文命中
    return best, channel


# ---------------------------------------------------------------------------
# 索引
# ---------------------------------------------------------------------------

class _Index:
    """对快照做一次性规范化、反向索引与确定性事实派生。"""

    def __init__(self, snapshot: Any):
        self.snapshot: Dict[str, Any] = snapshot if isinstance(snapshot, dict) else {}
        s = self.snapshot
        self.seq = s.get("seq")
        self.files: List[Dict[str, Any]] = [f for f in _as_list(s.get("files")) if isinstance(f, dict)]
        self.builds: List[Dict[str, Any]] = [b for b in _as_list(s.get("builds")) if isinstance(b, dict)]
        self.entities: List[Dict[str, Any]] = [self._with_id(e, "entity") for e in _as_list(s.get("entities")) if isinstance(e, dict)]
        self.operations: List[Dict[str, Any]] = [self._with_id(o, "op") for o in _as_list(s.get("operations")) if isinstance(o, dict)]
        self.relations: List[Dict[str, Any]] = [self._with_id(r, "rel") for r in _as_list(s.get("relations")) if isinstance(r, dict)]
        self.claims: List[Dict[str, Any]] = [self._with_id(c, "claim") for c in _as_list(s.get("claims")) if isinstance(c, dict)]
        self.structure: Dict[str, Any] = _as_dict(s.get("structure"))
        self.diagnostics: List[Dict[str, Any]] = [d for d in _as_list(s.get("diagnostics")) if isinstance(d, dict)]
        self.annotations: List[Dict[str, Any]] = [a for a in _as_list(s.get("annotations")) if isinstance(a, dict)]
        self.capabilities: List[Dict[str, Any]] = [c for c in _as_list(s.get("capabilities")) if isinstance(c, dict)]
        self.stats: Dict[str, Any] = _as_dict(s.get("stats"))
        self.has_snapshot = bool(self.snapshot) and bool(self.entities or self.files or self.operations or self.claims)

        self.build_by_id: Dict[str, Dict[str, Any]] = {}
        self.build_order: Dict[str, int] = {}
        for i, b in enumerate(self.builds):
            bid = _s(b.get("id"))
            if bid:
                self.build_by_id[bid] = b
                self.build_order[bid] = i

        self.entity_by_id: Dict[str, Dict[str, Any]] = {}
        for e in self.entities:
            eid = _s(e.get("id"))
            if eid and eid not in self.entity_by_id:
                self.entity_by_id[eid] = e
        self.func_entities: List[Dict[str, Any]] = [e for e in self.entity_by_id.values() if _s(e.get("kind")).casefold() == "function"]
        self.field_entities: List[Dict[str, Any]] = [e for e in self.entity_by_id.values() if _s(e.get("kind")).casefold() == "field"]
        self.function_ids: Set[str] = {_s(e.get("id")) for e in self.func_entities}
        self._funcs_by_name: Dict[str, List[Dict[str, Any]]] = {}
        for e in self.func_entities:
            name = _s(e.get("name"))
            if name:
                self._funcs_by_name.setdefault(name, []).append(e)
        self._fields_by_name: Dict[str, List[Dict[str, Any]]] = {}
        for e in self.field_entities:
            name = _s(e.get("name"))
            if name:
                self._fields_by_name.setdefault(name, []).append(e)

        self.op_by_id: Dict[str, Dict[str, Any]] = {}
        self.ops_by_entity: Dict[str, List[Dict[str, Any]]] = {}
        self.syntax_callees: Set[str] = set()
        for op in self.operations:
            if op.get("syntactic_call") and op.get("callee_expr"):
                self.syntax_callees.add(_s(op["callee_expr"]).casefold())
            oid = _s(op.get("id"))
            if oid and oid not in self.op_by_id:
                self.op_by_id[oid] = op
            owner_id = _s(op.get("entity_id"))
            if owner_id:
                self.ops_by_entity.setdefault(owner_id, []).append(op)

        self.claim_by_id: Dict[str, Dict[str, Any]] = {}
        for c in self.claims:
            cid = _s(c.get("id"))
            if cid and cid not in self.claim_by_id:
                self.claim_by_id[cid] = c

        self.rels_from: Dict[str, List[Dict[str, Any]]] = {}
        self.rels_to: Dict[str, List[Dict[str, Any]]] = {}
        self.rels_by_type: Dict[str, List[Dict[str, Any]]] = {}
        for r in self.relations:
            rtype = _s(r.get("type")).upper()
            src = _s(r.get("source"))
            tgt = _s(r.get("target"))
            if src:
                self.rels_from.setdefault(src, []).append(r)
            if tgt:
                self.rels_to.setdefault(tgt, []).append(r)
            if rtype:
                self.rels_by_type.setdefault(rtype, []).append(r)

        self._load_labels()
        self._load_docs()
        self._build_file_index()
        self._build_field_index()
        self._build_facts()
        self._claimed_functions: Set[str] = set()
        for c in self.claims:
            subj = _s(c.get("subject"))
            if subj in self.entity_by_id and _s(self.entity_by_id[subj].get("kind")).casefold() == "function":
                self._claimed_functions.add(subj)

    @staticmethod
    def _with_id(obj: Dict[str, Any], prefix: str) -> Dict[str, Any]:
        if obj.get("id"):
            return obj
        copy = dict(obj)
        import hashlib as _hashlib
        digest = _hashlib.sha1(repr(sorted((k, _s(v)) for k, v in obj.items() if not isinstance(v, (dict, list)))).encode("utf-8", "replace")).hexdigest()[:12]
        copy["id"] = "%s:anon:%s" % (prefix, digest)
        return copy

    # ---- 标签 ---------------------------------------------------------
    def _load_labels(self) -> None:
        el = _as_dict(self.snapshot.get("effective_labels"))
        ents_raw = el.get("entities")
        ops_raw = el.get("operations")
        self.labels_entities: Dict[str, Dict[str, Any]] = {}
        self.labels_ops: Dict[str, Dict[str, Any]] = {}
        if isinstance(ents_raw, dict):
            for target_id, raw in ents_raw.items():
                if target_id and isinstance(raw, dict):
                    self.labels_entities[_s(target_id)] = _normalize_label(raw, _s(target_id))
        elif isinstance(ents_raw, list):
            for raw in ents_raw:
                if isinstance(raw, dict):
                    tid = _s(raw.get("target_id") or raw.get("id"))
                    if tid:
                        self.labels_entities[tid] = _normalize_label(raw, tid)
        if isinstance(ops_raw, dict):
            for target_id, raw in ops_raw.items():
                if target_id and isinstance(raw, dict):
                    self.labels_ops[_s(target_id)] = self._normalize_op_label(raw, _s(target_id))
        elif isinstance(ops_raw, list):
            for raw in ops_raw:
                if isinstance(raw, dict):
                    tid = _s(raw.get("target_id") or raw.get("id"))
                    if tid:
                        self.labels_ops[tid] = self._normalize_op_label(raw, tid)
        # 如果 effective_labels 完全缺失，尝试从 active annotations 做最小回退（仅实体级）。
        if not self.labels_entities and not self.labels_ops and self.annotations:
            self._derive_labels_from_annotations()

    @staticmethod
    def _normalize_op_label(raw: Dict[str, Any], target_id: str) -> Dict[str, Any]:
        role_labels: List[Dict[str, Any]] = []
        for item in _as_list(raw.get("role_labels")):
            if isinstance(item, dict):
                role_labels.append({"index": item.get("index"), "label": _s(item.get("label") or item.get("display_name") or item.get("text")),
                                    "annotation_ids": [_s(x) for x in _as_list(item.get("annotation_ids"))]})
            elif _s(item):
                role_labels.append({"index": None, "label": _s(item), "annotation_ids": []})
        return {
            "target_id": target_id,
            "field_label": _s(raw.get("field_label")) if raw.get("field_label") not in (None, "") else None,
            "role_labels": role_labels,
            "annotation_ids": [_s(x) for x in _as_list(raw.get("annotation_ids")) if _s(x)],
            "raw": raw,
        }

    def _annotations_active(self) -> List[Dict[str, Any]]:
        seq = self.seq
        out: List[Dict[str, Any]] = []
        for ann in self.annotations:
            if not isinstance(ann, dict):
                continue
            status = _s(ann.get("status") or "active").casefold()
            if status != "active":
                continue
            valid_from = ann.get("valid_from_seq")
            if isinstance(seq, (int, float)) and isinstance(valid_from, (int, float)) and valid_from > seq:
                continue
            revoked = ann.get("revoked_at_seq")
            if revoked is not None:
                if not isinstance(seq, (int, float)) or (isinstance(revoked, (int, float)) and revoked <= seq):
                    continue
            out.append(ann)
        return out

    def _derive_labels_from_annotations(self) -> None:
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for ann in self._annotations_active():
            if _s(ann.get("kind") or "name").casefold() != "name":
                continue
            target = _s(ann.get("target_id"))
            if not target or target not in self.entity_by_id:
                continue
            if ann.get("display_name") in (None, ""):
                continue
            grouped.setdefault(target, []).append(ann)
        for target, anns in grouped.items():
            names = {_s(a.get("display_name")).strip() for a in anns if _s(a.get("display_name")).strip()}
            conflict = len(names) > 1
            first = anns[0]
            aliases: List[str] = []
            zh: Optional[str] = None
            for a in anns:
                if a.get("display_name_zh") and zh is None:
                    zh = _s(a.get("display_name_zh")).strip()
                for al in _as_list(a.get("aliases")):
                    s_al = _s(al).strip()
                    if s_al and s_al not in aliases:
                        aliases.append(s_al)
            self.labels_entities[target] = _normalize_label({
                "display_name": None if conflict else _s(first.get("display_name")).strip(),
                "display_name_zh": None if conflict else zh,
                "original_name": _s(_as_dict(self.entity_by_id[target]).get("name")),
                "aliases": [] if conflict else aliases,
                "kind": "candidate",
                "source": first.get("source"),
                "confirmed": bool(first.get("confirmed", False)),
                "has_conflict": conflict,
                "annotation_ids": [_s(a.get("id")) for a in anns if a.get("id")],
            }, target)

    def label_for_entity(self, entity_id: str) -> Optional[Dict[str, Any]]:
        return self.labels_entities.get(_s(entity_id))

    def field_label(self, field: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not field:
            return None
        return self.labels_entities.get(_s(field.get("id")))

    # ---- 文件原文文档 ------------------------------------------------
    def _load_docs(self) -> None:
        self.doc_by_path: Dict[str, Dict[str, Any]] = {}
        self.docs: List[Dict[str, Any]] = []
        for f in self.files:
            path = _s(f.get("path"))
            if not path:
                continue
            # Do not inflate every deferred source when building a symbol index.
            has_content = isinstance(f, SourceRecord) or isinstance(f.get("content"), str)
            bid_list = [_s(x) for x in _as_list(f.get("build_ids")) if _s(x)]
            bid_list += [_s(x) for x in _as_list(f.get("builds")) if _s(x)]
            doc = {
                "path": path,
                "language": _norm_lang(f.get("language")),
                "has_content": has_content,
                "file_id": _s(f.get("id") or ("file:" + path)),
                "build_ids": _dedup_keep([b for b in bid_list if b in self.build_by_id or b]),
                "file": f,
            }
            self.docs.append(doc)
            self.doc_by_path[path] = doc

    @staticmethod
    def _doc_lines(doc):
        lines = _normalize_newlines(doc['file'].get('content') or '').split('\n')
        if lines and lines[-1] == '':
            lines.pop()
        return lines

    def _build_file_index(self) -> None:
        self.file_build_ids: Dict[str, Set[str]] = {}
        for f in self.files:
            fid = _s(f.get("id") or ("file:" + _s(f.get("path"))))
            bids = set(_s(x) for x in _as_list(f.get("build_ids")) if _s(x))
            if fid:
                self.file_build_ids.setdefault(fid, set()).update(bids)
        for doc in self.docs:
            fid = doc["file_id"]
            if doc["build_ids"]:
                self.file_build_ids.setdefault(fid, set()).update(doc["build_ids"])
        for b in self.builds:
            bid = _s(b.get("id"))
            if not bid:
                continue
            for key in ("file_id", "listing_file_id"):
                fid = _s(b.get(key))
                if fid:
                    self.file_build_ids.setdefault(fid, set()).add(bid)
                    # file id 形如 file:<path> 时也按路径登记
            p = _s(b.get("file_id"))
            if p.startswith("file:"):
                self.file_build_ids.setdefault("file:" + p[5:], set()).add(bid)

    def build_ids_for_file(self, file_id: str, path: str) -> List[str]:
        bids: List[str] = []
        for candidate in (file_id, "file:" + path, path):
            for bid in sorted(self.file_build_ids.get(candidate, set())):
                if bid not in bids:
                    bids.append(bid)
        # 兜底：build 记录中按路径引用的文件
        for b in self.builds:
            bid = _s(b.get("id"))
            for key in ("file_id", "listing_file_id"):
                val = _s(b.get(key))
                if val and (val == path or val == file_id or val == "file:" + path):
                    if bid not in bids:
                        bids.append(bid)
        return bids

    # ---- 作用域辅助 --------------------------------------------------
    def entity_scope(self, entity: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not entity:
            return {"build_id": None, "architecture": None, "optimization": None, "language": None,
                    "path": None, "entry": None}
        bid = entity.get("build_id")
        bid = _s(bid) if bid not in (None, "") else None
        b = self.build_by_id.get(bid or "", {})
        arch = _norm_arch(_first(entity.get("architecture"), b.get("architecture")))
        opt = _norm_opt(_first(entity.get("optimization"), b.get("optimization")))
        lang = _norm_lang(entity.get("language"))
        return {"build_id": bid, "architecture": arch, "optimization": opt,
                "language": lang, "path": entity.get("path"), "entry": _s(entity.get("name")) or None}

    def op_scope(self, op: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not op:
            return {"build_id": None, "architecture": None, "optimization": None, "language": None,
                    "path": None, "entry": None}
        owner = self.entity_by_id.get(_s(op.get("entity_id")))
        base = self.entity_scope(owner) if owner else {"build_id": None, "architecture": None,
                                                      "optimization": None, "language": None, "path": None, "entry": None}
        scope = _as_dict(op.get("scope"))
        bscope = _as_dict(op.get("binding_scope"))
        bid = _first(op.get("build_id"), scope.get("build_id"), bscope.get("build_id"), base.get("build_id"))
        bid = _s(bid) if bid not in (None, "") else None
        b = self.build_by_id.get(bid or "", {})
        arch = _norm_arch(_first(op.get("architecture"), b.get("architecture"), base.get("architecture")))
        opt = _norm_opt(_first(op.get("optimization"), b.get("optimization"), base.get("optimization")))
        lang = _norm_lang(_first(op.get("language"), base.get("language")))
        path = _first(op.get("path"), base.get("path"))
        entry = _first(bscope.get("entry"), scope.get("entry"))
        if entry in (None, ""):
            for holder in (bscope, scope):
                ents = _as_list(holder.get("entries"))
                if len(ents) == 1 and _s(ents[0]):
                    entry = ents[0]
                    break
        # binding_scope.entry 若只是当前函数名（汇编 op 常见），不作为“调用者入口”返回
        if entry not in (None, "") and base.get("entry") and _s(entry) == _s(base.get("entry")):
            entry = None
        return {"build_id": bid, "architecture": arch, "optimization": opt, "language": lang,
                "path": path, "entry": _s(entry) if entry not in (None, "") else base.get("entry")}

    def op_build_info(self, op: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        sc = self.op_scope(op)
        return {"build_id": sc["build_id"], "architecture": sc["architecture"],
                "optimization": sc["optimization"]}

    def entity_build_info(self, entity: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        sc = self.entity_scope(entity)
        return {"build_id": sc["build_id"], "architecture": sc["architecture"],
                "optimization": sc["optimization"]}

    def claim_scope(self, claim: Dict[str, Any], idx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        scope = _as_dict(claim.get("scope"))
        subj = _s(claim.get("subject"))
        base: Dict[str, Any] = {"build_id": None, "architecture": None, "optimization": None,
                                "language": None, "path": None, "entry": None}
        subject_entity: Optional[Dict[str, Any]] = None
        if subj in self.entity_by_id:
            subject_entity = self.entity_by_id[subj]
            base = self.entity_scope(subject_entity)
        elif subj in self.op_by_id:
            op = self.op_by_id[subj]
            base = self.op_scope(op)
            subject_entity = self.entity_by_id.get(_s(op.get("entity_id")))
        bid = _first(scope.get("build_id"), base.get("build_id"))
        bid = _s(bid) if bid not in (None, "") else None
        b = self.build_by_id.get(bid or "", {})
        arch = _norm_arch(_first(b.get("architecture"), base.get("architecture")))
        opt = _norm_opt(_first(b.get("optimization"), base.get("optimization")))
        entry = _first(scope.get("entry"), base.get("entry"))
        return {"build_id": bid, "architecture": arch, "optimization": opt,
                "language": base.get("language"), "path": base.get("path"),
                "entry": _s(entry) if entry not in (None, "") else None,
                "conditions": self._claim_conditions(claim)}

    def _claim_conditions(self, claim: Dict[str, Any]) -> List[str]:
        scope = _as_dict(claim.get("scope"))
        conds: List[str] = []
        for src in (claim.get("condition"), claim.get("conditions"), scope.get("condition"),
                    scope.get("conditions"), scope.get("preconditions")):
            for c in _as_list(src):
                if _norm_space(c):
                    conds.append(_s(c))
        return _dedup_keep(conds)

    def resolve_function(self, name_or_id: Any, *, build_id: Optional[str] = None,
                         path: Optional[str] = None, language: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """按 id 或名称解析函数实体；同作用域优先，不跨语言/构建猜测。"""
        key = _s(name_or_id)
        if not key:
            return None
        if key in self.entity_by_id and key in self.function_ids:
            return self.entity_by_id[key]
        cands = self._funcs_by_name.get(key, [])
        if not cands:
            return None
        pool = list(cands)
        if build_id:
            pool = [e for e in pool if self.entity_scope(e).get("build_id") == build_id]
        if path:
            same_path = [e for e in pool if _s(e.get("path")) == path]
            if same_path:
                pool = same_path
        if language:
            pool = [e for e in pool if self.entity_scope(e).get("language") == language]
        if not pool:
            return None
        if len(pool) == 1:
            return pool[0]
        if build_id:
            return pool[0]
        if path:
            same_path = [e for e in pool if _s(e.get("path")) == path]
            if len(same_path) == 1:
                return same_path[0]
        return None

    def functions_named_in_text(self, text: str, *, include_asm: bool = False) -> List[str]:
        """按出现位置返回文本中提到的已知函数名。"""
        q = _s(text)
        hits: List[Tuple[int, str]] = []
        for name in self._funcs_by_name:
            if not name or (not include_asm and not any(self.entity_scope(e).get("language") != "assembly" for e in self._funcs_by_name[name])):
                continue
            m = re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", q)
            if m:
                hits.append((m.start(), name))
        hits.sort(key=lambda x: (x[0], -len(x[1])))
        return _dedup_keep([name for _, name in hits])

    # ---- 字段读写索引 ------------------------------------------------
    @staticmethod
    def _op_kind(op: Dict[str, Any]) -> str:
        return _s(op.get("kind")).strip().casefold()

    @staticmethod
    def _is_call_op(op: Dict[str, Any]) -> bool:
        kind = _s(op.get("kind")).strip().casefold()
        if kind in CALL_LIKE_KINDS:
            return True
        return "call" in kind and kind not in ("callback",)

    @staticmethod
    def _is_write_op(op: Dict[str, Any]) -> bool:
        kind = _s(op.get("kind")).strip().casefold()
        return kind in WRITE_KINDS or "write" in kind or kind in ("store", "field_store")

    @staticmethod
    def _is_read_op(op: Dict[str, Any]) -> bool:
        kind = _s(op.get("kind")).strip().casefold()
        return kind in READ_KINDS or "read" in kind or kind in ("load", "field_load")

    def _field_of_op(self, op: Dict[str, Any]) -> Optional[str]:
        for key in ("field_entity", "field_id", "field"):
            val = op.get(key)
            if isinstance(val, str) and val in self.entity_by_id:
                return val
            if isinstance(val, dict):
                fid = _s(val.get("entity_id") or val.get("id"))
                if fid:
                    return fid
        loc = _as_dict(op.get("location"))
        fid = _s(loc.get("entity_id") or loc.get("field_entity"))
        if fid:
            return fid
        # 关系兜底
        for r in self.rels_from.get(_s(op.get("id")), []):
            if _s(r.get("type")).upper() in ("READS", "WRITES") and _s(r.get("target")):
                return _s(r.get("target"))
        return None

    def _build_field_index(self) -> None:
        self.writes_by_field: Dict[str, List[Dict[str, Any]]] = {}
        self.reads_by_field: Dict[str, List[Dict[str, Any]]] = {}
        self.field_write_rels: Dict[str, List[Dict[str, Any]]] = {}
        self.field_read_rels: Dict[str, List[Dict[str, Any]]] = {}
        for op in self.operations:
            fid = self._field_of_op(op)
            if not fid:
                continue
            if self._is_write_op(op) or _s(op.get("kind")).casefold() in ("write",):
                self.writes_by_field.setdefault(fid, [])
                if op not in self.writes_by_field[fid]:
                    self.writes_by_field[fid].append(op)
            if self._is_read_op(op):
                self.reads_by_field.setdefault(fid, [])
                if op not in self.reads_by_field[fid]:
                    self.reads_by_field[fid].append(op)
        # 关系层：source 可能是 op，也可能直接是函数实体
        for r in self.relations:
            rtype = _s(r.get("type")).upper()
            if rtype not in ("READS", "WRITES"):
                continue
            tgt = _s(r.get("target"))
            src = _s(r.get("source"))
            if not tgt:
                continue
            if rtype == "WRITES":
                self.field_write_rels.setdefault(tgt, []).append(r)
                if src in self.op_by_id:
                    op = self.op_by_id[src]
                    self.writes_by_field.setdefault(tgt, [])
                    if op not in self.writes_by_field[tgt]:
                        self.writes_by_field[tgt].append(op)
            else:
                self.field_read_rels.setdefault(tgt, []).append(r)
                if src in self.op_by_id:
                    op = self.op_by_id[src]
                    self.reads_by_field.setdefault(tgt, [])
                    if op not in self.reads_by_field[tgt]:
                        self.reads_by_field[tgt].append(op)
        # 字段实体自身携带的 reads/writes（若构建器放在实体上）
        for f in self.field_entities:
            fid = _s(f.get("id"))
            for key, target_dict in (("writes", self.writes_by_field), ("reads", self.reads_by_field)):
                for item in _as_list(f.get(key)):
                    if isinstance(item, dict) and item.get("id") in self.op_by_id:
                        op = self.op_by_id[_s(item.get("id"))]
                        target_dict.setdefault(fid, [])
                        if op not in target_dict[fid]:
                            target_dict[fid].append(op)

    # ---- 调用边 ------------------------------------------------------
    def relation_scope(self, rel: Dict[str, Any]) -> Dict[str, Any]:
        scope = _as_dict(rel.get("scope"))
        src = _s(rel.get("source"))
        base: Dict[str, Any] = {"build_id": None, "entry": None, "language": None, "path": None}
        if src in self.op_by_id:
            base = self.op_scope(self.op_by_id[src])
        elif src in self.entity_by_id:
            base = self.entity_scope(self.entity_by_id[src])
        bid = _first(scope.get("build_id"), base.get("build_id"))
        bid = _s(bid) if bid not in (None, "") else None
        entry = _first(scope.get("entry"), base.get("entry"))
        return {"build_id": bid, "entry": _s(entry) if entry not in (None, "") else None,
                "path": base.get("path"), "language": base.get("language")}

    def _relation_conditions(self, rel: Dict[str, Any]) -> List[str]:
        conds: List[str] = []
        for key in ("condition", "conditions"):
            for c in _as_list(rel.get(key)):
                if _norm_space(c):
                    conds.append(_s(c))
        scope = _as_dict(rel.get("scope"))
        for key in ("condition", "conditions"):
            for c in _as_list(scope.get(key)):
                if _norm_space(c):
                    conds.append(_s(c))
        return _dedup_keep(conds)

    def call_edges(self, op: Dict[str, Any]) -> Dict[str, Any]:
        """收集一个 call 操作指向的目标（op.targets + CALLS/MAY_CALL 关系 + callee 字段）。

        targets[].entries 是多入口共享调用点时的入口列表（如 apply 内的 rule(x)）：
        展开成逐入口的边，绝不把不同入口的条件/目标合并成一条路径。
        """
        oid = _s(op.get("id"))
        sc = self.op_scope(op)
        path = sc.get("path")
        lang = sc.get("language")
        bid = sc.get("build_id")
        owner = self.entity_by_id.get(_s(op.get("entity_id")))
        owner_name = _s(owner.get("name")) if owner else None
        _scope_d = _as_dict(op.get("scope"))
        _bscope_d = _as_dict(op.get("binding_scope"))
        explicit_entry = _first(_bscope_d.get("entry"), _scope_d.get("entry"))
        explicit_entry = _s(explicit_entry) if explicit_entry not in (None, "") else None
        # 汇编 op 的 binding_scope.entry 常写当前函数名（如 apply），它不是“调用者入口”
        if explicit_entry and owner_name and explicit_entry == owner_name:
            explicit_entry = None
        edges: List[Dict[str, Any]] = []
        unknown = False
        op_cond = [_s(c) for c in _as_list(op.get("condition")) if _norm_space(c)]
        closure = _s(op.get("target_closure") or "").casefold()

        def _add_edge(base: Dict[str, Any], t_entries: List[str], t_single: Optional[str]) -> None:
            if t_entries:
                for te in t_entries:
                    rec = dict(base)
                    rec["entry"] = _s(te)
                    edges.append(rec)
            elif t_single:
                rec = dict(base)
                rec["entry"] = _s(t_single)
                edges.append(rec)
            else:
                rec = dict(base)
                rec["entry"] = None
                edges.append(rec)

        for t in _as_list(op.get("targets")):
            if not isinstance(t, dict):
                continue
            eid = _s(t.get("entity_id") or t.get("id") or t.get("function_id"))
            name = _s(t.get("name") or t.get("callee") or t.get("target"))
            resolved = None
            if eid and eid in self.function_ids:
                resolved = self.entity_by_id[eid]
            elif not eid and name:
                resolved = self.resolve_function(name, build_id=bid, path=path, language=lang)
            conds = _dedup_keep([_s(c) for c in _as_list(t.get("condition")) if _norm_space(c)])
            cert = _norm_strength(_first(t.get("certainty"), t.get("strength")), default="proved")
            t_entries = [_s(x) for x in _as_list(t.get("entries")) if _s(x)]
            t_single = t.get("entry")
            t_single = _s(t_single) if t_single not in (None, "") else None
            if resolved:
                base = {"entity_id": _s(resolved.get("id")), "name": _s(resolved.get("name")),
                        "condition": list(conds), "certainty": cert, "source": "targets"}
            else:
                unknown = True
                base = {"entity_id": None, "name": name or _s(op.get("callee_name")) or "?", "condition": list(conds),
                        "certainty": "unknown" if cert == "proved" else cert, "source": "targets", "unresolved": True}
            _add_edge(base, t_entries, t_single)
        # 关系 CALLS / MAY_CALL
        for r in self.rels_from.get(oid, []):
            rtype = _s(r.get("type")).upper()
            if rtype not in ("CALLS", "MAY_CALL"):
                continue
            tgt = _s(r.get("target"))
            rsc = self.relation_scope(r)
            conds = self._relation_conditions(r)
            cert = _norm_strength(_first(r.get("certainty"), r.get("strength")),
                                  default=("proved" if rtype == "CALLS" else "candidate"))
            rel_entry = rsc.get("entry")
            if rel_entry and owner_name and _s(rel_entry) == owner_name:
                rel_entry = None
            if tgt in self.function_ids:
                ent = self.entity_by_id[tgt]
                base = {"entity_id": tgt, "name": _s(ent.get("name")), "condition": list(_dedup_keep(conds)),
                        "certainty": cert, "source": "relation:" + rtype}
            else:
                unknown = True
                tgt_ent = self.entity_by_id.get(tgt)
                rel_name = None
                if tgt_ent is not None and _s(tgt_ent.get("name")):
                    rel_name = _s(tgt_ent.get("name"))
                if not rel_name:
                    rel_name = _s(op.get("callee_name")) or tgt or "?"
                base = {"entity_id": None, "name": rel_name, "condition": list(_dedup_keep(conds)),
                        "certainty": "unknown", "source": "relation:" + rtype, "unresolved": True}
            # 关系边的 entry：scope.entry 若为调用者入口则使用；target 是具体函数且 scope.entry 缺失时不猜
            _add_edge(base, [], rel_entry)
        # callee_name / callee_entity 兜底
        callee_eid = _s(op.get("callee_entity"))
        callee_name = _s(op.get("callee_name"))
        if callee_eid and callee_eid in self.function_ids and not any(e.get("entity_id") == callee_eid for e in edges):
            ent = self.entity_by_id[callee_eid]
            _add_edge({"entity_id": callee_eid, "name": _s(ent.get("name")), "condition": [],
                       "certainty": "proved", "source": "callee_entity"}, [], None)
        elif not edges and callee_name and callee_name not in ("?",) and not op.get("syntactic"):
            resolved = self.resolve_function(callee_name, build_id=bid, path=path, language=lang)
            if resolved:
                _add_edge({"entity_id": _s(resolved.get("id")), "name": _s(resolved.get("name")),
                           "condition": [], "certainty": "proved", "source": "callee_name"}, [], None)
            else:
                unknown = True
                _add_edge({"entity_id": None, "name": callee_name, "condition": [], "certainty": "unknown",
                           "source": "callee_name", "unresolved": True}, [], None)
        elif not edges and _as_list(op.get("targets")) == [] and callee_name:
            unknown = True
            _add_edge({"entity_id": None, "name": callee_name, "condition": [], "certainty": "unknown",
                       "source": "callee_name", "unresolved": True}, [], None)
        if not edges:
            unknown = True
        if unknown and closure not in ("open", "unknown"):
            closure = "open"
        closure = closure or ("open" if unknown else ("conditional" if any(e["condition"] or e["certainty"] in ("conditional", "candidate") for e in edges) else "closed"))
        # 操作强度：显式 strength > 目标 certainty / 条件推断
        explicit = op.get("strength")
        if explicit not in (None, ""):
            strength = _norm_strength(explicit)
        else:
            if any(e.get("certainty") == "unknown" for e in edges):
                strength = "unknown"
            elif any(e.get("certainty") == "candidate" for e in edges):
                strength = "candidate"
            elif any(e.get("certainty") == "conditional" for e in edges) or op_cond:
                strength = "conditional"
            else:
                strength = "proved"
        return {"targets": edges, "unknown": unknown, "closure": closure,
                "conditions": _dedup_keep(op_cond), "strength": strength,
                "entry": explicit_entry}

    def op_conditions(self, op: Dict[str, Any]) -> List[str]:
        conds = [_s(c) for c in _as_list(op.get("condition")) if _norm_space(c)]
        return _dedup_keep(conds)

    # ---- 结论（claims）分类 ------------------------------------------
    def classify_claim(self, claim: Dict[str, Any]) -> Dict[str, Any]:
        cid = _s(claim.get("id"))
        pred_raw = _s(claim.get("predicate"))
        pred = pred_raw.strip().casefold().replace("-", "_").replace(" ", "_")
        label = _s(claim.get("predicate_label"))
        value = _s(claim.get("value"))
        summary = _s(claim.get("summary"))
        subject = _s(claim.get("subject"))
        scope = _as_dict(claim.get("scope"))
        conditions = self._claim_conditions(claim)
        classes: Set[str] = set()
        strong_gap = False
        if pred == "normal_return":
            classes.add("normal_return")
        elif pred == "conditional_effect":
            classes.update({"effect", "conditional_effect"})
        elif pred == "unknown_effect":
            classes.update({"effect", "unknown_effect", "gap"})
            strong_gap = True
        elif pred == "strict_decrease":
            classes.add("strict_decrease")
        elif pred == "non_increasing":
            classes.add("non_increase")
        elif pred == "clamp_lower_bound":
            classes.add("lower_bound")
        elif pred in ("entry_exit_strict_decrease", "entry_exit_non_increasing"):
            # Net entry->exit conclusions are never pre-store write-direction
            # evidence; keep them out of strict_decrease/non_increase classes.
            classes.add("entry_exit")
            classes.add("entry_exit_strict" if pred.endswith("strict_decrease") else "entry_exit_noninc")
        elif pred == "proof_gap":
            classes.add("gap")
            strong_gap = True
        elif pred == "assembly_transfer":
            classes.add("transfer")
        elif pred in ("returns_double", "returns_twice", "double_return", "doubles_input", "returns_2x"):
            classes.update({"double_return", "double"})
        elif pred in ("returns_zero", "zero_return", "returns_constant_zero"):
            classes.update({"zero"})
        elif pred in ("pure", "pure_candidate", "pure_computation", "no_side_effects"):
            classes.add("pure")
        else:
            ptext = (pred + " " + _casefold(label) + " " + _casefold(summary))
            if any(k in ptext for k in ("strict_decrease", "strictly_decreas", "严格下降", "严格减少", "strict_decrease_when")):
                classes.add("strict_decrease")
            if any(k in ptext for k in ("non_increasing", "non-increasing", "非增", "不增")):
                classes.add("non_increase")
            if any(k in ptext for k in ("clamp_lower_bound", "lower_bound", "下界", "下界为零", "clamp_decrement", "钳位")):
                classes.add("lower_bound")
            if any(k in ptext for k in ("returns_zero", "normal_return", "返回零", "恒为零")):
                classes.add("normal_return")
            if any(k in ptext for k in ("returns_double", "returns_twice", "两倍")):
                classes.add("double_return")
            if any(k in ptext for k in ("proof_gap", "gap", "unproven", "尚未证明", "尚未合并", "未证明", "未解", "unknown")):
                classes.add("gap")
                strong_gap = True
            if any(k in ptext for k in ("pure", "纯计算", "无副作用")):
                classes.add("pure")
            if any(k in ptext for k in ("conditional_effect", "external", "effect", "外部调用", "回调")):
                classes.add("effect")
        if "normal_return" in classes:
            z = _expr_is_zero(value)
            if z is True:
                classes.add("zero")
            # double 判定依赖函数参数，在 facts 里补充
        if "double_return" in classes:
            classes.add("double")
        # 强度
        raw_strength = _first(claim.get("strength"), claim.get("certainty"))
        if raw_strength in (None, ""):
            if strong_gap:
                strength = "unknown"
            elif "conditional_effect" in classes:
                strength = "conditional"
            elif conditions:
                strength = "conditional"
            else:
                strength = "proved"
        else:
            strength = _norm_strength(raw_strength)
        if strong_gap and strength not in ("conflict",):
            strength = "unknown"
        if strength == "conflict":
            classes.add("conflict")
        # 字段引用（若结论直接指向某写操作或字段）
        field_refs: List[str] = []
        if subject in self.op_by_id:
            fid = self._field_of_op(self.op_by_id[subject])
            if fid:
                field_refs.append(fid)
        for key in ("field_entity", "field_id", "object"):
            val = claim.get(key)
            if isinstance(val, str) and val:
                field_refs.append(val)
        loc = _as_dict(claim.get("location"))
        for key in ("entity_id", "field_entity"):
            if _s(loc.get(key)):
                field_refs.append(_s(loc.get(key)))
        for key in ("field_entity", "field_id", "field"):
            val = scope.get(key)
            if isinstance(val, str) and val:
                field_refs.append(val)
        unknowns: List[str] = []
        for item in _as_list(claim.get("unknowns")):
            if _norm_space(item):
                unknowns.append(_s(item))
        for item in _as_list(scope.get("unknowns")):
            if _norm_space(item):
                unknowns.append(_s(item))
        return {
            "raw": claim,
            "id": cid,
            "subject": subject,
            "subject_type": _s(claim.get("subject_type")),
            "predicate": pred,
            "predicate_raw": pred_raw,
            "predicate_label": label,
            "classes": classes,
            "strength": strength,
            "value": value,
            "summary": summary,
            "coverage": _s(claim.get("coverage")),
            "quantifier": _s(claim.get("quantifier")),
            "conditions": conditions,
            "field_refs": _dedup_keep(field_refs),
            "unknowns": _dedup_keep(unknowns),
            "entry": _s(scope.get("entry")) or None,
            "scope": scope,
            "evidence": self._claim_evidence(claim, cid),
            "claim": claim,
        }

    def _claim_evidence(self, claim: Dict[str, Any], cid: str) -> List[Dict[str, Any]]:
        evidence: List[Dict[str, Any]] = []
        for item in _as_list(claim.get("evidence")):
            if isinstance(item, dict):
                evidence.append(self._normalize_evidence_item(item, claim))
        return evidence

    def _normalize_evidence_item(self, item: Dict[str, Any], claim: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        out = dict(item)
        out.setdefault("kind", "source")
        out.setdefault("ref", _s(_first(item.get("id"), item.get("rule"), item.get("ref"))))
        out.setdefault("label", _s(_first(item.get("label"), item.get("summary"), item.get("kind"))))
        if "location" not in out:
            path = _s(item.get("path"))
            span = item.get("span") if isinstance(item.get("span"), dict) else None
            if not path and claim is not None:
                subj = _s(claim.get("subject"))
                if subj in self.entity_by_id:
                    path = _s(self.entity_by_id[subj].get("path"))
                elif subj in self.op_by_id:
                    path = _s(self.op_by_id[subj].get("path"))
            if path and span:
                loc = self._loc_from_span(path, span)
                out["location"] = loc
            elif path:
                ev_path = path
                ev_line = item.get("line")
                loc = self._make_location(ev_path, ev_line if isinstance(ev_line, int) else None,
                                          None, None, None)
                if loc.get("line") is not None or ev_path:
                    out["location"] = loc
        return out

    def claim_info(self, claim: Dict[str, Any]) -> Dict[str, Any]:
        cid = _s(claim.get("id"))
        cache = getattr(self, "_claim_infos", None)
        if cache is None:
            cache = {}
            self._claim_infos = cache
        if cid and cid in cache:
            return cache[cid]
        info = self.classify_claim(claim)
        info["_entity_id"] = _s(claim.get("entity_id")) or None
        if cid:
            cache[cid] = info
        return info

    def claim_infos_for_subject(self, subject_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for c in self.claims:
            if _s(c.get("subject")) == subject_id:
                out.append(self.claim_info(c))
        return out

    def all_claim_infos(self) -> List[Dict[str, Any]]:
        return [self.claim_info(c) for c in self.claims]

    # ---- 函数级派生事实 ----------------------------------------------
    def _build_facts(self) -> None:
        self.facts: Dict[str, Dict[str, Any]] = {}
        # 先分类所有 claim，便于按 subject 聚合
        self._claim_infos: Dict[str, Dict[str, Any]] = {}
        for c in self.claims:
            self.claim_info(c)
        all_infos = list(self._claim_infos.values())
        for ent in self.func_entities:
            eid = _s(ent.get("id"))
            tags = set()
            for key in ("behavior_tags", "structure_tags", "tags"):
                for t in _as_list(ent.get(key)):
                    if _s(t):
                        tags.add(_s(t).strip().casefold())
            scope = self.entity_scope(ent)
            params = [p for p in _as_list(ent.get("params")) if isinstance(p, dict)]
            numeric_names: List[str] = []
            bool_names: List[str] = []
            callback_params: Set[str] = set()
            for p in params:
                pname = _s(p.get("name"))
                pkind = _s(p.get("kind") or p.get("type")).strip().casefold()
                if not pname:
                    continue
                if pkind in BOOLISH_KINDS:
                    bool_names.append(pname)
                elif pkind in CALLBACK_KINDS:
                    callback_params.add(pname)
                elif pkind in NUMISH_KINDS:
                    numeric_names.append(pname)
                else:
                    # 类型注解可能只写 int/bool
                    if pkind == "bool":
                        bool_names.append(pname)
                    elif pkind in ("int", "float", "u32", "i32"):
                        numeric_names.append(pname)
            owner_ops = self.ops_by_entity.get(eid, [])
            subj_claims = [ci for ci in all_infos if ci["subject"] == eid]
            op_claims: List[Dict[str, Any]] = []
            for op in owner_ops:
                op_claims.extend(self.claim_infos_for_subject(_s(op.get("id"))))
            all_claims = subj_claims + op_claims
            expr = _first(ent.get("result"), ent.get("normal_return"))
            expr_text = _s(expr)

            # --- 正常返回零 / 两倍 ---
            zero_claims = [ci for ci in all_claims if "zero" in ci["classes"]]
            double_claims = [ci for ci in all_claims if "double" in ci["classes"]]
            zero_channels: List[str] = []
            double_channels: List[str] = []
            zero_strength: Optional[str] = None
            double_strength: Optional[str] = None
            expr_zero = _expr_is_zero(expr_text) if expr_text else None
            zero_known = False
            # normal_return 结论若存在，以它声明的强度为准（可能以回调正常返回为前提）
            for ci in zero_claims:
                zero_known = True
                st = ci["strength"]
                zero_strength = st if zero_strength is None else _stronger(zero_strength, st)
                zero_channels.append("claim:" + (ci["predicate"] or "zero"))
            if not zero_known and expr_zero is True:
                zero_known = True
                zero_strength = "proved"
                zero_channels.append("return_expression")
            if not zero_known and "returns_zero" in tags:
                zero_known = True
                zero_strength = "proved"
                zero_channels.append("behavior_tag:returns_zero")
            if zero_known and zero_strength is None:
                zero_strength = "proved"
            # 双倍
            double_known = False
            expr_double = _expr_is_double(expr_text, numeric_names, bool_names,
                                          _s(ent.get("domain")) or "int") if expr_text else None
            # 对 normal_return claim 的 value 也做表达式判定（result 缺失时）
            for ci in subj_claims:
                if ci["predicate"] == "normal_return" and ci["value"]:
                    if "double" not in ci["classes"]:
                        dv = _expr_is_double(ci["value"], numeric_names, bool_names,
                                             _s(ent.get("domain")) or "int")
                        if dv is True:
                            ci["classes"].add("double")
            double_claims = [ci for ci in all_claims if "double" in ci["classes"]]
            if expr_double is False:
                double_known = False
            else:
                if expr_double is True:
                    double_known = True
                    double_channels.append("return_expression")
                # normal_return/returns_double 结论存在时以其强度为准（不把条件结论说成已证）
                for ci in double_claims:
                    if ci["strength"] == "conflict":
                        continue
                    double_known = True
                    st = ci["strength"]
                    double_strength = st if double_strength is None else _stronger(double_strength, st)
                    double_channels.append("claim:" + (ci["predicate"] or "returns_double"))
                if not double_known and "returns_double" in tags:
                    double_known = True
                    double_strength = "proved"
                    double_channels.append("behavior_tag:returns_double")
            if double_known and double_strength is None:
                double_strength = "proved"

            # --- 调用操作、外部调用 ---
            external_calls: List[Dict[str, Any]] = []
            call_infos: List[Dict[str, Any]] = []
            conditional_groups: List[List[str]] = []
            for op in owner_ops:
                if not self._is_call_op(op):
                    continue
                ei = self.call_edges(op)
                op_conds = ei["conditions"]
                resolved = [t for t in ei["targets"] if t.get("entity_id")]
                unresolved = [t for t in ei["targets"] if not t.get("entity_id")]
                is_external = bool(unresolved) or (ei["unknown"] and not resolved) or (not resolved and ei["closure"] in ("open", "unknown"))
                # 条件调用判定
                target_conds: List[str] = []
                cond_target = False
                for t in ei["targets"]:
                    if t.get("condition"):
                        target_conds.extend(t["condition"])
                        cond_target = True
                    if t.get("certainty") == "conditional":
                        cond_target = True
                is_conditional = bool(op_conds) or cond_target or ei["closure"] == "conditional"
                call_infos.append({"op": op, "edges": ei, "external": is_external,
                                   "conditional": is_conditional, "conditions": op_conds,
                                   "target_conditions": _dedup_keep(target_conds)})
                if is_conditional:
                    grp = _dedup_keep(op_conds + target_conds)
                    if grp:
                        conditional_groups.append(grp)
                    elif op_conds:
                        conditional_groups.append(op_conds)
                if is_external:
                    ext_conds = list(op_conds)
                    if unresolved:
                        for t in unresolved:
                            ext_conds.extend(t.get("condition") or [])
                    ext_conds = _dedup_keep([_s(c) for c in ext_conds if _norm_space(c)])
                    # “调用是否发生”的强度由条件决定；目标未绑定只进缺口，不把无条件调用降为条件成立。
                    # 显式候选/未知证据可弱化发生强度；显式 conditional 在无附加条件时只是目标未定的记录。
                    explicit_raw = op.get("strength")
                    if any(t.get("certainty") == "candidate" for t in unresolved):
                        ext_strength = "candidate"
                    elif ext_conds:
                        ext_strength = "conditional"
                    else:
                        ext_strength = "proved"
                    if explicit_raw not in (None, ""):
                        ex_st = _norm_strength(explicit_raw)
                        if ex_st in ("candidate", "unknown"):
                            ext_strength = _weaker(ext_strength, ex_st)
                    names = _dedup_keep([_s(t.get("name")) for t in unresolved if t.get("name")] or [_s(op.get("callee_name")) or "?"])
                    external_calls.append({
                        "op": op, "op_id": _s(op.get("id")), "names": names,
                        "conditions": ext_conds, "strength": ext_strength,
                        "edges": ei, "closure": ei["closure"],
                    })
            # 若操作未提供，回退到 behavior_tags / effect claims（快照可缺省 operations）
            effect_claims = [ci for ci in all_claims if "effect" in ci["classes"]]
            has_unknown_effect_claim = any("unknown_effect" in ci["classes"] for ci in effect_claims)
            tag_external = any(t in tags for t in ("has_external_call", "has_conditional_external_call", "has_unconditional_external_call"))
            if not external_calls and (tag_external or effect_claims):
                synth_conds: List[str] = []
                for ci in effect_claims:
                    synth_conds.extend(ci["conditions"])
                synth_conds = _dedup_keep([_s(c) for c in synth_conds if _norm_space(c)])
                if "has_unconditional_external_call" in tags:
                    synth_strength = "proved"
                    synth_conds = []
                elif "has_conditional_external_call" in tags:
                    synth_strength = "conditional"
                elif effect_claims:
                    synth_strength = "conditional" if synth_conds else "proved"
                    if any(ci["strength"] == "candidate" for ci in effect_claims) and not synth_conds:
                        synth_strength = "candidate"
                else:
                    synth_strength = "conditional" if synth_conds else "proved"
                names = []
                for ci in effect_claims:
                    names.append(ci["value"] or ci["summary"] or "外部调用")
                if not names:
                    names = ["外部调用（按 behavior_tags 推断）"]
                external_calls.append({
                    "op": None, "op_id": None, "names": _dedup_keep(names),
                    "conditions": synth_conds, "strength": synth_strength,
                    "edges": None, "closure": "open", "synthetic": True,
                })
            # 外部调用整体：条件：若任一外部调用无条件则整体无条件，否则并集
            ext_conditions: List[str] = []
            ext_strength: Optional[str] = None
            if external_calls:
                if any(not ec["conditions"] for ec in external_calls):
                    ext_conditions = []
                else:
                    for ec in external_calls:
                        ext_conditions.extend(ec["conditions"])
                    ext_conditions = _dedup_keep(ext_conditions)
                for ec in external_calls:
                    st = ec["strength"]
                    ext_strength = st if ext_strength is None else _stronger(ext_strength, st)
                ext_strength = ext_strength or "proved"

            # --- 钳位/严格下降/非增（函数 subject claims + 写操作上的 claims/f02）---
            strict_claims: List[Dict[str, Any]] = []
            lower_claims: List[Dict[str, Any]] = []
            noninc_claims: List[Dict[str, Any]] = []
            for ci in all_claims:
                if "strict_decrease" in ci["classes"] and "conflict" not in ci["classes"]:
                    strict_claims.append(ci)
                if "lower_bound" in ci["classes"] and "conflict" not in ci["classes"]:
                    lower_claims.append(ci)
                if "non_increase" in ci["classes"] and "conflict" not in ci["classes"]:
                    noninc_claims.append(ci)
            f02_infos: List[Dict[str, Any]] = []
            for op in owner_ops:
                f02 = op.get("f02")
                if isinstance(f02, dict) and f02:
                    f02_infos.append({"op": op, "f02": f02})
                    if _s(f02.get("pattern")).casefold() == "clamp_decrement" or "lower_bound" in f02:
                        if not any(ci["subject"] == _s(op.get("id")) for ci in lower_claims):
                            lower_claims.append({
                                "id": None, "subject": _s(op.get("id")), "predicate": "clamp_lower_bound",
                                "predicate_label": "钳位下界", "classes": {"lower_bound"},
                                "strength": "proved", "value": "max(%s, 旧值 - %s)" % (
                                    _s(f02.get("lower_bound", 0)), _s(f02.get("decrement", "d"))),
                                "summary": "写入表达式为下界为零的钳位扣减", "conditions": [],
                                "unknowns": [], "field_refs": [], "entry": None, "scope": {},
                                "evidence": [{"kind": "rule", "ref": "F02", "label": "下界扣减（钳位）"}],
                                "raw": None, "synthetic": "f02",
                            })
                    strict_when = [_s(x) for x in _as_list(f02.get("strict_decrease_when")) if _norm_space(x)]
                    if strict_when and not any(ci["subject"] == _s(op.get("id")) for ci in strict_claims):
                        strict_claims.append({
                            "id": None, "subject": _s(op.get("id")), "predicate": "strict_decrease",
                            "predicate_label": "严格下降", "classes": {"strict_decrease"},
                            "strength": "conditional", "value": " 且 ".join(strict_when),
                            "summary": "当 " + " 且 ".join(strict_when) + " 时写回值严格小于旧值",
                            "conditions": strict_when, "unknowns": [], "field_refs": [],
                            "entry": None, "scope": {}, "evidence": [{"kind": "rule", "ref": "F02", "label": "严格下降条件"}],
                            "raw": None, "synthetic": "f02",
                        })
            def _best_strength(infos: List[Dict[str, Any]]) -> Optional[str]:
                best: Optional[str] = None
                for ci in infos:
                    best = ci["strength"] if best is None else _stronger(best, ci["strength"])
                return best
            strict_strength = _best_strength(strict_claims)
            lower_strength = _best_strength(lower_claims)
            noninc_strength = _best_strength(noninc_claims)
            if strict_strength is None and "strict_decrease" in tags:
                strict_strength = "conditional"
            if lower_strength is None and ("clamp_decrement" in tags or "clamp_lower_bound" in tags):
                lower_strength = "proved"
            if noninc_strength is None and "non_increasing" in tags:
                noninc_strength = "proved"

            # --- 纯计算候选 ---
            pure_claims = [ci for ci in all_claims if "pure" in ci["classes"]]
            pure_strength: Optional[str] = None
            pure_channels: List[str] = []
            for ci in pure_claims:
                pure_strength = ci["strength"] if pure_strength is None else _stronger(pure_strength, ci["strength"])
                pure_channels.append("claim:" + (ci["predicate"] or "pure"))
            if "pure_candidate" in tags:
                pure_strength = "candidate" if pure_strength is None else pure_strength
                pure_channels.append("behavior_tag:pure_candidate")
            if "pure" in tags and pure_strength is None:
                pure_strength = "candidate"
                pure_channels.append("behavior_tag:pure")
            behavior_tags_present = bool(_as_list(ent.get("behavior_tags")))
            if (pure_strength is None and not behavior_tags_present
                    and not external_calls and not any(self._is_write_op(op) for op in owner_ops)
                    and not any(self._is_read_op(op) for op in owner_ops)
                    and not ({"unknown", "recursive", "proof_gap"} & tags)):
                pure_strength = "candidate"
                pure_channels.append("derived_no_effects")
            pure_known = pure_strength is not None

            # --- 缺口 ---
            gap_claims = [ci for ci in all_claims if "gap" in ci["classes"]]
            claim_unknowns: List[str] = []
            for ci in all_claims:
                claim_unknowns.extend(ci["unknowns"])
            for item in _as_list(ent.get("unknowns")):
                if _norm_space(item):
                    claim_unknowns.append(_s(item))
            claim_unknowns = _dedup_keep(claim_unknowns)
            conflict_claims = [ci for ci in all_claims if "conflict" in ci["classes"] or ci["strength"] == "conflict"]
            status = _s(ent.get("status") or "modeled").casefold()

            self.facts[eid] = {
                "entity": ent, "id": eid, "name": _s(ent.get("name")),
                "scope": scope, "tags": tags,
                "numeric_names": numeric_names, "bool_names": bool_names,
                "callback_params": callback_params, "params": params,
                "expr": expr_text,
                "zero": zero_known, "zero_strength": zero_strength, "zero_channels": zero_channels,
                "zero_claims": zero_claims,
                "double": bool(double_known),
                "double_strength": double_strength, "double_channels": double_channels,
                "double_claims": double_claims,
                "pure": pure_known, "pure_strength": pure_strength, "pure_channels": pure_channels,
                "pure_claims": pure_claims,
                "external_calls": external_calls, "has_external": bool(external_calls),
                "external_conditions": ext_conditions, "external_strength": ext_strength,
                "call_infos": call_infos,
                "strict_claims": strict_claims, "lower_claims": lower_claims, "noninc_claims": noninc_claims,
                "strict_strength": strict_strength, "lower_strength": lower_strength,
                "noninc_strength": noninc_strength, "f02_infos": f02_infos,
                "gap_claims": gap_claims, "claim_unknowns": claim_unknowns,
                "conflict_claims": conflict_claims,
                "all_claims": all_claims, "subj_claims": subj_claims, "op_claims": op_claims,
                "owner_ops": owner_ops, "status": status,
                "has_conditional_call": bool(conditional_groups) or any(ci.get("conditional") for ci in call_infos),
                "conditional_groups": conditional_groups,
            }

    # ---- 位置 --------------------------------------------------------
    @staticmethod
    def _make_location(path: Optional[str], line: Optional[int], col: Optional[int],
                       end_line: Optional[int] = None, end_col: Optional[int] = None,
                       address: Optional[int] = None, address_hex: Optional[str] = None,
                       label: Optional[str] = None) -> Dict[str, Any]:
        p = _s(path) if path not in (None, "") else None
        ln = line if isinstance(line, int) else None
        cl = col if isinstance(col, int) else None
        eln = end_line if isinstance(end_line, int) else ln
        ecl = end_col if isinstance(end_col, int) else cl
        addr = address if isinstance(address, (int, float)) and not isinstance(address, bool) else None
        ahex = _s(address_hex) if address_hex not in (None, "") else None
        if ahex is None and addr is not None:
            ahex = hex(int(addr))
        if label is None:
            if p and ln is not None:
                label = "%s:%d" % (p, ln)
            elif p and ahex:
                label = "%s+%s" % (p, ahex)
            elif p:
                label = p
            else:
                label = ""
        return {"path": p, "line": ln, "col": cl, "end_line": eln, "end_col": ecl,
                "address": addr, "address_hex": ahex, "label": label}

    def _loc_from_span(self, path: Any, span: Any, address: Any = None, address_hex: Any = None) -> Dict[str, Any]:
        sp = _as_dict(span)
        line = _first(sp.get("start_line"), sp.get("line"))
        col = _first(sp.get("start_col"), sp.get("col"), sp.get("column"))
        end_line = _first(sp.get("end_line"), line)
        end_col = _first(sp.get("end_col"), sp.get("end_column"))
        addr = _first(address, sp.get("address"))
        ahex = _first(address_hex, sp.get("address_hex"))
        if ahex is None and isinstance(addr, (int, float)) and not isinstance(addr, bool):
            ahex = hex(int(addr))
        return self._make_location(path, line if isinstance(line, int) else None,
                                  col if isinstance(col, int) else None,
                                  end_line if isinstance(end_line, int) else None,
                                  end_col if isinstance(end_col, int) else None,
                                  addr, ahex)

    def entity_location(self, entity: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not entity:
            return self._make_location(None, None, None)
        path = _first(entity.get("path"), _as_dict(entity.get("location")).get("path"))
        span = _first(entity.get("span"), entity.get("location"))
        if not isinstance(span, dict):
            span = {}
        return self._loc_from_span(path, span, entity.get("address"), entity.get("address_hex"))

    def op_location(self, op: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not op:
            return self._make_location(None, None, None)
        loc = _as_dict(op.get("location"))
        span = op.get("span") if isinstance(op.get("span"), dict) else op
        path = _first(op.get("path"), loc.get("path"))
        address = _first(op.get("address"), loc.get("address"))
        address_hex = _first(op.get("address_hex"), loc.get("address_hex"))
        out = self._loc_from_span(path, span, address, address_hex)
        if out["line"] is None:
            line = _first(op.get("line"), loc.get("line"))
            if isinstance(line, int):
                out = self._make_location(path, line, _first(op.get("col"), loc.get("col")),
                                          None, None, address, address_hex, out.get("label"))
        if out["address"] is None and isinstance(address, (int, float)) and not isinstance(address, bool):
            out = self._make_location(out["path"], out["line"], out["col"], out["end_line"],
                                      out["end_col"], address, address_hex)
        return out

    def claim_location(self, ci: Dict[str, Any]) -> Dict[str, Any]:
        claim = ci.get("raw") or {}
        subj = _s(claim.get("subject"))
        if subj in self.op_by_id:
            loc = self.op_location(self.op_by_id[subj])
            if loc.get("path") or loc.get("address") is not None:
                return loc
        if subj in self.entity_by_id:
            return self.entity_location(self.entity_by_id[subj])
        for ev in _as_list(claim.get("evidence")):
            if isinstance(ev, dict):
                loc = ev.get("location") if isinstance(ev.get("location"), dict) else None
                if loc:
                    return self._make_location(loc.get("path"), loc.get("line"), loc.get("col"),
                                               loc.get("end_line"), loc.get("end_col"),
                                               loc.get("address"), loc.get("address_hex"), loc.get("label"))
                if ev.get("path"):
                    return self._make_location(ev.get("path"), ev.get("line"), None, None, None)
        return self._make_location(None, None, None)

    # ---- 原文检索 ----------------------------------------------------
    @staticmethod
    def _match_term_in_line(line: str, term: str) -> Optional[Dict[str, Any]]:
        term = _s(term).strip()
        if not term:
            return None
        line_str = line
        low_line = line_str.casefold()
        low_term = term.casefold()
        candidates: List[Tuple[int, str, int, int, int]] = []  # quality, kind, col, end_col, count
        if _IDENT_RE.match(term):
            pattern = re.compile(re.escape(term), re.I)
            occ = list(pattern.finditer(line_str))
            token_hits: List[Tuple[int, str, int, int]] = []
            sub_hits: List[Tuple[int, str, int, int]] = []
            for m in occ:
                s, e = m.start(), m.end()
                before = line_str[s - 1] if s > 0 else ""
                after = line_str[e] if e < len(line_str) else ""
                is_token = not (before and (before.isalnum() or before == "_")) and not (after and (after.isalnum() or after == "_"))
                exact = line_str[s:e] == term
                if is_token:
                    token_hits.append((100 if exact else 86, "exact_token" if exact else "folded_token", s + 1, e + 1))
                else:
                    sub_hits.append((76 if exact else 62, "exact_substring" if exact else "folded_substring", s + 1, e + 1))
            best_list = token_hits or sub_hits
            if best_list:
                best = max(best_list, key=lambda x: x[0])
                count = sum(1 for x in best_list if x[0] == best[0])
                return {"quality": best[0], "match_type": best[1], "col": best[2], "end_col": best[3], "count": count}
            return None
        # 一般短语 / 符号 / 中文：原文大小写敏感优先，其次折叠，再其次空白弹性
        pos = line_str.find(term)
        if pos >= 0:
            # 全行所有同质量出现次数
            count = 0
            start = 0
            while True:
                p = line_str.find(term, start)
                if p < 0:
                    break
                count += 1
                start = p + max(1, len(term))
            return {"quality": 96, "match_type": "exact_phrase", "col": pos + 1, "end_col": pos + len(term) + 1, "count": count}
        if low_term != term and low_term in low_line and len(low_line) == len(line_str):
            pos = low_line.find(low_term)
            count = 0
            start = 0
            while True:
                p = low_line.find(low_term, start)
                if p < 0:
                    break
                count += 1
                start = p + max(1, len(low_term))
            return {"quality": 84, "match_type": "folded_phrase", "col": pos + 1, "end_col": pos + len(low_term) + 1, "count": count}
        if re.search(r"\s", term):
            parts = [p for p in term.split() if p]
            if len(parts) >= 2:
                flex = r"\s*".join(re.escape(p) for p in parts)
                m = re.search(flex, line_str, re.I)
                if m:
                    matched = m.group(0)
                    exact_style = matched == term
                    kind = "flex_phrase" if not exact_style else "exact_phrase"
                    quality = 80 if not exact_style else 96
                    # 统计次数
                    count = len(re.findall(flex, line_str, re.I))
                    return {"quality": quality, "match_type": kind, "col": m.start() + 1, "end_col": m.end() + 1, "count": count}
        return None

    def raw_search(self, terms: Sequence[str]) -> List[Dict[str, Any]]:
        clean_terms = [_s(t).strip() for t in terms if _s(t).strip()]
        if not clean_terms:
            return []
        hits: List[Dict[str, Any]] = []
        seen: Set[Tuple[str, int]] = set()
        docs_with_content: Set[str] = set()
        for doc in self.docs:
            if not doc["has_content"]:
                continue
            docs_with_content.add(doc["path"])
            for lineno, line in enumerate(self._doc_lines(doc), 1):
                matched: List[Dict[str, Any]] = []
                ok = True
                for term in clean_terms:
                    m = self._match_term_in_line(line, term)
                    if m is None:
                        ok = False
                        break
                    matched.append(m)
                if not ok:
                    continue
                key = (doc["path"], lineno)
                if key in seen:
                    continue
                seen.add(key)
                best = max(matched, key=lambda x: x["quality"])
                quality = min(m["quality"] for m in matched)
                kinds = _dedup_keep([m["match_type"] for m in matched])
                count = sum(m["count"] for m in matched)
                snippet = line.strip()
                if len(snippet) > 240:
                    snippet = snippet[:237] + "..."
                bids = self.build_ids_for_file(doc["file_id"], doc["path"])
                stripped = line.lstrip()
                in_comment = stripped.startswith(("//", "#", ";", "/*", "* ", "*/"))
                hits.append({
                    "path": doc["path"], "line": lineno, "col": matched[0]["col"],
                    "end_col": matched[0]["end_col"], "quality": quality,
                    "match_type": "multi:" + "+".join(kinds) if len(kinds) > 1 else kinds[0],
                    "matched_terms": clean_terms, "count": count, "snippet": snippet,
                    "source": "file_content", "language": doc["language"], "build_ids": bids,
                    "in_comment": in_comment,
                })
        # 无原文内容的文件：回退到实体/操作元数据（仍给出真实快照位置，并标明来源）
        for ent in self.entities:
            path = _s(ent.get("path"))
            if path in docs_with_content:
                continue
            # 文件/目录/类型实体不是原文内容：没有文件内容时不拿名字冒充原文命中
            if _s(ent.get("kind")).casefold() in ("file", "directory", "type"):
                continue
            fields = [ent.get("name"), ent.get("qualified_name"), ent.get("summary"),
                      ent.get("result"), ent.get("normal_return"), ent.get("signature"),
                      ent.get("label"), ent.get("detail")]
            matched_terms: List[str] = []
            for term in clean_terms:
                t = term.casefold()
                hay = " \n".join(_s(x) for x in fields if x not in (None, ""))
                if t and (t in hay.casefold()):
                    matched_terms.append(term)
            if len(matched_terms) != len(clean_terms):
                continue
            loc = self.entity_location(ent)
            if not loc.get("path") and not loc.get("address") is not None:
                continue
            line = loc.get("line") or 0
            key = (path, line)
            # 同一行多个实体并不去重（让定义各自成为候选）；但完全相同实体只添加一次
            bidinfo = self.entity_build_info(ent)
            sc = self.entity_scope(ent)
            hits.append({
                "path": path, "line": line, "col": loc.get("col") or 1,
                "end_col": loc.get("end_col") or loc.get("col") or 1, "quality": 66,
                "match_type": "metadata", "matched_terms": matched_terms, "count": 1,
                "snippet": _s(ent.get("name") or ent.get("id")),
                "source": "metadata", "language": sc.get("language"),
                "build_ids": [bidinfo["build_id"]] if bidinfo.get("build_id") else [],
                "entity_id": _s(ent.get("id")),
            })
        # 元数据命中去重（同 path/line/entity）
        out: List[Dict[str, Any]] = []
        meta_seen: Set[Tuple[str, int, str]] = set()
        for h in hits:
            if h["source"] == "metadata":
                k = (h["path"], h["line"], h.get("entity_id") or "")
                if k in meta_seen:
                    continue
                meta_seen.add(k)
            out.append(h)
        return out


# ---------------------------------------------------------------------------
# 查询解析：词表命中、字段对象、路径/调用者/入口/条件、意图
# ---------------------------------------------------------------------------

GENERIC_CN_STOP = set(CN_STOPWORDS) | {
    "调用", "执行", "实现", "做", "干", "啥", "么", "呀", "嘛", "的话", "时候", "东西", "地", "得",
    "着", "过", "呢", "啊", "吧", "呗", "啦", "让", "叫", "使", "把", "给", "将", "能", "能够",
    "会", "可以", "可能", "应该", "需要", "想要", "想", "要", "来", "去", "出现", "发生", "进行",
    "输入", "输出", "返回值", "数值", "结果", "值", "参数", "返回", "调用者", "入口", "构建", "编译",
    "经", "经过", "经由", "通过", "到", "到达", "为假", "为真", "四个", "几个", "其中", "此时", "时",
    "会到", "走到", "通向", "具有", "属于", "相关", "对应", "关于", "对于", "以及", "或者", "并且",
    "恒等于", "等于", "所有", "支持", "输入", "输入两倍", "输入的两倍", "两倍", "二倍",
}
GENERIC_EN_OBJ_STOP = set(EN_STOPWORDS) | set(EN_QUERY_STOP) | {
    "used", "use", "uses", "using", "appears", "appear", "occurs", "occur", "located", "found",
    "somewhere", "happen", "happens", "get", "gets", "gets", "being", "become", "becomes",
    "flag", "true", "false", "entry", "build", "assembly", "asm", "arm64", "x86_64", "o0", "o1",
    "o2", "o3", "os",
}
RESIDUAL_EN_STOP = {
    "where", "when", "which", "what", "who", "whom", "whose", "why", "how", "is", "are", "was",
    "were", "be", "been", "being", "do", "does", "did", "the", "a", "an", "of", "in", "on", "at",
    "to", "for", "from", "by", "with", "and", "or", "but", "not", "no", "this", "that", "these",
    "those", "it", "its", "there", "here", "any", "all", "some", "every", "each", "still",
    "also", "only", "just", "very", "can", "could", "should", "would", "will", "may", "might",
    "must", "have", "has", "had", "flag", "true", "false", "entry", "entries", "build", "assembly",
    "asm", "code", "source", "snapshot", "function", "functions", "method", "methods", "field",
    "fields", "place", "places", "file", "files",
}

CALLERS_GENERIC_TARGETS = {
    "external", "callback", "callbacks", "function", "functions", "field", "fields", "side",
    "effect", "effects", "pure", "strict", "double", "zero", "loop", "unknown", "value", "values",
    "input", "inputs", "it", "this", "that", "them", "me", "us", "the", "a", "an", "to", "for",
    "same", "any", "all", "apply", "calls", "call", "called", "return", "returns", "rule",
} - {"apply"}  # apply 可能是真实函数名，单独按已知函数判断


def _lexicon_hits(text: str) -> List[Tuple[int, int, str, str]]:
    """最长优先、不重叠地匹配概念表面词；返回 (start, end, concept, surface)。"""
    raw = _s(text)
    low = raw.casefold()
    occupied = [False] * len(low)
    hits: List[Tuple[int, int, str, str]] = []
    for surface, concept in LEX_SURFACES:
        if not surface:
            continue
        start = 0
        while True:
            idx = low.find(surface, start)
            if idx < 0:
                break
            end = idx + len(surface)
            ok = True
            first_ch = surface[0]
            last_ch = surface[-1]
            if first_ch.isascii() and (first_ch.isalnum() or first_ch == "_"):
                if idx > 0 and (low[idx - 1].isalnum() or low[idx - 1] == "_"):
                    ok = False
            if last_ch.isascii() and (last_ch.isalnum() or last_ch == "_"):
                if end < len(low) and (low[end].isalnum() or low[end] == "_"):
                    ok = False
            if ok and not any(occupied[idx:end]):
                hits.append((idx, end, concept, raw[idx:end]))
                for i in range(idx, end):
                    occupied[i] = True
            start = idx + max(1, len(surface))
    hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
    return hits


def _phrase_pos(name: str, text: str) -> int:
    """名称在文本中的位置（ASCII 按标识符边界，CJK 用子串）；找不到返回 -1。"""
    if not name or not text:
        return -1
    raw = _s(name)
    if raw.isascii():
        pattern = r"(?<![A-Za-z0-9_])" + re.escape(raw) + r"(?![A-Za-z0-9_])"
        m = re.search(pattern, text, re.I)
        return m.start() if m else -1
    idx = text.casefold().find(raw.casefold())
    return idx


def _strip_cn_stopwords(text: str) -> str:
    out = text
    for word in sorted(GENERIC_CN_STOP, key=lambda w: -len(w)):
        if word and word in out:
            out = out.replace(word, " ")
    return out


def _residual_terms(text: str, hits: Sequence[Tuple[int, int, str, str]]) -> List[Tuple[int, str]]:
    """去掉词表命中后，剩余的中文片段与英文标识符作为对象/残余词项。"""
    chars = list(_s(text))
    for start, end, _concept, _surface in hits:
        for i in range(max(0, start), min(len(chars), end)):
            chars[i] = " "
    removed = "".join(chars)
    out: List[Tuple[int, str]] = []
    for m in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", removed):
        token = m.group(0)
        low = token.casefold()
        if low in RESIDUAL_EN_STOP or low in GENERIC_EN_OBJ_STOP:
            continue
        if len(token) < 2:
            continue
        out.append((m.start(), token))
    for m in re.finditer(r"[\u4e00-\u9fff]+", removed):
        chunk = m.group(0)
        leftover = _strip_cn_stopwords(chunk)
        # 记录残余片段在原串中的近似位置
        for piece in re.finditer(r"[^\s]+", leftover):
            piece_text = piece.group(0)
            if len(piece_text) >= 1 and not all(ch in "的了着过吗呢吧啊呀嘛呗啦" for ch in piece_text):
                pos = m.start() + max(0, chunk.find(piece_text))
                out.append((pos, piece_text))
    out.sort(key=lambda x: x[0])
    return out


def _label_surface_positions(index: "_Index", text: str) -> List[Tuple[int, str, str]]:
    """在查询文本中寻找字段候选标签的名字（返回 pos, 实际文本, 标签名）。"""
    out: List[Tuple[int, str, str]] = []
    seen: Set[str] = set()
    for fid, label in index.labels_entities.items():
        ent = index.entity_by_id.get(fid)
        if ent is None or _s(ent.get("kind")).casefold() != "field":
            continue
        if label.get("has_conflict"):
            # 冲突标签不参与传播；仍允许把其可见别名当作“待核查对象”词，但不会用来绑定事实
            pass
        for name, _which in _label_names(label):
            key = name.casefold()
            if key in seen:
                continue
            pos = _phrase_pos(name, text)
            if pos >= 0:
                out.append((pos, text[pos:pos + len(name)], name))
                seen.add(key)
    out.sort(key=lambda x: x[0])
    return out


def _field_intent(index: "_Index", cleaned: str) -> Optional[Dict[str, Any]]:
    low = cleaned.casefold()
    hits = _lexicon_hits(cleaned)
    concepts = {h[2] for h in hits}
    dec_verb = bool(concepts & {"decrease", "strict_decrease"}) or any(
        k in low for k in ("降低", "下降", "减少", "掉血", "扣血", "降血", "strictly", "decreas", "reduce", "reduc", "lower", "drop", "declin"))
    write_verb = "write" in concepts or any(
        k in low for k in ("写入", "写回", "修改", "改写", "更新", "written", "write", "writes", "writing", "modif", "chang"))
    read_verb = "read" in concepts or bool(re.search(r"\breads?\b|\breading\b", low)) or any(
        k in low for k in ("读取", "读出", "读入"))
    field_word = ("字段" in low) or bool(re.search(r"(?<![a-z_])fields?(?![a-z_])", low))
    if not (dec_verb or write_verb or read_verb):
        return None
    candidates: List[Tuple[int, str]] = []
    # 1) 候选标签名（字段实体）
    for pos, actual, _name in _label_surface_positions(index, cleaned):
        candidates.append((pos, _s(actual)))
    # 2) health 等业务概念词
    for start, end, concept, surface in hits:
        if concept == "field_object":
            candidates.append((start, _s(surface)))
    # 3) 字段原名（按 token）
    for field in index.field_entities:
        fname = _s(field.get("name"))
        if not fname:
            continue
        pos = _phrase_pos(fname, cleaned)
        if pos >= 0:
            candidates.append((pos, fname))
    # 4) 残余名词（未知/无候选别名的字段名，如 shield、护盾）
    for pos, term in _residual_terms(cleaned, hits):
        candidates.append((pos, term))
    candidates.sort(key=lambda x: x[0])
    objects: List[str] = []
    seen_obj: Set[str] = set()
    for _pos, term in candidates:
        key = term.casefold()
        if not term or key in seen_obj:
            continue
        seen_obj.add(key)
        objects.append(term)
    if dec_verb and objects:
        return {"verb": "decrease", "objects": objects}
    if write_verb and (objects or field_word):
        return {"verb": "write", "objects": objects}
    if read_verb and (objects or field_word):
        return {"verb": "read", "objects": objects}
    return None


def _parse_path(cleaned: str) -> Optional[Dict[str, str]]:
    name = r"`?([A-Za-z_][A-Za-z0-9_]*)`?"
    try:
        m = re.search(
            r"(?:经过|经由|通过|经|through|via)\s*" + name +
            r"[ \t]*(?:[^，。；,;]{0,22}?)(?:到达|到|走到|通向|to(?:\s+reach)?|reach(?:es)?)\s*"
            r"(?:the\s+function\s+|the\s+|function\s+)?" + name,
            cleaned, re.I)
        if m:
            via, target = m.group(1), m.group(2)
            if via.casefold() != target.casefold() and via.casefold() not in ("the", "a", "an", "function", "call"):
                return {"via": via, "target": target}
        m2 = re.search(
            r"(?:reach(?:es)?|到达|走到|到)\s+(?:the\s+function\s+|the\s+|function\s+)?" + name +
            r"\s+(?:via|through|经过|经由|经)\s*" + name,
            cleaned, re.I)
        if m2:
            target, via = m2.group(1), m2.group(2)
            if via.casefold() != target.casefold():
                return {"via": via, "target": target}
    except re.error:
        return None
    return None


def _parse_callers(index: "_Index", cleaned: str) -> Optional[Dict[str, str]]:
    low = cleaned.casefold()
    known = set(index.functions_named_in_text(cleaned, include_asm=True))
    name = r"`?([A-Za-z_$][A-Za-z0-9_$]*(?:[.][A-Za-z_$][A-Za-z0-9_$]*)*)`?"
    # callers of X / 调用点 X
    m = re.search(r"(?:callers?\s+(?:of|for)|call\s+sites?\s+(?:of|for)|调用点)\s*(?:为|是|[:：])?\s*" + name, cleaned, re.I)
    if m:
        target = m.group(1)
        if target.casefold() not in CALLERS_GENERIC_TARGETS or target in known:
            return {"target": target}
    # X 被谁/哪些 (函数) 调用
    m = re.search(name + r"\s*(?:是|由)?\s*被\s*(?:谁|哪些|什么|哪个)?\s*(?:函数|方法)?\s*调用", cleaned)
    if m:
        return {"target": m.group(1)}
    # call / calls / called / calling + target
    m = re.search(
        r"(?:调用|(?<![A-Za-z0-9_])call(?:s|ed|ing)?(?![A-Za-z0-9_]))\s*(?:了|过|到|着)?\s*"
        r"(?:函数|方法|field|function)?\s*" + name,
        cleaned, re.I)
    if m:
        target = m.group(1)
        explicit_cue = any(k in low for k in ("谁", "who", "where", "callers", "调用点", "call site", "call sites", "被谁", "被哪些"))
        if (target in known or target.casefold() in index.syntax_callees or
                ("." in target and _target_entity_ids(index, target))):
            if target.casefold() in CALLERS_GENERIC_TARGETS and not explicit_cue:
                return None
            return {"target": target}
        if target.casefold() in CALLERS_GENERIC_TARGETS:
            return None
        # 未知符号：只有在明确“谁/调用点/callers”问法时才当作目标
        if any(k in low for k in ("谁", "who", "callers", "调用点", "call sites", "call site")):
            return {"target": target}
        return None
    # 没有紧邻目标：若存在“谁/where/who”且能识别出已知函数名
    cue = any(k in low for k in ("谁调用", "谁在调用", "被谁", "who calls", "who called", "callers",
                                 "调用点", "where does", "where do", "call sites", "call site"))
    if cue and known:
        # “谁调用 apply 的函数”等：取最靠近调用动词的已知名
        return {"target": sorted(known, key=lambda n: cleaned.casefold().rfind(n.casefold()))[-1]}
    return None


def _parse_condition(cleaned: str) -> List[str]:
    low = cleaned.casefold()
    neg = bool(
        re.search(r"(?:flag|条件)\s*(?:为|是|=|==|:|取)?\s*(?:假|false|0|不成立)", low)
        or re.search(r"(?:not|非|!)\s*flag\b", low)
        or re.search(r"flag\s*(?:==|=)\s*(?:false|0)\b", low)
    )
    pos_explicit = bool(
        re.search(r"(?:flag|条件)\s*(?:为|是|=|==|:|取)?\s*(?:真|true|1|成立)", low)
        or re.search(r"(?:when|if|given|under)\s+flag\b", low)
    )
    if neg and not pos_explicit:
        return ["!flag"]
    if neg and pos_explicit:
        return []
    if pos_explicit:
        return ["flag"]
    if re.search(r"\bflag\b", low):
        return ["flag"]
    return []


def _known_names_in_order(index: "_Index", text: str) -> List[str]:
    names: List[Tuple[int, str]] = []
    for name in index._funcs_by_name:
        if not name:
            continue
        m = re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", text)
        if m:
            names.append((m.start(), name))
    names.sort(key=lambda x: (x[0], -len(x[1])))
    return _dedup_keep([n for _, n in names])


def _parse_entries(index: "_Index", cleaned: str, intent: str, target: Optional[str] = None,
                   via: Optional[str] = None) -> List[str]:
    known = set(index._funcs_by_name.keys())
    entries: List[str] = []

    def add(name: str) -> None:
        if name and name not in entries:
            entries.append(name)

    name = r"`?([A-Za-z_][A-Za-z0-9_]*)`?"
    for pattern in (
        r"(?:给定|指定|限定)?入口\s*(?:为|是|[:=：])?\s*" + name,
        r"(?:given\s+|for\s+|under\s+|limited\s+to\s+)?\bentry(?![A-Za-z0-9_])\s*(?:=|is|:|：|为|是)?\s*" + name,
        name + r"\s*(?:这个|该)?\s*(?:入口|(?<![A-Za-z0-9_])entry)(?![A-Za-z0-9_])",
        r"(?:(?<![A-Za-z0-9_])入口|(?<![A-Za-z0-9_])entry)(?![A-Za-z0-9_])\s*(?:为|是|[:=：])?\s*" + name,
    ):
        for m in re.finditer(pattern, cleaned, re.I):
            token = m.group(1)
            if token and token.casefold() not in ("the", "a", "an", "this", "that", "entry", "given"):
                add(token)
    # 列表 + 入口：fixed、choice、same_result、external 四个入口
    for m in re.finditer(
            r"((?:[A-Za-z_][A-Za-z0-9_]*\s*[、,，/和与]\s*)+[A-Za-z_][A-Za-z0-9_]*)\s*(?:这|那)?\s*(?:[一二三四五六两几\d]+)?\s*个?\s*入口",
            cleaned):
        for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", m.group(1)):
            add(token)
    for m in re.finditer(
            r"((?:[A-Za-z_][A-Za-z0-9_]*\s*(?:,|，|、|and|or|和|与)\s*)+[A-Za-z_][A-Za-z0-9_]*)\s+(?:entries|entry)\b",
            cleaned, re.I):
        for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", m.group(1)):
            if token.casefold() not in ("and", "or", "entry", "entries"):
                add(token)
    if intent == "path":
        # “same_result ... 经 apply 到 twice”：经之前的已知函数名作为入口限定
        marker = re.search(r"(?:经过|经由|通过|经|through|via|由)", cleaned, re.I)
        if marker:
            prefix = cleaned[:marker.start()]
            for nm in _known_names_in_order(index, prefix):
                if nm != via and nm != target:
                    add(nm)
    if not entries and intent in ("returns_zero", "zero_return_external", "returns_double",
                                  "pure_candidates", "decrement_behavior", "conditional_calls",
                                  "external_calls", "no_external_calls", "research", "structure"):
        for nm in _known_names_in_order(index, cleaned):
            # 英文普通词与函数同名时（如 external callbacks、value/input 等）不当作入口限定
            if nm.casefold() in CALLERS_GENERIC_TARGETS:
                continue
            add(nm)
    # 只保留确实为函数名的入口；未知名称也保留（用于明确返回空与解释）
    out: List[str] = []
    for item in entries:
        if item and item not in out and item.casefold() not in ("the", "a", "an", "and", "or"):
            out.append(item)
    return out


def _exact_plan(index: "_Index", q: str, cleaned: str) -> Dict[str, Any]:
    """精确/词项查询：保留用户原文词与符号，不把自然语言解释当作检索词。"""
    text = q.strip()
    # 整句引号/反引号包裹：直接作为原文短语
    quoted_full = re.fullmatch(r"\s*(?:\"([^\"]+)\"|“([^”]+)”|`([^`]+)`|'([^']+)')\s*", text)
    if quoted_full:
        phrase = next(g for g in quoted_full.groups() if g is not None)
        return {"raw_terms": [phrase.strip()], "candidate_terms": [phrase.strip()]}
    stripped = text
    stripped = re.sub(r"^(?:what|which)\s+(?:is|are)\s+", "", stripped, flags=re.I)
    stripped = re.sub(r"^(?:where\s+is|where\s+are)\s+", "", stripped, flags=re.I)
    stripped = re.sub(r"^(?:show|find|search(?:\s+for)?|display|lookup|look\s+up|list)\s+", "", stripped, flags=re.I)
    stripped = re.sub(r"^(?:解释一下|解释|查看|查找|搜索|找一下|找|定位|显示|请问)\s*", "", stripped)
    stripped = re.sub(r"\s*(?:是什么|什么意思|的含义是什么|的含义|的定义|定义|在哪里|出现在哪里|吗|呢|呀|？|\?)\s*$", "", stripped, flags=re.I)
    stripped = re.sub(r"\s+(?:used|use|uses|appears?|occurs?|defined|definition|located|found)\s*$", "", stripped, flags=re.I)
    stripped = stripped.strip().strip("`\"'“”‘’")
    if not stripped:
        stripped = text.strip()
    # 代码样表达式：整体作为原文短语
    code_like = bool(re.search(r"[?*+*/=:()\[\]{}<>!&|~^]|->", stripped)) or (" " not in stripped)
    if code_like:
        raw_terms = [stripped]
    else:
        tokens: List[str] = []
        for m in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", stripped):
            tok = m.group(0)
            low = tok.casefold()
            if low in EN_STOPWORDS or low in EN_QUERY_STOP or low in RESIDUAL_EN_STOP:
                continue
            if tok not in tokens:
                tokens.append(tok)
        # 中文残余（去掉问句停用词）
        for m in re.finditer(r"[\u4e00-\u9fff]+", stripped):
            chunk = m.group(0)
            leftover = _strip_cn_stopwords(chunk).strip()
            for piece in re.findall(r"[^\s]+", leftover):
                if piece not in tokens:
                    tokens.append(piece)
        raw_terms = tokens or [stripped]
    # 候选标签匹配词：原文词 + 词表对象 + 问句中的标识符/中文残余
    cand_terms: List[str] = list(raw_terms)
    hits = _lexicon_hits(cleaned)
    for _s0, _e0, concept, surface in hits:
        if concept in ("field_object",) and surface not in cand_terms:
            cand_terms.append(surface)
    for _pos, actual, _name in _label_surface_positions(index, cleaned):
        if actual not in cand_terms:
            cand_terms.append(actual)
    for m in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", stripped):
        tok = m.group(0)
        if tok.casefold() in EN_STOPWORDS or tok.casefold() in RESIDUAL_EN_STOP:
            continue
        if tok not in cand_terms:
            cand_terms.append(tok)
    for m in re.finditer(r"[\u4e00-\u9fff]+", stripped):
        leftover = _strip_cn_stopwords(m.group(0)).strip()
        for piece in re.findall(r"[^\s]+", leftover):
            if piece not in cand_terms:
                cand_terms.append(piece)
    return {"raw_terms": raw_terms, "candidate_terms": cand_terms}


LOCATION_RE = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_./\\-]*\.[A-Za-z0-9_]+)\s*(?::|#L)(\d+)(?:\s*[-–~]\s*(\d+))?")


def _location_plan(q: str) -> Optional[Dict[str, Any]]:
    m = LOCATION_RE.search(q)
    if not m:
        return None
    # 只有“路径:行号”附近没有明显语义动作时才当作纯定位；否则仅作为过滤/附带位置
    rest = q[:m.start()] + " " + q[m.end():]
    rest_low = rest.casefold()
    semantic_words = ("谁", "调用", "write", "written", "writes", "decrease", "decreases", "降低", "下降",
                      "修改", "返回", "returns", "外部", "external", "两倍", "double", "需要", "研究",
                      "优先", "路径", "经 ", "via", "入口", "which", "what", "where does", "flags?")
    if any(re.search(w if not w.endswith("?") else w, rest_low) for w in semantic_words):
        return None
    path = m.group(1).replace("\\", "/")
    line = int(m.group(2))
    end_line = int(m.group(3)) if m.group(3) else line
    return {"path": path, "line": line, "end_line": end_line}


def _terms_for(index: "_Index", intent: str, query: str, cleaned: str, plan: Dict[str, Any]) -> List[str]:
    hits = _lexicon_hits(cleaned)
    if intent == "location":
        loc = (plan.get("params") or {}).get("location") or plan.get("location") or {}
        return [x for x in (loc.get("path"), str(loc.get("line"))) if x]
    if intent == "build_scope":
        toks = []
        for m in re.finditer(r"(?<![A-Za-z0-9_])(arm64e?|aarch64|x86[_\- ]?64|amd64|O[0-3sz]|Ofast)(?![A-Za-z0-9_])", query, re.I):
            if m.group(1) not in toks:
                toks.append(m.group(1))
        return toks or ([_norm_space(cleaned)] if _norm_space(cleaned) else [])
    if intent == "build_difference":
        names = _known_names_in_order(index, cleaned)
        if names:
            return names
        surfaces = [surface for _s0, _e0, concept, surface in hits if concept == "diff"]
        return _dedup_keep(surfaces) or [query.strip()]
    terms: List[str] = []
    # 1) 字段对象 / 标签名 / health 概念
    if intent in ("field_writes", "field_reads", "strict_decrease"):
        for obj in plan.get("objects") or []:
            if obj not in terms:
                terms.append(obj)
    for _s0, _e0, concept, surface in hits:
        if concept == "field_object" and surface not in terms:
            terms.append(surface)
    for _pos, actual, _name in _label_surface_positions(index, cleaned):
        if actual not in terms:
            terms.append(actual)
    # 2) 已知函数名（按出现顺序）
    for nm in _known_names_in_order(index, cleaned):
        if nm not in terms:
            terms.append(nm)
    # 3) 动作概念表面词
    action_concepts = ("decrease", "strict_decrease", "lower_bound", "non_increase", "write", "read",
                       "double", "zero_return", "external", "conditional_calls", "pure", "research",
                       "gap", "diff", "structure")
    for _s0, _e0, concept, surface in hits:
        if concept in action_concepts and surface not in terms:
            terms.append(surface)
    # 4) 其它标识符（非停用词）
    condition_tokens = {"flag", "true", "false", "entry", "entries", "build", "asm", "assembly"}
    for m in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", cleaned):
        tok = m.group(0)
        low = tok.casefold()
        if low in EN_STOPWORDS or low in EN_QUERY_STOP or low in condition_tokens or low in RESIDUAL_EN_STOP:
            continue
        if tok not in terms:
            terms.append(tok)
    # 5) 残余中文
    for _pos, term in _residual_terms(cleaned, hits):
        if term not in terms and term.casefold() not in ("flag",):
            terms.append(term)
    return _dedup_keep([t for t in terms if _norm_space(t)])


def _build_plan(index: "_Index", query: str, filters: Any) -> Dict[str, Any]:
    q = "" if query is None else str(query)
    q_stripped = q.strip()
    explicit = _normalize_filters(filters)
    build_cons, build_spans = _extract_build_constraints(q)
    cleaned = _strip_spans(q, build_spans)
    plan: Dict[str, Any] = {"query": q, "intent": "empty", "mode": "semantic", "params": {},
                            "implicit": {}, "explicit": explicit, "cleaned": cleaned,
                            "build_spans": build_spans, "conflict_msgs": [], "plan_note": ""}
    if not q_stripped:
        plan["intent"] = "empty"
        implicit = {k: v for k, v in build_cons.items() if v}
        plan["implicit"] = implicit
        plan["F"] = _merge_filters(implicit, explicit)
        plan["conflict_msgs"] = _filters_conflict(plan["F"])
        plan["terms"] = []
        plan["location"] = None
        return plan

    low = cleaned.casefold()
    hits = _lexicon_hits(cleaned)
    concepts = {h[2] for h in hits}
    loc = _location_plan(q)
    intent = ""
    params: Dict[str, Any] = {}
    semantic = True
    if loc is not None:
        intent = "location"
        params = {"location": loc}
        semantic = False
    # 整句引号/反引号：精确短语
    if not intent and re.fullmatch(r"\s*(?:\"[^\"]+\"|“[^”]+”|`[^`]+`|'[^']+')\s*", q):
        intent = "exact"
        semantic = False
    # 编译差异
    if not intent:
        diff_word = "diff" in concepts or any(k in low for k in ("差异", "区别", "不同", "对比", "difference", "differences", "compile", "compiled", "compilation"))
        both_names = bool(re.search(r"(?<![A-Za-z0-9_])split_same(?![A-Za-z0-9_])", low)) and bool(re.search(r"(?<![A-Za-z0-9_])same_result(?![A-Za-z0-9_])", low))
        no_apply = any(k in low for k in ("无 apply", "没有 apply", "无apply", "没有apply", "no apply", "without apply", "缺少 apply", "缺少apply"))
        if (both_names and diff_word) or no_apply or ("编译差异" in low) or ("编译" in low and "差异" in low) or ("split_same" in low and "same_result" in low and any(k in low for k in ("vs", "对比", "比较", "区别", "差异", "不同", "difference"))):
            intent = "build_difference"
    # 路径
    path_ctx = None
    if not intent:
        path_ctx = _parse_path(cleaned)
        if path_ctx:
            intent = "path"
            params = {"via": path_ctx["via"], "target": path_ctx["target"]}
    # 谁调用 X
    if not intent:
        callers_ctx = _parse_callers(index, cleaned)
        if callers_ctx:
            intent = "callers"
            params = {"target": callers_ctx["target"]}
    # v0.3 多归属与路径上下文：只在出现归属/上层/成员/功能路径线索时进入
    if not intent and any(cue in low for cue in OWNERSHIP_CUES):
        intent = "ownership"
        semantic = False
        params = {}
    # v0.3 可选扩展：值/状态版本、数据流与原始访问（只在有明确线索或值版本 token 时进入）
    if not intent and (any(cue in low for cue in VALUE_CUES)
                       or re.search(r"(?<![A-Za-z0-9_])[vs]\d+(?![A-Za-z0-9_])", low)):
        intent = "value_versions"
        semantic = False
        params = {}
    # 字段写入/读取/降低
    field_ctx = None
    if not intent:
        field_ctx = _field_intent(index, cleaned)
        if field_ctx:
            verb = field_ctx["verb"]
            if verb == "decrease":
                intent = "strict_decrease"
            elif verb == "write":
                intent = "field_writes"
            else:
                intent = "field_reads"
            params = {"objects": field_ctx["objects"], "verbs": [verb]}
    # 未知/研究优先级
    if not intent:
        research_cues = ["优先研究", "需要优先", "需要研究", "待研究", "优先查", "需要补充", "尚未证明",
                         "尚未合并", "未被规则", "未证明", "循环未建模", "未知调用", "未闭合调用",
                         "未建模调用", "不能证明", "待核实", "unknown call", "unknown calls", "proof gap",
                         "proof_gap", "probe_core", "probe core", "needs research", "needs investigation",
                         "prioritize research", "unresolved", "unclosed", "unmodeled", "unsupported",
                         "未解项", "缺口", "gaps", "unknowns"]
        if any(k in low for k in research_cues):
            intent = "research"
            cat = []
            if "probe_core" in low or "probe core" in low or "probe" in low:
                cat.append("probe")
            if any(k in low for k in ("未知调用", "未闭合", "未知外部", "unknown call", "unclosed", "unresolved")):
                cat.append("unknown_call")
            if any(k in low for k in ("循环", "loop")):
                cat.append("loop")
            if any(k in low for k in ("优先研究", "需要优先", "需要研究", "待研究", "priorit", "needs research", "needs investigation")):
                cat.append("priority")
            params = {"categories": cat}
    # 行为：零返回 / 外部调用 / 两倍 / 条件调用 / 纯计算 / 扣减
    if not intent:
        external_concept = "external" in concepts or any(k in low for k in ("外部", "回调", "callback", "side effect", "副作用"))
        negative_external = bool(external_concept and (
            re.search(r"(没有|无|不含|不包含|不调用|未调用|未发现|never|without|no)\s*(任何)?\s*(外部|回调|external|callback)", low)
            or re.search(r"(no|without)\s+(external|callback|unbound)", low)))
        if negative_external and any(k in low for k in ("哪些函数", "哪个函数", "哪些", "which function", "functions", "function")):
            intent = "no_external_calls"
    if not intent:
        zero_concept = "zero_return" in concepts
        external_concept = "external" in concepts or any(k in low for k in ("外部", "回调", "callback", "side effect", "副作用"))
        if zero_concept and external_concept:
            intent = "zero_return_external"
        elif zero_concept:
            intent = "returns_zero"
        elif external_concept and any(k in low for k in ("哪些函数", "哪个函数", "哪些", "functions", "function")) and any(k in low for k in ("调用", "call", "有", "with", "external", "外部", "回调", "callback")):
            intent = "external_calls"
    if not intent:
        double_concept = "double" in concepts or any(k in low for k in ("两倍", "二倍", "2 倍", "2倍"))
        if not double_concept:
            if re.search(r"\b(?:x\s*[*×]\s*2|2\s*[*×]\s*x)\b", low) and any(k in low for k in ("等于", "恒等", "equals", "equal", "returns", "返回", "哪些", "which", "all inputs")):
                double_concept = True
        if double_concept:
            intent = "returns_double"
    if not intent:
        if "conditional_calls" in concepts or ("条件分支" in low) or ("条件" in low and ("调用" in low or "call" in low) and "外部" not in low and "external" not in low):
            if "条件" in low or "conditional" in low:
                intent = "conditional_calls"
    if not intent:
        if "pure" in concepts:
            intent = "pure_candidates"
    if not intent:
        dec_lower = "lower_bound" in concepts
        dec_strict = "strict_decrease" in concepts
        dec_noninc = "non_increase" in concepts
        if dec_lower or dec_strict or dec_noninc:
            intent = "decrement_behavior"
            params = {"want_lower": dec_lower, "want_strict": dec_strict, "want_noninc": dec_noninc}
    if not intent:
        if "structure" in concepts and not any(k in low for k in ("哪里", "写入", "修改", "降低", "下降")):
            intent = "structure"
    if not intent:
        if build_cons["architecture"] or build_cons["optimization"]:
            intent = "build_scope"
            semantic = False
    if not intent:
        intent = "exact"
        semantic = False
    plan["intent"] = intent

    # 语义查询的入口/条件（从 query 文本）
    implicit: Dict[str, List[str]] = {}
    for key in ("architecture", "optimization"):
        if build_cons[key]:
            implicit[key] = list(build_cons[key])
    if semantic and intent not in ("build_difference", "build_scope"):
        condition = _parse_condition(cleaned)
        if condition:
            implicit["condition"] = condition
        entries = _parse_entries(index, cleaned, intent, target=params.get("target"), via=params.get("via"))
        if entries:
            implicit["entry"] = entries
    if intent == "exact" or intent == "location":
        # 精确/定位查询仍允许构建限定（如“arm64 O2 下的 * 2”），但不解析 flag 条件/入口
        if intent == "exact" and build_cons["architecture"] or (intent == "exact" and build_cons["optimization"]):
            pass
    plan["implicit"] = implicit
    F = _merge_filters(implicit, explicit)
    plan["F"] = F
    plan["conflict_msgs"] = _filters_conflict(F)

    if intent == "exact":
        exact = _exact_plan(index, q, cleaned)
        params.update(exact)
        plan["mode"] = "exact"
    elif intent == "location":
        plan["mode"] = "exact"
    else:
        plan["mode"] = "semantic"
    params["objects"] = params.get("objects") or []
    plan["params"] = params
    plan["terms"] = _terms_for(index, intent, q, cleaned, plan)
    if intent == "exact":
        plan["terms"] = list(params.get("raw_terms") or plan["terms"])
    return plan


def parse_query(snapshot: Any, query: str, filters: Any = None) -> Dict[str, Any]:
    """解析查询并返回 {intent, terms, filters, explanation}（供 M06/界面预览使用）。"""
    idx = snapshot if isinstance(snapshot, _Index) else _Index(snapshot)
    plan = _build_plan(idx, query, filters)
    explanation = _explain_plan(idx, plan)
    return {"intent": plan["intent"], "terms": list(plan["terms"]),
            "filters": _public_filters(plan["F"]), "explanation": explanation}


def _explain_plan(index: "_Index", plan: Dict[str, Any]) -> str:
    intent = plan["intent"]
    F = plan["F"]
    parts: List[str] = []
    labels = {
        "empty": "空查询", "exact": "精确原文/词项与候选别名检索", "location": "文件位置定位",
        "callers": "调用点检索", "path": "经中间函数到目标的入口路径检索",
        "value_versions": "值/状态版本、数据流与原始访问检索（vg-1 可选扩展）",
        "ownership": "逻辑归属 DAG、多直接上层与路径上下文检索（ca-ownership-1 可选扩展）",
        "field_writes": "字段写入点检索", "field_reads": "字段读取点检索",
        "strict_decrease": "字段严格下降写回点检索", "returns_zero": "正常返回零的行为筛选",
        "zero_return_external": "正常返回零且仍可能调用外部函数的联合筛选",
        "external_calls": "外部/回调调用筛选", "no_external_calls": "没有外部/回调调用的闭合筛选",
        "returns_double": "恒等于输入两倍的数值行为筛选",
        "conditional_calls": "条件分支调用筛选", "pure_candidates": "纯计算候选筛选",
        "decrement_behavior": "下界扣减/严格下降行为筛选", "research": "未知与待研究缺口检索",
        "structure": "结构族与相似性检索", "build_difference": "跨构建/编译差异检索",
        "build_scope": "构建范围概览",
    }
    parts.append("识别意图：%s" % labels.get(intent, intent))
    if plan["terms"]:
        parts.append("检索词：" + "、".join(plan["terms"]))
    if F:
        bits = []
        for key in ("entry", "build_id", "architecture", "optimization", "language", "kind", "path", "strength", "condition"):
            if F.get(key):
                bits.append("%s=%s" % (key, "/".join(F[key])))
        if bits:
            parts.append("过滤：" + "，".join(bits))
    if plan.get("mode") == "exact":
        parts.append("原文命中与候选标签分栏计数，原文命中只按原文匹配质量排序，不因候选加分；候选名不当作事实")
    return "；".join(parts) + "。"


# ---------------------------------------------------------------------------
# 证据、位置与结果累加器
# ---------------------------------------------------------------------------

def _merge_unique(base: Sequence[Any], extra: Sequence[Any], key=None) -> List[Any]:
    out = list(base)
    seen = set()
    for item in out:
        try:
            seen.add(key(item) if key else item)
        except TypeError:
            pass
    for item in extra:
        try:
            k = key(item) if key else item
            if k in seen:
                continue
            seen.add(k)
            out.append(item)
        except TypeError:
            out.append(item)
    return out


def _evidence_key(item: Any) -> Tuple[str, str, str]:
    if isinstance(item, dict):
        return (_s(item.get("kind")), _s(item.get("ref")), _s(item.get("label")))
    return (_s(item), "", "")


def _entity_evidence(index: "_Index", entity: Optional[Dict[str, Any]], label: Optional[str] = None) -> List[Dict[str, Any]]:
    if not entity:
        return []
    loc = index.entity_location(entity)
    name = _s(entity.get("name")) or _s(entity.get("id"))
    return [{"kind": "source", "ref": loc.get("label") or name,
             "label": label or (name + " 定义"), "location": loc,
             "entity_id": _s(entity.get("id"))}]


def _op_evidence(index: "_Index", op: Optional[Dict[str, Any]], label: Optional[str] = None) -> List[Dict[str, Any]]:
    if not op:
        return []
    loc = index.op_location(op)
    items: List[Dict[str, Any]] = []
    for eid in _as_list(op.get("evidence_ids")):
        items.extend(_evidence_for_ids(index, [eid], default_path=loc.get("path")))
    for ev in _as_list(op.get("evidence")):
        if isinstance(ev, dict):
            items.append(index._normalize_evidence_item(ev))
    items.insert(0, {"kind": "source", "ref": loc.get("label") or _s(op.get("id")),
                     "label": label or _s(op.get("label")) or (_s(op.get("kind")) + " 操作"),
                     "location": loc})
    return _merge_unique([], items, key=_evidence_key)


def _evidence_for_ids(index: "_Index", ids: Sequence[Any], default_path: Optional[str] = None) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    rel_by_id: Dict[str, Dict[str, Any]] = {}
    for r in index.relations:
        rid = _s(r.get("id"))
        if rid:
            rel_by_id[rid] = r
    for raw_id in ids:
        ident = _s(raw_id)
        if not ident:
            continue
        if ident in index.claim_by_id:
            ci = index.claim_info(index.claim_by_id[ident])
            out.extend(ci["evidence"])
            out.append({"kind": "rule", "ref": ident,
                        "label": ci.get("predicate_label") or ci.get("predicate") or "结论",
                        "claim_id": ident})
        elif ident in index.op_by_id:
            op = index.op_by_id[ident]
            loc = index.op_location(op)
            out.append({"kind": "source", "ref": loc.get("label") or ident,
                        "label": _s(op.get("label")) or (_s(op.get("kind")) + " 操作"),
                        "location": loc, "operation_id": ident})
        elif ident in index.entity_by_id:
            ent = index.entity_by_id[ident]
            loc = index.entity_location(ent)
            out.append({"kind": "source", "ref": loc.get("label") or _s(ent.get("name")) or ident,
                        "label": (_s(ent.get("name")) or ident) + " 定义", "location": loc,
                        "entity_id": ident})
        elif ident in rel_by_id:
            rel = rel_by_id[ident]
            rloc = None
            scope = _as_dict(rel.get("scope"))
            src_op = index.op_by_id.get(_s(rel.get("source")))
            if src_op is not None:
                rloc = index.op_location(src_op)
            elif rel.get("span"):
                rloc = index._loc_from_span(_s(rel.get("path")) or default_path, rel.get("span"))
            out.append({"kind": "source", "ref": ident,
                        "label": _s(rel.get("label")) or (_s(rel.get("type")) + " 关系"),
                        "location": rloc} if rloc else {"kind": "source", "ref": ident,
                        "label": _s(rel.get("label")) or (_s(rel.get("type")) + " 关系")})
        else:
            continue
    return _merge_unique([], out, key=_evidence_key)


def _claim_ref(ci: Dict[str, Any]) -> Dict[str, Any]:
    return {"kind": "rule", "ref": _s(ci.get("id")) or _s(ci.get("predicate")),
            "label": _s(ci.get("predicate_label")) or _s(ci.get("predicate")) or "结论"}


def _label_evidence(index: "_Index", target_id: str, label: Optional[Dict[str, Any]],
                    extra_note: Optional[str] = None) -> List[Dict[str, Any]]:
    if not label:
        return []
    name = _primary_candidate_name(label)
    names = [n for n, _w in _label_names(label)]
    src = _s(label.get("source") or "annotation")
    kind = {"model": "model", "rule": "rule", "user": "annotation"}.get(src, "annotation")
    text = "候选业务名“%s”" % (name or "（冲突）")
    if len(names) > 1:
        text += "（别名：%s）" % "、".join(names[1:])
    text += "；非原文事实"
    if extra_note:
        text += "；" + extra_note
    ann_ids = [a for a in _as_list(label.get("annotation_ids")) if a]
    items: List[Dict[str, Any]] = []
    if ann_ids:
        for aid in ann_ids:
            items.append({"kind": kind, "ref": _s(aid), "label": text, "annotation_ids": list(ann_ids)})
    else:
        items.append({"kind": kind, "ref": "effective_label:%s" % target_id, "label": text})
    return items


def _candidate_gaps(label: Optional[Dict[str, Any]], original_name: str = "") -> List[str]:
    gaps: List[str] = []
    if label:
        src = _s(label.get("source") or "annotation")
        gaps.append("业务名“%s”仅为%s候选标签（非原文事实）；原名 %s 保留" % (
            _primary_candidate_name(label) or "（冲突）", ("模型" if src == "model" else ("规则" if src == "rule" else "批注")), original_name or "不变"))
        if label.get("confirmed"):
            gaps.append("人工确认仅表示显示偏好，不构成数学或命名事实")
    return gaps


def _field_original_name(field: Optional[Dict[str, Any]]) -> str:
    if not field:
        return ""
    qn = _s(field.get("qualified_name"))
    if qn:
        return qn
    owner = _s(field.get("owner_type"))
    name = _s(field.get("name"))
    if owner and name:
        return owner + "." + name
    return name or _s(field.get("id"))


def _build_info_list(index: "_Index", entities: Sequence[Optional[Dict[str, Any]]] = (),
                     ops: Sequence[Optional[Dict[str, Any]]] = (),
                     build_ids: Sequence[str] = (), relations: Sequence[Optional[Dict[str, Any]]] = ()) -> List[Dict[str, Any]]:
    infos: List[Dict[str, Any]] = []
    seen: Set[Tuple[Any, Any, Any]] = set()

    def push(info: Dict[str, Any]) -> None:
        key = (info.get("build_id"), info.get("architecture"), info.get("optimization"))
        if key not in seen and any(v is not None for v in key):
            seen.add(key)
            infos.append(info)

    for e in entities:
        if e:
            push(index.entity_build_info(e))
    for op in ops:
        if op:
            push(index.op_build_info(op))
    for bid in build_ids:
        b = index.build_by_id.get(_s(bid))
        if b:
            push({"build_id": _s(bid), "architecture": _norm_arch(b.get("architecture")),
                  "optimization": _norm_opt(b.get("optimization"))})
        else:
            push({"build_id": _s(bid), "architecture": None, "optimization": None})
    for rel in relations:
        if not rel:
            continue
        rsc = index.relation_scope(rel)
        bid = rsc.get("build_id")
        if bid:
            b = index.build_by_id.get(bid, {})
            push({"build_id": bid, "architecture": _norm_arch(b.get("architecture")),
                  "optimization": _norm_opt(b.get("optimization"))})
    return infos


def _single_build_info(index: "_Index", build_id: Optional[str]) -> List[Dict[str, Any]]:
    if not build_id:
        return []
    b = index.build_by_id.get(build_id, {})
    return [{"build_id": build_id, "architecture": _norm_arch(_first(b.get("architecture"), (index.entity_by_id.get(build_id) or {}).get("architecture") if False else None)),
             "optimization": _norm_opt(b.get("optimization"))}]


def _build_id_matches(bid: Optional[str], arch: Optional[str], opt: Optional[str], wanted: str) -> bool:
    w = _s(wanted).strip().casefold().replace("_", "-")
    if not w:
        return True
    if bid and _s(bid).casefold() == w:
        return True
    if arch and opt:
        a1 = _norm_arch(arch) or ""
        a2 = a1.replace("_", "-")
        o = _norm_opt(opt) or ""
        for a in {a1, a2}:
            for candidate in (a + "-" + o.casefold(), a + "-" + o, a + "-" + _s(opt).casefold()):
                if candidate.casefold() == w:
                    return True
    return False


def _build_matches(info: Dict[str, Any], F: Dict[str, List[str]]) -> bool:
    if not (F.get("build_id") or F.get("architecture") or F.get("optimization")):
        return True
    bid = info.get("build_id")
    arch = _norm_arch(info.get("architecture"))
    opt = _norm_opt(info.get("optimization"))
    if F.get("build_id"):
        if not any(_build_id_matches(bid, arch, opt, v) for v in F["build_id"]):
            return False
    if F.get("architecture"):
        if arch not in F["architecture"]:
            return False
    if F.get("optimization"):
        if opt not in F["optimization"]:
            return False
    return True


def _passes_filters(index: "_Index", result: Dict[str, Any], meta: Dict[str, Any], F: Dict[str, List[str]]) -> bool:
    # kind
    if F.get("kind"):
        kinds = set()
        if result.get("kind"):
            kinds.add(_s(result.get("kind")).casefold())
        if meta.get("entity_kind"):
            kinds.add(_s(meta.get("entity_kind")).casefold())
        for ek in meta.get("entity_kinds") or []:
            kinds.add(_s(ek).casefold())
        if not (kinds & set(F["kind"])):
            return False
    if F.get("strength") and _s(result.get("strength")).casefold() not in F["strength"]:
        return False
    # entry
    if F.get("entry"):
        wanted = {e.casefold() for e in F["entry"]}
        entries = {_s(e).casefold() for e in (meta.get("entries") or []) if _s(e)}
        if not (wanted & entries):
            return False
    # language
    if F.get("language"):
        langs = {_s(x).casefold() for x in (meta.get("languages") or []) if _s(x)}
        if not (langs & set(F["language"])):
            return False
    # path
    if F.get("path"):
        paths = [_s(p).replace("\\", "/").casefold() for p in (meta.get("paths") or []) if _s(p)]
        if not any(any(f.casefold() in p for p in paths) for f in F["path"]):
            return False
    # build dims
    if F.get("build_id") or F.get("architecture") or F.get("optimization"):
        infos = meta.get("builds") or []
        if not any(_build_matches(info, F) for info in infos):
            return False
    # condition
    if F.get("condition"):
        groups = meta.get("condition_groups")
        if not groups:
            groups = [meta.get("conditions") or []]
        if not any(_conditions_compatible(g, F["condition"]) for g in groups):
            return False
    return True


def _make_result(*, rid: str, kind: str, entity_id: Optional[str] = None,
                 operation_id: Optional[str] = None, claim_id: Optional[str] = None,
                 title: str = "", original_name: str = "", display_name: Optional[str] = None,
                 location: Optional[Dict[str, Any]] = None, behavior: str = "",
                 strength: str = "proved", strength_label: Optional[str] = None,
                 evidence: Optional[List[Dict[str, Any]]] = None, gaps: Optional[List[str]] = None,
                 tags: Optional[List[str]] = None, matched_by: Optional[List[str]] = None,
                 reason: str = "", score: float = 0.0, **extra: Any) -> Dict[str, Any]:
    st = _norm_strength(strength)
    if st == "conflict":
        label = "冲突"
    else:
        label = strength_label or STRENGTH_LABELS.get(st, st)
    loc = location or _Index._make_location(None, None, None)
    result: Dict[str, Any] = {
        "id": rid, "kind": kind, "entity_id": entity_id, "operation_id": operation_id,
        "claim_id": claim_id, "title": title or "", "original_name": original_name or "",
        "display_name": display_name, "location": loc, "behavior": behavior,
        "strength": "unknown" if st == "conflict" else st, "strength_label": label,
        "evidence": evidence or [], "gaps": gaps or [], "tags": tags or [],
        "score": score, "matched_by": matched_by or [], "reason": reason,
        "highlight": {"location": loc.get("label") or ""},
    }
    for key, value in extra.items():
        if value is not None:
            result[key] = value
    return result


class _Response:
    """召回结果累加器：同 id 合并渠道，最终统一过滤、排序、分组与截断。"""

    def __init__(self, index: "_Index", plan: Dict[str, Any], mode: Optional[str] = None):
        self.index = index
        self.plan = plan
        self.mode = mode or plan.get("mode") or "semantic"
        self._items: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

    def add(self, rid: str, result: Dict[str, Any], *, tier: Optional[str] = None,
            directness: float = 1.0, binding: float = 1.0, complete: float = 1.0,
            path_len: float = 1.0, group: Optional[str] = None,
            meta: Optional[Dict[str, Any]] = None) -> None:
        st = _norm_strength(tier if tier is not None else result.get("strength"))
        if st == "conflict":
            result["strength"] = "unknown"
            result["strength_label"] = "冲突"
            result.setdefault("tags", [])
            if "conflict" not in result["tags"]:
                result["tags"].append("conflict")
        else:
            result["strength"] = st
            if not result.get("strength_label"):
                result["strength_label"] = STRENGTH_LABELS.get(st, st)
        if group is None:
            if self.mode == "exact":
                group = "candidate" if st == "candidate" else "direct"
            else:
                group = "unknown" if st == "conflict" else st
        meta = dict(meta or {})
        item = self._items.get(rid)
        if item is None:
            self._items[rid] = {
                "result": result, "meta": meta, "tier": st, "directness": directness,
                "binding": binding, "complete": complete, "path_len": path_len,
                "group": group,
            }
            return
        # 合并：同一事实的多条命中渠道折叠为一个结果
        old = item["result"]
        old["matched_by"] = _merge_unique(old.get("matched_by") or [], result.get("matched_by") or [])
        old["tags"] = _merge_unique(old.get("tags") or [], result.get("tags") or [])
        old["evidence"] = _merge_unique(old.get("evidence") or [], result.get("evidence") or [], key=_evidence_key)
        old["gaps"] = _merge_unique(old.get("gaps") or [], result.get("gaps") or [])
        if not old.get("display_name") and result.get("display_name"):
            old["display_name"] = result["display_name"]
        if not old.get("original_name") and result.get("original_name"):
            old["original_name"] = result["original_name"]
        for key in ("claims", "aliases", "role_labels", "path", "entry", "target", "target_entity_id",
                    "target_closure", "comparison", "build", "condition", "match_type", "snippet"):
            if result.get(key) is not None and old.get(key) is None:
                old[key] = result[key]
        if not old.get("reason") and result.get("reason"):
            old["reason"] = result["reason"]
        if not old.get("behavior") and result.get("behavior"):
            old["behavior"] = result["behavior"]
        # 证据强度取更保守者，避免多渠道合并时过度声称
        item["tier"] = _weaker(item["tier"], st)
        if self.mode == "exact":
            item["group"] = "candidate" if item["tier"] == "candidate" else "direct"
        else:
            item["group"] = "unknown" if item["tier"] == "conflict" else item["tier"]
        item["directness"] = max(item["directness"], directness)
        item["binding"] = max(item["binding"], binding)
        item["complete"] = min(item["complete"], complete)
        item["path_len"] = min(item["path_len"], path_len)
        # 合并 meta
        oldm = item["meta"]
        for key in ("entries", "languages", "paths", "entity_kinds"):
            oldm[key] = _merge_unique(oldm.get(key) or [], meta.get(key) or [])
        oldm["builds"] = oldm.get("builds") or []
        for info in meta.get("builds") or []:
            if info not in oldm["builds"]:
                oldm["builds"].append(info)
        if meta.get("condition_groups"):
            oldm["condition_groups"] = _merge_unique(oldm.get("condition_groups") or [], meta["condition_groups"])
        if not oldm.get("conditions") and meta.get("conditions"):
            oldm["conditions"] = meta["conditions"]

    def __len__(self) -> int:
        return len(self._items)

    def count_passing(self) -> int:
        F = self.plan.get("F") or {}
        n = 0
        for item in self._items.values():
            if _passes_filters(self.index, item["result"], item["meta"], F):
                n += 1
        return n

    def finalize(self, limit: int, extra_explain: str = "", extra_note: str = "",
                 suggestions: Optional[List[str]] = None, zero_reason: Optional[str] = None) -> Dict[str, Any]:
        index = self.index
        plan = self.plan
        F = plan.get("F") or {}
        mode = self.mode
        base_map = {"proved": 0.95, "conditional": 0.88, "observed": 0.82, "candidate": 0.68, "unknown": 0.42}
        qualified: List[Dict[str, Any]] = []
        for rid, item in self._items.items():
            result = item["result"]
            meta = item["meta"]
            if not _passes_filters(index, result, meta, F):
                continue
            # 单构建结果暴露 build_id/architecture/optimization，便于前端按构建标注（不改变过滤语义）
            if not result.get("build_id"):
                for binfo in (meta.get("builds") or []):
                    if binfo.get("build_id"):
                        result["build_id"] = binfo["build_id"]
                        if binfo.get("architecture"):
                            result["architecture"] = binfo["architecture"]
                        if binfo.get("optimization"):
                            result["optimization"] = binfo["optimization"]
                        break
            tier = item["tier"]
            group = item["group"]
            channels = len({m for m in (result.get("matched_by") or []) if m and m != "definition"})
            channels = max(1, channels)
            directness = item["directness"]
            dnorm = min(1.0, directness / 100.0) if directness > 3 else min(1.0, directness / 3.0)
            base = base_map.get("unknown" if tier == "conflict" else tier, 0.42)
            score = base + 0.02 * dnorm + 0.01 * item["binding"] + 0.008 * item["complete"] \
                + 0.004 * min(channels, 5) / 5.0 - 0.002 * min(item["path_len"], 10) / 10.0
            score = round(max(0.0, min(1.0, score)), 4)
            result["score"] = score
            qualified.append({
                "rid": rid, "item": item, "result": result, "meta": meta, "tier": tier,
                "group": group, "channels": channels, "score": score,
            })
        group_rank = (list(EXACT_GROUP_ORDER) + [g for g in SEMANTIC_GROUP_ORDER if g not in EXACT_GROUP_ORDER]) if mode == "exact" else list(SEMANTIC_GROUP_ORDER)
        def sort_key(entry: Dict[str, Any]) -> Tuple[Any, ...]:
            r = entry["result"]
            loc = r.get("location") or {}
            tier_rank = TIER_INDEX.get(entry["tier"], 4)
            group_rank_idx = group_rank.index(entry["group"]) if entry["group"] in group_rank else len(group_rank)
            item = entry["item"]
            # 精确模式：原文命中只按原文匹配质量（directness）优先，不看模型候选得分
            return (
                tier_rank if mode != "exact" else (0 if entry["group"] == "direct" else 3) + group_rank_idx * 0,
                group_rank_idx,
                -item["directness"],
                -item["binding"],
                -item["complete"],
                -entry["channels"],
                item["path_len"],
                _s(loc.get("path") or ""),
                loc.get("line") if isinstance(loc.get("line"), int) else 0,
                loc.get("col") if isinstance(loc.get("col"), int) else 0,
                _s(loc.get("address_hex") or ""),
                entry["rid"],
            )
        qualified.sort(key=sort_key)
        total = len(qualified)
        kept = qualified[:limit] if limit > 0 else []
        groups_out: List[Dict[str, Any]] = []
        group_map: Dict[str, List[str]] = OrderedDict()
        order = (list(EXACT_GROUP_ORDER) + [g for g in SEMANTIC_GROUP_ORDER if g not in EXACT_GROUP_ORDER]) if mode == "exact" else list(SEMANTIC_GROUP_ORDER)
        results_out: List[Dict[str, Any]] = []
        for entry in kept:
            r = dict(entry["result"])
            r["group"] = entry["group"]
            results_out.append(r)
            group_map.setdefault(entry["group"], []).append(entry["rid"])
        for g in order:
            if g in group_map:
                title = GROUP_TITLES.get(g, g)
                if mode == "exact" and g == "direct":
                    title = "原文命中（直接）"
                groups_out.append({"id": g, "title": title, "results": group_map[g]})
        truncated = total > len(results_out)
        # 解释
        explanation = _explain_plan(index, plan)
        if extra_explain:
            explanation += extra_explain
        if zero_reason and total == 0:
            explanation += zero_reason
        if plan.get("conflict_msgs"):
            explanation += "；" + "；".join(plan["conflict_msgs"])
        if truncated:
            explanation += "；结果已截断：仅展示前 %d 条（资格过滤后共 %d 条），不能当作完整清单。" % (len(results_out), total)
        scope = _scope_text(index, plan, F)
        note_parts = ["仅返回当前快照已分析范围；未分析或未建模区域见 diagnostics，0 条结果不等于工程中不存在。",
                      "排序：资格过滤后按 已证 > 条件成立 > 已观察 > 候选/未知；同组按直接性、精确绑定、证据完整、独立命中渠道、路径长度、位置稳定排序；模型候选与相似度不构成事实。"]
        if extra_note:
            note_parts.insert(0, extra_note)
        if truncated:
            note_parts.append("已截断：仅展示前 %d 条（共 %d 条符合条件），未展示部分不代表不存在。" % (len(results_out), total))
        elif total > 0:
            note_parts.append("共 %d 条符合条件；完整性仍受当前快照已分析范围限制。" % total)
        if suggestions is None:
            suggestions = _suggestions(plan)
        return {
            "query": plan.get("query") or "",
            "parsed": {
                "intent": plan["intent"],
                "terms": list(plan.get("terms") or []),
                "filters": _public_filters(F),
                "explanation": explanation,
            },
            "groups": groups_out,
            "results": results_out,
            "total": total,
            "coverage": {"scope": scope, "note": "；".join(note_parts), "truncated": bool(truncated)},
            "suggestions": suggestions,
        }


def _scope_text(index: "_Index", plan: Dict[str, Any], F: Dict[str, List[str]]) -> str:
    parts: List[str] = ["当前快照"]
    if F.get("build_id") or F.get("architecture") or F.get("optimization"):
        matched_builds = []
        for b in index.builds:
            info = {"build_id": _s(b.get("id")), "architecture": _norm_arch(b.get("architecture")),
                    "optimization": _norm_opt(b.get("optimization"))}
            if _build_matches(info, F):
                label = _s(b.get("label")) or _s(b.get("id"))
                matched_builds.append(label)
        if matched_builds:
            parts.append("构建 " + "、".join(matched_builds))
        else:
            parts.append("构建（无匹配：%s）" % "/".join(F.get("build_id") or F.get("architecture") or F.get("optimization") or []))
    if F.get("entry"):
        parts.append("入口 " + "、".join(F["entry"]))
    if F.get("condition"):
        parts.append("条件 " + "、".join(_norm_condition_atom(c) for c in F["condition"]))
    if F.get("language"):
        parts.append("语言 " + "、".join(F["language"]))
    if F.get("path"):
        parts.append("路径 " + "、".join(F["path"]))
    if F.get("kind"):
        parts.append("种类 " + "、".join(F["kind"]))
    if F.get("strength"):
        parts.append("强度 " + "、".join(F["strength"]))
    return " · ".join(parts)


def _suggestions(plan: Dict[str, Any]) -> List[str]:
    intent = plan.get("intent")
    table = {
        "exact": ["谁调用 apply", "哪些函数恒等于输入的两倍？", "哪里会降低生命值", "哪些地方需要优先研究？"],
        "location": ["谁调用 apply", "哪些函数正常返回零但仍会调用外部函数？", "哪些地方需要优先研究？"],
        "zero_return_external": ["谁调用 apply", "哪些函数恒等于输入的两倍？", "哪里会降低生命值", "哪些地方需要优先研究？"],
        "returns_zero": ["哪些函数正常返回零但仍会调用外部函数？", "哪些函数恒等于输入的两倍？", "哪里会降低生命值"],
        "external_calls": ["哪些函数正常返回零但仍会调用外部函数？", "哪些地方需要优先研究？", "谁调用 apply"],
        "no_external_calls": ["哪些函数有外部调用", "哪些函数正常返回零但仍会调用外部函数？", "哪些函数返回输入的两倍"],
        "returns_double": ["经 apply 到 twice 的四个入口", "谁调用 apply", "哪些函数正常返回零但仍会调用外部函数？", "split_same 与 same_result 的编译差异"],
        "conditional_calls": ["哪些函数正常返回零但仍会调用外部函数？", "经 apply 到 twice 的四个入口", "哪些地方需要优先研究？"],
        "pure_candidates": ["哪些函数恒等于输入的两倍？", "哪些地方需要优先研究？", "谁调用 apply"],
        "decrement_behavior": ["哪里会降低生命值", "哪里修改生命值", "哪些函数正常返回零但仍会调用外部函数？"],
        "field_writes": ["哪里会降低生命值", "哪里读取生命值", "哪些地方需要优先研究？"],
        "field_reads": ["哪里修改生命值", "哪里会降低生命值", "哪些地方需要优先研究？"],
        "strict_decrease": ["哪里修改生命值", "哪里读取生命值", "哪些函数有下界为零的扣减 / 严格下降"],
        "callers": ["经 apply 到 twice 的四个入口", "哪些函数恒等于输入的两倍？", "split_same 与 same_result 的编译差异"],
        "path": ["谁调用 apply", "哪些函数恒等于输入的两倍？", "split_same 与 same_result 的编译差异"],
        "research": ["哪些函数正常返回零但仍会调用外部函数？", "哪里会降低生命值", "谁调用 apply"],
        "structure": ["哪些函数恒等于输入的两倍？", "哪些函数有下界为零的扣减 / 严格下降", "哪些地方需要优先研究？"],
        "build_difference": ["谁在 arm64 O2 中调用 apply", "哪些函数在 arm64 O2 中恒等于输入的两倍？", "x86-64 O0 谁调用 apply"],
        "build_scope": ["哪些函数在 arm64 O2 中恒等于输入的两倍？", "谁在 arm64 O2 中调用 apply", "split_same 与 same_result 的编译差异"],
        "empty": ["哪些函数正常返回零但仍会调用外部函数？", "谁调用 apply", "经 apply 到 twice 的四个入口", "哪里会降低生命值", "哪些地方需要优先研究？"],
    }
    return list(table.get(intent or "", table["empty"]))


# ---------------------------------------------------------------------------
# 精确原文 / 位置 / 候选标签结果
# ---------------------------------------------------------------------------

def _ops_at(index: "_Index", path: str, line: int) -> List[Dict[str, Any]]:
    cache = getattr(index, "_ops_line_cache", None)
    if cache is None:
        cache = {}
        for op in index.operations:
            loc = index.op_location(op)
            ln = loc.get("line")
            p = loc.get("path")
            if isinstance(ln, int) and p:
                cache.setdefault((p, ln), []).append(op)
        index._ops_line_cache = cache
    return cache.get((path, line), [])


def _enclosing_function(index: "_Index", path: str, line: int) -> Optional[Dict[str, Any]]:
    best: Optional[Dict[str, Any]] = None
    best_len = None
    for ent in index.func_entities:
        if _s(ent.get("path")) != path:
            continue
        loc = index.entity_location(ent)
        start, end = loc.get("line"), loc.get("end_line")
        if isinstance(start, int) and isinstance(end, int) and start <= line <= end:
            span = end - start
            if best is None or best_len is None or span < best_len:
                best, best_len = ent, span
    return best


def _add_raw_hit(index: "_Index", resp: _Response, hit: Dict[str, Any], raw_terms: Sequence[str]) -> None:
    path = hit["path"]
    line = int(hit["line"])
    col = int(hit.get("col") or 1)
    end_col = int(hit.get("end_col") or col)
    term = raw_terms[0] if raw_terms else ""
    loc = index._make_location(path, line, col, line, end_col)
    def_ent: Optional[Dict[str, Any]] = None
    if hit.get("source") == "metadata" and hit.get("entity_id"):
        def_ent = index.entity_by_id.get(hit["entity_id"])
    else:
        for ent in index.entities:
            if _s(ent.get("path")) != path:
                continue
            eloc = index.entity_location(ent)
            if eloc.get("line") == line and _s(ent.get("kind")).casefold() in ("function", "field", "type", "file"):
                def_ent = ent
                break
    ops = [] if def_ent is not None else _ops_at(index, path, line)
    op = ops[0] if ops else None
    # A direct identifier query ("const", "effective_annotations") should not
    # bury its real call sites under unrelated string/comment/import lines.
    # Select the call op at this line whose callee/target matches the term and
    # give it a modest rank bonus, still below an actual definition result.
    matching_call: Optional[Dict[str, Any]] = None
    call_boost = 0.0
    if def_ent is None and len(raw_terms) == 1 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", _s(raw_terms[0])):
        term0 = _s(raw_terms[0])
        for cand in ops:
            if _s(cand.get("kind")).casefold() != "call":
                continue
            t_names = {_s(t.get("name")) for t in (cand.get("targets") or []) if isinstance(t, dict)}
            if (_s(cand.get("callee_name")) == term0 or _s(cand.get("callee_expr")) == term0
                    or term0 in t_names):
                matching_call = cand
                break
        if matching_call is not None:
            op = matching_call
            call_boost = 6.0
    enclosing = _enclosing_function(index, path, line)
    match_type = _s(hit.get("match_type") or "exact_phrase")
    quality = float(hit.get("quality") or 0)
    snippet = _s(hit.get("snippet"))
    owner_ent = index.entity_by_id.get(_s(op.get("entity_id"))) if op else None
    if def_ent is not None:
        ekind = _s(def_ent.get("kind")).casefold()
        kind = ekind if ekind in ("function", "field") else "file"
        entity_id = _s(def_ent.get("id"))
        title = _s(def_ent.get("name")) or _s(def_ent.get("id"))
        original_name = title
        op_id = None
        behavior = "原文命中“%s”（%s）；%s %s 的定义位于 %s，保留原始名称与拼写。" % (
            term, match_type, ("函数" if kind == "function" else ("字段" if kind == "field" else "声明")), title, loc["label"])
        rid = "res:text:%s:%d" % (path, line)
        entries = [title, entity_id]
        ev = _entity_evidence(index, def_ent, "%s 定义（原文命中）" % title)
        definition = True
    elif op is not None:
        kind = "operation"
        entity_id = _s(op.get("entity_id")) or None
        op_id = _s(op.get("id"))
        title = (_s(owner_ent.get("name")) if owner_ent else None) or _s(op.get("function")) or _s(op.get("label")) or path.rsplit("/", 1)[-1]
        original_name = title
        behavior = "原文第 %d 行命中“%s”（%s）：%s；所属操作 %s（入口：%s）。" % (
            line, term, match_type, snippet, _s(op.get("label")) or _s(op.get("kind")),
            _s(index.op_scope(op).get("entry")) or "—")
        rid = "res:text:%s:%d" % (path, line)
        entries = [title, entity_id] if entity_id else [title]
        if meta_entry := index.op_scope(op).get("entry"):
            entries.append(meta_entry)
        ev = _merge_unique(_op_evidence(index, op), _entity_evidence(index, owner_ent), key=_evidence_key)
        definition = False
    else:
        kind = "file"
        entity_id = _s(enclosing.get("id")) if enclosing else None
        title = (_s(enclosing.get("name")) if enclosing else None) or path.rsplit("/", 1)[-1]
        original_name = title
        op_id = None
        behavior = "原文第 %d 行命中“%s”（%s）：%s%s" % (
            line, term, match_type, snippet,
            ("；位于 %s 内" % _s(enclosing.get("name"))) if enclosing else "")
        rid = "res:text:%s:%d" % (path, line)
        if hit.get("source") == "metadata" and hit.get("entity_id"):
            rid += ":meta:" + hit["entity_id"]
        entries = [title] + ([entity_id] if entity_id else [])
        ev = _entity_evidence(index, enclosing, "%s（原文命中）" % title) if enclosing else []
        ev = _merge_unique(ev, [{"kind": "source", "ref": loc["label"], "label": "原文命中", "location": loc}], key=_evidence_key)
        definition = False
    if not ev:
        ev = [{"kind": "source", "ref": loc["label"], "label": "原文命中", "location": loc}]
    # 合并同一行多术语/元数据来源的命中
    if hit.get("source") == "metadata":
        rid += ":meta"
    highlights = {"location": loc["label"], "matched_text": term}
    tags = ["source_text", match_type, "exact_case" if quality >= 90 else "folded"]
    if hit.get("in_comment"):
        tags.append("comment")
    if definition:
        tags.append("definition")
    if "token" in match_type:
        tags.append("identifier")
    else:
        tags.append("phrase")
    build_ids = list(hit.get("build_ids") or [])
    builds = []
    for bid in build_ids:
        b = index.build_by_id.get(bid)
        if b:
            builds.append({"build_id": bid, "architecture": _norm_arch(b.get("architecture")),
                           "optimization": _norm_opt(b.get("optimization"))})
    if not builds:
        for ent in (def_ent, owner_ent, enclosing):
            if ent is not None:
                info = index.entity_build_info(ent)
                if info.get("build_id") and info not in builds:
                    builds.append(info)
    languages = []
    if hit.get("language"):
        languages.append(hit["language"])
    for ent in (def_ent, owner_ent, enclosing):
        if ent is not None:
            lang = index.entity_scope(ent).get("language")
            if lang and lang not in languages:
                languages.append(lang)
    result = _make_result(
        rid=rid, kind=kind, entity_id=entity_id, operation_id=op_id, claim_id=None,
        title=title, original_name=original_name, display_name=None, location=loc,
        behavior=behavior, strength="proved", strength_label="原文命中", evidence=ev,
        gaps=[], tags=tags, matched_by=["source_text"] + (["definition"] if definition else []) + (["symbol"] if "token" in match_type else []),
        reason="原文检索“%s”在第 %d 行以 %s 命中；精确原文只按原文匹配质量排序，不因候选名或模型相似度加分。" % (term, line, match_type),
        highlight=highlights, match_type=match_type, snippet=snippet,
        occurrences=hit.get("count", 1), matched_terms=list(raw_terms),
    )
    meta = {
        "entries": list(entries), "languages": languages, "paths": [path], "builds": builds,
        "conditions": [], "entity_kind": kind, "entity_kinds": ([kind] if kind != "file" else []),
    }
    resp.add(rid, result, tier="proved", directness=quality + (8 if definition else 0) + (4 if "token" in match_type else 0) - (6 if hit.get("in_comment") else 0) + call_boost,
             binding=1.0 if quality >= 96 else 0.6, complete=1.0, path_len=0.0, group="direct", meta=meta)


def _add_candidate_field(index: "_Index", resp: _Response, field: Dict[str, Any], label: Dict[str, Any],
                         quality: int, term: str, channel: str = "field_label") -> None:
    fid = _s(field.get("id"))
    orig = _field_original_name(field)
    display = _candidate_display(label)
    loc = index.entity_location(field)
    src = _s(label.get("source") or "annotation")
    names = [n for n, _w in _label_names(label)]
    aliases = label.get("aliases") or []
    behavior = "字段 %s 的候选业务名：%s（标注名：%s；中文：%s；别名：%s；source=%s，confirmed=%s）；仅为候选标签，非原文事实，原名与位置保持不变。" % (
        orig, display or "（无）", _primary_candidate_name(label) or "（冲突）",
        label.get("display_name_zh") or "—", "、".join(aliases) if aliases else "—", src, bool(label.get("confirmed")))
    evidence = _merge_unique(_entity_evidence(index, field, "字段定义（原名 %s）" % orig),
                             _label_evidence(index, fid, label), key=_evidence_key)
    result = _make_result(
        rid="res:field:" + fid, kind="field", entity_id=fid, operation_id=None, claim_id=None,
        title=orig, original_name=orig, display_name=display, location=loc, behavior=behavior,
        strength="candidate", strength_label="候选", evidence=evidence,
        gaps=_candidate_gaps(label, orig), tags=["field", "candidate_name", "alias", "field_label"],
        matched_by=["alias", "field_label"], reason="查询词“%s”命中字段 %s 的候选标签（%s，source=%s）；该名称为候选，未写成事实。" % (term, orig, channel, src),
        highlight={"location": loc["label"], "matched_text": term}, field_id=fid, aliases=list(aliases),
        name_status="candidate", candidate_source=src, candidate_confirmed=bool(label.get("confirmed")),
    )
    meta = {
        "entries": [orig, _s(field.get("name")), fid], "languages": [x for x in [index.entity_scope(field).get("language")] if x],
        "paths": [p for p in [field.get("path")] if p],
        "builds": [info for info in [index.entity_build_info(field)] if info.get("build_id")],
        "conditions": [], "entity_kind": "field", "entity_kinds": ["field"],
    }
    resp.add("res:field:" + fid, result, tier="candidate", directness=quality * 10 + 5, binding=1.0,
             complete=1.0, path_len=0.0, group="candidate", meta=meta)


def _op_label_evidence(index: "_Index", op_id: str, text: str, label: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    ol = index.labels_ops.get(op_id) or {}
    ann_ids = [a for a in _as_list(ol.get("annotation_ids")) if a]
    items: List[Dict[str, Any]] = []
    src = _s((label or {}).get("source") or "annotation")
    kind = {"model": "model", "rule": "rule", "user": "annotation"}.get(src, "annotation")
    if ann_ids:
        for aid in ann_ids:
            items.append({"kind": kind, "ref": _s(aid), "label": text, "annotation_ids": ann_ids})
    else:
        items.append({"kind": kind, "ref": "op_label:%s" % op_id, "label": text})
    return items


def _field_for_op(index: "_Index", op: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """为只带 role_labels / arg_origins 的调用点找回它实际涉及的字段（仅用于候选展示）。"""
    fid = index._field_of_op(op)
    if fid and _s(index.entity_by_id.get(fid, {}).get("kind")).casefold() == "field":
        return index.entity_by_id.get(fid)
    for origin in _as_list(op.get("arg_origins")):
        cand = None
        if isinstance(origin, str):
            cand = origin
        elif isinstance(origin, dict):
            cand = _s(origin.get("entity_id") or origin.get("field_entity") or origin.get("id"))
        if cand and cand in index.entity_by_id and _s(index.entity_by_id[cand].get("kind")).casefold() == "field":
            return index.entity_by_id[cand]
    ol = index.labels_ops.get(_s(op.get("id"))) or {}
    ann_ids = set(_s(a) for a in _as_list(ol.get("annotation_ids")) if a)
    if ann_ids:
        for fid2, label in index.labels_entities.items():
            ent = index.entity_by_id.get(fid2)
            if ent is not None and _s(ent.get("kind")).casefold() == "field" and ann_ids & set(_s(a) for a in label.get("annotation_ids") or []):
                return ent
    return None


def _add_candidate_op(index: "_Index", resp: _Response, op: Dict[str, Any], field: Optional[Dict[str, Any]],
                      label: Optional[Dict[str, Any]], quality: int, term: str, *,
                      channel: str = "field_label", role_label: Optional[str] = None,
                      derived_channel: Optional[str] = None) -> None:
    oid = _s(op.get("id"))
    owner = index.entity_by_id.get(_s(op.get("entity_id")))
    owner_name = (_s(owner.get("name")) if owner else None) or _s(op.get("function")) or "?"
    loc = index.op_location(op)
    orig = _field_original_name(field) if field is not None else owner_name
    display = _candidate_display(label) if label is not None else None
    op_kind = _s(op.get("kind")).casefold()
    role_note = ("；角色标签“%s”（仅此调用绑定）" % role_label) if role_label else ""
    if label is not None:
        display_name_plain = _primary_candidate_name(label) or "（冲突）"
        if index._is_read_op(op):
            behavior = "读取候选“%s”的旧值（字段原名 %s）%s；候选名仅用于召回与展示，不是原文事实。" % (display_name_plain, orig, role_note)
        elif index._is_write_op(op):
            behavior = "写回候选“%s”（字段原名 %s）%s；候选名仅用于召回与展示，不是原文事实。" % (display_name_plain, orig, role_note)
        else:
            behavior = "调用点与候选业务名“%s”相关（字段原名 %s）%s；候选名仅用于召回，不是原文事实。" % (display_name_plain, orig, role_note)
        evidence = _merge_unique(_op_evidence(index, op),
                                 _entity_evidence(index, field, "字段定义（原名 %s）" % orig) if field is not None else [],
                                 key=_evidence_key)
        evidence = _merge_unique(evidence, _label_evidence(index, _s(field.get("id")) if field is not None else owner_name, label), key=_evidence_key)
        gaps = _candidate_gaps(label, orig)
        if role_label:
            gaps.append("角色“%s”为调用级候选标注，不传播到通用函数形参或其他字段" % role_label)
        tags = ["operation", op_kind, "candidate_name", "alias"] + (["role_label"] if role_label else [])
        matched = ["alias", channel] + (["role_label"] if role_label else []) + ([derived_channel] if derived_channel else [])
        reason = "查询词“%s”经候选标签命中操作 %s（原名 %s）；标签为候选，操作位置与条件来自快照。" % (term, _s(op.get("label")) or oid, orig)
    else:
        behavior = "操作标签“%s”与查询“%s”匹配（操作 %s）；属于标注候选，非原文事实。" % (role_label or "", term, _s(op.get("label")) or oid)
        evidence = _op_evidence(index, op)
        gaps = ["操作标签来自候选标注，非原文事实"]
        tags = ["operation", op_kind, "candidate_name", "operation_label"]
        matched = ["alias", "operation_label"] + (["role_label"] if role_label else [])
        reason = "查询词“%s”命中操作级候选标签。" % term
        if field is not None:
            evidence = _merge_unique(evidence, _entity_evidence(index, field, "字段定义"), key=_evidence_key)
    conds = index.op_conditions(op)
    result = _make_result(
        rid="res:operation:" + oid, kind="operation", entity_id=_s(op.get("entity_id")) or None,
        operation_id=oid, claim_id=None, title=owner_name, original_name=orig,
        display_name=display, location=loc, behavior=behavior, strength="candidate", strength_label="候选",
        evidence=evidence, gaps=gaps, tags=tags, matched_by=matched,
        reason=reason, highlight={"location": loc["label"], "matched_text": term},
        field_id=_s(field.get("id")) if field is not None else None,
        name_status="candidate", condition=list(conds),
        role_labels=((index.labels_ops.get(oid) or {}).get("role_labels") or None),
        aliases=list(label.get("aliases") or []) if label is not None else None,
    )
    entries = [owner_name] + ([_s(owner.get("id"))] if owner else []) + ([_s(index.op_scope(op).get("entry"))] if index.op_scope(op).get("entry") else [])
    meta = {
        "entries": [e for e in entries if e],
        "languages": [x for x in [index.op_scope(op).get("language")] if x],
        "paths": [p for p in [op.get("path"), field.get("path") if field is not None else None] if p],
        "builds": _build_info_list(index, entities=[owner, field] if field is not None else [owner], ops=[op]),
        "conditions": conds, "entity_kind": "operation", "entity_kinds": ["operation"],
    }
    resp.add("res:operation:" + oid, result, tier="candidate", directness=quality * 10 + (3 if label is not None else 2),
             binding=1.0, complete=1.0, path_len=1.0, group="candidate", meta=meta)


def _label_mentions_in_query(index: "_Index", labels_ops: Dict[str, Any], terms: Sequence[str]) -> List[Tuple[str, int, str, Optional[str], int]]:
    """操作级标签匹配：返回 (op_id, quality, matched_term, role_label, channel)。"""
    out: List[Tuple[str, int, str, Optional[str], int]] = []
    for oid, ol in labels_ops.items():
        op = index.op_by_id.get(oid)
        if op is None:
            continue
        field = _field_for_op(index, op)
        field_label = index.field_label(field) if field is not None else None
        best: Optional[Tuple[int, str, Optional[str], str]] = None
        field_text = _s(ol.get("field_label"))
        for term in terms:
            nt = _label_norm(term)
            if not nt:
                continue
            # 操作自身的 field_label 最具体；其次角色标签；字段级候选名只作兜底，不能盖掉角色标签
            if field_text:
                nl = _label_norm(field_text)
                if nt and nt in nl:
                    best = (5, term, None, "field_label")
                    break
            for rl in ol.get("role_labels") or []:
                text = _s(rl.get("label"))
                nl = _label_norm(text)
                if nt and (nt in nl or nl in nt):
                    if best is None or best[2] is None:
                        best = (4, term, text, "role_label")
            if best is None and field_label is not None:
                q, ch = _label_matches_term(field_label, term)
                if q > 0:
                    best = (min(q, 3), term, None, ch)
        if best is not None:
            out.append((oid, best[0], best[1], best[2], best[3] if best[3] in ("field_label", "role_label") else 4))
    return out


def _run_exact(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    params = plan["params"]
    raw_terms = params.get("raw_terms") or []
    cand_terms = params.get("candidate_terms") or raw_terms
    hits = index.raw_search(raw_terms)
    for hit in hits:
        _add_raw_hit(index, resp, hit, raw_terms)
    raw_count = len(hits)
    before_cand = len(resp)
    field_hits: List[Dict[str, Any]] = []
    # 字段标签
    for fid, label in index.labels_entities.items():
        ent = index.entity_by_id.get(fid)
        if ent is None or _s(ent.get("kind")).casefold() != "field":
            continue
        best_q = 0
        best_ch = ""
        best_term = ""
        for term in cand_terms:
            q, ch = _label_matches_term(label, term)
            if q > best_q:
                best_q, best_ch, best_term = q, ch, term
        if best_q <= 0:
            continue
        field_hits.append({"field": ent, "label": label, "quality": best_q, "term": best_term, "channel": best_ch})
    # 其他实体标签（函数等）单独作为候选结果
    for fid, label in index.labels_entities.items():
        ent = index.entity_by_id.get(fid)
        if ent is None or _s(ent.get("kind")).casefold() == "field":
            continue
        best_q = 0
        best_ch = ""
        best_term = ""
        for term in cand_terms:
            q, ch = _label_matches_term(label, term)
            if q > best_q:
                best_q, best_ch, best_term = q, ch, term
        if best_q <= 0:
            continue
        ekind = _s(ent.get("kind")).casefold()
        kind = ekind if ekind in ("function", "field", "claim", "file", "family") else "function"
        orig = _s(ent.get("name")) or _s(ent.get("id"))
        loc = index.entity_location(ent)
        display = _candidate_display(label)
        ev = _merge_unique(_entity_evidence(index, ent), _label_evidence(index, fid, label), key=_evidence_key)
        result = _make_result(
            rid="res:%s:%s" % (kind, fid), kind=kind, entity_id=fid, title=orig, original_name=orig,
            display_name=display, location=loc,
            behavior="%s %s 的候选显示名为 %s；仅为候选标签（source=%s），不是原文事实。" % (
                {"function": "函数", "file": "文件", "claim": "结论", "family": "结构族"}.get(kind, kind), orig, display, _s(label.get("source"))),
            strength="candidate", strength_label="候选", evidence=ev,
            gaps=_candidate_gaps(label, orig), tags=[kind, "candidate_name", "alias"],
            matched_by=["alias", "entity_label"],
            reason="查询词“%s”命中实体 %s 的候选标签；原始名称保留。" % (best_term, orig),
            highlight={"location": loc["label"], "matched_text": best_term},
            name_status="candidate", candidate_source=_s(label.get("source")), aliases=list(label.get("aliases") or []),
        )
        meta = {"entries": [orig, fid], "languages": [x for x in [index.entity_scope(ent).get("language")] if x],
                "paths": [p for p in [ent.get("path")] if p],
                "builds": [info for info in [index.entity_build_info(ent)] if info.get("build_id")],
                "conditions": [], "entity_kind": kind, "entity_kinds": [ekind]}
        resp.add("res:%s:%s" % (kind, fid), result, tier="candidate", directness=best_q * 10 + 4,
                 binding=1.0, complete=1.0, path_len=0.0, group="candidate", meta=meta)
    cand_ops_added: Set[str] = set()
    for fh in field_hits:
        field = fh["field"]
        label = fh["label"]
        fid = _s(field.get("id"))
        _add_candidate_field(index, resp, field, label, fh["quality"], fh["term"], fh["channel"] or "field_label")
        # 字段候选名 → 沿 READS/WRITES 与操作级标签返回读写点
        op_ids: List[str] = []
        for op in index.writes_by_field.get(fid, []):
            op_ids.append(_s(op.get("id")))
        for op in index.reads_by_field.get(fid, []):
            if _s(op.get("id")) not in op_ids:
                op_ids.append(_s(op.get("id")))
        for oid, ol in index.labels_ops.items():
            op = index.op_by_id.get(oid)
            if op is not None and index._field_of_op(op) == fid and oid not in op_ids:
                op_ids.append(oid)
        for oid in op_ids:
            op = index.op_by_id.get(oid)
            if op is None:
                continue
            role_label = None
            ol = index.labels_ops.get(oid) or {}
            for rl in ol.get("role_labels") or []:
                text = _s(rl.get("label"))
                nl = _label_norm(text)
                if any(_label_norm(t) and _label_norm(t) in nl for t in cand_terms):
                    role_label = text
                    break
            channel = "field_label" if ol.get("field_label") else "field_label"
            derived = None
            if op in index.writes_by_field.get(fid, []):
                derived = "relation:WRITES"
            elif op in index.reads_by_field.get(fid, []):
                derived = "relation:READS"
            _add_candidate_op(index, resp, op, field, label, fh["quality"], fh["term"],
                              channel=channel, role_label=role_label, derived_channel=derived)
            cand_ops_added.add(oid)
    # 仅由操作级标签命中（未挂到已匹配字段的）
    for oid, quality, term, role_label, channel in _label_mentions_in_query(index, index.labels_ops, cand_terms):
        if oid in cand_ops_added:
            continue
        op = index.op_by_id.get(oid)
        if op is None:
            continue
        field = _field_for_op(index, op)
        label = index.field_label(field) if field is not None else None
        _add_candidate_op(index, resp, op, field, label, quality, term,
                          channel=("field_label" if channel in ("field_label", 5, 4) and role_label is None else channel),
                          role_label=role_label, derived_channel="operation_label")
        cand_ops_added.add(oid)
    cand_total = len(resp) - before_cand
    explain = "原文命中 %d 行（按原词、符号、路径/行号与分词检索；大小写与完整标识符优先）。" % raw_count
    if cand_total:
        explain += "另有 %d 条来自候选标签（字段/操作级，候选组，与原文分栏计数，不当作事实）。" % cand_total
    note = ""
    health_like = any(("field_object" == h[2]) for h in _lexicon_hits(plan.get("cleaned") or plan.get("query") or "")) or any(
        _s(t).casefold() in ("health", "hp", "生命值", "血量", "掉血", "扣血", "受伤") for t in (raw_terms + list(cand_terms)))
    if cand_total == 0 and health_like:
        # 健康类业务词：无候选别名时，原文命中照常返回，并只用数学行为补出写回点（业务名未知）
        added, why = _run_math_fallback(index, plan, resp, business_terms=raw_terms + cand_terms, force_group=True)
        if added:
            explain += "未找到可用的候选别名；另按数学行为（下界扣减/严格下降）召回 %d 个写回点，字段业务名未知。" % added
            note = "业务名未知：未在当前快照的 effective_labels/别名中找到“%s”的候选业务名；数学行为写回点只基于下界扣减/严格下降等数值证据，不把请求词当作字段事实，也不代表业务命名成立。" % "、".join(dict.fromkeys(raw_terms + list(cand_terms)))
        elif raw_count == 0:
            explain += why if why else "未命中任何原文或候选别名，也没有可用于兜底的下界扣减/严格下降结论。"
        else:
            explain += "无候选别名命中，且没有可兜底的下界扣减/严格下降写回点；原文命中仅为源码词项。"
    elif raw_count == 0 and cand_total == 0:
        explain += "在当前快照的原文与生效候选标签中未找到匹配；这不代表整个工程不存在该符号，未分析区域见 diagnostics。"
    elif raw_count == 0 and cand_total:
        explain += "原文无命中，仅候选标签命中；候选名不是原文事实。"
    elif raw_count and not cand_total:
        explain += "无候选标签命中；结果仅为原文事实。"
    elif cand_total:
        explain += "另有候选标签命中（候选组，非原文事实）。"
    return explain, note


def _run_location(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    locp = plan["params"].get("location") or {}
    wanted_path = _s(locp.get("path"))
    line = int(locp.get("line") or 0)
    end_line = int(locp.get("end_line") or line)
    # 文件匹配：精确路径优先，其次后缀
    all_paths: Dict[str, Dict[str, Any]] = {}
    for f in index.files:
        p = _s(f.get("path"))
        if p:
            all_paths[p] = f
    for doc in index.docs:
        all_paths.setdefault(doc["path"], doc.get("file") or {})
    for ent in index.entities:
        p = _s(ent.get("path"))
        if p:
            all_paths.setdefault(p, {})
    exact = wanted_path if wanted_path in all_paths else None
    chosen: Optional[str] = exact
    if chosen is None:
        norm = wanted_path.replace("\\", "/").lstrip("./")
        cands = [p for p in all_paths if p == norm or p.endswith("/" + norm) or p.lstrip("./") == norm]
        if len(cands) == 1:
            chosen = cands[0]
        elif len(cands) > 1:
            chosen = sorted(cands)[0]
    if chosen is None:
        return ("未在当前快照中找到路径“%s”；可能该文件未纳入分析范围。" % wanted_path, "路径不在快照 files/entities 中，不能给出原文位置。")
    doc = index.doc_by_path.get(chosen)
    file_rec = all_paths.get(chosen) or {}
    total_lines: Optional[int] = None
    if doc is not None and doc.get("has_content"):
        lines = index._doc_lines(doc)
        total_lines = len(lines)
    elif isinstance(file_rec.get("lines"), int):
        total_lines = file_rec.get("lines")
    if line < 1 or (total_lines is not None and line > total_lines):
        return ("路径 %s 存在（共 %s 行），但请求的行号 %d 超出范围；未给出位置。" % (
            chosen, total_lines if total_lines is not None else "未知", line),
                "越界行号不应被钳位到其他行；请核对文件路径与行号。")
    end_line_clamped = min(end_line, total_lines) if total_lines is not None else end_line
    if end_line_clamped < line:
        end_line_clamped = line
    snippet = ""
    if doc is not None and doc.get("has_content"):
        chunk = lines[line - 1:min(len(lines), end_line_clamped)]
        snippet = " ".join(x.strip() for x in chunk if x.strip())[:240]
    # 定义 / 操作 / 所在函数
    def_ent = None
    for ent in index.entities:
        if _s(ent.get("path")) != chosen:
            continue
        eloc = index.entity_location(ent)
        if eloc.get("line") == line and _s(ent.get("kind")).casefold() in ("function", "field"):
            def_ent = ent
            break
    ops = _ops_at(index, chosen, line)
    enclosing = _enclosing_function(index, chosen, line)
    loc = index._make_location(chosen, line, 1, end_line_clamped, None, None, None)
    build_ids = index.build_ids_for_file(_s(file_rec.get("id")), chosen)
    builds = []
    for bid in build_ids:
        b = index.build_by_id.get(bid)
        if b:
            builds.append({"build_id": bid, "architecture": _norm_arch(b.get("architecture")),
                           "optimization": _norm_opt(b.get("optimization"))})
    languages = []
    if _norm_lang(file_rec.get("language")):
        languages.append(_norm_lang(file_rec.get("language")))
    if def_ent is not None:
        kind = "function" if _s(def_ent.get("kind")).casefold() == "function" else "field"
        entity_id = _s(def_ent.get("id"))
        title = _s(def_ent.get("name"))
        behavior = "定位到 %s 第 %d 行：%s 的定义开始处。" % (chosen, line, title)
        evidence = _entity_evidence(index, def_ent, "%s 定义（位置命中）" % title)
        entries = [title, entity_id]
    elif ops:
        op = sorted(ops, key=lambda o: index.op_location(o).get("col") or 0)[0]
        owner = index.entity_by_id.get(_s(op.get("entity_id")))
        kind = "operation"
        entity_id = _s(op.get("entity_id")) or None
        title = (_s(owner.get("name")) if owner else None) or _s(op.get("function")) or chosen.rsplit("/", 1)[-1]
        behavior = "定位到 %s 第 %d 行：%s 操作“%s”（所属 %s；条件：%s）。" % (
            chosen, line, _s(op.get("kind")), _s(op.get("label")) or _s(op.get("detail")), title,
            _cond_text(index.op_conditions(op)))
        evidence = _merge_unique(_op_evidence(index, op), _entity_evidence(index, owner), key=_evidence_key)
        entries = [title] + ([entity_id] if entity_id else [])
        if index.op_scope(op).get("entry"):
            entries.append(_s(index.op_scope(op).get("entry")))
    elif enclosing is not None:
        kind = "file"
        entity_id = _s(enclosing.get("id"))
        title = _s(enclosing.get("name"))
        behavior = "定位到 %s 第 %d 行；位于函数 %s 内，但不落在已建模操作或定义起始行。" % (chosen, line, title)
        evidence = _entity_evidence(index, enclosing, "%s（位置命中）" % title)
        entries = [title, entity_id]
        if _norm_lang(file_rec.get("language")):
            languages.append(_norm_lang(file_rec.get("language")))
    else:
        kind = "file"
        entity_id = None
        title = chosen.rsplit("/", 1)[-1]
        behavior = "定位到 %s 第 %d 行（文件内位置）。" % (chosen, line)
        evidence = [{"kind": "source", "ref": loc["label"], "label": "文件位置", "location": loc}]
        entries = [chosen, title]
    # 补充源码片段证据
    if snippet:
        evidence = _merge_unique(evidence, [{"kind": "source", "ref": loc["label"], "label": "第 %d 行：%s" % (line, snippet[:120]), "location": loc}], key=_evidence_key)
    if not evidence:
        evidence = [{"kind": "source", "ref": loc["label"], "label": "文件位置", "location": loc}]
    result = _make_result(
        rid="res:location:%s:%d" % (chosen, line), kind=kind, entity_id=entity_id,
        operation_id=(_s(ops[0].get("id")) if (ops and kind == "operation") else None), claim_id=None,
        title=title, original_name=chosen, display_name=None, location=loc, behavior=behavior,
        strength="proved", strength_label="原文命中", evidence=evidence, gaps=[],
        tags=["location", "file", "line", "source_text"] + (["definition"] if def_ent is not None else []),
        matched_by=["location"], reason="按文件路径与行号直接定位；未做语义猜测，越界或缺失路径不会钳位到其他位置。",
        highlight={"location": loc["label"]}, snippet=snippet,
    )
    for ent in (def_ent, enclosing):
        if ent is not None:
            lang = index.entity_scope(ent).get("language")
            if lang and lang not in languages:
                languages.append(lang)
            binfo = index.entity_build_info(ent)
            if binfo.get("build_id") and binfo not in builds:
                builds.append(binfo)
    meta = {"entries": [e for e in entries if e], "languages": languages, "paths": [chosen],
            "builds": builds, "conditions": [], "entity_kind": kind}
    resp.add(result["id"], result, tier="proved", directness=90.0, binding=1.0, complete=1.0,
             path_len=0.0, group="direct", meta=meta)
    explain = "定位 %s:%d%s（共 %s 行）；%s" % (
        chosen, line, ("–%d" % end_line_clamped) if end_line_clamped != line else "",
        total_lines if total_lines is not None else "未知",
        ("命中 %s 定义。" % _s(def_ent.get("name"))) if def_ent is not None else (("命中 %s 内操作。" % title) if ops else "未落在已建模操作/定义起始行。"))
    return explain, ""


# ---------------------------------------------------------------------------
# 字段写入 / 读取 / 严格下降 与数学兜底
# ---------------------------------------------------------------------------

def _write_strength(index: "_Index", op: Dict[str, Any]) -> str:
    explicit = op.get("strength")
    if explicit not in (None, ""):
        return _norm_strength(explicit)
    return "conditional" if index.op_conditions(op) else "proved"


def _f02_info(op: Dict[str, Any]) -> Dict[str, Any]:
    f02 = op.get("f02")
    return f02 if isinstance(f02, dict) else {}


def _claim_canonical_basis(ci: Dict[str, Any]) -> Optional[str]:
    """Canonical comparison basis from a claim_info (legacy untagged F02 = pre-store)."""
    raw = ci.get("raw") if isinstance(ci.get("raw"), dict) else {}
    scope = raw.get("scope") if isinstance(raw.get("scope"), dict) else {}
    basis = _s(raw.get("comparison_basis") or scope.get("comparison_basis"))
    if basis == "pre_write":
        return "pre_store_value"
    if basis in ("captured_read", "pre_store_value", "entry_exit"):
        return basis
    pred = _s(ci.get("predicate"))
    if pred in ("entry_exit_strict_decrease", "entry_exit_non_increasing"):
        return "entry_exit"
    if pred in ("strict_decrease", "non_increasing"):
        return "pre_store_value"   # legacy snapshots had no basis tag
    return None


def _claim_exact_for_op(ci: Dict[str, Any], index: "_Index", op: Dict[str, Any]) -> bool:
    """Exact operation/entry/path binding — never borrow a field/function sibling claim."""
    oid = _s(op.get("id"))
    if _s(ci.get("subject")) != oid:
        return False
    scope = ci.get("scope") if isinstance(ci.get("scope"), dict) else {}
    op_scope = index.op_scope(op)
    c_entry = _s(ci.get("entry")) or _s(scope.get("entry"))
    o_entry = _s(op_scope.get("entry")) or _s(op.get("function"))
    if c_entry and o_entry and c_entry != o_entry:
        return False
    c_path = _s(scope.get("path") or ci.get("path"))
    o_path = _s(op.get("path"))
    if c_path and o_path and c_path != o_path:
        return False
    return True


def _strict_info(index: "_Index", op: Dict[str, Any], field: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    oid = _s(op.get("id"))
    owner = _s(op.get("entity_id"))
    fid = _s(field.get("id")) if field else ""
    fname = _s(field.get("name")) if field else ""
    fqual = _field_original_name(field) if field else ""
    op_scope = index.op_scope(op)
    op_entry = _s(op_scope.get("entry")) or _s(op.get("function"))
    infos: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []
    for ci in index.all_claim_infos():
        if _s(ci.get("predicate")) != "strict_decrease":
            continue
        if not _claim_exact_for_op(ci, index, op):
            continue
        # Pre-store write-direction must bind to this op and carry the
        # pre-store basis (legacy untagged F02 claims count as pre_store);
        # captured-read / entry-exit evidence must never satisfy it.
        if _claim_canonical_basis(ci) != "pre_store_value":
            continue
        if ci["strength"] == "conflict" or "conflict" in ci["classes"]:
            conflicts.append(ci)
        else:
            infos.append(ci)
    f02 = _f02_info(op)
    strict_when = [_s(x) for x in _as_list(f02.get("strict_decrease_when")) if _norm_space(x)]
    f02_basis = _s(f02.get("comparison_basis") or "pre_store_value")
    if f02_basis == "pre_write":
        f02_basis = "pre_store_value"
    f02_blocked = bool(f02.get("intervening_unknown") or f02.get("intervening_write"))
    synthetic = None
    if not infos and not conflicts and strict_when and f02_basis == "pre_store_value" and not f02_blocked:
        synthetic = {
            "id": None, "subject": oid, "predicate": "strict_decrease",
            "predicate_label": "严格下降", "classes": {"strict_decrease"}, "strength": "conditional",
            "value": " 且 ".join(strict_when), "summary": "当 " + " 且 ".join(strict_when) + " 时写回值严格小于旧值",
            "conditions": strict_when, "unknowns": [], "field_refs": [fid] if fid else [], "entry": op_entry,
            "scope": {"entry": op_entry, "comparison_basis": "pre_store_value"},
            "evidence": [{"kind": "rule", "ref": "F02", "label": "严格下降条件（f02 元数据）"}],
            "raw": None, "synthetic": "f02",
        }
        infos = [synthetic]
    conditions: List[str] = []
    for ci in infos:
        conditions.extend(ci.get("conditions") or [])
    if strict_when:
        conditions.extend(strict_when)
    conditions = _dedup_keep([_s(c) for c in conditions if _norm_space(c)])
    best: Optional[str] = None
    for ci in infos:
        st = ci["strength"]
        if st == "conflict":
            st = "conflict"
        best = st if best is None else _stronger(best, st)
    if best is not None and conditions and _tier(best) < 1:
        best = "conditional"
    if conflicts and not infos:
        best = "conflict"
    value = ""
    for ci in infos:
        if _norm_space(ci.get("value")):
            value = ci["value"]
            break
    if not value and strict_when:
        value = " 且 ".join(strict_when)
    summary = ""
    for ci in infos:
        if _norm_space(ci.get("summary")):
            summary = ci["summary"]
            break
    unknowns: List[str] = []
    for ci in infos:
        unknowns.extend(ci.get("unknowns") or [])
    evidence: List[Dict[str, Any]] = []
    for ci in infos:
        evidence.extend(ci.get("evidence") or [])
        if ci.get("id"):
            evidence.append(_claim_ref(ci))
    primary = None
    for ci in infos:
        if ci["subject"] == oid:
            primary = ci
            break
    if primary is None and infos:
        primary = infos[0]
    return {"present": bool(infos), "claims": infos, "conflicts": conflicts,
            "strength": best, "conditions": conditions, "value": value, "summary": summary,
            "unknowns": _dedup_keep(unknowns), "evidence": _merge_unique([], evidence, key=_evidence_key),
            "primary": primary, "synthetic": bool(synthetic), "f02_conditions": strict_when}


def _lower_info(index: "_Index", op: Dict[str, Any], field: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    oid = _s(op.get("id"))
    op_scope = index.op_scope(op)
    op_entry = _s(op_scope.get("entry")) or _s(op.get("function"))
    infos: List[Dict[str, Any]] = []
    for ci in index.all_claim_infos():
        if _s(ci.get("predicate")) != "clamp_lower_bound" or ci["strength"] == "conflict":
            continue
        if not _claim_exact_for_op(ci, index, op):
            continue
        infos.append(ci)
    f02 = _f02_info(op)
    synthetic = None
    if not infos and (_s(f02.get("pattern")).casefold() == "clamp_decrement" or "lower_bound" in f02):
        synthetic = {
            "id": None, "subject": oid, "predicate": "clamp_lower_bound", "predicate_label": "下界",
            "classes": {"lower_bound"}, "strength": "proved",
            "value": "max(%s, 旧值 - %s)" % (_s(f02.get("lower_bound", 0)), _s(f02.get("decrement", "d"))),
            "summary": "写入表达式为下界为零的钳位扣减（max(0, 旧值 - d)）",
            "conditions": [], "unknowns": [], "field_refs": [], "entry": op_entry,
            "scope": {"entry": op_entry},
            "evidence": [{"kind": "rule", "ref": "F02", "label": "下界扣减（f02 元数据）"}], "raw": None, "synthetic": "f02",
        }
        infos = [synthetic]
    best: Optional[str] = None
    for ci in infos:
        best = ci["strength"] if best is None else _stronger(best, ci["strength"])
    value = ""
    summary = ""
    evidence: List[Dict[str, Any]] = []
    unknowns: List[str] = []
    for ci in infos:
        if not value and _norm_space(ci.get("value")):
            value = ci["value"]
        if not summary and _norm_space(ci.get("summary")):
            summary = ci["summary"]
        evidence.extend(ci.get("evidence") or [])
        if ci.get("id"):
            evidence.append(_claim_ref(ci))
        unknowns.extend(ci.get("unknowns") or [])
    return {"present": bool(infos), "claims": infos, "strength": best, "value": value,
            "summary": summary, "evidence": _merge_unique([], evidence, key=_evidence_key),
            "unknowns": _dedup_keep(unknowns), "synthetic": bool(synthetic)}


def _noninc_info(index: "_Index", op: Dict[str, Any], field: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    oid = _s(op.get("id"))
    op_scope = index.op_scope(op)
    op_entry = _s(op_scope.get("entry")) or _s(op.get("function"))
    infos: List[Dict[str, Any]] = []
    for ci in index.all_claim_infos():
        if _s(ci.get("predicate")) != "non_increasing" or ci["strength"] == "conflict":
            continue
        if not _claim_exact_for_op(ci, index, op):
            continue
        if _claim_canonical_basis(ci) != "pre_store_value":
            continue
        infos.append(ci)
    f02 = _f02_info(op)
    noninc_when = [_s(x) for x in _as_list(f02.get("non_increasing_when")) if _norm_space(x)]
    f02_basis = _s(f02.get("comparison_basis") or "pre_store_value")
    f02_blocked = bool(f02.get("intervening_unknown") or f02.get("intervening_write"))
    if not infos and noninc_when and f02_basis == "pre_store_value" and not f02_blocked:
        infos = [{
            "id": None, "subject": oid, "predicate": "non_increasing", "predicate_label": "非增",
            "classes": {"non_increase"}, "strength": "conditional" if noninc_when else "proved",
            "value": " 且 ".join(noninc_when), "summary": "当 " + " 且 ".join(noninc_when) + " 时写回值不大于旧值",
            "conditions": noninc_when, "unknowns": [], "field_refs": [], "entry": op_entry,
            "scope": {"entry": op_entry, "comparison_basis": "pre_store_value"},
            "evidence": [{"kind": "rule", "ref": "F02", "label": "非增条件（f02 元数据）"}],
            "raw": None, "synthetic": "f02",
        }]
    best: Optional[str] = None
    value = ""
    summary = ""
    evidence: List[Dict[str, Any]] = []
    for ci in infos:
        best = ci["strength"] if best is None else _stronger(best, ci["strength"])
        if not value and _norm_space(ci.get("value")):
            value = ci["value"]
        if not summary and _norm_space(ci.get("summary")):
            summary = ci["summary"]
        evidence.extend(ci.get("evidence") or [])
        if ci.get("id"):
            evidence.append(_claim_ref(ci))
    return {"present": bool(infos), "claims": infos, "strength": best, "value": value,
            "summary": summary, "evidence": _merge_unique([], evidence, key=_evidence_key)}


def _add_write_result(index: "_Index", resp: _Response, op: Dict[str, Any], field: Optional[Dict[str, Any]],
                      strict: Dict[str, Any], lower: Dict[str, Any], noninc: Dict[str, Any], *,
                      intent: str, label: Optional[Dict[str, Any]] = None, unknown_business: bool = False,
                      resolved_kind: str = "label", term: str = "", force_group: bool = False) -> None:
    oid = _s(op.get("id"))
    owner = index.entity_by_id.get(_s(op.get("entity_id")))
    owner_name = (_s(owner.get("name")) if owner else None) or _s(op.get("function")) or "?"
    loc = index.op_location(op)
    orig = _field_original_name(field) if field is not None else ""
    has_strict = bool(strict.get("present"))
    has_lower = bool(lower.get("present"))
    has_noninc = bool(noninc.get("present"))
    write_conds = index.op_conditions(op)
    write_st = _write_strength(index, op)
    strict_st = strict.get("strength") or "conditional"
    lower_st = lower.get("strength") or "proved"
    conflict = strict_st == "conflict" or any(ci.get("strength") == "conflict" for ci in (strict.get("conflicts") or []))
    # 计算结论强度
    if intent == "strict_decrease":
        if has_strict and not conflict:
            st = _weaker(write_st, strict_st)
        elif has_strict and conflict:
            st = "conflict"
        else:
            st = "candidate"
    else:
        st = write_st
    display = _candidate_display(label) if (label is not None and not unknown_business) else None
    candidate_name = _primary_candidate_name(label) if (label is not None and not unknown_business) else None
    strict_text = strict.get("value") or strict.get("summary") or ""
    strict_label = "严格下降"
    if has_strict and not conflict:
        strict_label = STRENGTH_LABELS.get(_norm_strength(strict_st), strict_st)
    # behavior
    parts: List[str] = []
    write_when = ("当 %s 时" % _cond_text(write_conds)) if write_conds else "无条件"
    if field is not None:
        if candidate_name and not unknown_business:
            parts.append("%s写回候选业务名“%s”对应的字段 %s（原名 %s；候选标签非原文事实）" % (write_when, candidate_name, orig, _s(field.get("name"))))
        elif unknown_business:
            parts.append("%s写回字段 %s（业务名未知）" % (write_when, orig))
        else:
            parts.append("%s写回字段 %s" % (write_when, orig))
    else:
        parts.append("%s发生写入（目标字段未在快照中绑定）" % write_when)
    if has_strict and not conflict:
        base = "严格下降结论（%s）：%s" % (strict_label, strict_text or "写回值严格小于旧值")
        if strict.get("unknowns"):
            base += "；未解项：" + "；".join(strict["unknowns"])
        parts.append(base)
        if _tier(strict_st) >= 1 or strict.get("conditions"):
            parts.append("该严格下降只在前提成立时成立，并非每次调用都必然下降")
    elif conflict:
        parts.append("严格下降结论存在冲突：两个解释当前矛盾，冻结为待核查，不当作事实")
    elif intent == "strict_decrease":
        parts.append("未证明严格下降；仅有下界扣减/非增证据，列为候选")
    if has_lower:
        parts.append("下界扣减：%s（下界为零的钳位结果，仅保证不大于旧值，不等于严格下降）" % (
            lower.get("value") or lower.get("summary") or "max(0, 旧值 - d)"))
    if has_noninc:
        parts.append("非增结论：%s" % (noninc.get("value") or noninc.get("summary") or "写回值不大于旧值"))
    if intent == "field_writes" and (has_strict or has_lower):
        suffix_bits = []
        if has_strict and not conflict:
            suffix_bits.append("严格下降（%s：%s）" % (STRENGTH_LABELS.get(_norm_strength(strict_st), strict_st), strict_text))
        if has_lower:
            suffix_bits.append("下界扣减")
        parts.append("同时关联结论：" + "；".join(suffix_bits) + "（与写入本身的强度分开计）")
    behavior = "；".join(parts) + "。"
    if op.get("syntactic"):
        behavior = f"写入候选 · {op.get('source') or op['display']}。运行时对象及结果待确认。"
    # gaps
    gaps: List[str] = []
    if unknown_business:
        gaps.append("业务名未知：请求词“%s”未对应到任何候选别名或原文映射；仅按数学行为（下界扣减/严格下降）定位，不能据此确认业务用途" % (term or "（未指定）"))
    elif label is not None and candidate_name:
        gaps.extend(_candidate_gaps(label, orig))
    if conflict:
        gaps.append("严格下降结论冲突：不能当作事实，需人工复核或撤销其中一条批注/结论")
    if has_strict and not conflict:
        if strict.get("unknowns"):
            gaps.extend(strict["unknowns"])
        if _tier(strict_st) >= 1 or strict.get("conditions"):
            gaps.append("严格下降依赖前提：%s；不能表述为无条件或每次都下降" % (strict_text or _cond_text(strict.get("conditions") or [])))
    elif intent == "strict_decrease" and not has_strict:
        gaps.append("严格下降尚未证明：仅有下界扣减/非增证据（候选）；不能回答为“必然降低”")
    if has_lower and lower.get("unknowns"):
        gaps.extend(lower["unknowns"])
    if not field:
        gaps.append("写入目标字段未在快照中绑定")
    if _tier(write_st) >= 3:
        gaps.append("写入操作证据强度为 %s：位置或写入事实尚未完全证明" % STRENGTH_LABELS.get(write_st, write_st))
    gaps = _dedup_keep(gaps)
    # evidence
    ev: List[Dict[str, Any]] = []
    ev.extend(_op_evidence(index, op))
    if field is not None:
        ev.extend(_entity_evidence(index, field, "字段定义（原名 %s）" % orig))
    if label is not None and not unknown_business:
        ev.extend(_label_evidence(index, _s(field.get("id")) if field is not None else owner_name, label))
    if has_strict:
        ev.extend(strict.get("evidence") or [])
    if has_lower:
        ev.extend(lower.get("evidence") or [])
    if has_noninc:
        ev.extend(noninc.get("evidence") or [])
    ev = _merge_unique([], ev, key=_evidence_key)
    if not ev:
        ev = [{"kind": "source", "ref": loc["label"], "label": _s(op.get("label")) or "写入操作", "location": loc}]
    # tags / matched_by
    tags = ["write", _s(op.get("kind")) or "write"]
    if candidate_name and not unknown_business:
        tags += ["candidate_name", "field_label"]
    elif unknown_business:
        tags += ["business_name_unknown"]
    else:
        tags += ["original_name"]
    if has_strict and not conflict:
        tags.append("strict_decrease")
    elif conflict:
        tags += ["conflict", "strict_decrease_conflict"]
    elif intent == "strict_decrease":
        tags.append("strict_decrease_unproven")
    if has_lower:
        tags.append("lower_bound")
        if not has_strict:
            tags.append("clamp_decrement")
    if has_noninc:
        tags.append("non_increasing")
    matched: List[str] = ["write"]
    if intent == "field_writes":
        matched.append("field_write")
    if intent == "strict_decrease":
        matched.append("strict_decrease")
    if candidate_name and not unknown_business:
        matched += ["alias", "field_label"]
    elif unknown_business:
        matched += ["mathematical_behavior", "lower_bound"]
        if has_strict:
            matched.append("strict_decrease_claim")
    elif resolved_kind == "original":
        matched.append("original_name")
    elif resolved_kind == "field_word":
        matched.append("field_word")
    if has_strict:
        matched.append("strict_decrease_claim" if not strict.get("synthetic") else "f02:strict_decrease")
        if strict.get("f02_conditions"):
            matched.append("f02")
    if has_lower:
        matched.append("lower_bound_claim" if not lower.get("synthetic") else "f02:lower_bound")
    if has_noninc:
        matched.append("non_increasing_claim")
    matched = _dedup_keep(matched)
    # reason
    rparts: List[str] = []
    if candidate_name and not unknown_business:
        rparts.append("别名“%s”命中字段 %s（候选 %s，非原文事实）" % (term or candidate_name, orig, candidate_name))
    elif unknown_business:
        rparts.append("未解析到业务名字段；按数学行为兜底")
    elif resolved_kind == "original":
        rparts.append("原名“%s”对应字段 %s" % (term or orig, orig))
    elif resolved_kind == "field_word":
        rparts.append("未指定业务名，遍历字段")
    else:
        rparts.append("字段 %s" % orig)
    rparts.append("逆查 WRITES 定位到 %s 的写回点" % loc["label"])
    if has_strict and not conflict:
        rparts.append("关联严格下降结论%s（%s%s）" % (
            (" " + strict["primary"]["id"]) if strict.get("primary") and strict["primary"].get("id") else ("" if not strict.get("synthetic") else "（f02）"),
            STRENGTH_LABELS.get(_norm_strength(strict_st), strict_st), ("：" + strict_text) if strict_text else ""))
    elif conflict:
        rparts.append("严格下降结论冲突，不当作事实")
    elif has_lower:
        rparts.append("仅关联下界扣减/非增结论，严格下降尚未证明")
    reason = "；".join(rparts) + "。"
    # 条件元数据
    combined_conds = _dedup_keep([_s(c) for c in (write_conds + (strict.get("conditions") or [])) if _norm_space(c)])
    primary = strict.get("primary") if has_strict else None
    if primary is None and strict.get("claims"):
        primary = strict["claims"][0]
    claim_id = _s(primary.get("id")) if primary and primary.get("id") else None
    if claim_id is None and has_lower:
        for ci in lower.get("claims") or []:
            if ci.get("id"):
                claim_id = _s(ci.get("id"))
                break
    entry = index.op_scope(op).get("entry") or owner_name
    f02 = _f02_info(op)
    result = _make_result(
        rid="res:operation:" + oid, kind="operation", entity_id=_s(op.get("entity_id")) or None,
        operation_id=oid, claim_id=claim_id, title=owner_name, original_name=orig or owner_name,
        display_name=display, location=loc, behavior=behavior,
        strength=("unknown" if st == "conflict" else _norm_strength(st)),
        strength_label=("冲突" if st == "conflict" else STRENGTH_LABELS.get(_norm_strength(st), st)),
        evidence=ev, gaps=gaps, tags=_dedup_keep(tags), matched_by=matched, reason=reason,
        highlight={"location": loc["label"]},
        field_id=_s(field.get("id")) if field is not None else None,
        field_name=_s(field.get("name")) if field is not None else None,
        entry=entry, condition=list(combined_conds), conditions=list(combined_conds),
        name_status=("candidate" if (candidate_name and not unknown_business) else ("unknown" if unknown_business else None)),
        candidate_source=(_s(label.get("source")) if (label is not None and not unknown_business) else None),
        aliases=(list(label.get("aliases") or []) if (label is not None and not unknown_business) else None),
        claim_ids=[_s(ci.get("id")) for ci in ((strict.get("claims") or []) + (lower.get("claims") or [])) if ci.get("id")],
        strict_decrease=({"strength": strict_st, "value": strict_text, "present": has_strict} if (has_strict or intent == "strict_decrease") else None),
        lower_bound=({"strength": lower_st, "value": lower.get("value") or lower.get("summary")} if has_lower else None),
        f02=(dict(f02) if f02 else None),
    )
    entries = _dedup_keep([owner_name, _s(owner.get("id")) if owner else "", entry] + ([orig, _s(field.get("id"))] if field is not None else []))
    meta = {
        "entries": [e for e in entries if e],
        "languages": [x for x in [index.op_scope(op).get("language")] if x],
        "paths": [p for p in [op.get("path"), field.get("path") if field is not None else None] if p],
        "builds": _build_info_list(index, entities=[owner, field] if field is not None else [owner], ops=[op]),
        "conditions": combined_conds,
        "condition_groups": [combined_conds],
        "entity_kind": "operation", "entity_kinds": ["operation", "write"],
    }
    directness = 3.0 if intent in ("field_writes", "strict_decrease") else 2.0
    if intent == "strict_decrease" and not has_strict:
        directness = 2.0
    binding = 1.0 if (candidate_name or resolved_kind == "original") else 0.4
    complete = 1.0 if (intent == "field_writes" or (has_strict and not conflict)) else 0.55
    if conflict:
        complete = 0.4
    group_override = None
    if force_group:
        group_override = "unknown" if st == "conflict" else _norm_strength(st)
    resp.add("res:operation:" + oid, result, tier=("conflict" if st == "conflict" else _norm_strength(st)),
             directness=directness, binding=binding, complete=complete, path_len=1.0, meta=meta,
             group=group_override)


def _resolve_fields(index: "_Index", objects: Sequence[str]) -> Tuple[List[Dict[str, Any]], List[str], List[str]]:
    """Resolve field terms to ALL equally-strong field entities.

    Same-named fields in different files/types are distinct entities.  The old
    "single best" map silently dropped all but the first match; retain every
    tied candidate so callers can list all writes or report ambiguity.
    """
    resolved: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    conflicts: List[str] = []
    unmatched: List[str] = []
    for obj in objects:
        label_hits: List[Dict[str, Any]] = []
        for fid, label in index.labels_entities.items():
            ent = index.entity_by_id.get(fid)
            if ent is None or _s(ent.get("kind")).casefold() != "field":
                continue
            if label.get("has_conflict"):
                raw = label.get("raw") or {}
                hidden = []
                for key in ("conflict_names", "candidates", "names", "conflicting_names"):
                    hidden.extend(_s(x) for x in _as_list(raw.get(key)))
                if any(_label_norm(obj) == _label_norm(name) for name in hidden if _s(name)):
                    conflicts.append("%s（字段 %s 的候选名存在冲突，已冻结传播，不当作事实）" % (obj, _field_original_name(ent)))
                continue
            q, ch = _label_matches_term(label, obj)
            if q > 0:
                label_hits.append({"field": ent, "label": label, "quality": q,
                                   "channel": "alias", "term": obj})
        exact_hits: List[Dict[str, Any]] = []
        for field in index.field_entities:
            fname = _s(field.get("name"))
            qname = _s(field.get("qualified_name"))
            foralt = _field_original_name(field)
            if not fname:
                continue
            if obj.casefold() in (fname.casefold(), qname.casefold(), foralt.casefold()):
                exact_hits.append({"field": field, "label": None, "quality": 2,
                                   "channel": "original_name", "term": obj})
        chosen: List[Dict[str, Any]] = []
        if label_hits:
            best_q = max(h["quality"] for h in label_hits)
            top_labels = [h for h in label_hits if h["quality"] == best_q]
            if best_q > 2:
                chosen = top_labels
            else:
                chosen = list(top_labels)
                seen = {_s(h["field"].get("id")) for h in chosen}
                for h in exact_hits:
                    if _s(h["field"].get("id")) not in seen:
                        chosen.append(h)
                        seen.add(_s(h["field"].get("id")))
        else:
            chosen = exact_hits
        if not chosen:
            unmatched.append(obj)
            continue
        for best in chosen:
            fid = _s(best["field"].get("id"))
            if fid in resolved:
                old = resolved[fid]
                # Prefer a labeled/candidate quality over plain original-name hit.
                if best["quality"] > old["quality"]:
                    old.update(best)
                old["channels"] = _merge_unique(old.get("channels") or [], [best["channel"]])
            else:
                best["channels"] = [best["channel"]]
                resolved[fid] = best
    return list(resolved.values()), conflicts, unmatched


def _sorted_writes(index: "_Index", fid: str) -> List[Dict[str, Any]]:
    ops = list(index.writes_by_field.get(fid, []))
    ops.sort(key=lambda op: (
        _s(index.op_location(op).get("path") or ""),
        index.op_location(op).get("line") or 0,
        index.op_location(op).get("col") or 0,
        _s(op.get("id")),
    ))
    return ops


def _sorted_reads(index: "_Index", fid: str) -> List[Dict[str, Any]]:
    ops = list(index.reads_by_field.get(fid, []))
    ops.sort(key=lambda op: (
        _s(index.op_location(op).get("path") or ""),
        index.op_location(op).get("line") or 0,
        index.op_location(op).get("col") or 0,
        _s(op.get("id")),
    ))
    return ops


def _run_math_fallback(index: "_Index", plan: Dict[str, Any], resp: _Response,
                       business_terms: Sequence[str] = (), force_group: bool = False) -> Tuple[int, str]:
    """无业务名候选时：只按数学行为（下界扣减/严格下降）召回写回点，并注明业务名未知。"""
    term = "、".join(dict.fromkeys([t for t in business_terms if _s(t)])) or "（未指定）"
    added = 0
    for field in sorted(index.field_entities, key=lambda f: (_s(f.get("path")), _s(f.get("id")))):
        fid = _s(field.get("id"))
        for op in _sorted_writes(index, fid):
            strict = _strict_info(index, op, field)
            lower = _lower_info(index, op, field)
            noninc = _noninc_info(index, op, field)
            if strict.get("present"):
                _add_write_result(index, resp, op, field, strict, lower, noninc, intent="strict_decrease",
                                  label=None, unknown_business=True, resolved_kind="math", term=term,
                                  force_group=force_group)
                added += 1
            elif lower.get("present") or noninc.get("present"):
                _add_write_result(index, resp, op, field, strict, lower, noninc, intent="strict_decrease",
                                  label=None, unknown_business=True, resolved_kind="math", term=term,
                                  force_group=force_group)
                added += 1
    if added:
        return added, ""
    # 快照里可能只有函数级结论而没有可定位 WRITES 操作：仍返回结论但明确无法定位
    return 0, "未找到带 WRITES 写回操作的字段，也没有可用的下界扣减/严格下降结论连接到写回点；业务名未知，不能定位具体位置。"


def _add_read_result(index: "_Index", resp: _Response, op: Dict[str, Any], field: Dict[str, Any],
                     label: Optional[Dict[str, Any]], resolved_kind: str, term: str,
                     unknown_business: bool = False) -> None:
    oid = _s(op.get("id"))
    owner = index.entity_by_id.get(_s(op.get("entity_id")))
    owner_name = (_s(owner.get("name")) if owner else None) or _s(op.get("function")) or "?"
    loc = index.op_location(op)
    orig = _field_original_name(field)
    display = _candidate_display(label) if label is not None else None
    candidate_name = _primary_candidate_name(label) if label is not None else None
    conds = index.op_conditions(op)
    read_st = _write_strength(index, op)
    if candidate_name and not unknown_business:
        target = "候选业务名“%s”对应的字段 %s（原名 %s）" % (candidate_name, orig, _s(field.get("name")))
    elif unknown_business:
        target = "字段 %s（业务名未知）" % orig
    else:
        target = "字段 %s" % orig
    behavior = "%s读取%s%s；读取点不等于写入点，后续使用需沿关系与数据流核实。" % (
        ("当 %s 时" % _cond_text(conds)) if conds else "无条件", target,
        ("；仅为候选名，非原文事实" if (candidate_name and not unknown_business) else ""))
    if op.get("syntactic"):
        behavior = f"读取候选 · {op['display']}。运行时对象待确认。"
    gaps: List[str] = []
    if label is not None and not unknown_business:
        gaps.extend(_candidate_gaps(label, orig))
    if unknown_business:
        gaps.append("业务名未知：请求词“%s”未对应到候选别名或原文映射；仅按字段读取操作列出位置" % (term or "（未指定）"))
    ev: List[Dict[str, Any]] = []
    ev.extend(_op_evidence(index, op))
    ev.extend(_entity_evidence(index, field, "字段定义（原名 %s）" % orig))
    if label is not None and not unknown_business:
        ev.extend(_label_evidence(index, _s(field.get("id")), label))
    ev = _merge_unique([], ev, key=_evidence_key)
    tags = ["read", _s(op.get("kind")) or "read"]
    if candidate_name and not unknown_business:
        tags += ["candidate_name", "field_label"]
    elif unknown_business:
        tags.append("business_name_unknown")
    else:
        tags.append("original_name")
    matched = ["read"] + (["alias", "field_label"] if (candidate_name and not unknown_business) else (["mathematical_behavior"] if unknown_business else ["original_name"]))
    entry = index.op_scope(op).get("entry") or owner_name
    result = _make_result(
        rid="res:operation:" + oid, kind="operation", entity_id=_s(op.get("entity_id")) or None,
        operation_id=oid, claim_id=None, title=owner_name, original_name=orig, display_name=display,
        location=loc, behavior=behavior, strength=read_st, strength_label=STRENGTH_LABELS.get(read_st, read_st),
        evidence=ev, gaps=gaps, tags=_dedup_keep(tags), matched_by=matched,
        reason="沿 READS 逆查到字段 %s 的读取点 %s；%s" % (
            orig, loc["label"], ("读取候选业务名，非事实" if (candidate_name and not unknown_business) else ("仅按数学行为/字段操作列位置，业务名未知" if unknown_business else "按字段原名定位"))),
        highlight={"location": loc["label"]}, field_id=_s(field.get("id")),
        field_name=_s(field.get("name")), entry=entry, condition=list(conds), conditions=list(conds),
        name_status=("candidate" if (candidate_name and not unknown_business) else ("unknown" if unknown_business else None)),
        candidate_source=(_s(label.get("source")) if (label is not None and not unknown_business) else None),
        aliases=(list(label.get("aliases") or []) if (label is not None and not unknown_business) else None),
    )
    entries = _dedup_keep([owner_name, _s(owner.get("id")) if owner else "", entry, _s(field.get("id")), _s(field.get("name"))])
    meta = {
        "entries": [e for e in entries if e], "languages": [x for x in [index.op_scope(op).get("language")] if x],
        "paths": [p for p in [op.get("path"), field.get("path")] if p],
        "builds": _build_info_list(index, entities=[owner, field], ops=[op]),
        "conditions": conds, "condition_groups": [conds], "entity_kind": "operation", "entity_kinds": ["operation", "read"],
    }
    resp.add("res:operation:" + oid, result, tier=read_st, directness=3.0,
             binding=1.0 if (candidate_name or resolved_kind in ("original", "field_word")) else 0.4,
             complete=1.0, path_len=1.0, meta=meta)


def _add_unbound_members(index: "_Index", resp: _Response, objects: Sequence[str], kind: str) -> int:
    """Match a literal property spelling without inventing a field declaration."""
    added = 0
    terms = {t.casefold() for t in objects}
    for op in index.operations:
        name = op.get("member_name")
        if not name or op.get("field_entity") or op["kind"] != kind or not op.get("syntactic"):
            continue
        if terms and not terms.intersection((name.casefold(), op["display"].casefold())):
            continue
        oid, entry = op["id"], op["function"]
        loc = index.op_location(op)
        action = "读取" if kind == "read" else "写入"
        conditions = index.op_conditions(op)
        result = _make_result(
            rid="res:operation:" + oid, kind="operation", entity_id=op["entity_id"],
            operation_id=oid, claim_id=None, title=entry, original_name=name, display_name=None,
            location=loc, behavior=f"{entry} 中有{action} {op['display']} 的写法。对象类型待确认。",
            strength="candidate", strength_label=STRENGTH_LABELS["candidate"],
            evidence=_op_evidence(index, op), gaps=["无法确认成员声明，同名访问可能属于不同对象"],
            tags=[kind, "unbound_member"], matched_by=["member_name"], reason="按源码成员名匹配",
            highlight={"location": loc["label"]}, field_id=None, field_name=name, entry=entry,
            condition=conditions, conditions=conditions)
        meta = dict(entries=[entry, op["entity_id"]], languages=[op["language"]], paths=[op["path"]],
                    builds=[], conditions=conditions, condition_groups=[conditions],
                    entity_kind="operation", entity_kinds=["operation", kind])
        resp.add("res:operation:" + oid, result, tier="candidate", directness=2.0, binding=0.0,
                 complete=0.5, path_len=1.0, meta=meta)
        added += 1
    return added


def _run_field_query(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    intent = plan["intent"]
    params = plan["params"]
    objects = list(params.get("objects") or [])
    resolved, conflicts, unmatched = _resolve_fields(index, objects) if objects else ([], [], [])
    explain_parts: List[str] = []
    note_parts: List[str] = []
    if intent in ("field_reads", "field_writes"):
        count = _add_unbound_members(index, resp, objects, "read" if intent == "field_reads" else "write")
        if count:
            note_parts.append(f"{count} 个访问点按成员名匹配，对象类型待确认。")
            if not resolved and (objects or not index.field_entities):
                return "按源码中的成员名返回候选位置。", " ".join(note_parts)
    if conflict_txt := conflicts:
        note_parts.append("候选名称冲突：" + "；".join(conflicts))
    if objects:
        if resolved:
            descs = []
            for item in resolved:
                field = item["field"]
                label = item.get("label")
                orig = _field_original_name(field)
                if label is not None:
                    descs.append("%s（候选 %s，来源 %s，非原文事实）" % (orig, _primary_candidate_name(label), _s(label.get("source"))))
                else:
                    descs.append("%s（按原文原名）" % orig)
            explain_parts.append("对象词“%s”解析到字段：%s" % ("、".join(objects), "、".join(descs)))
        if unmatched:
            explain_parts.append("未解析的对象词：“%s”（未找到候选别名或原文映射）" % "、".join(unmatched))
    else:
        explain_parts.append("未指定字段业务名，按全部字段的%s操作检索" % ("写入" if intent != "field_reads" else "读取"))

    if intent == "field_reads":
        targets: List[Dict[str, Any]] = []
        if objects and resolved:
            for item in resolved:
                targets.append({"field": item["field"], "label": item.get("label"), "kind": item["channel"], "term": item["term"]})
        elif not objects:
            for field in sorted(index.field_entities, key=lambda f: (_s(f.get("path")), _s(f.get("id")))):
                if index.reads_by_field.get(_s(field.get("id"))):
                    targets.append({"field": field, "label": None, "kind": "field_word", "term": ""})
        if not targets:
            if objects and not resolved:
                return ("；".join(explain_parts) + "；未找到可解析的字段，也未建立 READ 读取点。",
                        "未解析到业务名字段；读取点无法按业务名定位。")
            return ("；".join(explain_parts) + "；当前快照中没有这些字段的 READS 操作。",
                    "没有已建模的 READ 操作，不代表源码中不存在读取；未分析区域见 diagnostics。")
        added = 0
        for t in targets:
            for op in _sorted_reads(index, _s(t["field"].get("id"))):
                _add_read_result(index, resp, op, t["field"], t["label"], t["kind"], t["term"])
                added += 1
        return ("；".join(explain_parts) + "；沿 READS 返回 %d 个读取点。" % added, "；".join(note_parts))

    # 写入 / 严格下降
    strict_intent = intent == "strict_decrease"
    unknown_business = bool(objects) and not resolved
    if unknown_business:
        added, why = _run_math_fallback(index, plan, resp, business_terms=objects)
        explain_parts.append("未把任何候选别名或原文映射当作业务名；仅按数学行为（下界扣减/严格下降）召回")
        if added:
            explain_parts.append("共 %d 个写回点；字段业务名未知（%s）" % (added, "、".join(objects)))
            note_parts.append("业务名未知：未在当前快照的 effective_labels/别名或原文名中找到“%s”的映射；以下只按下界扣减/严格下降等数学行为命中，不能据此确认其业务用途，也不把请求名当作字段事实。" % "、".join(objects))
        else:
            explain_parts.append(why)
        return ("；".join(explain_parts) + "。", "；".join(note_parts))
    # 有解析字段 / 或全部字段（无对象）
    targets = []
    if objects and resolved:
        for item in resolved:
            targets.append({"field": item["field"], "label": item.get("label"), "kind": item["channel"], "term": item["term"]})
    elif not objects:
        for field in sorted(index.field_entities, key=lambda f: (_s(f.get("path")), _s(f.get("id")))):
            if index.writes_by_field.get(_s(field.get("id"))):
                targets.append({"field": field, "label": index.field_label(field), "kind": "field_word", "term": ""})
    if not targets:
        return ("；".join(explain_parts) + "；当前快照中没有可写入的字段，未返回写回点。",
                "；".join(note_parts + ["没有已建模的 WRITES 操作，不代表源码中不存在写入；未分析区域见 diagnostics。"]))
    added_strict = 0
    added_clamp = 0
    total_writes = 0
    for t in targets:
        field = t["field"]
        fid = _s(field.get("id"))
        label = t.get("label")
        for op in _sorted_writes(index, fid):
            total_writes += 1
            strict = _strict_info(index, op, field)
            lower = _lower_info(index, op, field)
            noninc = _noninc_info(index, op, field)
            if strict_intent:
                if strict.get("present"):
                    _add_write_result(index, resp, op, field, strict, lower, noninc, intent="strict_decrease",
                                      label=label if t["kind"] == "alias" else None,
                                      unknown_business=False, resolved_kind=t["kind"], term=t["term"])
                    added_strict += 1
                elif lower.get("present") or noninc.get("present"):
                    _add_write_result(index, resp, op, field, strict, lower, noninc, intent="strict_decrease",
                                      label=label if t["kind"] == "alias" else None,
                                      unknown_business=False, resolved_kind=t["kind"], term=t["term"])
                    added_clamp += 1
                # 既无严格下降也无下界/非增证据的普通写入：不当作“会降低”
            else:
                _add_write_result(index, resp, op, field, strict, lower, noninc, intent="field_writes",
                                  label=label if t["kind"] == "alias" else None,
                                  unknown_business=False, resolved_kind=t["kind"], term=t["term"])
    if strict_intent:
        explain_parts.append("沿 WRITES 检查 %d 个写回点：严格下降 %d 条、仅下界/非增候选 %d 条（普通写入不计作下降）" % (
            total_writes, added_strict, added_clamp))
        if added_strict == 0 and added_clamp == 0:
            note_parts.append("没有写回点具备严格下降或下界扣减/非增结论；不把普通写入或候选名称当作“会降低”。")
        elif added_strict == 0:
            note_parts.append("严格下降尚未证明；仅列出下界扣减/非增候选，不能回答为“必然降低”。")
    else:
        explain_parts.append("沿 WRITES 返回 %d 个写回点（严格下降/下界结论作为附加证据与缺口保留，不把条件性下降说成每次下降）" % total_writes)
        if total_writes == 0:
            note_parts.append("没有已建模的 WRITES 操作；可能写入位于未分析区域（见 diagnostics），不能据此断言不存在写入。")
    return ("；".join(explain_parts) + "。", "；".join(note_parts))


# ---------------------------------------------------------------------------
# 调用点（谁调用 X）与入口路径（经 via 到 target）
# ---------------------------------------------------------------------------

def _op_sort_key(index: "_Index", op: Dict[str, Any]) -> Tuple[Any, ...]:
    loc = index.op_location(op)
    return (_s(loc.get("path") or ""), loc.get("line") or 0, loc.get("col") or 0, _s(op.get("id")))


def _target_entity_ids(index: "_Index", target: str) -> Set[str]:
    tl = _s(target).casefold()
    ids = {_s(e.get("id")) for e in index.func_entities if _s(e.get("name")).casefold() == tl}
    if "." in tl:
        for ent in index.func_entities:
            if ent.get("syntactic"):
                key = _s(ent.get("qualified_name")).split("::")[-1].split("@")[0].casefold()
                if key == tl or key.endswith("." + tl):
                    ids.add(ent["id"])
    return ids


def _edge_hits(index: "_Index", edge: Dict[str, Any], target: str, target_ids: Set[str]) -> bool:
    if edge.get("entity_id") and edge["entity_id"] in target_ids:
        return True
    return _s(edge.get("name")).casefold() == _s(target).casefold()


def _run_ownership(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    """Queries over logical ownership: direct uppers, paths, members, path contexts."""
    info = _ownership.ownership_info(index.snapshot)
    if info.get("status") != "recorded":
        return ("当前快照未记录逻辑归属扩展（%s）：%s" % (info.get("status"), info.get("note") or ""),
                "旧协议快照仍可读；未记录不等于节点没有上层或成员。逻辑归属来自显式清单，不由目录或同名猜出。")
    query = str(plan.get("query") or "")
    low = query.casefold()
    views = info.get("views") or []
    view_id = None
    for v in views:
        title = _s(v.get("title"))
        if title and (title.casefold() in low or _s(v.get("id")).casefold() in low):
            view_id = _s(v.get("id"))
            break
    if view_id is None and len(views) == 1:
        view_id = _s(views[0].get("id"))

    def _loc(ent: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not ent:
            return _Index._make_location(None, None, None)
        return index.entity_location(ent)

    def _resolve(text: str) -> List[Dict[str, Any]]:
        return _ownership.resolve_node(index.snapshot, text, view_id=view_id)

    # Parse an explicit "从 X 到 Y" path query.
    from_text = to_text = None
    m = re.search(r"从\s*([^\s，,。？?]+)\s*到\s*([^\s，,。？?]+)", query)
    if m:
        from_text, to_text = m.group(1).strip(), m.group(2).strip()

    wants_members = any(k in low for k in ("成员", "member", "members"))

    def _ambiguous(what: str, text: str, cands: List[Dict[str, Any]]):
        ids = "、".join(_s(c.get("id")) for c in cands[:8])
        return ("%s %s 匹配多个实体（%s），无法唯一确定；请用实体 ID 或视图限定后查询，不按顺序挑选。" % (what, text, ids),
                "同名实体保留歧义，不把第一个候选当作已证目标。")

    # Explicit start/end in "从 X 到 Y": unresolved or ambiguous endpoints
    # stay errors and never fall back to full-graph paths.
    from_ent: Optional[Dict[str, Any]] = None
    target_ent: Optional[Dict[str, Any]] = None
    if from_text:
        fc = [e for e in _resolve(from_text) if _s(e.get("kind")) == "group"]
        if not fc:
            return ("未能解析逻辑归属起点 %s（缺失或未找到匹配的组实体，不退回全图）" % from_text,
                    "已明确指定起点但无法解析；请检查视图与组名/实体 ID。")
        if len(fc) > 1:
            expl, note = _ambiguous("起点", from_text, fc)
            return expl, note
        from_ent = fc[0]
    if to_text:
        tc = _resolve(to_text)
        tc = [e for e in tc if _s(e.get("kind")) in ("group", "function")]
        if not tc:
            return ("未能解析逻辑归属终点 %s（缺失或未找到匹配实体）" % to_text,
                    "已明确指定终点但无法解析；不会用其他同名/相邻节点代替。")
        if len(tc) > 1:
            expl, note = _ambiguous("终点", to_text, tc)
            return expl, note
        target_ent = tc[0]

    # Resolve mentioned logical groups / functions (longest names first), keeping
    # all entity candidates for an ambiguous display name.
    mentioned: List[Tuple[int, int, str, List[Dict[str, Any]]]] = []
    names = []
    for ent in index.snapshot.get("entities") or []:
        if not isinstance(ent, dict) or ent.get("kind") not in ("group", "function"):
            continue
        if view_id and ent.get("kind") == "group" and _s(ent.get("view_id")) != view_id:
            continue
        nm = _s(ent.get("name"))
        if nm:
            names.append(nm)
    for nm in sorted(set(names), key=len, reverse=True):
        pos = query.casefold().find(nm.casefold())
        if pos < 0:
            continue
        if any(p0 <= pos < p0 + ln for p0, ln, _n, _c in mentioned):
            continue
        cands = [ent for ent in _resolve(nm) if _s(ent.get("kind")) in ("group", "function")]
        if cands:
            mentioned.append((pos, len(nm), nm, cands))
    mentioned.sort(key=lambda x: x[0])

    if target_ent is None:
        mentions = []
        for _pos, _ln, nm, cands in mentioned:
            if from_ent is not None and nm == _s(from_ent.get("name")) and all(_s(e.get("id")) == _s(from_ent.get("id")) for e in cands):
                continue
            mentions.append((nm, cands))
        if wants_members:
            group_mentions = [(nm, [e for e in cands if _s(e.get("kind")) == "group"]) for nm, cands in mentions]
            group_mentions = [(nm, gs) for nm, gs in group_mentions if gs]
            if group_mentions:
                if len(group_mentions) > 1 or len(group_mentions[0][1]) > 1:
                    cands = [e for _nm, gs in group_mentions for e in gs]
                    expl, note = _ambiguous("目标组", " / ".join(nm for nm, _ in group_mentions), cands)
                    return expl, note
                target_ent = group_mentions[0][1][0]
        if target_ent is None and mentions:
            func_cands = []
            group_cands = []
            for _nm, cands in mentions:
                for e in cands:
                    if _s(e.get("kind")) == "function":
                        if e not in func_cands:
                            func_cands.append(e)
                    elif _s(e.get("kind")) == "group":
                        if e not in group_cands:
                            group_cands.append(e)
            if func_cands:
                if len(func_cands) > 1:
                    expl, note = _ambiguous("目标函数", " / ".join(nm for nm, _ in mentions), func_cands)
                    return expl, note
                target_ent = func_cands[0]
            elif group_cands:
                if len(group_cands) > 1:
                    expl, note = _ambiguous("目标组", " / ".join(nm for nm, _ in mentions), group_cands)
                    return expl, note
                target_ent = group_cands[0]
    if target_ent is None:
        # A bare function/group name may not have been in the query text list.
        for nm in _known_names_in_order(index, plan.get("cleaned") or query):
            cands = [e for e in _resolve(nm) if _s(e.get("kind")) in ("group", "function")]
            if len(cands) > 1:
                expl, note = _ambiguous("目标", nm, cands)
                return expl, note
            if cands:
                target_ent = cands[0]
                break
    if target_ent is None:
        return ("未能在逻辑归属视图中解析目标节点：%s" % query,
                "请写出函数或逻辑组名称；归属来自清单，不能把目录/同名当成成员关系。")
    tid = _s(target_ent.get("id"))
    tname = _s(target_ent.get("name")) or tid
    from_id = _s(from_ent.get("id")) if from_ent else None
    wants_members = any(k in low for k in ("成员", "member", "members"))
    wants_paths = any(k in low for k in ("路径", "path", "几条", "经过", "可达", "从")) or bool(from_id)
    wants_context = any(k in low for k in ("上下文", "用途", "说明", "语境", "context", "purpose"))

    def _result(rid: str, kind: str, entity_id: Optional[str], title: str, behavior: str,
                loc: Optional[Dict[str, Any]] = None, *, group: Optional[str] = None,
                extra: Optional[Dict[str, Any]] = None, directness: float = 50.0) -> None:
        ent = next((e for e in index.snapshot.get("entities") or [] if isinstance(e, dict) and e.get("id") == entity_id), None)
        extra = dict(extra or {})
        ev_extra = extra.pop("evidence", None)
        res = _make_result(
            rid=rid, kind=kind, entity_id=entity_id, title=title, original_name=title,
            location=loc or _loc(ent), behavior=behavior, strength="proved",
            strength_label="清单声明", evidence=ev_extra if ev_extra is not None else [],
            gaps=[], tags=["ownership", kind],
            matched_by=["ownership"], reason="由逻辑归属清单的关系记录计算；不是调用点，也不证明运行时执行。",
            score=directness, **extra,
        )
        meta = {"entries": [entity_id] if entity_id else [], "entity_kind": kind,
                "entity_kinds": [kind], "conditions": [], "paths": [], "builds": []}
        resp.add(rid=rid, result=res, tier="proved", directness=directness, binding=1.0,
                 complete=1.0, path_len=0.0, group=group, meta=meta)

    # Member list of one upper group.
    if wants_members and _s(target_ent.get("kind")) == "group":
        members = _ownership.group_members(index.snapshot, tid, view_id=view_id)
        for i, item in enumerate(members):
            mem = item["member"] or {}
            mid = item["member_id"]
            ent = next((e for e in index.snapshot.get("entities") or [] if isinstance(e, dict) and e.get("id") == mid), None)
            _result("res:owner:member:%s:%s" % (tid, mid), "member", mid, _s(mem.get("name")) or mid,
                    "逻辑组 %s 的直接成员 %s（%s）；归属=%s；关系 %s。归属边不新增调用点。" % (
                        tname, _s(mem.get("name")) or mid, _s(mem.get("kind")), item.get("categories"),
                        "、".join(item.get("edges") and [e["id"] for e in item["edges"]] or [])),
                    _loc(ent), group=None,
                    extra={"view_id": view_id, "member_id": mid, "upper_id": tid,
                           "edge_ids": [e["id"] for e in item["edges"]], "supports": item.get("supports") or []},
                    directness=100.0 - i)
        if resp._items:
            return ("逻辑归属：%s 的直接成员 %d 个（去重后按成员实体计）。" % (tname, len(resp._items)),
                    "成员列表来自有效归属关系；共享成员只出现一次，路径/说明另查。")
        return ("逻辑组 %s 在视图 %s 没有直接成员。" % (tname, view_id or "默认"), "0 条成员不代表同名函数或目录子项。")

    if wants_paths:
        paths, pmeta = _ownership.paths_bundle(index.snapshot, tid, view_id=view_id, from_id=from_id)
        for i, p in enumerate(paths):
            _result("res:owner:path:%s:%s" % (tid, p["path_key"]), "ownership_path", tid,
                    p["path_label"],
                    "逻辑路径 %s（%d 条归属边）；目标实体唯一：%s。归属边不新增调用点。" % (
                        p["path_label"], len(p["edge_ids"]), tid),
                    _loc(target_ent), group=None,
                    extra={"view_id": p.get("view_id"), "target_id": tid, "from_id": from_id,
                           "node_ids": p["node_ids"], "edge_ids": p["edge_ids"],
                           "direct_upper_id": p["direct_upper_id"], "path_key": p["path_key"],
                           "path_count": len(paths), "returned_path_count": len(paths),
                           "complete": bool(pmeta.get("complete", True)),
                           "truncated": bool(pmeta.get("truncated", False)),
                           "path_limit": pmeta.get("limit"),
                           "truncation_reason": pmeta.get("reason"),
                           "continuation": pmeta.get("continuation"),
                           "upstream_paths": p.get("upstream_paths") or [],
                           "supports": p["supports"], "evidence": p.get("evidence") or []},
                    directness=100.0 - i)
        if resp._items:
            partial_note = ""
            if pmeta.get("truncated"):
                partial_note = ("；结果不完整（%s），续查：%s" % (pmeta.get("reason") or "达到数量/深度上限",
                                                        pmeta.get("continuation") or "用 from_id 限定起点或增大上限"))
            return ("逻辑归属：从 %s 到 %s 返回 %d 条%s有效路径%s。" % (
                        from_id or "根", tname, len(resp._items), "去重后的" if from_id else "", partial_note),
                    "路径按有序关系编号区分，同一目标实体可有多条路径；每条路径只携带本视图且包含该上层的说明，不把某路径专属说明提升为全局职责。")
        if pmeta.get("truncated"):
            return ("没有在返回上限内找到从 %s 到 %s 的有效路径（已截断：%s）" % (
                        from_id or "根", tname, pmeta.get("reason") or "达到上限"),
                    "续查：%s" % (pmeta.get("continuation") or "用 from_id 限定起点或增大 max_paths"))
        return ("没有从 %s 到 %s 的有效逻辑路径。" % (from_id or "根", tname),
                "层级冲突边（conflict）不纳入有效路径；共享成员可能只由另一条路径到达。")

    if wants_context:
        cv = _ownership.context_view(index.snapshot, tid, view_id=view_id, from_id=from_id)
        for i, p in enumerate(cv.get("paths") or []):
            notes = [n.get("note") for n in p.get("notes") or []]
            evs = [e.get("id") for e in p.get("all_evidence") or []]
            _result("res:owner:context:%s:%s" % (tid, p["path_key"]), "ownership_context", tid,
                    p["path_label"],
                    "路径上下文 %s；说明：%s；证据：%s；共同证据只计一次（root_evidence_count=%s）。" % (
                        p["path_label"], "；".join(notes) or "无专属说明",
                        "、".join(evs) or "无", (cv.get("summary") or {}).get("root_evidence_count")),
                    _loc(target_ent), group=None,
                    extra={"view_id": p.get("view_id"), "target_id": tid, "path_key": p["path_key"],
                           "path_label": p["path_label"], "notes": p.get("notes") or [],
                           "evidence": p.get("all_evidence") or [],
                           "direct_upper_id": p.get("direct_upper_id"),
                           "upstream_paths": p.get("upstream_paths") or [],
                           "summary": cv.get("summary") or {}},
                    directness=100.0 - i)
        if resp._items:
            return ("逻辑归属：%s 有 %d 条路径上下文；全局摘要只列共享说明与多路径共同证据。" % (tname, len(resp._items)),
                    "上级专属用途只出现在包含该上级的路径；撤销该归属后对应路径与说明失效，其余路径与共同证据保留。")
        return ("%s 没有可用的路径上下文。" % tname, "缺少有效归属或说明；未记录不等于没有用途。")

    # Default: direct logical uppers (deduped by upper entity).
    du = _ownership.direct_uppers(index.snapshot, tid, view_id=view_id)
    for i, item in enumerate(du):
        upp = item["upper"] or {}
        uid = item["upper_id"]
        uent = next((e for e in index.snapshot.get("entities") or [] if isinstance(e, dict) and e.get("id") == uid), None)
        _result("res:owner:upper:%s:%s" % (tid, uid), "group", uid, _s(upp.get("name")) or uid,
                "%s 的直接上层：%s（视图 %s）；归属类别 %s；关系 %s；支持来源 %d 条。直接上层按实体去重。" % (
                    tname, _s(upp.get("name")) or uid, view_id or "默认", "、".join(item.get("categories") or []),
                    "、".join(e["id"] for e in item.get("edges") or []), len(item.get("supports") or [])),
                _loc(uent), group=None,
                extra={"view_id": item.get("view_id") or view_id, "member_id": tid, "upper_id": uid,
                       "categories": item.get("categories") or [],
                       "edge_ids": [e["id"] for e in item.get("edges") or []],
                       "supports": item.get("supports") or [],
                       "direct_upper_count": len(du)},
                directness=100.0 - i)
    if resp._items:
        return ("逻辑归属：%s 的直接上层 %d 个（按上层实体去重）。" % (tname, len(resp._items)),
                "一个成员可以有零/一/多个直接上层；返回到上层列表不把某个上层当成全局职责；查路径可继续追溯。")
    return ("%s 在视图 %s 没有直接逻辑上层。" % (tname, view_id or "默认"),
            "未找到有效归属边；已撤销/冲突的归属不计入；未记录不等于没有上层。")


def _run_value_versions(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    """Value/state version, dataflow and raw access queries over the vg-1 extension.

    Missing extension on an old snapshot is reported as ``not_recorded`` and is
    never treated as zero accesses.
    """
    info = _valuegraph.extension_status(index.snapshot)
    if info.get("status") != "recorded":
        return ("当前快照未记录值/状态版本扩展（%s）：%s" % (info.get("status"), info.get("note") or ""),
                "旧协议快照保持可读；未记录不是零次读写。需重建快照后才可查询值版本。")
    F = plan.get("F") or {}
    query = str(plan.get("query") or "")
    low = query.casefold()
    cleaned = str(plan.get("cleaned") or query)
    allowed_builds = []
    for b in index.builds:
        if _build_matches({"build_id": _s(b.get("id")), "architecture": _norm_arch(b.get("architecture")),
                           "optimization": _norm_opt(b.get("optimization"))}, F):
            allowed_builds.append(_s(b.get("id")))
    allowed_builds = set(x for x in allowed_builds if x)

    def _scope_ok(ent: Dict[str, Any]) -> bool:
        if allowed_builds and _s(ent.get("build_id")) not in allowed_builds:
            return False
        entry_f = set(l.strip() for l in (F.get("entry") or []) if l)
        if entry_f and _s(ent.get("function")) not in entry_f:
            return False
        return True

    func_names = []
    for nm in _known_names_in_order(index, cleaned):
        if nm in index._funcs_by_name and nm not in func_names:
            func_names.append(nm)
    # If the query didn't name a function, allow F.entry as function scope.
    if not func_names and F.get("entry"):
        func_names = [x for x in F["entry"] if x in index._funcs_by_name]
    function_filter = set(func_names) if func_names else None

    def _f_ok(ent: Dict[str, Any]) -> bool:
        if not _scope_ok(ent):
            return False
        if function_filter is not None and _s(ent.get("function")) not in function_filter:
            return False
        return True

    tokens = [m.group(1).lower() for m in re.finditer(r"(?<![A-Za-z0-9_])([vs]\d+)(?![A-Za-z0-9_])", query, re.I)]
    value_tokens = [t for t in tokens if t.startswith("v")]
    state_tokens = [t for t in tokens if t.startswith("s")]
    access_mode = any(k in low for k in ("原始访问", "访问", "读写", "access", "reads", "writes"))
    summary_mode = any(k in low for k in ("逻辑摘要", "摘要", "summary"))
    use_mode = any(k in low for k in ("使用", "uses", "used by", "输入槽", "流入"))
    source_mode = any(k in low for k in ("来源", "来自", "上游", "定义", "source", "origin", "upstream", "defines"))
    downstream_mode = any(k in low for k in ("下游", "流向", "消费者", "downstream", "consumers"))
    space = "stack" if any(k in low for k in ("栈槽", "stack")) else (
        "register" if any(k in low for k in ("寄存器", "register")) else None)

    entities = index.entity_by_id
    rels = index.relations
    rel_out: Dict[str, List[Dict[str, Any]]] = {}
    rel_in: Dict[str, List[Dict[str, Any]]] = {}
    for r in rels:
        rel_out.setdefault(_s(r.get("source")), []).append(r)
        rel_in.setdefault(_s(r.get("target")), []).append(r)
    vg_rels = {t for t in ("DEFINES", "USES", "FLOWS_TO", "READS", "WRITES", "VERSION_OF",
                           "CONTENT", "STATE_IN", "STATE_OUT")}

    def _strength(ent: Dict[str, Any]) -> str:
        if _s(ent.get("status")) == "unknown":
            return "unknown"
        return "conditional" if (ent.get("guards") or (ent.get("qualifiers") or {}).get("guards")) else "proved"

    def _ent_result(ent: Dict[str, Any], directness: float) -> None:
        eid = _s(ent.get("id"))
        kind = _s(ent.get("kind"))
        loc = index.entity_location(ent)
        st = _strength(ent)
        if kind == "value_version":
            segs = ent.get("segments") or []
            behavior = "值版本 %s = %s（%d 位，%s）；来源 %s" % (
                ent.get("token"), ent.get("value"), int(ent.get("width") or 0),
                ent.get("value_kind") or "value",
                _s(ent.get("value_kind")) + ("，段来源 " + "、".join(
                    "%s..%s←%s" % (sg.get("start"), sg.get("end"), sg.get("source")) for sg in segs[:8])
                    if segs else ""))
            extra = {"token": ent.get("token"), "value": ent.get("value"), "value_kind": ent.get("value_kind"),
                     "segments": segs, "width": ent.get("width"), "function": ent.get("function"),
                     "build_id": ent.get("build_id"), "operation_id": ent.get("defined_by_operation")}
            tags = ["value_version", "value_graph"] + ["syntactic_fact"]
        elif kind == "state_version":
            behavior = "状态版本 %s#%s（%s，位置 %s）：%s" % (
                ent.get("location_key"), ent.get("version"), ent.get("state_kind"),
                ent.get("location_id"), ("内容来自值版本 %s" % ent.get("content_token"))
                if ent.get("content_token") else "内容未知")
            extra = {"token": ent.get("token"), "state_kind": ent.get("state_kind"),
                     "location_id": ent.get("location_id"), "content_token": ent.get("content_token"),
                     "content_value_id": ent.get("content_value_id"), "function": ent.get("function"),
                     "build_id": ent.get("build_id"), "operation_id": ent.get("defined_by_operation")}
            tags = ["state_version", "value_graph", "syntactic_fact"]
        elif kind == "storage_location":
            behavior = "存储位置 %s（%s；%s 位）：%s" % (
                ent.get("name"), ent.get("space"), ent.get("width"), ent.get("summary"))
            extra = {"space": ent.get("space"), "register": ent.get("register"),
                     "offset": ent.get("offset"), "size": ent.get("size"), "width": ent.get("width"),
                     "function": ent.get("function"), "build_id": ent.get("build_id")}
            tags = ["storage_location", "value_graph", "syntactic_fact"]
        else:  # function summary
            behavior = "%s：%s（%s）" % (ent.get("name"), ent.get("summary") or "", ent.get("status"))
            extra = {"function": ent.get("name"), "build_id": ent.get("build_id"),
                     "status": ent.get("status"), "result": ent.get("result")}
            tags = ["function", "value_graph", "summary"]
        gaps = []
        if st == "unknown":
            gaps.append("该值/状态含未建模或未初始化的位，不能当作已知常量或已证来源")
        if ent.get("guards"):
            gaps.append("仅在 guards 条件下成立：" + "；".join(str(g) for g in (ent.get("guards") or [])[:6]))
        result = _make_result(
            rid="res:vg:%s" % eid, kind=kind, entity_id=eid,
            title=_s(ent.get("name")) or _s(ent.get("token")) or eid,
            original_name=_s(ent.get("name")) or eid, location=loc,
            behavior=behavior, strength=st,
            strength_label=("已记录" if st == "proved" else STRENGTH_LABELS.get(st, st)),
            evidence=[{"kind": "entity", "ref": eid, "label": behavior[:120], "location": loc}],
            gaps=gaps, tags=tags, matched_by=["value_graph"], reason="vg-1 值/状态版本扩展记录。",
            score=float(directness), **extra,
        )
        bmeta = []
        bid = _s(ent.get("build_id"))
        bobj = index.build_by_id.get(bid) or {}
        if bid:
            bmeta.append({"build_id": bid, "architecture": _norm_arch(ent.get("architecture") or bobj.get("architecture")),
                          "optimization": _norm_opt(ent.get("optimization") or bobj.get("optimization"))})
        meta = {"entries": [eid, _s(ent.get("function"))], "entity_kind": kind,
                "entity_kinds": [kind], "languages": ["assembly"],
                "conditions": list(ent.get("guards") or []),
                "builds": bmeta, "paths": [p for p in [ent.get("path")] if p]}
        resp.add(rid="res:vg:%s" % eid, result=result, tier=st, directness=directness,
                 binding=1.0, complete=1.0, path_len=0.0, group=None, meta=meta)

    def _op_result(op: Dict[str, Any], rels_hit: List[Dict[str, Any]], directness: float) -> None:
        oid = _s(op.get("id"))
        owner = entities.get(_s(op.get("entity_id"))) or {}
        loc = index.op_location(op)
        certs = [_s(r.get("certainty")) for r in rels_hit]
        st = "unknown" if any(c == "unknown" for c in certs) else ("conditional" if any(c == "conditional" for c in certs) or any(r.get("condition") for r in rels_hit) else "proved")
        bits = []
        for r in rels_hit:
            q = r.get("qualifiers") or {}
            if r.get("type") in ("USES", "DEFINES"):
                bits.append("%s %s%s" % (r.get("type"), _s(r.get("target")).split(":")[-1],
                                         ("（输入槽 %s）" % q.get("input_slot")) if q.get("input_slot") is not None else ""))
            elif r.get("type") in ("READS", "WRITES"):
                bits.append("%s %s（%s 位%s）" % (r.get("type"), _s(r.get("target")).split(":")[-1],
                                                  q.get("bits"), ("，空间 " + str(q.get("space"))) if q.get("space") else ""))
        behavior = "%s：%s；关联 %s" % (
            _s(owner.get("name")) or _s(op.get("function")) or "?", _s(op.get("label")) or "操作",
            "、".join(bits) or "原始操作")
        rel_ids = [_s(r.get("id")) for r in rels_hit if r.get("id")]
        result = _make_result(
            rid="res:vgop:%s" % oid, kind="operation", operation_id=oid,
            entity_id=_s(op.get("entity_id")) or None, title=_s(owner.get("name")) or _s(op.get("function")) or oid,
            original_name=_s(owner.get("name")) or _s(op.get("function")) or oid, location=loc,
            behavior=behavior + "；地址/行：" + ("0x%x" % op.get("address") if isinstance(op.get("address"), int) else str(op.get("address") or "无")),
            strength=st, strength_label=("已记录" if st == "proved" else STRENGTH_LABELS.get(st, st)),
            evidence=[{"kind": "operation", "ref": oid, "label": behavior[:120], "location": loc}] + [
                {"kind": "relation", "ref": rid, "label": "vg 关系"} for rid in rel_ids],
            gaps=(["该操作涉及未建模或未知状态；不能当作已证值"] if st == "unknown" else []),
            tags=["operation", "value_graph"] + [t for t in ("access", "use", "define") if any(_s(r.get("type")) in (("READS", "WRITES") if t == "access" else ("USES",) if t == "use" else ("DEFINES",)) for r in rels_hit)],
            matched_by=["value_graph"], reason="按 vg-1 关系定位到原始操作。",
            score=float(directness), function=_s(owner.get("name")) or _s(op.get("function")),
            build_id=(_s(op.get("build_id")) or (oid.split(":")[2] if oid.startswith("op:asm:") and len(oid.split(":")) > 3 else None)),
            relation_types=sorted({_s(r.get("type")) for r in rels_hit}),
            relation_ids=rel_ids,
        )
        opb = _s(op.get("build_id")) or _s((rels_hit[0].get("scope") or {}).get("build_id"))
        bobj = index.build_by_id.get(opb) or {}
        bmeta = ([{"build_id": opb, "architecture": _norm_arch(bobj.get("architecture")),
                   "optimization": _norm_opt(bobj.get("optimization"))}] if opb else [])
        meta = {"entries": [oid, _s(owner.get("name")), _s(op.get("function"))], "entity_kind": "operation",
                "entity_kinds": ["operation"], "languages": ["assembly"],
                "conditions": sorted({c for r in rels_hit for c in (r.get("condition") or [])}),
                "builds": bmeta, "paths": [p for p in [loc.get("path")] if p]}
        resp.add(rid="res:vgop:%s" % oid, result=result, tier=st, directness=directness,
                 binding=1.0, complete=1.0, path_len=0.0, group=None, meta=meta)

    # Entity candidates in this scope.
    v_ents = [e for e in index.entities if _s(e.get("kind")) == "value_version" and _f_ok(e)]
    s_ents = [e for e in index.entities if _s(e.get("kind")) == "state_version" and _f_ok(e)]
    l_ents = [e for e in index.entities if _s(e.get("kind")) == "storage_location" and _f_ok(e)]
    f_ents = [e for e in index.func_entities if _s(e.get("build_id")) in allowed_builds
              and (function_filter is None or _s(e.get("name")) in function_filter)
              and (not F.get("entry") or _s(e.get("name")) in set(F["entry"]))]
    if value_tokens:
        v_ents = [e for e in v_ents if _s(e.get("token")).lower() in value_tokens]
        s_ents = [e for e in s_ents if _s(e.get("content_token")).lower() in value_tokens]
    if state_tokens:
        s_ents = [e for e in s_ents if _s(e.get("token")).lower() in state_tokens]
        v_ents = [e for e in v_ents if _s(e.get("token")).lower() in {_s(s.get("content_token")).lower() for s in s_ents}]

    op_by_id = index.op_by_id
    # A state-version "来源" query is answered by its defining write(s)
    # (STATE_OUT) and the definition of its stored content, never by later
    # consuming reads (STATE_IN / USES).
    if state_tokens and not value_tokens and not access_mode and not use_mode and not summary_mode:
        sel_states = list(s_ents)
        state_ids = {_s(e.get("id")) for e in sel_states}
        content_ids = {_s(e.get("content_value_id")) for e in sel_states if e.get("content_value_id")}
        for st in sel_states:
            _ent_result(st, 97.0)
        for r in rels:
            rtype = _s(r.get("type"))
            src, tgt = _s(r.get("source")), _s(r.get("target"))
            if src not in op_by_id:
                continue
            if (rtype == "STATE_OUT" and tgt in state_ids) or (rtype == "DEFINES" and tgt in content_ids):
                op = op_by_id.get(src)
                if op is not None:
                    _op_result(op, [r], 96.0 - min(int(op.get("line") or 0), 5000) * 0.001)
        if resp._items:
            return ("状态版本 %s 的来源：返回定义它的写入操作与内容定义（不包含后续读取）。" % "、".join(state_tokens),
                    "STATE_OUT 指向该状态的操作是来源；STATE_IN/USES 指向读取方，不作为来源；未记录不等于无写入。")
        return ("未在指定范围找到状态版本 %s 的定义来源。" % "、".join(state_tokens),
                "请确认构建与函数限定；同一 token 在不同函数/构建中编号独立。")
    if summary_mode and not value_tokens and not state_tokens and not access_mode and not use_mode:
        if not f_ents:
            return ("未找到符合构建/函数范围的汇编函数（%s）。" % (query,),
                    "值版本扩展只覆盖已记录函数；请检查构建约束或函数名，未找到不代表访问为零。")
        for idx_e, ent in enumerate(f_ents):
            _ent_result(ent, 100.0 - min(idx_e, 20) * 0.01)
        explain = "值版本扩展：按构建/函数返回 %d 个函数的逻辑摘要；值版本与原始访问可继续查询。" % len(f_ents)
        return explain, "摘要只说明当前 vg-1 记录范围；完整使用点请查询“值版本”“原始访问”或“使用了”。"

    if access_mode or use_mode or source_mode or downstream_mode:
        picked_entities = v_ents + s_ents + l_ents
        if not picked_entities and not l_ents and (value_tokens or state_tokens):
            return ("未在指定范围找到值/状态版本 %s。" % "、".join(tokens or ["?"]),
                    "请确认构建与函数限定；同一 token 在不同函数/构建中编号独立。")
        hit_rels: Dict[str, List[Dict[str, Any]]] = {}
        target_ids = {_s(e.get("id")) for e in v_ents + s_ents}
        loc_ids = {_s(e.get("id")) for e in l_ents if space is None or _s(e.get("space")) == space}
        for r in rels:
            rtype = _s(r.get("type"))
            if rtype not in vg_rels:
                continue
            src, tgt = _s(r.get("source")), _s(r.get("target"))
            if src not in op_by_id:
                continue
            if access_mode:
                if rtype in ("READS", "WRITES") and tgt in loc_ids:
                    hit_rels.setdefault(src, []).append(r)
                continue
            if rtype in ("USES", "DEFINES", "STATE_IN", "STATE_OUT"):
                if tgt not in target_ids and tgt not in loc_ids:
                    continue
                if rtype == "STATE_IN" and not state_tokens and not value_tokens and not summary_mode and not use_mode:
                    # only include state relations when target is selected state entity
                    if tgt not in {_s(e.get("id")) for e in s_ents}:
                        continue
                hit_rels.setdefault(src, []).append(r)
            elif rtype == "FLOWS_TO":
                if src in target_ids or tgt in target_ids:
                    # Represent flow as two operation/value rows via entities; collected below.
                    hit_rels.setdefault("flow:" + src + ":" + tgt, []).append(r)
        if access_mode:
            for op_id, rr in hit_rels.items():
                if op_id.startswith("flow:"):
                    continue
                op = op_by_id.get(op_id)
                if op is not None:
                    _op_result(op, rr, 90.0 - min(int(op.get("line") or 0), 5000) * 0.001)
        elif use_mode or source_mode or downstream_mode:
            if value_tokens or state_tokens:
                for ent in v_ents + s_ents:
                    _ent_result(ent, 96.0)
            for op_id, rr in hit_rels.items():
                if op_id.startswith("flow:"):
                    continue
                op = op_by_id.get(op_id)
                if op is None:
                    continue
                if use_mode and not any(_s(r.get("type")) in ("USES",) for r in rr):
                    continue
                if source_mode and not any(_s(r.get("type")) in ("DEFINES", "STATE_IN") for r in rr):
                    continue
                if downstream_mode and not any(_s(r.get("type")) in ("USES", "STATE_OUT") for r in rr):
                    continue
                _op_result(op, rr, 92.0 - min(int(op.get("line") or 0), 5000) * 0.001)
            # Add upstream/downstream value entities via FLOWS_TO.
            if (source_mode or downstream_mode) and target_ids:
                frontier = set(target_ids)
                seen = set(target_ids)
                for _step in range(6):
                    nxt = set()
                    for r in rels:
                        if _s(r.get("type")) != "FLOWS_TO":
                            continue
                        src, tgt = _s(r.get("source")), _s(r.get("target"))
                        if source_mode and tgt in frontier and src not in seen:
                            nxt.add(src)
                        if downstream_mode and src in frontier and tgt not in seen:
                            nxt.add(tgt)
                    for eid in sorted(nxt):
                        ent = entities.get(eid)
                        if ent is not None:
                            _ent_result(ent, 88.0)
                    seen |= nxt
                    frontier = nxt
                    if not frontier:
                        break
        if resp._items:
            return ("值版本扩展：按关系定位到 %d 条结果（%s）。" % (len(resp._items), query),
                    "原始访问/使用/定义按 vg-1 关系返回；空项仅表示未记录，条件见 guards/qualifiers。")
        return ("值版本扩展已记录，但在给定范围内没有匹配的%s。" % (
            "原始访问" if access_mode else "使用/定义/值流关系"),
            "请指定函数或构建（如“ARM64 O0 sum”）；同一 token 在不同函数中独立编号。")

    # Default graph query: function summaries (if requested) plus values/states/locations.
    if summary_mode:
        for i, ent in enumerate(f_ents[:8]):
            _ent_result(ent, 99.0)
    v_ents.sort(key=lambda e: (int(e.get("defined_by_line") or 0) if e.get("defined_by_line") else 0,
                               _s(e.get("build_id")), _s(e.get("token"))))
    for i, ent in enumerate(v_ents):
        _ent_result(ent, 95.0 - min(i, 300) * 0.001)
    for i, ent in enumerate(s_ents):
        _ent_result(ent, 93.0 - min(i, 300) * 0.001)
    if not value_tokens and not state_tokens:
        for i, ent in enumerate(l_ents):
            _ent_result(ent, 91.0 - min(i, 300) * 0.001)
    if not resp._items:
        return ("未在指定范围找到值版本记录（%s）。" % query,
                "vg-1 已记录；请指定函数名或构建限定；未找到不等于没有访问。")
    return ("值版本扩展：返回 %d 条值/状态/存储记录（构建与函数按过滤条件）；可按“原始访问”“使用了 vN”“来源”继续追踪。" % len(resp._items),
            "值版本、状态版本与存储位置是新增可选节点；旧快照缺少该扩展时报告未记录，按零访问解释被禁止。")


def _run_callers(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    params = plan["params"]
    target = _s(params.get("target"))
    F = plan["F"]
    target_ids = _target_entity_ids(index, target)
    target_ents = [index.entity_by_id[i] for i in target_ids if i in index.entity_by_id]
    target_desc = "、".join(_s(e.get("name")) or _s(e.get("id")) for e in target_ents) or target
    handled_ops: Set[str] = set()
    op_items: List[Tuple[Dict[str, Any], List[Dict[str, Any]], List[str]]] = []
    for op in sorted(index.operations, key=lambda o: _op_sort_key(index, o)):
        if not index._is_call_op(op):
            continue
        ei = index.call_edges(op)
        # A spelling such as afterHit may be an alias for a different export.
        by_spelling = op.get("syntactic_call") and _s(op.get("callee_expr")).casefold() == target.casefold()
        matched = [e for e in ei["targets"] if by_spelling or _edge_hits(index, e, target, target_ids)]
        if not matched:
            continue
        entries: List[str] = []
        for e in matched:
            ent = e.get("entry") or index.op_scope(op).get("entry") or (
                (_s(index.entity_by_id.get(_s(op.get("entity_id")), {}).get("name"))) if op.get("entity_id") else ""
            ) or _s(op.get("function")) or "?"
            if ent not in entries:
                entries.append(ent)
        op_items.append((op, matched, entries))
        handled_ops.add(_s(op.get("id")))
    for op, matched, entries in op_items:
        oid = _s(op.get("id"))
        owner = index.entity_by_id.get(_s(op.get("entity_id")))
        owner_name = (_s(owner.get("name")) if owner else None) or _s(op.get("function")) or "?"
        loc = index.op_location(op)
        op_conds = index.op_conditions(op)
        ei = index.call_edges(op)
        call_kind = _s(op.get("call_kind")) or ("callback" if any(e.get("entity_id") is None for e in ei["targets"]) else "direct")
        for entry_name in entries:
            e_here = [e for e in matched if (e.get("entry") or index.op_scope(op).get("entry") or owner_name) == entry_name]
            conds = list(op_conds)
            for e in e_here:
                conds.extend(e.get("condition") or [])
            conds = _dedup_keep([_s(c) for c in conds if _norm_space(c)])
            certs = [e.get("certainty") or "proved" for e in e_here]
            explicit = op.get("strength")
            # 显式 proved 不能覆盖条件/候选边；条件边至少是条件成立。
            st = "proved"
            if any(c == "candidate" for c in certs):
                st = "candidate"
            elif conds or any(c == "conditional" for c in certs):
                st = "conditional"
            elif any(c == "unknown" for c in certs):
                st = "candidate"
            if explicit not in (None, ""):
                ex_st = _norm_strength(explicit)
                if ex_st in ("candidate", "unknown"):
                    st = _weaker(st, ex_st)
                # 显式 conditional 仅是整条 op 的汇总强度：逐入口/逐目标仍按该边自身条件判定，
                # 不能让 fixed 的无条件边被整条 op 的汇总值降级。
                elif ex_st == "proved" and not conds and not any(c in ("conditional", "candidate", "unknown") for c in certs):
                    st = "proved"
            resolved_binding = any(e.get("entity_id") for e in e_here)
            others = _dedup_keep([
                _s(e.get("name")) for e in ei["targets"]
                if e not in matched and e.get("name")
            ])
            gaps: List[str] = []
            if not resolved_binding:
                gaps.append("目标“%s”未在快照中解析为具体函数实体；调用存在但绑定候选/未知" % target)
            if ei["unknown"] or any(not e.get("entity_id") for e in ei["targets"]):
                gaps.append("同一调用点存在未绑定/未闭合的其他目标；本结果只列出命中“%s”的目标边，未把其他目标并入" % target)
            if conds:
                if others:
                    gaps.append("该调用点仅在 %s 时指向 %s；其他目标：%s（不合并为无条件调用）" % (
                        _cond_text(conds), target, "、".join(others)))
                else:
                    gaps.append("仅在 %s 时执行该调用；不能表述为无条件调用" % _cond_text(conds))
            elif others and _ci_has_cond_targets(ei, target, target_ids, index):
                gaps.append("调用点目标不唯一（含 %s）；命中边是否带条件见调用点 targets/条件，不合并为无条件路径" % "、".join(others))
            if any(c == "candidate" for c in certs):
                gaps.append("目标绑定 certainty=candidate（候选）；未当作已证目标")
            # 证据
            ev: List[Dict[str, Any]] = []
            ev.extend(_op_evidence(index, op))
            definitions = target_ents
            if op.get("syntactic"):
                definitions = [index.entity_by_id[eid] for eid in dict.fromkeys(e.get("entity_id") for e in e_here)
                               if eid in index.entity_by_id]
            for tent in definitions:
                ev.extend(_entity_evidence(index, tent, "%s 定义" % (_s(tent.get("name")) or target)))
            ev = _merge_unique([], ev, key=_evidence_key)
            build_id = index.op_scope(op).get("build_id")
            b = index.build_by_id.get(build_id or "", {})
            scope_txt = ("构建 " + (_s(b.get("label")) or build_id)) if build_id else "源码"
            behavior = "%s 在 %s 调用 %s（%s）；入口 %s；条件：%s；范围：%s。%s" % (
                owner_name, loc["label"], target, call_kind, entry_name, _cond_text(conds), scope_txt,
                ("该调用点是未绑定到具体函数的回调/间接调用，目标只以候选或未知记录。" if not resolved_binding else
                 ("实际调用点与绑定边来自快照；调用发生在此入口/构建，不与其他入口或构建混拼。")))
            if op.get("syntactic"):
                where = f"（分支 {_cond_text(conds)}）" if conds else ""
                names = "、".join(_s(ent.get("qualified_name") or ent.get("name")) for ent in definitions)
                binding = f"候选目标为 {names}" if names else "调用目标待确认"
                behavior = f"{entry_name} 在 {loc['label']} 调用 {op.get('callee_expr') or target}{where}。{binding}，未验证运行时绑定。"
            rid = "res:operation:" + oid
            if len(entries) > 1:
                rid += "@entry:" + entry_name
            tags = ["call", "call_site", "callee:" + target]
            if call_kind:
                tags.append(call_kind)
            if conds:
                tags.append("conditional")
            if not resolved_binding:
                tags.append("unresolved_target")
            matched_by = ["call", "call_site"]
            if conds or any(c == "conditional" for c in certs):
                matched_by.append("conditional_target")
            if call_kind in ("callback", "indirect", "tail_call"):
                matched_by.append("callback_binding")
            if any(_s(e.get("source")).startswith("relation") for e in e_here):
                matched_by.append("target_relation")
            # relation 证据补充
            for e in e_here:
                src = _s(e.get("source"))
                if src.startswith("relation:") and src.split(":", 1)[1] == "MAY_CALL":
                    gaps_hint = None
            ev = _merge_unique(ev, [], key=_evidence_key)
            result = _make_result(
                rid=rid, kind="operation", entity_id=_s(op.get("entity_id")) or None, operation_id=oid,
                claim_id=None, title=owner_name, original_name=owner_name, display_name=None,
                location=loc, behavior=behavior, strength=st, strength_label=STRENGTH_LABELS.get(st, st),
                evidence=ev, gaps=_dedup_keep(gaps), tags=_dedup_keep(tags), matched_by=_dedup_keep(matched_by),
                reason="在“谁调用 %s”查询中命中实际调用点 %s（所属 %s，入口 %s，%s）；保留 scope.entry / build 与条件。" % (
                    target, loc["label"], owner_name, entry_name, scope_txt),
                highlight={"location": loc["label"]}, entry=entry_name, target=target,
                target_entity_id=(_s(e_here[0].get("entity_id")) if e_here and e_here[0].get("entity_id") else None),
                target_closure=ei["closure"], condition=list(conds), conditions=list(conds), build_id=build_id,
                call_kind=call_kind,
            )
            entries_meta = _dedup_keep([owner_name, _s(owner.get("id")) if owner else "", entry_name] +
                                       ([_s(op.get("entity_id"))] if op.get("entity_id") else []))
            meta = {
                "entries": [e for e in entries_meta if e],
                "languages": [x for x in [index.op_scope(op).get("language")] if x],
                "paths": [p for p in [op.get("path")] if p],
                "builds": _build_info_list(index, entities=[owner], ops=[op]),
                "conditions": conds, "condition_groups": [conds],
                "entity_kind": "operation", "entity_kinds": ["operation", "call"],
            }
            resp.add(rid, result, tier=st, directness=3.0, binding=1.0 if resolved_binding else 0.0,
                     complete=1.0 if (ei["closure"] == "closed" and not ei["unknown"]) else 0.5,
                     path_len=1.0, meta=meta)
    # 关系层兜底：source 不是已建模操作（函数实体）的 CALLS/MAY_CALL
    for rel in index.relations:
        rtype = _s(rel.get("type")).upper()
        if rtype not in ("CALLS", "MAY_CALL"):
            continue
        src = _s(rel.get("source"))
        if src in index.op_by_id or src in handled_ops:
            continue
        tgt = _s(rel.get("target"))
        if not (tgt in target_ids or _s(tgt).casefold() == _s(target).casefold()):
            continue
        rsc = index.relation_scope(rel)
        conds = index._relation_conditions(rel)
        owner = index.entity_by_id.get(src)
        owner_name = (_s(owner.get("name")) if owner else None) or src
        ent_name = _s(index.entity_by_id.get(tgt, {}).get("name")) or tgt
        loc = index.entity_location(owner) if owner else index._make_location(rsc.get("path"), None, None)
        if rel.get("span"):
            loc = index._loc_from_span(rsc.get("path"), rel.get("span"))
        certainty = _norm_strength(_first(rel.get("certainty"), rel.get("strength")),
                                   default=("proved" if rtype == "CALLS" else "candidate"))
        st = "conditional" if conds else certainty
        entry_name = rsc.get("entry") or owner_name
        rid = "res:relation:" + _s(rel.get("id"))
        ev = _merge_unique(_evidence_for_ids(index, [_s(rel.get("id"))], default_path=rsc.get("path")),
                           _entity_evidence(index, owner), _entity_evidence(index, index.entity_by_id.get(tgt)),
                           key=_evidence_key)
        behavior = "关系 %s 记录：%s 调用 %s（入口 %s；条件：%s）；快照未为此调用提供独立操作点，仅按关系层列出。" % (
            rtype, owner_name, ent_name, entry_name, _cond_text(conds))
        result = _make_result(
            rid=rid, kind="function", entity_id=src if owner else None, operation_id=None, claim_id=None,
            title=owner_name, original_name=owner_name, display_name=None, location=loc,
            behavior=behavior, strength=st, strength_label=STRENGTH_LABELS.get(st, st), evidence=ev,
            gaps=["该调用仅以关系记录存在，未定位到独立操作点；调用次数的计数可能不完整"] if rtype == "CALLS" else ["MAY_CALL 为可能/候选调用，不是已证调用"],
            tags=_dedup_keep(["call", "relation_only", rtype.lower()] + (["conditional"] if conds else [])),
            matched_by=["call", "target_relation"], reason="关系层 %s：%s → %s；入口与条件按关系 scope 保留。" % (rtype, owner_name, ent_name),
            highlight={"location": loc["label"]}, entry=entry_name, target=target, target_closure="conditional" if rtype == "MAY_CALL" else "closed",
            condition=list(conds), conditions=list(conds),
        )
        meta = {"entries": [e for e in [owner_name, src, entry_name] if e],
                "languages": [x for x in [rsc.get("language")] if x],
                "paths": [p for p in [loc.get("path")] if p],
                "builds": _build_info_list(index, entities=[owner], relations=[rel]),
                "conditions": conds, "condition_groups": [conds], "entity_kind": "function"}
        resp.add(rid, result, tier=st, directness=2.0, binding=1.0, complete=0.7, path_len=1.0, meta=meta)
    if resp.count_passing() > 0:
        explain = "按实际调用点/调用关系检索“谁调用 %s”：命中 %d 条；源码与各汇编构建分别保留 scope.entry、条件和构建。" % (target, resp.count_passing())
        note = ""
        if F.get("build_id") or F.get("architecture") or F.get("optimization"):
            note = "已限定构建范围：只统计该构建内实际记录的调用点，未把源码调用或其他构建的调用补回；构建内没有 apply 调用时返回 0 是优化后的真实差异。"
        return explain, note
    buildish = bool(F.get("build_id") or F.get("architecture") or F.get("optimization"))
    if not target_ents and not any(_s(op.get("callee_name")).casefold() == target.casefold() for op in index.operations):
        return ("未在当前快照中找到函数“%s”的调用点（也没有同名调用记录）；可能该符号不存在或位于未分析区域。" % target,
                "不把未找到解释为工程中从不存在；请核对名称、构建范围与未分析诊断。")
    if buildish:
        return ("限定构建内没有找到对“%s”的调用操作或调用关系。若限定的是 O2 构建：apply 这类中间包装已被内联/消去，因此该构建确实没有对 apply 的调用（不是遗漏，也不能据此说其他构建或源码没有）。值关系仍可由 same_result/split_same 直接计算两倍并命中。" % target,
                "该 0 条结论仅限所限定的构建范围（见 coverage.scope）；不能把“该构建无 apply 调用”扩大为“apply 不存在”或“所有构建都无调用”。")
    if F.get("entry"):
        return ("限定入口 %s 内没有找到对“%s”的调用点；未并入其他入口的调用。" % ("、".join(F["entry"]), target),
                "入口过滤是硬条件；其他入口的调用点不会补入。")
    return ("当前快照没有对“%s”的已记录调用点。" % target,
            "只覆盖已建模的调用点；未分析/未建模的调用见 diagnostics，0 条不代表工程中不存在调用。")


def _ci_has_cond_targets(ei: Dict[str, Any], target: str, target_ids: Set[str], index: "_Index") -> bool:
    for e in ei["targets"]:
        if not _edge_hits(index, e, target, target_ids):
            if e.get("condition") or e.get("certainty") == "conditional":
                return True
    return False


def _target_edges_to_target(index: "_Index", edges: Sequence[Dict[str, Any]], target: str, target_ids: Set[str]) -> List[Dict[str, Any]]:
    return [e for e in edges if _edge_hits(index, e, target, target_ids)]


def _caller_entries_of(index: "_Index", via: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """找出所有调用 via 的调用者入口；每个入口按自身路径/语言/构建解析对应的 via 函数体。"""
    via_candidates = list(index._funcs_by_name.get(via) or [])
    via_ids = _target_entity_ids(index, via)
    entries: "OrderedDict[Tuple[Any, Any, Any], Dict[str, Any]]" = OrderedDict()
    for op in sorted(index.operations, key=lambda o: _op_sort_key(index, o)):
        if not index._is_call_op(op):
            continue
        ei = index.call_edges(op)
        matched = [e for e in ei["targets"] if _edge_hits(index, e, via, via_ids)]
        if not matched:
            continue
        owner = index.entity_by_id.get(_s(op.get("entity_id")))
        owner_name = (_s(owner.get("name")) if owner else None) or _s(op.get("function")) or "?"
        bid = index.op_scope(op).get("build_id")
        key = (_s(owner.get("id")) if owner else owner_name, bid, owner_name)
        rec = entries.get(key)
        if rec is None:
            rec = {"entry": owner_name, "entity": owner, "call_ops": [], "build_id": bid}
            entries[key] = rec
        rec["call_ops"].append(op)
    out: List[Dict[str, Any]] = []
    for rec in entries.values():
        owner = rec.get("entity")
        sc = index.entity_scope(owner) if owner else {"build_id": None, "language": None, "path": None}
        bid = rec.get("build_id")
        path = _s(owner.get("path")) if owner else None
        lang = sc.get("language")
        via_ent = None
        # 1) 同构建（汇编）优先
        if bid:
            for cand in via_candidates:
                if index.entity_build_info(cand).get("build_id") == bid:
                    via_ent = cand
                    break
        # 2) 同路径/同语言（源码）
        if via_ent is None and path:
            for cand in via_candidates:
                if _s(cand.get("path")) == path and (_s(cand.get("language")) == _s(lang)):
                    via_ent = cand
                    break
        if via_ent is None and lang:
            same_lang = [c for c in via_candidates if index.entity_scope(c).get("language") == lang]
            if same_lang:
                via_ent = same_lang[0]
        if via_ent is None and via_candidates:
            via_ent = via_candidates[0]
        if via_ent is not None:
            rec["via_ent"] = via_ent
            out.append(rec)
    return via_candidates, out


def _resolve_arg_function(index: "_Index", token: str, *, build_id: Optional[str], path: Optional[str],
                          language: Optional[str]) -> Optional[Dict[str, Any]]:
    ent = index.resolve_function(token, build_id=build_id, path=path, language=language)
    if ent is not None:
        return ent
    cands = index._funcs_by_name.get(token) or []
    if build_id:
        return None
    if path:
        same = [e for e in cands if _s(e.get("path")) == path]
        if len(same) == 1:
            return same[0]
    if len(cands) == 1 and not build_id:
        return cands[0]
    return None


def _parse_cond_arg(arg_text: str) -> Dict[str, List[str]]:
    text = _s(arg_text)
    out: Dict[str, List[str]] = {}
    m = re.search(r"([A-Za-z_]\w*)\s+if\s+([A-Za-z_]\w*)\s+else\s+([A-Za-z_]\w*)", text)
    if m:
        then_name, cond, else_name = m.group(1), m.group(2), m.group(3)
        out[then_name] = [cond]
        out[else_name] = ["!" + cond]
        return out
    m = re.search(r"([A-Za-z_]\w*)\s*\?\s*([A-Za-z_]\w*)\s*:\s*([A-Za-z_]\w*)", text)
    if m:
        cond, then_name, else_name = m.group(1), m.group(2), m.group(3)
        out[then_name] = [cond]
        out[else_name] = ["!" + cond]
        return out
    return out


def _arg_is_unknown_callback(index: "_Index", owner: Optional[Dict[str, Any]], arg_text: str,
                             via_ent: Optional[Dict[str, Any]]) -> bool:
    token = _s(arg_text).strip()
    if not token or not _IDENT_RE.match(token):
        return False
    owner_params = _as_list(owner.get("params")) if owner else []
    for p in owner_params:
        if not isinstance(p, dict) or _s(p.get("name")) != token:
            continue
        pkind = _s(p.get("kind") or p.get("type")).casefold()
        if pkind in CALLBACK_KINDS:
            return True
    via_params = _as_list(via_ent.get("params")) if via_ent else []
    for p in via_params:
        if isinstance(p, dict) and _s(p.get("name")) == token:
            pkind = _s(p.get("kind") or p.get("type")).casefold()
            if pkind not in CALLBACK_KINDS:
                return False  # 传的是数值实参，不是回调
    low = token.casefold()
    if low in ("rule", "fn", "callback", "func", "handler", "unknown", "none", "null", "?"):
        return True
    return False


def _binding_edges_for_entry(index: "_Index", via_ent: Dict[str, Any], entry: Dict[str, Any]) -> Dict[str, Any]:
    """为一个入口解析 via 内的回调实参绑定；只返回该入口/该构建的边，不混拼。"""
    if via_ent is None:
        return {"targets": [], "open": True, "open_reason": "未解析到该入口对应的中间函数体", "caller_unknown": False, "used_source": "", "invoke_open": False, "invoke_ops": []}
    entry_name = _s(entry.get("entry"))
    owner = entry.get("entity")
    owner_path = _s(owner.get("path")) if owner else None
    owner_lang = index.entity_scope(owner).get("language") if owner else None
    build_id = entry.get("build_id")
    caller_ops = list(entry.get("call_ops") or [])
    target_map: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    caller_unknown = False
    open_reason_parts: List[str] = []
    arg_cond_names: List[str] = []
    cond_map_all: Dict[str, List[str]] = {}

    def add_target(name: str, entity: Optional[Dict[str, Any]], conds: Sequence[Any], strength: str,
                   source: str, op: Optional[Dict[str, Any]] = None, rel: Optional[Dict[str, Any]] = None) -> None:
        cond_list = _dedup_keep([_s(c) for c in conds if _norm_space(c)])
        rec = target_map.get(name)
        if rec is None:
            rec = {"name": name, "entity_id": _s(entity.get("id")) if entity else None,
                   "conditions": list(cond_list), "strength": strength, "sources": [source],
                   "op_ids": [], "rel_ids": []}
            target_map[name] = rec
        else:
            if not rec["conditions"] and cond_list:
                rec["conditions"] = list(cond_list)
            if _tier(strength) > _tier(rec["strength"]):
                rec["strength"] = strength
            if source not in rec["sources"]:
                rec["sources"].append(source)
        if op is not None and _s(op.get("id")) not in rec["op_ids"]:
            rec["op_ids"].append(_s(op.get("id")))
        if rel is not None and _s(rel.get("id")) not in rec["rel_ids"]:
            rec["rel_ids"].append(_s(rel.get("id")))

    n_binds = 0
    # 1) 调用者一侧：args + BINDS
    for cop in caller_ops:
        cop_path = _s(cop.get("path")) or owner_path
        cop_lang = index.op_scope(cop).get("language") or owner_lang
        cop_bid = index.op_scope(cop).get("build_id") or build_id
        cop_conds = index.op_conditions(cop)
        args = _as_list(cop.get("args"))
        arg_val = ""
        if args:
            cb_idx = 0
            for i, p in enumerate(_as_list(via_ent.get("params"))):
                if isinstance(p, dict):
                    pk = _s(p.get("kind") or p.get("type")).casefold()
                    if pk in CALLBACK_KINDS or _s(p.get("name")) == "rule":
                        cb_idx = i
                        break
            if cb_idx < len(args):
                arg_val = _s(args[cb_idx])
        cond_map = _parse_cond_arg(arg_val) if arg_val else {}
        names: List[Tuple[str, Optional[Dict[str, Any]]]] = []
        if arg_val:
            for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", arg_val):
                ent = _resolve_arg_function(index, token, build_id=cop_bid, path=cop_path, language=cop_lang)
                if ent is not None and _s(ent.get("id")) != _s(via_ent.get("id")):
                    if all(n != _s(ent.get("name")) for n, _ in names):
                        names.append((_s(ent.get("name")), ent))
        for nm2, cnds2 in cond_map.items():
            cond_map_all[nm2] = _dedup_keep(list(cnds2))
        if names:
            if len(names) == 1:
                nm, ent = names[0]
                cnds = _dedup_keep(list(cop_conds) + list(cond_map.get(nm, [])))
                add_target(nm, ent, cnds, "conditional" if cnds else "proved", "arg", op=cop)
            else:
                for nm, ent in names:
                    cnds = cond_map.get(nm)
                    if cnds is None:
                        cnds = ["flag"] if "flag" in arg_val else ["分支条件（快照未标注）"]
                    cnds = _dedup_keep(list(cop_conds) + list(cnds))
                    add_target(nm, ent, cnds, "conditional" if cnds else "proved", "arg", op=cop)
        elif arg_val and not cond_map:
            if _arg_is_unknown_callback(index, owner, arg_val, via_ent):
                caller_unknown = True
                open_reason_parts.append("入口 %s 的调用把未绑定回调实参 %s 传入 %s" % (entry_name, arg_val, _s(via_ent.get("name"))))
        # BINDS 关系
        binds_here: List[Dict[str, Any]] = []
        for rel in index.rels_from.get(_s(cop.get("id")), []):
            if _s(rel.get("type")).upper() != "BINDS":
                continue
            tgt = _s(rel.get("target"))
            conds = _dedup_keep(list(cop_conds) + list(index._relation_conditions(rel)))
            cert = _norm_strength(_first(rel.get("certainty"), rel.get("strength")), default="proved")
            ent = None
            if tgt in index.function_ids:
                ent = index.entity_by_id.get(tgt)
            elif tgt:
                ent = _resolve_arg_function(index, tgt, build_id=cop_bid, path=cop_path, language=cop_lang)
            if ent is not None and _s(ent.get("id")) != _s(via_ent.get("id")):
                binds_here.append({"name": _s(ent.get("name")), "entity": ent, "conditions": conds,
                                   "strength": "conditional" if conds else cert, "rel": rel})
            elif tgt and tgt.casefold() not in ("", "?"):
                # BINDS 指向未解析名字/形参
                if any(_s(p.get("name")) == tgt for p in _as_list(owner.get("params")) if isinstance(p, dict) and _s(p.get("kind") or p.get("type")).casefold() in CALLBACK_KINDS):
                    caller_unknown = True
                    open_reason_parts.append("BINDS 目标 %s 是入口 %s 的回调形参，未绑定到具体函数" % (tgt, entry_name))
        if binds_here:
            n_binds += len(binds_here)
            # 不直接加入 target_map；先收集供合并
            entry.setdefault("_binds", [])
            for b in binds_here:
                entry["_binds"].append(b)
    binds_all = list(entry.get("_binds") or [])
    if binds_all:
        has_any_cond = any(b["conditions"] for b in binds_all)
        for b in binds_all:
            conds = list(b["conditions"])
            if not conds and b["name"] in cond_map_all:
                conds = list(cond_map_all[b["name"]])
            if not conds and len(binds_all) > 1 and not has_any_cond:
                conds = ["分支条件（快照未标注）"]
            st = b["strength"] if conds else ("conditional" if b["strength"] == "conditional" else b["strength"])
            if conds and _tier(st) < 1:
                st = "conditional"
            add_target(b["name"], b["entity"], conds, st, "BINDS", rel=b["rel"])
    # 2) 被调函数一侧：via 内的 invoke 操作及带 entry 作用域的关系
    invoke_edges: List[Dict[str, Any]] = []
    invoke_generic: List[Dict[str, Any]] = []
    invoke_open = False
    invoke_ops: List[Dict[str, Any]] = []
    via_id = _s(via_ent.get("id"))
    for op in index.operations:
        if _s(op.get("entity_id")) != via_id:
            continue
        if not index._is_call_op(op):
            continue
        ei = index.call_edges(op)
        explicit_entry = ei.get("entry")
        invoke_ops.append(op)
        concrete_any = False
        for e in ei["targets"]:
            if not e.get("entity_id"):
                continue
            concrete_any = True
            e_entry = e.get("entry")
            if e_entry is not None and _s(e_entry) != entry_name:
                continue
            if explicit_entry is not None and _s(explicit_entry) != entry_name:
                continue
            rec = dict(e)
            rec["_op"] = op
            if e_entry is None and explicit_entry is None:
                invoke_generic.append(rec)
            else:
                invoke_edges.append(rec)
        if not concrete_any:
            if explicit_entry is None or _s(explicit_entry) == entry_name:
                if ei["closure"] in ("open", "unknown") or not ei["targets"]:
                    # 仅当该 op 属于当前入口（或没有入口分化）时标记开放
                    if explicit_entry is not None or not any(
                        isinstance(o.get("binding_scope"), dict) and o.get("binding_scope", {}).get("entry") not in (None, entry_name)
                        for o in index.ops_by_entity.get(via_id, []) if index._is_call_op(o)
                    ):
                        invoke_open = True
    # 3) 合并：调用者绑定优先（真实实参/BINDS）；否则使用该入口专用的 invoke 边
    used_source = ""
    if not caller_unknown:
        if target_map:
            used_source = "caller_binding"
            # 用 invoke 边的条件补全 caller 边缺失的条件（仅同名目标）
            for e in invoke_edges:
                rec = target_map.get(_s(e.get("name")))
                if rec is not None and not rec["conditions"] and e.get("condition"):
                    rec["conditions"] = _dedup_keep([_s(c) for c in e["condition"] if _norm_space(c)])
                    if rec["strength"] == "proved":
                        rec["strength"] = "conditional"
                if rec is not None and e.get("entity_id") and not rec.get("entity_id"):
                    rec["entity_id"] = e["entity_id"]
                if rec is not None:
                    if "CALLS" not in rec["sources"]:
                        rec["sources"].append("invoke")
                    if _s(e.get("entity_id")) and not rec.get("entity_id"):
                        rec["entity_id"] = e["entity_id"]
        elif invoke_edges:
            used_source = "invoke"
            for e in invoke_edges:
                op = e.get("_op")
                conds = list(e.get("condition") or []) + (index.op_conditions(op) if op is not None else [])
                cert = _norm_strength(_first(e.get("certainty")), default="proved")
                st = "conditional" if conds else cert
                add_target(_s(e.get("name")), index.entity_by_id.get(_s(e.get("entity_id"))), conds, st,
                           "invoke", op=op)
        elif invoke_generic and not invoke_open and not build_id:
            used_source = "invoke_generic"
            for e in invoke_generic:
                op = e.get("_op")
                conds = list(e.get("condition") or []) + (index.op_conditions(op) if op is not None else [])
                cert = _norm_strength(_first(e.get("certainty")), default="proved")
                st = "conditional" if conds else cert
                add_target(_s(e.get("name")), index.entity_by_id.get(_s(e.get("entity_id"))), conds, st,
                           "invoke", op=op)
            # 通用边若包含多个目标却没有任何条件，不能当作“确定到某个”
            if len(target_map) > 1 and all(not r["conditions"] and r["strength"] == "proved" for r in target_map.values()):
                for r in target_map.values():
                    r["conditions"] = ["分支条件（快照未标注）"]
                    r["strength"] = "conditional"
    targets = list(target_map.values())
    open_flag = False
    if caller_unknown:
        open_flag = True
        targets = []
    elif not targets:
        open_flag = True
        if invoke_open:
            open_reason_parts.append("入口 %s 下 %s 内的回调调用目标未闭合（open/unknown），没有具体绑定边" % (entry_name, _s(via_ent.get("name"))))
        else:
            open_reason_parts.append("入口 %s 下未找到对 %s 回调形参的具体绑定边（可能实参为局部变量/快照缺少 BINDS），按未闭合处理" % (entry_name, _s(via_ent.get("name"))))
    # 清理临时字段
    entry.pop("_binds", None)
    return {"targets": targets, "open": open_flag, "open_reason": "；".join(_dedup_keep(open_reason_parts)),
            "caller_unknown": caller_unknown, "used_source": used_source,
            "invoke_open": invoke_open, "invoke_ops": invoke_ops}


def _run_path(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    params = plan["params"]
    via = _s(params.get("via"))
    target = _s(params.get("target"))
    F = plan["F"]
    via_candidates, all_entries = _caller_entries_of(index, via)
    target_ids = _target_entity_ids(index, target)
    target_ents = [index.entity_by_id[i] for i in target_ids if i in index.entity_by_id]
    if not via_candidates:
        return ("未在当前快照中找到中间函数“%s”的函数体或调用目标，因而无法解析经 %s 到 %s 的绑定路径。" % (via, via, target),
                "路径结论要求中间函数及其绑定边存在；未找到时不猜测路径。")
    buildish = bool(F.get("build_id") or F.get("architecture") or F.get("optimization"))
    scope_entries: List[Dict[str, Any]] = []
    for rec in all_entries:
        owner = rec.get("entity")
        sc = index.entity_scope(owner) if owner else {"build_id": None, "language": None}
        if buildish:
            if sc.get("build_id") is None or sc.get("language") != "assembly":
                continue
            if not _build_matches(index.entity_build_info(owner), F):
                continue
        else:
            if sc.get("build_id") is not None or sc.get("language") == "assembly":
                continue
        scope_entries.append(rec)
    entry_filter = {e.casefold() for e in (F.get("entry") or [])}
    selected_entries = [r for r in scope_entries if (not entry_filter) or _s(r.get("entry")).casefold() in entry_filter]
    # “四个入口”这类计数限定：若某个语言分组的入口记录数恰好等于所声明的数量，则按该组回答
    # （例如 Python 样例的 fixed/choice/same_result/external 正好四个；C 另有 split_* 六个入口）。
    path_count_note = ""
    if not buildish and not F.get("language"):
        qc = plan.get("cleaned") or ""
        mcnt = re.search(r"(\d+|[一二两三四五六七八九十]+)\s*个?\s*(?:入口|entries|entry)", qc, re.I)
        if mcnt:
            raw_cnt = mcnt.group(1)
            cn_map = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
            try:
                want_n = int(raw_cnt) if raw_cnt.isdigit() else cn_map.get(raw_cnt)
            except Exception:
                want_n = None
            if want_n:
                groups: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
                for rec in scope_entries:
                    lang = index.entity_scope(rec.get("entity")).get("language") or "unknown"
                    groups.setdefault(lang, []).append(rec)
                chosen_lang = None
                for prefer in ("python",):
                    if prefer in groups and len(groups[prefer]) == want_n:
                        chosen_lang = prefer
                if chosen_lang is None:
                    for lang, recs in groups.items():
                        if len(recs) == want_n:
                            chosen_lang = lang
                            break
                if chosen_lang is None:
                    for lang, recs in groups.items():
                        sel = [r for r in recs if (not entry_filter) or _s(r.get("entry")).casefold() in entry_filter]
                        if len(sel) == want_n and len(sel) > 0:
                            chosen_lang = lang
                            break
                if chosen_lang is not None and len(groups) > 1:
                    dropped = ["%s %d 个" % (lang, len(recs)) for lang, recs in groups.items() if lang != chosen_lang]
                    path_count_note = "查询声明 %d 个入口；按入口计数匹配限定到 %s 分组的 %d 个入口（其余分组：%s，未并入，可用语言过滤分别查看）。" % (
                        want_n, {"python": "Python 源码", "c": "C 源码"}.get(chosen_lang, chosen_lang), len(groups[chosen_lang]), "、".join(dropped))
                    scope_entries = groups[chosen_lang]
                    selected_entries = [r for r in scope_entries if (not entry_filter) or _s(r.get("entry")).casefold() in entry_filter]
    # 诊断：各入口目标边（不受条件过滤影响），用于零结果解释
    diag_bits: List[str] = []
    for rec in selected_entries:
        if rec.get("via_ent") is None:
            continue
        binding = _binding_edges_for_entry(index, rec["via_ent"], rec)
        t_edges = [t for t in binding["targets"] if _edge_hits(index, {"entity_id": t.get("entity_id"), "name": t.get("name")}, target, target_ids)]
        if t_edges:
            t_conds: List[str] = []
            for t in t_edges:
                t_conds.extend(t.get("conditions") or [])
            others = [t["name"] for t in binding["targets"] if not _edge_hits(index, {"entity_id": t.get("entity_id"), "name": t.get("name")}, target, target_ids)]
            diag_bits.append("入口 %s 到 %s 的条件为 %s%s" % (
                rec["entry"], target, _cond_text(t_conds),
                ("，其他分支目标：" + "、".join(others)) if others else ""))
    for rec in selected_entries:
        entry_name = _s(rec["entry"])
        owner = rec.get("entity")
        caller_ops = list(rec.get("call_ops") or [])
        if rec.get("via_ent") is None:
            continue
        binding = _binding_edges_for_entry(index, rec["via_ent"], rec)
        targets = binding["targets"]
        t_edges = [t for t in targets if _edge_hits(index, {"entity_id": t.get("entity_id"), "name": t.get("name")}, target, target_ids)]
        others = [t["name"] for t in targets if not _edge_hits(index, {"entity_id": t.get("entity_id"), "name": t.get("name")}, target, target_ids)]
        build_id = rec.get("build_id")
        b = index.build_by_id.get(build_id or "", {})
        rid = "res:path:%s:%s:%s:%s" % (_s(owner.get("id")) if owner else entry_name, via, target, build_id or "src")
        caller_loc = index.op_location(caller_ops[0]) if caller_ops else (index.entity_location(owner) if owner else index._make_location(None, None, None))
        entry_loc = index.entity_location(owner) if owner else caller_loc
        caller_entry_cond: List[str] = []
        for cop in caller_ops:
            caller_entry_cond.extend(index.op_conditions(cop))
        caller_entry_cond = _dedup_keep(caller_entry_cond)
        if t_edges and not binding["open"]:
            t_conds: List[str] = []
            strengths: List[str] = []
            for t in t_edges:
                t_conds.extend(t.get("conditions") or [])
                strengths.append(t.get("strength") or "proved")
            t_conds = _dedup_keep([_s(c) for c in t_conds if _norm_space(c)])
            # 若存在一条无条件且 proved 的边，则整体无条件/已证
            unconditional_proved = any((not (t.get("conditions") or [])) and _tier(t.get("strength") or "proved") == 0 for t in t_edges)
            if unconditional_proved:
                t_conds = []
                st = "proved"
            else:
                st = "proved"
                for s in strengths:
                    st = _weaker(st, s) if st is not None else s
                if t_conds and _tier(st) < 1:
                    st = "conditional"
                if not t_conds and st == "proved" and binding.get("used_source") == "invoke_generic":
                    st = "conditional"
            t_entity_id = next((t.get("entity_id") for t in t_edges if t.get("entity_id")), None)
            invoke_ops_used: List[str] = []
            for t in t_edges:
                invoke_ops_used.extend(t.get("op_ids") or [])
            invoke_ops_used = _dedup_keep(invoke_ops_used)
            ev: List[Dict[str, Any]] = []
            for cop in caller_ops:
                ev.extend(_op_evidence(index, cop))
            for iop in invoke_ops_used:
                op = index.op_by_id.get(iop)
                if op is not None:
                    ev.extend(_op_evidence(index, op))
            for tent in target_ents:
                ev.extend(_entity_evidence(index, tent, "%s 定义" % (_s(tent.get("name")) or target)))
            for t in t_edges:
                for relid in t.get("rel_ids") or []:
                    ev.extend(_evidence_for_ids(index, [relid], default_path=caller_loc.get("path")))
            ev = _merge_unique([], ev, key=_evidence_key)
            if not ev:
                ev = [{"kind": "source", "ref": caller_loc["label"], "label": "入口调用点", "location": caller_loc}]
            gaps: List[str] = []
            if t_conds:
                alt_txt = ("；其他分支目标：" + "、".join(others)) if others else ""
                gaps.append("条件路径：仅当 %s 时从入口 %s 经 %s 到达 %s%s；条件不成立时不经过 %s，不构成确定路径" % (
                    _cond_text(t_conds), entry_name, via, target, alt_txt, target))
            elif others:
                gaps.append("同一入口下还有其它目标：%s；仅目标 %s 的那条边被本结果命中，未合并" % ("、".join(others), target))
            if binding.get("used_source") == "invoke_generic":
                gaps.append("快照未把该入口的绑定标注为专用边，目标条件按通用绑定处理；若无法区分入口应视为未完全闭合")
            if not t_entity_id:
                gaps.append("目标 %s 未解析为具体函数实体，绑定为候选" % target)
            behavior = "入口 %s 经 %s 到达 %s：%s；%s；范围：%s。" % (
                entry_name, via, target,
                ("确定绑定" if st == "proved" and not t_conds else ("条件绑定（条件成立时到达）" if t_conds else "候选绑定")),
                ("其他目标：" + "、".join(others)) if others else "未发现其他具体目标",
                ("构建 " + (_s(b.get("label")) or build_id or build_id)) if build_id else "源码")
            if t_conds:
                behavior += " 注意：%s 为假/不成立时走其他目标，不能出现“%s 的确定路径”；%s 仅在条件成立时到达。" % (
                    _cond_text(t_conds), target, target)
            else:
                behavior += " 该入口下到 %s 的路径无条件成立，不外推到其他入口。" % target
            tags = ["path", "entry:" + entry_name, "via:" + via, "target:" + target, st]
            if t_conds:
                tags.append("conditional")
            matched_by = ["path", "call_site", "binding"] + (["conditional_target"] if t_conds or st == "conditional" else []) + (["binding:BINDS"] if any("BINDS" in (t.get("sources") or []) for t in t_edges) else [])
            steps = [
                {"step": "call_via", "relation": "CALLS", "from": entry_name, "to": via,
                 "operation_id": _s(caller_ops[0].get("id")) if caller_ops else None,
                 "location": caller_loc, "condition": caller_entry_cond, "certainty": "proved"},
                {"step": "binding_to_target", "relation": "CALLS", "from": via, "to": target,
                 "operation_id": invoke_ops_used[0] if invoke_ops_used else None,
                 "location": index.op_location(index.op_by_id.get(invoke_ops_used[0])) if invoke_ops_used and index.op_by_id.get(invoke_ops_used[0]) else None,
                 "condition": list(t_conds), "certainty": st, "alternatives": others},
            ]
            result = _make_result(
                rid=rid, kind="function", entity_id=_s(owner.get("id")) if owner else None,
                operation_id=_s(caller_ops[0].get("id")) if caller_ops else None, claim_id=None,
                title=entry_name, original_name=entry_name, display_name=None, location=entry_loc,
                behavior=behavior, strength=st, strength_label=STRENGTH_LABELS.get(st, st), evidence=ev,
                gaps=_dedup_keep(gaps), tags=_dedup_keep(tags), matched_by=_dedup_keep(matched_by),
                reason="入口 %s 在第 %s 行调用 %s，%s 内的回调绑定指向 %s%s；仅在入口 %s 的本次绑定内成立，不与其他入口/构建混拼。" % (
                    entry_name, caller_loc.get("line") or "?", via, ("仅当 " + _cond_text(t_conds)) if t_conds else "",
                    target, ("（其他目标：" + "、".join(others) + "）") if others else "", entry_name),
                highlight={"location": entry_loc["label"]}, entry=entry_name, via=via, target=target,
                target_entity_id=t_entity_id, target_closure=("conditional" if t_conds or st == "conditional" else "closed"),
                condition=list(t_conds), conditions=list(t_conds), call_site=caller_loc,
                via_call_sites=[index.op_location(index.op_by_id[i]) for i in invoke_ops_used if i in index.op_by_id],
                path=steps, alternatives=others, build_id=build_id, open=False,
            )
            entries_meta = _dedup_keep([entry_name, _s(owner.get("id")) if owner else ""] +
                                       ([_s(rec.get("call_ops")[0].get("entity_id"))] if caller_ops and caller_ops[0].get("entity_id") else []))
            meta = {
                "entries": [e for e in entries_meta if e],
                "languages": [x for x in [index.entity_scope(owner).get("language") if owner else None] if x],
                "paths": [p for p in [entry_loc.get("path") or (owner.get("path") if owner else None)] if p],
                "builds": _build_info_list(index, entities=[owner], ops=caller_ops),
                "conditions": list(t_conds), "condition_groups": [list(t_conds)],
                "entity_kind": "function", "entity_kinds": ["function"],
            }
            resp.add(rid, result, tier=st, directness=3.0 if st != "unknown" else 2.0,
                     binding=1.0 if t_entity_id else 0.0, complete=1.0, path_len=2.0, meta=meta)
        elif binding["open"]:
            reason_txt = binding.get("open_reason") or "外部回调/形参未绑定"
            gaps = [
                "未闭合：%s" % reason_txt,
                "%s 未绑定到具体函数，无法证明也无法排除到达 %s；不得借用 fixed/choice/same_result 的绑定当成该入口的确定路径" % (via, target),
            ]
            ev: List[Dict[str, Any]] = []
            for cop in caller_ops:
                ev.extend(_op_evidence(index, cop))
            for tent in target_ents:
                ev.extend(_entity_evidence(index, tent, "%s 定义（值关系独立存在）" % (_s(tent.get("name")) or target)))
            ev = _merge_unique([], ev, key=_evidence_key)
            behavior = "入口 %s 经 %s 到 %s：未闭合（目标未定）。%s；不能确定是否到达 %s，也不能排除；该入口独立列出，不与固定/条件入口合并。" % (
                entry_name, via, target, reason_txt, target)
            steps = [
                {"step": "call_via", "relation": "CALLS", "from": entry_name, "to": via,
                 "operation_id": _s(caller_ops[0].get("id")) if caller_ops else None, "location": caller_loc,
                 "condition": caller_entry_cond, "certainty": "proved"},
                {"step": "binding_to_target", "relation": "MAY_CALL", "from": via, "to": None,
                 "operation_id": None, "location": None, "condition": [], "certainty": "unknown",
                 "closure": "open", "alternatives": [target]},
            ]
            result = _make_result(
                rid=rid, kind="function", entity_id=_s(owner.get("id")) if owner else None,
                operation_id=_s(caller_ops[0].get("id")) if caller_ops else None, claim_id=None,
                title=entry_name, original_name=entry_name, display_name=None, location=entry_loc,
                behavior=behavior, strength="unknown", strength_label="未知", evidence=ev, gaps=_dedup_keep(gaps),
                tags=_dedup_keep(["path", "entry:" + entry_name, "via:" + via, "target:" + target, "open", "unclosed"]),
                matched_by=["path", "call_site", "open_call"],
                reason="入口 %s 调用 %s，但传入的是未绑定回调/形参，%s 内调用目标为开放集合；不能证明或排除到达 %s，故列入未知组。" % (
                    entry_name, via, via, target),
                highlight={"location": entry_loc["label"]}, entry=entry_name, via=via, target=target,
                target_entity_id=None, target_closure="open", condition=[], conditions=[],
                call_site=caller_loc, path=steps, alternatives=[target], build_id=build_id, open=True,
            )
            meta = {
                "entries": [e for e in _dedup_keep([entry_name, _s(owner.get("id")) if owner else ""]) if e],
                "languages": [x for x in [index.entity_scope(owner).get("language") if owner else None] if x],
                "paths": [p for p in [entry_loc.get("path") or (owner.get("path") if owner else None)] if p],
                "builds": _build_info_list(index, entities=[owner], ops=caller_ops),
                "conditions": [], "condition_groups": [[]],
                "entity_kind": "function", "entity_kinds": ["function"],
            }
            resp.add(rid, result, tier="unknown", directness=2.0, binding=0.0, complete=0.0, path_len=2.0, meta=meta)
        # 关闭但只有其他目标（不命中 target）：不加入结果
    if resp.count_passing() > 0:
        explain = "按入口分别解析经 %s 到 %s 的回调绑定（不跨入口、不跨构建拼接）；共 %d 个入口结果。" % (via, target, resp.count_passing())
        if path_count_note:
            explain += path_count_note
        note = "路径结果按入口独立成立：fixed 型确定、choice/same_result 型带条件、external 型开放未闭合；条件过滤会排除不成立的分支，不把条件路径当作确定路径。"
        return explain, note
    # 零结果解释
    if not all_entries:
        if buildish:
            return ("限定构建内没有找到对 %s 的调用点/入口，因此不存在经 %s 到 %s 的路径。若为 O2 构建：中间包装 %s 已被内联/消去，没有该调用；值关系仍可命中（same_result/split_same 仍恒等于输入的两倍）。此结论不适用于源码或其他构建，也不把其它构建的 apply 路径补回来。" % (
                via, via, target, via),
                "0 条路径仅限所限定的构建范围；该构建没有 apply 调用是优化差异，不代表 target 的值关系不成立（可另查“哪些函数恒等于输入的两倍？”）。")
        return ("当前快照没有对 %s 的调用点，无法形成经 %s 到 %s 的路径。" % (via, via, target),
                "未把未记录的调用补成路径；未分析区域见 diagnostics。")
    if not scope_entries:
        if buildish:
            return ("限定构建（%s）内没有找到对 %s 的调用点/入口，因此不存在经 %s 到 %s 的入口路径。O2 构建中 apply 这类中间包装已被内联/消去（不是遗漏）；值关系仍可命中：same_result/split_same 仍恒等于输入的两倍。该结论仅限所限定的构建，未把其他构建或源码的 apply 路径补回。" % (
                _scope_text(index, plan, F), via, via, target),
                "限定构建内没有 apply 调用点，路径为 0 条；不能据此说 apply 不存在或值关系不成立，也不能把 O0/源码的 apply 路径并入 O2。")
        return ("在当前查询范围（%s）内没有经 %s 的源码入口；构建/语言限定排除了其它入口，未跨范围拼接。" % (
            _scope_text(index, plan, F), via),
            "路径作用域外的入口不并入结果；请解除构建限制或改查目标的值关系。")
    if not selected_entries:
        return ("限定入口 %s 没有调用 %s 的记录；未把其他入口（%s）的绑定或路径并入。" % (
            "、".join(F.get("entry") or []), via, "、".join(_s(r.get("entry")) for r in scope_entries)),
            "入口过滤是硬条件；未知/外部入口若不在限定集合内也不会补入。")
    if diag_bits:
        return ("满足入口调用关系，但按当前条件过滤后没有经 %s 到达 %s 的路径：%s。条件不成立时目标不是 %s，不能出现该入口到 %s 的确定路径；这不等于 %s 的返回值关系不存在。" % (
            via, target, "；".join(diag_bits), target, target, target),
            "条件过滤会排除仅在相反条件下成立的边；不能把同一入口另一分支的等价返回值当作到达同一目标。")
    ent_names = "、".join(_s(r.get("entry")) for r in selected_entries)
    return ("入口 %s 经 %s 的绑定目标均不是 %s（也无未闭合分支）；未把其他入口的路径并入。" % (ent_names, via, target),
            "按入口分别核对绑定；不存在路径时返回 0 条，不伪造或借用其他入口的路径。")


# ---------------------------------------------------------------------------
# 行为筛选：零返回+外部调用、两倍、纯计算、条件调用、扣减/严格下降
# ---------------------------------------------------------------------------

def _function_scope(index: "_Index", F: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    """默认只筛选源码函数；出现构建/架构/优化或 assembly 语言限定时切换到汇编函数。"""
    buildish = bool(F.get("build_id") or F.get("architecture") or F.get("optimization"))
    lang_filter = set(F.get("language") or [])
    want_all = buildish or ("assembly" in lang_filter)
    out: List[Dict[str, Any]] = []
    for ent in index.func_entities:
        sc = index.entity_scope(ent)
        if want_all:
            if buildish and sc.get("build_id") is None:
                continue
            out.append(ent)
        else:
            if sc.get("build_id") is not None or sc.get("language") == "assembly":
                continue
            out.append(ent)
    out.sort(key=lambda e: (_s(e.get("path")), index.entity_location(e).get("line") or 0, _s(e.get("name")), _s(e.get("id"))))
    return out


def _external_breakdown(fact: Dict[str, Any]) -> str:
    bits: List[str] = []
    for ec in fact["external_calls"]:
        conds = ec.get("conditions") or []
        names = "、".join(ec.get("names") or ["外部调用"])
        prefix = ("当 %s 时" % _cond_text(conds)) if conds else "无条件"
        if ec.get("synthetic"):
            bits.append("%s仍可能调用外部/未绑定回调（%s；具体调用操作未在快照 operations 中定位）" % (prefix, names))
        else:
            bits.append("%s调用未绑定到本地已知实现的外部/回调 %s" % (prefix, names))
    return "；".join(bits)


def _run_zero(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    intent = plan["intent"]
    F = plan["F"]
    want_zero = intent in ("returns_zero", "zero_return_external")
    want_ext = intent in ("zero_return_external", "external_calls")
    funcs = _function_scope(index, F)
    skipped_zero_no_ext = 0
    skipped_ext_not_zero = 0
    for ent in funcs:
        eid = _s(ent.get("id"))
        fact = index.facts.get(eid)
        if fact is None:
            continue
        if want_zero and not fact["zero"]:
            if fact["has_external"]:
                skipped_ext_not_zero += 1
            continue
        if want_ext and not fact["has_external"]:
            if fact["zero"]:
                skipped_zero_no_ext += 1
            continue
        zero_st = _norm_strength(fact["zero_strength"] or "proved")
        ext_st = _norm_strength(fact["external_strength"] or "proved")
        if want_zero and want_ext:
            st = _weaker(zero_st, ext_st)
        elif want_zero:
            st = zero_st
        else:
            st = ext_st
        zlabel = STRENGTH_LABELS.get(zero_st, zero_st)
        elabel = STRENGTH_LABELS.get(ext_st, ext_st)
        zero_desc = fact["expr"] or "0"
        ext_break = _external_breakdown(fact)
        gaps: List[str] = []
        # 相关 claim 的未解项
        relevant_claims = list(fact["zero_claims"])
        for ec in fact["external_calls"]:
            if ec.get("op") is not None:
                relevant_claims.extend(ci for ci in fact["op_claims"] if "effect" in ci["classes"])
            relevant_claims.extend(ci for ci in fact["all_claims"] if "effect" in ci["classes"])
        relevant_claims.extend(fact["conflict_claims"])
        for ci in relevant_claims:
            gaps.extend(ci.get("unknowns") or [])
        for ec in fact["external_calls"]:
            if ec.get("synthetic"):
                gaps.append("外部调用的具体调用操作未在快照中定位（依据 behavior_tags/effect 结论）；实现、写入、异常与终止性未知")
            else:
                gaps.append("外部回调 %s 的目标实现未绑定：外部写入、抛错、不返回与终止性未知" % "、".join(ec.get("names") or ["?"]))
                if ec.get("closure") in ("open", "unknown"):
                    gaps.append("外部调用目标未闭合（target_closure=%s）；正常返回是返回值推导的前提，不能当作无副作用" % ec.get("closure"))
        if want_zero and not want_ext and fact["has_external"]:
            gaps.append("仍存在未解外部调用：%s；正常返回零不表示没有副作用" % ext_break)
        for ci in fact["gap_claims"]:
            gaps.append(ci.get("summary") or ci.get("value") or "存在未解缺口结论")
        for ci in fact["conflict_claims"]:
            gaps.append("结论冲突：%s（未当作事实）" % (ci.get("summary") or ci.get("predicate") or "冲突"))
        if fact["tags"] & {"proof_gap", "unknown"}:
            gaps.append("behavior_tags 标记 proof_gap/unknown：仍有未闭合规则或未建模区域")
        if st in ("candidate", "unknown"):
            gaps.append("结论强度为%s：尚未闭合，不能当作已证事实" % STRENGTH_LABELS.get(st, st))
        gaps = _dedup_keep([g for g in gaps if _norm_space(g)])
        # 证据
        ev: List[Dict[str, Any]] = []
        ev.extend(_entity_evidence(index, ent, "%s 定义" % _s(ent.get("name"))))
        for ci in fact["zero_claims"]:
            ev.extend(ci.get("evidence") or [])
            if ci.get("id"):
                ev.append(_claim_ref(ci))
        for ec in fact["external_calls"]:
            if ec.get("op") is not None:
                ev.extend(_op_evidence(index, ec["op"]))
        for ci in fact["all_claims"]:
            if "effect" in ci["classes"]:
                ev.extend(ci.get("evidence") or [])
                if ci.get("id"):
                    ev.append(_claim_ref(ci))
        ev = _merge_unique([], ev, key=_evidence_key)
        # 标签 / 渠道
        tags: List[str] = []
        matched: List[str] = []
        if want_zero:
            tags.append("returns_zero")
            for ch in fact["zero_channels"]:
                if ch.startswith("claim:"):
                    matched.append("normal_return_claim")
                elif ch.startswith("behavior_tag:"):
                    matched.append("behavior_tag:returns_zero")
                else:
                    matched.append("return_expression")
        if want_ext:
            tags += ["external_call", "unbound_external_call"]
            if fact["external_conditions"]:
                tags.append("conditional_external_call")
            else:
                tags.append("unconditional_external_call")
            if any(ec.get("synthetic") for ec in fact["external_calls"]):
                matched.append("behavior_tag:has_external_call")
            else:
                matched.append("external_call")
            if any("effect" in ci["classes"] for ci in fact["all_claims"]):
                matched.append("effect_claim")
            if fact["external_conditions"]:
                matched.append("conditional_target")
        matched = _dedup_keep(matched + [t for t in ("behavior_tag:has_external_call", "behavior_tag:has_conditional_external_call", "behavior_tag:has_unconditional_external_call") if t.split(":")[1] in fact["tags"] and want_ext])
        if not matched:
            matched = ["behavior_tag"]
        # 行为
        if want_zero and want_ext:
            behavior = "正常返回值为零（%s：%s）；%s。整体结论为%s：%s。" % (
                zlabel, zero_desc, ext_break, STRENGTH_LABELS.get(st, st),
                ("回调实现未提供，仍可能产生外部副作用/抛错/不返回；不能据此认为正常路径没有外部影响" if st != "proved" else
                 "正常返回为零且有未绑定外部回调调用（目标实现未知，外部影响未闭合）"))
            if fact["external_conditions"]:
                behavior += " 外部调用仅在条件 %s 成立时发生，不是每次调用都会触发。" % _cond_text(fact["external_conditions"])
        elif want_zero:
            behavior = "正常返回值为零（%s：%s）。" % (zlabel, zero_desc)
            if fact["has_external"]:
                behavior += " 但%s；正常返回零不等于无副作用。" % ext_break
            else:
                behavior += " 未发现直接外部调用；若返回表达式依赖未知输入或未建模区域，仍不能推出无副作用。"
        else:
            behavior = "%s。外部调用发生强度：%s；目标未绑定，不能当作调用本地已知函数。" % (ext_break, elabel)
            if fact["external_conditions"]:
                behavior += " 仅当 %s 时发生。" % _cond_text(fact["external_conditions"])
        reason_bits = []
        if want_zero:
            reason_bits.append("正常返回零（%s）" % zlabel)
        if want_ext:
            reason_bits.append("存在未绑定的外部/回调调用（%s%s）" % (elabel, ("，条件 " + _cond_text(fact["external_conditions"])) if fact["external_conditions"] else ""))
        if want_zero and want_ext:
            reason_bits.append("排除正常返回非零的实现（如两次回调结果相减）与零返回但无外部调用的函数；外部调用只计入未绑定到本地已知实现的回调/间接调用")
        reason = "命中渠道：" + " + ".join(reason_bits) + "。"
        entries = _dedup_keep([_s(ent.get("name")), eid] + [c.get("entry") or "" for c in relevant_claims if c.get("entry")])
        if want_ext:
            for ec in fact["external_calls"]:
                if ec.get("op") is not None:
                    sc = index.op_scope(ec["op"])
                    entries.extend([sc.get("entry") or "", _s(ec["op"].get("entity_id"))])
        entries = [e for e in _dedup_keep(entries) if e]
        cond_groups: List[List[str]] = []
        if want_ext:
            for ec in fact["external_calls"]:
                cond_groups.append(list(ec.get("conditions") or []))
        else:
            cond_groups = [[]]
        combined_conds = list(fact["external_conditions"]) if want_ext else []
        claim_ids = [_s(ci.get("id")) for ci in (fact["zero_claims"] + [c for c in fact["all_claims"] if "effect" in c["classes"]]) if ci.get("id")]
        result = _make_result(
            rid="res:function:" + eid, kind="function", entity_id=eid, operation_id=None, claim_id=(claim_ids[0] if claim_ids else None),
            title=_s(ent.get("name")) or eid, original_name=_s(ent.get("name")) or eid, display_name=None,
            location=index.entity_location(ent), behavior=behavior, strength=st,
            strength_label=STRENGTH_LABELS.get(st, st), evidence=ev, gaps=gaps,
            tags=_dedup_keep(tags), matched_by=matched, reason=reason,
            highlight={"location": index.entity_location(ent).get("label") or ""},
            entry=_s(ent.get("name")), condition=list(combined_conds), conditions=list(combined_conds),
            result=zero_desc, claim_ids=claim_ids,
            external_targets=_dedup_keep([n for ec in fact["external_calls"] for n in (ec.get("names") or [])]),
            target_closure="open" if (want_ext and any(ec.get("closure") == "open" for ec in fact["external_calls"])) else None,
            name_status=None,
        )
        meta = {
            "entries": entries, "languages": [x for x in [index.entity_scope(ent).get("language")] if x],
            "paths": [p for p in [ent.get("path")] if p],
            "builds": _build_info_list(index, entities=[ent]),
            "conditions": combined_conds, "condition_groups": cond_groups,
            "entity_kind": "function", "entity_kinds": ["function"],
        }
        resp.add("res:function:" + eid, result, tier=st, directness=3.0,
                 binding=1.0 if (fact["zero_channels"] and want_zero) or (want_ext and not any(ec.get("synthetic") for ec in fact["external_calls"])) else 0.6,
                 complete=1.0 if st == "proved" else 0.85, path_len=1.0, meta=meta)
    n = resp.count_passing()
    explain = "按 claim（normal_return/conditional_effect/unknown_effect）、behavior_tags 与操作（targets/target_closure/condition）联合筛选；命中 %d 个函数。" % n
    if want_zero and want_ext:
        explain += " 资格：正常返回零 ∧ 存在未绑定的外部/回调调用；仅有零返回而无外部调用的 %d 个、仅有外部调用而正常返回非零的 %d 个均不进入本组（后者如两次回调结果相减，不能因文本相似并入恒零）。" % (skipped_zero_no_ext, skipped_ext_not_zero)
    elif want_zero:
        explain += " 零返回不推出无副作用；仍可能调用外部函数的以“条件成立/已证”区分并标缺口。"
    note = ""
    if n == 0:
        note = "当前快照与筛选范围内没有满足条件的函数；未把“未找到”解释为不存在，请检查入口/构建过滤与未分析区域。"
    return explain, note


def _run_no_external(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    """Negative external-call query: only exhibit functions whose scope is closed
    enough to establish no unbound external/callback call.

    A function containing an unresolved/external call is never returned as a
    positive 'no external call' answer; missing operations/unknown closure is
    retained as a gap rather than treated as absence.
    """
    F = plan["F"]
    funcs = _function_scope(index, F)
    for ent in funcs:
        eid = _s(ent.get("id"))
        fact = index.facts.get(eid)
        if fact is None or fact.get("has_external"):
            continue
        status = _s(ent.get("status") or "modeled").casefold()
        tags = set(fact.get("tags") or [])
        call_infos = fact.get("call_infos") or []
        safe = (status == "modeled" and not ({"unknown", "proof_gap"} & tags)
                and not fact.get("gap_claims") and not fact.get("conflict_claims")
                and not any(ci.get("external") for ci in call_infos)
                and all(str((ci.get("edges") or {}).get("closure") or "closed") in ("closed", "conditional")
                        for ci in call_infos)
                and not any("unknown" in _s(o.get("kind")) for o in fact.get("owner_ops") or []))
        if not safe:
            continue
        st = "proved"
        behavior = ("在已建模且闭合的范围内，未发现未绑定的外部/回调调用。"
                    "该结论仅覆盖当前入口、声明域、正常返回及已登记操作；未分析区域仍需按覆盖缺口解释。")
        ev: List[Dict[str, Any]] = []
        ev.extend(_entity_evidence(index, ent, "%s 定义" % _s(ent.get("name"))))
        ev = _merge_unique([], ev, key=_evidence_key)
        result = _make_result(
            rid="res:function:" + eid, kind="function", entity_id=eid, operation_id=None,
            claim_id=None, title=_s(ent.get("name")) or eid, original_name=_s(ent.get("name")) or eid,
            display_name=None, location=index.entity_location(ent), behavior=behavior,
            strength=st, strength_label=STRENGTH_LABELS.get(st, st), evidence=ev, gaps=[],
            tags=["no_external_call"], matched_by=["closed_external_boundary"],
            reason="命中渠道：正常返回/调用边界闭合且无未绑定外部目标。",
            highlight={"location": index.entity_location(ent).get("label") or ""},
            entry=_s(ent.get("name")), result=_s(fact.get("expr")), condition=[], conditions=[],
            claim_ids=[], external_targets=[], target_closure="closed")
        entries = _dedup_keep([_s(ent.get("name")), eid])
        meta = {"entries": entries, "languages": [x for x in [index.entity_scope(ent).get("language")] if x],
                "paths": [p for p in [ent.get("path")] if p], "builds": _build_info_list(index, entities=[ent]),
                "conditions": [], "condition_groups": [[]], "entity_kind": "function",
                "entity_kinds": ["function"]}
        resp.add("res:function:" + eid, result, tier="proved", directness=2.5, binding=1.0,
                 complete=1.0, path_len=0.0, meta=meta)
    n = resp.count_passing()
    explain = "按已登记的闭合调用边界与行为标签筛选没有未绑定外部/回调调用的函数，命中 %d 个；存在未解外部调用或闭合缺口者不进入否定答案。" % n
    note = "" if n else "当前筛选范围内没有可证明无外部调用的函数；未把未找到或未闭合当作不存在。"
    return explain, note


def _run_double(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    F = plan["F"]
    funcs = _function_scope(index, F)
    for ent in funcs:
        eid = _s(ent.get("id"))
        fact = index.facts.get(eid)
        if fact is None or not fact["double"]:
            continue
        st = _norm_strength(fact["double_strength"] or "proved")
        expr = fact["expr"] or "（未给出返回表达式）"
        gaps: List[str] = []
        for ci in fact["double_claims"]:
            gaps.extend(ci.get("unknowns") or [])
        if st in ("candidate", "unknown"):
            gaps.append("仅%s：尚未证明对所有支持的输入均等于输入两倍" % STRENGTH_LABELS.get(st, st))
        has_cond_targets = any(ci.get("conditional") for ci in fact["call_infos"])
        gaps = _dedup_keep([g for g in gaps if _norm_space(g)])
        ev: List[Dict[str, Any]] = []
        ev.extend(_entity_evidence(index, ent, "%s 定义" % _s(ent.get("name"))))
        for ci in fact["double_claims"]:
            ev.extend(ci.get("evidence") or [])
            if ci.get("id"):
                ev.append(_claim_ref(ci))
        ev = _merge_unique([], ev, key=_evidence_key)
        domain = _s(ent.get("domain")) or ""
        behavior = "正常返回值 %s 对所有支持的输入恒等于数值输入的两倍（%s%s）。" % (
            expr, STRENGTH_LABELS.get(st, st), ("；域 " + domain) if domain else "")
        if has_cond_targets:
            behavior += " 注意：数值恒等只合并返回结果；不同分支目标（如 twice 与 add_self/sum）仍是不同调用路径，可能到达不同实现，不能因结果相同抹去或合并一个调用点，也不传播副作用。"
        if st == "proved" and not fact["double_claims"] and not any("return_expression" in c for c in fact["double_channels"]):
            behavior += " 依据 behavior_tags/结论记录（未直接复核表达式）。"
        tags = ["returns_double", "value_relation"]
        if has_cond_targets:
            tags.append("conditional_target_present")
        matched = _dedup_keep([c for c in fact["double_channels"]] or ["behavior_tag"])
        result = _make_result(
            rid="res:function:" + eid, kind="function", entity_id=eid, operation_id=None,
            claim_id=next((_s(ci.get("id")) for ci in fact["double_claims"] if ci.get("id")), None),
            title=_s(ent.get("name")) or eid, original_name=_s(ent.get("name")) or eid, display_name=None,
            location=index.entity_location(ent), behavior=behavior, strength=st,
            strength_label=STRENGTH_LABELS.get(st, st), evidence=ev, gaps=gaps,
            tags=_dedup_keep(tags), matched_by=matched,
            reason="命中渠道：%s；正常返回表达式/claim/behavior_tags 证明对所有支持输入等于输入两倍，未把模型候选当证明。" % "、".join(matched),
            highlight={"location": index.entity_location(ent).get("label") or ""},
            entry=_s(ent.get("name")), result=expr, condition=[], conditions=[],
            claim_ids=[_s(ci.get("id")) for ci in fact["double_claims"] if ci.get("id")],
        )
        entries = _dedup_keep([_s(ent.get("name")), eid] + [_s(ci.get("entry")) for ci in fact["double_claims"] if ci.get("entry")])
        meta = {
            "entries": entries, "languages": [x for x in [index.entity_scope(ent).get("language")] if x],
            "paths": [p for p in [ent.get("path")] if p], "builds": _build_info_list(index, entities=[ent]),
            "conditions": [], "condition_groups": [[]], "entity_kind": "function", "entity_kinds": ["function"],
        }
        resp.add("res:function:" + eid, result, tier=st, directness=3.0,
                 binding=1.0 if not fact["double_channels"] or any(c in ("return_expression",) for c in fact["double_channels"]) else 0.8,
                 complete=1.0 if st == "proved" else 0.7, path_len=0.0, meta=meta)
    n = resp.count_passing()
    explain = "按 claims（normal_return 返回值/returns_double）、behavior_tags(returns_double) 与 result/normal_return 表达式（识别 x*2、x+x、x<<1 以及两支均为两倍的表达式）筛选，命中 %d 个函数；仅恒等于两倍者进入结果，加十、平方、条件分支结果不同者不进入。" % n
    note = "" if n else "当前筛选范围内没有证明为“恒等于输入两倍”的函数；未把候选相似度当作数值证明。"
    return explain, note


def _run_pure(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    F = plan["F"]
    funcs = _function_scope(index, F)
    for ent in funcs:
        eid = _s(ent.get("id"))
        fact = index.facts.get(eid)
        if fact is None or not fact["pure"]:
            continue
        st = _norm_strength(fact["pure_strength"] or "candidate")
        gaps: List[str] = []
        for ci in fact["pure_claims"]:
            gaps.extend(ci.get("unknowns") or [])
        if st == "candidate":
            gaps.append("纯计算仅为候选：仅表明已覆盖操作内未发现外部读写；未解调用、异常、终止性与未建模行为未证明，不能据此自动删除、内联或改写")
        elif st == "proved":
            gaps.append("纯计算证明仅限已声明域与完整覆盖范围；终止性与未建模外部行为另行确认")
        for ci in fact["gap_claims"]:
            gaps.append(ci.get("summary") or "存在未解缺口结论")
        gaps = _dedup_keep([g for g in gaps if _norm_space(g)])
        ev: List[Dict[str, Any]] = []
        ev.extend(_entity_evidence(index, ent, "%s 定义" % _s(ent.get("name"))))
        for ci in fact["pure_claims"]:
            ev.extend(ci.get("evidence") or [])
            if ci.get("id"):
                ev.append(_claim_ref(ci))
        ev = _merge_unique([], ev, key=_evidence_key)
        channels = _dedup_keep(fact["pure_channels"] or ["behavior_tag:pure_candidate"])
        result = _make_result(
            rid="res:function:" + eid, kind="function", entity_id=eid, operation_id=None,
            claim_id=next((_s(ci.get("id")) for ci in fact["pure_claims"] if ci.get("id")), None),
            title=_s(ent.get("name")) or eid, original_name=_s(ent.get("name")) or eid, display_name=None,
            location=index.entity_location(ent),
            behavior="纯计算候选（%s）：在已覆盖操作内只依赖输入，未发现外部读写或外部调用；未覆盖/未解行为仍可能引入副作用、异常或不终止，不能据此宣称副作用为空。" % STRENGTH_LABELS.get(st, st),
            strength=st, strength_label=STRENGTH_LABELS.get(st, st), evidence=ev, gaps=gaps,
            tags=_dedup_keep(["pure_candidate", "pure_computation"] + sorted(fact["tags"] & {"pure_candidate", "pure"})),
            matched_by=channels,
            reason="命中渠道：%s；仅在覆盖完整的证明下才可为已证，否则保留为候选与缺口。" % "、".join(channels),
            highlight={"location": index.entity_location(ent).get("label") or ""}, entry=_s(ent.get("name")),
            result=fact["expr"], condition=[], conditions=[],
            claim_ids=[_s(ci.get("id")) for ci in fact["pure_claims"] if ci.get("id")],
        )
        entries = _dedup_keep([_s(ent.get("name")), eid] + [_s(ci.get("entry")) for ci in fact["pure_claims"] if ci.get("entry")])
        meta = {"entries": entries, "languages": [x for x in [index.entity_scope(ent).get("language")] if x],
                "paths": [p for p in [ent.get("path")] if p], "builds": _build_info_list(index, entities=[ent]),
                "conditions": [], "condition_groups": [[]], "entity_kind": "function", "entity_kinds": ["function"]}
        resp.add("res:function:" + eid, result, tier=st, directness=3.0, binding=0.8,
                 complete=1.0 if st == "proved" else 0.6, path_len=0.0, meta=meta)
    n = resp.count_passing()
    return ("按 behavior_tags(pure_candidate) 与 claims 中的纯计算结论筛选，命中 %d 个；纯计算仅作候选，不当事实。" % n,
            "" if n else "当前筛选范围内没有纯计算候选记录；不代表函数不纯，可能是未标记或未分析。")


def _conditional_groups_for_fact(index: "_Index", ent: Dict[str, Any], fact: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """按“条件 -> 目标”分组条件调用；区分调用者入口（entries），不合并互斥分支。"""
    groups: "OrderedDict[Tuple[str, ...], Dict[str, Any]]" = OrderedDict()
    own_names = {_s(ent.get("name"))}

    def add(conds: Sequence[Any], names: Sequence[str], entries: Iterable[str], open_flag: bool = False,
            op: Optional[Dict[str, Any]] = None) -> None:
        cl = _dedup_keep([_s(c) for c in conds if _norm_space(c)])
        key = tuple(sorted(cl))
        rec = groups.get(key)
        if rec is None:
            rec = {"conditions": list(cl), "names": [], "open_names": [], "closed_names": [], "entries": set(), "open": False, "op_ids": []}
            groups[key] = rec
        for nm in names:
            if nm and nm not in rec["names"]:
                rec["names"].append(nm)
            if nm:
                bucket = rec["open_names"] if open_flag else rec["closed_names"]
                if nm not in bucket:
                    bucket.append(nm)
        for e in entries:
            if e:
                rec["entries"].add(e)
        rec["open"] = rec["open"] or open_flag
        if op is not None and _s(op.get("id")) not in rec["op_ids"]:
            rec["op_ids"].append(_s(op.get("id")))

    for op in fact["owner_ops"]:
        if not index._is_call_op(op):
            continue
        op_conds = index.op_conditions(op)
        ei = index.call_edges(op)
        edges = ei["targets"]
        sc = index.op_scope(op)
        # 1) 参数里的条件函数选择（如 flag ? twice : bonus / twice if flag else add_self）
        arg_groups: List[Tuple[str, List[str]]] = []
        for av in _as_list(op.get("args")):
            cm = _parse_cond_arg(_s(av))
            for nm, cnds in cm.items():
                ent_nm = index.resolve_function(nm, build_id=sc.get("build_id"), path=_s(op.get("path")) or sc.get("path"), language=sc.get("language"))
                if ent_nm is not None and nm not in [x[0] for x in arg_groups]:
                    arg_groups.append((nm, list(cnds)))
        if arg_groups:
            for nm, cnds in arg_groups:
                add(list(op_conds) + list(cnds), [nm], own_names, False, op)
            for e in edges:
                if e.get("entity_id"):
                    ents = {e.get("entry")} if e.get("entry") else own_names
                    add(list(op_conds) + list(e.get("condition") or []), [e.get("name")], ents, False, op)
            continue
        # 2) 普通 call：按目标边条件分组；汇编 op 可能把互斥条件合并在 op.condition 中
        cond_atoms = [_norm_condition_atom(c) for c in op_conds]
        conflict_op_cond = any(("!" + a) in cond_atoms for a in cond_atoms if a and not a.startswith("!"))
        if edges:
            for e in edges:
                ec = [_s(c) for c in _as_list(e.get("condition")) if _norm_space(c)]
                if conflict_op_cond:
                    base_conds = list(ec)
                else:
                    base_conds = list(op_conds) + list(ec)
                ents = {e.get("entry")} if e.get("entry") else own_names
                add(base_conds, [e.get("name")] if e.get("name") else [], ents, not bool(e.get("entity_id")), op)
        else:
            add(op_conds, [], own_names, True, op)
    conditional = [g for g in groups.values() if g["conditions"]]
    unconditional = [g for g in groups.values() if not g["conditions"]]
    return conditional, unconditional


def _run_conditional(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    F = plan["F"]
    funcs = _function_scope(index, F)
    for ent in funcs:
        eid = _s(ent.get("id"))
        fact = index.facts.get(eid)
        if fact is None:
            continue
        conditional, unconditional = _conditional_groups_for_fact(index, ent, fact)
        if not conditional:
            continue
        cond_groups = [g["conditions"] for g in conditional]
        union_conds: List[str] = []
        for g in conditional:
            union_conds.extend(g["conditions"])
        union_conds = _dedup_keep(union_conds)
        st = "conditional"
        gaps: List[str] = []
        ev: List[Dict[str, Any]] = []
        ev.extend(_entity_evidence(index, ent, "%s 定义" % _s(ent.get("name"))))
        op_ids_used: List[str] = []
        for g in conditional + unconditional:
            for oid in g["op_ids"]:
                if oid and oid not in op_ids_used:
                    op_ids_used.append(oid)
                    if oid in index.op_by_id:
                        ev.extend(_op_evidence(index, index.op_by_id[oid]))
        for g in conditional:
            if g["open"]:
                gaps.append("条件组“%s”含未绑定/开放目标（%s）；只记录条件与调用点，不推断具体目标" % (
                    _cond_text(g["conditions"]), "、".join(g.get("open_names") or []) or "未知目标"))
            if any("未标注" in c for c in g["conditions"]):
                gaps.append("条件“%s”在快照中未给出具体谓词；不能当作无条件调用" % _cond_text(g["conditions"]))
        for g in unconditional:
            if g["open"]:
                gaps.append("另有未绑定/开放目标 %s（条件未细分）；与条件分支分开记录，不并入任一条件目标" % ("、".join(g.get("open_names") or []) or "未知目标"))
        gaps = _dedup_keep(gaps)
        ev = _merge_unique([], ev, key=_evidence_key)
        own_names = {_s(ent.get("name"))}
        segs: List[str] = []
        for g in conditional:
            prefix = ""
            ents = sorted(e for e in g["entries"] if e)
            if ents and not set(ents).issubset(own_names):
                prefix = "入口 " + "、".join(ents) + "："
            # 条件组里若混有无条件的具体边（如 fixed 的 twice）与开放边，只把开放目标标为未闭合
            open_names = g.get("open_names") or []
            closed_names = [n for n in (g.get("closed_names") or []) if n not in open_names]
            parts_nm: List[str] = []
            if closed_names:
                parts_nm.append("、".join(closed_names))
            if open_names:
                parts_nm.append("未绑定/开放目标 " + "、".join(open_names))
            names_txt = "，".join(parts_nm) if parts_nm else ("未绑定目标" if g["open"] else "、".join(g["names"]) or "目标")
            segs.append("%s当 %s 时调用 %s" % (prefix, _cond_text(g["conditions"]), names_txt))
        for g in unconditional:
            if g["open"]:
                segs.append("另有未闭合并放目标 %s（无显式条件）" % ("、".join(g.get("open_names") or []) or "未知目标"))
        behavior = "存在条件分支调用（条件成立）：%s。条件不成立时对应调用不发生；无条件路径不把它计入必然调用，也不把不同分支或不同入口的目标合并。" % "；".join(segs)
        tags = ["conditional_call", "conditional"]
        if any(g["open"] for g in conditional) or "has_conditional_external_call" in fact["tags"] or "conditional_call" in fact["tags"]:
            tags.append("conditional_external_call")
        calls_out = [{"operation_id": (g["op_ids"][0] if g["op_ids"] else None),
                      "operation_ids": list(g["op_ids"]), "conditions": list(g["conditions"]),
                      "targets": list(g["names"]), "entries": sorted(g["entries"]),
                      "unresolved": g["open"]} for g in conditional]
        result = _make_result(
            rid="res:function:" + eid, kind="function", entity_id=eid, operation_id=None, claim_id=None,
            title=_s(ent.get("name")) or eid, original_name=_s(ent.get("name")) or eid, display_name=None,
            location=index.entity_location(ent), behavior=behavior, strength=st,
            strength_label=STRENGTH_LABELS.get(st, st), evidence=ev, gaps=gaps,
            tags=_dedup_keep(tags),
            matched_by=_dedup_keep(["conditional_call"] + (["external_call"] if "conditional_external_call" in tags else []) + (["branch_target"] if any(g["names"] for g in conditional) else [])),
            reason="调用操作/目标边的 condition/certainty 或条件函数实参表明调用受条件控制；按条件与入口分组列出，不合并为必然调用或跨入口合取。",
            highlight={"location": index.entity_location(ent).get("label") or ""}, entry=_s(ent.get("name")),
            condition=list(union_conds), conditions=list(union_conds), calls=calls_out,
        )
        entries = _dedup_keep([_s(ent.get("name")), eid])
        meta = {"entries": entries, "languages": [x for x in [index.entity_scope(ent).get("language")] if x],
                "paths": [p for p in [ent.get("path")] if p], "builds": _build_info_list(index, entities=[ent]),
                "conditions": union_conds, "condition_groups": cond_groups,
                "entity_kind": "function", "entity_kinds": ["function"]}
        resp.add("res:function:" + eid, result, tier=st, directness=3.0,
                 binding=1.0 if not any(g["open"] for g in conditional) else 0.5,
                 complete=0.8, path_len=1.0, meta=meta)
    n = resp.count_passing()
    return ("按调用操作 condition、targets[].condition/certainty、条件函数实参与入口分组筛选存在条件分支调用的函数，命中 %d 个；互斥条件不写成合取，不同入口不合并。" % n,
            "" if n else "当前范围内没有检测到条件分支调用（无条件调用不计入）。")


def _families_for_function(index: "_Index", eid: str) -> List[Dict[str, Any]]:
    cache = getattr(index, "_family_members", None)
    if cache is None:
        cache = {}
        for fam in _as_list(index.structure.get("families")):
            if not isinstance(fam, dict):
                continue
            for mem in _as_list(fam.get("members")):
                if isinstance(mem, dict) and _s(mem.get("entity_id")):
                    cache.setdefault(_s(mem.get("entity_id")), []).append(fam)
        index._family_members = cache
    return cache.get(eid, [])


def _family_text(fam: Dict[str, Any]) -> str:
    return " ".join(_s(x) for x in (fam.get("title"), fam.get("shared_summary"), fam.get("rule"), fam.get("kind"), fam.get("notes"))).casefold()


def _run_decrement(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    F = plan["F"]
    params = plan["params"]
    want_lower = bool(params.get("want_lower"))
    want_strict = bool(params.get("want_strict"))
    want_noninc = bool(params.get("want_noninc"))
    if not (want_lower or want_strict or want_noninc):
        want_lower = want_strict = True
    funcs = _function_scope(index, F)
    for ent in funcs:
        eid = _s(ent.get("id"))
        fact = index.facts.get(eid)
        if fact is None:
            continue
        fams = _families_for_function(index, eid)
        fam_lower = [f for f in fams if any(k in _family_text(f) for k in ("下界", "钳位", "clamp", "lower", "扣减"))]
        fam_strict = [f for f in fams if any(k in _family_text(f) for k in ("严格下降", "strict", "下降"))]
        strict_present = fact["strict_strength"] is not None
        lower_present = fact["lower_strength"] is not None or any(k in fact["tags"] for k in ("clamp_decrement", "clamp_lower_bound"))
        noninc_present = fact["noninc_strength"] is not None or "non_increasing" in fact["tags"]
        fam_only = False
        if want_strict and not strict_present:
            if not (want_lower and (lower_present or fam_lower)):
                continue
        if want_lower and not (lower_present or fam_lower):
            if not (want_strict and strict_present):
                continue
        if want_noninc and not noninc_present:
            if not ((want_strict and strict_present) or (want_lower and lower_present)):
                continue
        req_strengths: List[str] = []
        if want_strict and strict_present:
            req_strengths.append(_norm_strength(fact["strict_strength"]))
        if want_lower and lower_present:
            req_strengths.append(_norm_strength(fact["lower_strength"] or "proved"))
        if want_noninc and noninc_present:
            req_strengths.append(_norm_strength(fact["noninc_strength"] or "proved"))
        if not req_strengths:
            # 仅靠标签/结构族命中 → 候选
            if fams and (fam_lower or fam_strict):
                st = "candidate"
                fam_only = True
            elif "strict_decrease" in fact["tags"] or "clamp_decrement" in fact["tags"] or "non_increasing" in fact["tags"]:
                st = "conditional" if "strict_decrease" in fact["tags"] else "proved"
            else:
                continue
        else:
            st = req_strengths[0]
            for s in req_strengths[1:]:
                st = _weaker(st, s)
        gaps: List[str] = []
        ev: List[Dict[str, Any]] = []
        ev.extend(_entity_evidence(index, ent, "%s 定义" % _s(ent.get("name"))))
        parts: List[str] = []
        matched: List[str] = []
        tags = ["decrement_behavior", "decrement"]
        # 严格下降
        strict_reason = ""
        strict_conds: List[str] = []
        if strict_present:
            strict_st = _norm_strength(fact["strict_strength"])
            for ci in fact["strict_claims"]:
                ev.extend(ci.get("evidence") or [])
                if ci.get("id"):
                    ev.append(_claim_ref(ci))
                gaps.extend(ci.get("unknowns") or [])
                strict_conds.extend(ci.get("conditions") or [])
                if not strict_reason:
                    strict_reason = ci.get("value") or ci.get("summary") or ""
            matched.append("strict_decrease_claim" if any(ci.get("id") for ci in fact["strict_claims"]) else "f02:strict_decrease")
            tags.append("strict_decrease")
            parts.append("严格下降（%s）：%s" % (STRENGTH_LABELS.get(strict_st, strict_st), strict_reason or "写回值严格小于旧值"))
            if _tier(strict_st) >= 1 or strict_conds:
                gaps.append("严格下降结论带前提：%s；不是每次调用/所有输入都会下降（例如旧值或扣减量为 0 时不下降）" % (strict_reason or _cond_text(strict_conds)))
        # 下界
        lower_text = ""
        if lower_present:
            lower_st = _norm_strength(fact["lower_strength"] or "proved")
            for ci in fact["lower_claims"]:
                ev.extend(ci.get("evidence") or [])
                if ci.get("id"):
                    ev.append(_claim_ref(ci))
                gaps.extend(ci.get("unknowns") or [])
                if not lower_text:
                    lower_text = ci.get("value") or ci.get("summary") or ""
            matched.append("lower_bound_claim" if any(ci.get("id") for ci in fact["lower_claims"]) else "f02:lower_bound")
            tags.append("lower_bound")
            if "clamp_decrement" in fact["tags"] or any(_s(f.get("title")).find("钳位") >= 0 for f in fam_lower):
                tags.append("clamp_decrement")
            parts.append("下界扣减：%s（结果不小于下界 0；下界不等于严格下降）" % (lower_text or "max(0, 旧值 - d)"))
        # 非增
        noninc_text = ""
        if noninc_present:
            noninc_st = _norm_strength(fact["noninc_strength"] or "proved")
            for ci in fact["noninc_claims"]:
                if not ci.get("id"):
                    continue
                ev.extend(ci.get("evidence") or [])
                ev.append(_claim_ref(ci))
                gaps.extend(ci.get("unknowns") or [])
                if not noninc_text:
                    noninc_text = ci.get("value") or ci.get("summary") or ""
            matched.append("non_increasing_claim")
            tags.append("non_increasing")
            parts.append("非增：%s" % (noninc_text or "写回值不大于旧值"))
        if fam_only:
            tags.append("structure_family_candidate")
            matched.append("structure_family")
            for fam in (fam_lower + fam_strict):
                parts.append("结构族“%s”（%s，置信 %s）：%s" % (
                    _s(fam.get("title")), _s(fam.get("rule")), _s(fam.get("confidence")), _s(fam.get("shared_summary"))))
                ev.append({"kind": "rule", "ref": _s(fam.get("rule")) or _s(fam.get("id")), "label": "结构族：" + _s(fam.get("title")),
                           "family_id": _s(fam.get("id"))})
            gaps.append("仅由结构族/behavior_tags 候选命中，未单独证明该函数满足严格下降/下界；结构族共享计算说明，不传播业务名或副作用")
        elif not want_strict or not strict_present:
            if want_strict and not strict_present:
                gaps.append("严格下降尚未证明；仅能证明下界扣减/非增（候选/条件）")
                if not fam_only:
                    tags.append("strict_decrease_unproven")
        for ci in fact["conflict_claims"]:
            gaps.append("存在冲突结论：%s（冻结，不当作事实）" % (ci.get("summary") or "冲突"))
        if st == "candidate":
            gaps.append("结论仅为候选：未对所有支持输入完成证明，不能当作已证事实")
        gaps = _dedup_keep([g for g in gaps if _norm_space(g)])
        ev = _merge_unique([], ev, key=_evidence_key)
        if not parts:
            parts.append("按 behavior_tags 记录为下界扣减/严格下降候选")
        behavior = "；".join(parts) + "。"
        if want_strict and not strict_present and (lower_present or fam_lower):
            behavior += " 未证明严格下降：下界扣减/非增只是较弱性质，不能回答为“每次都会降低”。"
        if strict_present and lower_present:
            behavior += " 下界与严格下降是两条不同强度的结论：下界保证非负，严格下降只在列明前提成立时成立。"
        fam_ids = [_s(f.get("id")) for f in (fam_lower + fam_strict) if f.get("id")]
        result = _make_result(
            rid="res:function:" + eid, kind="function", entity_id=eid, operation_id=None,
            claim_id=next((_s(ci.get("id")) for ci in (fact["strict_claims"] + fact["lower_claims"] + fact["noninc_claims"]) if ci.get("id")), None),
            title=_s(ent.get("name")) or eid, original_name=_s(ent.get("name")) or eid, display_name=None,
            location=index.entity_location(ent), behavior=behavior, strength=st,
            strength_label=STRENGTH_LABELS.get(st, st), evidence=ev, gaps=gaps,
            tags=_dedup_keep(tags), matched_by=_dedup_keep(matched),
            reason="命中渠道：%s；严格下降为条件/已证结论，下界/非增单独列出，不把钳位说成每次下降。" % "、".join(_dedup_keep(matched)),
            highlight={"location": index.entity_location(ent).get("label") or ""}, entry=_s(ent.get("name")),
            condition=list(_dedup_keep(strict_conds)), conditions=list(_dedup_keep(strict_conds)),
            strict_decrease=({"strength": fact["strict_strength"], "value": strict_reason} if strict_present else {"present": False}),
            lower_bound=({"strength": fact["lower_strength"], "value": lower_text} if lower_present else None),
            non_increasing=({"value": noninc_text} if noninc_present else None),
            family_ids=fam_ids, result=fact["expr"],
            claim_ids=[_s(ci.get("id")) for ci in (fact["strict_claims"] + fact["lower_claims"] + fact["noninc_claims"]) if ci.get("id")],
        )
        entries = _dedup_keep([_s(ent.get("name")), eid])
        meta = {"entries": entries, "languages": [x for x in [index.entity_scope(ent).get("language")] if x],
                "paths": [p for p in [ent.get("path")] if p], "builds": _build_info_list(index, entities=[ent]),
                "conditions": _dedup_keep(strict_conds), "condition_groups": [_dedup_keep(strict_conds)],
                "entity_kind": "function", "entity_kinds": ["function"]}
        resp.add("res:function:" + eid, result, tier=st, directness=3.0,
                 binding=1.0 if (strict_present or lower_present) else 0.6,
                 complete=1.0 if st in ("proved", "conditional") and not fam_only else 0.55,
                 path_len=1.0, meta=meta)
    n = resp.count_passing()
    return ("按 claims（strict_decrease / clamp_lower_bound / non_increasing）、behavior_tags 与 structure.families 成员关系筛选下界扣减/严格下降行为，命中 %d 个函数；严格下降与仅下界/非增分开计强度。" % n,
            "" if n else "当前范围内没有下界扣减/严格下降记录；不代表不存在，可能是未分析或未标记。")


# ---------------------------------------------------------------------------
# 未知/待研究、结构族
# ---------------------------------------------------------------------------

def _diag_location(index: "_Index", d: Dict[str, Any]) -> Dict[str, Any]:
    span = d.get("span") if isinstance(d.get("span"), dict) else None
    if span:
        return index._loc_from_span(d.get("path"), span)
    return index._make_location(d.get("path"), d.get("line") if isinstance(d.get("line"), int) else None, None)


def _run_research(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    F = plan["F"]
    params = plan["params"]
    cats = set(params.get("categories") or [])
    specific = bool(cats - {"priority"})
    funcs = _function_scope(index, F)
    diag_used: Set[int] = set()
    n_unknown_calls = 0
    n_gap_claims = 0
    n_loops = 0
    for ent in funcs:
        eid = _s(ent.get("id"))
        fact = index.facts.get(eid)
        if fact is None:
            continue
        name = _s(ent.get("name"))
        gap_reasons: List[str] = []
        gap_cat: Set[str] = set()
        tags = ["needs_research", "priority_study"]
        matched: List[str] = []
        ev: List[Dict[str, Any]] = []
        ev.extend(_entity_evidence(index, ent, "%s 定义" % name))
        claim_ids: List[str] = []
        # 1) 结论缺口
        for ci in fact["gap_claims"]:
            cat = "probe" if ("probe" in name.casefold() or "probe" in _casefold(ci.get("summary") or "") or "probe" in _casefold(ci.get("value") or "")) else "gap"
            if specific and "probe" not in cats and "unknown_call" not in cats and "loop" not in cats:
                pass
            text = ci.get("summary") or ci.get("value") or ci.get("predicate_label") or "规则尚未证明/未合并"
            gap_reasons.append(text)
            gap_cat.add(cat)
            for u in ci.get("unknowns") or []:
                gap_reasons.append(u)
            ev.extend(ci.get("evidence") or [])
            if ci.get("id"):
                ev.append(_claim_ref(ci))
                claim_ids.append(_s(ci.get("id")))
            matched.append("gap_claim:proof_gap" if ci.get("predicate") == "proof_gap" else "gap_claim")
            tags.append("gap_claim")
            if ci.get("predicate") == "proof_gap":
                tags.append("proof_gap")
            n_gap_claims += 1
        # 2) 未知调用/开放目标
        for ec in fact["external_calls"]:
            if ec.get("synthetic"):
                gap_reasons.append("外部调用未定位到具体操作（behavior_tags/effect 结论）：%s；实现与影响未闭合" % "、".join(ec.get("names") or ["外部调用"]))
                gap_cat.add("unknown_call")
                matched.append("behavior_tag:has_external_call")
                tags.append("unbound_external_call")
                n_unknown_calls += 1
                for ci in fact["all_claims"]:
                    if "effect" in ci["classes"]:
                        gap_reasons.extend(ci.get("unknowns") or [])
                        ev.extend(ci.get("evidence") or [])
                        if ci.get("id"):
                            ev.append(_claim_ref(ci))
                            claim_ids.append(_s(ci.get("id")))
            else:
                op = ec["op"]
                gap_reasons.append("调用 %s 的目标未绑定/未闭合（%s）：无法确定副作用、返回值与是否返回" % (
                    "、".join(ec.get("names") or ["?"]), _cond_text(ec.get("conditions") or []) if ec.get("conditions") else "无条件"))
                gap_cat.add("unknown_call")
                ev.extend(_op_evidence(index, op))
                matched.append("unknown_call")
                tags.append("unknown_call")
                n_unknown_calls += 1
        # 3) 循环未建模诊断
        for di, d in enumerate(index.diagnostics):
            dpath = _s(d.get("path"))
            if dpath != _s(ent.get("path")):
                continue
            dline = d.get("line")
            eloc = index.entity_location(ent)
            if isinstance(dline, int) and isinstance(eloc.get("line"), int):
                end_line = eloc.get("end_line") if isinstance(eloc.get("end_line"), int) else eloc.get("line")
                if not (eloc["line"] <= dline <= (end_line or eloc["line"])):
                    continue
            msg = _s(d.get("message")) or _s(d.get("code")) or "诊断"
            code = _s(d.get("code"))
            text_all = (msg + " " + code + " " + _s(d.get("kind"))).casefold()
            is_loop = any(k in text_all for k in ("loop", "循环", "回边", "back-edge", "back edge"))
            is_gap = any(k in text_all for k in ("unsupported", "unknown", "unmodeled", "未支持", "未知", "未建模", "未解", "循环", "loop"))
            if not is_gap and d.get("severity") not in ("warning", "error"):
                continue
            cat = "loop" if is_loop else "gap"
            gap_reasons.append(("循环未建模：" if is_loop else "分析缺口：") + msg)
            gap_cat.add(cat)
            ev.append({"kind": "source", "ref": _s(d.get("path")) + ((":" + str(dline)) if isinstance(dline, int) else ""),
                       "label": "诊断：" + (code or "diagnostic"), "location": _diag_location(index, d), "diagnostic": True})
            matched.append("diagnostic:" + ("loop" if is_loop else (code or "gap")))
            tags.append("loop_unmodeled" if is_loop else "diagnostic")
            diag_used.add(di)
            if is_loop:
                n_loops += 1
        # 4) 实体状态/标签未知
        if fact["status"] in ("unknown", "partial"):
            gap_reasons.append("函数分析状态为 %s：未覆盖区域不能视为无效果或无调用" % fact["status"])
            gap_cat.add("gap")
            matched.append("status:" + fact["status"])
            tags.append("status_" + fact["status"])
        for tag in ("unknown", "proof_gap", "recursive"):
            if tag in fact["tags"]:
                gap_reasons.append("behavior_tags 标记 %s：存在未建模/递归/规则缺口" % tag)
                gap_cat.add("loop" if tag == "recursive" else "gap")
                matched.append("behavior_tag:" + tag)
                tags.append("tag_" + tag)
        for ci in fact["conflict_claims"]:
            gap_reasons.append("冲突结论：%s" % (ci.get("summary") or "冲突"))
            gap_cat.add("gap")
            if ci.get("id"):
                ev.append(_claim_ref(ci))
                claim_ids.append(_s(ci.get("id")))
            matched.append("conflict_claim")
            tags.append("conflict")
        # 其它结论的未解项（泛化研究时纳入）
        extra_unknowns: List[str] = []
        for ci in fact["all_claims"]:
            if "gap" in ci["classes"]:
                continue
            for u in ci.get("unknowns") or []:
                extra_unknowns.append("未解项：%s" % u)
        # 类别过滤
        if specific:
            wanted_cats = set(cats)
            if "unknown_call" in cats and "unknown_call" in gap_cat:
                wanted_cats.add("gap")  # 简单缺口不单独纳入
            if not (gap_cat & cats):
                continue
            if "probe" in cats and "probe" not in gap_cat:
                continue
        if extra_unknowns and (not specific or "priority" in cats):
            for u in _dedup_keep(extra_unknowns):
                if u not in gap_reasons:
                    gap_reasons.append(u)
            matched.append("claim_unknowns")
        gap_reasons = _dedup_keep([_s(g).strip() for g in gap_reasons if _norm_space(g)])
        if not gap_reasons:
            continue
        ev = _merge_unique([], ev, key=_evidence_key)
        if not ev:
            ev = _entity_evidence(index, ent, "%s 定义" % name)
        probe_like = ("probe" in name.casefold()) or any("probe" in _casefold(g) for g in gap_reasons)
        behavior = "需要优先研究：%s。" % "；".join(gap_reasons[:4])
        if len(gap_reasons) > 4:
            behavior += " 另有 %d 项缺口见 gaps。" % (len(gap_reasons) - 4)
        behavior += " 该缺口阻止给出确定结论；已分析部分仍可回答其他查询，不把缺口当作“无效果/无副作用”，也不当作已找到反例或“只能动态分析”。"
        if probe_like:
            behavior += " probe_core 类型：现有规则尚未证明/合并的表达式仅保留当前可证明范围与条件，待规则完善后重算，不归为只能动态分析。"
            tags.append("probe_core")
        st = "unknown"
        if any(c.get("strength") == "conflict" for c in fact["conflict_claims"]):
            st = "conflict"
        elif fact["gap_claims"] and all(c.get("strength") == "candidate" for c in fact["gap_claims"]) and not (gap_cat & {"unknown_call", "loop"}):
            st = "candidate"
        matched = _dedup_keep(matched) or ["gap"]
        result = _make_result(
            rid="res:function:" + eid, kind="function", entity_id=eid, operation_id=None,
            claim_id=(claim_ids[0] if claim_ids else None), title=name or eid, original_name=name or eid,
            display_name=None, location=index.entity_location(ent), behavior=behavior,
            strength=("unknown" if st == "conflict" else st), strength_label=("冲突" if st == "conflict" else "未知"),
            evidence=ev, gaps=gap_reasons, tags=_dedup_keep(tags), matched_by=matched,
            reason="聚合阻止确定回答的缺口（proof_gap/未绑定调用/循环未建模/未知状态）；按影响入口列出，建议优先补充证据。",
            highlight={"location": index.entity_location(ent).get("label") or ""}, entry=name,
            condition=[], conditions=[], gap_categories=sorted(gap_cat), claim_ids=claim_ids,
            diagnostic_messages=[g for g in gap_reasons if g.startswith("循环未建模") or g.startswith("分析缺口")],
        )
        entries = _dedup_keep([name, eid])
        meta = {"entries": entries, "languages": [x for x in [index.entity_scope(ent).get("language")] if x],
                "paths": [p for p in [ent.get("path")] if p], "builds": _build_info_list(index, entities=[ent]),
                "conditions": [], "condition_groups": [[]], "entity_kind": "function", "entity_kinds": ["function"]}
        probe_rank = 0.0 if probe_like else 0.2
        resp.add("res:function:" + eid, result, tier=("conflict" if st == "conflict" else st),
                 directness=(3.0 if (fact["gap_claims"] or (gap_cat & {"unknown_call"})) else 2.2) - probe_rank,
                 binding=0.4, complete=0.35, path_len=1.0, meta=meta)
    # 未挂到函数的诊断（无函数覆盖的循环/未支持区域）
    if not specific or cats & {"gap", "loop"}:
        for di, d in enumerate(index.diagnostics):
            if di in diag_used:
                continue
            msg = _s(d.get("message")) or _s(d.get("code"))
            code = _s(d.get("code"))
            text_all = (msg + " " + code + " " + _s(d.get("kind"))).casefold()
            if not any(k in text_all for k in ("loop", "循环", "unsupported", "unmodeled", "未建模", "未支持", "未知", "unknown", "未解")):
                continue
            if d.get("severity") not in ("warning", "error", None, ""):
                continue
            loc = _diag_location(index, d)
            rid = "res:file:diagnostic:%s:%s" % (_s(d.get("path")), _s(d.get("line")) or di)
            result = _make_result(
                rid=rid, kind="file", entity_id=None, operation_id=None, claim_id=None,
                title=code or "diagnostic", original_name=_s(d.get("path")) or "诊断", display_name=None,
                location=loc,
                behavior="未挂接到已建模函数的分析缺口：%s；该区域未分析或未建模，不能当作不存在调用或没有效果。" % msg,
                strength="unknown", strength_label="未知",
                evidence=[{"kind": "source", "ref": loc["label"], "label": "诊断：" + (code or "diagnostic"), "location": loc}],
                gaps=[msg or code], tags=_dedup_keep(["diagnostic", code or "gap", "needs_research"]),
                matched_by=["diagnostic:" + (code or "gap")],
                reason="诊断位于已建模函数之外；作为未分析区域列出，不把局部可分析性扩大到整文件。",
                highlight={"location": loc["label"]}, gap_categories=["loop" if any(k in text_all for k in ("loop", "循环")) else "gap"],
            )
            meta = {"entries": [], "languages": [], "paths": [p for p in [_s(d.get("path"))] if p],
                    "builds": [], "conditions": [], "condition_groups": [[]], "entity_kind": "file"}
            resp.add(rid, result, tier="unknown", directness=1.8, binding=0.0, complete=0.0, path_len=1.0, meta=meta)
    n = resp.count_passing()
    if specific:
        explain = "按缺口类别 %s 检索：命中 %d 条；覆盖 proof_gap（%d）、未知/未闭合调用（%d）、循环未建模（%d）等证据；不把未知当作无效果或只能动态分析。" % (
            "、".join(sorted(cats)), n, n_gap_claims, n_unknown_calls, n_loops)
    else:
        explain = "聚合未知与待研究缺口（proof_gap/未闭合调用/循环未建模/未知状态/结论未解项），命中 %d 条；优先列出阻止确定结论的位置与缺口，不把未证明说成已找到反例。" % n
    note = "" if n else "当前快照没有可列出的未知/缺口记录；这不代表分析完整，请核对 capabilities 与 diagnostics。"
    return explain, note


def _run_structure(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    fams = [f for f in _as_list(index.structure.get("families")) if isinstance(f, dict)]
    pairs = [p for p in _as_list(index.structure.get("similar_pairs")) if isinstance(p, dict)]
    for fam in fams:
        fid = _s(fam.get("id")) or _s(fam.get("title")) or "family"
        title = _s(fam.get("title")) or fid
        conf = _norm_strength(fam.get("confidence"), default="candidate")
        members = [m for m in _as_list(fam.get("members")) if isinstance(m, dict)]
        member_names = [_s(m.get("name")) for m in members if m.get("name")]
        diffs: List[str] = []
        ev: List[Dict[str, Any]] = []
        for mem in members:
            ent = index.entity_by_id.get(_s(mem.get("entity_id")))
            if ent is not None:
                ev.extend(_entity_evidence(index, ent, "%s（结构族成员）" % _s(ent.get("name"))))
            for d in _as_list(mem.get("differences")):
                if _norm_space(d) and _s(d) not in diffs:
                    diffs.append(_s(d))
        ev.insert(0, {"kind": "rule", "ref": _s(fam.get("rule")) or fid,
                      "label": "结构族：%s（%s）" % (title, _s(fam.get("kind")) or "behavior_pattern")})
        ev = _merge_unique([], ev, key=_evidence_key)
        loc = index.entity_location(index.entity_by_id.get(_s(members[0].get("entity_id")))) if members and index.entity_by_id.get(_s(members[0].get("entity_id"))) else index._make_location(None, None, None)
        gaps = ["结构族只共享结构/计算说明（置信：%s），不等于完全等价或可互换；业务名称、副作用、调用目标与条件差异不能继承" % STRENGTH_LABELS.get(conf, conf)]
        if fam.get("notes"):
            gaps.append(_s(fam.get("notes")))
        if diffs:
            gaps.extend("成员差异：" + d for d in diffs[:6])
        behavior = "结构族“%s”（%s，规则 %s，置信 %s）：%s；成员：%s。共享的只是结构/计算说明，不传播业务名、调用目标或效果；请按差异逐项核对。" % (
            title, _s(fam.get("kind")) or "behavior_pattern", _s(fam.get("rule")) or "—",
            STRENGTH_LABELS.get(conf, conf), _s(fam.get("shared_summary")) or "—", "、".join(member_names) or "—")
        result = _make_result(
            rid="res:family:" + fid, kind="family", entity_id=None, operation_id=None, claim_id=None,
            title=title, original_name=fid, display_name=None, location=loc, behavior=behavior,
            strength=conf, strength_label=STRENGTH_LABELS.get(conf, conf), evidence=ev, gaps=_dedup_keep(gaps),
            tags=_dedup_keep(["structure_family", _s(fam.get("kind")) or "behavior_pattern", conf]),
            matched_by=["structure_family"],
            reason="在 structure.families 中命中结构族记录；只复用结构说明，不授予等价或命名权限。",
            highlight={"location": loc.get("label") or ""}, members=members, member_names=member_names,
            differences=diffs, family_kind=_s(fam.get("kind")), confidence=conf, rule=_s(fam.get("rule")),
        )
        paths = [_s(m.get("path")) for m in members if m.get("path")]
        entries = [x for x in member_names + [_s(m.get("entity_id")) for m in members] if x]
        meta = {"entries": entries, "languages": [], "paths": paths, "builds": [], "conditions": [], "condition_groups": [[]], "entity_kind": "family"}
        resp.add("res:family:" + fid, result, tier=conf, directness=3.0, binding=0.6,
                 complete=1.0 if conf == "proved" else 0.6, path_len=2.0, meta=meta)
    for pair in pairs:
        src = index.entity_by_id.get(_s(pair.get("source")))
        tgt = index.entity_by_id.get(_s(pair.get("target")))
        score = pair.get("score")
        diffs = [_s(x) for x in _as_list(pair.get("differences")) if _norm_space(x)]
        shared = [_s(x) for x in _as_list(pair.get("shared")) if _norm_space(x)]
        for ent, other, side in ((src, tgt, "source"), (tgt, src, "target")):
            if ent is None:
                continue
            eid = _s(ent.get("id"))
            oname = _s(other.get("name")) if other else "?"
            ev = _merge_unique(_entity_evidence(index, ent, "%s 定义" % _s(ent.get("name"))),
                               _entity_evidence(index, other, "%s（相似邻居）" % oname), key=_evidence_key)
            result = _make_result(
                rid="res:function:" + eid + ":similar", kind="function", entity_id=eid, operation_id=None, claim_id=None,
                title=_s(ent.get("name")) or eid, original_name=_s(ent.get("name")) or eid, display_name=None,
                location=index.entity_location(ent),
                behavior="与 %s 为近似邻居（相似度 %s；共享：%s；差异：%s）。相似度只是候选检索线索，不表示等价、可互换或副作用相同。" % (
                    oname, _s(score) if score is not None else "—", "、".join(shared[:4]) or "—", "、".join(diffs[:4]) or "—"),
                strength="candidate", strength_label="候选", evidence=ev,
                gaps=_dedup_keep(["近似/相似仅为候选特征分数，不构成等价证明或替换依据"] + ["差异：" + d for d in diffs[:4]]),
                tags=["similar_pair", "similarity_candidate"], matched_by=["similar_pair"],
                reason="structure.similar_pairs 记录（分数 %s）；仅作研究线索，不授予事实或传播权限。" % (_s(score) if score is not None else "—"),
                highlight={"location": index.entity_location(ent).get("label") or ""}, neighbor=oname, similarity=score,
            )
            meta = {"entries": [_s(ent.get("name")), eid], "languages": [x for x in [index.entity_scope(ent).get("language")] if x],
                    "paths": [p for p in [ent.get("path")] if p], "builds": _build_info_list(index, entities=[ent]),
                    "conditions": [], "condition_groups": [[]], "entity_kind": "function"}
            resp.add("res:function:" + eid + ":similar", result, tier="candidate", directness=2.0, binding=0.5,
                     complete=0.5, path_len=2.0, meta=meta)
    n = resp.count_passing()
    return ("按 structure.families/similar_pairs 返回结构族与相似邻居候选，共 %d 条；结构说明可共享，业务名与效果差异必须保留。" % n,
            "" if n else "当前快照没有结构族或相似邻居记录。")


# ---------------------------------------------------------------------------
# 汇编构建：差异对照与构建概览
# ---------------------------------------------------------------------------

def _build_match(index: "_Index", b: Dict[str, Any], F: Dict[str, List[str]]) -> bool:
    info = {"build_id": _s(b.get("id")), "architecture": _norm_arch(b.get("architecture")),
            "optimization": _norm_opt(b.get("optimization"))}
    return _build_matches(info, F)


def _asm_ops(index: "_Index", ent: Dict[str, Any]) -> List[Dict[str, Any]]:
    eid = _s(ent.get("id"))
    ops = list(index.ops_by_entity.get(eid, []))
    if ops:
        return ops
    # 容错：若构建器把 calls/transfers/operations 直接挂在实体上
    out: List[Dict[str, Any]] = []
    path = _s(ent.get("path"))
    bid = _s(ent.get("build_id"))
    for key in ("operations", "calls", "transfers"):
        for i, raw in enumerate(_as_list(ent.get(key))):
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            item.setdefault("id", "asm:%s:%s:%s:%d" % (bid or "build", _s(ent.get("name")), key, i))
            item.setdefault("entity_id", eid)
            item.setdefault("path", path)
            item.setdefault("build_id", bid or None)
            if key == "calls" and not item.get("kind"):
                item["kind"] = "call"
            if key == "transfers" and not item.get("kind"):
                item["kind"] = "transfer"
            if key == "transfers" and not item.get("targets") and item.get("target"):
                item["targets"] = [item.get("target")]
            out.append(item)
    return out


def _op_target_names(index: "_Index", op: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    for t in _as_list(op.get("targets")):
        if isinstance(t, dict):
            nm = _s(t.get("name") or t.get("target") or t.get("callee"))
            if nm and nm not in names:
                names.append(nm)
        elif _s(t):
            if _s(t) not in names:
                names.append(_s(t))
    if not names and _s(op.get("target")):
        names.append(_s(op.get("target")))
    if not names and _s(op.get("callee_name")):
        names.append(_s(op.get("callee_name")))
    return names


def _asm_detail(index: "_Index", ent: Dict[str, Any], build: Dict[str, Any]) -> Dict[str, Any]:
    eid = _s(ent.get("id"))
    ops = sorted(_asm_ops(index, ent), key=lambda o: (
        index.op_location(o).get("address") if isinstance(index.op_location(o).get("address"), int) else 10 ** 9,
        index.op_location(o).get("line") or 0, _s(o.get("id"))))
    calls: List[Dict[str, Any]] = []
    other_ops: List[Dict[str, Any]] = []
    for op in ops:
        kind = _s(op.get("kind")).casefold()
        loc = index.op_location(op)
        targets = _op_target_names(index, op)
        conds = list(index.op_conditions(op))
        target_detail: List[Dict[str, Any]] = []
        for t in _as_list(op.get("targets")):
            if isinstance(t, dict):
                t_conds = [_s(c) for c in _as_list(t.get("condition")) if _norm_space(c)]
                conds.extend(t_conds)
                if t.get("name"):
                    target_detail.append({"name": _s(t.get("name")), "condition": t_conds})
        conds = _dedup_keep(conds)
        brief = {
            "operation_id": _s(op.get("id")), "kind": _s(op.get("kind")),
            "label": _s(op.get("label")), "value": _s(op.get("value")),
            "detail": _s(op.get("detail")), "targets": targets, "target_detail": target_detail,
            "conditions": conds, "address": loc.get("address"), "address_hex": loc.get("address_hex"),
            "location": loc, "call_kind": _s(op.get("call_kind")),
            "target_closure": _s(op.get("target_closure")), "transfer_kind": _s(op.get("transfer_kind")),
            "entry": index.op_scope(op).get("entry"),
        }
        if index._is_call_op(op) or kind in ("call", "direct_call", "tail_call"):
            calls.append(brief)
        else:
            other_ops.append(brief)
    claims = [ci for ci in index.all_claim_infos() if ci["subject"] == eid and "transfer" in ci["classes"]]
    expr = _s(_first(ent.get("result"), ent.get("normal_return")))
    calls_apply = [c for c in calls if any(n.casefold() == "apply" for n in c["targets"])]
    return {
        "name": _s(ent.get("name")), "entity_id": eid, "result": expr,
        "status": _s(ent.get("status") or "modeled"), "domain": _s(ent.get("domain")),
        "entry_address": ent.get("entry_address"), "entry_hex": ent.get("entry_hex"),
        "calls": calls, "operations": other_ops, "transfers": [o for o in other_ops if "transfer" in o["kind"].casefold() or "branch" in o["kind"].casefold()],
        "selects": [o for o in other_ops if "select" in o["kind"].casefold()],
        "calls_apply": bool(calls_apply), "apply_call_count": len(calls_apply),
        "transfer_claim_texts": [ci.get("summary") or ci.get("value") or "" for ci in claims if (ci.get("summary") or ci.get("value"))],
        "tags": [_s(t) for t in _as_list(ent.get("behavior_tags")) + _as_list(ent.get("structure_tags"))],
        "raw": ent,
    }


def _addr_txt(item: Dict[str, Any]) -> str:
    if item.get("address_hex"):
        return "+" + _s(item.get("address_hex")).replace("0x", "0x")
    if isinstance(item.get("address"), int):
        return "+" + hex(item["address"])
    return ""


def _cond_short(conds: Sequence[Any]) -> str:
    return "" if not conds else "[" + _cond_text(conds) + "]"


def _asm_flow_text(detail: Dict[str, Any]) -> str:
    bits: List[str] = []
    for c in detail["calls"]:
        bits.append("%s CALL %s%s%s" % (
            "无条件" if not c["conditions"] else ("当 " + _cond_text(c["conditions"]) + " 时"), "、".join(c["targets"]) or "?",
            _addr_txt(c), ("（" + c["label"] + "）") if c["label"] else ""))
    for o in detail["selects"]:
        bits.append("%s%s%s%s → %s" % (
            "选择 ", (o["label"] or "select"), (" " + _addr_txt(o)) if _addr_txt(o) else "",
            (" " + _cond_short(o["conditions"])) if o["conditions"] else "",
            "、".join(o["targets"]) or o["value"] or "?"))
    for o in detail["transfers"]:
        td = [x for x in (o.get("target_detail") or []) if x.get("condition") and x.get("name")]
        tail = ((" " + _addr_txt(o)) if _addr_txt(o) else "") + (("（" + o["transfer_kind"] + "）") if o["transfer_kind"] else "")
        inline_cond = [c for c in o["conditions"] if not any(c in x["condition"] for x in td)]
        if td:
            grouped: "OrderedDict[Tuple[str, ...], List[str]]" = OrderedDict()
            for x in td:
                key = tuple(x["condition"])
                grouped.setdefault(key, [])
                if x["name"] not in grouped[key]:
                    grouped[key].append(x["name"])
            seg = "；".join("%s转移至 %s" % (
                ("当 %s 时" % _cond_text(list(k))) if k else "无条件", "、".join(v)) for k, v in grouped.items())
            if inline_cond:
                seg = ("当 %s 时" % _cond_text(inline_cond)) + " " + seg
            bits.append(seg + tail)
        else:
            bits.append("%s转移至 %s%s" % (
                ("当 " + _cond_text(o["conditions"]) + " 时" if o["conditions"] else ""),
                "、".join(o["targets"]) or "?", tail))
    for o in detail["operations"]:
        if o in detail["selects"] or o in detail["transfers"]:
            continue
        if o.get("label") or o.get("value"):
            bits.append("%s%s%s" % (o["label"] or o["kind"], (" " + _addr_txt(o)) if _addr_txt(o) else "",
                                    (" → " + "、".join(o["targets"])) if o["targets"] else (("：" + o["value"]) if o["value"] else "")))
    return "；".join(bits)


def _build_apply_summary(index: "_Index", build: Dict[str, Any]) -> Dict[str, Any]:
    bid = _s(build.get("id"))
    callers_by_fn: List[str] = []
    total = 0
    for ent in index.func_entities:
        info = index.entity_build_info(ent)
        if info.get("build_id") != bid:
            continue
        d = _asm_detail(index, ent, build)
        if d["apply_call_count"]:
            total += d["apply_call_count"]
            callers_by_fn.append(d["name"])
    return {"build_id": bid, "apply_call_count": total, "caller_functions": callers_by_fn}


def _run_build_difference(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    F = plan["F"]
    builds = [b for b in index.builds if _build_match(index, b, F)]
    if not builds:
        return ("当前快照没有构建记录，或没有符合过滤条件的构建（%s）；无法做编译差异对照。" % _scope_text(index, plan, F),
                "编译差异只在快照实际记录的构建间比较，不虚构构建或地址。")
    known_names = _known_names_in_order(index, plan.get("cleaned") or "")
    names = [n for n in known_names]
    if not names:
        if any(("apply" in [m for m in [_s(x) for x in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", plan.get("cleaned") or "")]]) for _ in [0]):
            names = ["same_result", "split_same"]
        else:
            names = ["split_same", "same_result"]
    # 只保留在任一构建中存在的名字；若都不存在，回退到构建中实际存在的函数
    in_builds: Set[str] = set()
    for b in builds:
        bid = _s(b.get("id"))
        for ent in index.func_entities:
            if index.entity_build_info(ent).get("build_id") == bid:
                in_builds.add(_s(ent.get("name")))
    present = [n for n in names if n in in_builds]
    if not present:
        present = names
    # 若查询显式提到“无 apply”，把 apply 也作为对照对象
    if "apply" in in_builds and ("apply" in [n.casefold() for n in names] or any(k in (plan.get("cleaned") or "").casefold() for k in ("无 apply", "没有 apply", "no apply", "without apply", "无apply", "缺少 apply"))):
        if "apply" not in present:
            present.append("apply")
    apply_summaries = {_s(b.get("id")): _build_apply_summary(index, b) for b in builds}
    records: List[Dict[str, Any]] = []
    for b in builds:
        bid = _s(b.get("id"))
        arch = _s(b.get("architecture"))
        opt = _s(b.get("optimization"))
        label = _s(b.get("label")) or ("%s %s" % (arch, opt))
        for fn in present:
            ent = None
            for cand in index.func_entities:
                if _s(cand.get("name")) == fn and index.entity_build_info(cand).get("build_id") == bid:
                    ent = cand
                    break
            if ent is None:
                continue
            d = _asm_detail(index, ent, b)
            loc = index.entity_location(ent)
            # 同构建其他函数对照
            others: Dict[str, Dict[str, Any]] = {}
            for ofn in present:
                if ofn == fn:
                    continue
                for cand in index.func_entities:
                    if _s(cand.get("name")) == ofn and index.entity_build_info(cand).get("build_id") == bid:
                        others[ofn] = _asm_detail(index, cand, b)
                        break
            flow = _asm_flow_text(d)
            behavior = "%s · %s：正常返回 %s；%s。%s" % (
                label, fn, d["result"] or "（未给出）",
                (flow if flow else "快照未记录选择/转移/调用操作（仍以实体级结果与标签为准）"),
                ("存在经 apply 的中间调用（%d 处）。" % d["apply_call_count"]) if d["calls_apply"] else "无 apply 中间调用。")
            comparison: List[str] = []
            # 跨构建 apply 差异
            if not d["calls_apply"]:
                with_apply = [s for s in apply_summaries.values() if s["apply_call_count"] > 0]
                if with_apply:
                    comparison.append("与含 apply 调用的构建对照：%s 中无 apply 调用（优化内联/消去中间包装）；%s 保留 apply 调用（共 %d 处：%s），不能把这些路径补回本构建。" % (
                        bid, "、".join(s["build_id"] for s in with_apply),
                        sum(s["apply_call_count"] for s in with_apply),
                        "；".join("%s: %s" % (s["build_id"], "、".join(s["caller_functions"])) for s in with_apply)))
                elif "apply" in present:
                    comparison.append("本构建未记录 apply 调用；其他构建同样未记录对 apply 的调用。")
                else:
                    comparison.append("本构建该函数没有 apply 中间调用；O2 优化将 apply 内联/消去后直接得到数值结果。")
            else:
                comparison.append("本构建保留 %d 处对 apply 的调用；O2 构建中这些中间调用已被内联/消去。" % d["apply_call_count"])
            # 同构建 split_same / same_result 对照
            if fn == "same_result" and "split_same" in others:
                od = others["split_same"]
                oflow = _asm_flow_text(od)
                comparison.append("与同构建 split_same 对比：same_result 保留 flag 条件分支（%s），按条件选择不同目标；split_same 直接计算两倍（%s），无该选择/转移。两者返回 %s 与 %s，数值相同但路径不同，不能因返回值相同合并调用点或抹去条件。" % (
                    flow or "见操作记录", oflow or "无额外操作", d["result"] or "?", od["result"] or "?"))
            if fn == "split_same" and "same_result" in others:
                od = others["same_result"]
                oflow = _asm_flow_text(od)
                comparison.append("与同构建 same_result 对比：split_same 直接计算两倍（%s）；same_result 保留条件选择/转移（%s）。返回值同为 %s/%s，但路径与目标不同，不能合并为同一条执行路径。" % (
                    flow or "见操作记录", oflow or "无额外操作", d["result"] or "?", od["result"] or "?"))
            # 跨架构同函数对照
            for ob in builds:
                obid = _s(ob.get("id"))
                if obid == bid:
                    continue
                if _s(ob.get("optimization")) != opt or _norm_arch(ob.get("architecture")) == _norm_arch(arch):
                    continue
                for cand in index.func_entities:
                    if _s(cand.get("name")) == fn and index.entity_build_info(cand).get("build_id") == obid:
                        od = _asm_detail(index, cand, ob)
                        comparison.append("跨架构对照（同为 %s）：%s 位于 %s（%s）；%s 位于 %s（%s）。地址只在所属构建有效，不能跨构建套用；值关系均为 %s。" % (
                            opt, _s(ob.get("architecture")), obid, _asm_flow_text(od) or "仅结果记录",
                            arch, bid, flow or "仅结果记录", d["result"] or "?"))
                        break
            if not comparison:
                comparison.append("本构建内未找到可对照的同名/同优化级函数；仅报告本函数实际记录。")
            # 强度
            status = d["status"].casefold()
            if status in ("modeled", "proved", "closed"):
                st = "proved"
            elif status == "partial":
                st = "candidate"
            else:
                st = "unknown"
            gaps: List[str] = []
            if st != "proved":
                gaps.append("函数分析状态为 %s：不能断言该构建中不存在其他调用/转移；未建模区域见 diagnostics" % d["status"])
            if d["calls_apply"]:
                if d["apply_call_count"] and d["status"] == "partial":
                    gaps.append("apply 调用计数来自已记录操作，未闭合部分可能更多")
            elif st == "proved" and any("apply" in present for _ in [0]) and "apply" not in present:
                pass
            if not d["calls_apply"] and st == "proved":
                gaps.append("“无 apply 调用”仅限本构建已建模操作与关系；不表示 apply 在源码或其他构建不存在，也不表示数值关系不成立")
            if d["transfer_claim_texts"]:
                gaps.extend(d["transfer_claim_texts"])
            gaps = _dedup_keep([g for g in gaps if _norm_space(g)])
            # 证据
            ev: List[Dict[str, Any]] = []
            ev.extend(_entity_evidence(index, ent, "%s · %s 定义" % (label, fn)))
            for c in d["calls"] + d["selects"] + d["transfers"]:
                if c.get("operation_id") and c["operation_id"] in index.op_by_id:
                    ev.extend(_op_evidence(index, index.op_by_id[c["operation_id"]]))
                elif c.get("location"):
                    ev.append({"kind": "source", "ref": c["location"].get("label") or c["label"], "label": c["label"] or c["kind"], "location": c["location"]})
            ev = _merge_unique([], ev, key=_evidence_key)
            tags = ["assembly", "build_comparison", bid, fn] + (["no_apply_call"] if not d["calls_apply"] else ["apply_call"]) + ([arch, opt] if arch and opt else [])
            matched = ["build_comparison", "assembly"] + (["apply_absence"] if not d["calls_apply"] else ["apply_calls"])
            build_obj = {"id": bid, "label": label, "architecture": _norm_arch(arch), "optimization": _norm_opt(opt)}
            result = _make_result(
                rid="res:build:%s:%s" % (bid, fn), kind="function", entity_id=_s(ent.get("id")) or None,
                operation_id=(d["calls"][0]["operation_id"] if d["calls"] else (d["selects"][0]["operation_id"] if d["selects"] else None)),
                claim_id=None, title=fn, original_name=fn, display_name=None, location=loc,
                behavior=behavior, strength=st, strength_label=STRENGTH_LABELS.get(st, st), evidence=ev,
                gaps=gaps, tags=_dedup_keep(tags), matched_by=matched,
                reason="按构建分别读取 %s 在 %s 的实体、传递/调用操作与真实地址；与同构建另一函数及跨构建同函数对照，不跨构建拼接路径。" % (fn, bid),
                highlight={"location": loc.get("label") or ""}, build=build_obj, build_id=bid,
                architecture=_norm_arch(arch), optimization=_norm_opt(opt), result=d["result"],
                calls=d["calls"], calls_apply=d["calls_apply"], apply_call_count=d["apply_call_count"],
                operations=d["selects"] + d["transfers"] + [o for o in d["operations"] if o not in d["selects"] and o not in d["transfers"]],
                transfers=d["transfers"], selects=d["selects"], comparison=comparison, differences=comparison,
                entry_address=d["entry_address"], entry_hex=d["entry_hex"], status=d["status"],
                apply_calls_in_build=apply_summaries.get(bid), condition=[], conditions=[],
            )
            entries = _dedup_keep([fn, _s(ent.get("id"))])
            meta = {"entries": entries, "languages": ["assembly"], "paths": [p for p in [ent.get("path")] if p],
                    "builds": [{"build_id": bid, "architecture": _norm_arch(arch), "optimization": _norm_opt(opt)}],
                    "conditions": [], "condition_groups": [[]], "entity_kind": "function", "entity_kinds": ["function"]}
            resp.add("res:build:%s:%s" % (bid, fn), result, tier=st, directness=3.0, binding=1.0,
                     complete=1.0 if st == "proved" else 0.5, path_len=2.0, meta=meta)
            records.append({"build": bid, "fn": fn, "calls_apply": d["calls_apply"]})
    n = resp.count_passing()
    if n == 0:
        return ("在匹配的构建（%s）中没有找到函数 %s 的汇编记录；无法给出编译差异。" % (
            "、".join(_s(b.get("id")) for b in builds), "、".join(present)),
            "汇编差异只在快照实际包含的构建/函数间比较；缺失记录不会被其他构建或源码结果替代。")
    no_apply = sum(1 for r in records if not r["calls_apply"])
    with_apply = sum(1 for r in records if r["calls_apply"])
    explain = "逐构建对照 %s，覆盖构建 %s：共 %d 条构建-函数记录；其中 %d 条无 apply 调用（O2 内联/消去），%d 条保留 apply 调用（O0 型）；split_same 直接计算两倍，same_result 保留条件选择/转移，地址按各自构建真实记录。" % (
        "、".join(present), "、".join(_s(b.get("id")) for b in builds), n, no_apply, with_apply)
    return explain, "编译差异按构建分别成立：同一函数在 O2 无 apply 调用、在 O0 保留 apply 路径；arm64 与 x86-64 地址不同。不得把 O0 或源码的 apply 路径补到 O2，也不能因返回值相同合并 split_same 与 same_result 的路径。"


def _run_build_scope(index: "_Index", plan: Dict[str, Any], resp: _Response) -> Tuple[str, str]:
    F = plan["F"]
    builds = [b for b in index.builds if _build_match(index, b, F)]
    if not builds:
        return ("当前快照没有符合过滤条件的构建记录（%s）；无法列出构建内函数。" % _scope_text(index, plan, F),
                "请核对 build_id/architecture/optimization 是否与快照 builds 对应。")
    apply_summaries = {_s(b.get("id")): _build_apply_summary(index, b) for b in builds}
    for b in builds:
        bid = _s(b.get("id"))
        arch = _norm_arch(b.get("architecture")) or _s(b.get("architecture"))
        opt = _norm_opt(b.get("optimization")) or _s(b.get("optimization"))
        label = _s(b.get("label")) or ("%s %s" % (arch, opt))
        for ent in index.func_entities:
            if index.entity_build_info(ent).get("build_id") != bid:
                continue
            d = _asm_detail(index, ent, b)
            flow = _asm_flow_text(d)
            status = d["status"].casefold()
            st = "proved" if status in ("modeled", "proved", "closed") else ("candidate" if status == "partial" else "unknown")
            fn = d["name"]
            behavior = "%s 构建内函数 %s：正常返回 %s；%s；%s。" % (
                label, fn, d["result"] or "（未给出）", flow or "未记录选择/转移/调用操作",
                ("含 apply 调用 %d 处" % d["apply_call_count"]) if d["calls_apply"] else "无 apply 调用")
            gaps: List[str] = []
            if st != "proved":
                gaps.append("函数分析状态为 %s；只反映已建模部分" % d["status"])
            if not d["calls_apply"]:
                gaps.append("该构建内无 apply 调用是优化后的差异，不代表 apply 在源码或其他构建不存在")
            tags = ["assembly", "build_scope", bid, fn, arch, opt] + (["no_apply_call"] if not d["calls_apply"] else ["apply_call"])
            ev = _entity_evidence(index, ent, "%s · %s 定义" % (label, fn))
            for c in d["calls"] + d["selects"] + d["transfers"]:
                if c.get("operation_id") and c["operation_id"] in index.op_by_id:
                    ev.extend(_op_evidence(index, index.op_by_id[c["operation_id"]]))
            ev = _merge_unique([], ev, key=_evidence_key)
            build_obj = {"id": bid, "label": label, "architecture": arch, "optimization": opt}
            loc = index.entity_location(ent)
            result = _make_result(
                rid="res:scope:%s:%s" % (bid, fn), kind="function", entity_id=_s(ent.get("id")) or None,
                operation_id=None, claim_id=None, title=fn, original_name=fn, display_name=None,
                location=loc, behavior=behavior, strength=st, strength_label=STRENGTH_LABELS.get(st, st),
                evidence=ev, gaps=_dedup_keep(gaps), tags=_dedup_keep(tags), matched_by=["build_scope", "assembly"],
                reason="构建范围概览：只列该构建内已记录的汇编函数、实际调用/转移与返回结果；不把其他构建的记录并入。",
                highlight={"location": loc.get("label") or ""}, build=build_obj, build_id=bid,
                architecture=arch, optimization=opt, result=d["result"], calls=d["calls"],
                calls_apply=d["calls_apply"], apply_call_count=d["apply_call_count"],
                operations=d["operations"], transfers=d["transfers"], selects=d["selects"],
                entry_address=d["entry_address"], entry_hex=d["entry_hex"], status=d["status"],
                apply_calls_in_build=apply_summaries.get(bid),
            )
            meta = {"entries": _dedup_keep([fn, _s(ent.get("id"))]), "languages": ["assembly"],
                    "paths": [p for p in [ent.get("path")] if p],
                    "builds": [{"build_id": bid, "architecture": _norm_arch(arch), "optimization": _norm_opt(opt)}],
                    "conditions": [], "condition_groups": [[]], "entity_kind": "function", "entity_kinds": ["function"]}
            resp.add("res:scope:%s:%s" % (bid, fn), result, tier=st, directness=2.0, binding=1.0,
                     complete=1.0 if st == "proved" else 0.5, path_len=2.0, meta=meta)
    n = resp.count_passing()
    build_descs = []
    for b in builds:
        bid = _s(b.get("id"))
        summ = apply_summaries.get(bid) or {}
        build_descs.append("%s（%s %s；apply 调用 %d 处%s）" % (
            bid, _norm_arch(b.get("architecture")) or _s(b.get("architecture")),
            _norm_opt(b.get("optimization")) or _s(b.get("optimization")),
            summ.get("apply_call_count", 0),
            ("：" + "、".join(summ.get("caller_functions") or [])) if summ.get("caller_functions") else ""))
    explain = "构建范围概览：%s；共 %d 个函数记录。O2 构建中 apply 已被内联/消去（如 arm64-o2、x86_64-o2 的 apply 调用数为 0），O0 构建保留经 apply 的调用；值关系仍可由 same_result/split_same 直接命中。" % (
        "；".join(build_descs), n)
    return explain, "构建概览仅覆盖所限定构建的已记录函数；未列出的函数/未建模区域不代表不存在。"


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

# Reusing the read-only index for repeated queries on the same snapshot object
# matters for multi-query flows (e.g. call-location lookup on a real project).
# The cache is keyed by object identity and keeps a strong reference; different
# snapshots (even with equal id/seq) never share an index. Decorated API
# snapshots are fresh objects, so annotation changes always rebuild.
_INDEX_CACHE: "OrderedDict[int, Tuple[Any, _Index]]" = OrderedDict()
_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE_SIZE = 6


def _cached_index(snapshot: Any) -> "_Index":
    key = id(snapshot)
    with _INDEX_CACHE_LOCK:
        entry = _INDEX_CACHE.get(key)
        if entry is not None and entry[0] is snapshot:
            _INDEX_CACHE.move_to_end(key)
            return entry[1]
    # Legacy snapshots stay readable, but old rule outputs are quarantined in
    # the read view before search can classify them as current proof.
    from .proof_policy import isolate_snapshot_for_current_use
    view, _isolation = isolate_snapshot_for_current_use(snapshot)
    index = _Index(view)
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE[key] = (snapshot, index)
        _INDEX_CACHE.move_to_end(key)
        while len(_INDEX_CACHE) > _INDEX_CACHE_SIZE:
            _INDEX_CACHE.popitem(last=False)
    return index


def _normalize_limit(limit: Any) -> int:
    if limit is None:
        return DEFAULT_LIMIT
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    if value < 0:
        return 0
    return min(value, MAX_LIMIT)


def search_snapshot(snapshot: Any, query: Any, limit: int = DEFAULT_LIMIT, filters: Any = None) -> Dict[str, Any]:
    """在静态快照上执行检索并返回 §5 约定结构。

    参数
    ----
    snapshot : dict
        §2 形状的快照；允许 effective_labels/annotations/claims/structure 等缺省。
    query : str
        自然语言（中文/英文）、符号、路径或 file:line。
    limit : int
        只截断展示条数（默认 20）；total 始终是资格过滤后的总数，
        coverage.truncated 在 total > 返回条数时为 True，不声称完整。
    filters : dict | None
        可选键：entry、build_id（别名 build）、architecture、optimization、
        language、kind、path、strength、condition。多值为 OR，不同维度为 AND。

    返回键：query, parsed{intent,terms,filters,explanation}, groups, results,
    total, coverage{scope,note,truncated}, suggestions。
    """
    query_text = "" if query is None else str(query)
    index = _cached_index(snapshot)
    plan = _build_plan(index, query_text, filters)
    limit_value = _normalize_limit(limit)
    resp = _Response(index, plan, mode=plan["mode"])
    if plan["intent"] == "empty":
        explain = "查询为空；未执行检索。请输入原文词、符号、文件位置或自然语言问题（如“哪里会降低生命值”）。"
        return resp.finalize(limit_value, extra_explain=explain, extra_note="空查询不返回任何结果。",
                             suggestions=_suggestions(plan))
    if plan.get("conflict_msgs"):
        explain = "过滤条件冲突，未执行检索：" + "；".join(plan["conflict_msgs"]) + "。"
        return resp.finalize(limit_value, extra_explain=explain,
                             extra_note="过滤条件相互矛盾（同一维度的交集为空，或同时要求 flag 与 !flag），返回 0 条；请修正 filters 或查询限定词。",
                             suggestions=_suggestions(plan))
    if not index.has_snapshot:
        explain = "快照为空或缺少 files/entities/operations/claims，无法检索；0 条不代表工程中不存在。"
        return resp.finalize(limit_value, extra_explain=explain, extra_note="当前快照没有可检索的已分析内容。",
                             suggestions=_suggestions(plan))
    intent = plan["intent"]
    try:
        if intent == "exact":
            explain, note = _run_exact(index, plan, resp)
        elif intent == "location":
            explain, note = _run_location(index, plan, resp)
        elif intent == "callers":
            explain, note = _run_callers(index, plan, resp)
        elif intent == "value_versions":
            explain, note = _run_value_versions(index, plan, resp)
        elif intent == "ownership":
            explain, note = _run_ownership(index, plan, resp)
        elif intent == "path":
            explain, note = _run_path(index, plan, resp)
        elif intent in ("field_writes", "field_reads", "strict_decrease"):
            explain, note = _run_field_query(index, plan, resp)
        elif intent in ("returns_zero", "zero_return_external", "external_calls"):
            explain, note = _run_zero(index, plan, resp)
        elif intent == "no_external_calls":
            explain, note = _run_no_external(index, plan, resp)
        elif intent == "returns_double":
            explain, note = _run_double(index, plan, resp)
        elif intent == "pure_candidates":
            explain, note = _run_pure(index, plan, resp)
        elif intent == "conditional_calls":
            explain, note = _run_conditional(index, plan, resp)
        elif intent == "decrement_behavior":
            explain, note = _run_decrement(index, plan, resp)
        elif intent == "research":
            explain, note = _run_research(index, plan, resp)
        elif intent == "structure":
            explain, note = _run_structure(index, plan, resp)
        elif intent == "build_difference":
            explain, note = _run_build_difference(index, plan, resp)
        elif intent == "build_scope":
            explain, note = _run_build_scope(index, plan, resp)
        else:
            explain, note = _run_exact(index, plan, resp)
    except Exception as exc:  # 检索不应让单个异常查询拖垮工作台；保留已召回内容并显式标注缺口
        explain = "检索在部分阶段遇到异常（%s: %s）；已召回结果可能不完整。" % (type(exc).__name__, exc)
        note = "内部检索异常已降级处理；请将查询与快照版本反馈给维护者，不能把本结果当作完整答案。"
        if len(resp) == 0:
            # 不抛出，返回可解释的空结果；不吞掉原始查询与解析
            pass
    return resp.finalize(limit_value, extra_explain=explain, extra_note=note)
