"""HTTP API and static frontend for CodeAtlas.

Standard-library ThreadingHTTPServer; all state is persisted locally in SQLite.
"""
from __future__ import annotations

import copy
import json
import mimetypes
import os
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from . import ANALYSIS_VERSION, APP_NAME, RULES_VERSION, __version__
from . import graphview, pipeline, query_api
from .store import Store, now_iso


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def _safe_copy(value: Any) -> Any:
    return copy.deepcopy(value)


def _as_int(value: Any, default: int, minimum: int = 0, maximum: int = 10000) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, n))


class AppState:
    def __init__(self, root: str | Path = ".", *, db_path: Optional[str | Path] = None,
                 config_path: Optional[str] = None, dist_dir: Optional[str | Path] = None,
                 seed: bool = True):
        self.root = Path(root).resolve()
        self.config_path = config_path
        default_db = self.root / "data" / "codeatlas.sqlite3"
        self.db_path = Path(db_path) if db_path else default_db
        self.store = Store(self.db_path, self.root, project_name=APP_NAME)
        self.dist_dir = Path(dist_dir) if dist_dir else (self.root / "web" / "dist")
        self.lock = threading.RLock()
        self.run_lock = threading.RLock()
        if seed:
            self.ensure_seed()

    # ---------------- lazy module access ----------------
    @property
    def labels(self):
        from . import labels
        return labels

    @property
    def enrichment(self):
        from . import enrichment
        return enrichment

    @property
    def search_engine(self):
        from . import search
        return search

    @property
    def acceptance(self):
        from . import acceptance
        return acceptance

    # ---------------- seeding & snapshots ----------------
    def ensure_seed(self) -> None:
        with self.lock:
            if self.store.current_snapshot_id() is None:
                self.rebuild_snapshot("full", "初始静态快照", initial=True)
                self.ensure_demo_observation()

    def ensure_demo_observation(self) -> None:
        obs = self.store.list_observations()
        if any(o.get("id") == "obs_demo_001" for o in obs):
            return
        snapshot = self.store.get_snapshot_raw()
        if snapshot is None:
            return
        build = next((b for b in snapshot.get("builds", []) if b.get("id") == "arm64-o2"), None)
        if not build:
            return
        self.store.save_observation({
            "id": "obs_demo_001", "run_id": "run_demo_001", "snapshot_id": None,
            "build_id": "arm64-o2", "entry": "same_result", "target_name": "twice",
            "inputs": {"flag": True, "x": 7},
            "events": [
                {"kind": "entry", "address": 0x44, "address_hex": "0x44", "label": "进入 same_result"},
                {"kind": "select", "address": 0x58, "address_hex": "0x58", "target": "twice", "label": "csel 选择 twice（w0 ≠ 0）"},
                {"kind": "transfer", "address": 0x60, "address_hex": "0x60", "target": "twice", "label": "br x2 尾转移到 twice"},
                {"kind": "return", "label": "twice 返回 14 = 7 × 2"},
            ],
            "note": "演示用示例轨迹，不是对真实程序的执行记录；只用于展示单次观察与静态候选集合并存（T18）。",
            "is_demo": True, "created_at": now_iso(), "observed_at": now_iso(),
        })

    def _decorate(self, raw: Dict[str, Any], annotations: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        anns = annotations if annotations is not None else self.store.list_annotations()
        try:
            return self.labels.decorate_snapshot(raw, anns)
        except Exception:
            # Decorating must not hide static facts even if an optional label module fails.
            dec = _safe_copy(raw)
            dec["annotations"] = []
            dec["effective_labels"] = {"entities": {}, "operations": {}}
            return dec

    def _conflict_ids(self, decorated: Dict[str, Any]) -> set:
        out = set()
        for target, lab in (decorated.get("effective_labels") or {}).get("entities", {}).items():
            if lab.get("has_conflict"):
                out.update(lab.get("annotation_ids") or [])
        return out

    def _annotation_views(self, raw: Dict[str, Any], all_annotations: List[Dict[str, Any]],
                          decorated: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        seq = int(raw.get("seq") or 0)
        entity_ids = {e["id"] for e in raw.get("entities", [])}
        effective_ids = {a.get("id") for a in decorated.get("annotations", [])}
        conflict_ids = self._conflict_ids(decorated)
        views = []
        for ann in sorted(all_annotations, key=lambda a: (a.get("created_at") or "", a.get("id") or "")):
            v = _safe_copy(ann)
            target = v.get("target_id")
            revoked = v.get("revoked_at_seq")
            if revoked is not None and seq >= int(revoked):
                status = "revoked"
            elif target not in entity_ids:
                status = "orphaned"
            elif v.get("id") in conflict_ids:
                status = "conflict"
            else:
                status = "active"
            if v.get("status") in ("revoked", "rejected", "inactive", "deleted") and v.get("id") not in effective_ids:
                if status == "active":
                    status = str(v.get("status"))
            v["status"] = status
            v["effective"] = v.get("id") in effective_ids
            views.append(v)
        effective_views = [v for v in views if v.get("effective")]
        return effective_views, views

    def _snapshot_side(self, snapshot_id: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        current = self.store.current_snapshot_id()
        sid = snapshot_id or current
        raw = self.store.get_snapshot_raw(sid) if sid else None
        if raw is None:
            return None, None, [], []
        anns = self.store.list_annotations()
        decorated = self._decorate(raw, anns)
        # Old library copies remain readable, but proof-bearing projections are
        # quarantined so families/search/bootstrap cannot present them as new proof.
        from .proof_policy import isolate_snapshot_for_current_use
        decorated, _legacy_view = isolate_snapshot_for_current_use(decorated)
        effective, all_views = self._annotation_views(raw, anns, decorated)
        decorated["annotations"] = effective
        decorated["is_current"] = raw.get("id") == current
        decorated["stats"] = dict(decorated.get("stats") or {})
        decorated["stats"]["candidate_names"] = sum(
            1 for a in effective if a.get("kind") == "name" and a.get("display_name")
        )
        decorated["stats"]["model_requests"] = self.store.count_llm_invocations(raw["id"])
        return raw, decorated, effective, all_views

    def rebuild_snapshot(self, mode: str = "incremental", label: Optional[str] = None,
                         initial: bool = False) -> Dict[str, Any]:
        mode = "full" if str(mode).lower() == "full" else "incremental"
        if initial:
            mode = "full"
        with self.lock, self.store.get_analysis_cache() as cache:
            seq = self.store.next_seq()
            current = self.store.current_snapshot_id()
            sid = f"snap_{seq:06d}_{uuid.uuid4().hex[:8]}"
            created = now_iso()
            try:
                snapshot = pipeline.build_snapshot(
                    self.root, mode=mode, analysis_cache=cache, snapshot_id=sid, seq=seq,
                    label=label or ("初始静态快照" if initial else ("增量构建" if mode == "incremental" else "全量构建")),
                    parent_id=None if initial else current, config_path=self.config_path,
                    created_at=created,
                )
            except Exception as error:
                self.store.add_activity("rebuild_failed", "重建失败，保留上一发布版本",
                                        f"{type(error).__name__}: {error}", current)
                raise ApiError(500, "rebuild_failed", f"重建失败，当前版本未被替换：{error}")
            self.store.save_snapshot(snapshot, set_current=True)
            self.store.save_analysis_cache(cache, cache.entries)
            self.store.add_activity(
                "snapshot_published",
                ("发布初始静态快照" if initial else ("发布增量快照" if mode == "incremental" else "发布全量快照")),
                f"{sid} · 分析 {snapshot['rebuild']['analyzed_functions']} 个函数，复用 {snapshot['rebuild']['reused_functions']} 个；模型请求 0。",
                sid,
            )
        # Plan tasks outside the main lock (still deterministic; no model calls).
        try:
            self.ensure_tasks_for_snapshot(snapshot)
        except Exception:
            traceback.print_exc()
        # Warm the immutable per-snapshot acceptance cache before replying so
        # the first UI bootstrap/reload does not pay repeated label-copy cost.
        # Initial seeding adds the demo observation after this rebuild; that
        # path warms acceptance in ensure_seed once the observation exists.
        if not initial:
            try:
                self.acceptance_view(sid)
            except Exception:
                traceback.print_exc()
        raw, decorated, effective, _ = self._snapshot_side(sid)
        return {"snapshot_id": sid, "snapshot": decorated, "current_snapshot_id": self.store.current_snapshot_id()}

    def activate_snapshot(self, snapshot_id: str) -> Dict[str, Any]:
        if not self.store.get_snapshot_row(snapshot_id):
            raise ApiError(404, "snapshot_not_found", f"找不到快照 {snapshot_id}")
        with self.lock:
            self.store.activate_snapshot(snapshot_id)
            row = self.store.get_snapshot_row(snapshot_id) or {}
            self.store.add_activity("snapshot_activated", "切换当前发布版本", f"当前快照：{snapshot_id}（seq {row.get('seq')}）", snapshot_id)
        return {"current_snapshot_id": snapshot_id}

    # ---------------- LLM settings & tasks ----------------
    def _llm_settings(self) -> Dict[str, Any]:
        data = self.store.get_setting("llm", {})
        if not isinstance(data, dict):
            data = {}
        provider = str(data.get("provider") or "disabled")
        if provider not in ("disabled", "scripted", "openai"):
            provider = "disabled"
        try:
            max_requests = max(1, min(100, int(data.get("max_requests", 20))))
        except (TypeError, ValueError):
            max_requests = 20
        return {"provider": provider, "max_requests": max_requests, "model": data.get("model")}

    def llm_info(self, raw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        settings = self._llm_settings()
        provider = settings["provider"]
        enr = self.enrichment
        remote_configured = False
        remote_missing: List[str] = []
        remote_model: Optional[str] = None
        try:
            remote_configured = bool(enr.OpenAICompatibleProvider.is_configured())
            remote_missing = list(enr.OpenAICompatibleProvider.missing_config())
            if remote_configured:
                remote_model = enr.OpenAICompatibleProvider.resolve_config().get("model")
        except Exception:
            remote_configured = False
        if provider == "openai" and not remote_configured:
            provider = "disabled"
        sid = raw.get("id") if raw else self.store.current_snapshot_id()
        invocations = self.store.list_llm_invocations(sid) if sid else []
        used = len(invocations) if sid else 0
        max_requests = settings["max_requests"]
        tokens_in = sum(int(i.get("tokens_in") or 0) for i in invocations)
        tokens_out = sum(int(i.get("tokens_out") or 0) for i in invocations)
        model = None
        if provider == "scripted":
            model = "scripted-v1"
        elif provider == "openai":
            model = remote_model
        available = ["disabled", "scripted"] + (["openai"] if remote_configured else [])
        return {
            "provider": provider, "model": model, "available_providers": available,
            "remote_configured": remote_configured, "remote_missing": remote_missing,
            "budget": {"max_requests": max_requests, "used": used,
                       "remaining": max(0, max_requests - used),
                       "tokens_in": tokens_in, "tokens_out": tokens_out},
            "requests": invocations,
        }

    def update_llm_settings(self, body: Dict[str, Any]) -> Dict[str, Any]:
        current = self._llm_settings()
        provider = str(body.get("provider") or current["provider"])
        if provider not in ("disabled", "scripted", "openai"):
            raise ApiError(422, "invalid_provider", "provider 只能是 disabled、scripted 或 openai")
        if provider == "openai":
            enr = self.enrichment
            missing = list(enr.OpenAICompatibleProvider.missing_config())
            if missing:
                raise ApiError(422, "llm_not_configured",
                               "远程模型未配置：请先设置环境变量 " + "、".join(missing),
                               {"missing": missing})
        max_requests = current["max_requests"]
        if body.get("max_requests") is not None:
            try:
                max_requests = int(body["max_requests"])
            except (TypeError, ValueError):
                raise ApiError(422, "invalid_budget", "max_requests 应为 1–100 的整数")
            if not 1 <= max_requests <= 100:
                raise ApiError(422, "invalid_budget", "max_requests 应为 1–100 的整数")
        data = {"provider": provider, "max_requests": max_requests}
        model = body.get("model")
        if provider == "openai":
            data["model"] = model or self.enrichment.OpenAICompatibleProvider.resolve_config().get("model")
        self.store.set_setting("llm", data)
        self.store.add_activity("llm_settings", "更新模型设置",
                                f"provider={provider}，预算 {max_requests} 次；远程可用={provider == 'openai' or 'no'}", None)
        return self.llm_info()

    def ensure_tasks_for_snapshot(self, snapshot: Dict[str, Any], mode: str = "health") -> Tuple[List[Dict[str, Any]], int]:
        sid = snapshot["id"]
        existing = self.store.list_tasks(sid)
        if existing:
            return existing, 0
        planned = []
        try:
            planned = self.enrichment.plan_tasks(snapshot, mode=mode)
        except Exception:
            traceback.print_exc()
        created = 0
        for item in planned:
            key = str(item.get("cache_key") or item.get("task_key") or "")
            if not key:
                continue
            if self.store.find_task_by_key(sid, key):
                continue
            t = _safe_copy(item)
            tid = self.store.next_id("task", "task")
            t["id"] = tid
            t["task_id"] = tid
            t["snapshot_id"] = sid
            t.setdefault("cache_key", key)
            t["task_key"] = key
            t["status"] = "pending"
            t.setdefault("why_model", t.get("reason"))
            t.setdefault("why", t.get("why_model"))
            t.setdefault("priority", 50)
            t["attempts"] = int(t.get("attempts") or 0)
            t["annotation_ids"] = []
            t["disposition"] = None
            t["model"] = None
            t["cache_hit"] = False
            t["validation"] = None
            t["created_at"] = now_iso()
            t["updated_at"] = t["created_at"]
            self.store.save_task(t)
            created += 1
        if created:
            self.store.add_activity("tasks_planned", "生成补义任务计划",
                                    f"新增 {created} 个待处理任务；静态路径未调用任何模型。", sid)
        return self.store.list_tasks(sid), created

    def _task_view(self, task: Dict[str, Any]) -> Dict[str, Any]:
        t = _safe_copy(task)
        anns = []
        for aid in t.get("annotation_ids") or []:
            ann = self.store.get_annotation(aid)
            if ann:
                anns.append(self._annotation_view(ann, None))
        t["annotation"] = anns[0] if anns else None
        return t

    def _annotation_view(self, ann: Dict[str, Any], raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        v = _safe_copy(ann)
        seq = int((raw or {}).get("seq") or 0) if raw else None
        revoked = v.get("revoked_at_seq")
        if revoked is not None and (seq is None or seq >= int(revoked)):
            v["status"] = "revoked"
        return v

    def _provider_for_task(self, task: Dict[str, Any]) -> Tuple[str, Any, str]:
        settings = self._llm_settings()
        provider = settings["provider"]
        if provider == "disabled":
            raise ApiError(422, "llm_disabled", "模型补义当前被禁用（provider=disabled）；静态分析、搜索和阅读不受影响。")
        if provider == "scripted":
            return "scripted", self.enrichment.ScriptedProvider(), "scripted-v1"
        if provider == "openai":
            enr = self.enrichment
            missing = list(enr.OpenAICompatibleProvider.missing_config())
            if missing:
                raise ApiError(422, "llm_not_configured", "远程模型未配置：缺少 " + "、".join(missing), {"missing": missing})
            p = enr.OpenAICompatibleProvider()
            model = enr.OpenAICompatibleProvider.resolve_config().get("model")
            return "openai", p, model
        raise ApiError(422, "invalid_provider", "未知的模型 provider")

    def _build_model_annotation_spec(self, task: Dict[str, Any], suggestion: Dict[str, Any],
                                     validation: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(suggestion, dict):
            return None
        name = suggestion.get("display_name") or suggestion.get("name")
        kind = suggestion.get("kind") or "name"
        if not name or kind != "name":
            return None
        ev_refs = [str(x) for x in (suggestion.get("evidence_refs") or [])]
        ev_by_ref = {str(ev.get("ref")): ev for ev in task.get("evidence", []) if isinstance(ev, dict)}
        evidence: List[Dict[str, Any]] = []
        for ref in ev_refs:
            ev = ev_by_ref.get(ref)
            if not ev:
                continue
            location = ev.get("location")
            span = ev.get("span")
            if span is None and isinstance(location, str) and ":" in location:
                # Keep a small location hint; labels' evidence validator accepts it as free text.
                span = None
            evidence.append({
                "kind": ev.get("kind") or "source", "ref": location or ev.get("ref") or ref,
                "label": ev.get("label") or ref, "span": span, "entity_id": ev.get("entity_id"),
                "task_evidence_ref": ref,
            })
        if not evidence:
            return None
        evidence.append({"kind": "model", "ref": task.get("id"),
                         "label": f"模型候选建议（{task.get('kind')} 任务，仅候选）",
                         "span": None, "entity_id": None})
        scope = suggestion.get("scope") or task.get("scope") or {}
        return {
            "target_id": task.get("target_id"),
            "kind": "name", "display_name": str(name),
            "display_name_zh": suggestion.get("display_name_zh"),
            "aliases": [str(a) for a in (suggestion.get("aliases") or [])],
            "scope": scope if isinstance(scope, dict) else {"label": str(scope)},
            "note": suggestion.get("summary") or validation.get("summary") or "模型补义候选建议",
            "source": "model", "confirmed": False, "evidence": evidence, "task_id": task.get("id"),
            "warnings": list(suggestion.get("warnings") or []),
            "alternatives": list(suggestion.get("alternatives") or []),
        }

    def _create_annotation_record(self, raw: Dict[str, Any], spec: Dict[str, Any], *,
                                  source: str = "user", task_id: Optional[str] = None,
                                  allow_conflict: bool = False, add_activity: bool = True,
                                  skip_validation: bool = False) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        existing_all = self.store.list_annotations()
        target_id = spec.get("target_id")
        entity_ids = {e["id"] for e in raw.get("entities", [])}
        if target_id not in entity_ids:
            raise ApiError(404, "target_not_found", f"目标实体不在当前快照中：{target_id}")
        display_name = str(spec.get("display_name") or "").strip()
        if not display_name or len(display_name) > 80:
            raise ApiError(422, "invalid_display_name", "display_name 应为 1–80 个字符的显示名")
        kind = spec.get("kind") or "name"
        if kind not in ("name", "role", "concept", "note"):
            raise ApiError(422, "invalid_annotation_kind", "批注 kind 只能是 name、role、concept 或 note")
        ann = {
            "id": "", "kind": kind, "target_id": target_id,
            "display_name": display_name,
            "display_name_zh": spec.get("display_name_zh"),
            "aliases": [str(a) for a in (spec.get("aliases") or []) if str(a).strip()][:8],
            "scope": spec.get("scope") if isinstance(spec.get("scope"), (dict, str)) else {},
            "note": spec.get("note") or "",
            "source": source,
            "confirmed": bool(spec.get("confirmed", source == "user")),
            "evidence": list(spec.get("evidence") or []),
            "task_id": task_id,
            "status": "active",
            "valid_from_seq": int(raw.get("seq") or 1),
            "revoked_at_seq": None,
            "revoked_at": None,
            "created_at": now_iso(),
            "warnings": list(spec.get("warnings") or []),
            "alternatives": list(spec.get("alternatives") or []),
        }
        if not ann["evidence"] and source == "user":
            ann["evidence"] = [{"kind": "annotation", "ref": "manual", "label": "人工提出的显示偏好（不是数学证明）", "span": None, "entity_id": target_id}]
        if not skip_validation and source != "model":
            issues = []
            try:
                issues = self.labels.annotation_evidence_issues(ann, raw)
            except Exception:
                issues = []
            if issues:
                raise ApiError(422, "invalid_evidence", "批注证据引用无效：" + "；".join(issues[:3]), {"issues": issues})
        conflicts: List[Dict[str, Any]] = []
        try:
            conflicts = self.labels.check_conflicts(existing_all, target_id, display_name, raw, allow_same=True)
        except Exception:
            conflicts = []
        if conflicts and not allow_conflict:
            existing = [_safe_copy(c) for c in conflicts]
            raise ApiError(409, "candidate_conflict",
                           f"目标 {target_id} 已有不同的候选显示名；请先撤销旧批注或显式允许冲突。",
                           {"existing": existing, "target_id": target_id})
        ann["id"] = self.store.next_id("ann", "annotation") if False else None
        if ann["id"] is None:
            ann["id"] = self.store.next_id("ann", "annotation")
        if conflicts:
            ann["status"] = "conflict"
        self.store.save_annotation(ann)
        if add_activity:
            action = "记录模型候选" if source == "model" else "记录人工显示名候选"
            self.store.add_activity("annotation_created", f"{action}：{display_name}",
                                    f"目标 {target_id}（原名保留）；{'与已有候选冲突，传播已冻结' if conflicts else '沿同一字段范围传播'}。",
                                    raw.get("id"))
        return ann, conflicts

    def create_annotation(self, body: Dict[str, Any], snapshot_id: Optional[str] = None) -> Dict[str, Any]:
        raw, decorated, _, _ = self._snapshot_side(None)
        if raw is None:
            raise ApiError(409, "no_snapshot", "尚无已发布的快照")
        target_id = body.get("target_id")
        entity = next((e for e in raw.get("entities", []) if e["id"] == target_id), None)
        if entity is None:
            raise ApiError(404, "target_not_found", f"找不到目标实体：{target_id}")
        refs = body.get("evidence_refs") or []
        if not isinstance(refs, list):
            raise ApiError(422, "invalid_evidence", "evidence_refs 应为引用列表")
        evidence: List[Dict[str, Any]] = []
        op_map = {o["id"]: o for o in raw.get("operations", [])}
        claim_map = {c["id"]: c for c in raw.get("claims", [])}
        ent_map = {e["id"]: e for e in raw.get("entities", [])}
        files = {f["path"]: f for f in raw.get("files", [])}
        for ref in refs:
            sref = str(ref)
            if sref in op_map:
                o = op_map[sref]
                evidence.append({"kind": "operation", "ref": sref, "label": o.get("label") or sref,
                                 "span": o.get("span"), "entity_id": o.get("entity_id")})
            elif sref in claim_map:
                c = claim_map[sref]
                evidence.append({"kind": "claim", "ref": sref, "label": c.get("summary") or sref,
                                 "span": None, "entity_id": c.get("subject")})
            elif sref in ent_map:
                e = ent_map[sref]
                evidence.append({"kind": "entity", "ref": sref, "label": e.get("summary") or e.get("name") or sref,
                                 "span": e.get("span"), "entity_id": sref})
            elif sref in files:
                f = files[sref]
                evidence.append({"kind": "source", "ref": sref, "label": f"文件 {sref}",
                                 "span": None, "entity_id": None})
            elif ":" in sref and sref.rsplit(":", 1)[0] in files and sref.rsplit(":", 1)[1].split("-")[0].isdigit():
                path, lines = sref.rsplit(":", 1)
                line_no = int(lines.split("-")[0])
                evidence.append({"kind": "source", "ref": sref, "label": f"源码 {sref}",
                                 "span": {"start_line": line_no, "start_col": 1, "end_line": line_no, "end_col": 1,
                                          "start_offset": 0, "end_offset": 0}, "entity_id": None})
            else:
                raise ApiError(422, "invalid_evidence_ref", f"证据引用不存在或不可定位：{sref}")
        spec = {
            "target_id": target_id, "kind": "name", "display_name": body.get("display_name"),
            "display_name_zh": body.get("display_name_zh"),
            "aliases": body.get("aliases") or [], "scope": body.get("scope") or {},
            "note": body.get("note") or "", "source": "user", "confirmed": True,
            "evidence": evidence,
        }
        allow = bool(body.get("allow_conflict"))
        ann, conflicts = self._create_annotation_record(raw, spec, source="user", allow_conflict=allow)
        raw2, dec2, effective, allv = self._snapshot_side(raw["id"])
        conflict_views = [self._annotation_view(c, raw) for c in conflicts]
        warnings = []
        if conflicts:
            warnings.append("存在不同显示名候选：该目标传播已冻结；撤销冲突批注之一后自动恢复。")
        return {"annotation": self._annotation_view(ann, raw), "effective_labels": dec2.get("effective_labels", {}),
                "conflicts": conflict_views, "warnings": warnings}

    def revoke_annotation(self, annotation_id: str) -> Dict[str, Any]:
        raw, decorated_before, _, _ = self._snapshot_side(None)
        if raw is None:
            raise ApiError(409, "no_snapshot", "尚无已发布的快照")
        ann = self.store.get_annotation(annotation_id)
        if ann is None:
            raise ApiError(404, "annotation_not_found", f"找不到批注 {annotation_id}")
        affected_entities: List[str] = []
        affected_ops: List[str] = []
        try:
            prop = self.labels.propagate_annotation(ann, raw)
            affected_entities = list(prop.get("entity_ids") or [])
            affected_ops = list((prop.get("operations") or {}).keys())
        except Exception:
            pass
        seq = int(raw.get("seq") or 1)
        # If already revoked before/at this seq, still return current effective state.
        if ann.get("revoked_at_seq") is None:
            self.store.revoke_annotation(annotation_id, seq)
            self.store.add_activity("annotation_revoked", "撤销候选批注",
                                    f"{annotation_id}（{ann.get('display_name')}，目标 {ann.get('target_id')}）；沿依赖撤回传播并保留独立事实。", raw.get("id"))
        raw2, dec2, effective, _ = self._snapshot_side(raw["id"])
        conflicted = self._conflict_ids(dec2)
        for aid in conflicted:
            if aid != annotation_id:
                a2 = self.store.get_annotation(aid)
                if a2 and a2.get("target_id") in affected_entities and a2.get("target_id") not in affected_entities:
                    affected_entities.append(a2.get("target_id"))
        return {"revoked_id": annotation_id, "affected_entities": affected_entities or [ann.get("target_id")],
                "affected_operations": affected_ops, "effective_labels": dec2.get("effective_labels", {})}

    def confirm_annotation(self, annotation_id: str) -> Dict[str, Any]:
        ann = self.store.get_annotation(annotation_id)
        if ann is None:
            raise ApiError(404, "annotation_not_found", f"找不到批注 {annotation_id}")
        updated = self.store.confirm_annotation(annotation_id)
        raw, dec, _, _ = self._snapshot_side(None)
        self.store.add_activity("annotation_confirmed", "人工确认显示偏好",
                                f"{annotation_id} → {ann.get('display_name')}；确认的是显示名称，不是数学或业务事实。", raw.get("id") if raw else None)
        return {"annotation": self._annotation_view(updated or ann, raw), "effective_labels": (dec or {}).get("effective_labels", {})}

    # ---------------- model task execution ----------------
    def _budget(self, snapshot_id: str) -> Dict[str, Any]:
        settings = self._llm_settings()
        max_requests = settings["max_requests"]
        used = self.store.count_llm_invocations(snapshot_id)
        return {"max_requests": max_requests, "used": used, "remaining": max(0, max_requests - used)}

    def run_task(self, task_id: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        body = body or {}
        with self.run_lock:
            task = self.store.get_task(task_id)
            if task is None:
                raise ApiError(404, "task_not_found", f"找不到任务 {task_id}")
            if task.get("status") == "dismissed":
                raise ApiError(409, "task_dismissed", "任务已忽略，不能运行；可重新生成计划。", {"id": task_id})
            raw = self.store.get_snapshot_raw(task.get("snapshot_id"))
            if raw is None:
                raise ApiError(404, "snapshot_not_found", "任务所属快照不存在")
            done_status = ("answered", "abstained", "rejected", "conflict", "need_evidence")
            if task.get("status") in done_status and task.get("validation") and not body.get("force"):
                anns = []
                for aid in task.get("annotation_ids") or []:
                    ann = self.store.get_annotation(aid)
                    if ann:
                        anns.append(self._annotation_view(ann, raw))
                llm_meta = {"provider": (task.get("model") or "cache"), "model": task.get("model"),
                            "status": "cached", "requests": 0, "cache_hit": True,
                            "tokens_in": 0, "tokens_out": 0, "latency_ms": 0}
                return {"task": self._task_view(task), "task_id": task_id, "annotations": anns,
                        "annotation": anns[0] if anns else None, "validation": task.get("validation"),
                        "llm": llm_meta, "budget": self._budget(raw["id"])}
            budget = self._budget(raw["id"])
            if budget["remaining"] <= 0:
                raise ApiError(429, "budget_exhausted",
                               f"模型请求预算已用尽（{budget['used']}/{budget['max_requests']}）；静态能力不受影响，请提高预算或切回 disabled。",
                               {"budget": budget})
            provider_name, provider, model = self._provider_for_task(task)
            task_for_model = _safe_copy(task)
            task_for_model["task_id"] = task_id
            task_for_model["id"] = task_id
            # The model response echoes task_id; ScriptedProvider uses task["task_id"]/cache_key.
            started = time.time()
            raw_response: Any
            provider_meta: Dict[str, Any] = {}
            try:
                raw_response = provider.generate(task_for_model)
                provider_meta = dict(getattr(provider, "last_meta", {}) or {})
            except Exception as error:
                raw_response = {"error": {"code": "provider_exception", "message": f"{type(error).__name__}: {error}", "retryable": False}}
                provider_meta = {}
            latency_ms = int((time.time() - started) * 1000)
            if not isinstance(raw_response, dict):
                raw_response = {"error": {"code": "invalid_response", "message": "模型返回不是 JSON 对象", "retryable": False}}
            if raw_response.get("error"):
                err = raw_response.get("error")
                err_text = err.get("message") if isinstance(err, dict) else str(err)
                err_code = err.get("code") if isinstance(err, dict) else "provider_error"
                self.store.record_llm_invocation(
                    snapshot_id=raw["id"], task_id=task_id, provider=provider_name, model=model or "",
                    status="error", tokens_in=int(provider_meta.get("tokens_in") or 0),
                    tokens_out=int(provider_meta.get("tokens_out") or 0), latency_ms=latency_ms,
                    request_payload={"task_id": task_id, "task_kind": task.get("kind")},
                    response_payload={"error": err},
                )
                task["status"] = "failed"
                task["attempts"] = int(task.get("attempts") or 0) + 1
                task["model"] = model
                task["last_error"] = {"code": err_code, "message": err_text}
                task["validation"] = None
                task = self.store.save_task(task)
                self.store.add_activity("task_failed", "模型调用失败，静态版本继续可用",
                                        f"{task_id}：{err_text}", raw["id"])
                return {"task": self._task_view(task), "task_id": task_id, "annotations": [], "annotation": None,
                        "validation": None, "error": {"code": err_code, "message": err_text},
                        "llm": {"provider": provider_name, "model": model, "status": "error", "requests": 1,
                                "cache_hit": False, "tokens_in": int(provider_meta.get("tokens_in") or 0),
                                "tokens_out": int(provider_meta.get("tokens_out") or 0), "latency_ms": latency_ms},
                        "budget": self._budget(raw["id"])}
            # Validate the full response, never partial fragments.
            validation: Dict[str, Any]
            try:
                validation = self.enrichment.validate_response(task_for_model, raw_response)
            except Exception as error:
                validation = {"status": "rejected", "summary": f"响应校验异常：{type(error).__name__}: {error}",
                              "accepted_suggestions": [], "accepted_annotations": [], "rejected_items": [{"item_type": "response", "reason": str(error)}],
                              "assertions": [], "counterexamples": [], "warnings": [], "raw_disposition": raw_response.get("disposition")}
            validation = _safe_copy(validation) if isinstance(validation, dict) else {"status": "rejected", "summary": "校验结果格式错误"}
            task_status = str(validation.get("status") or "rejected")
            if task_status not in ("answered", "abstained", "rejected", "conflict", "need_evidence"):
                task_status = "rejected"
            # Persist model naming candidates as annotations (never overwrite the facts layer).
            ann_specs: List[Dict[str, Any]] = []
            seen_spec = set()
            for item in (validation.get("accepted_annotations") or []):
                if isinstance(item, dict) and item.get("display_name"):
                    key = (item.get("target_id") or task.get("target_id"), item.get("kind") or "name", item.get("display_name"))
                    if key not in seen_spec:
                        seen_spec.add(key)
                        ann_specs.append(item)
            for item in (validation.get("accepted_suggestions") or []):
                if not isinstance(item, dict):
                    continue
                if (item.get("kind") or "name") != "name":
                    continue
                spec = self._build_model_annotation_spec(task, item, validation)
                if not spec:
                    continue
                key = (spec.get("target_id"), "name", spec.get("display_name"))
                if key not in seen_spec:
                    seen_spec.add(key)
                    ann_specs.append(spec)
            created_anns: List[Dict[str, Any]] = []
            conflict_created = False
            for spec in ann_specs:
                # Validate target/evidence; rejected specs never become candidates.
                spec = dict(spec)
                spec.setdefault("target_id", task.get("target_id"))
                if not spec.get("display_name"):
                    continue
                try:
                    # Ensure evidence includes a model provenance item.
                    ev = list(spec.get("evidence") or [])
                    if not any(e.get("kind") == "model" for e in ev if isinstance(e, dict)):
                        ev.append({"kind": "model", "ref": task_id, "label": f"模型候选建议（{task.get('kind')} 任务，仅候选）",
                                   "span": None, "entity_id": None})
                    spec["evidence"] = ev
                    # Model provenance doesn't grant scope beyond task target.
                    ann, conflicts = self._create_annotation_record(
                        raw, spec, source="model", task_id=task_id, allow_conflict=True,
                        add_activity=False, skip_validation=False,
                    )
                    created_anns.append(ann)
                    if conflicts:
                        conflict_created = True
                except ApiError as error:
                    validation.setdefault("rejected_items", []).append({
                        "item_type": "annotation", "reason": error.message,
                        "detail": f"候选 {spec.get('display_name')} 未写入：{error.code}",
                    })
                    validation["warnings"] = list(validation.get("warnings") or []) + [error.message]
                    continue
            if created_anns and conflict_created and task_status == "answered":
                task_status = "conflict"
            # Record complete invocation (failed/rejected responses count against the budget).
            tokens_in = int(provider_meta.get("tokens_in") or provider_meta.get("prompt_tokens") or 0)
            tokens_out = int(provider_meta.get("tokens_out") or provider_meta.get("completion_tokens") or 0)
            self.store.record_llm_invocation(
                snapshot_id=raw["id"], task_id=task_id, provider=provider_name, model=model or "",
                status="ok" if task_status in ("answered", "abstained", "conflict", "need_evidence") else task_status,
                tokens_in=tokens_in, tokens_out=tokens_out, latency_ms=latency_ms,
                request_payload={"task_id": task_id, "task_kind": task.get("kind"),
                                 "target_id": task.get("target_id"), "template_version": task.get("template_version")},
                response_payload={"status": task_status, "summary": validation.get("summary")},
            )
            ann_views = [self._annotation_view(a, raw) for a in created_anns]
            task["status"] = task_status
            task["disposition"] = validation.get("raw_disposition") or raw_response.get("disposition")
            task["validation"] = validation
            task["result"] = raw_response
            task["annotation_ids"] = [a["id"] for a in created_anns]
            task["annotation"] = ann_views[0] if ann_views else None
            task["attempts"] = int(task.get("attempts") or 0) + 1
            task["model"] = model
            task["cache_hit"] = False
            task["last_error"] = None
            task = self.store.save_task(task)
            if created_anns:
                for a in ann_views:
                    self.store.add_activity("annotation_created", f"记录模型候选：{a.get('display_name')}",
                                            f"目标 {task.get('target_id')}（原名保留）；仅候选，撤销不影响数学事实。", raw["id"])
            act_kind = {"answered": "task_answered", "abstained": "task_abstained", "rejected": "task_rejected",
                        "conflict": "task_conflict", "need_evidence": "task_need_evidence"}.get(task_status, "task_updated")
            act_title = {"answered": "模型生成候选", "abstained": "模型弃答", "rejected": "模型响应被拒绝",
                         "conflict": "模型候选存在冲突", "need_evidence": "模型请求补证"}.get(task_status, "任务已更新")
            self.store.add_activity(act_kind, act_title + f" · {task.get('kind')}",
                                    str(validation.get("summary") or "")[:300], raw["id"])
            llm_meta = {
                "provider": provider_name, "model": model,
                "status": "ok" if task_status in ("answered", "abstained", "conflict", "need_evidence") else task_status,
                "requests": 1, "cache_hit": False, "tokens_in": tokens_in, "tokens_out": tokens_out,
                "latency_ms": latency_ms,
            }
            return {"task": self._task_view(task), "task_id": task_id, "annotations": ann_views,
                    "annotation": ann_views[0] if ann_views else None, "validation": validation,
                    "llm": llm_meta, "budget": self._budget(raw["id"])}

    def plan_tasks(self, mode: str = "health", snapshot_id: Optional[str] = None) -> Dict[str, Any]:
        sid = snapshot_id or self.store.current_snapshot_id()
        raw = self.store.get_snapshot_raw(sid) if sid else None
        if raw is None:
            raise ApiError(409, "no_snapshot", "尚无已发布的快照")
        tasks, created = self.ensure_tasks_for_snapshot(raw, mode if mode in ("health", "all") else "health")
        return {"tasks": [_safe_copy(t) for t in tasks], "created": created, "snapshot_id": sid}

    def run_tasks(self, max_runs: int = 3) -> Dict[str, Any]:
        max_runs = _as_int(max_runs, 3, 1, 10)
        sid = self.store.current_snapshot_id()
        if not sid:
            raise ApiError(409, "no_snapshot", "尚无已发布的快照")
        raw = self.store.get_snapshot_raw(sid)
        tasks = self.store.list_tasks(sid)
        pending = [t for t in tasks if t.get("status") in ("pending", "failed", "need_evidence")]
        pending.sort(key=lambda t: (-int(t.get("priority") or 0), t.get("id") or ""))
        results: List[Dict[str, Any]] = []
        skipped: List[str] = []
        for task in pending[:max_runs]:
            try:
                res = self.run_task(task["id"])
                results.append({**res, "task_id": res.get("task_id") or task["id"]})
            except ApiError as error:
                if error.code in ("budget_exhausted", "llm_disabled"):
                    skipped.extend(t["id"] for t in pending[len(results):])
                    break
                results.append({"task": self._task_view(task), "task_id": task["id"], "error": {"code": error.code, "message": error.message}})
        for t in pending[max_runs:]:
            if t["id"] not in skipped:
                skipped.append(t["id"])
        return {"tasks": [_safe_copy(t) for t in self.store.list_tasks(sid)],
                "results": results, "budget": self._budget(sid), "skipped": skipped}

    def dismiss_task(self, task_id: str) -> Dict[str, Any]:
        task = self.store.get_task(task_id)
        if task is None:
            raise ApiError(404, "task_not_found", f"找不到任务 {task_id}")
        task["status"] = "dismissed"
        task = self.store.save_task(task)
        self.store.add_activity("task_dismissed", "忽略补义任务", f"{task_id} · {task.get('title')}", task.get("snapshot_id"))
        return {"task": self._task_view(task)}

    # ---------------- observations ----------------
    def list_observations(self, snapshot_id: Optional[str] = None) -> Dict[str, Any]:
        current = self.store.current_snapshot_id()
        sid = snapshot_id or current
        raw = self.store.get_snapshot_raw(sid) if sid else None
        obs = self.store.list_observations()
        if raw is not None:
            build_ids = {b["id"] for b in raw.get("builds", [])}
            entry_names = {f["name"] for b in raw.get("builds", []) for f in b.get("functions", [])}
            obs = [o for o in obs if (o.get("build_id") in build_ids or not o.get("build_id")) and
                   (not o.get("entry") or o.get("entry") in entry_names)]
        obs.sort(key=lambda o: (str(o.get("created_at") or ""), str(o.get("id") or "")))
        return {"observations": _safe_copy(obs)}

    def add_observation(self, body: Dict[str, Any]) -> Dict[str, Any]:
        raw = self.store.get_snapshot_raw()
        if raw is None:
            raise ApiError(409, "no_snapshot", "尚无已发布的快照")
        build_id = str(body.get("build_id") or "arm64-o2")
        entry = str(body.get("entry") or "")
        build = next((b for b in raw.get("builds", []) if b["id"] == build_id), None)
        if build is None:
            raise ApiError(422, "unknown_build", f"构建 {build_id} 不存在于当前快照")
        if not entry and build.get("functions"):
            entry = build["functions"][0]["name"]
        if entry not in {f["name"] for f in build.get("functions", [])}:
            raise ApiError(422, "unknown_entry", f"入口 {entry} 不存在于构建 {build_id}")
        run_id = str(body.get("run_id") or f"run_{uuid.uuid4().hex[:8]}")
        events = body.get("events") if isinstance(body.get("events"), list) else []
        inputs = body.get("inputs") if isinstance(body.get("inputs"), (dict, str)) else {}
        obs = {
            "id": self.store.next_id("obs", "observation"), "run_id": run_id,
            "snapshot_id": raw["id"], "build_id": build_id, "entry": entry,
            "target_name": body.get("target_name"), "inputs": inputs, "events": events,
            "note": str(body.get("note") or "人工登记的单次运行记录；只说明该次运行，不缩小静态可能集合。"),
            "is_demo": False, "created_at": now_iso(), "observed_at": now_iso(),
        }
        self.store.save_observation(obs)
        self.store.add_activity("observation_added", "登记单次运行记录",
                                f"{build_id} · {entry} · run {run_id}；静态候选集合保持不变。", raw["id"])
        return {"observation": _safe_copy(obs)}

    def delete_observation(self, obs_id: str) -> Dict[str, Any]:
        ok = self.store.delete_observation(obs_id)
        if not ok:
            raise ApiError(404, "observation_not_found", f"找不到观察记录 {obs_id}")
        self.store.add_activity("observation_deleted", "删除运行记录", f"{obs_id}；静态分析不受影响", None)
        return {"deleted": obs_id}

    # ---------------- search / graph / bootstrap ----------------
    def proof(self, *, subject_id: Optional[str] = None, assertion_id: Optional[str] = None,
              group_id: Optional[str] = None, snapshot_id: Optional[str] = None) -> Dict[str, Any]:
        """Read-only proof dependency view for the current published materials."""
        raw, decorated, _, _ = self._snapshot_side(snapshot_id)
        if raw is None:
            raise ApiError(404, "snapshot_not_found", "找不到可查询的快照")
        from .proof_finalize import proof_view
        view = proof_view(decorated, subject_id=subject_id, assertion_id=assertion_id, group_id=group_id)
        if view is None:
            return {"status": "not_recorded", "snapshot": decorated.get("id"),
                    "message": "该快照没有已结算的证明依赖图（可能为历史格式或未迁移范围）",
                    "proof": None}
        return {"status": "ok", "snapshot": decorated.get("id"), "proof": view}

    def search(self, q: str, *, snapshot_id: Optional[str] = None, limit: int = 20,
               filters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        raw, decorated, _, _ = self._snapshot_side(snapshot_id)
        if raw is None:
            raise ApiError(404, "snapshot_not_found", "找不到可查询的快照")
        if not q or not str(q).strip():
            return {"query": q or "", "parsed": {"intent": "empty", "terms": [], "filters": filters or {}, "explanation": "请输入问题或精确词项。"},
                    "groups": [], "results": [], "total": 0,
                    "coverage": {"scope": "当前快照", "note": "空查询未检索任何索引。", "truncated": False},
                    "suggestions": []}
        try:
            result = self.search_engine.search_snapshot(decorated, q, limit=max(1, min(100, int(limit))), filters=filters)
        except Exception as error:
            traceback.print_exc()
            raise ApiError(500, "search_failed", f"检索失败：{type(error).__name__}: {error}")
        result = _safe_copy(result) if isinstance(result, dict) else {"results": []}
        result.setdefault("query", q)
        result.setdefault("filters", filters or {})
        return result

    def graph(self, *, focus: Optional[str] = None, snapshot_id: Optional[str] = None,
              depth: int = 2, entry: Optional[str] = None,
              relations: Optional[List[str]] = None, build: Optional[str] = None) -> Dict[str, Any]:
        raw, decorated, _, _ = self._snapshot_side(snapshot_id)
        if raw is None:
            raise ApiError(404, "snapshot_not_found", "找不到可查询的快照")
        if build and not focus:
            ent = next((e for e in raw.get("entities", []) if e.get("kind") == "function" and e.get("build_id") == build), None)
            if ent:
                focus = ent["id"]
        try:
            return graphview.build_graph(decorated, focus=focus, depth=depth, entry=entry,
                                         relation_types=relations)
        except Exception as error:
            traceback.print_exc()
            raise ApiError(500, "graph_failed", f"关系图生成失败：{type(error).__name__}: {error}")

    def ownership_view(self, member_id: Optional[str] = None, *, view_id: Optional[str] = None,
                       from_id: Optional[str] = None,
                       excluded_edge_ids: Optional[List[str]] = None,
                       snapshot_id: Optional[str] = None) -> Dict[str, Any]:
        raw = self.store.get_snapshot_raw(snapshot_id)
        if raw is None:
            raise ApiError(404, "snapshot_not_found", "找不到可查询的快照")
        from . import ownership
        info = ownership.ownership_info(raw)
        base = {"snapshot_id": raw.get("id"), "source_hash": raw.get("source_hash"),
                "snapshot_seq": raw.get("seq"), "snapshot_label": raw.get("label")}
        if info.get("status") != "recorded":
            return {**base, "status": "not_recorded", "schema": ownership.SCHEMA,
                    "views": [], "members": [], "direct_uppers": [], "paths": [],
                    "summary": {}, "note": info.get("note")}
        if not member_id:
            ents = {e.get("id"): e for e in raw.get("entities") or [] if isinstance(e, dict)}
            seen: Dict[str, Dict[str, Any]] = {}
            for r in ownership._effective_edges(raw, view_id):
                tgt = r.get("target")
                ent = ents.get(tgt) or {}
                if ent.get("kind") != "function":
                    continue
                item = seen.setdefault(tgt, {"id": tgt, "name": ent.get("name") or tgt,
                                             "path": ent.get("path"), "kind": ent.get("kind"),
                                             "views": [], "direct_upper_count": 0})
                q = r.get("qualifiers") if isinstance(r.get("qualifiers"), dict) else {}
                v = str(q.get("view_id") or (r.get("scope") or {}).get("view_id") or "")
                if v and v not in item["views"]:
                    item["views"].append(v)
            for mid, item in seen.items():
                item["direct_upper_count"] = len(ownership.direct_uppers(raw, mid, view_id=view_id))
                item["views"].sort()
            members = sorted(seen.values(), key=lambda x: (str(x.get("name")), x["id"]))
            return {**base, "status": "recorded", "schema": ownership.SCHEMA,
                    "views": info.get("views") or [], "members": members,
                    "note": "选择成员可查看其全部功能路径；直接上层按实体去重，路径按视图和关系编号区分。"}
        cv = ownership.context_view(raw, member_id, view_id=view_id, from_id=from_id,
                                    excluded_edge_ids=excluded_edge_ids)
        cv.update(base)
        return cv

    def acceptance_view(self, snapshot_id: Optional[str] = None, *,
                        side: Optional[Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]],
                                             List[Dict[str, Any]]]] = None) -> Dict[str, Any]:
        if side is None:
            raw, decorated, effective, _ = self._snapshot_side(snapshot_id)
        else:
            raw, decorated, effective = side
        if raw is None:
            return {"items": [], "passed": 0, "partial": 0, "failed": 0, "total": 0,
                    "generated_at": now_iso()}
        try:
            return self.acceptance.compute_acceptance(self, raw, decorated, effective)
        except Exception as error:
            traceback.print_exc()
            return {"items": [], "passed": 0, "partial": 0, "failed": 0, "total": 0,
                    "generated_at": now_iso(),
                    "error": f"验收检查执行失败：{type(error).__name__}: {error}"}

    def bootstrap(self, snapshot_id: Optional[str] = None) -> Dict[str, Any]:
        current = self.store.current_snapshot_id()
        summaries = self.store.list_snapshot_summaries()
        raw, decorated, effective, all_views = self._snapshot_side(snapshot_id)
        tasks = self.store.list_tasks(raw["id"]) if raw else []
        llm = self.llm_info(raw)
        obs = self.list_observations(raw["id"] if raw else None).get("observations", [])
        activity = self.store.list_activity(40)
        acc = self.acceptance_view(raw["id"], side=(raw, decorated, effective)) if raw else None
        # Enrich task views with annotation references for the frontend.
        tasks_out = []
        for t in tasks:
            tv = _safe_copy(t)
            tv.setdefault("why_model", tv.get("reason"))
            tv.setdefault("why", tv.get("why_model"))
            tv.setdefault("annotation_ids", [])
            anns = []
            for aid in tv.get("annotation_ids") or []:
                a = self.store.get_annotation(aid)
                if a:
                    anns.append(self._annotation_view(a, raw))
            tv["annotation"] = anns[0] if anns else None
            tasks_out.append(tv)
        # The legacy workbench bootstrap only needs the analysis graph and
        # owner/path views; heavy preprocessing/query/evidence blocks stay in
        # the published snapshot and are served on demand by /api/query or
        # snapshot detail endpoints.  This keeps large-project UI reloads fast.
        ui_snapshot = _safe_copy(decorated)
        for _heavy in ("preprocess", "storage_evidence", "inventory"):
            ui_snapshot.pop(_heavy, None)
        return {
            "app": {"name": APP_NAME, "version": __version__,
                    "tagline": "跨语言静态语义分析 · 关系图 · 证据化阅读 · 有界语义传播"},
            "snapshots": summaries, "current_snapshot_id": current, "snapshot": ui_snapshot,
            "annotations": effective if raw else [], "all_annotations": all_views if raw else [],
            "tasks": tasks_out, "llm": llm, "observations": obs, "activity": activity,
            "acceptance": acc,
        }


# ---------------------------------------------------------------------------
# HTTP plumbing
# ---------------------------------------------------------------------------

MIME_OVERRIDES = {
    ".js": "application/javascript; charset=utf-8", ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8", ".svg": "image/svg+xml",
    ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".ico": "image/x-icon", ".map": "application/json",
}


class CodeAtlasHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: Tuple[str, int], app: AppState):
        self.app = app
        super().__init__(addr, Handler)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"CodeAtlas/{__version__}"

    @property
    def app(self) -> AppState:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        if os.environ.get("CODEATLAS_ACCESS_LOG", "0") == "1":
            sys.stderr.write("[%s] %s - %s\n" % (self.log_date_time_string(), self.address_string(), fmt % args))

    # -------- responses --------
    def _send(self, status: int, body: bytes, content_type: str, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, status: int, payload: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra_headers)

    def _error(self, error: ApiError) -> None:
        self._json(error.status, {"error": {"code": error.code, "message": error.message,
                                            "details": error.details or {}}})

    def _read_json(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ApiError(400, "invalid_content_length", "Content-Length 非法")
        if length > 2 * 1024 * 1024:
            raise ApiError(413, "payload_too_large", "请求体超过 2MB 限制")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "invalid_json", "请求体不是有效的 JSON")
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_body", "请求体应为 JSON 对象")
        return data

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        try:
            if path.startswith("/api/"):
                if method == "GET":
                    self._handle_get_api(path, parse_qs(parsed.query, keep_blank_values=True))
                elif method == "POST":
                    self._handle_post_api(path, self._read_json())
                elif method == "DELETE":
                    self._handle_delete_api(path)
                else:
                    raise ApiError(405, "method_not_allowed", "不支持的请求方法")
            elif method == "GET":
                self._serve_static(path)
            else:
                raise ApiError(405, "method_not_allowed", "静态资源仅支持 GET")
        except ApiError as error:
            self._error(error)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as error:  # keep server alive, report safely
            traceback.print_exc()
            self._json(500, {"error": {"code": "internal_error",
                                       "message": f"服务端内部错误：{type(error).__name__}: {error}",
                                       "details": {}}})

    # -------- GET --------
    def _handle_get_api(self, path: str, params: Dict[str, List[str]]) -> None:
        app = self.app
        query = {key: values[-1] for key, values in params.items()}
        sid = query.get("snapshot_id") or None
        if path == "/api/health":
            self._json(200, {"status": "ok", "name": APP_NAME, "version": __version__,
                             "analysis_version": ANALYSIS_VERSION, "rules_version": RULES_VERSION})
        elif path == "/api/bootstrap":
            self._json(200, app.bootstrap(sid))
        elif path == "/api/snapshots":
            self._json(200, {"snapshots": app.store.list_snapshot_summaries(),
                             "current_snapshot_id": app.store.current_snapshot_id()})
        elif path == "/api/search":
            filters: Dict[str, Any] = {}
            mapping = {"entry": "entry", "build": "build_id", "build_id": "build_id",
                       "architecture": "architecture", "optimization": "optimization",
                       "kind": "kind", "strength": "strength", "language": "language",
                       "path": "path"}
            for qk, fk in mapping.items():
                if query.get(qk):
                    filters[fk] = query[qk]
            # Repeated condition parameters form a conjunction, just as in search_snapshot.
            conditions = [value for value in params.get("condition", []) if value.strip()]
            if conditions:
                filters["condition"] = conditions if len(conditions) > 1 else conditions[0]
            limit = _as_int(query.get("limit"), 20, 1, 100)
            result = app.search(query.get("q") or "", snapshot_id=sid, limit=limit, filters=filters or None)
            self._json(200, result)
        elif path == "/api/proof":
            result = app.proof(subject_id=query.get("subject_id") or None,
                               assertion_id=query.get("assertion_id") or None,
                               group_id=query.get("group_id") or None,
                               snapshot_id=sid)
            self._json(200, result)
        elif path == "/api/graph":
            relations = None
            if query.get("relations"):
                relations = [x.strip() for x in query["relations"].split(",") if x.strip()]
            result = app.graph(focus=query.get("focus") or None, snapshot_id=sid,
                               depth=_as_int(query.get("depth"), 2, 0, 6),
                               entry=query.get("entry") or None, relations=relations,
                               build=query.get("build") or None)
            self._json(200, result)
        elif path == "/api/tasks":
            tasks = app.store.list_tasks(sid or app.store.current_snapshot_id())
            out = []
            for t in tasks:
                tv = _safe_copy(t)
                tv.setdefault("why_model", tv.get("reason"))
                tv.setdefault("why", tv.get("why_model"))
                out.append(tv)
            self._json(200, {"tasks": out})
        elif path == "/api/settings/llm":
            self._json(200, app.llm_info(app.store.get_snapshot_raw(sid)))
        elif path == "/api/observations":
            self._json(200, app.list_observations(sid))
        elif path == "/api/ownership":
            excluded = [x.strip() for x in (query.get("excluded_edge_ids") or "").split(",") if x.strip()]
            result = app.ownership_view(query.get("member_id") or None,
                                        view_id=query.get("view_id") or None,
                                        from_id=query.get("from_id") or None,
                                        excluded_edge_ids=excluded or None,
                                        snapshot_id=sid)
            self._json(200, result)
        elif path == "/api/acceptance":
            self._json(200, app.acceptance_view(sid))
        elif path == "/api/activity":
            self._json(200, {"activity": app.store.list_activity(_as_int(query.get("limit"), 30, 1, 200))})
        elif path == "/api/index/status":
            from . import index_browse
            self._json(200, index_browse.browse_status(app.store, sid))
        elif path == "/api/index/files":
            from . import index_browse
            self._json(200, index_browse.browse_files(
                app.store,
                sid,
                q=query.get("q") or "",
                limit=_as_int(query.get("limit"), 200, 1, 500),
                offset=_as_int(query.get("offset"), 0, 0, 10000000),
            ))
        elif path == "/api/index/entities":
            from . import index_browse
            self._json(200, index_browse.browse_entities(
                app.store,
                sid,
                path=query.get("path") or None,
                kind=query.get("kind") or None,
                limit=_as_int(query.get("limit"), 120, 1, 300),
                offset=_as_int(query.get("offset"), 0, 0, 10000000),
            ))
        elif path == "/api/index/source":
            from . import index_browse
            file_path = query.get("path") or ""
            src = index_browse.browse_source(app.store, file_path, sid)
            if src is None:
                raise ApiError(404, "source_not_found", f"在索引中找不到源码文件：{file_path}")
            self._json(200, src)
        else:
            raise ApiError(404, "not_found", f"未知 API：GET {path}")

    # -------- POST --------
    def _handle_post_api(self, path: str, body: Dict[str, Any]) -> None:
        app = self.app
        if path == "/api/rebuild":
            mode = body.get("mode", "incremental")
            if mode not in ("incremental", "full", "stream"):
                raise ApiError(422, "invalid_mode", "mode 只能是 incremental、full 或 stream")
            label = body.get("label")
            clean_label = label.strip() if isinstance(label, str) and label.strip() else None
            if mode == "stream":
                try:
                    res = app.store.publish_workspace(label=clean_label or "流式语法快照", config_path=app.config_path)
                except Exception as error:
                    raise ApiError(422, "stream_rebuild_failed", f"流式构建失败：{error}")
                self._json(200, {
                    "snapshot_id": res["snapshot_id"],
                    "current_snapshot_id": app.store.current_snapshot_id(),
                    "stats": res.get("stats", {}),
                    "rebuild": res.get("rebuild", {}),
                })
                return
            result = app.rebuild_snapshot(mode, clean_label)
            self._json(200, result)
        elif path == "/api/annotations":
            self._json(200, app.create_annotation(body))
        elif path == "/api/tasks/plan":
            mode = body.get("mode", "health")
            if mode not in ("health", "all"):
                raise ApiError(422, "invalid_mode", "mode 只能是 health 或 all")
            self._json(200, app.plan_tasks(mode, body.get("snapshot_id")))
        elif path == "/api/tasks/run":
            self._json(200, app.run_tasks(_as_int(body.get("max"), 3, 1, 10)))
        elif path == "/api/settings/llm":
            self._json(200, app.update_llm_settings(body))
        elif path == "/api/observations":
            self._json(200, app.add_observation(body))
        elif path == "/api/query":
            # Structured read-only query: never rebuilds, preprocesses or calls a model.
            req = body.get("request") if isinstance(body, dict) and isinstance(body.get("request"), dict) else body
            envelope = body.get("envelope") if isinstance(body, dict) and isinstance(body.get("envelope"), dict) else None
            sid = req.get("snapshot") if isinstance(req, dict) else None
            # Exact snapshot binding: never fall back to the current snapshot.
            if not isinstance(sid, str) or app.store.get_snapshot_row(sid) is None:
                self._json(200, {"snapshot": sid, "status": "error", "error": "unresolved_id",
                                 "message": "找不到指定快照；未回退到当前版本", "executed": False,
                                 "rows": [], "candidates": [], "gaps": ["snapshot_not_found"],
                                 "applied": {}, "unapplied": {},
                                 "coverage": {"indexed": False, "closed": False},
                                 "page": {"complete": False, "cursor": None}})
                return
            self._json(200, app.store.query_request(req, envelope))
        else:
            parts = [p for p in path.split("/") if p]
            # /api/annotations/{id}/revoke|confirm
            if len(parts) == 4 and parts[1] == "annotations" and parts[3] in ("revoke", "confirm"):
                aid = parts[2]
                if parts[3] == "revoke":
                    self._json(200, app.revoke_annotation(aid))
                else:
                    self._json(200, app.confirm_annotation(aid))
                return
            # /api/tasks/{id}/run|dismiss
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] in ("run", "dismiss"):
                tid = parts[2]
                if parts[3] == "run":
                    self._json(200, app.run_task(tid, body))
                else:
                    self._json(200, app.dismiss_task(tid))
                return
            # /api/snapshots/{id}/activate
            if len(parts) == 4 and parts[1] == "snapshots" and parts[3] == "activate":
                self._json(200, app.activate_snapshot(parts[2]))
                return
            raise ApiError(404, "not_found", f"未知 API：POST {path}")

    # -------- DELETE --------
    def _handle_delete_api(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[:2] == ["api", "observations"]:
            self._json(200, self.app.delete_observation(parts[2]))
            return
        raise ApiError(404, "not_found", f"未知 API：DELETE {path}")

    # -------- static --------
    def _serve_static(self, path: str) -> None:
        dist = self.app.dist_dir
        index = dist / "index.html"
        if not index.exists():
            html = ("<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>CodeAtlas</title>"
                    "<body style='font-family:system-ui;padding:48px;max-width:720px;margin:auto'>"
                    "<h1>CodeAtlas</h1><p>API 服务已启动，但前端构建产物尚未生成。请在 <code>web/</code> 中执行 "
                    "<code>pnpm build</code>，然后刷新此页。</p><p>API 健康检查：<a href='/api/health'>/api/health</a></p></body></html>")
            self._send(503, html.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path in ("/", "", "/index.html"):
            target = index
        else:
            rel = path.lstrip("/")
            candidate = (dist / rel).resolve()
            try:
                candidate.relative_to(dist.resolve())
            except ValueError:
                raise ApiError(403, "forbidden", "非法静态资源路径")
            if candidate.is_file():
                target = candidate
            elif "." not in Path(rel).name:
                target = index  # SPA history fallback
            else:
                raise ApiError(404, "not_found", "资源不存在")
        try:
            data = target.read_bytes()
        except OSError:
            raise ApiError(404, "not_found", "资源不存在")
        ctype = MIME_OVERRIDES.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        cache = "no-cache" if target == index else "public, max-age=31536000, immutable"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass


def make_server(app: AppState, host: str = "127.0.0.1", port: int = 8765) -> CodeAtlasHTTPServer:
    return CodeAtlasHTTPServer((host, int(port)), app)
