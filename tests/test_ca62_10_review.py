import json
import tempfile
import unittest
from pathlib import Path
from codeatlas.pipeline import build_snapshot
from scripts.ca62_09_collector import collect


class CompositionTests(unittest.TestCase):
    def test_read_before_local_assignment(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'm.py').write_text('''def helper(x:int)->int: return 5
def late(x:int)->int:
    y=abs(-x)
    abs=1
    return y
def conditional(x:int,a:bool)->int:
    y=helper(x)
    if a: helper=3
    return y
def control(x:int)->int: return abs(-x)
''')
            s = build_snapshot(root)
            facts = {c['subject']: c['value'] for c in s['claims']
                     if c['predicate']=='normal_return' and c['strength']=='proved'}
            self.assertEqual(facts.get('fn:m.py:control'), 'abs(x)')
            for name in ('late','conditional'):
                self.assertNotIn('fn:m.py:'+name, facts)

    def test_prewrite_after_helper(self):
        source = '''from dataclasses import dataclass
@dataclass
class Tank:
    fuel:int
def prep(t:Tank,a:bool)->int:
    BODY
    return 1
def relay(t:Tank,a:bool)->int:
    return prep(t,a)
def charge(t:Tank,d:int,a:bool)->int:
    CALL(t,a)
    t.fuel=max(0,t.fuel-d)
    return t.fuel
'''
        rows, expected = [], {}
        for callee in ('prep','relay'):
            for body,old in [('if a: t.fuel=0', (10,0)), ('if a: t.fuel=0\n    else: t.fuel=-1',(-1,0)),
                             ('t.fuel=0',(0,0)), ('t.fuel=0\n    if a: d=1',(0,0))]:
                for a in (False,True):
                    rid=str(len(rows))
                    rows.append(dict(id=rid,source=source.replace('BODY',body).replace('CALL',callee),
                                     path='calc.py',entry='charge',params={'a':a,'d':1},before={'t.fuel':10}))
                    expected[rid]=old[a]
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'rows.jsonl'
            p.write_text(''.join(json.dumps(r)+'\n' for r in rows))
            answers,_=collect(p)
        self.assertEqual(len(answers),len(rows))
        for ans in answers:
            x=expected[ans['id']]
            y=max(0,x-1)
            got=ans['non_increasing'],ans['strict_decrease']
            self.assertEqual(got,(y<=x,y<x),rows[int(ans['id'])])

    def test_nested_contract_is_path_local(self):
        src = '''from dataclasses import dataclass
@dataclass
class Tank:
    fuel:int
def need(n:int)->int:
    """@pre n >= 0"""
    return n
def prep(d:int,a:bool)->int:
    if a: need(-d)
    return 1
def relay(d:int,a:bool)->int:
    return prep(d,a)
def charge(t:Tank,d:int,a:bool)->int:
    relay(d,a)
    t.fuel=max(0,t.fuel-d)
    return t.fuel
'''
        rows = [dict(id=str(i), source=src, path='calc.py', entry='charge',
                     params=dict(a=a,d=d),before={'t.fuel':10})
                for i,(a,d) in enumerate([(True,1),(False,1),(True,-1),(False,-1)])]
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'rows.jsonl'
            p.write_text(''.join(json.dumps(r)+'\n' for r in rows))
            answers,_=collect(p)
        self.assertEqual([(r['non_increasing'],r['strict_decrease']) for r in answers],
                         [(None,None),(True,True),(False,False),(False,False)])
