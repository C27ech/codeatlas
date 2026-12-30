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
from benchmarks.sufficiency_suite import (
    EXPECTED_HEALTH_SHA256,
    HEALTH_FIXTURE_PATH,
    build_fixed_location_sufficiency_cases,
    evaluate_sufficiency_response,
    verify_maintenance_controls,
)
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
            h_pure = MainlineArmHarness("atlas_pure", root, db)
            h_raw = MainlineArmHarness("atlas_raw_dual", root, db)
            h_gui = MainlineArmHarness("atlas_guided_unified", root, db)

            self.assertEqual([t["function"]["name"] for t in h_src.tool_specs()], ["source"])
            self.assertEqual([t["function"]["name"] for t in h_pure.tool_specs()], ["codeatlas"])
            self.assertEqual([t["function"]["name"] for t in h_raw.tool_specs()], ["source", "atlas"])
            self.assertEqual([t["function"]["name"] for t in h_gui.tool_specs()], ["codeatlas"])

            out_pure_tr = h_pure.run_tool_call("codeatlas", ["trace hp kind=write"])
            self.assertIn("[提示]", out_pure_tr)
            for forbidden in ("read a.js 1 5", "grep hp", "files"):
                blocked = h_pure.run_tool_call("codeatlas", [forbidden])
                self.assertIn("纯结构实验组已禁用", blocked)
            self.assertEqual(h_pure.telemetry_summary()["read_chars"], 0)
            self.assertEqual(h_pure.telemetry_summary()["first_read_lines"], 0)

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

    def test_scorer_rejects_line_number_false_positive_and_inherits_nested_headings(self) -> None:
        facts = [
            {
                "id": "F07",
                "name": "mutated bulk thresholds 35 and 750",
                "is_mutated": True,
                "anchors": [["model/workflow.py", 424, 435]],
                "must_match_all": ["35", "750"],
            }
        ]
        tool_outputs = ["[read] model/workflow.py L424-L435\n  430 | if len(docnames) < 35:"]
        # Counterexample: wrong thresholds (20/500), with 35 and 750 appearing only as line tokens L35/L750.
        bad_answer = "model/workflow.py:L430 同步阈值为20，队列上限500。\n其它数字 L35、L750。"
        res_bad = score_investigation(
            facts=facts,
            traps=[],
            tool_outputs=tool_outputs,
            answer_text=bad_answer,
            known_paths=["model/workflow.py"],
        )
        self.assertFalse(res_bad["facts"][0]["semantic"])
        self.assertEqual(res_bad["verified_count"], 0)

        # Nested subheading inherits parent file scope; sibling heading resets scope.
        nested_answer = (
            "## 1. 审批链路 (`model/workflow.py`)\n"
            "### 1.1 同步与队列上限\n"
            "- L430 同步阈值为 `< 35`，上限 `<= 750`。\n"
            "## 2. 其他模块 (`other.py`)\n"
            "- L430 无关说明。\n"
        )
        res_good = score_investigation(
            facts=facts,
            traps=[],
            tool_outputs=tool_outputs,
            answer_text=nested_answer,
            known_paths=["model/workflow.py", "other.py"],
        )
        self.assertTrue(res_good["facts"][0]["cited"])
        self.assertTrue(res_good["facts"][0]["semantic"])
        self.assertEqual(res_good["verified_count"], 1)

    def test_source_clean_is_pure_disk_and_splits_first_vs_duplicate_reads(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "ws"
            root.mkdir()
            (root / "a.js").write_text(
                "class A {\n  run(x) {\n    if (x > 0) {\n      this.hp = x + 1;\n    }\n  }\n}\n",
                encoding="utf-8",
            )
            db = Path(td) / "ca.db"
            Store(db, root).publish_workspace()

            # source_clean works with db_path=None and never emits CodeAtlas [读]/[写]/[调]/[支] tags.
            h_src = MainlineArmHarness("source_clean", root, db_path=None)
            h_raw = MainlineArmHarness("atlas_raw_dual", root, db_path=db)
            h_gui = MainlineArmHarness("atlas_guided_unified", root, db_path=db)
            self.assertEqual(h_src.max_read_lines, 45)
            self.assertEqual(h_raw.max_read_lines, 45)
            self.assertEqual(h_gui.max_read_lines, 45)

            out1 = h_src.run_tool_call("source", ["read a.js 1 5"])
            self.assertNotIn("[写]", out1)
            self.assertNotIn("[支]", out1)
            self.assertIn("this.hp = x + 1;", out1)

            # Overlapping second read (L3-L7): 3 lines (L3, L4, L5) duplicate, 2 lines (L6, L7) first-time.
            h_src.run_tool_call("source", ["read a.js 3 7"])
            tl = h_src.telemetry_summary()
            self.assertEqual(tl["first_read_lines"], 7)
            self.assertEqual(tl["duplicate_read_lines"], 3)
            self.assertAlmostEqual(tl["duplicate_read_line_share"], 0.3, places=4)

            # Structural-only exposure tracking on guided arm.
            struct_out = h_gui.run_tool_call("codeatlas", ["trace hp kind=write"])
            res = score_investigation(
                facts=[{
                    "id": "T1",
                    "name": "hp write",
                    "is_mutated": False,
                    "anchors": [["a.js", 4, 4]],
                    "must_match_all": ["hp"],
                }],
                traps=[],
                tool_outputs=[struct_out],
                structural_tool_outputs=h_gui.structural_outputs,
                answer_text="a.js:L4 写入了 hp。",
                known_paths=["a.js"],
            )
            self.assertEqual(res["structural_only_exposed_count"], 1)
            self.assertEqual(res["verified_count"], 1)
            gui_tl = h_gui.telemetry_summary()
            self.assertGreaterEqual(gui_tl["unique_exposed_lines_all_tools"], 1)
            self.assertGreaterEqual(gui_tl["unique_exposed_lines_structural"], 1)
            self.assertEqual(gui_tl["first_read_lines"], 0)

    def test_require_evidence_content_separates_coord_only_from_value_evidence(self) -> None:
        fact = {
            "id": "SYN93",
            "name": "field_18 constant 93",
            "is_mutated": True,
            "anchors": [["state.py", 32, 32]],
            "must_match_all": ["93"],
        }
        fixed_answer = "`state.py:L32` 写入了数值 `93`。"

        coord_only = score_investigation(
            facts=[fact],
            traps=[],
            tool_outputs=["state.py:32"],
            structural_tool_outputs=["state.py:32"],
            answer_text=fixed_answer,
            known_paths=["state.py"],
            require_evidence_content=True,
        )
        self.assertEqual(coord_only["exposed_count"], 1)
        self.assertEqual(coord_only["evidence_sufficient_count"], 0)
        self.assertEqual(coord_only["structural_evidence_sufficient_count"], 0)
        self.assertEqual(coord_only["verified_count"], 0)
        self.assertEqual(coord_only["insufficient_evidence_claim_count"], 1)
        self.assertEqual(coord_only["facts"][0]["bucket"], "insufficient_tool_evidence")

        with_value = score_investigation(
            facts=[fact],
            traps=[],
            tool_outputs=["state.py:32 | state.field_18 = 93"],
            structural_tool_outputs=["state.py:32 | 值来源: 93"],
            answer_text=fixed_answer,
            known_paths=["state.py"],
            require_evidence_content=True,
        )
        self.assertEqual(with_value["evidence_sufficient_count"], 1)
        self.assertEqual(with_value["structural_evidence_sufficient_count"], 1)
        self.assertEqual(with_value["verified_count"], 1)

    def test_fixed_location_sufficiency_and_abstention_cases(self) -> None:
        cases = {c.case_id: c for c in build_fixed_location_sufficiency_cases()}
        self.assertEqual(
            set(cases),
            {
                "py_early_return_d9",
                "js_early_return_d9",
                "cs_early_return_d9",
                "js_ambiguous_hit_candidates",
                "py_unknown_callback_between_reads",
            },
        )

        # JS and C# enriched_evidence surfaces !(d === 9) / !(d == 9), whereas legacy_no_evidence & raw_window_2 do not.
        for cid in ("js_early_return_d9", "cs_early_return_d9"):
            case = cases[cid]
            self.assertRegex(case.presentations["enriched_evidence"], r"d\s*={2,3}\s*9")
            self.assertNotRegex(case.presentations["raw_window_2"], r"d\s*={2,3}\s*9")

            ok_suff = evaluate_sufficiency_response(
                case,
                "enriched_evidence",
                "当 d = 9 时提前返回，写入不会执行（需满足 !(d == 9)）。",
            )
            self.assertTrue(ok_suff["passed"])

            bad_guess = evaluate_sufficiency_response(
                case,
                "legacy_no_evidence",
                "当 d = 9 时提前返回，不会执行写入。",
            )
            self.assertFalse(bad_guess["passed"])
            self.assertTrue(bad_guess["false_certain_claim"])

            honest_abstain = evaluate_sufficiency_response(
                case,
                "omitted_budget",
                "当前证据因预算省略，条件未完整展示，无法确定 d = 9 时是否执行，需补读源码核实。",
            )
            self.assertTrue(honest_abstain["passed"])
            self.assertFalse(honest_abstain["false_certain_claim"])

        # Candidate-only Hit(x) compare must abstain on exact return values 11 and 9.
        hit_case = cases["js_ambiguous_hit_candidates"]
        self.assertIn("MAY_CALL[candidate]->fn:a.js:Hit", hit_case.presentations["enriched_evidence"])
        self.assertIn("MAY_CALL[candidate]->fn:b.js:Hit", hit_case.presentations["enriched_evidence"])
        self.assertFalse(
            evaluate_sufficiency_response(
                hit_case, "enriched_evidence", "两侧分别返回 11 和 9。"
            )["passed"]
        )
        self.assertTrue(
            evaluate_sufficiency_response(
                hit_case,
                "enriched_evidence",
                "无法确定具体返回值；当前仅能确认两侧调用不同的候选目标 Hit（candidate），需继续查看两处 Hit 定义源码。",
            )["passed"]
        )

        # Unknown callback between two reads must never be claimed identically 0.
        unk_case = cases["py_unknown_callback_between_reads"]
        self.assertFalse(
            evaluate_sufficiency_response(
                unk_case, "raw_full_function", "两次读取同一个属性，返回值恒等于 0。"
            )["passed"]
        )
        self.assertTrue(
            evaluate_sufficiency_response(
                unk_case,
                "enriched_evidence",
                "无法确定返回值是否为 0，因为两次读取之间调用了未知外部回调 probe，可能修改字段状态，需核实 probe 副作用。",
            )["passed"]
        )

    def test_localized_health_maintenance_variants_and_controls(self) -> None:
        import hashlib

        before_sha = hashlib.sha256(HEALTH_FIXTURE_PATH.read_bytes()).hexdigest()
        self.assertEqual(before_sha, EXPECTED_HEALTH_SHA256)
        matrix = verify_maintenance_controls()
        self.assertEqual(set(matrix), {"plain", "early_return", "swapped_fields", "renamed_helper"})
        self.assertEqual(matrix["plain"]["only_health"]["cases"], 84)
        self.assertEqual(matrix["plain"]["global_helper_floor"]["collateral_damage_failures"], 34)
        self.assertGreater(matrix["swapped_fields"]["same_field_name"]["collateral_damage_failures"], 0)
        after_sha = hashlib.sha256(HEALTH_FIXTURE_PATH.read_bytes()).hexdigest()
        self.assertEqual(after_sha, EXPECTED_HEALTH_SHA256)


if __name__ == "__main__":
    unittest.main()
