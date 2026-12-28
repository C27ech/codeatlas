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
    def __init__(self, db, sid):
        self.db = db
        self.sid = sid
        self.intern = lru_cache(16384)(self._intern)
        self.version = self.intern(sid)
        self.reused = 0

    def _intern(self, value):
        if value is None:
            return None
        found = lookup(self.db,value)
        if found:
            return found
        return self.db.execute('INSERT INTO ca_string(fingerprint,value) VALUES(?,?)',(fingerprint(value),value)).lastrowid

    def add(self, path, source, nodes, ops, edges):
        db, tag = self.db, self.intern
        # Include resolved bindings, not just file bytes. A changed export can
        # invalidate a caller whose own text has not changed.
        h = hashlib.sha256(ANALYSIS_VERSION.encode())
        h.update(source.encode())
        for stream in (nodes, ops, edges):
            for row in stream:
                h.update(compact(row).encode())
        pid = tag(path)
        old = db.execute('SELECT id FROM ca_partition WHERE path=? AND digest=?',(pid,h.digest())).fetchone()
        if old:
            part = old[0]
            self.reused += 1
        else:
            part = db.execute('INSERT INTO ca_partition(path,digest,source) VALUES(?,?,?)',
                              (pid,h.digest(),zlib.compress(source.encode(),3))).lastrowid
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
            for r in edges:
                db.execute('INSERT INTO ca_edge VALUES(?,?,?,?,?,?,?,?)',
                           (part,tag(r['source']),tag(r['target']),tag(r['type']),tag(r['id']),tag(r.get('certainty')),
                            tag(compact(r.get('condition',[]))),tag(compact(r.get('scope',{})))))
        # Also populate reused partitions from databases written before these
        # auxiliary indexes existed. The partition digest includes entity spans.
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

    def finish(self,version):
        v = self.version
        self.db.execute('''INSERT INTO ca_cluster SELECT ?,subject,kind,shape,identity,count(*),min(op)
            FROM ca_files f CROSS JOIN ca_use u INDEXED BY ca_part_use ON u.part=f.part WHERE f.sid=?
            GROUP BY subject,kind,shape,identity''',(v,v))
        self.db.execute('''INSERT INTO ca_counts SELECT ?,subject,m.module,kind,count(*) FROM ca_files f
            CROSS JOIN ca_use u INDEXED BY ca_part_use ON u.part=f.part CROSS JOIN ca_modules m ON m.part=u.part
            WHERE f.sid=? GROUP BY subject,m.module,kind''',(v,v))
        for a,b in [('caller','subject'),('subject','caller')]:
            self.db.execute(f'''INSERT OR IGNORE INTO ca_near SELECT ?,x.{a},n.name,n.id FROM
                (SELECT o.caller,u.subject FROM ca_files f CROSS JOIN ca_use u INDEXED BY ca_part_use ON f.part=u.part
                 CROSS JOIN ca_operation o ON o.part=u.part AND o.id=u.op WHERE f.sid=? AND o.caller!=u.subject) x
                CROSS JOIN ca_node n ON n.id=x.{b} CROSS JOIN ca_files f2 ON f2.part=n.part AND f2.sid=?''',(v,v,v))
        self.db.execute('INSERT OR IGNORE INTO ca_extras VALUES(?)',(v,))
        self.db.execute('INSERT INTO ca_ready VALUES(?,?)',(self.sid,version))
        self.intern.cache_clear()


def publish_full(db, raw, version):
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
    for path in sorted(set(nodes)|set(ops)|set(edges)|set(sources)):
        writer.add(path,sources.get(path,{}).get('content') or '',nodes[path],ops[path],edges[path])
    writer.finish(version)
