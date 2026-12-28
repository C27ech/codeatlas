"""Integration checks for the additive ca-index-1 reader contract."""
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codeatlas import languages, snapshot_pages, stream_build
from codeatlas.ir import FunctionModel, ProgramModel, Span
from codeatlas.index_reader import Reader
from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root/'data/db', self.root)
        self.reader = Store(self.store.path, self.root, read_only=True)
        self.query = self.reader.query_indexed

    def put(self, path, text):
        file = self.root/path
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text(text, encoding='utf-8')

    def one(self, op, target, **kw):
        row, = self.query(op, target, **kw)['rows']
        return row

    def pair(self, left, right, **kw):
        return self.one('compare', left, peer_target=right, **kw)


class IndexedReads(Workspace):
    def setUp(self):
        super().setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        for obj, name in [(Store, 'get_snapshot_raw'), (snapshot_pages, 'decode'),
                          (snapshot_pages, 'read_block')]:
            mock = stack.enter_context(patch.object(obj, name, side_effect=AssertionError(name)))
            self.addCleanup(mock.assert_not_called)

    def sample(self):
        self.put('src/lib/a.cs', '''class A {
 int hp;
 void Same(){}
 void Hit(int d) {
   if (d>0)
     hp=d;
 }
 void Run(){}
 void Run(int d){}
 void X(){hp=0;}
}''')
        self.put('b.cs', '''class B {
 int hp;
 void Same(){}
 void Hit(int d){ hp=d; }
 void Run(){}
 void Y(){}
}''')
        return self.store.publish_workspace()['snapshot_id']

    def test_path_targets_and_qualified_overload(self):
        self.sample()
        key = 'fn:src/lib/a.cs:A.Hit'
        for op in ('locate', 'inspect', 'trace', 'compare'):
            for target in (key,'A.Hit','src/lib/a.cs::Hit','lib/a.cs::A.Hit',
                           'a.cs::Hit','a.cs:4','src/lib/a.cs:6','a.cs:7'):
                self.assertEqual(self.one(op,target)['id'], key)
            self.assertFalse(self.query(op,'a.cs::Hi')['rows'])
            self.assertFalse(self.query(op,'a.cs:2')['rows'])
            self.assertFalse(self.query(op,'ib/a.cs:6')['rows'])
        self.assertRaises(ValueError,self.query,'inspect','a.cs:0')
        self.assertEqual(self.one('inspect','A.Run@9:2')['line'],9)
        self.assertEqual(self.pair('a.cs:6','b.cs::B.Hit'),self.pair(key,'B.Hit'))

    def test_nested_and_same_line_functions(self):
        self.put('nest.js', '''function outer(x){
 function inner(x){
   ping(x)
 }
 inner(x)
}
function a(){} function b(){}
''')
        self.store.publish_workspace()
        self.assertEqual(self.one('locate','nest.js:3')['qualified'],'outer.inner')
        self.assertEqual(self.one('locate','nest.js:5')['name'],'outer')
        self.assertRaisesRegex(ValueError,'fn:nest.js:',self.pair,'nest.js:7','outer')

    def test_exact_and_ambiguous_suffix_per_snapshot(self):
        self.put('one/a.js','function first(){}')
        before = self.store.publish_workspace()['snapshot_id']
        self.put('two/a.js','function second(){}')
        both = self.store.publish_workspace()['snapshot_id']
        self.put('a.js','function root(){}')
        self.store.publish_workspace()
        for target in ('a.js::first','a.js:1','a.js'):
            with self.assertRaises(ValueError) as err:
                self.pair(target,'first',snapshot_id=both)
            for path in ('one/a.js','two/a.js'):
                self.assertIn(path,str(err.exception))
        self.assertEqual(self.one('trace','a.js::first',snapshot_id=before)['path'],'one/a.js')
        self.assertEqual(self.one('inspect','a.js:1')['name'],'root')
        self.assertFalse(self.query('inspect','a.js::first')['rows'])

    def test_full_python_line_lookup(self):
        self.put('src/a.py','def plus(x):\n    y = x + 1\n    return y\n')
        self.store.save_snapshot(build_snapshot(self.root))
        self.assertEqual(self.one('locate','a.py:3')['id'],'fn:src/a.py:plus')

    def test_container_pair_and_function_compatibility(self):
        self.sample()
        pair = self.pair('A.Hit','B.Hit')
        self.assertEqual(pair['mode'],'function_pair')
        diff = {k:v for k,v in pair.items() if k not in ('left','right','mode')}
        self.assertEqual(set(diff),{'shared','left_only','right_only','counts','left_only_guards',
                                    'right_only_guards','shared_order_changed'})
        for a,b,kind in [('A','B','type'),('a.cs','b.cs','file'),('file:src/lib/a.cs','file:b.cs','file')]:
            result = self.pair(a,b)
            self.assertEqual(result['mode'],'container_pair')
            self.assertEqual(result['left']['kind'],kind)
            self.assertEqual(result['counts'],dict(paired=2,changed_pairs=1,identical_skeleton_pairs=1,
                left_only_functions=1,right_only_functions=1,ambiguous_functions=1))
            self.assertEqual(result['ambiguous_functions'],['Run'])
            self.assertEqual(result['left_only_functions'][0]['name'],'X')
            self.assertEqual(result['right_only_functions'][0]['name'],'Y')
            hit, same = result['paired_functions']
            self.assertEqual([hit['name'],same['name']],['Hit','Same'])
            self.assertTrue(hit['has_differences'])
            self.assertFalse(same['has_differences'])
            self.assertEqual(hit['diff'],diff)
            self.assertEqual(hit['left_function'],pair['left'])
        for a,b in [('A','b.cs'), ('Hit','A'), ('a.cs','A.Hit')]:
            self.assertRaises(ValueError,self.pair,a,b)

    def test_multiple_classes_in_same_file_and_slot_changes(self):
        self.put('a.js','class A { go(){ping(1)} } class B { go(){ping(2)} }')
        self.put('b.js','class C { go(){ping(1)} }')
        self.store.publish_workspace()
        diff = self.pair('A','B')['paired_functions'][0]
        self.assertTrue(diff['has_differences'])
        self.assertTrue(diff['diff']['shared'][0]['slot_differences'])
        self.assertEqual(self.pair('a.js','b.js')['ambiguous_functions'],['go'])

    def test_recoverable_ambiguity_and_peer_limit(self):
        for i in range(8):
            self.put(f'{i}.js',f'class C{i} {{ hit(){{}} }}')
        self.store.publish_workspace()
        for a,b in [('hit','C0.hit'),('C0.hit','hit')]:
            with self.assertRaises(ValueError) as err:
                self.pair(a,b)
            message = str(err.exception)
            self.assertEqual(message.count('fn:'),6)
            for i in range(6):
                self.assertIn(f'fn:{i}.js:C{i}.hit',message)
        rows = self.query('locate','hit',offset=1,limit=3)['rows']
        self.assertEqual(len(rows),3)
        for row in rows:
            self.assertEqual(len(row['peers']),5)
            self.assertNotIn(row['id'],{p['id'] for p in row['peers']})
            self.assertEqual(row['peers'],self.one('inspect',row['id'])['peers'])

    def test_context_and_request_validation(self):
        sid = self.sample()
        req = dict(v='ca-index-1',snapshot=sid,op='trace',args=dict(target='a.cs::Hit',context_lines=1))
        plain = self.one('trace','A.Hit')
        self.assertEqual(plain,self.one('trace','A.Hit',context_lines=0))
        self.assertTrue(all('context' not in op for op in plain['operations']))
        row, = self.reader.query_request(req)['rows']
        self.assertTrue(all('context' in op for op in row['operations']))
        write, = (op for op in row['operations'] if op['kind']=='write')
        self.assertEqual(write['context'],[
            dict(line=5,text='   if (d>0)',is_target=False),
            dict(line=6,text='     hp=d;',is_target=True),
            dict(line=7,text=' }',is_target=False)])
        self.assertEqual(self.one('inspect',write['id'],context_lines=1)['context'],write['context'])
        self.assertEqual([c['line'] for c in self.one('inspect','A',context_lines=3)['context']],[1,2,3,4])
        for invalid in (-1,4,1.0,True,None,'2'):
            self.assertRaisesRegex(ValueError,'context_lines',self.query,'inspect','A',context_lines=invalid)
            req['args']['context_lines'] = invalid
            self.assertEqual(self.reader.query_request(req)['status'],'error')

    def test_context_reuses_decompression_and_clamps_at_eof(self):
        self.put('a.js','//'+'界'*1500+'\nfunction run(){ a(); b(); c(); }')
        self.store.publish_workspace()
        for op in ('trace','inspect'):
            with patch.object(Reader,'_source',wraps=Reader._source) as source:
                row = self.one(op,'run',context_lines=3)
                source.assert_called_once()
            items = row['operations'] if op=='trace' else [row]
            for item in items:
                self.assertEqual([c['line'] for c in item['context']],[1,2])
                self.assertEqual(len(item['context'][0]['text']),1024)

    def test_peer_priority_field_identity_and_snapshot(self):
        before = self.sample()
        base = self.one('locate','A.Hit')
        self.assertEqual([p['name'] for p in base['peers']],['Hit'])
        peers = self.one('inspect','A.Hit')['peers']
        self.assertEqual(peers[0],base['peers'][0])
        self.assertEqual(peers[0]['basis'],'same_method_name')
        self.assertEqual(peers[1],dict(id='fn:src/lib/a.cs:A.X',name='X',qualified='A.X',
            owner_type='A',path='src/lib/a.cs',line=10,basis='shared_target_or_shape'))
        self.assertEqual([p['owner_type'] for p in self.one('locate','A.Run')['peers']],['B'])
        (self.root/'b.cs').unlink()
        self.store.publish_workspace()
        self.assertFalse(self.one('locate','A.Hit')['peers'])
        self.assertEqual(self.one('inspect','A.Hit',snapshot_id=before)['peers'],peers)

    def test_rare_shapes_and_sql_probe_bound(self):
        self.put('a.js','function alpha(){rare(1);' + ''.join(f'other{i}();' for i in range(40)) +
                 '} function beta(){rare(2)} ' + ''.join(f'function f{i}(){{common();}}' for i in range(17)))
        sid = self.store.publish_workspace()['snapshot_id']
        self.assertFalse(self.one('inspect','f0')['peers'])
        self.assertEqual(self.one('inspect','beta')['peers'][0]['name'],'alpha')
        self.assertFalse(self.one('locate','beta')['peers'])
        with self.reader.read() as db:
            reader = Reader(db,sid)
            fn = reader.node(reader.key('fn:a.js:alpha'))
            statements = []
            db.set_trace_callback(statements.append)
            reader.peers(fn,True)
            db.set_trace_callback(None)
            self.assertEqual(len(statements),16)
            for sql in statements:
                plan = [row[3] for row in db.execute('EXPLAIN QUERY PLAN '+sql)]
                self.assertFalse(any('SCAN' in step for step in plan), plan)

    def test_empty_shape_is_not_a_peer_but_known_field_is(self):
        self.put('x.js','''class Obj {
            copy(){this.n = {...this.base};}
            reset(){this.n = 4;}
            unrelated(){this.m = {...this.base};}
        }''')
        self.store.publish_workspace()
        row = self.one('inspect','copy')
        self.assertEqual([op['shape'] for op in row['operations'] if op['kind']=='write'],[''])
        self.assertEqual([peer['name'] for peer in row['peers']],['reset'])

    def test_legacy_database_retains_original_queries_and_upgrades_on_publish(self):
        self.sample()
        with self.store.tx() as db:
            db.execute('DROP INDEX ca_op_shape')
            for name in ('ca_path_tail','ca_extras','ca_fn_span'):
                db.execute('DROP TABLE '+name)
        self.assertEqual(self.one('inspect','A.Hit')['line'],4)
        self.assertEqual(self.pair('A.Hit','B.Hit')['mode'],'function_pair')
        self.assertRaisesRegex(ValueError,'重新发布',self.pair,'A','B')
        store = Store(self.store.path,self.root)
        self.assertGreater(store.publish_workspace()['rebuild']['reused_partitions'],0)
        self.assertEqual(self.one('locate','a.cs:5')['name'],'Hit')
        self.assertEqual(self.pair('A','B')['counts']['paired'],2)

    def test_pair_count_budget(self):
        for n in (64,65):
            for name in ('a','b'):
                self.put(name+'.js','\n'.join(f'function f{i}(){{}}' for i in range(n)))
            self.store.publish_workspace()
            if n==64:
                self.assertEqual(self.pair('a.js','b.js')['counts']['paired'],64)
            else:
                self.assertRaisesRegex(ValueError,'64',self.pair,'a.js','b.js')

    def test_operation_budget_includes_unpaired(self):
        self.put('a.js','function run(){'+'ping();'*2048+'}')
        self.put('b.js','function run(){'+'ping();'*2048+'} function extra(){ping()}')
        self.store.publish_workspace()
        self.assertRaisesRegex(ValueError,'4096',self.pair,'a.js','b.js')
        matched = self.pair('a.js::run','b.js::run')
        self.assertEqual(matched['counts']['shared'],2048)
        self.put('b.js','function run(){'+'ping();'*2049+'}')
        self.store.publish_workspace()
        self.assertRaisesRegex(ValueError,'4096',self.pair,'a.js::run','b.js::run')


class StreamDomains(Workspace):
    @staticmethod
    def parse(text, path, language):
        """A minimal unrelated grammar: function name followed by a condition."""
        name, test = text.splitlines()
        unit = ProgramModel(path, language, 'syntax')
        unit.functions[name] = FunctionModel(name, [], 'void', 'void', [], Span(end_line=2),
                                             'syntax', language)
        branch = dict(category='branch',kind='if',test=test,line=2,col=1,
                      op_key=name,guards=[],span=Span(2,1,2,len(test)+1).to_dict())
        unit.extra['syntax'] = {name:dict(name=name,parent='',locals={},sites=[branch])}
        return unit

    def test_registered_third_language_two_pass_and_explicit_replay(self):
        self.put('src/a.probe','start\nx > 0')
        self.put('src/b.probe','stop\nx < 0')

        def frontend(record, cache, reuse):
            self.assertEqual(record['language'],'probe')
            return self.parse(record['content'], record['path'], record['language'])

        with patch.dict(languages.SOURCE_SUFFIXES,{'.probe':'probe'}), \
                patch.dict(languages.ROLE_BY_SUFFIX,{'.probe':'source'}), \
                patch.object(stream_build,'for_snapshot',side_effect=frontend) as parse, \
                patch.object(stream_build,'_unpack',wraps=stream_build._unpack) as unpack, \
                patch('codeatlas.pipeline.parse_source',side_effect=self.parse):
            result = self.store.publish_workspace()
            self.assertEqual((parse.call_count,unpack.call_count),(2,2))
            self.assertEqual(result['stats']['languages'],['probe'])
            self.assertEqual(result['stats']['operations'],2)
            for path in (self.root/'src').iterdir():
                path.unlink()
            op, = self.one('trace','a.probe:2')['operations']
            self.assertEqual(op['source_line'],'x > 0')
            replay = self.reader.get_snapshot_raw(result['snapshot_id'])
            self.assertEqual({fn['id'] for fn in replay['entities'] if fn['kind']=='function'},
                             {'fn:src/a.probe:start','fn:src/b.probe:stop'})
            self.assertEqual(len(replay['operations']),2)

    def test_non_syntax_domain_does_not_publish(self):
        self.put('x.js','function ok(){}')
        first = self.store.publish_workspace()['snapshot_id']
        with patch.object(stream_build,'for_snapshot',return_value=ProgramModel('x.js','javascript','other')):
            self.assertRaisesRegex(ValueError,'syntax',self.store.publish_workspace)
        self.assertEqual(self.store.current_snapshot_id(),first)

    def test_reject_proof_inputs_and_external_manifests(self):
        self.put('lib.js','function ok(){}')
        for path,text in [('x.py','pass'),('x.c','int x;'),('x.json','{"version":1}'),('x.s','')]:
            self.put(path,text)
            self.assertRaisesRegex(ValueError,'完整构建',self.store.publish_workspace)
            (self.root/path).unlink()
        for key in ('assembly_manifest','ownership_files','ownership_manifests'):
            self.put('codeatlas.config.json',json.dumps({key:['meta.txt']}))
            self.assertRaisesRegex(ValueError,'完整构建',self.store.publish_workspace)
        self.assertIsNone(self.store.current_snapshot_id())
