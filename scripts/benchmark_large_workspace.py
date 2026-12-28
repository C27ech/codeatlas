"""Repeatable backend load test. Run a single scale per process for peak RSS.

The optional padding isolates source byte cost from graph size. It is a block
comment, not extra statements. Every file is parsed by the production frontend.

Use FILES --indexed [--db NEW_PATH] for an unpadded build and fresh reader,
or --query-only --db EXISTING_PATH to repeat just the indexed measurements.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codeatlas import snapshot_pages
from codeatlas.store import Store


def corpus(root, files, padding):
    pad = b"/*" + b"x" * padding + b"*/\n" if padding else b""
    for i in range(files):
        if i % 2:
            path = root / f"H{i}.js"
            code = ("function limit(n){return n>0?n:0;} "
                    "class Hero { hp=100; hit(d){if(d>0)this.hp=limit(this.hp-d);} }")
        else:
            path = root / f"H{i}.cs"
            code = (f"namespace N{i}; class Hero {{ int hp; public void Hit(int d)"
                    "{ if(d>0) hp=Limit(hp-d); } static int Limit(int n)=>n>0?n:0; }")
        with path.open("wb") as out:
            out.write(code.encode())
            out.write(pad)


def peak_mib():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / (1048576 if sys.platform == "darwin" else 1024)


def measure(files, padding, indexed_db=None):
    from codeatlas.pipeline import build_snapshot

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        corpus(root, files, padding)
        store = Store(indexed_db or root / "data" / "atlas.sqlite3", root)
        timings = {}

        def timed(stage, fn):
            start = time.perf_counter()
            result = fn()
            timings[stage] = round(time.perf_counter() - start, 4)
            return result

        if indexed_db:
            output = timed('build_and_publish', store.publish_workspace)
            stats = output['stats']
            assert stats['files']==files and stats['fields']==files and stats['functions']==2*files
            assert stats['operations']==5*files and stats['relations']==8*files
            with store.read() as db:
                assert db.execute('SELECT count(*) FROM ca_operation').fetchone()[0]==5*files
                assert db.execute('SELECT count(*) FROM ca_edge').fetchone()[0]==8*files
                assert not db.execute('SELECT 1 FROM ca_detail LIMIT 1').fetchone()
                kinds = dict(db.execute('''SELECT k.value,count(*) FROM ca_operation o
                    JOIN ca_string k ON k.id=o.kind GROUP BY o.kind'''))
                assert kinds == dict(call=files, read=files, write=files, branch=2*files), kinds
                bindings = {(k,t):n for k,t,n in db.execute('''SELECT k.value,t.value,count(DISTINCT o.id)
                    FROM ca_operation o JOIN ca_string k ON k.id=o.kind JOIN ca_edge e ON e.src=o.id
                    JOIN ca_node n ON n.id=e.dst JOIN ca_string t ON t.id=n.kind GROUP BY o.kind,n.kind''')}
                assert bindings == {('call','function'):files, ('read','field'):files, ('write','field'):files}, bindings
                assert not db.execute('''SELECT 1 FROM ca_edge e JOIN ca_operation o ON o.id=e.src
                    JOIN ca_node n ON n.id=e.dst WHERE n.part!=o.part LIMIT 1''').fetchone()
            size=store.path.stat().st_size
            peak=peak_mib()
            result=dict(stage='indexed_build',files=files,functions=stats['functions'],operations=stats['operations'],
                        relations=stats['relations'],padding_per_file=0,bytes=output['rebuild']['source_bytes'],
                        sqlite_bytes=size,peak_mib=round(peak,2),seconds=timings)
            if files==20001 and (size>=80*1048576 or peak>=400):
                raise SystemExit(json.dumps(result))
            return result
        snapshot = timed("build", lambda: build_snapshot(root))
        assert not snapshot["diagnostics"], snapshot["diagnostics"][:2]
        stats = snapshot["stats"]
        assert stats["functions"] == files * 2 and stats["fields"] == files
        assert stats["operations"] == files * 5
        for op in snapshot["operations"]:
            if op["kind"] == "call":
                target, = op["targets"]
                assert target["entity_id"].startswith("fn:" + op["path"] + ":")
            if op["kind"] in ("read", "write"):
                assert op["field_entity"].startswith("field:" + op["path"] + ":")
        size = sum(f["size"] for f in snapshot["files"])
        binding = snapshot["proof_binding"]
        timed("save", lambda: store.save_snapshot(snapshot))
        del snapshot
        metrics = dict(files=files, functions=stats["functions"], operations=stats["operations"],
                       padding_per_file=padding, bytes=size, sqlite_bytes=store.path.stat().st_size,
                       seconds=timings)
        summaries = timed("history", store.list_snapshot_summaries)
        assert summaries[0]["stats"] == stats
        reopened = timed("reopen", store.get_snapshot_raw)
        assert not reopened.get("proof_validation_errors") and reopened["proof_binding"] == binding
        usage = reopened["preprocess"]["usage"]
        for i in {0, files // 2, files - 1}:
            fid = f"field:H{i}.js:Hero.hp" if i % 2 else f"field:H{i}.cs:N{i}.Hero.hp"
            assert len(usage[fid]["open_effects"]) == files
            assert len(usage[fid]["write_sites"]) == len(usage[fid]["read_sites"]) == 1
        return dict(metrics, peak_mib=round(peak_mib(), 2))


def query_benchmark(db, expected_files):
    # Install guards before Store initialization, not just around timed calls.
    forbidden_calls = []

    def forbidden(*args, **kwargs):
        forbidden_calls.append(True)
        raise AssertionError("full snapshot access in indexed reader")

    Store.get_snapshot_raw = snapshot_pages.decode = forbidden
    start = time.perf_counter_ns()
    store = Store(db, db.parent, read_only=True)
    open_ms = (time.perf_counter_ns() - start) / 1e6

    def query(op, key):
        start = time.perf_counter_ns()
        result = store.query_indexed(op, key)
        elapsed = (time.perf_counter_ns() - start) / 1e6
        if not isinstance(result, dict) or not result.get("rows"):
            raise AssertionError(f"no rows for {op} {key}")
        return elapsed

    ops = ("locate", "inspect", "trace", "compare")
    first = {op: query(op, "hp") for op in ops}
    summary, = store.list_snapshot_summaries()
    files = summary["stats"]["files"]
    if expected_files is not None and files != expected_files:
        raise ValueError(f"expected {expected_files} files, found {files}")
    # Spread keys across the entire corpus; include both languages and the
    # ambiguous name. Small smoke-test databases cycle through their keys.
    keys = ["hp"]
    indices = range(files)
    if files > 100:
        # Sample 50 adjacent C#/JS pairs, including H0 and H1.
        pairs = [j * (files // 2 - 1) // 49 for j in range(50)]
        indices = [2 * pair + offset for pair in pairs for offset in (0, 1)]
    for i in indices:
        keys.append(f"field:H{i}.js:Hero.hp" if i % 2 else f"field:H{i}.cs:N{i}.Hero.hp")
    samples = {op: [first[op]] for op in ops}
    for j in range(1, max(100, len(keys))):
        for op, times in samples.items():
            times.append(query(op, keys[j % len(keys)]))
    prefix_p95 = sorted(query('locate',word) for word in ('hi','lim','her','h')*25)[94]
    p95 = {op: sorted(times)[math.ceil(.95 * len(times)) - 1] for op, times in samples.items()}
    rss = peak_mib()
    passed = not forbidden_calls and rss < 200 and max(prefix_p95,p95['locate']) < 5 and max(*first.values(), *p95.values()) < 30
    print(json.dumps(dict(stage="indexed_query", files=files, open_ms=open_ms, first_ms=first,
                          p95_ms=p95, keys=len(keys), samples_per_op=len(samples["locate"]),
                           prefix_p95_ms=prefix_p95, peak_mib=rss, forbidden_calls=len(forbidden_calls), passed=passed)), flush=True)
    if not passed:
        raise SystemExit("indexed reader requires peak <200 MiB, first and P95 <30 ms, no full reads")


def indexed(files, db):
    # Keep the launcher small: even the builder's high-water mark must not
    # carry over to the reader on platforms that inherit RSS across fork.
    with tempfile.TemporaryDirectory() as tmp:
        db = db or Path(tmp) / "atlas.sqlite3"
        for mode in ("--build-only", "--query-only"):
            result = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(files),
                                     mode, "--db", str(db)])
            if result.returncode:
                raise SystemExit(result.returncode)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=int, nargs="?")
    parser.add_argument("--padding-kib", default=0, type=int)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--indexed", action="store_true")
    modes.add_argument("--query-only", action="store_true")
    modes.add_argument("--build-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--db", type=Path)
    args = parser.parse_args()
    if args.files is None and not args.query_only:
        parser.error("files required for build")
    if (args.files is not None and args.files < 1) or args.padding_kib < 0:
        parser.error("files must be positive and padding nonnegative")
    if (args.indexed or args.query_only or args.build_only) and args.padding_kib:
        parser.error("indexed benchmarks require unpadded source")
    if args.query_only:
        if not args.db or not args.db.is_file():
            parser.error("--query-only requires an existing --db")
        query_benchmark(args.db, args.files)
    elif args.build_only:
        if not args.db or args.db.exists():
            parser.error("use a new --db path for indexed builds")
        print(json.dumps(measure(args.files, 0, args.db)))
    elif args.indexed:
        indexed(args.files, args.db)
    elif args.db:
        parser.error("--db requires --indexed or --query-only")
    else:
        print(json.dumps(measure(args.files, args.padding_kib * 1024)))
