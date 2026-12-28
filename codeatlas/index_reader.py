"""Stateless local SQL reads over immutable partition membership."""
import json
import zlib
from functools import lru_cache, partial
from .peer_diff import compare_operations
from .partitions import lookup


class Reader:
    def __init__(self, db, sid):
        self.db=db
        self.sid=self.key(sid)
        # Bind only the connection, not the reader: a self-cycle would retain
        # decompressed source files until the next cyclic GC pass.
        self.text=lru_cache(1024)(partial(self._text,db))
        self.source=lru_cache(2)(partial(self._source,db))

    def key(self,value):
        return lookup(self.db,value) or -1

    @staticmethod
    def _text(db,key):
        return db.execute('SELECT value FROM ca_string WHERE id=?',(key,)).fetchone()[0] if key else None

    @staticmethod
    def _source(db,part):
        blob=db.execute('SELECT source FROM ca_partition WHERE id=?',(part,)).fetchone()[0]
        return zlib.decompress(blob).decode().splitlines()

    def path(self,part):
        return self.text(self.db.execute('SELECT path FROM ca_partition WHERE id=?',(part,)).fetchone()[0])

    def line(self,part,line):
        lines=self.source(part)
        return lines[line-1] if line and 0<line<=len(lines) else ''

    def active(self,table,where,args=(),suffix=''):
        # The left hand index narrows by symbol/site before testing membership.
        return self.db.execute(f'''SELECT t.* FROM {table} t CROSS JOIN ca_files f
            WHERE f.sid=? AND f.part=t.part AND {where} {suffix}''',(self.sid,*args))

    def node(self,eid):
        return self.active('ca_node','t.id=?',(eid,)).fetchone()

    def entity(self,row):
        obj={k:self.text(row[k]) for k in ('id','name','qualified','kind','summary')}
        return dict(obj,owner_type=self.text(row['owner']),language=self.text(row['lang']),
                    path=self.path(row['part']),line=row['line'],col=row['col'])

    def operation(self,oid):
        return self.active('ca_operation','t.id=?',(oid,)).fetchone()

    def site(self,row):
        obj={k:self.text(row[k]) for k in ('id','caller','kind','label','strength','shape')}
        return dict(obj,path=self.path(row['part']),line=row['line'],col=row['col'],
                    source_line=self.line(row['part'],row['line'])[:1024],
                    guards=json.loads(self.text(row['guards'])),slots=json.loads(self.text(row['slots'])))

    def edge_rows(self,eid):
        for col in ('src','dst'):
            yield from self.active('ca_edge',f't.{col}=?',(eid,))

    def edges(self,eid,offset,limit):
        from itertools import islice
        result=[]
        for r in islice(self.edge_rows(eid),offset,offset+limit+1):
            if len(result)==limit:
                return result,True
            peer=r['src'] if r['dst']==eid else r['dst']
            other=self.node(peer) or self.operation(peer)
            loc=dict(path=self.path(other['part']),line=other['line'],col=other['col']) if other else None
            result.append(dict(id=self.text(r['id']),src=self.text(r['src']),dst=self.text(r['dst']),
                               kind=self.text(r['kind']),certainty=self.text(r['certainty']),peer_location=loc,
                               guards=json.loads(self.text(r['guards'])),scope=json.loads(self.text(r['scope']))))
        return result,False

    def candidates(self,target,anchor,path,expected,expand):
        key=self.key(target)
        direct=self.node(key)
        if direct:
            yield direct,'exact id'
            return
        seen=set()
        preferred=[]
        if anchor:
            aid=self.key(anchor)
            base=self.node(aid)
            if not base:
                raise ValueError('unknown anchor_entity')
            path=path or self.path(base['part'])
            preferred.extend((r[0],'shared operation') for r in self.db.execute(
                'SELECT subject FROM ca_near WHERE sid=? AND anchor=? AND name=? LIMIT 32',(self.sid,aid,key)))
            from itertools import islice
            for e in islice(self.edge_rows(aid),32):
                preferred.append((e['dst'] if e['src']==aid else e['src'],'direct relation'))
        if path:
            r=self.db.execute('SELECT part FROM ca_path_lookup WHERE sid=? AND path=?',(self.sid,self.key(path))).fetchone()
            if r:
                preferred.extend((x[0],'same path') for x in self.db.execute(
                    'SELECT id FROM ca_node INDEXED BY ca_name WHERE name=? AND part=? LIMIT 32',(key,r[0])))
        owner=self.key(expected)
        if expected:
            preferred.extend((r['id'],'same declared type') for r in self.active('ca_node','t.name=? AND t.owner=?',(key,owner),'LIMIT 32'))
        targets=[]
        for eid,basis in preferred:
            r=self.node(eid)
            if r and key in (r['name'],r['qualified']) and eid not in seen:
                seen.add(eid)
                targets.append((r,basis))
        yield from sorted(targets,key=lambda v:v[0]['owner']!=owner)
        for col in ('name','qualified'):
            if key<0:
                break
            for r in self.active('ca_node',f't.{col}=?',(key,),'ORDER BY t.part,t.id'):
                if r['id'] not in seen:
                    seen.add(r['id'])
                    yield r,'exact '+col
        if expand:
            word=target.casefold()
            for r in self.active('ca_token','t.word>=? AND t.word<?',(word,word+'\U0010ffff'),'ORDER BY t.word,t.part,t.id'):
                if r['id'] not in seen:
                    seen.add(r['id'])
                    yield self.node(r['id']), 'token' if word==r['word'] else 'prefix'

    def function_ops(self,target):
        from itertools import islice
        matches=list(islice((r for r,_ in self.candidates(target,None,None,None,False)
                             if self.text(r['kind'])=='function'),2))
        if len(matches)!=1:
            raise ValueError('需要唯一的函数名称或实体 ID: '+target)
        fn=matches[0]
        rows=[]
        for r in self.active('ca_operation','t.caller=?',(fn['id'],),'ORDER BY t.part,t.line,t.col,t.id LIMIT 4097'):
            if len(rows)==4096:
                raise ValueError('函数超过 4096 操作，拒绝不完整对照')
            item=self.site(r)
            item['edges']=[]
            for edge in self.active('ca_edge','t.src=?',(r['id'],)):
                item['edges'].append(dict(kind=self.text(edge['kind']),certainty=self.text(edge['certainty']),
                    guards=json.loads(self.text(edge['guards'])),target_name=self.text(edge['dst'])))
            rows.append(item)
        return self.entity(fn),rows

    def read(self,op,target,anchor_entity,anchor_path,expected_type,limit,offset,detail_offset,kind,module,shape,peer_target):
        from itertools import islice
        if peer_target is not None:
            if op!='compare' or any((kind,module,shape,offset,detail_offset,anchor_entity,anchor_path,expected_type)):
                raise ValueError('双目标对照仅接受两个完整函数')
            left,a=self.function_ops(target)
            right,b=self.function_ops(peer_target)
            return [dict(left=left,right=right,**compare_operations(a,b))],False
        if op=='inspect':
            site=self.operation(self.key(target))
            if site:
                obj=self.site(site)
                obj['edges'],obj['more_edges']=self.edges(site['id'],detail_offset,limit)
                return [obj],False
        it=self.candidates(target,anchor_entity,anchor_path,expected_type,op=='locate')
        page=list(islice(it,offset,offset+limit+1))
        output=[]
        for ent,reason in page[:limit]:
            eid=ent['id']
            row=dict(self.entity(ent),matched_by=reason)
            output.append(row)
            if op=='locate':
                continue
            if op=='inspect':
                row['source_line']=self.line(ent['part'],ent['line'])[:1024]
                row['edges'],row['more_edges']=self.edges(eid,detail_offset,limit)
            where='sid=? AND subject=?'
            args=[self.sid,eid]
            if kind:
                where+=' AND kind=?'
                args.append(self.key(kind))
            if module:
                where+=' AND module=?'
                args.append(self.key(module))
            counts=self.db.execute('SELECT module,kind,n FROM ca_counts WHERE '+where+' ORDER BY module,kind LIMIT ? OFFSET ?',(*args,limit+1,detail_offset)).fetchall()
            row['counts']=[dict(module=self.text(c[0]),kind=self.text(c[1]),n=c[2]) for c in counts[:limit]]
            row['more_counts']=len(counts)>limit
            if op=='compare':
                if module or shape:
                    raise ValueError('use trace to drill down by module or shape')
                groups=self.db.execute('SELECT kind,n,example FROM ca_cluster WHERE '+where+' ORDER BY n,kind,shape,identity LIMIT ? OFFSET ?',(*args,limit+1,detail_offset)).fetchall()
                row['groups']=[dict(kind=self.text(g[0]),count=g[1],example=self.site(self.operation(g[2]))) for g in groups[:limit]]
                row['more_groups']=len(groups)>limit
                continue
            clause='t.subject=?'
            args=[eid]
            for col,value in [('kind',kind),('shape',shape)]:
                if value:
                    clause+=f' AND t.{col}=?'
                    args.append(self.key(value))
            if module:
                clause+=' AND EXISTS(SELECT 1 FROM ca_modules m WHERE m.part=t.part AND m.module=?)'
                args.append(self.key(module))
            priority={}
            if anchor_entity:
                for hit in self.active('ca_operation','t.caller=?',(self.key(anchor_entity),),'LIMIT 128'):
                    if self.active('ca_use',clause+' AND t.op=?',(*args,hit['id'])).fetchone():
                        priority[hit['id']]=None
            if anchor_path:
                part=self.db.execute('SELECT part FROM ca_path_lookup WHERE sid=? AND path=?',(self.sid,self.key(anchor_path))).fetchone()
                if part:
                    for hit in self.active('ca_use',clause+' AND t.part=?',(*args,part[0]),'LIMIT 32'):
                        priority[hit['op']]=None
            def ordered():
                yield from priority
                for hit in self.active('ca_use',clause,args,'ORDER BY t.part,t.kind,t.shape,t.identity,t.op'):
                    if hit['op'] not in priority:
                        yield hit['op']
            items=list(islice(ordered(),detail_offset,detail_offset+limit+1))
            row['operations']=[self.site(self.operation(i)) for i in items[:limit]]
            row['more_operations']=len(items)>limit
        return output,len(page)>limit
