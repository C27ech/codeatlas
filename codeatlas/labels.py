"""CodeAtlas 语义传播与有效标签装饰（``labels.py``）.

本模块只负责“批注 → 当前快照的有效标签 / 传播范围”的确定性计算，不读写数据库，
不发起模型请求。``enrichment.py``、``store``/API 层与搜索层可直接调用。

公开接口（稳定）
----------------
``effective_annotations(annotations, snapshot) -> list[dict]``
    按批次时间语义过滤批注并以 ``id`` 稳定排序：
    ``valid_from_seq <= snapshot.seq`` 且（``revoked_at_seq is None`` 或
    ``revoked_at_seq > snapshot.seq``）且 ``target_id`` 在快照实体中存在。
    另外排除显式终态（``status`` 为 revoked/rejected/dismissed/superseded/
    inactive/deleted）。``status == "conflict"`` 的记录仍视为有效记录（供展示与
    冲突复核），是否冻结由“同目标有效 kind=name 批注的名称集合”动态判定，
    因此撤销其中一条后剩余名称自动恢复传播，不依赖调用方回写 status。
    返回深拷贝，不修改入参。

``decorate_snapshot(snapshot, annotations=None) -> dict``
    返回快照深拷贝，并覆盖/写入：
    - ``annotations``：上述有效批注列表（按 id 排序；``annotations=None`` 时取
      ``snapshot["annotations"]``）；
    - ``effective_labels``：``{"entities": {...}, "operations": {...}}``。
    不修改入参；对已装饰快照重复调用结果幂等。

``build_effective_labels(snapshot, annotations=None) -> dict``
    仅计算 ``effective_labels``（不复制整个快照），便于 API 在 revoke/confirm 后
    返回最新值。

``propagate_annotation(annotation, snapshot, annotations=None) -> dict``
    单个 ``kind="name"`` 批注的传播预览，返回
    ``{"entity_ids": [...], "operations": {op_id: {"field_label", "role_labels",
    "annotation_ids"}}}``。若批注在快照 seq 上尚未生效、已撤销、目标不存在、
    非 name 批注，或同目标存在不同 display_name 的有效 name 批注（冲突冻结），
    返回空的 ``entity_ids`` 与 ``operations``。

``check_conflicts(annotations, target_id, display_name, snapshot, allow_same=True,
exclude_id=None) -> list[dict]``
    返回与待创建名称冲突的有效 name 批注列表。``allow_same=True``（默认）时
    同名批注视为兼容；``allow_same=False`` 时同名也算冲突（用于去重校验）。
    ``exclude_id`` 可排除正在修正的批注自身。

``annotation_evidence_valid(annotation, snapshot) -> bool``
``annotation_evidence_issues(annotation, snapshot) -> list[str]``
    校验批注目标/证据引用：以 ``op:``/``claim:``/``fn:``/``field:`` 等已知前缀
    开头的引用必须存在于快照；``entity_id``、``claim_id``、``operation_id`` 等
    必须存在；带路径的位置必须来自快照文件；自由文本依据（如
    ``"read_health_bar → health_bar"``、``"B03"``、``"task_…"``）允许。
    无 ``evidence`` 的批注视为合法（用户可仅依据描述命名）。

传播规则（与 ``docs/INTERNAL_CONTRACT.md`` §4 一致）
----------------------------------------------------
* 字段目标：只沿“同一字段实体”传播。
  - ``READS`` / ``WRITES`` 关系（op ↔ field，任一方向）以及 ``location.entity_id``、
    ``field_entity`` 等显式字段实体引用 → 对应操作得到 ``field_label = "候选 {名}"``；
  - 调用实参来源 ``arg_origins``（也兼容 ``arg_sources``/``arg_origin_ids``，
    元素可为字段实体 id 或 ``{"entity_id": ...}``）→ 在调用点添加
    ``role_labels``，文案保持 ``"候选 {名}"`` 前缀。同一函数内该调用前有该字段的
    READ 且有后置/同函数 WRITE 时写 ``"候选 {名}（更新前值）"``；仅读取上下文写
    ``"候选 {名}（读取值）"``；否则写 ``"候选 {名}（实参值）"``。缺失
    ``arg_origins`` 时不猜测，只做 READS/WRITES（稳健降级）。
  - 绝不按名称匹配：不会传播到其他 owner 的同名字段、通用函数本身、同名局部值、
    结构族或其他相似函数；结构族只共享计算说明。
* 函数目标：只作用于该实体自身，以及明确以实体 id 直接引用该声明的操作
  （``callee_entity``、``targets[].entity_id``、``CALLS``/``MAY_CALL``/
  ``REFERS_TO``/``BINDS``/``TRANSFERS_TO`` 关系的 op 端点）；不按名字匹配。
  这些操作的 ``field_label`` 记为 ``"候选 {函数候选名}"``。
* 其他实体（type/file 等）：只产生实体标签，不向操作传播。

冲突与同名合并
--------------
* 同目标存在 ≥2 个不同 ``display_name`` 的有效 ``kind="name"`` 批注：实体条目
  ``has_conflict=True, display_name=None, display_name_zh=None, aliases=[]``，
  ``annotation_ids`` 列出全部冲突批注；该目标不向任何操作传播名称。
* 同目标多个批注同名视为兼容：``display_name`` 取该名称；``display_name_zh`` /
  ``aliases`` 按优先级（user > rule > model，其次 confirmed，再按 id）合并去重；
  ``source`` 取优先级最高者（user 优先）；``confirmed`` 为任一为 True；
  ``annotation_ids`` 列出全部同名批注 id。display_name 比较使用去首尾空白后的
  精确字符串（区分大小写）。
* 撤销后条目立即消失；冲突中撤销一条则剩余名称恢复传播。

限制
----
* 传播只依据快照中“显式字段实体 id / 函数实体 id”；没有实体 id 佐证的
  ``arg_origins`` 不参与传播。若 lead 的调用 op 未写 ``arg_origins``，仅
  READS/WRITES 生效。
* ``kind="role"/"concept"/"note"`` 批注当前不参与名称或角色标签传播，只保留在
  ``annotations`` 列表，可由上层展示。
"""

from __future__ import annotations

import copy
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

__all__ = [
    "SOURCE_PRIORITY",
    "TERMINAL_ANNOTATION_STATUSES",
    "effective_annotations",
    "decorate_snapshot",
    "build_effective_labels",
    "propagate_annotation",
    "check_conflicts",
    "annotation_evidence_valid",
    "annotation_evidence_issues",
]

#: 同名批注合并时的来源优先级（数值越小越优先；user 优先）。
SOURCE_PRIORITY = {"user": 0, "rule": 1, "model": 2}

#: 显式终态：即便缺少 revoked_at_seq 也不再作为有效批注。
TERMINAL_ANNOTATION_STATUSES = frozenset(
    {"revoked", "rejected", "dismissed", "superseded", "inactive", "deleted", "invalid"}
)

_ID_PREFIXES = (
    "op", "claim", "fn", "field", "type", "file", "dir", "rel", "family", "asm",
    "build", "snap", "ann", "task", "entity", "module",
)
_ID_RE = re.compile(r"^(?:%s):" % "|".join(_ID_PREFIXES))


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _snapshot_seq(snapshot: Any) -> int:
    if not isinstance(snapshot, dict):
        return 0
    try:
        return int(snapshot.get("seq") or 0)
    except (TypeError, ValueError):
        return 0


def _annotation_seq(annotation: Dict[str, Any], key: str, default: Optional[int]) -> Optional[int]:
    raw = annotation.get(key, default)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _entity_map(snapshot: Any) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(snapshot, dict):
        return out
    for entity in snapshot.get("entities") or []:
        if isinstance(entity, dict) and isinstance(entity.get("id"), str):
            out.setdefault(entity["id"], entity)
    return out


def _operation_map(snapshot: Any) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(snapshot, dict):
        return out
    for op in snapshot.get("operations") or []:
        if isinstance(op, dict) and isinstance(op.get("id"), str):
            out.setdefault(op["id"], op)
    return out


def _annotation_id(annotation: Any) -> str:
    if isinstance(annotation, dict):
        return str(annotation.get("id") or "")
    return ""


def _is_name_annotation(annotation: Any) -> bool:
    """是否为携带非空 display_name 的 name 批注（缺失 kind 且有 display_name 时宽容视为 name）。"""
    if not isinstance(annotation, dict):
        return False
    kind = annotation.get("kind")
    if kind not in (None, "", "name"):
        return False
    name = annotation.get("display_name")
    return isinstance(name, str) and bool(name.strip())


def _effective_name(annotation: Dict[str, Any]) -> str:
    return str(annotation.get("display_name") or "").strip()


def _is_temporally_effective(annotation: Any, snapshot: Any, entity_ids: Optional[Set[str]] = None) -> bool:
    if not isinstance(annotation, dict):
        return False
    seq = _snapshot_seq(snapshot)
    valid_from = _annotation_seq(annotation, "valid_from_seq", 0)
    if valid_from is None:
        valid_from = 0
    if valid_from > seq:
        return False
    revoked_at = _annotation_seq(annotation, "revoked_at_seq", None)
    if revoked_at is not None and revoked_at <= seq:
        return False
    if annotation.get("revoked") is True:
        return False
    status = str(annotation.get("status") or "active").strip().lower()
    if status in TERMINAL_ANNOTATION_STATUSES:
        return False
    target = annotation.get("target_id")
    if not isinstance(target, str) or not target:
        return False
    if entity_ids is None:
        entity_ids = set(_entity_map(snapshot))
    if target not in entity_ids:
        return False
    return True


def effective_annotations(annotations: Sequence[Dict[str, Any]], snapshot: Any) -> List[Dict[str, Any]]:
    """返回在 ``snapshot.seq`` 时生效的批注（按 id 稳定排序的深拷贝）。

    生效条件：``valid_from_seq <= snapshot.seq`` 且（``revoked_at_seq is None``
    或 ``revoked_at_seq > snapshot.seq``）且目标实体存在。显式终态
    （revoked/rejected/...）也被排除；``status == "conflict"`` 保留为有效记录。
    同一 id 重复时保留第一条。不修改入参。
    """
    entity_ids = set(_entity_map(snapshot))
    seen: Set[str] = set()
    out: List[Dict[str, Any]] = []
    for annotation in annotations or []:
        if not _is_temporally_effective(annotation, snapshot, entity_ids):
            continue
        aid = _annotation_id(annotation)
        if aid and aid in seen:
            continue
        if aid:
            seen.add(aid)
        out.append(copy.deepcopy(annotation))
    out.sort(key=lambda a: _annotation_id(a))
    return out


def _source_rank(annotation: Dict[str, Any]) -> int:
    source = str(annotation.get("source") or "").strip().lower()
    return SOURCE_PRIORITY.get(source, 3)


def _annotation_sort_key(annotation: Dict[str, Any]) -> Tuple[int, int, str]:
    return (
        _source_rank(annotation),
        0 if annotation.get("confirmed") else 1,
        _annotation_id(annotation),
    )


def _ordered(annotations: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(list(annotations), key=_annotation_sort_key)


def _unique_strings(values: Iterable[Any]) -> List[str]:
    out: List[str] = []
    for value in values or []:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if text and text not in out:
            out.append(text)
    return out


# ---------------------------------------------------------------------------
# 名称分组与实体标签
# ---------------------------------------------------------------------------

def _name_groups(annotations: Sequence[Dict[str, Any]], entity_ids: Set[str]) -> Dict[str, Dict[str, Any]]:
    """按目标聚合有效 name 批注，检测“不同 display_name”冲突。"""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for annotation in annotations:
        if not _is_name_annotation(annotation):
            continue
        target = annotation.get("target_id")
        if not isinstance(target, str) or target not in entity_ids:
            continue
        grouped.setdefault(target, []).append(annotation)

    result: Dict[str, Dict[str, Any]] = {}
    for target, anns in grouped.items():
        anns_sorted = sorted(anns, key=lambda a: _annotation_id(a))
        names: Dict[str, List[Dict[str, Any]]] = {}
        for annotation in anns_sorted:
            names.setdefault(_effective_name(annotation), []).append(annotation)
        result[target] = {
            "target_id": target,
            "annotations": anns_sorted,
            "names": names,
            "has_conflict": len(names) > 1,
        }
    return result


def _entity_entry(target: str, group: Dict[str, Any], entity: Dict[str, Any]) -> Dict[str, Any]:
    original_name = entity.get("name")
    if not isinstance(original_name, str) or not original_name:
        original_name = target.rsplit(".", 1)[-1] if "." in target else target
    anns = group["annotations"]
    annotation_ids = sorted({_annotation_id(a) for a in anns if _annotation_id(a)})

    if group.get("has_conflict"):
        primary = _ordered(anns)[0] if anns else {}
        return {
            "display_name": None,
            "original_name": original_name,
            "kind": "candidate",
            "source": primary.get("source") or "model",
            "confirmed": any(bool(a.get("confirmed")) for a in anns),
            "has_conflict": True,
            "display_name_zh": None,
            "aliases": [],
            "annotation_ids": annotation_ids,
        }

    ordered = _ordered(anns)
    primary = ordered[0] if ordered else {}
    display_name = _effective_name(primary) if ordered else None
    zh = ""
    for annotation in ordered:
        candidate = annotation.get("display_name_zh")
        if isinstance(candidate, str) and candidate.strip():
            zh = candidate.strip()
            break
    aliases: List[str] = []
    for annotation in ordered:
        aliases.extend(_unique_strings(annotation.get("aliases") or []))
    aliases = _unique_strings(aliases)
    return {
        "display_name": display_name,
        "original_name": original_name,
        "kind": "candidate",
        "source": primary.get("source") or "model",
        "confirmed": any(bool(a.get("confirmed")) for a in anns),
        "has_conflict": False,
        "display_name_zh": zh,
        "aliases": aliases,
        "annotation_ids": annotation_ids,
    }


# ---------------------------------------------------------------------------
# 操作 → 字段 / 函数 的显式关联
# ---------------------------------------------------------------------------

def _normalise_field_ref(value: Any) -> Optional[str]:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, dict):
        for key in ("entity_id", "field_entity", "field_entity_id", "id"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
    return None


def _op_line(op: Dict[str, Any]) -> int:
    line = op.get("line")
    if isinstance(line, (int, float)):
        return int(line)
    span = op.get("span")
    if isinstance(span, dict):
        try:
            return int(span.get("start_line") or span.get("line") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _op_function_key(op: Dict[str, Any]) -> Optional[Tuple[Any, Any]]:
    """操作所属函数/入口的近似键：优先 entity_id，其次 (path, function)。"""
    entity_id = op.get("entity_id")
    if isinstance(entity_id, str) and entity_id:
        return (entity_id, None)
    path = op.get("path")
    function = op.get("function")
    if isinstance(path, str) and path:
        return (path, function)
    return None


def _looks_like_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.match(value.strip()))


def _arg_origin_pairs(op: Dict[str, Any]) -> List[Tuple[int, str]]:
    """读取 call op 的实参来源字段实体 id 列表（索引, 字段实体 id）。

    兼容 ``arg_origins`` / ``arg_sources`` / ``arg_origin_ids`` /
    ``argument_origins``；元素可为字符串或 ``{"entity_id": ...}``；缺失时返回 []，
    不按实参名字猜测。
    """
    raw: Any = None
    for key in ("arg_origins", "arg_sources", "arg_origin_ids", "argument_origins"):
        if op.get(key) is not None:
            raw = op.get(key)
            break
    items: List[Any]
    if isinstance(raw, dict):
        items = [raw[k] for k in sorted(raw, key=lambda x: (str(type(x)), str(x)))]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return []
    pairs: List[Tuple[int, str]] = []
    for index, item in enumerate(items):
        if isinstance(item, str) and item:
            pairs.append((index, item))
        elif isinstance(item, dict):
            value = item.get("entity_id") or item.get("field_entity") or item.get("id")
            if isinstance(value, str) and value:
                pairs.append((index, value))
    return pairs


def _collect_field_ops(snapshot: Any, field_id: str) -> Dict[str, Any]:
    """收集与某字段实体显式关联的读写操作与实参来源。"""
    ops = [op for op in (snapshot.get("operations") or []) if isinstance(op, dict)]
    op_by_id = {op["id"]: op for op in ops if isinstance(op.get("id"), str)}
    relations = [rel for rel in (snapshot.get("relations") or []) if isinstance(rel, dict)]

    read_ids: Set[str] = set()
    write_ids: Set[str] = set()
    origin_indexes: Dict[str, Set[int]] = {}

    # 1) READS / WRITES 关系（op → field，或反向）。
    for rel in relations:
        rtype = str(rel.get("type") or "").strip().upper()
        if rtype not in ("READS", "WRITES"):
            continue
        src, dst = rel.get("source"), rel.get("target")
        op_id: Optional[str] = None
        if dst == field_id and isinstance(src, str) and src in op_by_id:
            op_id = src
        elif src == field_id and isinstance(dst, str) and dst in op_by_id:
            op_id = dst
        if op_id:
            (read_ids if rtype == "READS" else write_ids).add(op_id)

    # 2) 操作自身的字段实体引用：field_entity / location.entity_id 等。
    for op in ops:
        op_id = op.get("id")
        if not isinstance(op_id, str):
            continue
        refs: Set[str] = set()
        for key in ("field_entity", "field_entity_id", "field_id"):
            value = _normalise_field_ref(op.get(key))
            if value:
                refs.add(value)
        location = op.get("location")
        if isinstance(location, dict):
            value = _normalise_field_ref(location)
            if value:
                refs.add(value)
        if field_id not in refs:
            continue
        kind = str(op.get("kind") or "").strip().lower()
        if "write" in kind or "store" in kind or "assign" in kind:
            write_ids.add(op_id)
        elif "read" in kind or "load" in kind:
            read_ids.add(op_id)
        elif op.get("new_value") is not None or op.get("old_value") is not None:
            write_ids.add(op_id)
        else:
            read_ids.add(op_id)

    # 3) 调用实参来源 arg_origins。
    for op in ops:
        op_id = op.get("id")
        if not isinstance(op_id, str):
            continue
        for index, origin in _arg_origin_pairs(op):
            if origin == field_id:
                origin_indexes.setdefault(op_id, set()).add(index)

    # 4) 可选的 ARG_ORIGIN 关系（契约未强制；出现时一并识别）。
    for rel in relations:
        rtype = str(rel.get("type") or "").strip().upper()
        if rtype not in ("ARG_ORIGIN", "ARGUMENT_ORIGIN", "ARG_SOURCE"):
            continue
        if rel.get("target") != field_id:
            continue
        src = rel.get("source")
        if not isinstance(src, str) or src not in op_by_id:
            continue
        qualifiers = rel.get("qualifiers") if isinstance(rel.get("qualifiers"), dict) else {}
        index: Any = qualifiers.get("index", qualifiers.get("arg_index", rel.get("index", rel.get("arg_index", 0))))
        try:
            index = int(index)
        except (TypeError, ValueError):
            index = 0
        origin_indexes.setdefault(src, set()).add(index)

    reads = sorted((op_by_id[i] for i in read_ids if i in op_by_id), key=lambda o: (_op_line(o), str(o.get("id"))))
    writes = sorted((op_by_id[i] for i in write_ids if i in op_by_id), key=lambda o: (_op_line(o), str(o.get("id"))))
    origins: List[Tuple[Dict[str, Any], List[int]]] = []
    for op_id in sorted(origin_indexes, key=lambda i: (_op_line(op_by_id.get(i, {})), i)):
        op = op_by_id.get(op_id)
        if op is not None:
            origins.append((op, sorted(origin_indexes[op_id])))
    return {
        "reads": reads,
        "writes": writes,
        "origins": origins,
        "read_ids": read_ids,
        "write_ids": write_ids,
        "op_ids": read_ids | write_ids | set(origin_indexes),
    }


def _collect_function_ref_ops(snapshot: Any, function_id: str) -> List[Dict[str, Any]]:
    """收集明确以实体 id 直接引用某函数声明的操作（不按名字匹配）。"""
    ops = [op for op in (snapshot.get("operations") or []) if isinstance(op, dict)]
    op_by_id = {op["id"]: op for op in ops if isinstance(op.get("id"), str)}
    ref_ids: Set[str] = set()

    for op in ops:
        op_id = op.get("id")
        if not isinstance(op_id, str):
            continue
        if op.get("callee_entity") == function_id:
            ref_ids.add(op_id)
        targets = op.get("targets")
        if isinstance(targets, list):
            for target in targets:
                target_id = target.get("entity_id") if isinstance(target, dict) else target
                if target_id == function_id:
                    ref_ids.add(op_id)
        bindings = op.get("binding_entity_id") or op.get("callee_entity_id")
        if bindings == function_id:
            ref_ids.add(op_id)

    relation_types = {"CALLS", "MAY_CALL", "REFERS_TO", "BINDS", "TRANSFERS_TO"}
    for rel in snapshot.get("relations") or []:
        if not isinstance(rel, dict):
            continue
        if str(rel.get("type") or "").strip().upper() not in relation_types:
            continue
        src, dst = rel.get("source"), rel.get("target")
        if dst == function_id and isinstance(src, str) and src in op_by_id:
            ref_ids.add(src)
        elif src == function_id and isinstance(dst, str) and dst in op_by_id:
            ref_ids.add(dst)

    return sorted((op_by_id[i] for i in ref_ids), key=lambda o: (_op_line(o), str(o.get("id"))))


# ---------------------------------------------------------------------------
# 传播：生成操作级标签
# ---------------------------------------------------------------------------

def _arg_text(op: Dict[str, Any], index: int) -> str:
    args = op.get("args")
    if isinstance(args, (list, tuple)) and 0 <= index < len(args):
        value = args[index]
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            return str(value.get("text") or value.get("expr") or value.get("value") or "")
    return ""


def _role_label_text(
    op: Dict[str, Any],
    index: int,
    field_ops: Dict[str, Any],
    display_name: str,
) -> str:
    """生成调用点实参角色文案，始终以 ``候选 {display_name}`` 开头。"""
    fn_key = _op_function_key(op)
    reads = [r for r in field_ops.get("reads", []) if fn_key is not None and _op_function_key(r) == fn_key]
    writes = [w for w in field_ops.get("writes", []) if fn_key is not None and _op_function_key(w) == fn_key]
    call_line = _op_line(op)
    read_before = any(_op_line(r) <= call_line for r in reads) or bool(reads)
    write_after = any(_op_line(w) >= call_line for w in writes) or bool(writes)

    arg_text = _arg_text(op, index).strip().lower()
    before_hints = ("before", "old", "prev", "prior", "amount")
    if writes and (read_before or write_after):
        # 字段更新函数内的调用：旧值先读、调用后写回。
        return "候选 %s（更新前值）" % display_name
    if reads and writes:
        return "候选 %s（更新前值）" % display_name
    if reads:
        return "候选 %s（读取值）" % display_name
    callee = str(op.get("callee_name") or op.get("function") or "").strip().lower()
    if any(token in callee for token in ("bar", "display", "render", "show", "view", "read")):
        return "候选 %s（读取值）" % display_name
    if arg_text and any(token in arg_text for token in before_hints) and writes:
        return "候选 %s（更新前值）" % display_name
    return "候选 %s（实参值）" % display_name


def _merge_operation(
    operations: Dict[str, Dict[str, Any]],
    op_id: str,
    field_label: Optional[str],
    role_labels: Optional[List[Dict[str, Any]]],
    annotation_ids: Sequence[str],
) -> None:
    entry = operations.get(op_id)
    if entry is None:
        entry = {"field_label": None, "role_labels": [], "annotation_ids": []}
        operations[op_id] = entry
    if field_label is not None and entry["field_label"] is None:
        entry["field_label"] = field_label
    existing = {(r.get("index"), r.get("label")): r for r in entry["role_labels"]}
    for role in role_labels or []:
        key = (role.get("index"), role.get("label"))
        if key in existing:
            merged = set(existing[key].get("annotation_ids") or []) | set(role.get("annotation_ids") or [])
            existing[key]["annotation_ids"] = sorted(merged)
        else:
            new_role = {
                "index": role.get("index"),
                "label": role.get("label"),
                "annotation_ids": sorted({str(i) for i in (role.get("annotation_ids") or []) if i}),
            }
            entry["role_labels"].append(new_role)
            existing[key] = new_role
    ids = set(entry.get("annotation_ids") or [])
    ids.update(str(i) for i in annotation_ids if i)
    entry["annotation_ids"] = sorted(ids)


def _operations_for_group(
    snapshot: Any,
    target_id: str,
    target_kind: Optional[str],
    display_name: str,
    annotation_ids: Sequence[str],
) -> Dict[str, Dict[str, Any]]:
    """计算一个非冲突名称组应传播到的操作标签。"""
    operations: Dict[str, Dict[str, Any]] = {}
    field_label = "候选 %s" % display_name

    if target_kind == "function":
        for op in _collect_function_ref_ops(snapshot, target_id):
            op_id = op.get("id")
            if isinstance(op_id, str):
                _merge_operation(operations, op_id, field_label, None, annotation_ids)
    elif target_kind == "field":
        field_ops = _collect_field_ops(snapshot, target_id)
        for op in field_ops["reads"] + field_ops["writes"]:
            op_id = op.get("id")
            if isinstance(op_id, str):
                _merge_operation(operations, op_id, field_label, None, annotation_ids)
        for op, indexes in field_ops["origins"]:
            op_id = op.get("id")
            if not isinstance(op_id, str):
                continue
            roles = []
            for index in indexes:
                roles.append({
                    "index": index,
                    "label": _role_label_text(op, index, field_ops, display_name),
                    "annotation_ids": sorted({str(i) for i in annotation_ids if i}),
                })
            _merge_operation(operations, op_id, None, roles, annotation_ids)
    # 其他实体类型只产生实体标签，不向操作传播。
    return operations


def _normalise_operations(operations: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for op_id in sorted(operations):
        entry = operations[op_id]
        roles = sorted(
            entry.get("role_labels") or [],
            key=lambda r: (r.get("index") if isinstance(r.get("index"), int) else 0, str(r.get("label"))),
        )
        out[op_id] = {
            "field_label": entry.get("field_label"),
            "role_labels": roles,
            "annotation_ids": sorted({str(i) for i in (entry.get("annotation_ids") or []) if i}),
        }
    return out


def _target_kind(snapshot: Any, target_id: str) -> Optional[str]:
    entity = _entity_map(snapshot).get(target_id)
    if entity is None:
        return None
    return entity.get("kind")


# ---------------------------------------------------------------------------
# 公开：有效标签 / 装饰 / 传播 / 冲突
# ---------------------------------------------------------------------------

def build_effective_labels(snapshot: Any, annotations: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """计算 ``effective_labels``（``{"entities": ..., "operations": ...}``）。

    ``annotations=None`` 时读取 ``snapshot["annotations"]``。传入的批注会再次按
    当前快照的时间语义过滤。不修改入参。
    """
    src = snapshot if isinstance(snapshot, dict) else {}
    if annotations is None:
        annotations = src.get("annotations") or []
    effective = effective_annotations(list(annotations), src)
    entity_map = _entity_map(src)
    groups = _name_groups(effective, set(entity_map))

    entities_out: Dict[str, Dict[str, Any]] = {}
    operations_out: Dict[str, Dict[str, Any]] = {}
    for target in sorted(groups):
        group = groups[target]
        entity = entity_map.get(target, {})
        entities_out[target] = _entity_entry(target, group, entity)
        if group.get("has_conflict"):
            continue  # 冲突冻结：不传播任何名字
        ordered = _ordered(group["annotations"])
        if not ordered:
            continue
        display_name = _effective_name(ordered[0])
        annotation_ids = sorted({_annotation_id(a) for a in ordered if _annotation_id(a)})
        kind = _target_kind(src, target)
        ops = _operations_for_group(src, target, kind, display_name, annotation_ids)
        for op_id, entry in ops.items():
            _merge_operation(
                operations_out,
                op_id,
                entry.get("field_label"),
                entry.get("role_labels"),
                entry.get("annotation_ids") or [],
            )
    return {"entities": entities_out, "operations": _normalise_operations(operations_out)}


def decorate_snapshot(snapshot: Any, annotations: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """返回加入 ``annotations`` 与 ``effective_labels`` 的快照深拷贝（不修改入参）。

    - ``annotations`` 为对当前快照有效的批注列表（按 id 排序，深拷贝）；
    - ``effective_labels`` 为 ``{"entities": {...}, "operations": {...}}``，
      冲突目标 ``display_name=null`` 且不传播名字；
    - 时间/撤销规则见 :func:`effective_annotations` 与模块 docstring。
    """
    src = snapshot if isinstance(snapshot, dict) else {}
    decorated = copy.deepcopy(src)
    if annotations is None:
        annotations = src.get("annotations") or []
    effective = effective_annotations(list(annotations), src)
    decorated["annotations"] = effective
    decorated["effective_labels"] = build_effective_labels(src, effective)
    return decorated


def _sibling_annotations(
    annotation: Dict[str, Any],
    snapshot: Any,
    annotations: Optional[Sequence[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """返回用于冲突判定的候选批注集合（含当前批注自身）。"""
    source = snapshot if isinstance(snapshot, dict) else {}
    base = list(annotations) if annotations is not None else list(source.get("annotations") or [])
    annotation_id = _annotation_id(annotation)
    result: List[Dict[str, Any]] = []
    found = False
    for candidate in base:
        if not isinstance(candidate, dict):
            continue
        if annotation_id and _annotation_id(candidate) == annotation_id:
            result.append(annotation)
            found = True
        else:
            result.append(candidate)
    if not found:
        result.append(annotation)
    return result


def propagate_annotation(
    annotation: Dict[str, Any],
    snapshot: Any,
    annotations: Optional[Sequence[Dict[str, Any]]] = None,
    ignore_conflict: bool = False,
) -> Dict[str, Any]:
    """计算单个 name 批注的作用范围（预览或传播结果）。

    返回 ``{"entity_ids": [...], "operations": {op_id: {"field_label",
    "role_labels", "annotation_ids"}}}``。无效/已撤销/未生效/冲突冻结时返回空。
    ``annotations`` 缺省时从 ``snapshot["annotations"]`` 读取同目标其他批注以判定
    冲突；``ignore_conflict=True`` 时跳过冲突冻结（仅用于调试/强制预览）。
    """
    empty: Dict[str, Any] = {"entity_ids": [], "operations": {}}
    if not isinstance(annotation, dict) or not isinstance(snapshot, dict):
        return empty
    entity_map = _entity_map(snapshot)
    entity_ids = set(entity_map)
    if not _is_temporally_effective(annotation, snapshot, entity_ids):
        return empty
    if not _is_name_annotation(annotation):
        return empty
    target = annotation.get("target_id")
    if not isinstance(target, str) or target not in entity_map:
        return empty

    group_annotations: List[Dict[str, Any]] = [annotation]
    if not ignore_conflict:
        siblings = _sibling_annotations(annotation, snapshot, annotations)
        siblings = [a for a in siblings if _is_temporally_effective(a, snapshot, entity_ids)]
        names = {
            _effective_name(a)
            for a in siblings
            if _is_name_annotation(a) and a.get("target_id") == target
        }
        if len(names) > 1:
            return empty  # 冲突冻结：不传播任何名字
        group_annotations = [
            a for a in siblings
            if _is_name_annotation(a) and a.get("target_id") == target
            and _effective_name(a) == _effective_name(annotation)
        ] or [annotation]

    ordered = _ordered(group_annotations)
    display_name = _effective_name(ordered[0]) if ordered else _effective_name(annotation)
    annotation_ids = sorted({_annotation_id(a) for a in ordered if _annotation_id(a)})
    kind = entity_map[target].get("kind")
    operations = _operations_for_group(snapshot, target, kind, display_name, annotation_ids)
    return {
        "entity_ids": [target],
        "operations": _normalise_operations(operations),
    }


def check_conflicts(
    annotations: Sequence[Dict[str, Any]],
    target_id: str,
    display_name: Optional[str],
    snapshot: Any,
    allow_same: bool = True,
    exclude_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """返回与 ``display_name`` 冲突的有效 name 批注列表（按 id 排序的深拷贝）。

    - 只有与待创建批注同 ``target_id``、在当前快照生效的 ``kind="name"`` 批注参与；
    - 默认 ``allow_same=True``：``display_name`` 相同的批注视为兼容，不算冲突；
    - ``allow_same=False``：同名批注也算冲突（用于去重）；
    - ``exclude_id``：排除自身（编辑/纠正已有批注时使用）。
    """
    entity_ids = set(_entity_map(snapshot))
    effective = effective_annotations(list(annotations or []), snapshot)
    wanted = str(display_name or "").strip()
    conflicts: List[Dict[str, Any]] = []
    for annotation in effective:
        if annotation.get("target_id") != target_id:
            continue
        if not _is_name_annotation(annotation):
            continue
        if exclude_id and _annotation_id(annotation) == str(exclude_id):
            continue
        existing = _effective_name(annotation)
        if allow_same and existing == wanted:
            continue
        conflicts.append(annotation)
    # effective_annotations 已按 id 排序；这里再次稳定排序，且保留批注原始内容。
    conflicts.sort(key=_annotation_id)
    return conflicts


# ---------------------------------------------------------------------------
# 批注证据校验辅助
# ---------------------------------------------------------------------------

def _known_id_sets(snapshot: Any) -> Tuple[Set[str], Set[str], Set[str]]:
    """返回 (known_all_ids, known_entity_ids, known_paths)。"""
    src = snapshot if isinstance(snapshot, dict) else {}
    all_ids: Set[str] = set()
    entity_ids: Set[str] = set()
    for entity in src.get("entities") or []:
        if isinstance(entity, dict) and isinstance(entity.get("id"), str):
            all_ids.add(entity["id"])
            entity_ids.add(entity["id"])
    for key in ("operations", "claims", "relations", "files", "builds"):
        for item in src.get(key) or []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                all_ids.add(item["id"])
    structure = src.get("structure") if isinstance(src.get("structure"), dict) else {}
    for family in structure.get("families") or []:
        if isinstance(family, dict) and isinstance(family.get("id"), str):
            all_ids.add(family["id"])
    paths: Set[str] = set()
    for key in ("files", "entities"):
        for item in src.get(key) or []:
            if isinstance(item, dict) and isinstance(item.get("path"), str) and item.get("path"):
                paths.add(item["path"])
    return all_ids, entity_ids, paths


def _evidence_issue_ref(ref: Any, all_ids: Set[str]) -> Optional[str]:
    if _looks_like_id(ref) and ref not in all_ids:
        return "引用不存在的对象：%s" % ref
    return None


def _evidence_location_issue(location: Any, all_ids: Set[str], paths: Set[str]) -> Optional[str]:
    if location is None:
        return None
    if isinstance(location, str):
        # 位置字符串（path:line）无法全部核验；若长得像已知对象 id 则核验。
        if _looks_like_id(location) and location not in all_ids:
            return "位置引用了不存在的对象：%s" % location
        return None
    if isinstance(location, dict):
        entity_id = location.get("entity_id") or location.get("entity")
        if isinstance(entity_id, str) and entity_id and entity_id not in all_ids:
            return "位置引用了不存在的实体：%s" % entity_id
        path = location.get("path") or location.get("file")
        if isinstance(path, str) and path and paths and path not in paths:
            return "位置引用了不存在的文件：%s" % path
        return None
    return None


def annotation_evidence_issues(annotation: Any, snapshot: Any) -> List[str]:
    """返回批注目标/证据引用的问题列表；空列表表示通过。

    接受批注 dict，或无目标上下文的证据条目列表。自由文本依据不视为错误；
    仅当引用以已知对象 id 前缀（``op:``/``claim:``/``fn:``/``field:``/...）出现
    且快照中不存在，或 ``entity_id``/``claim_id``/``operation_id`` 指向不存在对象时
    报错。参见 :func:`annotation_evidence_valid`。
    """
    issues: List[str] = []
    all_ids, entity_ids, paths = _known_id_sets(snapshot)
    evidence_items: List[Any] = []
    evidence_refs: List[Any] = []

    if isinstance(annotation, list):
        evidence_items = annotation
    elif isinstance(annotation, dict):
        target = annotation.get("target_id")
        if isinstance(target, str) and target and target not in entity_ids:
            issues.append("批注目标不存在：%s" % target)
        elif target is None or target == "":
            issues.append("批注缺少 target_id")
        ev = annotation.get("evidence")
        if isinstance(ev, list):
            evidence_items = ev
        elif ev is not None:
            issues.append("evidence 应为列表")
        refs = annotation.get("evidence_refs")
        if isinstance(refs, list):
            evidence_refs = refs
    else:
        issues.append("批注必须是对象")
        return issues

    for index, item in enumerate(evidence_items):
        prefix = "evidence[%d]" % index
        if isinstance(item, str):
            problem = _evidence_issue_ref(item, all_ids)
            if problem:
                issues.append("%s: %s" % (prefix, problem))
            continue
        if not isinstance(item, dict):
            issues.append("%s: 证据项必须是对象或字符串" % prefix)
            continue
        ref = item.get("ref")
        if isinstance(ref, str):
            problem = _evidence_issue_ref(ref, all_ids)
            if problem:
                issues.append("%s: %s" % (prefix, problem))
        entity_id = item.get("entity_id")
        if isinstance(entity_id, str) and entity_id and entity_id not in all_ids:
            issues.append("%s: entity_id 不存在：%s" % (prefix, entity_id))
        for key, label in (("claim_id", "claim"), ("operation_id", "operation"), ("relation_id", "relation"), ("annotation_id", "annotation")):
            value = item.get(key)
            if isinstance(value, str) and value and _looks_like_id(value) and value not in all_ids:
                issues.append("%s: %s 引用不存在：%s" % (prefix, label, value))
        location = item.get("location")
        if location is not None:
            problem = _evidence_location_issue(location, all_ids, paths)
            if problem:
                issues.append("%s: %s" % (prefix, problem))

    for ref in evidence_refs:
        if isinstance(ref, str):
            problem = _evidence_issue_ref(ref, all_ids)
            if problem:
                issues.append("evidence_refs: %s" % problem)
        elif isinstance(ref, dict):
            ref_value = ref.get("ref") or ref.get("id")
            if isinstance(ref_value, str):
                problem = _evidence_issue_ref(ref_value, all_ids)
                if problem:
                    issues.append("evidence_refs: %s" % problem)
    return issues


def annotation_evidence_valid(annotation: Any, snapshot: Any) -> bool:
    """批注目标与证据引用是否有效（详见 :func:`annotation_evidence_issues`）。"""
    return not annotation_evidence_issues(annotation, snapshot)
