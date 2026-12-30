"""Two-pass syntax publication. Source partitions are the immutable replay basis."""
import hashlib
import json
import tempfile
import uuid
import zlib
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace

from . import ANALYSIS_VERSION, RULES_VERSION, partitions
from . import coverage as coverage_mod
from .builder import SnapshotBuilder
from .frontends.syntax_cache import for_snapshot, _pack, _unpack
from .inventory import build_inventory, fingerprint
from .languages import SOURCE_SUFFIXES
from .pipeline import ProjectInputs, _file_record, _now_iso
from .syntax_index import declarations, link_syntax

FORMAT='ca-stream-1'


def stream(store, snapshot_id=None, label=None, include=None, config_path=None, allow_partial: bool = False):
    from .ir import ProgramModel
    from .relational import VERSION
    root=store.root.resolve()
    inv=build_inventory(root,include=include,config_path=config_path)
    entries=[x for x in inv['entries'] if x['selected']]
    if not entries or any(SOURCE_SUFFIXES.get(Path(e['path']).suffix.lower())
                          in (None,'python','c','ir') for e in entries):
        raise ValueError('流式发布只支持已注册的语法前端，其他输入请使用完整构建')
    if config_path or (root/'codeatlas.config.json').exists():
        cfg=json.loads((root/(config_path or 'codeatlas.config.json')).read_text())
        if any(k in cfg for k in ('assembly_manifest','ownership_files','ownership_manifests')):
            raise ValueError('外部制品或归属清单请使用完整构建')
    symbols=tuple(defaultdict(list) for _ in range(3))
    catalog={}
    function_ids={}
    languages=set()
    digest=hashlib.sha256()
    size=0
    parse_errors=0
    parse_failures={}
    with tempfile.TemporaryFile() as spool:
        for e in entries:
            path=e['path']
            if (root/path).resolve().relative_to(root).as_posix()!=path:
                raise ValueError('noncanonical source path')
            lang=SOURCE_SUFFIXES[Path(path).suffix.lower()]
            rec=_file_record(root,path,lang,'source')
            if rec['hash']!=e['hash']:
                raise ValueError('source changed: '+path)
            digest.update(f"{path}:{rec['hash']}\n".encode())
            size+=rec['size']
            languages.add(lang)
            try:
                p=for_snapshot(rec,None,False)
            except SyntaxError as exc:
                if not allow_partial:
                    raise
                parse_errors+=1
                line=getattr(exc,'lineno',None) or 1
                parse_failures[path]={'stage':'parse','code':'syntax_error','line':line,
                                      'end_line':line,'message':str(exc)[:512]}
                p=ProgramModel(path,lang,'syntax',source_hash=rec['hash'],
                               extra={'syntax':{}, 'syntax_state':'failed'},imports=[])
            if p.domain!='syntax':
                raise ValueError(f'{path} 不属于 syntax 域，请使用完整构建')
            partial = p.extra.get('syntax_state')=='partial' or any(
                isinstance(d,dict) and d.get('stage') in ('parse','recovery') and d.get('recoverable')
                for d in (p.diagnostics or []))
            if partial and not allow_partial:
                gap = (p.extra.get('syntax_gaps') or [{}])[0]
                line = gap.get('line') or gap.get('start_line') or 1
                raise SyntaxError(f"{path}:{line}: recovered syntax errors require allow_partial=True",
                                  (path, line, gap.get('col') or 1, ''))
            for dest,src in zip(symbols,declarations({path:p})):
                for key,values in src.items():
                    dest[key].extend(values)
            catalog[path]=SimpleNamespace(path=path,language=lang,types=set(p.types),imports=p.imports,
                                          extra={k:p.extra.get(k,{}) for k in ('exports','reexports')})
            for key in p.functions:
                function_ids[path,key]=f'fn:{path}:{key}'
            spool.write((json.dumps(_pack(p),ensure_ascii=False,separators=(',',':'))+'\n').encode())
        spool.seek(0)
        digest.update(f'analysis={ANALYSIS_VERSION};rules={RULES_VERSION}'.encode())
        stats=Counter(files=len(entries),functions=len(function_ids),operations=0,relations=0,fields=0,claims=0,entities=0)
        dirs=set()
        selected_info={}
        with store.tx() as db:
            seq=db.execute('SELECT coalesce(max(seq),0)+1 FROM snapshots WHERE project_id=?',(store.project_id,)).fetchone()[0]
            parent=db.execute('SELECT current_snapshot_id FROM project_state WHERE project_id=?',(store.project_id,)).fetchone()[0]
            sid=snapshot_id or f'snap_{seq:06d}_{uuid.uuid4().hex[:8]}'
            now=_now_iso()
            meta=dict(id=sid,storage=FORMAT,version=ANALYSIS_VERSION,source_hash=digest.hexdigest(),seq=seq,
                      parent_id=parent,label=label,created_at=now)
            db.execute('INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (sid,store.project_id,seq,label,'published',parent,now,now,digest.hexdigest(),json.dumps(meta)))
            writer=partitions.Writer(db,sid)
            for entry in entries:
                p=_unpack(json.loads(spool.readline()))
                path=p.path
                rec=_file_record(root,path,p.language,'source')
                if path!=entry['path'] or rec['hash']!=entry['hash']:
                    raise ValueError('source changed during publication: '+path)
                link_syntax({path:p},catalog=catalog,symbols=symbols)
                inputs=ProjectInputs(root,root.name,'',root.name,{},file_records={path:rec},
                                     source_programs=[{'program':p}],diagnostics=list(p.diagnostics or []))
                b=SnapshotBuilder(inputs,snapshot_id=sid,seq=seq,label=label,parent_id=parent,created_at=now,published_at=now)
                b.cache=None
                b.fn_id_by_path_name=function_ids
                b._build_directories_and_files()
                b._analyze_sources()
                b._create_source_entities()
                b._build_source_operations()
                from .local_flow import analyze_program
                # A file with no source operations has no operation ID that
                # could ever request local flow evidence; skipping metadata
                # keeps zero-op 8MiB filler corpora at R2 build cost.
                local_meta = analyze_program(p, rec['content']) if b.operations else None
                entities=[e for e in b.entities if e['kind']!='directory']
                dirs.update(e['path'] for e in b.entities if e['kind']=='directory')
                edges=[r for r in b.relations if not r['target'].startswith('dir:')]
                stats.update(entities=len(entities),fields=sum(e['kind']=='field' for e in entities),
                             operations=len(b.operations),relations=len(edges))
                writer.add(path,rec['content'],entities,b.operations,edges,
                           local_meta=local_meta)
                failure=parse_failures.get(path)
                if failure:
                    fail={"stage":"parse","code":"syntax_error","path":path,
                          "start_line":failure.get("line",1),"end_line":failure.get("end_line",failure.get("line",1)),
                          "col":1,"end_col":1,"message":failure.get("message","syntax error")}
                else:
                    fail=None
                selected_info[path]=coverage_mod.file_info(
                    path,p.language,entities,b.operations,program=p,diagnostics=b.diagnostics,
                    failure=fail)
            # All references have been linked. Drop the project-wide lookup
            # tables before allocating the per-file coverage report.
            catalog.clear()
            function_ids.clear()
            for table in symbols:
                table.clear()
            for directory in sorted(dirs):
                key='dir:'+directory
                e=dict(id=key,kind='directory',path=directory,name=directory.split('/')[-1],qualified_name=directory)
                edges=[]
                if directory!='.':
                    parent_dir='dir:'+(directory.rpartition('/')[0] or '.')
                    edges=[dict(id='rel:directory:'+directory,type='CONTAINS',source=parent_dir,target=key,certainty='proved')]
                writer.add(directory,'',[e],[],edges)
                stats.update(entities=1,relations=len(edges))
            writer.finish(VERSION)
            for e in entries:
                if fingerprint(root/e['path'])[0]!=e['hash']:
                    raise ValueError('source changed before commit: '+e['path'])
            coverage_doc=coverage_mod.assemble_coverage(inv,selected_info)
            coverage_mod.persist_coverage(db,sid,coverage_doc)
            cov_summary=coverage_doc['summary']
            summary=dict(stats=dict(stats,languages=sorted(languages),parse_errors=parse_errors,
                                    partial_files=cov_summary['partial'],failed_files=cov_summary['failed']),
                         rebuild=dict(mode='stream',source_bytes=size,reused_partitions=writer.reused,parse_errors=parse_errors),
                         coverage=cov_summary)
            db.execute('INSERT INTO snapshot_headers VALUES(?,?)',(sid,json.dumps(summary)))
            db.execute('UPDATE project_state SET current_snapshot_id=?,updated_at=? WHERE project_id=?',(sid,now,store.project_id))
            return dict(snapshot_id=sid,**summary)


def replay(db,meta):
    """Explicit legacy export only. Never invoked by indexed reads."""
    from .pipeline import build_snapshot
    if meta['version']!=ANALYSIS_VERSION:
        raise ValueError('streamed snapshot needs its original analysis version')
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp).resolve()
        files=[]
        from .partitions import lookup
        for name,blob,part_id in db.execute('''SELECT path.value,p.source,p.id FROM ca_files f JOIN ca_partition p ON f.part=p.id
                 JOIN ca_string path ON path.id=p.path WHERE f.sid=?''',(lookup(db,meta['id']),)):
            if Path(name).suffix.lower() not in SOURCE_SUFFIXES:
                continue
            path=(root/name).resolve()
            if root not in path.parents:
                raise ValueError('invalid source path')
            path.parent.mkdir(parents=True,exist_ok=True)
            if blob is None:
                from .source_blocks import reconstruct_source
                path.write_bytes(reconstruct_source(db, part_id).encode('utf8'))
            else:
                path.write_bytes(zlib.decompress(blob))
            files.append(name)
        snap=build_snapshot(root,include=sorted(files),snapshot_id=meta['id'],seq=meta['seq'],
                            label=meta['label'],parent_id=meta['parent_id'],created_at=meta['created_at'])
        if snap['source_hash']!=meta['source_hash']:
            raise ValueError('stream replay source mismatch')
        return snap
