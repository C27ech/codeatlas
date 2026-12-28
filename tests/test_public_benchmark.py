"""Unit tests for the self-contained public benchmark package (`benchmarks/`)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from benchmarks.eval_core import (
    MainlineArmHarness,
    MutationSpec,
    apply_seeded_mutations,
    check_trap_negation_safe,
    extract_exposed_locations,
    score_investigation,
    verify_rubric_anchors,
)
from benchmarks.run_public_benchmark import load_suite_spec
from codeatlas.store import Store


class PublicBenchmarkCoreTests(unittest.TestCase):
    def test_suite_spec_integrity_and_no_private_paths(self) -> None:
        spec = load_suite_spec()
        self.assertEqual(spec["schema"], "codeatlas-public-benchmark-v1")
        self.assertEqual(len(spec["tasks"]), 3)
        for task in spec["tasks"]:
            self.assertEqual(len(task["facts"]), 12)
            self.assertGreaterEqual(len(task["traps"]), 2)
            mutated = [f for f in task["facts"] if f.get("is_mutated")]
            self.assertGreaterEqual(len(mutated), 3)
            for f in task["facts"]:
                for rel_p, lo, hi in f["anchors"]:
                    self.assertNotIn("Godot", rel_p)
                    self.assertFalse(rel_p.endswith(".gd"))
                    self.assertLessEqual(lo, hi)

    def test_sandbox_guard_and_seeded_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "svc.js").write_text("function limit(n) {\n  return n <= 500;\n}\n", encoding="utf-8")
            spec = MutationSpec(
                mutation_id="M1",
                description="raise limit to 750",
                language="javascript",
                file_glob="svc.js",
                target_regex=r"n <= 500",
                replacement_template="n <= 750",
                must_match_all=["750"],
            )
            with self.assertRaises(PermissionError):
                apply_seeded_mutations(root, [spec])

            (root / ".codeatlas_mutation_sandbox").write_text("ok", encoding="utf-8")
            ledger = apply_seeded_mutations(root, [spec], seed=20261228)
            self.assertEqual(ledger["total_candidates_mutated"], 1)
            self.assertIn("750", (root / "svc.js").read_text(encoding="utf-8"))
            verify_rubric_anchors(root, [{"id": "F1", "anchors": [["svc.js", 1, 3]]}])

    def test_three_gate_scorer_rejects_unexposed_memorization_and_negated_traps(self) -> None:
        facts = [
            {
                "id": "F_EXPOSED",
                "name": "verified mutated threshold",
                "is_mutated": True,
                "anchors": [["model/workflow.py", 424, 432]],
                "must_match_all": ["35", "750"],
            },
            {
                "id": "F_MEMO",
                "name": "unexposed pretraining recall",
                "is_mutated": False,
                "anchors": [["desk/doctype/todo/todo.py", 90, 120]],
                "must_match_all": ["for_update"],
            },
        ]
        traps = [
            {
                "id": "TRAP1",
                "name": "old threshold 20",
                "subject_pattern": r"bulk_workflow_approval",
                "claim_pattern": r"<\s*20\b",
            }
        ]
        tool_outputs = ["[read] model/workflow.py L424-L432\n 427 [支] | if len(docnames) < 35:"]
        answer = (
            "1. `model/workflow.py:L427` 中 `bulk_workflow_approval` 同步阈值为 `< 35`，上限为 `<= 750`（不再是 `< 20`）。\n"
            "2. `desk/doctype/todo/todo.py:L105` 使用了 `for_update=True`。"
        )
        res = score_investigation(
            facts=facts,
            traps=traps,
            tool_outputs=tool_outputs,
            answer_text=answer,
            known_paths=["model/workflow.py", "desk/doctype/todo/todo.py"],
            usage_summary={"effective_tokens": 2400},
        )
        self.assertEqual(res["verified_count"], 1)
        self.assertEqual(res["mutated_verified_count"], 1)
        self.assertEqual(res["unverified_memorization_count"], 1)
        self.assertEqual(res["trap_violation_count"], 0)

        hit, _ = check_trap_negation_safe("bulk_workflow_approval 在 < 20 时同步执行。", r"bulk_workflow_approval", r"<\s*20\b")
        self.assertTrue(hit)

    def test_three_arms_on_mainline_store(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "ws"
            root.mkdir()
            (root / "a.js").write_text("class A { run(x) { this.hp = x + 1; } }\n", encoding="utf-8")
            (root / "b.js").write_text("class B { run(x) { this.hp = x + 2; } }\n", encoding="utf-8")
            db = Path(td) / "ca.db"
            Store(db, root).publish_workspace()

            h_src = MainlineArmHarness("source_clean", root, db)
            h_raw = MainlineArmHarness("atlas_raw_dual", root, db)
            h_gui = MainlineArmHarness("atlas_guided_unified", root, db)

            self.assertEqual([t["function"]["name"] for t in h_src.tool_specs()], ["source"])
            self.assertEqual([t["function"]["name"] for t in h_raw.tool_specs()], ["source", "atlas"])
            self.assertEqual([t["function"]["name"] for t in h_gui.tool_specs()], ["codeatlas"])

            out_raw = h_raw.run_tool_call("atlas", ["trace hp kind=write"])
            out_gui = h_gui.run_tool_call("codeatlas", ["trace hp kind=write"])
            self.assertNotIn("[提示]", out_raw)
            self.assertIn("[提示]", out_gui)

    def test_extract_exposed_locations_handles_csharp_read_headers_and_compare(self) -> None:
        p1 = "OrchardCore.Modules/OrchardCore.PublishLater/Services/PublishLaterJob.cs"
        p2 = "OrchardCore.Modules/OrchardCore.Contents/Handlers/ContentsHandler.cs"
        p3 = "OrchardCore.Modules/OrchardCore.Contents/Workflows/Handlers/ContentsHandler.cs"
        sample = (
            f"[read] {p1} L39-L62（共 63 行，单次窗口上限 45 行）\n"
            "  39       | public async Task ExecuteAsync(JobExecutionContext context)\n"
            "  56   [写] | part.ScheduledPublishUtc = null;\n"
            f"  [差异] RemovedAsync ({p2}:22 ↔ {p3}:44) 共享=1 仅左=6 仅右=2\n"
            "    · 仅左 L24 [branch] if (context.NoActiveVersionLeft)\n"
            "    · 仅右 L46 [call] return TriggerWorkflowEventAsync(nameof(ContentDeletedEvent), context.ContentItem);\n"
        )
        locs = extract_exposed_locations(sample, known_paths=[p1, p2, p3])
        self.assertIn((p1, 39), locs)
        self.assertIn((p1, 56), locs)
        self.assertIn((p2, 24), locs)
        self.assertIn((p3, 46), locs)

    def test_section_scoped_line_citations_and_trap_exclusion(self) -> None:
        facts = [
            {
                "id": "S1",
                "name": "section-scoped table citation",
                "is_mutated": True,
                "anchors": [["OrchardCore.Modules/OrchardCore.PublishLater/Services/Task.cs", 25, 30]],
                "must_match_all": ["45"],
            }
        ]
        traps = [
            {
                "id": "TR1",
                "name": "memorized 1 hour",
                "subject_pattern": "_retryAfter",
                "claim_pattern": r"FromHours\(1\)",
                "exclude_pattern": r"FromMinutes\(45\)|ArchiveLater",
            }
        ]
        answer = (
            "### 1.2 后台调度\n"
            "文件：`OrchardCore.Modules/OrchardCore.PublishLater/Services/Task.cs`\n"
            "- 冷却常量：`_retryAfter = TimeSpan.FromMinutes(45)`（L27，平行模块 ArchiveLater 为 `TimeSpan.FromHours(1)`）。\n"
        )
        res = score_investigation(
            facts=facts,
            traps=traps,
            tool_outputs=["[read] OrchardCore.Modules/OrchardCore.PublishLater/Services/Task.cs L20-L35\n  27 | _retryAfter"],
            answer_text=answer,
            known_paths=["OrchardCore.Modules/OrchardCore.PublishLater/Services/Task.cs"],
        )
        self.assertEqual(res["verified_count"], 1)
        self.assertEqual(res["trap_violation_count"], 0)


if __name__ == "__main__":
    unittest.main()
