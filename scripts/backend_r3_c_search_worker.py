#!/usr/bin/env python3
"""Isolated read-only search worker for R3 C measurements.

Invoked by ``scripts/backend_r3_c_perf.py`` in a fresh process.  The desired
product root (candidate repository or baseline copy) is inserted first on
``sys.path`` before importing codeatlas, and the worker verifies the loaded
module came from that root.

Modes:
  cold      one public ``Store.search_indexed_text`` call;
  hot       one warmup call followed by N measured calls;
  paginate  page through limit/offset until ``more`` is false and verify the
            collected ordered hit list against an independent digest.

The worker instruments block reads, zlib, the legacy line iterator and the
fast literal decoder through low-level hooks; counters are reported alongside
the public result.  Output contains repository-relative identifiers only.
"""
from __future__ import annotations

import hashlib
import json
import os
import resource
import sys
import time
import zlib

sys.dont_write_bytecode = True


def rss_mib():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value / (1048576.0 if sys.platform == "darwin" else 1024.0)


def _rel(path, root):
    try:
        return os.path.relpath(os.path.realpath(path), os.path.realpath(root))
    except Exception:
        return os.path.basename(str(path))


def main():
    args = json.loads(sys.argv[1])
    product_root = os.path.realpath(args["product_root"])
    sys.path.insert(0, product_root)
    import codeatlas
    from codeatlas.store import Store
    from codeatlas import source_blocks, read_services

    actual = os.path.realpath(codeatlas.__file__)
    if not (actual == product_root or actual.startswith(product_root + os.sep)):
        raise SystemExit("wrong codeatlas import: " + actual)
    if not hasattr(read_services, "search_indexed_text_impl"):
        raise SystemExit("unexpected read_services module: " + str(read_services.__file__))

    counts = {
        "block_calls": 0, "blocks": set(), "parts": set(),
        "block_payload_bytes": 0, "zlib_calls": 0, "zlib_bytes": 0,
        "iter_records": 0, "fast_decoded_lines": 0,
    }

    def reset():
        counts["block_calls"] = 0
        counts["blocks"] = set()
        counts["parts"] = set()
        counts["block_payload_bytes"] = 0
        counts["zlib_calls"] = 0
        counts["zlib_bytes"] = 0
        counts["iter_records"] = 0
        counts["fast_decoded_lines"] = 0

    orig_block = source_blocks._block_bytes

    def block_wrap(db, part, block, expected):
        counts["block_calls"] += 1
        key = (part, block)
        if key not in counts["blocks"]:
            counts["blocks"].add(key)
            counts["parts"].add(part)
            try:
                row = db.execute(
                    "SELECT length(payload) FROM ca_source_block WHERE part=? AND block=?",
                    (part, block)).fetchone()
                if row:
                    counts["block_payload_bytes"] += int(row[0])
            except Exception:
                pass
        return orig_block(db, part, block, expected)

    source_blocks._block_bytes = block_wrap
    orig_zlib = zlib.decompress

    def zlib_wrap(*a, **k):
        out = orig_zlib(*a, **k)
        counts["zlib_calls"] += 1
        counts["zlib_bytes"] += len(out)
        return out

    zlib.decompress = zlib_wrap
    orig_iter = source_blocks.iter_source_line_chunks

    def iter_wrap(*a, **k):
        for rec in orig_iter(*a, **k):
            counts["iter_records"] += 1
            yield rec

    source_blocks.iter_source_line_chunks = iter_wrap
    orig_fast_decode = getattr(read_services, "_decode_fast_literal_line", None)
    if orig_fast_decode is not None:
        def fast_decode_wrap(raw):
            counts["fast_decoded_lines"] += 1
            return orig_fast_decode(raw)

        read_services._decode_fast_literal_line = fast_decode_wrap

    def snapshot_counts():
        return {
            "block_calls": counts["block_calls"],
            "unique_blocks": len(counts["blocks"]),
            "parts_touched": len(counts["parts"]),
            "block_payload_bytes": counts["block_payload_bytes"],
            "zlib_calls": counts["zlib_calls"],
            "zlib_bytes": counts["zlib_bytes"],
            "iter_records": counts["iter_records"],
            "fast_decoded_lines": counts["fast_decoded_lines"],
        }

    t_open = time.perf_counter()
    store = Store(args["db"], args["root"], read_only=True)
    open_ms = (time.perf_counter() - t_open) * 1000.0
    baseline_mib = rss_mib()

    pattern = args["pattern"]
    scope = args.get("scope") or ""
    limit = int(args.get("limit", 18))
    offset = int(args.get("offset", 0))
    snapshot_id = args.get("snapshot_id")
    expected = args.get("expected") or {}
    want_digest = bool(args.get("digest", True))
    product = args.get("product") or "candidate"

    def run_once(off):
        t0 = time.perf_counter()
        result = store.search_indexed_text(
            pattern, snapshot_id=snapshot_id, scope=scope, mode="literal",
            limit=limit, offset=off)
        elapsed = (time.perf_counter() - t0) * 1000.0
        return result, elapsed

    def verify(result):
        if not expected:
            return []
        problems = []
        hits = result.get("hits") or []
        got_hits = [
            [h.get("path"), h.get("line"), h.get("col"), h.get("end_col"),
             h.get("match"), h.get("match_start"), h.get("match_end")]
            for h in hits
        ]
        if got_hits != (expected.get("hits") or []):
            problems.append({"field": "hits", "got": got_hits[:3],
                             "want": (expected.get("hits") or [])[:3]})
        for key in ("complete", "more", "total", "examined_parts", "examined_lines",
                    "decompressed_bytes", "metadata_bytes",
                    "metadata_decompress_calls", "decompress_calls",
                    "decompressed_blocks"):
            if key in expected and result.get(key) != expected[key]:
                problems.append({"field": key, "got": result.get(key),
                                 "want": expected[key]})
        if expected.get("reason_codes") is not None and \
                result.get("reason_codes") != expected["reason_codes"]:
            problems.append({"field": "reason_codes", "got": result.get("reason_codes"),
                             "want": expected["reason_codes"]})
        return problems

    def digest(result):
        keys = ("snapshot", "pattern", "mode", "scope", "case_sensitive", "hits",
                "limit", "offset", "more", "complete", "next_offset", "total",
                "examined_parts", "examined_lines", "reason_codes")
        view = {k: result.get(k) for k in keys}
        blob = json.dumps(view, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")).encode("utf8")
        return hashlib.sha256(blob).hexdigest(), len(blob)

    out = {
        "product": product,
        "codeatlas_rel": _rel(actual, product_root),
        "read_services_rel": _rel(read_services.__file__, product_root),
        "source_blocks_rel": _rel(source_blocks.__file__, product_root),
        "open_ms": round(open_ms, 4),
        "baseline_mib": round(baseline_mib, 3),
        "python": sys.version.split()[0],
    }
    mode = args.get("mode", "cold")
    if mode == "cold":
        reset()
        result, elapsed = run_once(offset)
        problems = verify(result)
        dig, dig_len = digest(result)
        out.update({
            "elapsed_ms": round(elapsed, 4),
            "counts": snapshot_counts(),
            "peak_mib": round(rss_mib(), 3),
            "problems": problems,
            "result_digest": dig,
            "result_bytes": dig_len,
            "complete": result.get("complete"),
            "more": result.get("more"),
            "total": result.get("total"),
            "examined_parts": result.get("examined_parts"),
            "examined_lines": result.get("examined_lines"),
            "decompressed_bytes": result.get("decompressed_bytes"),
            "metadata_bytes": result.get("metadata_bytes"),
            "metadata_decompress_calls": result.get("metadata_decompress_calls"),
            "hits": len(result.get("hits") or []),
            "reason_codes": result.get("reason_codes"),
        })
    elif mode == "hot":
        warmup = int(args.get("warmup", 1))
        iterations = int(args.get("iterations", 100))
        warmup_problems = []
        for _ in range(warmup):
            warm, _elapsed = run_once(offset)
            warmup_problems.extend(verify(warm))
        reset()
        samples = []
        all_problems = []
        last = None
        digest_seen = None
        for _ in range(iterations):
            result, elapsed = run_once(offset)
            samples.append(round(elapsed, 4))
            last = result
            problems = verify(result)
            if problems:
                all_problems.append(problems)
            dig, dig_len = digest(result)
            if digest_seen is None:
                digest_seen = (dig, dig_len)
            elif digest_seen != (dig, dig_len):
                all_problems.append([{"field": "digest_changed",
                                      "got": dig, "want": digest_seen[0]}])
        ordered = sorted(samples)
        p95_index = max(0, min(len(ordered) - 1,
                               (95 * len(ordered) + 99) // 100 - 1))
        mid = len(ordered) // 2
        median = (ordered[mid] if len(ordered) % 2
                  else round((ordered[mid - 1] + ordered[mid]) / 2.0, 4))
        out.update({
            "iterations": iterations,
            "warmup": warmup,
            "samples_ms": samples,
            "median_ms": round(median, 4),
            "p95_ms": round(ordered[p95_index], 4),
            "max_ms": round(max(ordered), 4),
            "min_ms": round(min(ordered), 4),
            "counts": snapshot_counts(),
            "peak_mib": round(rss_mib(), 3),
            "warmup_problems": warmup_problems,
            "problems": all_problems[:5],
            "problem_count": len(all_problems),
            "result_digest": digest_seen[0] if digest_seen else None,
            "result_bytes": digest_seen[1] if digest_seen else None,
            "complete": last.get("complete") if last else None,
            "total": last.get("total") if last else None,
            "examined_parts": last.get("examined_parts") if last else None,
            "examined_lines": last.get("examined_lines") if last else None,
            "decompressed_bytes": last.get("decompressed_bytes") if last else None,
            "metadata_bytes": last.get("metadata_bytes") if last else None,
            "hits": len(last.get("hits") or []) if last else None,
        })
    elif mode == "paginate":
        max_pages = int(args.get("max_pages", 5000))
        reset()
        collected = []
        page_times = []
        page_hits = []
        problems = []
        current = offset
        pages = 0
        final = None
        while pages < max_pages:
            result, elapsed = run_once(current)
            pages += 1
            page_times.append(round(elapsed, 4))
            page_hits.append(len(result.get("hits") or []))
            for h in result.get("hits") or []:
                collected.append([h.get("path"), h.get("line"), h.get("col"),
                                  h.get("end_col"), h.get("match"),
                                  h.get("match_start"), h.get("match_end")])
            if not result.get("more"):
                final = result
                break
            nxt = result.get("next_offset")
            if nxt != current + limit:
                problems.append({"field": "next_offset", "got": nxt,
                                 "want": current + limit, "page": pages})
                break
            current = nxt
        if final is None:
            problems.append({"field": "pagination", "got": "did not finish",
                             "want": "<=" + str(max_pages) + " pages"})
        if final is not None:
            if final.get("complete") is not True:
                problems.append({"field": "final_complete",
                                 "got": final.get("complete"), "want": True})
            if offset == 0 and final.get("total") != len(collected):
                problems.append({"field": "final_total", "got": final.get("total"),
                                 "want": len(collected)})
        keys = {(tuple(x[:5])) for x in collected}
        if len(keys) != len(collected):
            problems.append({"field": "duplicates", "got": len(collected) - len(keys),
                             "want": 0})
        compact = [[x[0], x[1], x[2], x[3], x[4]] for x in collected]
        blob = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode("utf8")
        collected_digest = hashlib.sha256(blob).hexdigest()
        if "expected_paginate" in args and args["expected_paginate"]:
            exp = args["expected_paginate"]
            if "total" in exp and exp["total"] != len(collected):
                problems.append({"field": "paginate_total", "got": len(collected),
                                 "want": exp["total"]})
            if exp.get("digest") and exp["digest"] != collected_digest:
                problems.append({"field": "paginate_digest", "got": collected_digest,
                                 "want": exp["digest"]})
        ordered = sorted(page_times)
        out.update({
            "pages": pages, "total_hits": len(collected),
            "page_hits": page_hits, "page_times_ms": page_times,
            "first_page_ms": page_times[0] if page_times else None,
            "total_ms": round(sum(page_times), 4),
            "median_page_ms": round(ordered[len(ordered) // 2], 4) if ordered else None,
            "max_page_ms": max(page_times) if page_times else None,
            "collected_digest": collected_digest,
            "counts": snapshot_counts(),
            "peak_mib": round(rss_mib(), 3),
            "problems": problems,
            "complete": final.get("complete") if final else None,
            "total": final.get("total") if final else None,
        })
    else:
        raise SystemExit("unknown mode: " + str(mode))
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
