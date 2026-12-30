"""Compact immutable file partitions. Integer IDs are local to the database."""
import hashlib
import json
import posixpath
import re
import zlib
from collections import defaultdict
from functools import lru_cache

from . import ANALYSIS_VERSION
from .skeleton import skeleton

SCHEMA = '''
CREATE TABLE IF NOT EXISTS ca_string(id INTEGER PRIMARY KEY, fingerprint INTEGER,value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ca_text_hash ON ca_string(fingerprint);
CREATE TABLE IF NOT EXISTS ca_partition(id INTEGER PRIMARY KEY, path INTEGER, digest BLOB, source BLOB, UNIQUE(path,digest));
CREATE TABLE IF NOT EXISTS ca_files(sid INTEGER,part INTEGER,PRIMARY KEY(sid,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_node(part INTEGER,id INTEGER,name INTEGER,qualified INTEGER,kind INTEGER,owner INTEGER,
 line INTEGER,col INTEGER,lang INTEGER,summary INTEGER,PRIMARY KEY(id,part)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ca_name ON ca_node(name,part,id);
CREATE INDEX IF NOT EXISTS ca_qualified ON ca_node(qualified,part,id);
CREATE INDEX IF NOT EXISTS ca_type ON ca_node(name,owner,part,id);
CREATE TABLE IF NOT EXISTS ca_token(word TEXT,part INTEGER,id INTEGER,PRIMARY KEY(word,part,id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_edge(part INTEGER,src INTEGER,dst INTEGER,kind INTEGER,id INTEGER,certainty INTEGER,
 guards INTEGER,scope INTEGER,PRIMARY KEY(src,part,id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ca_in ON ca_edge(dst,part,src,id);
CREATE TABLE IF NOT EXISTS ca_operation(part INTEGER,id INTEGER,caller INTEGER,kind INTEGER,line INTEGER,col INTEGER,
 shape INTEGER,slots INTEGER,label INTEGER,guards INTEGER,strength INTEGER,PRIMARY KEY(id,part)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ca_owner ON ca_operation(caller,part,line,col,id);
CREATE TABLE IF NOT EXISTS ca_use(part INTEGER,subject INTEGER,kind INTEGER,shape INTEGER,identity INTEGER,op INTEGER,
 PRIMARY KEY(subject,part,kind,shape,identity,op)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ca_part_use ON ca_use(part,subject);
CREATE TABLE IF NOT EXISTS ca_cluster(sid INTEGER,subject INTEGER,kind INTEGER,shape INTEGER,identity INTEGER,n INTEGER,example INTEGER,
 PRIMARY KEY(sid,subject,n,kind,shape,identity)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_counts(sid INTEGER,subject INTEGER,module INTEGER,kind INTEGER,n INTEGER,
 PRIMARY KEY(sid,subject,module,kind)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_near(sid INTEGER,anchor INTEGER,name INTEGER,subject INTEGER,
 PRIMARY KEY(sid,anchor,name,subject)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_ready(sid TEXT PRIMARY KEY REFERENCES snapshots(id) ON DELETE CASCADE,version TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ca_detail(sid TEXT,id TEXT,record BLOB,PRIMARY KEY(sid,id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_open(sid TEXT,op TEXT,record TEXT,PRIMARY KEY(sid,op)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_support(sid TEXT,subject TEXT,kind TEXT,record TEXT);
CREATE INDEX IF NOT EXISTS ca_support_lookup ON ca_support(sid,subject,kind);
CREATE TABLE IF NOT EXISTS ca_modules(part INTEGER PRIMARY KEY,module INTEGER);
CREATE TABLE IF NOT EXISTS ca_path_lookup(sid INTEGER,path INTEGER,part INTEGER,PRIMARY KEY(sid,path)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_path_tail(tail TEXT,part INTEGER,PRIMARY KEY(tail,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_fn_span(part INTEGER,line INTEGER,id INTEGER,last INTEGER,end_col INTEGER,
 PRIMARY KEY(part,line,id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ca_op_shape ON ca_operation(shape,kind,part,id);
CREATE TABLE IF NOT EXISTS ca_extras(sid INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS ca_coverage_meta(sid INTEGER PRIMARY KEY, version TEXT NOT NULL,
 summary TEXT NOT NULL, inventory_complete INTEGER NOT NULL DEFAULT 1, pruned TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS ca_coverage(sid INTEGER NOT NULL, path TEXT NOT NULL, language TEXT, state TEXT NOT NULL,
 parser TEXT, parser_version TEXT, counts TEXT NOT NULL, gaps TEXT NOT NULL, gap_count INTEGER NOT NULL DEFAULT 0,
 reason_codes TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(sid,path)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_coverage_parser(sid INTEGER NOT NULL, language TEXT NOT NULL,
 parser TEXT, parser_version TEXT, capability TEXT, PRIMARY KEY(sid,language)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ca_node_part_pos ON ca_node(part,line,col,id);
CREATE INDEX IF NOT EXISTS ca_operation_part_pos ON ca_operation(part,line,col,id);
CREATE TABLE IF NOT EXISTS ca_op_meta(part INTEGER PRIMARY KEY, payload BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS ca_op_meta_blocks(block INTEGER PRIMARY KEY, payload BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS ca_source_meta(part INTEGER PRIMARY KEY, meta BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS ca_source_block(part INTEGER NOT NULL, block INTEGER NOT NULL,
 start_byte INTEGER NOT NULL, end_byte INTEGER NOT NULL, digest BLOB NOT NULL, payload BLOB NOT NULL,
 PRIMARY KEY(part,block)) WITHOUT ROWID;
-- ca-local-flow-1: additive, lazy function-local evidence metadata for large
-- source partitions.  Existing tables/columns are never altered; older
-- databases simply lack these tables and evidence falls back to full parsing.
CREATE TABLE IF NOT EXISTS ca_local_file(part INTEGER PRIMARY KEY, version TEXT NOT NULL,
 lang TEXT NOT NULL, rules TEXT NOT NULL, payload BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS ca_local_fn(part INTEGER NOT NULL, key TEXT NOT NULL, ord INTEGER NOT NULL,
 shape TEXT NOT NULL, start_byte INTEGER NOT NULL, end_byte INTEGER NOT NULL,
 line INTEGER NOT NULL, col INTEGER NOT NULL, owner TEXT, namespace TEXT, type_chain TEXT NOT NULL,
 reason TEXT, meta_chunks TEXT,
 PRIMARY KEY(part,key)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ca_local_fn_order ON ca_local_fn(part,ord);
CREATE TABLE IF NOT EXISTS ca_local_seen(part INTEGER NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
 first_ord INTEGER NOT NULL, PRIMARY KEY(part,kind,name)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_local_type(part INTEGER NOT NULL, owner TEXT NOT NULL, payload BLOB NOT NULL,
 PRIMARY KEY(part,owner)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ca_local_meta(part INTEGER NOT NULL, chunk INTEGER NOT NULL, payload BLOB NOT NULL,
 PRIMARY KEY(part,chunk)) WITHOUT ROWID;
'''


def fingerprint(value):
    return int.from_bytes(hashlib.blake2b(value.encode(),digest_size=8).digest(),'big',signed=True)


def lookup(db,value):
    # The index only narrows the candidates. Always compare the whole string.
    if value is None:
        return None
    row=db.execute('SELECT id FROM ca_string WHERE fingerprint=? AND value=?',(fingerprint(value),value)).fetchone()
    return row[0] if row else None


def tokens(name):
    words = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1 \2', name)
    words = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', words)
    return sorted({name.casefold(), *(t.casefold() for t in re.findall(r'[^\W_]+', words))})


def compact(x):
    return json.dumps(x, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


class Writer:
    META_FLUSH_BLOCKS = 2
    META_FLUSH_BYTES = 4 << 20
    META_ESTIMATE_RECORDS = 200

    def __init__(self, db, sid):
        self.db = db
        self.sid = sid
        self.intern = lru_cache(16384)(self._intern)
        self.version = self.intern(sid)
        self.reused = 0
        self._meta_buffered_bytes = 0
        self._meta_peak_buffered_bytes = 0

    def _intern(self, value):
        if value is None:
            return None
        found = lookup(self.db,value)
        if found:
            return found
        return self.db.execute('INSERT INTO ca_string(fingerprint,value) VALUES(?,?)',(fingerprint(value),value)).lastrowid

    @staticmethod
    def _meta_record(op):
        rec = {}
        for key, short in (("display", "d"), ("source", "s"), ("callee_expr", "ce"),
                           ("callee_name", "cn"), ("member_name", "mn"), ("operator", "op"),
                           ("test", "t"), ("branch_kind", "bk"), ("binding_basis", "bb"),
                           ("language", "lg"), ("flow", "fl"), ("control", "ctl")):
            value = op.get(key)
            if value not in (None, ""):
                rec[short] = value
        for key, short in (("args", "a"), ("guard_details", "gd"),
                           ("new_value", "nv"), ("old_value", "ov")):
            value = op.get(key)
            if value:
                rec[short] = value
        for key, short in (("awaited", "aw"), ("constructor", "ct")):
            if op.get(key):
                rec[short] = 1
        sp = op.get("span")
        if isinstance(sp, dict):
            try:
                rec["sp"] = [int(sp.get("end_line") or 1), int(sp.get("end_col") or 1)]
            except (TypeError, ValueError):
                pass
        return rec

    def _store_meta(self, part, ops, precomputed=None):
        if precomputed is None:
            precomputed = getattr(self, "_pending_precomputed", None)
        records = {}
        if precomputed is not None:
            for oid, _caller_entity, rec in precomputed:
                if oid and rec:
                    records[oid] = rec
        else:
            for op in ops:
                oid = op.get("id")
                if not oid:
                    continue
                rec = self._meta_record(op)
                if rec:
                    records[oid] = rec
        if not records:
            return
        # Buffer metadata for block-compressed storage; flushed atomically by
        # finish().  Many files share the same shapes and metadata, so grouping
        # 64 partitions gives far smaller databases than one blob per file.
        key = int(part) // 64
        blocks = getattr(self, "_meta_blocks", None)
        if blocks is None:
            blocks = self._meta_blocks = {}
        blocks.setdefault(key, {})[str(part)] = records
        # Bound buffered metadata: once a new block starts, the previously
        # active block(s) are flushed exactly once (no rewrite of the block
        # currently being filled).  The active block is bounded by 64 parts;
        # an unusually large single partition is additionally metered by bytes.
        other_keys = [k for k in blocks if k != key]
        if other_keys:
            self._flush_meta_blocks(other_keys)
        if len(records) >= self.META_ESTIMATE_RECORDS:
            size = len(json.dumps(records, ensure_ascii=False,
                                  separators=(",", ":")).encode("utf8"))
            self._meta_buffered_bytes += size
            self._meta_peak_buffered_bytes = max(self._meta_peak_buffered_bytes,
                                                 self._meta_buffered_bytes)
            if self._meta_buffered_bytes >= self.META_FLUSH_BYTES:
                self._flush_meta_blocks()

    def add(self, path, source, nodes, ops, edges, local_meta=None):
        db, tag = self.db, self.intern
        # Reused partitions can bypass the new-partition branch below; keep
        # these defined for the local metadata write at the end of add().
        large_meta = False
        precomputed = None
        # Include resolved bindings, not just file bytes. A changed export can
        # invalidate a caller whose own text has not changed.
        h = hashlib.sha256(ANALYSIS_VERSION.encode())
        h.update(source.encode())
        for stream in (nodes, ops, edges):
            for row in stream:
                # Pre-control skeletons used the test alone. Republish only
                # affected partitions, even when the original test is unchanged.
                if stream is ops and row.get('control'):
                    h.update(b'control-shape-v2')
                h.update(compact(row).encode())
        pid = tag(path)
        old = db.execute('SELECT id FROM ca_partition WHERE path=? AND digest=?',(pid,h.digest())).fetchone()
        if old:
            part = old[0]
            self.reused += 1
        else:
            from .source_blocks import LARGE_THRESHOLD, store_source_blocks
            source_bytes = source.encode('utf8')
            if len(source_bytes) > LARGE_THRESHOLD:
                blob = None
            else:
                blob = zlib.compress(source_bytes, 3)
            part = db.execute('INSERT INTO ca_partition(path,digest,source) VALUES(?,?,?)',
                              (pid,h.digest(),blob)).lastrowid
            if blob is None:
                store_source_blocks(db, part, source)
            db.execute('INSERT INTO ca_modules VALUES(?,?)',(part,tag(posixpath.dirname(path) or '.')))
            for e in nodes:
                name = e.get('name') or ''
                qualified = (e.get('qualified_name') or name).split('::')[-1]
                sp = e.get('span') or {}
                eid = tag(e['id'])
                owner = e.get('owner_type') or qualified.rpartition('.')[0]
                db.execute('INSERT INTO ca_node VALUES(?,?,?,?,?,?,?,?,?,?)',
                           (part,eid,tag(name),tag(qualified),tag(e['kind']),tag(owner),sp.get('start_line') or 1,
                            sp.get('start_col') or 1,tag(e.get('language')),tag((e.get('summary') or '')[:512])))
                db.executemany('INSERT INTO ca_token VALUES(?,?,?)',((w,part,eid) for w in tokens(name)))
            large_meta = False
            precomputed = None
            for op in ops:
                oid,caller,kind = tag(op['id']), tag(op.get('entity_id')), tag(op['kind'])
                shape,slots = skeleton(op)
                signature = tag(shape)
                field = tag(op.get('field_entity'))
                identity = oid if not shape else field or (oid if op['kind'] in ('read','write') else 0)
                db.execute('INSERT INTO ca_operation VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                           (part,oid,caller,kind,op.get('line'),op.get('col'),signature,tag(compact(slots)),
                            tag(op.get('source') or op.get('label')),tag(compact(op.get('condition',[]))),tag(op.get('strength'))))
                subjects = {caller,field,tag(op.get('callee_entity'))}
                subjects.update(tag(t.get('entity_id')) for t in op.get('targets') or [])
                db.executemany('INSERT INTO ca_use VALUES(?,?,?,?,?,?)',
                               ((part,s,kind,signature,identity,oid) for s in subjects if s is not None))
            source_bytes_len = len(source.encode('utf8')) if source else 0
            large_meta = bool(local_meta is not None and ops and source_bytes_len >= (768 << 10))
            precomputed = None
            if large_meta:
                from .local_flow import LOCAL_OPMETA_MIN_BYTES
                if source_bytes_len >= LOCAL_OPMETA_MIN_BYTES:
                    precomputed = [(op.get('id'), op.get('entity_id') or '', self._meta_record(op))
                                   for op in ops if op.get('id')]
            # Keep the historical two-argument call shape for existing test
            # hooks that monkeypatch Writer._store_meta(part, ops).
            self._pending_precomputed = precomputed
            try:
                self._store_meta(part, ops)
            finally:
                self._pending_precomputed = None
            for r in edges:
                db.execute('INSERT INTO ca_edge VALUES(?,?,?,?,?,?,?,?)',
                           (part,tag(r['source']),tag(r['target']),tag(r['type']),tag(r['id']),tag(r.get('certainty')),
                            tag(compact(r.get('condition',[]))),tag(compact(r.get('scope',{})))))
        # Also populate reused partitions from databases written before these
        # auxiliary indexes existed. The partition digest includes entity spans.
        if old and ops:
            try:
                if ('precomputed' not in locals()) or precomputed is None:
                    source_bytes_len = len(source.encode('utf8')) if source else 0
                    large_meta = bool(local_meta is not None and source_bytes_len >= (768 << 10))
                    precomputed = None
                    if large_meta:
                        from .local_flow import LOCAL_OPMETA_MIN_BYTES
                        if source_bytes_len >= LOCAL_OPMETA_MIN_BYTES:
                            precomputed = [(op.get('id'), op.get('entity_id') or '', self._meta_record(op))
                                           for op in ops if op.get('id')]
                self._pending_precomputed = precomputed
                try:
                    self._store_meta(part, ops)
                finally:
                    self._pending_precomputed = None
            except Exception:
                pass
        if '/' in path and any(e['kind']=='file' for e in nodes):
            db.execute('INSERT OR IGNORE INTO ca_path_tail VALUES(?,?)',(path[::-1],part))
        for e in nodes:
            if e['kind']=='function':
                sp=e.get('span') or {}
                line=sp.get('start_line') or 1
                db.execute('INSERT OR IGNORE INTO ca_fn_span VALUES(?,?,?,?,?)',
                           (part,line,tag(e['id']),sp.get('end_line') or line,sp.get('end_col')))
        db.execute('INSERT INTO ca_files VALUES(?,?)',(self.version,part))
        db.execute('INSERT INTO ca_path_lookup VALUES(?,?,?)',(self.version,pid,part))
        if local_meta is not None:
            from .local_flow import write_metadata
            write_metadata(db, part, local_meta)
            if large_meta and precomputed is not None:
                from .local_flow import write_opmeta
                write_opmeta(db, part, path, precomputed)

    def _flush_meta_blocks(self, only_keys=None):
        all_blocks = getattr(self, "_meta_blocks", None) or {}
        if only_keys is None:
            blocks = dict(all_blocks)
            all_blocks.clear()
        else:
            blocks = {}
            for key in list(only_keys):
                if key in all_blocks:
                    blocks[key] = all_blocks.pop(key)
        if not blocks:
            return
        keys = list(blocks.keys())
        existing = {}
        try:
            for start in range(0, len(keys), 256):
                chunk = keys[start:start + 256]
                marks = ",".join("?" * len(chunk))
                for block, payload in self.db.execute(
                        "SELECT block,payload FROM ca_op_meta_blocks WHERE block IN (%s)" % marks,
                        chunk):
                    existing[int(block)] = payload
        except Exception:
            existing = {}
        writes = []
        for block in keys:
            contents = blocks[block]
            # A block holds metadata for up to 64 partitions and is global to the
            # database, while partitions are shared by many snapshots.  Merge
            # into the existing payload so publishing a new snapshot in the same
            # block cannot erase metadata still referenced by an older snapshot.
            merged = {}
            if block in existing:
                payload = existing[block]
                if payload is None:
                    raise ValueError(
                        "ca_op_meta_blocks corrupt at block %s; refusing overwrite" % block)
                try:
                    old = json.loads(zlib.decompress(payload).decode("utf8"))
                    if not isinstance(old, dict):
                        raise ValueError("metadata block payload is not an object")
                except ValueError as exc:
                    raise ValueError(
                        "ca_op_meta_blocks corrupt at block %s; refusing overwrite" % block) from exc
                except (TypeError, zlib.error) as exc:
                    raise ValueError(
                        "ca_op_meta_blocks corrupt at block %s; refusing overwrite" % block) from exc
                for part, records in old.items():
                    merged[str(part)] = records
            for part, records in contents.items():
                prior = merged.get(str(part))
                if prior is not None and prior != records:
                    raise ValueError(
                        "ca_op_meta_blocks metadata conflict at block %s part %s; refusing overwrite"
                        % (block, part))
                merged[str(part)] = records
            payload = zlib.compress(json.dumps(merged, ensure_ascii=False,
                                               separators=(",", ":")).encode("utf8"), 6)
            writes.append((block, payload))
        if writes:
            self.db.executemany(
                "INSERT OR REPLACE INTO ca_op_meta_blocks(block,payload) VALUES(?,?)", writes)
        if not all_blocks:
            self._meta_buffered_bytes = 0

    def finish(self,version):
        v = self.version
        self._flush_meta_blocks()
        self.db.execute('''INSERT INTO ca_cluster SELECT ?,subject,kind,shape,identity,count(*),min(op)
            FROM ca_files f CROSS JOIN ca_use u INDEXED BY ca_part_use ON u.part=f.part WHERE f.sid=?
            GROUP BY subject,kind,shape,identity''',(v,v))
        self.db.execute('''INSERT INTO ca_counts SELECT ?,subject,m.module,kind,count(*) FROM ca_files f
            CROSS JOIN ca_use u INDEXED BY ca_part_use ON u.part=f.part CROSS JOIN ca_modules m ON m.part=u.part
            WHERE f.sid=? GROUP BY subject,m.module,kind''',(v,v))
        self.db.execute('INSERT OR IGNORE INTO ca_extras VALUES(?)',(v,))
        self.db.execute('INSERT INTO ca_ready VALUES(?,?)',(self.sid,version))
        self.intern.cache_clear()


def publish_full(db, raw, version, local_meta=None):
    writer = Writer(db,raw['id'])
    paths = {e['id']:e.get('path') or '' for e in raw.get('entities',())}
    nodes,ops,edges = defaultdict(list),defaultdict(list),defaultdict(list)
    for e in raw.get('entities',()):
        nodes[paths[e['id']]].append(e)
    for o in raw.get('operations',()):
        paths[o['id']] = o.get('path') or ''
        ops[paths[o['id']]].append(o)
    for r in raw.get('relations',()):
        edges[paths.get(r['source'],'')].append(r)
    sources = {f['path']:f for f in raw.get('files',())}
    local_by_path = local_meta if isinstance(local_meta, dict) else {}
    for path in sorted(set(nodes)|set(ops)|set(edges)|set(sources)):
        writer.add(path,sources.get(path,{}).get('content') or '',nodes[path],ops[path],edges[path],
                   local_meta=local_by_path.get(path))
    writer.finish(version)
