import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codeatlas import query_api, snapshot_pages
from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store


class Relational(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root/'data'/'db.sqlite3', self.root)

    def test_stateless_ranking_and_owner_isolation(self):
        for name in ['Account', 'Player']:
            (self.root/(name+'.cs')).write_text(
                'class '+name+' { int hp; void adjust(int d){ hp = hp - d; } }')
        snap = build_snapshot(self.root)
        self.store.save_snapshot(snap)
        key = 'field:Player.cs:Player.hp'
        query = self.store.query_indexed
        for opts in [dict(anchor_path='Player.cs'), dict(expected_type='Player'),
                     dict(anchor_entity='fn:Player.cs:Player.adjust')]:
            out = query('compare', 'hp', kind='write', **opts)
            self.assertEqual(out['rows'][0]['id'],key)
            self.assertEqual(len(out['rows']),2)
            for row in out['rows']:
                group, = row['groups']
                self.assertEqual(group['count'],1)
                self.assertEqual(group['example']['path'],row['path'])
            self.assertEqual(query('locate','hp')['rows'][0]['owner_type'],'Account')
        self.assertEqual(query('trace', key,kind='read')['rows'][0]['counts'],
                         [{'module':'.','kind':'read','n':1}])

    def test_rare_shape_first_and_drilldown(self):
        # Stress the SQL projection separately from language extraction.
        from codeatlas import relational
        snap = build_snapshot(self.root, snapshot_id='many')
        self.store.save_snapshot(snap)
        data = dict(id='many',entities=[dict(id='field:t:Unit.x',name='x',kind='field',owner_type='Unit')],
                    operations=[dict(id='op:t:'+str(i),kind='write',field_entity='field:t:Unit.x',
                                     path='core/special.js' if i==7890 else 'core/a.js',line=i+1,col=1,
                                     source=f'a{i}.x = '+('min(d, 1)' if i==4321 else f'd * {i}'))
                                for i in range(10000)])
        with self.store.tx() as db:
            for table in ('ca_ready','ca_detail','ca_support'):
                db.execute('DELETE FROM '+table+' WHERE sid=?',('many',))
            relational.publish(db,data)
        q = self.store.query_indexed
        one = q('compare','x',limit=1)['rows'][0]
        self.assertTrue(one['more_groups'])
        self.assertEqual(one['groups'][0]['example']['line'],4322)
        first,second = q('compare','x')['rows'][0]['groups']
        self.assertEqual((first['count'],second['count']),(1,9999))
        hits=q('trace','x',shape=first['example']['shape'],kind='write',module='core')['rows'][0]
        self.assertEqual(hits['operations'],[first['example']])
        close = q('trace','x',anchor_path='core/special.js',limit=1)['rows'][0]
        self.assertEqual(close['operations'][0]['line'],7891)
        self.assertNotEqual(q('trace','x',limit=1)['rows'][0]['operations'][0]['line'],7891)

    def test_reopen_no_snapshot_and_original_inspect(self):
        snap = build_snapshot(Path(__file__).resolve().parents[1]/'examples'/'health')
        self.store.save_snapshot(snap)
        sid=snap['id']
        with patch.object(Store,'get_snapshot_raw',side_effect=AssertionError), \
                patch.object(snapshot_pages,'decode',side_effect=AssertionError):
            reader = Store(self.store.path,self.root,read_only=True)
            for item in snap['entities']+snap['operations']:
                req=dict(v='ca-query-1',op='inspect',snapshot=sid,
                         args=dict(ids=[item['id']],parts=sorted(query_api.PARTS)))
                self.assertEqual(reader.query_request(req),query_api.execute_query(snap,req))
            for op in ('locate','inspect','trace','compare'):
                req=dict(v='ca-index-1',op=op,snapshot=sid,args=dict(target='field_18'))
                self.assertTrue(reader.query_request(req)['rows'])
                self.assertEqual(reader.query_request(req,{'permission':{'allow_ids':['x']}})['status'],'error')
            self.assertRaises(ValueError,Store(self.store.path,self.root,'other',read_only=True).query_indexed,
                              'locate','field_18',snapshot_id=sid)

    def test_failed_projection_preserves_current(self):
        self.store.save_snapshot(build_snapshot(self.root,snapshot_id='first'))
        with patch('codeatlas.relational.publish',side_effect=ValueError):
            self.assertRaises(ValueError,self.store.save_snapshot,build_snapshot(self.root,snapshot_id='next',seq=2))
        self.assertEqual(self.store.current_snapshot_id(),'first')
        self.assertIsNone(self.store.get_snapshot_row('next'))

    def test_stream_reuse_and_import_removal(self):
        lib=self.root/'lib.js'
        lib.write_text('export function loadBox(){return 5}')
        (self.root/'client.js').write_text('import {loadBox} from "./lib.js"; function use(){return loadBox()}')
        (self.root/'same.cs').write_text('class C { int n; void Set(int d){n=d;} }')
        first=self.store.publish_workspace(snapshot_id='one')
        same=self.store.publish_workspace(snapshot_id='two')
        self.assertEqual(same['rebuild']['reused_partitions'],4)
        lib.write_text('function loadBox(){return 7}')
        result=self.store.publish_workspace(snapshot_id='three')
        self.assertEqual(result['rebuild']['reused_partitions'],2)
        for sid,expected in [('one',1),('two',1),('three',0)]:
            rows=self.store.query_indexed('trace','loadBox',snapshot_id=sid)['rows']
            self.assertEqual(len(rows[0]['operations']),expected)
        self.assertEqual(first['stats']['operations'],self.store.get_snapshot_raw('one')['stats']['operations'])
        with self.store.read() as db:
            self.assertEqual(db.execute('select count(*) from ca_detail').fetchone()[0],0)
            self.assertEqual(db.execute('select count(*) from ca_partition').fetchone()[0],6)
        lib.write_text('function broken(')
        with self.assertRaises(SyntaxError):
            self.store.publish_workspace()
        self.assertEqual(self.store.current_snapshot_id(),'three')

    def test_tokens_and_peer(self):
        (self.root/'a.js').write_text('''function hurt(){}
class Unit {
 async _on_hurt_box_hurt(x){if(x) this.hp=x+1; await beep(x);}
 async onHurtBox(x){if(!x) this.hp=x+2; await beep(x); log(x);}
 hurtful(){return new Box(3)}
}''')
        sid=self.store.publish_workspace()['snapshot_id']
        q=self.store.query_indexed
        names=[r['name'] for r in q('locate','hurt')['rows']]
        self.assertEqual(names,['hurt','_on_hurt_box_hurt','onHurtBox','hurtful'])
        self.assertEqual([q('locate','hurt',offset=i,limit=1)['rows'][0]['name'] for i in range(4)],names)
        row,=self.store.query_request(dict(v='ca-index-1',snapshot=sid,op='compare',args=dict(
            target='Unit._on_hurt_box_hurt',peer_target='Unit.onHurtBox')))['rows']
        self.assertTrue(row['left_only_guards'] and row['right_only_guards'])
        self.assertTrue(any('await' in m['shape'] for m in row['shared']))
        self.assertTrue(any('log' in m['shape'] for m in row['right_only']))
        self.assertIn('new:Box',q('trace','hurtful')['rows'][0]['operations'][0]['shape'])
        with self.store.read() as db:
            plan=db.execute('EXPLAIN QUERY PLAN SELECT * FROM ca_token WHERE word>=? AND word<?',('hur','hus'))
            self.assertFalse(any('SCAN' in r[3] for r in plan))
