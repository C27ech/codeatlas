"""Unit tests for CodeAtlas AI guide, dynamic compare signposts, and unified AI tool shell."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from codeatlas.ai_tool import (
    AI_GUIDE_TEXT,
    CodeAtlasAITool,
    build_unified_tool_spec,
    format_indexed_text,
)
from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store

ROOT = Path(__file__).resolve().parents[1]


class AiToolAndGuideTests(unittest.TestCase):
    def test_guide_is_compact_and_cli_never_imports_server(self):
        # Ensure guide remains concise (< 480 chars / ~220 tokens) so embedding it is cheap.
        self.assertLess(len(AI_GUIDE_TEXT), 480)
        self.assertIn("locate", AI_GUIDE_TEXT)
        self.assertIn("trace", AI_GUIDE_TEXT)
        self.assertIn("compare", AI_GUIDE_TEXT)

        spec = build_unified_tool_spec()
        self.assertEqual(spec["function"]["name"], "codeatlas")
        self.assertIn("commands", spec["function"]["parameters"]["properties"])

        code = (
            "import json, sys\n"
            "from codeatlas.cli import main\n"
            "assert main(['guide']) == 0\n"
            "assert main(['--ai-help']) == 0\n"
            "assert main(['guide', '--json']) == 0\n"
            "assert 'codeatlas.server' not in sys.modules\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_ai_tool_context_parallel_signpost_read_dedup_and_grep_nudge(self):
        with tempfile.TemporaryDirectory(prefix="ca-aitool-") as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "Pawn.cs").write_text(
                "namespace Game {\n"
                "  public class Pawn {\n"
                "    public int hp;\n"
                "    public void ApplyHit(int dmg) {\n"
                "      if (dmg > 0) {\n"
                "        this.hp = this.hp - dmg;\n"
                "      }\n"
                "    }\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            (ws / "Enemy.cs").write_text(
                "namespace Game {\n"
                "  public class Enemy {\n"
                "    public int hp;\n"
                "    public void ApplyHit(int dmg) {\n"
                "      if (dmg > 1) {\n"
                "        this.hp = this.hp - dmg * 2;\n"
                "      }\n"
                "    }\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            db = Path(tmp) / "idx.sqlite3"
            Store(db, ws).publish_workspace(label="aitool-test")

            tool = CodeAtlasAITool(ws, db_path=db, max_read_lines=20, default_context=2)

            # 1. `locate ApplyHit` detects 2 parallel same-name methods and emits dynamic compare signpost.
            loc_out = tool.execute_one("locate ApplyHit")
            self.assertIn("ApplyHit", loc_out)
            self.assertIn("[提示]", loc_out)
            self.assertIn("compare", loc_out)

            # 2. `trace hp kind=write context=2` includes surrounding `if (dmg > ...)` guard context lines.
            tr_out = tool.execute_one("trace hp kind=write context=2")
            self.assertIn("if (dmg >", tr_out)
            self.assertIn("> L6:", tr_out)

            # 3. `inspect Pawn.cs:1-8` rejects line-range hijacking and redirects cleanly to `read`.
            bad_insp = tool.execute_one("inspect Pawn.cs:1-8")
            self.assertIn("不支持行范围", bad_insp)
            self.assertIn("read Pawn.cs 1 8", bad_insp)

            # 4. `read` deduplicates identical slice on repeat calls unless `force=1` is passed.
            r1 = tool.execute_one("read Pawn.cs 1 10")
            self.assertIn("public class Pawn", r1)
            r2 = tool.execute_one("read Pawn.cs 1 10")
            self.assertIn("[已读复用]", r2)
            r3 = tool.execute_one("read Pawn.cs 1 10 force=1")
            self.assertIn("public class Pawn", r3)

            # 5. `grep hp` emits structure-first nudge when hitting an indexed symbol >= 4 times.
            g_out = tool.execute_one("grep hp")
            self.assertIn("[提示] 'hp' 是已索引符号", g_out)

            # 6. `compare` blocks misleading 0-diff self-comparison when both inputs resolve to the same entity.
            self_cmp = tool.execute_one("compare Pawn.ApplyHit with Game.Pawn.ApplyHit")
            self.assertIn("[compare 无效自比拦截]", self_cmp)
            self.assertIn("左右两侧目标最终解析到了同一个实体", self_cmp)

            # 7. `_source_cache` respects `max_source_cache_bytes` budget and never grows unbounded.
            tiny_tool = CodeAtlasAITool(ws, db_path=db, max_source_cache_bytes=120)
            items = list(tiny_tool._iter_indexed_sources(""))
            self.assertEqual(len(items), 2)
            self.assertLessEqual(tiny_tool._source_cache_bytes, 120)
            self.assertFalse(tiny_tool._source_cache_complete)

    def test_compare_never_folds_distinct_target_edges_or_guard_order(self):
        with tempfile.TemporaryDirectory(prefix="ca-cmp-hit-") as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "a.js").write_text(
                "function Hit(v) { return v + 1; }\nexport function Run(x) { return Hit(x); }\n",
                encoding="utf-8",
            )
            (ws / "b.js").write_text(
                "function Hit(v) { return v - 1; }\nexport function Run(x) { return Hit(x); }\n",
                encoding="utf-8",
            )
            db = Path(tmp) / "idx.sqlite3"
            Store(db, ws).publish_workspace()
            tool = CodeAtlasAITool(ws, db_path=db)

            fn_cmp = tool.execute_one("compare a.js::Run with b.js::Run")
            self.assertIn("[共享差异]", fn_cmp)
            self.assertIn("fn:a.js:Hit", fn_cmp)
            self.assertIn("fn:b.js:Hit", fn_cmp)
            self.assertIn("candidate", fn_cmp)

            file_cmp = tool.execute_one("compare a.js with b.js")
            self.assertIn("共享差异", file_cmp)
            self.assertIn("fn:a.js:Hit", file_cmp)
            self.assertIn("fn:b.js:Hit", file_cmp)

        # Synthetic guard-order-only difference check.
        synth = {
            "snapshot": "s1",
            "rows": [
                {
                    "mode": "function_pair",
                    "left": {"id": "fn:a:f", "name": "f", "path": "a.py", "line": 1},
                    "right": {"id": "fn:b:f", "name": "f", "path": "b.py", "line": 1},
                    "counts": {"left": 1, "right": 1, "shared": 1, "left_only": 0, "right_only": 0},
                    "shared_order_changed": False,
                    "shared": [
                        {
                            "kind": "write",
                            "shape": "write:=(.($0,@0),num#0)",
                            "left_position": 1,
                            "right_position": 1,
                            "left": {"id": "op:a:1", "line": 4},
                            "right": {"id": "op:b:1", "line": 4},
                            "slot_differences": [],
                            "left_only_guards": [],
                            "right_only_guards": [],
                            "guard_order_changed": True,
                            "left_only_edges": [],
                            "right_only_edges": [],
                        }
                    ],
                    "left_only": [],
                    "right_only": [],
                }
            ],
        }
        rendered = format_indexed_text("compare", "a vs b", synth)
        self.assertIn("[共享差异]", rendered)
        self.assertIn("守卫顺序不同", rendered)

    def test_trace_incoming_vs_outgoing_and_no_self_compare_signpost(self):
        with tempfile.TemporaryDirectory(prefix="ca-health-tr-") as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            src = (ROOT / "examples" / "health" / "state.py").read_text(encoding="utf-8")
            (ws / "state.py").write_text(src, encoding="utf-8")
            db = Path(tmp) / "idx.sqlite3"
            store = Store(db, ws)
            store.save_snapshot(build_snapshot(ws, snapshot_id="s_health", seq=1))
            tool = CodeAtlasAITool(ws, db_path=db, snapshot_id="s_health")

            out = tool.execute_one("trace clamp_sub kind=call")
            self.assertIn("[指出·内部]", out)
            self.assertIn("[指入·外部]", out)
            self.assertIn("[提示]", out)
            self.assertNotIn("compare fn:state.py:clamp_sub", out)
            self.assertIn("fn:state.py:update_health", out)

    def test_three_language_early_return_evidence_and_condition_states(self):
        with tempfile.TemporaryDirectory(prefix="ca-ev-3lang-") as tmp:
            base = Path(tmp)
            samples = [
                (
                    "py",
                    "state.py",
                    '"""@domain int"""\nfrom dataclasses import dataclass\n@dataclass\nclass P:\n    hp: int\ndef run(s: P, d: int) -> int:\n    if d == 9:\n        return s.hp\n    x = s.hp\n    y = x\n    s.hp = max(0, y - d)\n    return s.hp\n',
                    True,
                ),
                (
                    "js",
                    "a.js",
                    "export class P {\n  run(d) {\n    if (d === 9) return this.hp;\n    const x = this.hp;\n    const y = x;\n    this.hp = Math.max(0, y - d);\n  }\n}\n",
                    False,
                ),
                (
                    "cs",
                    "A.cs",
                    "using System;\npublic class P {\n  public int hp;\n  public void Run(int d) {\n    if (d == 9) return;\n    int x = this.hp;\n    int y = x;\n    this.hp = Math.Max(0, y - d);\n  }\n}\n",
                    False,
                ),
            ]
            for name, fname, code_txt, is_py in samples:
                ws = base / name
                ws.mkdir()
                (ws / fname).write_text(code_txt, encoding="utf-8")
                db = ws / "idx.sqlite3"
                st = Store(db, ws)
                if is_py:
                    st.save_snapshot(build_snapshot(ws, snapshot_id="s1", seq=1))
                    sid = "s1"
                else:
                    st.publish_workspace(snapshot_id="s1")
                    sid = "s1"
                tool = CodeAtlasAITool(ws, db_path=db, snapshot_id=sid)
                out = tool.execute_one("trace hp kind=write context=1")
                self.assertIn("taken=false", out, msg=f"missing early-return polarity in {name}: {out}")
                self.assertIn("9", out, msg=f"missing early-return constant 9 in {name}: {out}")

        # Verify distinct rendering of all 4 empty/omitted condition states.
        def _render_op(op_dict):
            return format_indexed_text(
                "trace",
                "hp",
                {"snapshot": "s1", "rows": [{"kind": "field", "name": "hp", "operations": [op_dict]}]},
            )

        s_no_cond = _render_op({
            "id": "op:1", "kind": "write", "path": "a.js", "line": 3, "guards": [],
            "evidence": {"version": "ca-evidence-1", "conditions": [], "gaps": []},
        })
        self.assertIn("无局部前置条件", s_no_cond)

        s_unextracted = _render_op({
            "id": "op:2", "kind": "write", "path": "a.js", "line": 3, "guards": [],
            "evidence": {"version": "ca-evidence-1", "conditions": [], "gaps": ["flow_facts_unavailable"]},
        })
        self.assertIn("条件未完整提取", s_unextracted)

        s_not_req = _render_op({
            "id": "op:3", "kind": "write", "path": "a.js", "line": 3, "guards": [],
        })
        self.assertIn("未请求细粒度证据", s_not_req)

        s_budget = _render_op({
            "id": "op:4", "kind": "write", "path": "a.js", "line": 3, "guards": [],
            "evidence": {"version": "ca-evidence-1", "omitted": True, "conditions": [], "gaps": ["evidence_budget"]},
        })
        self.assertIn("证据因预算省略", s_budget)


if __name__ == "__main__":
    unittest.main()
