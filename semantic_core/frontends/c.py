"""Read a restricted C translation unit. No compiler or preprocessor is invoked."""
import re

from ..core import Function, Program, Unsupported, require


def parse(text):
    from pycparser import c_ast as c, c_parser
    from pycparser.plyparser import ParseError

    def type_name(node):
        require(isinstance(node, c.TypeDecl) and not node.quals and
                isinstance(node.type, c.IdentifierType), "不支持该 C 类型或限定符")
        return " ".join(node.type.names)

    def expression(node):
        if isinstance(node, c.ID):
            return node.name
        if isinstance(node, c.Constant) and re.fullmatch(r"(0|[1-9][0-9]*)[uU]", node.value):
            value = int(node.value[:-1])
            require(value < 2**32, "无符号字面量超出 32 位")
            return value
        if isinstance(node, c.BinaryOp) and node.op in ("+", "-", "*"):
            return [node.op, expression(node.left), expression(node.right)]
        if isinstance(node, c.FuncCall):
            args = node.args.exprs if node.args else []
            return ["call", expression(node.name), *map(expression, args)]
        if isinstance(node, c.TernaryOp):
            return ["if", expression(node.cond), expression(node.iftrue), expression(node.iffalse)]
        raise Unsupported(f"{node.coord} 处的 {type(node).__name__}")

    # Reject string/character literals, trigraphs and line splicing before
    # stripping comments so they cannot silently change token boundaries.
    require(not any(ch in text for ch in ('"', "'", chr(92), '??')),
            "C 输入不能含引号、转义或三字符组")
    cleaned = re.sub(r"//[^\n]*|/\*.*?\*/", lambda m: " " + "\n" * m[0].count("\n"),
                     text, flags=re.S)
    require("#" not in cleaned, "请提供无预处理指令的 C 输入")
    try:
        tree = c_parser.CParser().parse(cleaned)
    except ParseError as error:
        raise Unsupported(str(error)) from error
    functions = {}
    kinds = {"unsigned": "num", "unsigned int": "num", "_Bool": "bool"}
    for node in tree.ext:
        if isinstance(node, c.Typedef):
            ptr = node.type
            require(node.name not in kinds and isinstance(ptr, c.PtrDecl) and
                    not ptr.quals and isinstance(ptr.type, c.FuncDecl) and ptr.type.args and
                    len(ptr.type.args.params) == 1 and kinds.get(type_name(ptr.type.type)) == "num" and
                    kinds.get(type_name(ptr.type.args.params[0].type)) == "num",
                    "仅支持指向一元无符号整数函数的 typedef")
            kinds[node.name] = "rule"
            continue
        require(isinstance(node, c.FuncDef), "仅支持函数定义和回调 typedef")
        name, signature = node.decl.name, node.decl.type
        require(name not in functions and not node.param_decls and
                kinds.get(type_name(signature.type)) == "num", "函数名重复或返回类型不是 unsigned")
        require(signature.args, f"{name} 需要明确的形参列表")
        args = signature.args.params
        if len(args) == 1 and isinstance(args[0], c.Typename) and type_name(args[0].type) == "void":
            args = []
        params = {}
        for arg in args:
            require(isinstance(arg, c.Decl) and arg.name and arg.name not in params,
                    "仅支持命名的固定参数")
            kind = kinds.get(type_name(arg.type))
            require(kind, "仅支持 unsigned、_Bool 或一元回调")
            params[arg.name] = kind
        statements = node.body.block_items or []
        try:
            require(len(statements) == 1 and isinstance(statements[0], c.Return)
                    and statements[0].expr is not None, "目前只支持单条 return 的 C 函数体")
            expr = expression(statements[0].expr)
        except Unsupported as error:
            expr = ["unknown", str(error)]
        functions[name] = Function(params, expr, node.decl.coord.line)
    return Program("u32", functions, [
        "unsigned 为 32 位，运算按 2^32 取模，回调具有匹配的签名",
        "C 源码有效，定义固定，不考虑未定义行为及资源耗尽，调用编号不指定求值顺序",
    ])
