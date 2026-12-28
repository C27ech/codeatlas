import unittest

from codeatlas.skeleton import skeleton


def write(source):
    return skeleton(dict(kind='write', source=source))


class SkeletonTests(unittest.TestCase):
    def test_source_and_engine_share_structure(self):
        shape, slots = write('this.hp = ((this.hp) * 1.5);')
        self.assertTrue(shape)
        self.assertEqual(slots, {'$0': 'this', '@0': 'hp', '#0': '1.5'})
        self.assertEqual(shape, skeleton(dict(kind='write', display='hero.life',
                                             new_value='(hero.life * 1.2)'))[0])
        for other in ['this.hp = min(this.hp * 1.5, 100)', 'this.hp = this.hp / 1.5',
                      'this.hp = other.hp * 1.5', 'this.hp = this.mp * 1.5',
                      'this.hp *= this.hp * 1.5']:
            self.assertNotEqual(shape, write(other)[0])

    def test_call_scope_and_name(self):
        def call(fn, *args):
            return skeleton(dict(kind='call', callee_expr=fn, args=list(args)))
        shape, slots = call('left.hit', 'left', 'min(d, d)', '1')
        self.assertIn('hit', shape)
        self.assertIn('min', shape)
        self.assertEqual(slots, {'$0': 'left', '$1': 'd', '#0': '1'})
        self.assertEqual(shape, call('right.hit', 'right', 'min(伤害,伤害)', '2')[0])
        self.assertNotEqual(shape, call('left.hit', 'left', 'min(d, e)', '1')[0])
        self.assertNotEqual(shape, call('left.hit', 'left', 'max(d, d)', '1')[0])
        self.assertNotEqual(shape, call('left.miss', 'left', 'min(d, d)', '1')[0])
        self.assertEqual(call('hit', 'x'), skeleton(dict(kind='call', callee_name='hit', args=['x'])))

    def test_nested_ternary_slot_order(self):
        py = write('x = x * 2 if ok else y if y > 1 else 0')
        js = write('x = ok ? x * 2 : (y > 1 ? y : 0)')
        self.assertIn('?:', py[0])
        self.assertEqual(py, js)
        self.assertNotEqual(py[0], write('x = ok ? (y > 1 ? y : 0) : x * 2')[0])
        self.assertEqual(write('x=ok?.5:0'), write('x=.5 if ok else 0'))

    def test_precedence(self):
        a = write('a=x+y*z')
        self.assertTrue(a[0])
        self.assertEqual(a, write('a = ((x) + (y * z))'))
        self.assertNotEqual(a, write('a = (x+y)*z'))
        self.assertNotEqual(write('a=x-y-z')[0], write('a=x-(y-z)')[0])
        self.assertNotEqual(write('++a')[0], write('a++')[0])
        expr = dict(kind='branch', test='x & mask == 1')
        self.assertNotEqual(skeleton(dict(expr, language='python')), skeleton(dict(expr, language='c')))

    def test_guard_and_read(self):
        shape, _ = skeleton(dict(kind='branch', test='(ok && !(v > 0))'))
        self.assertTrue(shape)
        self.assertEqual(shape, skeleton(dict(kind='branch', test='ready and not n > 5'))[0])
        read, slots = skeleton(dict(kind='read', display='player.items[i]'))
        self.assertTrue(read)
        self.assertEqual(slots, {'$0': 'player', '@0': 'items', '$1': 'i'})
        self.assertNotEqual(read, skeleton(dict(kind='branch', test='player.items[i]'))[0])

    def test_literals_are_atomic_and_typed(self):
        shape, slots = write(r'x = f("a\"()+b", .5e-3, 0xff, true, null)')
        self.assertEqual(slots, {'$0': 'x', '#0': r'"a\"()+b"', '#1': '.5e-3',
                                 '#2': '0xff', '#3': 'true', '#4': 'null'})
        self.assertEqual(shape, write("v=f('x', 2, 2, False, None)")[0])
        self.assertEqual(write('a=1')[0], write('a=1_000.5f')[0])
        self.assertNotEqual(write('a=1')[0], write('a="1"')[0])
        self.assertNotEqual(write('a=1')[0], write('a=-1')[0])

    def test_incomplete_or_unsupported_is_skipped(self):
        for source in ['a=(', 'a="oops', 'a=(b+c', 'a=f(x,,y)', 'a=x; f()', 'a=x // note',
                       'a=x=>x', 'a=`${x}`', 'a=x ? y', 'a=<unknown:value>', 'a+b=2',
                       '++a+b', '1=x', 'a=1fffff',
                       'a=' + '(' * 500 + 'x' + ')' * 500, 'a=' + 'x' * 5000]:
            self.assertEqual(write(source), ('', {}), source)
        for op in [{}, {'kind': 'branch'}, {'kind': 'read', 'display': ''},
                   {'kind': 'write', 'display': 'x', 'new_value': None},
                   {'kind': 'call', 'callee_expr': 'f', 'args': ['a,b']},
                   {'kind': 'call', 'callee_expr': 'f', 'args': 'x'}]:
            self.assertEqual(skeleton(op), ('', {}))

    def test_bindings_are_not_shared(self):
        _, slots = write('a=x+x')
        slots.clear()
        self.assertEqual(write('a=x+x')[1], {'$0': 'a', '$1': 'x'})
