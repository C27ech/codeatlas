"""Check identities without expanding the expression shown to the reader.

A monomial is a sorted tuple of atom IDs. Repeated IDs encode powers.
Only +, - and * are interpreted. Other values are independent atoms,
including distinct results of opaque calls. No division or cancellation by
a possibly zero (or non-invertible) factor is valid here.
"""


def identical(left, right, modulus=None):
    """Equality is sufficient. A mismatch is inconclusive for modular inputs."""
    atoms = {}

    def accumulate(poly, key, change):
        value = poly.get(key, 0) + change
        if modulus:
            value %= modulus
        if value:
            poly[key] = value
        else:
            poly.pop(key, None)

    def expand(expr):
        if expr.op == "literal":
            return {(): expr.value} if expr.value else {}
        if expr.op not in ("+", "-", "*"):
            index = atoms.setdefault(expr, len(atoms))
            return {(index,): 1}
        a, b = map(expand, expr.args)
        if expr.op == "*":
            product = {}
            for m, x in a.items():
                for n, y in b.items():
                    accumulate(product, tuple(sorted(m + n)), x * y)
            return product
        for m, coefficient in b.items():
            accumulate(a, m, coefficient if expr.op == "+" else -coefficient)
        return a

    return expand(left) == expand(right)
