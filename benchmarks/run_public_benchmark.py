#!/usr/bin/env python3
"""Reproducible runner for the CodeAtlas public multi-scale, cross-language benchmark.

Usage examples:
  # 1. Prepare isolated mutated sandboxes, build mainline CodeAtlas indexes, and verify all anchors:
  python3 -m benchmarks.run_public_benchmark \
      --frappe-repo /path/to/frappe \
      --orchard-repo /path/to/OrchardCore \
      --work-dir /tmp/codeatlas_bench_sandboxes \
      --prepare-only

  # 2. Run the full 3-task x 3-arm live LLM benchmark (reads OPENCODE_API_KEY, or local ~/.dsh account):
  OPENCODE_API_KEY=... python3 -m benchmarks.run_public_benchmark \
      --frappe-repo /path/to/frappe \
      --orchard-repo /path/to/OrchardCore \
      --work-dir /tmp/codeatlas_bench_sandboxes \
      --reps 2 --workers 3
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.eval_core import (
    MainlineArmHarness,
    MutationSpec,
    apply_seeded_mutations,
    score_investigation,
    verify_rubric_anchors,
)
from codeatlas import pipeline
from codeatlas.languages import SOURCE_SUFFIXES
from codeatlas.store import Store

DEFAULT_BASE_URL = "https://opencode.ai/inference/go/v1/"
DEFAULT_MODEL_ID = "deepseek-v4.1-flash"
ARMS = ("source_clean", "atlas_pure", "atlas_guided_unified", "atlas_raw_dual")
DEFAULT_RUN_ARMS = ("source_clean", "atlas_pure", "atlas_guided_unified")
EXCLUDED_COPY_DIRS = {
    ".git", "node_modules", "wwwroot", "dist", "bin", "obj", "__pycache__", ".yarn", "cypress"
}


def load_suite_spec(spec_path: Optional[Path] = None) -> Dict[str, Any]:
    path = spec_path or (Path(__file__).resolve().parent / "suite_spec.json")
    raw = json.loads(path.read_text(encoding="utf-8"))
    shared_muts = raw.get("shared_mutations") or {}
    for c_cfg in (raw.get("corpora") or {}).values():
        if "mutations_ref" in c_cfg:
            c_cfg["mutations"] = shared_muts[c_cfg["mutations_ref"]]
    shared_rubrics = raw.get("shared_rubrics") or {}
    for t_cfg in raw.get("tasks") or []:
        if "rubric_ref" in t_cfg:
            rub = shared_rubrics[t_cfg["rubric_ref"]]
            t_cfg["prompt"] = rub["prompt"]
            t_cfg["facts"] = rub["facts"]
            t_cfg["traps"] = rub["traps"]
    return raw


def load_api_key(dsh_account: Optional[str] = None) -> str:
    env_key = os.environ.get("OPENCODE_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if env_key:
        return env_key.strip()
    if dsh_account:
        dsh_dir = Path.home() / ".dsh"
        if dsh_dir.is_dir():
            ruby_script = (
                'p=Dir.home+"/.dsh/"; '
                'a=YAML.safe_load(File.read(p+"profiles/desktop/cordis.patch.yml"))'
                '.find{|v|v["id"]=="opencode-go"}["config"]["accounts"]'
                f'.find{{|v|v["name"]=="{dsh_account}"}}; '
                'raise "account_not_found" unless a; '
                'k = ENV[a["apiKeyEnv"]] || YAML.safe_load(File.read(p+".credentials.yaml"))["refs"].fetch(a["apiKeyEnv"]); '
                'print k'
            )
            key = subprocess.check_output(["ruby", "-ryaml", "-e", ruby_script]).decode().strip()
            if key:
                return key
    raise RuntimeError("Missing API key: set OPENCODE_API_KEY or pass --dsh-account <name>.")


def verify_remote_model(base_url: str, key: str, model_id: str) -> Dict[str, Any]:
    req = urllib.request.Request(
        base_url.rstrip("/") + "/models",
        headers={"User-Agent": "CodeAtlas-PublicBench/1.0", "Authorization": "Bearer " + key},
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        models = json.load(resp).get("data") or []
    found = next((m for m in models if m.get("id") == model_id), None)
    return found or {"id": model_id}


def _copy_source_tree(src_base: Path, dst_root: Path, subtrees: Sequence[str], allowed_langs: Sequence[str]) -> int:
    allowed_exts = {ext for ext, lang in SOURCE_SUFFIXES.items() if lang in set(allowed_langs)}
    roots_to_walk = [src_base / st for st in subtrees] if subtrees else [src_base]
    copied = 0
    for walk_root in roots_to_walk:
        if not walk_root.exists():
            raise FileNotFoundError(f"Missing expected source subtree: {walk_root}")
        for dirpath, dirnames, filenames in os.walk(walk_root):
            dirnames[:] = [d for d in dirnames if d not in EXCLUDED_COPY_DIRS and not d.startswith(".")]
            dp = Path(dirpath)
            for fn in filenames:
                ext = Path(fn).suffix.lower()
                if ext not in allowed_exts:
                    continue
                if fn.endswith((".min.js", ".bundle.js")):
                    continue
                full_src = dp / fn
                rel = full_src.relative_to(src_base)
                full_dst = dst_root / rel
                full_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(full_src, full_dst)
                copied += 1
    return copied


def prepare_corpora(
    spec: Dict[str, Any],
    *,
    frappe_repo: Path,
    orchard_repo: Path,
    work_dir: Path,
    force_rebuild: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Create isolated mutated sandboxes and index them with mainline CodeAtlas."""
    work_dir.mkdir(parents=True, exist_ok=True)
    seed = int(spec["seed"])
    prepared: Dict[str, Dict[str, Any]] = {}

    tasks_by_corpus: Dict[str, List[Dict[str, Any]]] = {}
    for t in spec["tasks"]:
        tasks_by_corpus.setdefault(t["corpus"], []).append(t)

    for corpus_key, c_cfg in spec["corpora"].items():
        repo_root = frappe_repo if "frappe" in corpus_key else orchard_repo
        src_base = (repo_root / c_cfg["source_subdir"]).resolve()
        sandbox_dir = (work_dir / corpus_key / "workspace").resolve()
        db_path = (work_dir / corpus_key / "codeatlas.db").resolve()
        meta_path = (work_dir / corpus_key / "build_meta.json").resolve()

        if meta_path.is_file() and db_path.is_file() and sandbox_dir.is_dir() and not force_rebuild:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            for t in tasks_by_corpus.get(corpus_key, []):
                verify_rubric_anchors(sandbox_dir, t["facts"])
            prepared[corpus_key] = meta
            print(f"[prepare] Reusing verified sandbox `{corpus_key}` ({meta['copied_files']} files, db={meta['db_mib']} MiB)")
            continue

        if sandbox_dir.parent.exists():
            shutil.rmtree(sandbox_dir.parent)
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        (sandbox_dir / ".codeatlas_mutation_sandbox").write_text("sandbox\n", encoding="utf-8")

        t0_copy = time.monotonic()
        copied_files = _copy_source_tree(
            src_base,
            sandbox_dir,
            c_cfg.get("include_subtrees") or [],
            c_cfg["languages"],
        )
        copy_sec = round(time.monotonic() - t0_copy, 2)

        mut_specs = [MutationSpec(**m) for m in c_cfg["mutations"]]
        ledger = apply_seeded_mutations(sandbox_dir, mut_specs, seed=seed)

        for t in tasks_by_corpus.get(corpus_key, []):
            verify_rubric_anchors(sandbox_dir, t["facts"])

        t0_build = time.monotonic()
        store = Store(db_path, sandbox_dir)
        if c_cfg["build_mode"] == "stream_partial":
            pub = store.publish_workspace(label=f"bench-{corpus_key}", allow_partial=True)
            snapshot_id = pub["snapshot_id"]
            stats = pub["stats"]
        else:
            snap = pipeline.build_snapshot(sandbox_dir, label=f"bench-{corpus_key}")
            store.save_snapshot(snap)
            snapshot_id = snap["id"]
            stats = snap.get("stats") or {}
        build_sec = round(time.monotonic() - t0_build, 2)
        db_mib = round(db_path.stat().st_size / (1024 * 1024), 2)

        meta = {
            "corpus": corpus_key,
            "repo_url": c_cfg["repo_url"],
            "pinned_commit": c_cfg["commit"],
            "build_mode": c_cfg["build_mode"],
            "languages": c_cfg["languages"],
            "workspace_dir": str(sandbox_dir),
            "db_path": str(db_path),
            "snapshot_id": snapshot_id,
            "copied_files": copied_files,
            "copy_seconds": copy_sec,
            "index_build_seconds": build_sec,
            "db_mib": db_mib,
            "stats": stats,
            "mutations": ledger["mutations"],
        }
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        prepared[corpus_key] = meta
        print(
            f"[prepare] Built `{corpus_key}`: files={copied_files}, build={build_sec}s, "
            f"db={db_mib} MiB, stats={json.dumps(stats, ensure_ascii=False)}"
        )

    return prepared


def post_chat_completion(
    base_url: str,
    key: str,
    session_id: str,
    payload: Dict[str, Any],
) -> Tuple[Dict[str, Any], float]:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "User-Agent": "CodeAtlas-PublicBench/1.0",
        "x-opencode-session": session_id,
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
    }
    delays = [2.0, 5.0, 12.0, 20.0]
    url = base_url.rstrip("/") + "/chat/completions"
    for attempt in range(len(delays) + 1):
        t0 = time.monotonic()
        req = urllib.request.Request(url, body, headers)
        try:
            with urllib.request.urlopen(req, timeout=240) as resp:
                res = json.load(resp)
            return res, round((time.monotonic() - t0) * 1000.0, 1)
        except urllib.error.HTTPError as exc:
            err_txt = exc.read().decode("utf-8", errors="replace").replace(key, "***")[:240]
            if exc.code in (429, 500, 502, 503, 504) and attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            raise RuntimeError(f"HTTP {exc.code}: {err_txt}") from None
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            raise RuntimeError(f"Network error: {exc}") from None
    raise RuntimeError("Exhausted retries")


def run_single_session(
    *,
    base_url: str,
    key: str,
    model_id: str,
    task_cfg: Dict[str, Any],
    corpus_meta: Dict[str, Any],
    arm: str,
    rep: int,
    max_query_turns: int,
    max_output_tokens: int,
    raw_log_dir: Path,
) -> Dict[str, Any]:
    tag = f"{task_cfg['id']}__{arm}__r{rep}"
    session_id = f"cabench-{int(time.time())}-{tag}"
    harness = MainlineArmHarness(
        arm=arm,
        root=corpus_meta["workspace_dir"],
        db_path=corpus_meta["db_path"],
        snapshot_id=corpus_meta["snapshot_id"],
    )
    known_paths = harness.indexed_paths()

    sys_prompt = (
        f"你正在执行只读代码审计任务（代码库共 {corpus_meta['copied_files']} 个源文件）。"
        "请基于实际工具查询获取的代码证据，给出准确的控制流、状态修改、常量/时间阈值、跨类/跨语言对比结果，"
        "并为每一条关键事实标注精确的文件路径与行号（格式如 `path/to/file.ext:L123`）。"
        "严禁凭预训练印象猜测常量或阈值，严禁编造未读取过的行号。"
        "使用中文作答，结构清晰、详实完整（不要因篇幅省略已查明的关键机制和行号）。"
        f"最多允许 {max_query_turns} 轮工具调用，证据充分时可提前结束并直接输出最终审计报告。"
        + harness.system_prompt_addon()
    )
    msgs: List[Dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": task_cfg["prompt"]},
    ]
    tools = harness.tool_specs()

    tool_outputs: List[str] = []
    prompt_tokens_total = 0
    cached_tokens_total = 0
    uncached_input_tokens_total = 0
    completion_tokens_total = 0
    reasoning_tokens_total = 0
    api_calls = 0
    finish_reason = "unknown"
    final_answer = ""
    t0_session = time.monotonic()

    raw_log_dir.mkdir(parents=True, exist_ok=True)
    raw_jsonl = raw_log_dir / f"{tag}.jsonl"

    with raw_jsonl.open("w", encoding="utf-8") as log_fp:
        for turn_idx in range(max_query_turns + 1):
            is_final_turn = turn_idx == max_query_turns
            payload: Dict[str, Any] = {
                "model": model_id,
                "messages": msgs,
                "temperature": 0,
                "max_tokens": max_output_tokens,
                "stream": False,
            }
            if is_final_turn:
                msgs.append({
                    "role": "user",
                    "content": (
                        "工具查询轮次已达上限。请仅依据前文已获取的代码证据，立即输出完整详实的最终中文代码审计报告，"
                        "务必保留所有已核实的常量阈值、分支条件以及精确的文件路径与行号（`path:L行号`），不要再调用工具。"
                    ),
                })
            else:
                payload["tools"] = tools

            res, api_ms = post_chat_completion(base_url, key, session_id, payload)
            api_calls += 1
            print(json.dumps(res, ensure_ascii=False), file=log_fp, flush=True)

            choice = res["choices"][0]
            msg = choice["message"]
            msgs.append(msg)
            finish_reason = choice.get("finish_reason") or "stop"

            usage = res.get("usage") or {}
            pt = int(usage.get("prompt_tokens") or 0)
            ct = int(usage.get("completion_tokens") or 0)
            cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            rt = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
            prompt_tokens_total += pt
            cached_tokens_total += cached
            uncached_input_tokens_total += max(0, pt - cached)
            completion_tokens_total += ct
            reasoning_tokens_total += rt

            tool_calls = msg.get("tool_calls") or []
            print(
                f"[{tag}] turn={turn_idx + 1} finish={finish_reason} "
                f"uncached_in={max(0, pt - cached)} out={ct} (reason={rt}) calls={len(tool_calls)} ({api_ms}ms)",
                flush=True,
            )

            if not tool_calls:
                final_answer = msg.get("content") or ""
                break

            for call in tool_calls:
                t_name = (call.get("function") or {}).get("name") or ""
                raw_args = (call.get("function") or {}).get("arguments") or "{}"
                try:
                    parsed = json.loads(raw_args)
                    cmds = parsed.get("commands") or []
                    if not isinstance(cmds, list):
                        cmds = [str(cmds)]
                except Exception as exc:
                    err_msg = f"JSON 参数解析失败 ({exc})，请传入 {{\"commands\": [\"...\"]}}"
                    msgs.append({"role": "tool", "tool_call_id": call["id"], "content": err_msg})
                    continue

                out_text = harness.run_tool_call(t_name, cmds)
                tool_outputs.append(out_text)
                msgs.append({"role": "tool", "tool_call_id": call["id"], "content": out_text})

    wall_sec = round(time.monotonic() - t0_session, 2)
    effective_tokens = uncached_input_tokens_total + completion_tokens_total
    usage_summary = {
        "api_calls": api_calls,
        "query_turns": max(0, api_calls - 1),
        "prompt_tokens": prompt_tokens_total,
        "cached_tokens": cached_tokens_total,
        "uncached_input_tokens": uncached_input_tokens_total,
        "completion_tokens": completion_tokens_total,
        "reasoning_tokens": reasoning_tokens_total,
        "visible_answer_tokens": max(0, completion_tokens_total - reasoning_tokens_total),
        "effective_tokens": effective_tokens,
        "wall_seconds": wall_sec,
    }
    telemetry = harness.telemetry_summary()
    score = score_investigation(
        facts=task_cfg["facts"],
        traps=task_cfg["traps"],
        tool_outputs=tool_outputs,
        answer_text=final_answer,
        finish_reason=finish_reason,
        known_paths=known_paths,
        require_line_citation=True,
        cite_tolerance=6,
        usage_summary=usage_summary,
        structural_tool_outputs=harness.structural_outputs,
    )
    (raw_log_dir / f"{tag}.answer.md").write_text(final_answer, encoding="utf-8")

    return {
        "session_tag": tag,
        "task_id": task_cfg["id"],
        "corpus": task_cfg["corpus"],
        "corpus_files": corpus_meta["copied_files"],
        "arm": arm,
        "rep": rep,
        "usage": usage_summary,
        "telemetry": telemetry,
        "score": score,
        "commands": harness.command_log,
    }


def write_public_results(
    out_dir: Path,
    *,
    spec: Dict[str, Any],
    model_info: Dict[str, Any],
    corpora_meta: Dict[str, Dict[str, Any]],
    sessions: Sequence[Dict[str, Any]],
    max_query_turns: int,
    max_output_tokens: int,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    ordered = sorted(sessions, key=lambda s: (s["task_id"], ARMS.index(s["arm"]), s["rep"]))

    # 1. Per-session CSV
    sess_csv = out_dir / "sessions.csv"
    sess_fields = [
        "session_tag", "task_id", "corpus", "corpus_files", "arm", "rep",
        "verified_count", "total_facts", "verified_rate", "exposed_count",
        "structural_only_exposed_count", "evidence_sufficient_count", "structural_evidence_sufficient_count",
        "mutated_verified_count", "mutated_total", "unverified_memorization_count",
        "synthesis_drop_count", "trap_violation_count", "finish_reason",
        "query_turns", "total_commands", "atlas_commands", "atlas_command_share",
        "total_tool_chars", "read_chars", "secondary_read_char_share",
        "first_read_lines", "duplicate_read_lines", "duplicate_read_line_share",
        "unique_exposed_lines_all_tools", "unique_exposed_lines_structural",
        "dedup_reads_saved",
        "uncached_input_tokens", "completion_tokens", "reasoning_tokens",
        "effective_tokens", "tokens_per_verified_fact", "wall_seconds",
    ]
    with sess_csv.open("w", encoding="utf-8", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=sess_fields)
        writer.writeheader()
        for s in ordered:
            sc, us, tl = s["score"], s["usage"], s["telemetry"]
            writer.writerow({
                "session_tag": s["session_tag"],
                "task_id": s["task_id"],
                "corpus": s["corpus"],
                "corpus_files": s["corpus_files"],
                "arm": s["arm"],
                "rep": s["rep"],
                "verified_count": sc["verified_count"],
                "total_facts": sc["total_facts"],
                "verified_rate": sc["verified_rate"],
                "exposed_count": sc["exposed_count"],
                "structural_only_exposed_count": sc.get("structural_only_exposed_count", 0),
                "evidence_sufficient_count": sc.get("evidence_sufficient_count", 0),
                "structural_evidence_sufficient_count": sc.get("structural_evidence_sufficient_count", 0),
                "mutated_verified_count": sc["mutated_verified_count"],
                "mutated_total": sc["mutated_total"],
                "unverified_memorization_count": sc["unverified_memorization_count"],
                "synthesis_drop_count": sc["synthesis_drop_count"],
                "trap_violation_count": sc["trap_violation_count"],
                "finish_reason": sc["finish_reason"],
                "query_turns": us["query_turns"],
                "total_commands": tl["total_commands"],
                "atlas_commands": tl["atlas_commands"],
                "atlas_command_share": tl["atlas_command_share"],
                "total_tool_chars": tl["total_tool_chars"],
                "read_chars": tl["read_chars"],
                "secondary_read_char_share": tl["secondary_read_char_share"],
                "first_read_lines": tl.get("first_read_lines", 0),
                "duplicate_read_lines": tl.get("duplicate_read_lines", 0),
                "duplicate_read_line_share": tl.get("duplicate_read_line_share", 0.0),
                "unique_exposed_lines_all_tools": tl.get("unique_exposed_lines_all_tools", 0),
                "unique_exposed_lines_structural": tl.get("unique_exposed_lines_structural", 0),
                "dedup_reads_saved": tl["dedup_reads_saved"],
                "uncached_input_tokens": us["uncached_input_tokens"],
                "completion_tokens": us["completion_tokens"],
                "reasoning_tokens": us["reasoning_tokens"],
                "effective_tokens": us["effective_tokens"],
                "tokens_per_verified_fact": sc["tokens_per_verified_fact"],
                "wall_seconds": us["wall_seconds"],
            })

    # 2. Per-command CSV
    cmd_csv = out_dir / "commands.csv"
    with cmd_csv.open("w", encoding="utf-8", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=["session_tag", "task_id", "arm", "rep", "idx", "tool", "op", "chars", "dedup_saved", "cmd"])
        writer.writeheader()
        for s in ordered:
            for idx, c in enumerate(s["commands"], 1):
                writer.writerow({
                    "session_tag": s["session_tag"],
                    "task_id": s["task_id"],
                    "arm": s["arm"],
                    "rep": s["rep"],
                    "idx": idx,
                    "tool": c["tool"],
                    "op": c["op"],
                    "chars": c["chars"],
                    "dedup_saved": c["dedup_saved"],
                    "cmd": c["cmd"],
                })

    # 3. Aggregated summary.json (sanitized of local machine temp paths)
    public_corpora = {}
    for ck, cm in corpora_meta.items():
        public_corpora[ck] = {
            k: v for k, v in cm.items() if k not in ("workspace_dir", "db_path")
        }

    aggregates: Dict[str, Any] = {}
    for s in ordered:
        key = f"{s['task_id']}__{s['arm']}"
        bucket = aggregates.setdefault(key, [])
        bucket.append(s)

    arm_task_means = []
    for key, items in aggregates.items():
        n = len(items)
        arm_task_means.append({
            "task_id": items[0]["task_id"],
            "corpus": items[0]["corpus"],
            "corpus_files": items[0]["corpus_files"],
            "arm": items[0]["arm"],
            "runs": n,
            "mean_verified_count": round(sum(x["score"]["verified_count"] for x in items) / n, 2),
            "total_facts": items[0]["score"]["total_facts"],
            "mean_verified_rate": round(sum(x["score"]["verified_rate"] for x in items) / n, 4),
            "mean_exposed_count": round(sum(x["score"]["exposed_count"] for x in items) / n, 2),
            "mean_structural_only_exposed_count": round(sum(x["score"].get("structural_only_exposed_count", 0) for x in items) / n, 2),
            "mean_evidence_sufficient_count": round(sum(x["score"].get("evidence_sufficient_count", 0) for x in items) / n, 2),
            "mean_structural_evidence_sufficient_count": round(sum(x["score"].get("structural_evidence_sufficient_count", 0) for x in items) / n, 2),
            "mean_mutated_verified": round(sum(x["score"]["mutated_verified_count"] for x in items) / n, 2),
            "mutated_total": items[0]["score"]["mutated_total"],
            "total_unverified_memorization": sum(x["score"]["unverified_memorization_count"] for x in items),
            "total_trap_violations": sum(x["score"]["trap_violation_count"] for x in items),
            "mean_commands": round(sum(x["telemetry"]["total_commands"] for x in items) / n, 1),
            "mean_atlas_command_share": round(sum(x["telemetry"]["atlas_command_share"] for x in items) / n, 4),
            "mean_tool_chars": round(sum(x["telemetry"]["total_tool_chars"] for x in items) / n, 1),
            "mean_secondary_read_share": round(sum(x["telemetry"]["secondary_read_char_share"] for x in items) / n, 4),
            "mean_first_read_lines": round(sum(x["telemetry"].get("first_read_lines", 0) for x in items) / n, 1),
            "mean_duplicate_read_lines": round(sum(x["telemetry"].get("duplicate_read_lines", 0) for x in items) / n, 1),
            "mean_duplicate_read_line_share": round(sum(x["telemetry"].get("duplicate_read_line_share", 0.0) for x in items) / n, 4),
            "mean_unique_exposed_lines_all_tools": round(sum(x["telemetry"].get("unique_exposed_lines_all_tools", 0) for x in items) / n, 1),
            "mean_unique_exposed_lines_structural": round(sum(x["telemetry"].get("unique_exposed_lines_structural", 0) for x in items) / n, 1),
            "mean_effective_tokens": round(sum(x["usage"]["effective_tokens"] for x in items) / n, 1),
            "mean_wall_seconds": round(sum(x["usage"]["wall_seconds"] for x in items) / n, 1),
        })

    summary = {
        "schema": "codeatlas-public-benchmark-results-v1",
        "status_note": spec["status_note"],
        "seed": spec["seed"],
        "protocol": {
            "arms": sorted({s["arm"] for s in ordered}, key=lambda a: ARMS.index(a)),
            "max_query_turns": max_query_turns,
            "max_output_tokens": max_output_tokens,
            "temperature": 0,
            "scoring_gates": ["exposed_in_tool_output", "line_citation_within_6_lines", "semantic_regex_match"],
            "memorization_without_exposure_score": 0,
        },
        "model": {
            "id": model_info.get("id"),
            "canonical_id": model_info.get("canonical_id"),
            "knowledge_cutoff": model_info.get("knowledge"),
        },
        "corpora": public_corpora,
        "task_arm_aggregates": arm_task_means,
        "sessions": [
            {
                "session_tag": s["session_tag"],
                "task_id": s["task_id"],
                "corpus": s["corpus"],
                "corpus_files": s["corpus_files"],
                "arm": s["arm"],
                "rep": s["rep"],
                "usage": s["usage"],
                "telemetry": s["telemetry"],
                "score": s["score"],
            }
            for s in ordered
        ],
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Run the public CodeAtlas cross-language & multi-scale benchmark.")
    ap.add_argument("--frappe-repo", type=Path, required=True, help="Path to local clone of frappe/frappe")
    ap.add_argument("--orchard-repo", type=Path, required=True, help="Path to local clone of OrchardCMS/OrchardCore")
    ap.add_argument("--work-dir", type=Path, required=True, help="Isolated directory for mutated sandboxes & SQLite DBs")
    ap.add_argument("--out-dir", type=Path, default=Path(__file__).resolve().parent / "results", help="Output directory for public summary/CSV files")
    ap.add_argument("--raw-log-dir", type=Path, default=None, help="Directory for raw API JSONL logs (defaults to <work-dir>/raw_logs)")
    ap.add_argument("--prepare-only", action="store_true", help="Only prepare mutated sandboxes, build indexes, and verify anchors")
    ap.add_argument("--force-rebuild", action="store_true", help="Rebuild sandboxes even if already cached in --work-dir")
    ap.add_argument("--tasks", nargs="*", default=None, help="Subset of task IDs to run")
    ap.add_argument("--arms", nargs="*", default=list(DEFAULT_RUN_ARMS), help="Subset of arms to run")
    ap.add_argument("--reps", type=int, default=2, help="Repetitions per (task, arm)")
    ap.add_argument("--workers", type=int, default=3, help="Parallel session workers")
    ap.add_argument("--max-turns", type=int, default=10, help="Maximum tool query turns before final synthesis")
    ap.add_argument("--max-output-tokens", type=int, default=16384, help="Max completion tokens per turn (prevents synthesis truncation)")
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL)
    ap.add_argument("--model", default=DEFAULT_MODEL_ID)
    ap.add_argument("--dsh-account", default=None, help="Optional local ~/.dsh OpenCode Go account name")
    args = ap.parse_args(argv)

    spec = load_suite_spec()
    corpora_meta = prepare_corpora(
        spec,
        frappe_repo=args.frappe_repo.resolve(),
        orchard_repo=args.orchard_repo.resolve(),
        work_dir=args.work_dir.resolve(),
        force_rebuild=args.force_rebuild,
    )
    if args.prepare_only:
        print("[done] All sandboxes, mainline indexes, and ground-truth anchors verified.")
        return 0

    key = load_api_key(args.dsh_account)
    model_info = verify_remote_model(args.base_url, key, args.model)
    print(f"[model] Verified remote model: id={model_info.get('id')} canonical={model_info.get('canonical_id')}")

    selected_tasks = [
        t for t in spec["tasks"]
        if not args.tasks or t["id"] in set(args.tasks)
    ]
    selected_arms = [a for a in args.arms if a in ARMS]
    raw_log_dir = (args.raw_log_dir or (args.work_dir / "raw_logs")).resolve()

    jobs = []
    for rep in range(1, args.reps + 1):
        for t_cfg in selected_tasks:
            for arm in selected_arms:
                jobs.append((t_cfg, corpora_meta[t_cfg["corpus"]], arm, rep))

    print(f"[run] Launching {len(jobs)} controlled sessions across {args.workers} workers...")
    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {
            pool.submit(
                run_single_session,
                base_url=args.base_url,
                key=key,
                model_id=args.model,
                task_cfg=t_cfg,
                corpus_meta=c_meta,
                arm=arm,
                rep=rep,
                max_query_turns=args.max_turns,
                max_output_tokens=args.max_output_tokens,
                raw_log_dir=raw_log_dir,
            ): f"{t_cfg['id']}__{arm}__r{rep}"
            for (t_cfg, c_meta, arm, rep) in jobs
        }
        for fut in as_completed(futs):
            tag = futs[fut]
            res = fut.result()
            results.append(res)
            sc = res["score"]
            us = res["usage"]
            tl = res["telemetry"]
            print(
                f"[complete] {tag}: verified={sc['verified_count']}/{sc['total_facts']} "
                f"(mut={sc['mutated_verified_count']}/{sc['mutated_total']}, "
                f"mem_unverified={sc['unverified_memorization_count']}, traps={sc['trap_violation_count']}) "
                f"eff_tok={us['effective_tokens']} read_share={tl['secondary_read_char_share']:.1%}",
                flush=True,
            )

    write_public_results(
        args.out_dir.resolve(),
        spec=spec,
        model_info=model_info,
        corpora_meta=corpora_meta,
        sessions=results,
        max_query_turns=args.max_turns,
        max_output_tokens=args.max_output_tokens,
    )
    print(f"[saved] Wrote public benchmark artifacts to {args.out_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
