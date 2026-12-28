"""Unit tests for CodeAtlas AI guide, dynamic compare signposts, and unified AI tool shell."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from codeatlas.ai_tool import AI_GUIDE_TEXT, CodeAtlasAITool, build_unified_tool_spec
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


if __name__ == "__main__":
    unittest.main()
