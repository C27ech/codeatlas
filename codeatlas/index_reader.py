"""Stateless local SQL reads over immutable partition membership."""
import json
import sqlite3
import zlib
from functools import lru_cache, partial
from itertools import islice
from .peer_diff import compare_operations, compare_containers
from .partitions import lookup


# Project the small peer record in the probe itself. In particular, none of
# the candidates require follow-up string, path or source queries.
_PEER_COLUMNS = """i.value AS id, nm.value AS name, q.value AS qualified,
                   ow.value AS owner_type, path.value AS path, n.line"""
_PEER_JOINS = """CROSS JOIN ca_partition p ON p.id=n.part
    CROSS JOIN ca_string path ON path.id=p.path
    CROSS JOIN ca_string i ON i.id=n.id
    CROSS JOIN ca_string nm ON nm.id=n.name
    CROSS JOIN ca_string q ON q.id=n.qualified
    CROSS JOIN ca_string ow ON ow.id=n.owner"""


class Reader:
    def __init__(self, db, sid):
        self.db=db
        self.sid=self.key(sid)
        self.extra_probes = 15
        self.names = {}
        # Bind only the connection, not the reader: a self-cycle would retain
        # decompressed source files until the next cyclic GC pass.
        self.text=lru_cache(1024)(partial(self._text,db))
        self.source=lru_cache(2)(partial(self._source,db))
        self.path=lru_cache(128)(partial(self._path,db))

    def key(self,value):
        return lookup(self.db,value) or -1

    @staticmethod
    def _text(db,key):
        return db.execute('SELECT value FROM ca_string WHERE id=?',(key,)).fetchone()[0] if key else None

    @staticmethod
    def _source(db,part):
        blob=db.execute('SELECT source FROM ca_partition WHERE id=?',(part,)).fetchone()[0]
        return zlib.decompress(blob).decode().splitlines()

    @staticmethod
    def _path(db,part):
        return db.execute('''SELECT s.value FROM ca_partition p
            JOIN ca_string s ON s.id=p.path WHERE p.id=?''',(part,)).fetchone()[0]

    def line(self,part,line):
        lines=self.source(part)
        return lines[line-1] if line and 0<line<=len(lines) else ''

    def add_context(self, obj, row, radius):
        if radius:
            lines = self.source(row['part'])
            line = row['line'] or 0
            obj['context'] = [dict(line=n, text=lines[n-1][:1024], is_target=n == line)
                              for n in range(max(1, line-radius), min(len(lines), line+radius)+1)]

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

    def require_extras(self):
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ca_extras'").fetchone() or not (
                self.db.execute('SELECT 1 FROM ca_extras WHERE sid=?',(self.sid,)).fetchone()):
            raise ValueError('该快照缺少函数范围或路径索引，请重新发布')

    def file_part(self, path):
        exact = self.db.execute('SELECT part FROM ca_path_lookup WHERE sid=? AND path=?',
                                (self.sid, self.key(path))).fetchone()
        if exact:
            return exact[0]
        self.require_extras()
        # Reverse the suffix so the whole lookup is a primary-key range.
        # '/' and '0' are consecutive, so this also enforces a path boundary.
        tail = path[::-1]
        hits = list(self.active('ca_path_tail', 't.tail>=? AND t.tail<?',
                                (tail+'/', tail+'0'), 'ORDER BY t.tail LIMIT 6'))
        if len(hits) > 1:
            raise ValueError(f'文件路径 {path!r} 不唯一，候选路径: ' +
                             ', '.join(r['tail'][::-1] for r in hits))
        return hits[0]['part'] if hits else None

    def functions_at(self, part, line):
        self.require_extras()
        rows = self.db.execute("""SELECT n.*, s.last, s.end_col FROM ca_fn_span s
            CROSS JOIN ca_node n ON n.id=s.id AND n.part=s.part
            WHERE s.part=? AND s.line<=? AND s.last>=?
            ORDER BY s.line DESC,n.col DESC,s.last,s.end_col,n.id""", (part,line,line))
        # Keep disjoint declarations on the same line ambiguous. Discard an
        # outer span only when it actually encloses another matching span.
        earliest_end = None
        for row in rows:
            end = (row['last'], row['end_col'] or 0)
            start = (row['line'], row['col'])
            if earliest_end and (earliest_end[0] < end or
                                 (earliest_end[0] == end and start < earliest_end[1])):
                continue
            earliest_end = end, start
            yield row, 'path:line'

    def candidates(self,target,anchor,path,expected,expand):
        key=self.key(target)
        direct=self.node(key)
        if direct:
            yield direct,'exact id'
            return
        seen=set()
        file, sep, symbol = target.rpartition('::')
        if sep:
            if not file or not symbol:
                raise ValueError('需要 path::symbol')
            part = self.file_part(file)
            if part is not None:
                symbol_id = self.key(symbol)
                for col in ('name', 'qualified'):
                    for row in self.db.execute(f'SELECT * FROM ca_node WHERE {col}=? AND part=? ORDER BY id',
                                               (symbol_id, part)):
                        if row['id'] not in seen:
                            seen.add(row['id'])
                            yield row, 'path::'+col
            return
        file, sep, number = target.rpartition(':')
        # Qualified overload keys can themselves end in "@line:column".
        if (file and number.isascii() and number.isdecimal()
                and not (key > 0 and any(self.active('ca_node', f't.{col}=?', (key,), 'LIMIT 1').fetchone()
                                         for col in ('name', 'qualified')))):
            if not 1 <= int(number) < 2**63:
                raise ValueError('无效的行号')
            part = self.file_part(file)
            if part is not None:
                yield from self.functions_at(part, int(number))
            return
        preferred=[]
        if anchor:
            aid=self.key(anchor)
            base=self.node(aid)
            if not base:
                raise ValueError('unknown anchor_entity')
            path=path or self.path(base['part'])
            preferred.extend((r[0],'shared operation') for r in self.db.execute(
                'SELECT subject FROM ca_near WHERE sid=? AND anchor=? AND name=? LIMIT 32',(self.sid,aid,key)))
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
            for r in self.db.execute('''SELECT n.*,t.word FROM ca_token t
                    CROSS JOIN ca_files f ON f.sid=? AND f.part=t.part
                    CROSS JOIN ca_node n ON n.id=t.id AND n.part=t.part
                    WHERE t.word>=? AND t.word<? ORDER BY t.word,t.part,t.id''',
                    (self.sid,word,word+'\U0010ffff')):
                if r['id'] not in seen:
                    seen.add(r['id'])
                    yield r, 'token' if word==r['word'] else 'prefix'

    def peers(self, fn, supplement):
        # Owner identity includes the declaring partition. Top-level functions
        # in separate files are distinct even when both owner strings are empty.
        sql = f"""SELECT {_PEER_COLUMNS}, n.part, n.owner FROM ca_node n INDEXED BY ca_name
            CROSS JOIN ca_files f ON f.sid=? AND f.part=n.part
            {_PEER_JOINS}
            WHERE n.name=? AND n.kind=?"""
        args = self.sid, fn['name'], fn['kind']
        owner = fn['part'], fn['owner']
        if args not in self.names:
            self.names[args] = self.db.execute(sql+' ORDER BY n.part,n.id LIMIT 6',args).fetchall()
        window = self.names[args]
        named = [r for r in window if (r['part'],r['owner']) != owner][:5]
        if len(named)<5 and len(window)==6:
            named = self.db.execute(sql+''' AND (n.part!=? OR n.owner!=?)
                                    ORDER BY n.part,n.id LIMIT 5''',args+owner)
            self.extra_probes = max(0,self.extra_probes-1)
        result = [self.peer_record(r,'same_method_name') for r in named]
        if not supplement or len(result)==5 or self.extra_probes < 2:
            return result

        # Share the fallback budget across the entire inspect page. Sample a
        # bounded window of local evidence before probing other partitions.
        self.extra_probes -= 1
        # Unshaped operations are intentionally clustered by operation ID.
        # A separate WRITES edge can still identify their field precisely.
        seeds = self.db.execute("""SELECT u.kind,u.shape,k.value AS kind_name,
                s.value AS shape_text, CASE WHEN u.identity!=u.op THEN u.identity
                    WHEN ek.value='WRITES' THEN e.dst END AS field
            FROM ca_use u CROSS JOIN ca_operation o ON o.id=u.op AND o.part=u.part
            CROSS JOIN ca_string k ON k.id=u.kind
            LEFT JOIN ca_string s ON s.id=u.shape
            LEFT JOIN ca_edge e ON e.src=u.op AND e.part=u.part AND u.identity=u.op AND k.value='write'
            LEFT JOIN ca_string ek ON ek.id=e.kind
            WHERE u.subject=? AND u.part=? AND o.caller=u.subject
            AND k.value IN ('write','call') LIMIT 32""", (fn['id'],fn['part']))
        fields, shapes = {}, {}
        for seed in seeds:
            if seed['kind_name']=='write' and seed['field']:
                fields[seed['field'],seed['kind']] = None
            if seed['shape_text']:
                shapes[seed['shape'],seed['kind']] = None
        seen = {r['id'] for r in result}
        for by_field, keys in ((True,fields),(False,shapes)):
            for key, kind in keys:
                if not self.extra_probes:
                    return result
                self.extra_probes -= 1
                if by_field:
                    source = """ca_use u CROSS JOIN ca_operation o ON o.id=u.op AND o.part=u.part"""
                    where = 'u.subject=? AND u.kind=?'
                else:
                    source = 'ca_operation o INDEXED BY ca_op_shape'
                    where = 'o.shape=? AND o.kind=?'
                # Include the original occurrence when testing rarity. A 17th
                # hit disqualifies a common shape, never rank a truncated set.
                try:
                    hits = self.db.execute(f"""SELECT {_PEER_COLUMNS}, n.id AS eid
                        FROM {source}
                        CROSS JOIN ca_files f ON f.sid=? AND f.part=o.part
                        CROSS JOIN ca_node n ON n.id=o.caller AND n.part=o.part
                        {_PEER_JOINS}
                        WHERE {where} AND n.kind=? LIMIT 17""",
                        (self.sid,key,kind,fn['kind'])).fetchall()
                except sqlite3.OperationalError as exc:
                    if 'no such index: ca_op_shape' not in str(exc):
                        raise
                    return result  # read-only database from before the shape index
                if not by_field and len(hits)>16:
                    continue
                for hit in hits:
                    if hit['eid']==fn['id'] or hit['id'] in seen:
                        continue
                    seen.add(hit['id'])
                    result.append(self.peer_record(hit,'shared_target_or_shape'))
                    if len(result)==5:
                        return result
        return result

    @staticmethod
    def peer_record(row, basis):
        return dict(id=row['id'],name=row['name'],qualified=row['qualified'],
                    owner_type=row['owner_type'],path=row['path'],line=row['line'],basis=basis)

    def compare_target(self, target):
        rows = (r for r, _ in self.candidates(target, None, None, None, False)
                if self.text(r['kind']) in ('function', 'type', 'file'))
        found = list(islice(rows, 6))
        if not found and '.' in target and '::' not in target and ':' not in target:
            part = self.file_part(target)
            if part is not None:
                row = self.node(self.key('file:'+self.path(part)))
                if row:
                    found.append(row)
        if len(found) != 1:
            message = f'需要唯一目标 {target!r}'
            if found:
                message += '；候选实体 ID: ' + ', '.join(self.text(r['id']) for r in found)
            raise ValueError(message)
        return found[0]

    def compare_pair(self, target, peer_target):
        left, right = self.compare_target(target), self.compare_target(peer_target)
        kind = self.text(left['kind'])
        if left['kind'] != right['kind']:
            raise ValueError('请同时指定两个函数、两个类型或两个文件')
        a, b = self.entity(left), self.entity(right)
        remaining = 4096

        def charge(count):
            nonlocal remaining
            remaining -= count
            if remaining < 0:
                raise ValueError('两侧总计超过 4096 操作，拒绝不完整对照')

        if kind == 'function':
            x = self.function_ops(left['id'], remaining)
            charge(len(x))
            y = self.function_ops(right['id'], remaining)
            return dict(mode='function_pair', left=a, right=b, **compare_operations(x,y))

        self.require_extras()

        def members(row):
            clause = 's.part=?'
            args = [row['part']]
            if kind == 'type':
                clause += ' AND n.owner=?'
                args.append(row['qualified'])
            # Count even unpaired and ambiguous members before opening any
            # source. Stop counting a long function as soon as it is over budget.
            for fn in self.db.execute(f"""SELECT n.*, (SELECT count(*) FROM
                    (SELECT 1 FROM ca_operation WHERE caller=n.id AND part=n.part LIMIT 4097)) AS ops
                    FROM ca_fn_span s CROSS JOIN ca_node n ON n.id=s.id AND n.part=s.part
                    WHERE {clause}""", args):
                charge(fn['ops'])
                yield self.entity(fn)

        return compare_containers(a, b, members(left), members(right),
                                  lambda fn: self.function_ops(self.key(fn['id'])))

    def function_ops(self, eid, budget=4096):
        rows=[]
        for r in self.active('ca_operation','t.caller=?',(eid,),
                             'ORDER BY t.part,t.line,t.col,t.id LIMIT 4097'):
            if len(rows)==budget:
                raise ValueError('两侧总计超过 4096 操作，拒绝不完整对照')
            item=self.site(r)
            item['edges']=[]
            for edge in self.active('ca_edge','t.src=?',(r['id'],)):
                item['edges'].append(dict(kind=self.text(edge['kind']),certainty=self.text(edge['certainty']),
                    guards=json.loads(self.text(edge['guards'])),target_name=self.text(edge['dst'])))
            rows.append(item)
        return rows

    def read(self,op,target,anchor_entity,anchor_path,expected_type,limit,offset,detail_offset,kind,module,shape,peer_target,context_lines=0):
        if peer_target is not None:
            if op!='compare' or any((kind,module,shape,offset,detail_offset,anchor_entity,anchor_path,expected_type)):
                raise ValueError('双目标对照不接受筛选、锚点或分页偏移')
            return [self.compare_pair(target,peer_target)],False
        if op=='inspect':
            site=self.operation(self.key(target))
            if site:
                obj=self.site(site)
                self.add_context(obj, site, context_lines)
                obj['edges'],obj['more_edges']=self.edges(site['id'],detail_offset,limit)
                return [obj],False
        it=self.candidates(target,anchor_entity,anchor_path,expected_type,op=='locate')
        page=list(islice(it,offset,offset+limit+1))
        output=[]
        for ent,reason in page[:limit]:
            eid=ent['id']
            row=dict(self.entity(ent),matched_by=reason)
            output.append(row)
            if op in ('locate','inspect') and row['kind']=='function':
                row['peers'] = self.peers(ent, op=='inspect')
            if op=='locate':
                continue
            if op=='inspect':
                row['source_line']=self.line(ent['part'],ent['line'])[:1024]
                self.add_context(row, ent, context_lines)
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
            row['operations']=[]
            for i in items[:limit]:
                hit = self.operation(i)
                obj = self.site(hit)
                if op=='trace':
                    self.add_context(obj, hit, context_lines)
                row['operations'].append(obj)
            row['more_operations']=len(items)>limit
        return output,len(page)>limit
