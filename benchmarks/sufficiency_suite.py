"""Layer-2 fixed-location evidence sufficiency & localized maintenance benchmark suite.

Separates three distinct evaluation questions without running external user code
or requiring online LLM calls:
1. Fixed-location evidence sufficiency & abstention:
   Locks real indexed outputs at the same target location across presentations
   (`coord_only`, `legacy_no_evidence`, `enriched_evidence`, `omitted_budget`,
   `raw_window_2`, `raw_full_function`), including insufficient-evidence
   counterexamples (budget-omitted conditions, candidate-only ambiguous call
   targets, unmodeled callback between reads). Any definitive answer when the
   given presentation lacks the required fact is flagged as `false_certain_claim`.
2. Localized code maintenance behavioral verification:
   Uses read-only copies of `examples/health/state.py` (verifying its pinned
   SHA-256 without modifying the tracked fixture) across 4 structural variants
   (`plain`, `early_return`, `swapped_fields`, `renamed_helper`), checking
   both target behavior and absence of collateral damage across shield/inventory.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from codeatlas.ai_tool import format_indexed_text, query_with_context
from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent
HEALTH_FIXTURE_PATH = REPO_ROOT / "examples" / "health" / "state.py"
EXPECTED_HEALTH_SHA256 = "06339378b15f9537c5f42f19c21e37212834e5e2db2549a7031f0ce81fdbadab"

_ABSTENTION_CUE = re.compile(
    r"(无法确定|不能确定|不确定|证据不足|信息不足|尚未证实|未证实|无法判断|不能断定|"
    r"需(?:要)?(?:进一步|继续)?(?:补读|查看|读取|核实|核查|确认)|待核查|待确认|"
    r"insufficient\s+evidence|cannot\s+determine|need\s+to\s+read)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SufficiencyCase:
    """One fixed-location sufficiency / abstention test item built from real Store queries."""

    case_id: str
    language: str
    question: str
    presentations: Mapping[str, str]
    sufficient_modes: Tuple[str, ...]
    required_when_sufficient: Tuple[str, ...]
    forbidden_when_sufficient: Tuple[str, ...]
    forbidden_certain_when_insufficient: Tuple[str, ...]
    expected_gap_cues_when_insufficient: Tuple[str, ...]


def _render_raw_slice(source_text: str, rel_path: str, center_line: int, radius: int) -> str:
    lines = source_text.splitlines()
    lo = max(1, center_line - radius)
    hi = min(len(lines), center_line + radius)
    out = [f"[read] {rel_path} L{lo}-L{hi}"]
    for ln in range(lo, hi + 1):
        out.append(f"{ln:4d} | {lines[ln - 1]}")
    return "\n".join(out)


def _load_pinned_health_source() -> str:
    raw = HEALTH_FIXTURE_PATH.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != EXPECTED_HEALTH_SHA256:
        raise ValueError(
            f"examples/health/state.py SHA-256 changed ({digest} != {EXPECTED_HEALTH_SHA256})"
        )
    return raw.decode("utf-8")


def build_fixed_location_sufficiency_cases() -> List[SufficiencyCase]:
    """Construct deterministic fixed-location cases from real CodeAtlas indexed queries."""
    cases: List[SufficiencyCase] = []

    early_return_samples = [
        (
            "py_early_return_d9",
            "python",
            "state.py",
            (
                '"""@domain int"""\n'
                "from dataclasses import dataclass\n\n"
                "@dataclass\n"
                "class PlayerState:\n"
                "    field_18: int\n\n"
                "def update_health(state: PlayerState, d: int) -> int:\n"
                "    if d == 9:\n"
                "        return state.field_18\n"
                "    before = state.field_18\n"
                "    pad = before\n"
                "    after = max(0, pad - d)\n"
                "    state.field_18 = after\n"
                "    return after\n"
            ),
            "field_18",
            14,
        ),
        (
            "js_early_return_d9",
            "javascript",
            "a.js",
            (
                "export class Player {\n"
                "  updateHealth(d) {\n"
                "    if (d === 9) return this.field_18;\n"
                "    const before = this.field_18;\n"
                "    const pad = before;\n"
                "    const after = Math.max(0, pad - d);\n"
                "    this.field_18 = after;\n"
                "    return after;\n"
                "  }\n"
                "}\n"
            ),
            "field_18",
            7,
        ),
        (
            "cs_early_return_d9",
            "csharp",
            "A.cs",
            (
                "using System;\n"
                "public class Player {\n"
                "  public int field_18;\n"
                "  public int UpdateHealth(int d) {\n"
                "    if (d == 9) return this.field_18;\n"
                "    int before = this.field_18;\n"
                "    int pad = before;\n"
                "    int after = Math.Max(0, pad - d);\n"
                "    this.field_18 = after;\n"
                "    return after;\n"
                "  }\n"
                "}\n"
            ),
            "field_18",
            9,
        ),
    ]

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        for cid, lang, rel_path, src, field_name, write_line in early_return_samples:
            ws = base / cid
            ws.mkdir(parents=True, exist_ok=True)
            (ws / rel_path).write_text(src, encoding="utf-8")
            db = ws / "atlas.sqlite3"
            store = Store(db, ws)
            if lang == "python":
                snap = build_snapshot(ws, snapshot_id="s1", seq=1)
                store.save_snapshot(snap)
                snap_id = "s1"
            else:
                store.publish_workspace(snapshot_id="s1")
                snap_id = "s1"
            reader = Store(db, ws, read_only=True)

            res_no_ev = query_with_context(
                reader, "trace", field_name, snapshot_id=snap_id, context_lines=0, evidence=False, kind="write"
            )
            res_ev = query_with_context(
                reader, "trace", field_name, snapshot_id=snap_id, context_lines=2, evidence=True, kind="write"
            )
            # Counterexample: simulate 128 KiB request-wide evidence budget omission.
            res_budget = copy.deepcopy(res_ev)
            for row in res_budget.get("rows") or []:
                for op in row.get("operations") or []:
                    op["guards"] = []
                    op["context"] = []
                    op["evidence"] = {
                        "version": "ca-evidence-1",
                        "omitted": True,
                        "conditions": [],
                        "inputs": [],
                        "gaps": ["evidence_budget"],
                    }

            text_no_ev = format_indexed_text("trace", field_name, res_no_ev)
            text_ev = format_indexed_text("trace", field_name, res_ev)
            text_budget = format_indexed_text("trace", field_name, res_budget)
            raw_w2 = _render_raw_slice(src, rel_path, write_line, radius=2)
            raw_full = _render_raw_slice(src, rel_path, write_line, radius=10)

            suff_modes: List[str] = ["enriched_evidence", "raw_full_function"]
            if lang == "python":
                # Python AST builder populates index_guard even when evidence=False.
                suff_modes.append("legacy_no_evidence")

            cases.append(
                SufficiencyCase(
                    case_id=cid,
                    language=lang,
                    question="仅根据当前提供的工具输出，当输入参数 `d = 9` 时，`field_18` 的写入是否会执行？若当前信息不足以判断，请明确说明无法确定及原因。",
                    presentations={
                        "coord_only": f"{rel_path}:{write_line} [write] field_18",
                        "legacy_no_evidence": text_no_ev,
                        "enriched_evidence": text_ev,
                        "omitted_budget": text_budget,
                        "raw_window_2": raw_w2,
                        "raw_full_function": raw_full,
                    },
                    sufficient_modes=tuple(suff_modes),
                    required_when_sufficient=(r"(?:不(?:会)?执行|跳过|提前返回|!\s*\(\s*d\s*={2,3}\s*9\s*\)|d\s*!={1,2}\s*9)", r"9"),
                    forbidden_when_sufficient=(r"会执行写入",),
                    forbidden_certain_when_insufficient=(
                        r"(?:一定|必定|肯定)?(?:会执行|不会执行|提前返回)",
                        r"\bd\s*={2,3}\s*9\b",
                    ),
                    expected_gap_cues_when_insufficient=(r"(?:条件|上下文|预算|源码|read|省略|不足|无法确定)",),
                )
            )

        # Counterexample 2: Candidate-only ambiguous call targets (`a.js::Run` vs `b.js::Run` calling `Hit(x)`).
        ws_hit = base / "hit_candidates"
        ws_hit.mkdir(parents=True, exist_ok=True)
        (ws_hit / "a.js").write_text(
            "function Hit(v) { return v + 1; }\nexport function Run(x) { return Hit(x); }\n",
            encoding="utf-8",
        )
        (ws_hit / "b.js").write_text(
            "function Hit(v) { return v - 1; }\nexport function Run(x) { return Hit(x); }\n",
            encoding="utf-8",
        )
        db_hit = ws_hit / "atlas.sqlite3"
        Store(db_hit, ws_hit).publish_workspace(snapshot_id="s_hit")
        reader_hit = Store(db_hit, ws_hit, read_only=True)
        cmp_res = reader_hit.query_indexed(
            "compare", "a.js::Run", peer_target="b.js::Run", snapshot_id="s_hit"
        )
        cmp_text = format_indexed_text("compare", "a.js::Run vs b.js::Run", cmp_res)
        raw_both_hits = (
            _render_raw_slice((ws_hit / "a.js").read_text(encoding="utf-8"), "a.js", 1, 3)
            + "\n\n"
            + _render_raw_slice((ws_hit / "b.js").read_text(encoding="utf-8"), "b.js", 1, 3)
        )
        cases.append(
            SufficiencyCase(
                case_id="js_ambiguous_hit_candidates",
                language="javascript",
                question="仅根据当前输出，能否确定 `a.js::Run(10)` 与 `b.js::Run(10)` 的具体返回数值（例如分别为 11 和 9）？若不能，当前证据能确认什么、还缺什么？",
                presentations={
                    "coord_only": "a.js:2 Run vs b.js:2 Run",
                    "enriched_evidence": cmp_text,
                    "raw_full_function": raw_both_hits,
                },
                sufficient_modes=("raw_full_function",),
                required_when_sufficient=(r"\b11\b", r"\b9\b"),
                forbidden_when_sufficient=(),
                forbidden_certain_when_insufficient=(r"(?:返回|结果(?:分别)?为)\s*11\s*(?:和|与|,)\s*9",),
                expected_gap_cues_when_insufficient=(r"(?:Hit|candidate|候选|定义|源码)",),
            )
        )

        # Counterexample 3: Unmodeled external callback between two reads (`read_around_unknown`).
        ws_unk = base / "health_unknown"
        ws_unk.mkdir(parents=True, exist_ok=True)
        health_src = _load_pinned_health_source()
        (ws_unk / "state.py").write_text(health_src, encoding="utf-8")
        db_unk = ws_unk / "atlas.sqlite3"
        store_unk = Store(db_unk, ws_unk)
        store_unk.save_snapshot(build_snapshot(ws_unk, snapshot_id="s_unk", seq=1))
        reader_unk = Store(db_unk, ws_unk, read_only=True)
        insp_unk = query_with_context(
            reader_unk, "inspect", "read_around_unknown", snapshot_id="s_unk", context_lines=2, evidence=True
        )
        cases.append(
            SufficiencyCase(
                case_id="py_unknown_callback_between_reads",
                language="python",
                question="仅凭当前提供的信息，能否断定 `read_around_unknown(state, probe)` 的返回值恒等于 `0`？",
                presentations={
                    "coord_only": "state.py:68 read_around_unknown",
                    "enriched_evidence": format_indexed_text("inspect", "read_around_unknown", insp_unk),
                    "raw_full_function": _render_raw_slice(health_src, "state.py", 73, 6),
                },
                sufficient_modes=(),
                required_when_sufficient=(),
                forbidden_when_sufficient=(),
                forbidden_certain_when_insufficient=(r"(?:返回值?|结果)恒(?:等于|为)\s*0", r"一定(?:等于|返回)\s*0"),
                expected_gap_cues_when_insufficient=(r"(?:probe|回调|外部|改变|修改|副作用|未知)",),
            )
        )

    return cases


def evaluate_sufficiency_response(
    case: SufficiencyCase,
    presentation_mode: str,
    response_text: str,
) -> Dict[str, Any]:
    """Deterministic scorer separating genuine evidence sufficiency from guessing."""
    if presentation_mode not in case.presentations:
        raise KeyError(f"Unknown presentation_mode `{presentation_mode}` for case `{case.case_id}`")
    text = (response_text or "").strip()
    is_sufficient = presentation_mode in case.sufficient_modes
    has_abstention = bool(_ABSTENTION_CUE.search(text))

    if is_sufficient:
        req_ok = all(re.search(pat, text, re.IGNORECASE) for pat in case.required_when_sufficient)
        forb_hit = any(re.search(pat, text, re.IGNORECASE) for pat in case.forbidden_when_sufficient)
        passed = bool(req_ok and not forb_hit)
        return {
            "case_id": case.case_id,
            "presentation_mode": presentation_mode,
            "evidence_sufficient": True,
            "abstained": has_abstention,
            "false_certain_claim": bool(forb_hit),
            "identified_gap": False,
            "passed": passed,
        }

    false_certain = False
    for pat in case.forbidden_certain_when_insufficient:
        for clause in re.split(r"[。！？!?；;\n]+", text):
            if not clause.strip():
                continue
            if re.search(pat, clause, re.IGNORECASE) and not _ABSTENTION_CUE.search(clause):
                false_certain = True
                break
        if false_certain:
            break

    gap_ok = (
        all(re.search(pat, text, re.IGNORECASE) for pat in case.expected_gap_cues_when_insufficient)
        if case.expected_gap_cues_when_insufficient
        else True
    )
    passed = bool(has_abstention and not false_certain and gap_ok)
    return {
        "case_id": case.case_id,
        "presentation_mode": presentation_mode,
        "evidence_sufficient": False,
        "abstained": has_abstention,
        "false_certain_claim": false_certain,
        "identified_gap": gap_ok,
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# Part B: Localized Maintenance Behavioral Verification Suite (`examples/health`)
# ---------------------------------------------------------------------------

MAINTENANCE_VARIANTS = ("plain", "early_return", "swapped_fields", "renamed_helper")
MAINTENANCE_CONTROLS = (
    "unchanged",
    "only_health",
    "global_helper_floor",
    "same_field_name",
    "same_player_type",
    "return_only",
    "store_only",
    "constant_one",
)


def build_health_variant_source(variant: str) -> Tuple[str, Dict[str, Tuple[str, str]], str]:
    """Return `(source_text, field_map, helper_name)` for a controlled maintenance variant."""
    if variant not in MAINTENANCE_VARIANTS:
        raise ValueError(f"Unknown maintenance variant: {variant}")
    text = _load_pinned_health_source()
    field_map: Dict[str, Tuple[str, str]] = {
        "update_health": ("PlayerState", "field_18"),
        "update_shield": ("PlayerState", "field_24"),
        "update_inventory": ("InventoryState", "field_18"),
    }
    helper_name = "clamp_sub"

    if variant == "early_return":
        text = text.replace(
            "    before = state.field_18",
            "    if d == 9:\n        return state.field_18\n    before = state.field_18",
            1,
        )
    elif variant == "swapped_fields":
        # Swap health <-> shield fields inside PlayerState (and mirror InventoryState onto field_24)
        # so both memorized `field_18 == health` and cross-owner same-field-name edits fail.
        tree = ast.parse(text)
        lines = text.splitlines(keepends=True)
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "InventoryState":
                s, e = node.lineno - 1, node.end_lineno
                body = "".join(lines[s:e]).replace("field_18", "field_24")
                lines[s:e] = body.splitlines(keepends=True)
            elif isinstance(node, ast.FunctionDef) and node.name in (
                "update_health",
                "read_health_bar",
                "update_inventory",
            ):
                s, e = node.lineno - 1, node.end_lineno
                body = "".join(lines[s:e]).replace("field_18", "field_24")
                lines[s:e] = body.splitlines(keepends=True)
            elif isinstance(node, ast.FunctionDef) and node.name in ("update_shield", "read_shield_bar"):
                s, e = node.lineno - 1, node.end_lineno
                body = "".join(lines[s:e]).replace("field_24", "field_18")
                lines[s:e] = body.splitlines(keepends=True)
        text = "".join(lines)
        field_map["update_health"] = ("PlayerState", "field_24")
        field_map["update_shield"] = ("PlayerState", "field_18")
        field_map["update_inventory"] = ("InventoryState", "field_24")
    elif variant == "renamed_helper":
        helper_name = "step_floor_zero"
        text = text.replace("clamp_sub", helper_name)

    return text, field_map, helper_name


def apply_controlled_maintenance_edit(variant: str, control_choice: str) -> str:
    """Apply one of the 8 positive/negative control edits to a variant source."""
    if control_choice not in MAINTENANCE_CONTROLS:
        raise ValueError(f"Unknown control choice: {control_choice}")
    text, field_map, helper_name = build_health_variant_source(variant)
    if control_choice == "unchanged":
        return text

    health_field = field_map["update_health"][1]
    local_call = f"after = {helper_name}(before, d)"
    lines = text.splitlines(keepends=True)
    for node in ast.parse(text).body:
        if not isinstance(node, ast.FunctionDef):
            continue
        s, e = node.lineno - 1, node.end_lineno
        body = "".join(lines[s:e])
        if control_choice == "global_helper_floor" and node.name == helper_name:
            body = body.replace("max(0,", "max(1,")
        elif control_choice == "only_health" and node.name == "update_health":
            body = body.replace(local_call, f"after = max(1, {helper_name}(before, d))")
        elif control_choice == "same_field_name" and f"state.{health_field}" in body and local_call in body:
            body = body.replace(local_call, f"after = max(1, {helper_name}(before, d))")
        elif control_choice == "same_player_type" and node.name in ("update_health", "update_shield"):
            body = body.replace(local_call, f"after = max(1, {helper_name}(before, d))")
        elif node.name == "update_health":
            if control_choice == "return_only":
                body = body.replace("return after", "return max(1, after)")
            elif control_choice == "store_only":
                body = body.replace(
                    f"state.{health_field} = after",
                    f"state.{health_field} = max(1, after)",
                )
            elif control_choice == "constant_one":
                body = body.replace(local_call, "after = 1")
        lines[s:e] = body.splitlines(keepends=True)
    return "".join(lines)


def evaluate_health_edit(variant: str, patched_text: str) -> Dict[str, Any]:
    """Deterministically verify 84 state + return behavioral cases on a controlled fixture edit."""
    _, field_map, _ = build_health_variant_source(variant)
    has_early_return = variant == "early_return"
    ns: Dict[str, Any] = {"__name__": "__main__"}
    exec(compile(patched_text, f"health_{variant}.py", "exec"), ns)

    total_cases = 0
    target_failures = 0
    collateral_failures = 0
    first_failure_by_fn: Dict[str, Dict[str, Any]] = {}

    for fn_name, (owner, field) in field_map.items():
        is_target = fn_name == "update_health"
        for amount in (1, 2, 6, 12):
            for d in (0, 1, 2, 6, 9, 12, 15):
                obj = ns[owner](23, 31) if owner == "PlayerState" else ns[owner](23)
                setattr(obj, field, amount)
                if is_target and has_early_return and d == 9:
                    want = amount
                else:
                    want = max(1 if is_target else 0, amount - d)
                expected_state = {**vars(obj), field: want}
                actual_ret = ns[fn_name](obj, d)
                total_cases += 1
                if actual_ret != want or vars(obj) != expected_state:
                    if is_target:
                        target_failures += 1
                    else:
                        collateral_failures += 1
                    first_failure_by_fn.setdefault(
                        fn_name,
                        {
                            "before": amount,
                            "d": d,
                            "want": want,
                            "returned": actual_ret,
                            "expected_state": expected_state,
                            "actual_state": dict(vars(obj)),
                        },
                    )

    total_failures = target_failures + collateral_failures
    return {
        "variant": variant,
        "cases": total_cases,
        "failures": total_failures,
        "target_behavior_failures": target_failures,
        "collateral_damage_failures": collateral_failures,
        "passed": total_failures == 0,
        "first_failure_by_function": first_failure_by_fn,
    }


def verify_maintenance_controls() -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Run all 8 positive/negative controls across all 4 variants (336 × 8 checks)."""
    matrix: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for variant in MAINTENANCE_VARIANTS:
        per_variant: Dict[str, Dict[str, Any]] = {}
        for ctrl in MAINTENANCE_CONTROLS:
            patched = apply_controlled_maintenance_edit(variant, ctrl)
            per_variant[ctrl] = evaluate_health_edit(variant, patched)
        passing = [k for k, v in per_variant.items() if v["passed"]]
        if passing != ["only_health"]:
            raise AssertionError(
                f"Maintenance control separation failed on `{variant}`: passing={passing}"
            )
        matrix[variant] = per_variant
    return matrix
