"""Python to the common IR. Read syntax only, including annotations."""
import ast

from ..core import Function, Program, Unsupported, require


def annotation(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def expression(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Constant) and type(node.value) in (int, bool):
        return node.value
    if isinstance(node, ast.IfExp):
        return ["if", expression(node.test), expression(node.body), expression(node.orelse)]
    if isinstance(node, ast.Call) and not node.keywords:
        return ["call", expression(node.func), *map(expression, node.args)]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return ["-", 0, expression(node.operand)]
    if isinstance(node, ast.BinOp):
        op = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}.get(type(node.op))
        if op:
            return [op, expression(node.left), expression(node.right)]
    raise Unsupported(f"第 {node.lineno} 行的 {type(node).__name__}")


def body(fn, params):
    statements = fn.body
    if ast.get_docstring(fn, clean=False) is not None:
        statements = statements[1:]
    require(statements and isinstance(statements[-1], ast.Return) and
            statements[-1].value is not None, "仅建模局部赋值后返回数值的函数")
    # A local used before its first assignment cannot refer to a global in Python.
    locals_ = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)
               and isinstance(n.ctx, ast.Store)}
    defined = set(params)
    bindings = []
    for stmt in statements[:-1]:
        require(isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and
                isinstance(stmt.targets[0], ast.Name), f"第 {stmt.lineno} 行只支持简单局部赋值")
        require(not any(isinstance(n, ast.Name) and n.id in locals_ - defined
                        for n in ast.walk(stmt.value)), "局部名称在首次赋值前被引用")
        name = stmt.targets[0].id
        bindings.append((name, expression(stmt.value)))
        defined.add(name)
    result = expression(statements[-1].value)
    for name, value in reversed(bindings):
        result = ["let", name, value, result]
    return result


def parse(text):
    tree = ast.parse(text)
    functions = {}
    kinds = {"int": "num", "bool": "bool", "Rule": "rule"}
    for fn in tree.body:
        if isinstance(fn, ast.Expr) and isinstance(fn.value, ast.Constant) and isinstance(fn.value.value, str):
            continue
        require(isinstance(fn, ast.FunctionDef) and not fn.decorator_list,
                f"第 {fn.lineno} 行只支持无装饰器的顶层函数")
        args = fn.args
        require(not (args.defaults or args.kwonlyargs or args.vararg or args.kwarg),
                f"{fn.name} 仅支持固定位置参数")
        params = {arg.arg: kinds.get(annotation(arg.annotation))
                  for arg in args.posonlyargs + args.args}
        require(None not in params.values() and annotation(fn.returns) == "int",
                f"{fn.name} 需要 int、bool 或 Rule 参数，返回 int")
        require(fn.name not in functions, "函数名重复")
        try:
            expr = body(fn, params)
        except Unsupported as error:
            expr = ["unknown", str(error)]
        functions[fn.name] = Function(params, expr, fn.lineno)
    return Program("int", functions, [
        "参数为精确的内置 int、bool 或 int 到 int 的回调，按数学整数计算",
        "全局定义固定，无运行时替换、反射或资源耗尽，类型注解视为前提",
    ])
