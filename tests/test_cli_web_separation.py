"""Tests verifying clean CLI vs. Web separation and SQLite-only Web browse APIs."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

from codeatlas.server import AppState, make_server
from codeatlas.store import Store

ROOT = Path(__file__).resolve().parents[1]


class CliWebSeparationTests(unittest.TestCase):
    def test_cli_never_imports_server_and_does_not_seed_demo_data(self):
        with tempfile.TemporaryDirectory(prefix="ca-cli-sep-") as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "hero.js").write_text(
                "export class Hero {\n"
                "  constructor() { this.hp = 100; }\n"
                "  takeHit(dmg) { this.hp = this.hp - dmg; }\n"
                "  heal(v) { this.hp = this.hp + v; }\n"
                "}\n",
                encoding="utf-8",
            )
            db = Path(tmp) / "idx.sqlite3"

            # Verify inside a fresh Python process that CLI build + locate + trace + compare
            # never import codeatlas.server and never seed demo observations.
            code = (
                "import json, sys\n"
                "from codeatlas.cli import main\n"
                "assert main([]) == 0\n"
                f"assert main(['build', {str(ws)!r}, '--mode', 'stream', '--db', {str(db)!r}]) == 0\n"
                f"assert main(['locate', 'takeHit', '--root', {str(ws)!r}, '--db', {str(db)!r}, '--json']) == 0\n"
                f"assert main(['trace', 'hp', '--kind', 'write', '--root', {str(ws)!r}, '--db', {str(db)!r}, '--json']) == 0\n"
                f"assert main(['compare', 'Hero.takeHit', 'Hero.heal', '--root', {str(ws)!r}, '--db', {str(db)!r}, '--json']) == 0\n"
                "assert 'codeatlas.server' not in sys.modules, 'CLI must not import server'\n"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", code],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

            store = Store(db, ws, read_only=True)
            self.assertEqual(store.list_observations(), [])

    def test_web_index_browse_endpoints_work_on_streamed_db_without_raw_snapshot(self):
        with tempfile.TemporaryDirectory(prefix="ca-web-stream-") as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "Player.cs").write_text(
                "namespace Game {\n"
                "  public class Player {\n"
                "    public int hp;\n"
                "    public void Hit(int d) { this.hp = this.hp - d; }\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            db = Path(tmp) / "stream.sqlite3"
            writer = Store(db, ws)
            pub = writer.publish_workspace(label="streamed")
            sid = pub["snapshot_id"]

            app = AppState(ws, db_path=db, dist_dir=ROOT / "web" / "dist", seed=False)
            server = make_server(app, "127.0.0.1", 0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                with patch.object(
                    app.store,
                    "get_snapshot_raw",
                    side_effect=AssertionError("Web index browse must not load full raw snapshot"),
                ):
                    with urllib.request.urlopen(f"{base}/") as r_html:
                        html = r_html.read().decode("utf-8")
                        self.assertEqual(r_html.status, 200)
                        self.assertNotIn("观察站", html)
                        self.assertIn("workbench.js", html)

                    with urllib.request.urlopen(f"{base}/api/index/status") as r_st:
                        st = json.loads(r_st.read().decode("utf-8"))
                        self.assertEqual(st["current_snapshot_id"], sid)
                        self.assertTrue(st["indexed"])

                    with urllib.request.urlopen(f"{base}/api/index/files") as r_f:
                        files = json.loads(r_f.read().decode("utf-8"))
                        self.assertEqual([x["path"] for x in files["files"]], ["Player.cs"])

                    with urllib.request.urlopen(f"{base}/api/index/entities?path=Player.cs") as r_e:
                        ents = json.loads(r_e.read().decode("utf-8"))
                        names = {x["name"] for x in ents["entities"]}
                        self.assertIn("Hit", names)
                        self.assertIn("hp", names)

                    q_path = urllib.parse.urlencode({"path": "Player.cs"})
                    with urllib.request.urlopen(f"{base}/api/index/source?{q_path}") as r_src:
                        src = json.loads(r_src.read().decode("utf-8"))
                        self.assertIn("public void Hit", src["content"])
                        self.assertTrue(any(o["kind"] == "write" for o in src["operations"]))
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
