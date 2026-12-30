"""Immutable SQL projection, written atomically with the snapshot. Never decodes snapshot pages."""
from __future__ import annotations

import json
import zlib

VERSION = 'ca-index-1'
from . import partitions
from .index_reader import Reader
SCHEMA = partitions.SCHEMA


def initialize(db):
    # Keep older tables readable by their original adapter; do not overwrite
    # snapshot JSON, version pointers or proof data during migration.
    if any(r[1]=='sid' for r in db.execute('PRAGMA table_info(ca_node)')):
        db.execute('BEGIN IMMEDIATE')
        try:
            for name in ('node','operation','edge','use','cluster','counts','near','ready','detail','open','support','line'):
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",('ca_'+name,)).fetchone():
                    db.execute(f'ALTER TABLE ca_{name} RENAME TO legacy_ca_{name}')
            # SQLite index names are database-global, even after ALTER TABLE.
            for idx in ('ca_name','ca_qualified','ca_type','ca_in','ca_owner','ca_support_lookup'):
                db.execute(f'DROP INDEX IF EXISTS {idx}')
            db.commit()
        except Exception:
            db.rollback()
            raise
    db.executescript(SCHEMA)


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def publish(db, raw, local_meta=None):
    from .coverage import persist_coverage
    partitions.publish_full(db,raw,VERSION,local_meta=local_meta)
    coverage = raw.get('coverage')
    if isinstance(coverage, dict) and coverage.get('version'):
        persist_coverage(db, raw['id'], coverage)
    _inspection_material(db,raw)


def _inspection_material(db,raw):
    """Per-subject records for the original inspect protocol, without F × C copies."""
    from collections import defaultdict
    from .snapshot_pages import _compact, FORMAT, read_block
    from .effect_views import open_call_table
    sid=raw['id']
    compact, shared=_compact(raw)
    prep=compact.get('preprocess') or {}
    checks=defaultdict(list)
    descriptor=json.loads(db.execute('SELECT raw_json FROM snapshots WHERE id=?',(sid,)).fetchone()[0])
    page_refs={}
    if descriptor.get('storage')==FORMAT and prep:
        manifest,_=read_block(db,descriptor['manifest'])
        sections=manifest[1]['preprocess'][1]
        for name in ('usage','packets','checks'):
            kind,pages=sections[name]
            for keys in (pages if kind!='value' else [pages]):
                data=read_block(db,keys)
                subjects={c['subject_id'] for c in data} if name=='checks' else data.keys()
                for key in subjects:
                    page_refs.setdefault(key,{}).setdefault(name,[]).append(keys)
    else:
        for check in prep.get('checks',[]):
            checks[check['subject_id']].append(check)
    if shared:
        db.executemany('INSERT INTO ca_open VALUES(?,?,?)',
                       ((sid,r[2],dump(r)) for r in open_call_table(raw['operations'])))
    def records():
        yield sid,'',dump({'coverage':prep.get('manifest',{}).get('coverage'),
                            'version':raw.get('analysis_version')})
        for e in raw.get('entities',[]):
            key=e['id']
            item={k:e.get(k) for k in ('id','name','qualified_name','span','path','kind','line','col')}
            if key in page_refs:
                yield sid,key,dump(dict(entity=item,pages=page_refs[key],excluded=(shared or {}).get(key)))
            else:
                yield sid,key,dump(dict(entity=item,checks=checks[key],usage=prep.get('usage',{}).get(key),
                                         packet=prep.get('packets',{}).get(key),excluded=(shared or {}).get(key)))
        for o in raw.get('operations',[]):
            item={k:o.get(k) for k in ('id','kind','path','line','col','file_id','label','condition','callee_entity','targets')}
            yield sid,o['id'],dump({'operation':item})
    db.executemany('INSERT INTO ca_detail VALUES(?,?,?)',
                   ((s,k,zlib.compress(v.encode(),1) if len(v)>800 else v) for s,k,v in records()))
    graph=raw.get('proof_graph') or {}
    rev=graph.get('reverse',{})
    def support():
        if graph:
            yield sid,'','proof',dump({k:graph.get(k) for k in ('schema','digest','settlement')})
            for kind in ('assertions','groups','roots','legacy_dependencies'):
                for key, value in graph.get(kind,{}).items():
                    yield sid,key,kind,dump(value)
            for kind in ('subject_to_assertions','assertion_to_groups','subject_to_legacy_dependencies'):
                for key,value in rev.get(kind,{}).items():
                    if value:
                        yield sid,key,kind,dump(value)
        for item in (raw.get('storage_evidence') or {}).get('entries',[]):
            keys={item.get('entry_id')}
            keys.update(b.get('provider_op') for b in item.get('branches',[]))
            for key in keys-{None}:
                yield sid,key,'storage',dump(item)
    db.executemany('INSERT INTO ca_support VALUES(?,?,?,?)',support())


def query(db, project, sid, op, target, *, anchor_entity=None, anchor_path=None,
          expected_type=None, limit=12, offset=0, detail_offset=0, kind=None, module=None, shape=None,
          peer_target=None, context_lines: int = 0, evidence: bool = False):
    """Resolve a bounded page of identities, then read only their local evidence."""
    if op not in ('locate','inspect','trace','compare') or not isinstance(target,str) or not target:
        raise ValueError('invalid indexed operation or target')
    if type(context_lines) is not int or not 0 <= context_lines <= 3:
        raise ValueError('context_lines must be an integer in 0..3')
    if type(evidence) is not bool:
        raise ValueError('evidence must be a boolean')
    if evidence and op not in ('trace', 'inspect'):
        raise ValueError('evidence=True is only supported for trace and inspect')
    if (type(limit) is not int or not 1 <= limit <= 100 or
            any(type(x) is not int or not 0 <= x < 2**63 for x in (offset, detail_offset))):
        raise ValueError('limit must be 1..100 and offset nonnegative')
    for arg in (anchor_entity,anchor_path,expected_type,kind,module,shape,peer_target):
        if arg is not None and (not isinstance(arg,str) or not arg):
            raise ValueError('expected nonempty text filter')
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ca_files'").fetchone():
        raise ValueError('snapshot not indexed; rebuild before querying')
    ready = db.execute('''SELECT version FROM ca_ready JOIN snapshots ON snapshots.id=ca_ready.sid
                          WHERE sid=? AND project_id=?''',(sid,project)).fetchone()
    if not ready or ready[0] != VERSION:
        raise ValueError('snapshot not indexed; rebuild before querying')
    result = dict(snapshot=sid,version=VERSION,op=op,status='ok',rows=[],
                  coverage={'indexed':True,'closed':False},page={})

    reader = Reader(db,sid)
    reader.project_id = project
    rows,more=reader.read(op,target,anchor_entity,anchor_path,expected_type,limit,offset,
                                  detail_offset,kind,module,shape,peer_target,context_lines,evidence)
    result.update(rows=rows,page={'complete':not more,'next_offset':offset+limit if more else None})
    if getattr(reader, 'evidence_default', None):
        result['evidence_default'] = reader.evidence_default
    try:
        from .coverage import analysis_for_query
        result['coverage']['analysis'] = analysis_for_query(
            db, sid, project, op, target, rows, peer_target, reader)
    except Exception:
        # Coverage explanations must never break the existing query contract;
        # an unexpected failure degrades to an explicit unknown state.
        result['coverage']['analysis'] = {
            'state': 'unknown', 'scope': 'snapshot',
            'reason_codes': ['coverage_analysis_unavailable']}
    return result


def inspect_v1(db,project,req,envelope):
    """Load a slice for the original inspect renderer. No implicit full-read fallback."""
    from . import ANALYSIS_VERSION, query_api as api
    from .effect_views import attach_views
    sid=req['snapshot']
    def error(code,message):
        return api._err(None,code,message,req)
    bad=api.validate_request(req)
    if bad:
        return error('invalid_query',bad)
    if req.get('scope') or envelope:
        return error('unsupported','索引读取尚不支持此范围或权限约束，未执行。')
    def fetch(key):
        row=db.execute('''SELECT d.record FROM ca_detail d JOIN snapshots s ON d.sid=s.id
                          WHERE d.sid=? AND d.id=? AND s.project_id=?''',(sid,key,project)).fetchone()
        return json.loads(zlib.decompress(row[0]) if isinstance(row[0],bytes) else row[0]) if row else None
    header=fetch('')
    if not header or header['version']!=ANALYSIS_VERSION or not header['coverage']:
        return error('not_recorded','此版本未发布可用的查询索引，请重建。')
    parts=set(req['args']['parts'])
    ents,ops,rels={},{},{}
    prep=dict(usage={},checks=[],packets={},manifest=dict(coverage=header['coverage']))
    se={'entries':[],'by_entry':{}}
    snapshot={'id':sid,'storage_evidence':se}
    table=None
    from .index_reader import Reader
    reader=Reader(db,sid)
    def line(path,n):
        row=db.execute('SELECT part FROM ca_path_lookup WHERE sid=? AND path=?',(reader.sid,reader.key(path))).fetchone()
        return reader.line(row[0],n) if row else ''
    def support(key,tag):
        return [json.loads(r[0]) for r in db.execute(
            'SELECT record FROM ca_support WHERE sid=? AND subject=? AND kind=? ORDER BY rowid',(sid,key,tag))]
    for key in req['args']['ids']:
        val=fetch(key)
        if not val:
            return error('unresolved_id','inspect id 不存在：'+key)
        if 'operation' in val:
            ops[key]=val['operation']
            for edge in reader.edge_rows(reader.key(key)):
                rid=reader.text(edge['id'])
                rels[rid]=dict(id=rid,source=reader.text(edge['src']),target=reader.text(edge['dst']))
        else:
            ents[key]=val['entity']
            if 'pages' in val:
                from .snapshot_pages import read_block
                refs=val['pages']
                val.update(usage=None,packet=None,checks=[])
                if parts & {'context','support','effects','gaps'}:
                    for name,attr in [('usage','usage'),('packets','packet')]:
                        for keys in refs.get(name,[]):
                            val[attr]=read_block(db,keys)[key]
                    for keys in refs.get('checks',[]):
                        val['checks'].extend(c for c in read_block(db,keys) if c['subject_id']==key)
            if val['usage']:
                u=prep['usage'][key]=val['usage']
                if val['excluded'] is not None and parts & {'context','effects','gaps'}:
                    if table is None:
                        table=tuple(sorted((tuple(json.loads(r[0])) for r in db.execute(
                            'SELECT record FROM ca_open WHERE sid=?',(sid,))),key=lambda x:(x[0] or 0,x[1] or 0,x[2])))
                    attach_views(u,table,frozenset(val['excluded']),True)
            prep['checks'].extend(val['checks'])
            if val['packet']:
                prep['packets'][key]=val['packet']
        for item in support(key,'storage'):
            if item not in se['entries']:
                se['by_entry'].setdefault(item['entry_id'],[]).append(len(se['entries']))
                se['entries'].append(item)
    if 'support' in parts:
        class Rows(dict):
            def __init__(self,tag):
                self.tag=tag
            def get(self,key,default=None):
                if not dict.__contains__(self,key):
                    rows=support(key,self.tag)
                    if not rows:
                        return default
                    self[key]=rows[0]
                return self[key]
            def __contains__(self,key):
                return self.get(key) is not None
            def __bool__(self):
                return True
        roots=support('','proof')
        if roots:
            graph=snapshot['proof_graph']=roots[0]
            graph.update({k:Rows(k) for k in ('assertions','groups','roots','legacy_dependencies')})
            graph['reverse']={k:Rows(k) for k in ('subject_to_assertions','assertion_to_groups','subject_to_legacy_dependencies')}
    return api._inspect(snapshot,prep,req,ents,ops,rels,'default:'+api._query_hash(req),{}, {},line)
