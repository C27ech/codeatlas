"""Core evaluation primitives for the public CodeAtlas benchmark suite.

Self-contained module (zero dependency on `research/` or private corpora):
1. Deterministic sandbox mutator (`apply_seeded_mutations`) with `.codeatlas_mutation_sandbox` guard.
2. Three-gate memorization-proof scorer (`score_investigation`):
   - Gate 1 (`exposed`): Anchor line actually appeared in tool outputs during the session.
   - Gate 2 (`cited`): Final answer cites file path (or unambiguous basename) within ±`cite_tolerance` lines.
   - Gate 3 (`semantic`): Final answer satisfies all `must_match_all` regexes.
   Passing Gate 3 without Gate 1 is classified as `unverified_memorization` and receives 0 verified score.
3. Clause-level negation-safe hallucination/memorization trap detector (`check_trap_negation_safe`).
4. Three-arm mainline harness (`MainlineArmHarness`):
   - `source_clean`: `files` / `grep` / `read` only.
   - `atlas_raw_dual`: `source` + unguided mainline `locate/inspect/trace/compare` (`context=0`, no guide/signposts).
   - `atlas_guided_unified`: Unified `CodeAtlasAITool` (`AI_GUIDE_TEXT`, `context=2`, dynamic `[提示]` signposts, 45-line surgical `read` window, and duplicate-read deduplication).
"""
from __future__ import annotations

import hashlib
import json
import random
import re
import shlex
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from codeatlas.ai_tool import AI_GUIDE_TEXT, CodeAtlasAITool, build_unified_tool_spec
from codeatlas.store import Store

_CLAUSE_SPLIT = re.compile(r"[。！？；!?\n]+|(?:\s*[，,]\s*(?:但|但是|不过|然而|而|相反|不同的是))")
_NEGATION_CUE = re.compile(
    r"(?:不|无|没|没有|未|不会|并非|并不是|不存在|不含|不适用|不共享|不读取|不使用|不同于|无关|缺少|缺乏|无需|不需要)"
)

_EXT_PATTERN = r"(?:py|cs|cpp|hpp|c|h|mjs|cjs|jsx|js|tsx|ts|gd|go|rs|java)\b"
_RE_COLON_SPAN = re.compile(rf"([A-Za-z0-9_./-]+?\.{_EXT_PATTERN}):L?(\d+)(?:-L?(\d+))?")
_RE_AT_LINES = re.compile(
    rf"([A-Za-z0-9_./-]+?\.{_EXT_PATTERN})(?:\s*\([^)\n]*\))?\s*@([L\d,\s+-]+)"
)
_RE_HEADER_FILE = re.compile(
    rf"^\[(?:read|file|inspect|trace)[^\]]*\]\s*(?:\[[^\]]+\]\s*[^@\n]*@\s*)?([A-Za-z0-9_./-]+?\.{_EXT_PATTERN})"
)
_RE_NUMBERED_LINE = re.compile(r"^\s*(?:>\s*)?L?(\d+)\s*(?:\[[^\]]*\]\s*)?[:|]\s")
_RE_COMPARE_LEFT_LINE = re.compile(r"^\s*(?:·\s*仅左|\[仅左\])\s*L(\d+)\b")
_RE_COMPARE_RIGHT_LINE = re.compile(r"^\s*(?:·\s*仅右|\[仅右\])\s*L(\d+)\b")


@dataclass
class MutationSpec:
    mutation_id: str
    description: str
    language: str
    file_glob: str
    target_regex: str
    replacement_template: str
    must_match_all: List[str]
    occurrence_rank: int = 0


@dataclass
class AppliedMutation:
    mutation_id: str
    description: str
    language: str
    path: str
    line: int
    original_line: str
    mutated_line: str
    original_sha256: str
    mutated_sha256: str
    must_match_all: List[str]
    unchanged_peer_examples: List[str] = field(default_factory=list)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def apply_seeded_mutations(
    workspace_root: str | Path,
    specs: Sequence[MutationSpec],
    *,
    seed: int = 20261228,
    safety_marker_file: str = ".codeatlas_mutation_sandbox",
) -> Dict[str, Any]:
    """Apply deterministic line mutations inside an isolated benchmark sandbox."""
    root = Path(workspace_root).resolve()
    if not (root / safety_marker_file).exists():
        raise PermissionError(
            f"Refusing to mutate directory without `{safety_marker_file}` marker: {root}"
        )

    applied: List[AppliedMutation] = []
    used_wildcard_files: Set[str] = set()

    for idx, spec in enumerate(specs):
        rx = re.compile(spec.target_regex)
        is_exact_path = "*" not in spec.file_glob and "?" not in spec.file_glob
        if is_exact_path:
            exact_file = root / spec.file_glob
            file_iter = [exact_file] if exact_file.is_file() else []
        else:
            file_iter = sorted(root.rglob(spec.file_glob))

        candidates: List[Tuple[str, int, str, str]] = []
        for fpath in file_iter:
            if not fpath.is_file():
                continue
            rel = fpath.relative_to(root).as_posix()
            if not is_exact_path and rel in used_wildcard_files:
                continue
            try:
                text = fpath.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for ln_idx, raw_line in enumerate(text.splitlines()):
                if rx.search(raw_line):
                    new_line = rx.sub(spec.replacement_template, raw_line, count=1)
                    if new_line != raw_line:
                        candidates.append((rel, ln_idx + 1, raw_line, new_line))
                        break

        if not candidates:
            raise ValueError(f"Mutation {spec.mutation_id} matched 0 candidates in {root} ({spec.file_glob})")

        rng = random.Random(seed + idx * 9973)
        shuffled = list(candidates)
        rng.shuffle(shuffled)
        pick_idx = min(max(0, spec.occurrence_rank), len(shuffled) - 1)
        chosen_rel, chosen_ln, orig_ln, mut_ln = shuffled[pick_idx]

        target_file = root / chosen_rel
        orig_bytes = target_file.read_bytes()
        orig_lines = orig_bytes.decode("utf-8").splitlines(keepends=True)
        ending = "\r\n" if orig_lines[chosen_ln - 1].endswith("\r\n") else (
            "\n" if orig_lines[chosen_ln - 1].endswith("\n") else ""
        )
        orig_lines[chosen_ln - 1] = mut_ln + ending
        mut_bytes = "".join(orig_lines).encode("utf-8")
        target_file.write_bytes(mut_bytes)
        if not is_exact_path:
            used_wildcard_files.add(chosen_rel)

        peer_paths = [c[0] for c in candidates if c[0] != chosen_rel][:5]
        applied.append(
            AppliedMutation(
                mutation_id=spec.mutation_id,
                description=spec.description,
                language=spec.language,
                path=chosen_rel,
                line=chosen_ln,
                original_line=orig_ln.strip(),
                mutated_line=mut_ln.strip(),
                original_sha256=_sha256_bytes(orig_bytes),
                mutated_sha256=_sha256_bytes(mut_bytes),
                must_match_all=list(spec.must_match_all),
                unchanged_peer_examples=peer_paths,
            )
        )

    return {
        "schema": "ca-mutation-ledger-v1",
        "seed": seed,
        "workspace_root": str(root),
        "total_candidates_mutated": len(applied),
        "mutations": [asdict(m) for m in applied],
    }


def verify_rubric_anchors(workspace_root: str | Path, facts: Sequence[Dict[str, Any]]) -> None:
    """Assert every ground-truth anchor `[path, lo, hi]` exists and is in-bounds on disk."""
    root = Path(workspace_root).resolve()
    for fact in facts:
        anchors = fact.get("anchors") or []
        if not anchors:
            raise ValueError(f"Fact {fact.get('id')} has empty anchors")
        for rel_path, lo, hi in anchors:
            fpath = root / rel_path
            if not fpath.is_file():
                raise FileNotFoundError(f"Fact {fact.get('id')} anchor file missing: {rel_path}")
            line_count = len(fpath.read_text(encoding="utf-8", errors="replace").splitlines())
            if int(lo) < 1 or int(hi) < int(lo) or int(hi) > line_count:
                raise ValueError(
                    f"Fact {fact.get('id')} anchor out of range: {rel_path}:{lo}-{hi} (total {line_count} lines)"
                )


def split_clauses(text: str) -> List[str]:
    return [c.strip() for c in _CLAUSE_SPLIT.split(text or "") if c and c.strip()]


def check_trap_negation_safe(
    answer_text: str,
    subject_pattern: str,
    claim_pattern: str,
    exclude_pattern: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Trigger only when a single clause affirmatively pairs `subject_pattern` and `claim_pattern`."""
    rx_subj = re.compile(subject_pattern, re.IGNORECASE)
    rx_claim = re.compile(claim_pattern, re.IGNORECASE)
    rx_excl = re.compile(exclude_pattern, re.IGNORECASE) if exclude_pattern else None
    for clause in split_clauses(answer_text):
        m_s = rx_subj.search(clause)
        m_c = rx_claim.search(clause)
        if not (m_s and m_c):
            continue
        if rx_excl and rx_excl.search(clause):
            continue
        lo = max(0, min(m_s.start(), m_c.start()) - 6)
        hi = max(m_s.end(), m_c.end()) + 6
        if _NEGATION_CUE.search(clause[lo:hi]):
            continue
        return True, clause
    return False, None


def extract_exposed_locations(
    tool_output: str,
    known_paths: Optional[Iterable[str]] = None,
) -> List[Tuple[str, int]]:
    """Extract deduplicated `(resolved_path, line)` coordinates exposed in any tool output."""
    known_set: Optional[Set[str]] = set(known_paths) if known_paths is not None else None
    suffix_index: Dict[str, Optional[str]] = {}
    if known_set is not None:
        for kp in known_set:
            parts = kp.split("/")
            for idx in range(len(parts)):
                suf = "/".join(parts[idx:])
                if suf in suffix_index and suffix_index[suf] != kp:
                    suffix_index[suf] = None
                else:
                    suffix_index[suf] = kp

    def resolve(raw_p: str) -> Optional[str]:
        if known_set is None:
            return raw_p
        if raw_p in known_set:
            return raw_p
        return suffix_index.get(raw_p)

    found: List[Tuple[str, int]] = []
    active_file: Optional[str] = None
    compare_left_file: Optional[str] = None
    compare_right_file: Optional[str] = None

    for raw_line in (tool_output or "").splitlines():
        stripped = raw_line.strip()
        mh = _RE_HEADER_FILE.match(stripped)
        if mh:
            active_file = resolve(mh.group(1))

        span_files_on_line: List[str] = []
        for mc in _RE_COLON_SPAN.finditer(raw_line):
            rp = resolve(mc.group(1))
            if not rp:
                continue
            span_files_on_line.append(rp)
            active_file = rp
            lo = int(mc.group(2))
            found.append((rp, lo))
            if mc.group(3):
                hi = int(mc.group(3))
                if 0 <= hi - lo <= 120:
                    for ln in range(lo + 1, hi + 1):
                        found.append((rp, ln))
                else:
                    found.append((rp, hi))

        if len(span_files_on_line) >= 2 and (" vs " in raw_line or "↔" in raw_line):
            compare_left_file = span_files_on_line[0]
            compare_right_file = span_files_on_line[1]

        for ma in _RE_AT_LINES.finditer(raw_line):
            rp = resolve(ma.group(1))
            if not rp:
                continue
            active_file = rp
            for num_s in re.findall(r"L?(\d+)", ma.group(2)):
                found.append((rp, int(num_s)))

        if compare_left_file:
            ml = _RE_COMPARE_LEFT_LINE.match(raw_line)
            if ml:
                found.append((compare_left_file, int(ml.group(1))))
        if compare_right_file:
            mr = _RE_COMPARE_RIGHT_LINE.match(raw_line)
            if mr:
                found.append((compare_right_file, int(mr.group(1))))

        if active_file:
            mn = _RE_NUMBERED_LINE.match(raw_line)
            if mn:
                found.append((active_file, int(mn.group(1))))

    return list(dict.fromkeys(found))


_RE_HEADING_BOUNDARY = re.compile(r"^\s*(#{1,4})\s+")
_RE_EXPLICIT_LINE_TOKEN = re.compile(
    r"(?:\bL(\d{1,6})(?:\s*[-~至到–—]\s*L?(\d{1,6}))?\b|第\s*(\d{1,6})(?:\s*[-~至到–—]\s*(\d{1,6}))?\s*行)",
    re.IGNORECASE,
)
_RE_PATH_COLON_LINE = re.compile(
    rf"(\.{_EXT_PATTERN})\s*:\s*L?\d{{1,6}}(?:\s*[-~至到–—]\s*L?\d{{1,6}})?",
    re.IGNORECASE,
)
_RE_STRIP_LINE_TOKENS = re.compile(
    r"(?::\s*L\d{1,6}(?:\s*[-~至到–—]\s*L?\d{1,6})?|"
    r"\bL\d{1,6}(?:\s*[-~至到–—]\s*L?\d{1,6})?\b|"
    r"第\s*\d{1,6}(?:\s*[-~至到–—]\s*\d{1,6})?\s*行|"
    r"(?m:^\s*\d{1,6}(?=\s*(?:\[[^\]]+\]\s*)?\|)))",
    re.IGNORECASE,
)
_RE_ANY_SOURCE_PATH = re.compile(rf"[A-Za-z0-9_./-]+?\.{_EXT_PATTERN}", re.IGNORECASE)
_RE_FILE_DECLARATION_LINE = re.compile(r"(?:^\s*(?:文件|File|路径|Path)\s*[:：]|^\s*#{1,4}\s+)", re.IGNORECASE)


def _build_anchor_path_regex(
    anchor_path: str,
    unique_basenames: Optional[Set[str]] = None,
) -> Tuple[str, re.Pattern[str]]:
    parts = anchor_path.split("/")
    candidates = [re.escape(anchor_path)]
    if len(parts) >= 2:
        candidates.append(re.escape("/".join(parts[-2:])))
    if len(parts) >= 3:
        candidates.append(re.escape("/".join(parts[-3:])))
    base = Path(anchor_path).name
    if unique_basenames is None or base in unique_basenames:
        candidates.append(re.escape(base))
    path_pat = "(?:" + "|".join(dict.fromkeys(candidates)) + ")"
    return path_pat, re.compile(path_pat, re.IGNORECASE)


def _iter_anchor_scoped_lines(
    answer_text: str,
    anchor_path: str,
    unique_basenames: Optional[Set[str]] = None,
) -> List[str]:
    """Return lines in `answer_text` where `anchor_path` is in active scope.

    Tracks Markdown heading hierarchy (`#`..`####`) so child subheadings (`###`)
    inherit a file declared under their parent heading (`##`), while sibling or
    higher headings reset the scope, and explicit file declarations for a
    different file switch scope cleanly.
    """
    _, rx_path = _build_anchor_path_regex(anchor_path, unique_basenames)
    scoped_lines: List[str] = []
    # Stack of (heading_level, is_target_active)
    scope_stack: List[Tuple[int, bool]] = [(0, False)]

    for raw_ln in (answer_text or "").splitlines():
        mh = _RE_HEADING_BOUNDARY.match(raw_ln)
        has_target = bool(rx_path.search(raw_ln))
        has_any_file = bool(_RE_ANY_SOURCE_PATH.search(raw_ln))

        if mh:
            lvl = len(mh.group(1))
            while scope_stack and scope_stack[-1][0] >= lvl:
                scope_stack.pop()
            parent_active = scope_stack[-1][1] if scope_stack else False
            if has_target:
                active = True
            elif has_any_file:
                active = False
            else:
                active = parent_active
            scope_stack.append((lvl, active))
        else:
            if has_target:
                cur_lvl = scope_stack[-1][0]
                scope_stack[-1] = (cur_lvl, True)
            elif has_any_file and _RE_FILE_DECLARATION_LINE.search(raw_ln):
                cur_lvl = scope_stack[-1][0]
                scope_stack[-1] = (cur_lvl, False)

        if scope_stack[-1][1] or has_target:
            scoped_lines.append(raw_ln)
    return scoped_lines


def _strip_line_tokens(text: str) -> str:
    cleaned = _RE_PATH_COLON_LINE.sub(r"\1 ", text or "")
    return _RE_STRIP_LINE_TOKENS.sub(" ", cleaned)


def _patterns_match(patterns: Sequence[str], text: str) -> bool:
    for pat in patterns:
        effective = rf"(?<!\d){re.escape(pat)}(?!\d)" if re.fullmatch(r"\d+", pat) else pat
        if not re.search(effective, text or "", re.IGNORECASE):
            return False
    return True


def _check_citation_near_anchor(
    answer_text: str,
    anchor_path: str,
    lo: int,
    hi: int,
    tolerance: int = 6,
    unique_basenames: Optional[Set[str]] = None,
) -> bool:
    """Verify answer cites `anchor_path` (inline or within the active Markdown subsection/table)
    with an explicit line reference near `[lo, hi]`.
    """
    path_pat, _ = _build_anchor_path_regex(anchor_path, unique_basenames)
    rx_inline = re.compile(
        rf"{path_pat}[^\n\d]{{0,28}}L?(\d{{1,6}})(?:\s*[-~至到–—]\s*L?(\d{{1,6}}))?",
        re.IGNORECASE,
    )
    min_ok = max(1, lo - tolerance)
    max_ok = hi + tolerance
    text = answer_text or ""
    for m in rx_inline.finditer(text):
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        if b < a:
            a, b = b, a
        if not (b < min_ok or a > max_ok):
            return True

    for raw_ln in _iter_anchor_scoped_lines(text, anchor_path, unique_basenames):
        for ml in _RE_EXPLICIT_LINE_TOKEN.finditer(raw_ln):
            g1 = ml.group(1) or ml.group(3)
            g2 = ml.group(2) or ml.group(4)
            if not g1:
                continue
            a = int(g1)
            b = int(g2) if g2 else a
            if b < a:
                a, b = b, a
            if not (b < min_ok or a > max_ok):
                return True
    return False


def score_investigation(
    *,
    facts: Sequence[Dict[str, Any]],
    traps: Sequence[Dict[str, str]],
    tool_outputs: Sequence[str],
    answer_text: str,
    finish_reason: str = "stop",
    known_paths: Optional[Iterable[str]] = None,
    require_line_citation: bool = True,
    cite_tolerance: int = 6,
    usage_summary: Optional[Dict[str, int]] = None,
    structural_tool_outputs: Optional[Sequence[str]] = None,
    require_evidence_content: bool = False,
) -> Dict[str, Any]:
    known_list = list(known_paths) if known_paths is not None else None
    unique_bases: Optional[Set[str]] = None
    if known_list is not None:
        counts: Dict[str, int] = {}
        for kp in known_list:
            b = Path(kp).name
            counts[b] = counts.get(b, 0) + 1
        unique_bases = {b for b, n in counts.items() if n == 1}

    exposed_by_output: List[Tuple[str, Set[Tuple[str, int]]]] = []
    exposed_set: Set[Tuple[str, int]] = set()
    for out in tool_outputs:
        locs = set(extract_exposed_locations(out, known_paths=known_list))
        exposed_by_output.append((out, locs))
        exposed_set.update(locs)

    structural_by_output: List[Tuple[str, Set[Tuple[str, int]]]] = []
    structural_exposed_set: Set[Tuple[str, int]] = set()
    if structural_tool_outputs:
        for out in structural_tool_outputs:
            locs = set(extract_exposed_locations(out, known_paths=known_list))
            structural_by_output.append((out, locs))
            structural_exposed_set.update(locs)

    clean_full_answer = _strip_line_tokens(answer_text or "")

    fact_results = []
    verified_hits = 0
    exposed_hits = 0
    structural_exposed_hits = 0
    evidence_sufficient_hits = 0
    structural_evidence_sufficient_hits = 0
    insufficient_evidence_claims = 0
    mutated_total = 0
    mutated_verified = 0
    memorized_without_evidence = 0
    synthesis_drops = 0

    for f in facts:
        anchors = f.get("anchors") or []
        is_mutated = bool(f.get("is_mutated"))
        if is_mutated:
            mutated_total += 1
        anchor_coords = {
            (p, ln)
            for p, lo, hi in anchors
            for ln in range(int(lo), int(hi) + 1)
        }
        is_exposed = bool(anchor_coords & exposed_set)
        is_structural_exposed = bool(anchor_coords & structural_exposed_set)
        is_cited = any(
            _check_citation_near_anchor(
                answer_text, p, int(lo), int(hi), tolerance=cite_tolerance, unique_basenames=unique_bases
            )
            for p, lo, hi in anchors
        )
        patterns = f.get("must_match_all") or []
        explicit_ev_patterns = f.get("evidence_must_match_all")
        ev_check_patterns = explicit_ev_patterns if explicit_ev_patterns is not None else patterns
        enforce_ev_content = bool(require_evidence_content or explicit_ev_patterns is not None)

        matching_tool_text = _strip_line_tokens(
            "\n".join(out for out, locs in exposed_by_output if not anchor_coords or (locs & anchor_coords))
        )
        matching_structural_text = _strip_line_tokens(
            "\n".join(out for out, locs in structural_by_output if not anchor_coords or (locs & anchor_coords))
        )
        is_evidence_sufficient = bool(
            is_exposed and (not ev_check_patterns or _patterns_match(ev_check_patterns, matching_tool_text))
        )
        is_structural_evidence_sufficient = bool(
            is_structural_exposed
            and (not ev_check_patterns or _patterns_match(ev_check_patterns, matching_structural_text))
        )

        scoped_lines: List[str] = []
        for p, _, _ in anchors:
            scoped_lines.extend(_iter_anchor_scoped_lines(answer_text or "", p, unique_bases))
        clean_scoped = _strip_line_tokens("\n".join(scoped_lines))
        if anchors:
            is_semantic = bool(scoped_lines) and _patterns_match(patterns, clean_scoped)
        else:
            is_semantic = _patterns_match(patterns, clean_full_answer)
        is_semantic_any = is_semantic or _patterns_match(patterns, clean_full_answer)

        if is_exposed:
            exposed_hits += 1
        if is_structural_exposed:
            structural_exposed_hits += 1
        if is_evidence_sufficient:
            evidence_sufficient_hits += 1
        if is_structural_evidence_sufficient:
            structural_evidence_sufficient_hits += 1

        citation_ok = is_cited if require_line_citation else True
        exposure_ok = is_evidence_sufficient if enforce_ev_content else is_exposed
        verified = bool(exposure_ok and citation_ok and is_semantic)
        bucket = "missed"
        if verified:
            verified_hits += 1
            if is_mutated:
                mutated_verified += 1
            bucket = "verified_hit"
        elif enforce_ev_content and is_exposed and not is_evidence_sufficient and is_semantic_any:
            insufficient_evidence_claims += 1
            bucket = "insufficient_tool_evidence"
        elif is_semantic_any and not is_exposed:
            memorized_without_evidence += 1
            bucket = "unverified_memorization"
        elif is_exposed and not verified:
            synthesis_drops += 1
            bucket = "truncation_loss" if finish_reason == "length" else "synthesis_drop"

        fact_results.append({
            "id": f.get("id"),
            "name": f.get("name"),
            "is_mutated": is_mutated,
            "exposed": is_exposed,
            "structural_exposed": is_structural_exposed,
            "evidence_sufficient": is_evidence_sufficient,
            "structural_evidence_sufficient": is_structural_evidence_sufficient,
            "cited": is_cited,
            "semantic": is_semantic,
            "verified": verified,
            "bucket": bucket,
        })

    triggered_traps = []
    for t in traps:
        hit, clause = check_trap_negation_safe(
            answer_text or "",
            t["subject_pattern"],
            t["claim_pattern"],
            exclude_pattern=t.get("exclude_pattern"),
        )
        if hit:
            triggered_traps.append({
                "id": t.get("id"),
                "name": t.get("name"),
                "offending_clause": clause,
            })

    total_facts = len(facts) or 1
    eff_tokens = int((usage_summary or {}).get("effective_tokens") or 0)
    return {
        "total_facts": len(facts),
        "exposed_count": exposed_hits,
        "exposed_rate": round(exposed_hits / total_facts, 4),
        "structural_only_exposed_count": structural_exposed_hits,
        "structural_only_exposed_rate": round(structural_exposed_hits / total_facts, 4),
        "evidence_sufficient_count": evidence_sufficient_hits,
        "evidence_sufficient_rate": round(evidence_sufficient_hits / total_facts, 4),
        "structural_evidence_sufficient_count": structural_evidence_sufficient_hits,
        "structural_evidence_sufficient_rate": round(structural_evidence_sufficient_hits / total_facts, 4),
        "insufficient_evidence_claim_count": insufficient_evidence_claims,
        "verified_count": verified_hits,
        "verified_rate": round(verified_hits / total_facts, 4),
        "mutated_total": mutated_total,
        "mutated_verified_count": mutated_verified,
        "unverified_memorization_count": memorized_without_evidence,
        "synthesis_drop_count": synthesis_drops,
        "finish_reason": finish_reason,
        "trap_violations": triggered_traps,
        "trap_violation_count": len(triggered_traps),
        "effective_tokens": eff_tokens,
        "tokens_per_verified_fact": round(eff_tokens / verified_hits, 1) if (eff_tokens and verified_hits) else None,
        "facts": fact_results,
    }


SOURCE_ONLY_SPEC = {
    "type": "function",
    "function": {
        "name": "source",
        "description": (
            "源码文件与文本检索工具（单次最多 6 条命令）：\n"
            "- `files [路径子串]`：列出文件路径\n"
            "- `grep <关键词或正则> [in=<路径子串>]`：忽略大小写检索源码行\n"
            "- `read <文件路径> <起始行> <结束行>`：读取源码行（单次最多 45 行）"
        ),
        "parameters": {
            "type": "object",
            "properties": {"commands": {"type": "array", "items": {"type": "string"}}},
            "required": ["commands"],
        },
    },
}

RAW_ATLAS_SPEC = {
    "type": "function",
    "function": {
        "name": "atlas",
        "description": (
            "CodeAtlas 结构索引工具（单次最多 6 条命令）：\n"
            "- `locate <目标>`：定位函数、字段与类\n"
            "- `inspect <目标>`：查看定义位置与关联边\n"
            "- `trace <目标> [kind=write|read|call|branch]`：查看读写与调用点\n"
            "- `compare <目标1> [with <目标2>]`：查看结构分组或对比两个目标"
        ),
        "parameters": {
            "type": "object",
            "properties": {"commands": {"type": "array", "items": {"type": "string"}}},
            "required": ["commands"],
        },
    },
}

PURE_ATLAS_GUIDE_TEXT = """CodeAtlas 纯结构调查指南（无 read/grep，仅用索引四原语）
1. 定位实体 -> `locate <词元> [type=<类型>] [in=<路径>]`（支持精确名、驼峰/下划线拆词、前缀及文件名）
2. 查看定义与连接 -> `inspect <目标> [context=3]`（展示声明附近源码行、模块操作分布与上下游关联边）
3. 追踪操作与条件 -> `trace <函数/字段/类/文件> [kind=write|read|call|branch] [in=<目录>] [context=3] [limit=20] [offset=N]`（默认附带前置/提前返回条件、局部值来源与上下文行）
4. 同类对比 -> `compare <目标>`（结构聚类找异类）或 `compare <左目标> with <右目标>`（并排对比两个函数、类或文件差异；留意输出末尾 `[提示]`）。"""

PURE_ATLAS_SPEC = {
    "type": "function",
    "function": {
        "name": "codeatlas",
        "description": (
            "CodeAtlas 纯结构与因果索引工具（单次最多 6 条命令；本环境不提供 files/grep/read 裸读源码工具）：\n"
            "1) `locate <词元> [type=<属主类型>] [in=<路径>]`：按名称、拆词或前缀定位函数、字段、类与文件\n"
            "2) `inspect <目标> [context=0..3]`：查看定义坐标、声明上下文、模块分布与直接上下游关系边\n"
            "3) `trace <目标> [kind=write|read|call|branch] [in=<目录>] [shape=<骨架>] [context=0..3] [limit=1..50] [offset=N]`："
            "追踪目标关联或容器内部的读写/调用/分支站点，自动附带局部前置/提前返回条件、值来源与局部源码上下文\n"
            "4) `compare <目标>` 或 `compare <左目标> with <右目标>`：按计算结构聚类或对比两个函数/类/文件的共享骨架与差异槽位"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "待执行的 CodeAtlas 结构查询命令列表（每次最多 6 条，仅限 locate / inspect / trace / compare）",
                }
            },
            "required": ["commands"],
        },
    },
}


class PlainDiskSourceTool:
    """Pure filesystem `files` / `grep` / `read` executor with zero SQLite or static-analysis tags.

    Used by `source_clean` and the `source` channel of `atlas_raw_dual` so baseline
    arms never receive CodeAtlas `[读]/[写]/[调]/[支]` line annotations or index hints.
    """

    SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
    SKIP_FILES = {".codeatlas_mutation_sandbox"}

    def __init__(self, root: str | Path, *, max_read_lines: int = 45):
        self.root = Path(root).resolve()
        self.max_read_lines = max(10, min(120, int(max_read_lines)))
        self._rel_paths: Optional[List[str]] = None

    def list_paths(self) -> List[str]:
        if self._rel_paths is None:
            paths: List[str] = []
            for p in sorted(self.root.rglob("*")):
                if not p.is_file() or p.name in self.SKIP_FILES:
                    continue
                rel = p.relative_to(self.root)
                if any(part in self.SKIP_DIRS for part in rel.parts[:-1]):
                    continue
                paths.append(rel.as_posix())
            self._rel_paths = paths
        return list(self._rel_paths)

    @staticmethod
    def _parse_kv_and_pos(tokens: List[str]) -> Tuple[List[str], Dict[str, str]]:
        pos: List[str] = []
        kv: Dict[str, str] = {}
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok == "in" and i + 1 < len(tokens):
                kv["in"] = tokens[i + 1]
                i += 2
                continue
            if tok.startswith("--") and len(tok) > 2:
                k = tok[2:].replace("-", "_")
                if "=" in k:
                    kk, vv = k.split("=", 1)
                    kv[kk] = vv
                    i += 1
                elif i + 1 < len(tokens):
                    kv[k] = tokens[i + 1]
                    i += 2
                else:
                    kv[k] = "1"
                    i += 1
                continue
            if "=" in tok and tok.split("=", 1)[0] in ("in", "limit", "offset", "force"):
                kk, vv = tok.split("=", 1)
                kv[kk] = vv
                i += 1
                continue
            pos.append(tok)
            i += 1
        return pos, kv

    def execute_one(self, command: str) -> str:
        try:
            tokens = shlex.split(command.strip())
        except ValueError:
            tokens = command.strip().split()
        if not tokens:
            return "空命令。"
        op = tokens[0].lower()
        rest = tokens[1:]
        if op == "files":
            return self._exec_files(rest)
        if op == "grep":
            return self._exec_grep(rest)
        if op == "read":
            return self._exec_read(rest)
        return f"source 仅支持 files / grep / read（收到 '{op}'）"

    def _exec_files(self, tokens: List[str]) -> str:
        pos, kv = self._parse_kv_and_pos(tokens)
        q = (pos[0] if pos else kv.get("in", "")).strip().casefold()
        offset = max(0, int(kv.get("offset") or 0))
        limit = max(1, min(100, int(kv.get("limit") or 40)))
        matched = [p for p in self.list_paths() if not q or q in p.casefold()]
        if not matched:
            return f"files '{q}': 0 个匹配文件。"
        page = matched[offset : offset + limit]
        lines = [f"[files] 共 {len(matched)} 个文件匹配（显示 {len(page)} 个）:"]
        for p in page:
            lines.append(f"  {p}")
        if offset + limit < len(matched):
            lines.append(f"  … 还有更多文件（下一页 `files {q} offset={offset + limit}`）")
        return "\n".join(lines)

    def _exec_grep(self, tokens: List[str]) -> str:
        pos, kv = self._parse_kv_and_pos(tokens)
        if not pos:
            return "grep 错误: 缺少检索词。"
        pattern = pos[0]
        scope = (kv.get("in") or "").strip().casefold()
        try:
            rx = re.compile(pattern, re.IGNORECASE)
            matcher = lambda s: bool(rx.search(s))
        except re.error:
            pl = pattern.casefold()
            matcher = lambda s: pl in s.casefold()

        hits: List[Tuple[str, int, str]] = []
        for rel in self.list_paths():
            if scope and scope not in rel.casefold():
                continue
            try:
                content = (self.root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for ln, text in enumerate(content.splitlines(), 1):
                if matcher(text):
                    hits.append((rel, ln, text.strip()[:120]))
        if not hits:
            return f"grep '{pattern}': 0 命中。"
        shown = hits[:18]
        out = [f"[grep] '{pattern}' 共 {len(hits)} 处命中（显示前 {len(shown)} 处）:"]
        for p, ln, txt in shown:
            out.append(f"  {p}:{ln}: {txt}")
        if len(hits) > 18:
            mods = Counter(str(Path(p).parent) for p, _, _ in hits[18:])
            dist = "，".join(f"{m}({n})" for m, n in mods.most_common(5))
            out.append(f"  … 其余 {len(hits) - 18} 处分布在: {dist}")
        return "\n".join(out)

    def _exec_read(self, tokens: List[str]) -> str:
        pos, _ = self._parse_kv_and_pos(tokens)
        if not pos:
            return "read 错误: 请使用 `read <文件路径> <起始行> [结束行]`。"
        m_colon = re.match(r"^([^\s:]+):(\d+)(?:-(\d+))?$", pos[0])
        if m_colon:
            raw_path = m_colon.group(1)
            lo = int(m_colon.group(2))
            hi = int(m_colon.group(3) or (lo + self.max_read_lines - 1))
        else:
            raw_path = pos[0]
            lo = int(pos[1]) if len(pos) >= 2 and pos[1].isdigit() else 1
            hi = int(pos[2]) if len(pos) >= 3 and pos[2].isdigit() else (lo + self.max_read_lines - 1)
        lo = max(1, lo)
        hi = max(lo, min(hi, lo + self.max_read_lines - 1))

        norm_raw = raw_path.strip().strip("'\"").lstrip("./")
        all_paths = self.list_paths()
        chosen: Optional[str] = None
        if norm_raw in all_paths:
            chosen = norm_raw
        else:
            exact_suf = [p for p in all_paths if p.endswith("/" + norm_raw) or p == norm_raw]
            if len(exact_suf) > 1:
                return f"read 路径存在 {len(exact_suf)} 个同名候选，请指定更长后缀路径: {', '.join(exact_suf[:6])}"
            if len(exact_suf) == 1:
                chosen = exact_suf[0]
            else:
                substr = [p for p in all_paths if norm_raw.casefold() in p.casefold()]
                if len(substr) == 1:
                    chosen = substr[0]
        if not chosen:
            return f"read 错误: 未找到文件 '{raw_path}'（可用 `files 关键词` 查路径）。"
        try:
            lines = (self.root / chosen).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return f"read 错误: 无法读取 '{chosen}' ({exc})"
        hi = min(len(lines), hi)
        out = [f"[read] {chosen} L{lo}-L{hi}（共 {len(lines)} 行，单次窗口上限 {self.max_read_lines} 行）"]
        for ln in range(lo, hi + 1):
            out.append(f"{ln:4d} | {lines[ln - 1]}")
        if hi < len(lines):
            out.append(f"  … [继续读取: `read {chosen} {hi + 1} {min(len(lines), hi + self.max_read_lines)}`]")
        return "\n".join(out)


class MainlineArmHarness:
    """Executes tool calls for any of the 3 controlled experimental arms on mainline CodeAtlas."""

    def __init__(
        self,
        arm: str,
        root: str | Path,
        db_path: Optional[str | Path] = None,
        snapshot_id: Optional[str] = None,
        *,
        max_read_lines: int = 45,
    ):
        if arm not in ("source_clean", "atlas_pure", "atlas_raw_dual", "atlas_guided_unified"):
            raise ValueError(f"Unknown experimental arm: {arm}")
        self.arm = arm
        self.root = Path(root).resolve()
        self.max_read_lines = max(10, min(120, int(max_read_lines)))
        self.disk_tool = PlainDiskSourceTool(self.root, max_read_lines=self.max_read_lines)
        self.db_path = Path(db_path).resolve() if db_path else None
        self.store: Optional[Store] = None
        self.snapshot_id = snapshot_id
        self.guided_tool: Optional[CodeAtlasAITool] = None
        if arm != "source_clean":
            if self.db_path is None:
                raise ValueError(f"db_path is required for arm `{arm}`")
            self.store = Store(self.db_path, self.root, read_only=True)
            self.snapshot_id = snapshot_id or self.store.current_snapshot_id()
            self.guided_tool = CodeAtlasAITool(
                self.root,
                db_path=self.db_path,
                snapshot_id=self.snapshot_id,
                max_read_lines=self.max_read_lines,
                default_context=2 if arm in ("atlas_pure", "atlas_guided_unified") else 0,
                dedup_reads=(arm == "atlas_guided_unified"),
            )
        self.command_log: List[Dict[str, Any]] = []
        self.structural_outputs: List[str] = []
        self._seen_read_lines: Set[Tuple[str, int]] = set()
        self._first_read_lines: int = 0
        self._duplicate_read_lines: int = 0
        self._seen_all_tool_lines: Set[Tuple[str, int]] = set()
        self._first_all_tool_lines: int = 0
        self._duplicate_all_tool_lines: int = 0
        self._seen_structural_lines: Set[Tuple[str, int]] = set()

    def indexed_paths(self) -> List[str]:
        return self.disk_tool.list_paths()

    def tool_specs(self) -> List[Dict[str, Any]]:
        if self.arm == "source_clean":
            return [SOURCE_ONLY_SPEC]
        if self.arm == "atlas_pure":
            return [PURE_ATLAS_SPEC]
        if self.arm == "atlas_raw_dual":
            return [SOURCE_ONLY_SPEC, RAW_ATLAS_SPEC]
        return [build_unified_tool_spec("codeatlas")]

    def system_prompt_addon(self) -> str:
        if self.arm == "atlas_pure":
            return "\n\n" + PURE_ATLAS_GUIDE_TEXT
        if self.arm == "atlas_guided_unified":
            return "\n\n" + AI_GUIDE_TEXT
        return ""

    def run_tool_call(self, tool_name: str, commands: List[str], *, char_limit_per_cmd: int = 3200) -> str:
        outputs: List[str] = []
        known_paths = self.indexed_paths()
        for raw_cmd in list(commands)[:6]:
            cmd = str(raw_cmd).strip()
            if not cmd:
                continue
            op = cmd.split()[0].lower()
            out = self._dispatch_one(tool_name, op, cmd)
            if len(out) > char_limit_per_cmd:
                out = out[: char_limit_per_cmd - 60] + "\n… [单条输出达到上限已截断，请缩小范围或分页查看]"
            is_blocked = out.startswith("纯结构实验组已禁用")
            exposed_locs = [] if is_blocked else extract_exposed_locations(out, known_paths=known_paths)
            for loc in exposed_locs:
                if loc in self._seen_all_tool_lines:
                    self._duplicate_all_tool_lines += 1
                else:
                    self._seen_all_tool_lines.add(loc)
                    self._first_all_tool_lines += 1
            if op == "read" and not is_blocked:
                for loc in exposed_locs:
                    if loc in self._seen_read_lines:
                        self._duplicate_read_lines += 1
                    else:
                        self._seen_read_lines.add(loc)
                        self._first_read_lines += 1
            elif op in ("locate", "inspect", "trace", "compare") and not is_blocked:
                for loc in exposed_locs:
                    self._seen_structural_lines.add(loc)
                self.structural_outputs.append(f"$ {cmd}\n{out}")
            self.command_log.append({
                "arm": self.arm,
                "tool": tool_name,
                "op": op,
                "cmd": cmd,
                "chars": len(out),
                "blocked": is_blocked,
                "dedup_saved": out.startswith("[已读复用]"),
            })
            outputs.append(f"$ {cmd}\n{out}")
        return "\n\n".join(outputs)

    def _dispatch_one(self, tool_name: str, op: str, cmd: str) -> str:
        if self.arm == "atlas_pure":
            if tool_name != "codeatlas":
                return f"未知工具 {tool_name}"
            if op not in ("locate", "inspect", "trace", "compare"):
                return (
                    f"纯结构实验组已禁用 `{op}`（不提供 files / grep / read 裸看源码功能）；"
                    "请仅使用 `locate` / `inspect` / `trace` / `compare`（可传 `context=3`、`limit=25`、`offset=N`）。"
                )
            assert self.guided_tool is not None
            return self.guided_tool.execute_one(cmd)

        if self.arm == "atlas_guided_unified":
            if tool_name != "codeatlas":
                return f"未知工具 {tool_name}"
            assert self.guided_tool is not None
            return self.guided_tool.execute_one(cmd)

        if tool_name == "source":
            if op not in ("files", "grep", "read"):
                return f"source 仅支持 files / grep / read（收到 '{op}'）"
            return self.disk_tool.execute_one(cmd)

        if self.arm == "atlas_raw_dual" and tool_name == "atlas":
            if op not in ("locate", "inspect", "trace", "compare"):
                return f"atlas 仅支持 locate / inspect / trace / compare（收到 '{op}'）"
            assert self.guided_tool is not None
            out = self.guided_tool.execute_one(
                cmd + (" context=0" if op in ("trace", "inspect") and "context=" not in cmd else "")
            )
            return "\n".join(ln for ln in out.splitlines() if not ln.startswith("[提示]"))

        return f"当前实验组 {self.arm} 未启用工具 {tool_name}"

    def telemetry_summary(self) -> Dict[str, Any]:
        total_chars = sum(c["chars"] for c in self.command_log)
        read_chars = sum(c["chars"] for c in self.command_log if c["op"] == "read" and not c.get("blocked"))
        op_counts = Counter(c["op"] for c in self.command_log if not c.get("blocked"))
        blocked_counts = sum(1 for c in self.command_log if c.get("blocked"))
        atlas_ops = sum(op_counts[k] for k in ("locate", "inspect", "trace", "compare"))
        total_read_lines = self._first_read_lines + self._duplicate_read_lines
        read_char_share = round(read_chars / total_chars, 4) if total_chars else 0.0
        return {
            "arm": self.arm,
            "total_commands": len(self.command_log),
            "atlas_commands": atlas_ops,
            "atlas_command_share": round(atlas_ops / len(self.command_log), 4) if self.command_log else 0.0,
            "op_counts": dict(op_counts),
            "blocked_commands": blocked_counts,
            "total_tool_chars": total_chars,
            "read_chars": read_chars,
            "read_char_share": read_char_share,
            "secondary_read_char_share": read_char_share,
            "first_read_lines": self._first_read_lines,
            "duplicate_read_lines": self._duplicate_read_lines,
            "duplicate_read_line_share": (
                round(self._duplicate_read_lines / total_read_lines, 4) if total_read_lines else 0.0
            ),
            "unique_exposed_lines_all_tools": self._first_all_tool_lines,
            "duplicate_exposed_lines_all_tools": self._duplicate_all_tool_lines,
            "unique_exposed_lines_structural": len(self._seen_structural_lines),
            "dedup_reads_saved": sum(1 for c in self.command_log if c["dedup_saved"]),
        }
