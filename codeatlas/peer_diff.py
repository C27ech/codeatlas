"""Pair two source-ordered streams of indexed operations, without executing code.

``shared`` means the operation skeletons match, never that the runtime targets,
effects, or order are identical. Coordinates and original evidence stay on each
side. The SQL caller must supply both complete streams for its selected scope.
"""
from collections import Counter, defaultdict, deque
import json


def _key(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _difference(values, other_keys):
    """Ordered multiset subtraction. Preserve duplicate occurrences and spelling."""
    available = Counter(other_keys)
    unique = []
    for value in values:
        key = _key(value)
        if available[key]:
            available[key] -= 1
        else:
            unique.append(value)
    return unique


def _changes(a, b):
    return _difference(a, map(_key, b)), _difference(b, map(_key, a))


def _align(left, right):
    # Classify once, not once per candidate pair. Prefer exact evidence so
    # adding an earlier occurrence cannot displace every later exact match.
    def features(op):
        return ((op['kind'], op.get('shape')), _key(op.get('guards') or []),
                tuple(sorted(map(_key, op.get('edges') or []))), _key(op.get('slots') or {}))

    a, b = [list(map(features, rows)) for rows in (left, right)]
    pairs = {}
    consumed = set()
    for width in (4, 3, 2, 1):
        queues = defaultdict(deque)
        for j, signature in enumerate(b):
            if j not in consumed and signature[0][1]:
                queues[signature[:width]].append(j)
        for i, signature in enumerate(a):
            if i in pairs or not signature[0][1]:
                continue
            candidates = queues.get(signature[:width])
            if candidates:
                j = candidates.popleft()
                pairs[i] = j
                consumed.add(j)
    return pairs, consumed


def compare_operations(left, right):
    """Compare ordered operation rows with ``shape, slots, guards, edges``.

    Groups of equal kind and nonempty shape are aligned one-to-one. The
    top-level guard differences count occurrences in their operation context,
    so exchanging the guards on two different operations stays visible. Empty
    shapes remain on their own side and are counted as unsupported. Edges are
    compared as recorded (including target, certainty, guards and multiplicity).
    """
    left, right = list(left), list(right)
    pairs, consumed = _align(left, right)
    shared = []
    only_a, only_b = [], []
    guards_a, guards_b = [], []
    for i, a in enumerate(left):
        if i not in pairs:
            only_a.append(a)
            guards_a.extend(a.get('guards') or [])
            continue
        j = pairs[i]
        b = right[j]
        ga, gb = a.get('guards') or [], b.get('guards') or []
        ag, bg = _changes(ga, gb)
        guards_a.extend(ag)
        guards_b.extend(bg)
        ae, be = _changes(a.get('edges') or [], b.get('edges') or [])
        sa, sb = a.get('slots') or {}, b.get('slots') or {}
        slots = [{'slot': k, 'left': sa.get(k), 'right': sb.get(k)}
                 for k in sorted(sa.keys() | sb.keys()) if sa.get(k) != sb.get(k)]
        shared.append(dict(kind=a['kind'], shape=a['shape'], left=a, right=b,
                           left_position=i+1, right_position=j+1,
                           shared_guards=_difference(ga, map(_key, ag)),
                           left_only_guards=ag, right_only_guards=bg,
                           guard_order_changed=not (ag or bg) and ga != gb,
                           left_only_edges=ae, right_only_edges=be, slot_differences=slots))
    for j, b in enumerate(right):
        if j not in consumed:
            only_b.append(b)
            guards_b.extend(b.get('guards') or [])
    order = [pairs[i] for i in range(len(left)) if i in pairs]
    return dict(shared=shared, left_only=only_a, right_only=only_b,
                left_only_guards=guards_a, right_only_guards=guards_b,
                shared_order_changed=any(j > k for j, k in zip(order, order[1:])),
                counts=dict(left=len(left), right=len(right), shared=len(shared),
                            left_only=len(only_a), right_only=len(only_b),
                            unsupported_left=sum(not a.get('shape') for a in only_a),
                            unsupported_right=sum(not b.get('shape') for b in only_b)))
