import json
import unittest

from codeatlas.peer_diff import compare_operations


def op(line, shape='call:f($0)', guards=(), edges=(), **extra):
    return dict(kind='call', path='a.js', line=line, col=3, shape=shape,
                slots={'$0':'x'}, guards=list(guards), edges=list(edges)) | extra


class PeerComparison(unittest.TestCase):
    def test_duplicate_uses_match_individually(self):
        a = [op(1), op(1, col=10), op(3)]
        b = [op(2, guards=['extra']), op(3), op(4), op(5)]
        r = compare_operations(a, b)
        self.assertEqual(r['right_only'], [b[0]])
        self.assertEqual(r['right_only_guards'], ['extra'])
        self.assertEqual([p['left']['col'] for p in r['shared']], [3,10,3])
        self.assertEqual([p['right']['line'] for p in r['shared']], [3,4,5])
        self.assertFalse(r['shared_order_changed'])
        self.assertEqual(json.loads(json.dumps(r)), r)

    def test_slots_guards_and_edges(self):
        edge = dict(kind='MAY_CALL', certainty='candidate', guards=['q'], target_name='Class.f')
        a = op(1, guards=['a','a','b'], edges=[edge,edge])
        b = op(3, guards=['a','c'], edges=[edge,dict(edge, certainty='unknown')], slots={'$0':'obj'})
        row, = compare_operations([a],[b])['shared']
        self.assertEqual(row['shared_guards'],['a'])
        self.assertEqual(row['left_only_guards'],['a','b'])
        self.assertEqual(row['right_only_guards'],['c'])
        self.assertEqual(row['left_only_edges'],[edge])
        self.assertEqual(row['right_only_edges'],[dict(edge,certainty='unknown')])
        self.assertEqual(row['slot_differences'],[dict(slot='$0',left='x',right='obj')])

    def test_swapping_guards_is_not_erased_by_global_set(self):
        a = [op(1, 'x', ['q']), op(2, 'y', ['r'])]
        b = [op(3, 'x', ['r']), op(4, 'y', ['q'])]
        result = compare_operations(a,b)
        self.assertEqual(result['left_only_guards'],['q','r'])
        self.assertEqual(result['right_only_guards'],['r','q'])
        self.assertFalse(result['shared_order_changed'])
        self.assertTrue(compare_operations(a, reversed(a))['shared_order_changed'])
        c, = compare_operations([op(1,guards=['a','b'])],[op(1,guards=['b','a'])])['shared']
        self.assertTrue(c['guard_order_changed'])

    def test_unsupported_and_distinct_kinds_not_equated(self):
        a = [op(1,''),op(2)]
        b = [op(3,None),op(4,kind='write')]
        r = compare_operations(a,b)
        self.assertEqual((r['shared'], r['left_only'], r['right_only']), ([],a,b))
        self.assertEqual(r['counts']['unsupported_left'], 1)
        self.assertEqual(r['counts']['unsupported_right'], 1)
        self.assertEqual(compare_operations([],[])['shared'], [])
