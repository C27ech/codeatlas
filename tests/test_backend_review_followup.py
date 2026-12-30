"""Regression cases for the second independent backend review."""
import json
import tempfile
import unittest
from pathlib import Path

from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store


class BackendFollowupTests(unittest.TestCase):
    def test_python_structure_preserves_collector_policy(self):
        import gc
        from unittest.mock import patch
        from codeatlas import python_structure as ps

        original = gc.isenabled()
        self.addCleanup(gc.enable if original else gc.disable)
        src = '# padding\n' * 500 + 'def f(): return g()\n'
        for enabled in (True, False):
            (gc.enable if enabled else gc.disable)()
            self.assertTrue(ps.analyze_file('a.py', src)['ok'])
            self.assertEqual(gc.isenabled(), enabled)
            with self.assertRaises(SyntaxError):
                ps._host_structure('a.py', src + 'if :', 502)
            self.assertEqual(gc.isenabled(), enabled)
            with patch.object(ps, '_analyze_tree', side_effect=RuntimeError('walk failed')):
                with self.assertRaises(RuntimeError):
                    ps._host_structure('a.py', src, 501)
            self.assertEqual(gc.isenabled(), enabled)
        gc.enable()
        with patch.object(ps.threading, 'active_count', return_value=2), patch.object(ps.gc, 'disable') as stop:
            self.assertTrue(ps.analyze_file('a.py', src)['ok'])
            stop.assert_not_called()

    def test_evidence_flow_matches_full_parse_without_building_ir_bodies(self):
        from unittest.mock import patch
        from codeatlas.frontends import flow_facts, tree_frontend as tree
        for lang, path, src in [
            ('javascript', 'a.js', '''class Box { change(ok, x) {
                let y = x + 2; const inc = () => { y++; };
                if (ok && check(y)) this.amount = y; inc(); } }'''),
            ('csharp', 'a.cs', '''class Box { int amount; void Change(bool ok, int x) {
                int y = x + 2; if (ok || Check(y)) this.amount = y; } }'''),
        ]:
            with self.subTest(lang=lang):
                full = tree.parse(src, path, lang).extra['flows']
                with patch.object(tree, '_stmts', side_effect=AssertionError('built IR')), \
                     patch.object(tree, 'link_syntax', side_effect=AssertionError('linked IR')):
                    self.assertEqual(flow_facts.flows_for_source(src, path, lang), full)

    def publish(self, files):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name) / 'src'
        root.mkdir()
        for name, text in files.items():
            (root / name).write_text(text, encoding='utf8')
        db = root.parent / 'db'
        store = Store(db, root)
        if any(p.endswith(('.c', '.py')) for p in files):
            store.save_snapshot(build_snapshot(root))
        else:
            store.publish_workspace()
        return Store(db, root, read_only=True)

    def source_of_write(self, ro, name):
        ops = ro.query_indexed('trace', name, evidence=True)['rows'][0]['operations']
        writes = [op for op in ops if op['kind'] == 'write' and
                  op['evidence']['target']['text'].endswith('out_val')]
        self.assertEqual(len(writes), 1)
        op = writes[0]
        ev = op['evidence']
        self.assertEqual(ro.query_indexed('inspect', op['id'], evidence=True)['rows'][0]['evidence'], ev)
        return ev['inputs'][0]['origin']

    def test_condition_reassignment_across_five_languages(self):
        for ext in ('js', 'cs', 'c', 'py', 'gd'):
            for mode in ('stable', 'invert', 'overwrite'):
                with self.subTest(ext=ext, mode=mode):
                    if ext in ('py', 'gd'):
                        py = ext == 'py'
                        header = ('class Gauge:\n    out_val = 0\n    def apply(self, ready):\n' if py else
                                  'class_name Gauge\nvar out_val: int = 0\nfunc apply(ready: bool) -> void:\n')
                        change = {'stable': '', 'invert': 'ready = not ready',
                                  'overwrite': 'ready = True' if py else 'ready = true'}[mode]
                        body = [('' if py else 'var ') + 'z = 13', 'if ready:', '    z = 92',
                                change, 'if ready:', '    self.out_val = z']
                        src = header + ''.join(('        ' if py else '    ') + s + '\n' for s in body if s)
                    else:
                        header = {'c': 'typedef struct { unsigned out_val; } Box;\nvoid apply(Box *p, unsigned ready) {',
                                  'js': 'class Box { out_val=0;\napply(ready) {',
                                  'cs': 'class Box { int out_val;\npublic void apply(bool ready) {'}[ext]
                        change = {'stable': '', 'invert': 'ready = !ready;',
                                  'overwrite': 'ready = 1;' if ext == 'c' else 'ready = true;'}[mode]
                        src = (header + '\n' + {'c':'unsigned', 'js':'let', 'cs':'int'}[ext] +
                               ' z=13;\nif (ready) { z=92; }\n' + change +
                               '\nif (ready) { ' + ('p->' if ext=='c' else 'this.') +
                               'out_val=z; }\n}' + ('' if ext=='c' else '}'))
                    origin = self.source_of_write(self.publish({'box.'+ext:src}), 'apply')
                    if mode == 'overwrite':
                        self.assertTrue(origin['multi_source'])
                        self.assertEqual({s['value'] for s in origin['sources']}, {'13','92'})
                    else:
                        self.assertFalse(origin['multi_source'])
                        self.assertEqual(origin['text'], '13' if mode=='invert' else '92')

    def test_literals_short_circuit_and_inline_inversion(self):
        for ext in ('js', 'cs'):
            for name, body in (
                    ('literal', 'if (word == "a b") { z=92; }\nif (word == "ab") { this.out_val=z; }'),
                    ('short', ('let' if ext=='js' else 'bool') +
                     ' c = ready && ((z = 92) > 0);\nthis.out_val=z;'),
                    ('inline', 'if (ready) { z=92; } ready=!ready; if (ready) { this.out_val=z; }')):
                with self.subTest(ext=ext, name=name):
                    src = ('class Box { out_val=0; apply(ready,word){ let ' if ext=='js' else
                           'class Box { int out_val; public void apply(bool ready, string word){ int ')
                    src += 'z=13;\n' + body + '\n} }'
                    o = self.source_of_write(self.publish({'box.'+ext:src}), 'apply')
                    if name=='short':
                        self.assertTrue(o['multi_source'])
                    elif name=='inline':
                        self.assertEqual(o['text'],'13')
                        self.assertFalse(o['multi_source'])
                    else:
                        self.assertTrue(o['multi_source'] or o.get('text')=='13')

    def test_long_line_crossing_needle_and_regex_anchors(self):
        edge = 8 << 20
        src = '//FIRST' + 'x'*(edge-11) + 'EDGECASE and later\n//last\n'
        ro = self.publish({'long.js':src})
        for mode,needle,cols in [('literal','EDGECASE',[edge-3]),('regex','EDGE$',[]),
                                 ('regex','^CASE',[]),('regex','EDGECASE',[edge-3])]:
            with self.subTest(mode=mode,needle=needle):
                first=ro.search_indexed_text(needle,mode=mode)
                tail=ro.search_indexed_text(needle,mode=mode,cursor=first['next_cursor'])
                self.assertTrue(tail['complete'])
                self.assertEqual([h['col'] for h in first['hits']+tail['hits']],cols)
        expr = 'FIRST|EDGECASE|later'
        first = ro.search_indexed_text(expr, mode='regex')
        self.assertFalse(first['complete'])
        self.assertEqual([h['match'] for h in first['hits']], ['FIRST'])
        tail = ro.search_indexed_text(expr, mode='regex', cursor=first['next_cursor'])
        self.assertTrue(tail['complete'])
        self.assertEqual([h['match'] for h in tail['hits']], ['EDGECASE', 'later'])

    def test_dense_trace_never_silently_omits_evidence(self):
        ro = self.publish({f'unit{i}.js':f'class Tile{i} {{ x=0; paint(t) {{\n'+
                          'this.x = t + 2;\n'*24+'} }' for i in range(50)})
        def size(x):
            return len(json.dumps(x,ensure_ascii=False,separators=(',',':')).encode())
        result = ro.query_indexed('trace','paint',limit=50,evidence=True)
        self.assertLessEqual(size(result)-size(ro.query_indexed('trace','paint',limit=50)),131072)
        ops = [o for r in result['rows'] for o in r['operations']]
        self.assertEqual(len(ops),1200)
        self.assertTrue(any('inputs' in o.get('evidence',{}) for o in ops))
        for o in ops:
            ev=o.get('evidence',result.get('evidence_default',{}))
            self.assertTrue('inputs' in ev or ev.get('reason')=='evidence_budget')

    def test_logical_rhs_only_runs_on_required_branch(self):
        for ext in ('js', 'cs'):
            for op, taken in [('&&', True), ('||', False)]:
                with self.subTest(ext=ext, op=op):
                    header = ('class Gate { run(ok) { let b = ' if ext=='js' else
                              'class Gate { bool Test(){return true;} void run(bool ok) { bool b = ')
                    src = header + 'ok ' + op + ' this.Test(); } }'
                    ro = self.publish({'gate.'+ext: src})
                    ops = ro.query_indexed('trace','run',evidence=True)['rows'][0]['operations']
                    call = next(o for o in ops if o['kind']=='call')
                    guards = call['evidence']['conditions']
                    self.assertEqual([(g['text'],g['taken']) for g in guards],[('ok',taken)])

    def test_csharp_review_rejects_missing_or_reversed_rhs_guard(self):
        from scripts.check_backend import _cs_independent_truth, _op_match
        for op, taken in [('&&', True), ('||', False)]:
            with self.subTest(op=op), tempfile.TemporaryDirectory() as td:
                src = ('class Gate { bool Test(){return true;} void run(bool ok) { '
                       'bool b = ok ' + op + ' this.Test(); } }')
                (Path(td) / 'gate.cs').write_text(src, encoding='utf8')
                truth, = _cs_independent_truth(src)[1]
                self.assertEqual(truth['conditions'], [['ok', taken]])
                call, = build_snapshot(Path(td))['operations']
                self.assertTrue(_op_match(truth, call))
                self.assertFalse(_op_match(truth, dict(call, condition=[])))
                wrong = ['!(ok)'] if taken else ['ok']
                self.assertFalse(_op_match(truth, dict(call, condition=wrong)))

    def test_csharp_review_keeps_comments_and_quoted_spaces_in_guards(self):
        from scripts.check_backend import _cs_independent_truth, _op_match
        src = """class Gate {
    bool Test(){return true;}
    bool Run(bool ok, string label){
        return ok && // Don't discard the next condition.
            label == "a  b" && Test();
    }
}"""
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'gate.cs').write_text(src, encoding='utf8')
            truth, = _cs_independent_truth(src)[1]
            self.assertIn('"a  b"', truth['conditions'][0][0])
            call, = build_snapshot(Path(td))['operations']
            self.assertTrue(_op_match(truth, call))
            wrong = [s.replace('"a  b"', '"a b"') for s in call['condition']]
            self.assertFalse(_op_match(truth, dict(call, condition=wrong)))

    def test_field_initializer_is_not_a_method_entry_value(self):
        src = '''class Meter {
  state = 17;
  out_val = 0;
  change() { this.state = 63; }
  show() { this.out_val = this.state; }
}'''
        origin = self.source_of_write(self.publish({'m.js':src}), 'show')
        self.assertEqual(origin['value']['text'], '17')
        self.assertEqual(origin['value']['kind'], 'unknown')
        self.assertEqual(origin['value']['reason'], 'initializer_only')

    def test_literal_cursor_counts_utf8_and_does_not_reuse_a_matching_suffix(self):
        edge = 8 << 20
        line = '//'+'x'*(edge-7)+'龙ababab'
        ro = self.publish({'edge.js':line+'\n'})
        for needle in ('龙abab', 'abab'):
            with self.subTest(needle=needle):
                first = ro.search_indexed_text(needle)
                tail = ro.search_indexed_text(needle,cursor=first['next_cursor'])
                hits = first['hits']+tail['hits']
                self.assertEqual(len(hits),1)
                self.assertEqual(hits[0]['match_start'],line.index(needle))
                self.assertEqual(hits[0]['col'],line.encode().index(needle.encode())+1)

    def test_contextual_names_in_csharp_collection_initializers(self):
        from codeatlas.frontends import tree_frontend
        for name in ('param','field','method','property','type'):
            with self.subTest(name=name):
                source = ('class Output { object[] result; void use(object '+name+') {\n'
                          '  // 中文\n  result = [ '+name+' ];\n} }')
                unit = tree_frontend.parse(source,'output.cs','csharp')
                self.assertEqual(unit.extra['syntax_state'],'ok')
                writes = [s for fn in unit.extra['syntax'].values() for s in fn['sites']
                          if s['category']=='write']
                self.assertEqual([(w['line'],w['col'],w['source']) for w in writes],
                                 [(3,3,'result = [ '+name+' ]')])
                ro = self.publish({'output.cs':source})
                ops = ro.query_indexed('trace','use',evidence=True)['rows'][0]['operations']
                self.assertEqual(next(o for o in ops if o['kind']=='write')['evidence']['value']['text'],
                                 '[ '+name+' ]')

    def test_contextual_names_do_not_hide_unrelated_csharp_damage(self):
        from codeatlas.frontends import tree_frontend
        for bad in ('[return]', '[param, +]', '[param]; int y = '):
            src = 'class Safe { void Keep() {} }\nclass A { void Apply(object param){ object[] x; x = '+bad+'; } }'
            with self.subTest(bad=bad):
                p = tree_frontend.parse(src,'a.cs','csharp')
                self.assertEqual(p.extra['syntax_state'], 'partial')
                self.assertIn('Safe.Keep',p.functions)
