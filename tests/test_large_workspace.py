import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codeatlas import effect_views, source_pool
from codeatlas.build_cache import BuildCache
from codeatlas.pipeline import build_snapshot, canonical_snapshot
from codeatlas.preprocess import diff_preprocess
from codeatlas.proof_finalize import proof_material_digest
from codeatlas.query_api import _apply_permission
from codeatlas.search import search_snapshot
from codeatlas.store import Store
from scripts.benchmark_large_workspace import corpus


class LargeWorkspace(unittest.TestCase):
    def test_similarity_ties_preserve_input_orientation_and_group_caps(self):
        from types import SimpleNamespace
        from itertools import combinations
        from codeatlas.structure_builder import _Structure
        functions = [dict(id=str(i), kind='function', domain='int', result='x',
                          behavior_tags=['pure_candidate'], build_id='asm' if i%3 else None)
                     for i in reversed(range(120))]
        actual = _Structure(SimpleNamespace(entities=functions, operations=[])).similar_pairs()
        for group, count, builds in [('source',12,0), ('mixed',6,1), ('asm',6,2)]:
            expected = sorted((a['id'], b['id']) for a,b in combinations(functions,2)
                              if bool(a['build_id']) + bool(b['build_id']) == builds)[:count]
            self.assertEqual([(p['source'],p['target']) for p in actual if p['group']==group],expected)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root/'data'/'db.sqlite3', self.root)
        corpus(self.root, 6, 0)

    def test_cache_lookup_and_dependency_change(self):
        lib = self.root/'lib.js'
        lib.write_text('export function top(){return 7}')
        (self.root/'call.js').write_text('import {top} from "./lib.js"; function use(){return top()}')
        self.store.save_analysis_cache({'unused': {'text': 'long' * 10000}})
        with patch.object(BuildCache, '__iter__', side_effect=AssertionError('history scan')):
            with self.store.get_analysis_cache() as cache:
                first = build_snapshot(self.root, analysis_cache=cache)
                self.assertNotIn('unused', cache.entries)
                self.store.save_analysis_cache(cache, cache.entries)
            with self.store.get_analysis_cache() as cache:
                with patch('codeatlas.frontends.tree_frontend.parse', side_effect=AssertionError('reparsed')):
                    same = build_snapshot(self.root, mode='incremental', analysis_cache=cache)
                self.assertFalse(cache.entries)
                self.assertEqual(canonical_snapshot(first), canonical_snapshot(same))
                lib.write_text('function top(){return 7}')
                changed = build_snapshot(self.root, mode='incremental', analysis_cache=cache)
                self.assertEqual(canonical_snapshot(changed), canonical_snapshot(build_snapshot(self.root)))
                self.assertEqual([o['targets'] for o in changed['operations'] if o['path']=='call.js'], [[]])

    def test_paged_roundtrip_permissions_and_sources(self):
        with patch.object(effect_views,'SHARE_AFTER',0), patch.object(source_pool,'MEMORY_BYTES',0):
            s = build_snapshot(self.root)
            self.store.save_snapshot(s)
            (self.root/'H1.js').write_text('changed')
            r = self.store.get_snapshot_raw()
            self.assertEqual(json.loads(json.dumps(s)), json.loads(json.dumps(r)))
            self.assertFalse(diff_preprocess(s['preprocess'],r['preprocess'])['invalidated_subjects'])
            self.assertEqual(r['proof_binding']['material_digest'], proof_material_digest(r))
            altered = copy.deepcopy(r)
            altered['files'][0]['content']='changed'
            self.assertNotEqual(proof_material_digest(r), proof_material_digest(altered))
            self.assertTrue(search_snapshot(r,'"function limit"')['results'])
            _, prep, _ = _apply_permission(r,r['preprocess'],{'allow_paths':['H1.js']})
            field = 'field:H1.js:Hero.hp'
            view = prep['usage'][field]['open_effects']
            self.assertEqual(len(view),1)
            self.assertEqual(list(reversed(view)), list(view))
            self.assertIn('H1.js',view[0]['op'])
            self.assertEqual(len(r['preprocess']['usage'][field]['open_effects']),6)

    def test_corrupt_page_cannot_activate(self):
        with patch.object(effect_views,'SHARE_AFTER',0):
            first = build_snapshot(self.root, snapshot_id='a')
            self.store.save_snapshot(first)
            self.store.save_snapshot(build_snapshot(self.root,snapshot_id='b',seq=2))
        with self.store.tx() as db:
            header = json.loads(db.execute("select raw_json from snapshots where id='a'").fetchone()[0])
            db.execute('update snapshot_pages set payload=? where digest=?',(b'bad',header['manifest'][0]))
        self.assertRaises(ValueError,self.store.activate_snapshot,'a')
        self.assertEqual(self.store.current_snapshot_id(),'b')
        self.assertEqual(self.store.get_snapshot_raw()['id'],'b')
        self.assertEqual(len(self.store.list_snapshot_summaries()),2)

    def test_long_chain(self):
        from codeatlas.usage import upstream_chains
        reverse = {str(i):{str(i+1)} for i in range(3000)}
        chain, = upstream_chains('0', reverse)
        self.assertEqual(chain, list(map(str,range(3000,-1,-1))))
