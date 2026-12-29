"""Closed interpreter for project recipes. Launched via python -I -S -B.

The parser is the sole Python language service used. No bytecode generation,
attribute traversal, indirect calls, imports, ambient file names or object API.
Every guest value is a bounded plain string, integer, boolean or flat list.
"""
import ast
import csv
import io
import json
import sys


def require(condition, code="unsupported"):
    if not condition:
        raise ValueError(code)


def scalar(v):
    return type(v) in (str, int, bool)


def bound(v):
    if isinstance(v, list):
        require(len(v) <= 2000 and all(map(scalar, v)), "limit")
        require(sum(len(str(x)) for x in v) <= 60000, "limit")
    elif isinstance(v, str):
        require(len(v) <= 60000, "limit")
    elif type(v) is int:
        require(abs(v) <= 10**12, "limit")
    else:
        require(type(v) is bool)
    return v


def split(s, sep):
    require(type(s) is str and type(sep) is str and sep)
    return s.split(sep, 2000)


def join(values, sep):
    require(type(values) is list and type(sep) is str and len(sep) <= 32)
    return sep.join(map(str, values))


def column(s, n):
    require(type(s) is str and type(n) is int and 0 <= n <= 64)
    return [r[n] for r in csv.reader(io.StringIO(s)) if len(r) > n]


FUNCTIONS = {
    "len": len, "str": str, "int": int, "sum": sum, "sorted": sorted,
    "unique": lambda items: list(dict.fromkeys(items)), "strip": str.strip,
    "lower": str.lower, "upper": str.upper, "lines": str.splitlines,
    "split": split, "join": join, "column": column,
}


class Recipe:
    def __init__(self, files):
        self.env = {"files": bound(files)}
        self.ticks = self.tests = 0
        self.output = None
        self.line = 0

    def tick(self):
        self.ticks += 1
        require(self.ticks <= 30000, "limit")

    def value(self, node):
        self.tick()
        return bound(self.expr(node))

    def expr(self, node):
        v = self.value
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            require(node.id in self.env, "unknown")
            return self.env[node.id]
        if isinstance(node, ast.List):
            return [v(x) for x in node.elts]
        if isinstance(node, ast.Subscript):
            items, i = v(node.value), v(node.slice)
            require(type(i) is int)
            return items[i]
        if isinstance(node, ast.Call):
            require(isinstance(node.func, ast.Name) and node.func.id in FUNCTIONS
                    and not node.keywords and len(node.args) <= 2)
            return FUNCTIONS[node.func.id](*(v(x) for x in node.args))
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left, op, right = v(node.left), node.ops[0], v(node.comparators[0])
            if isinstance(op, ast.Eq):
                return left == right
            if isinstance(op, ast.NotEq):
                return left != right
            if isinstance(op, ast.Gt):
                return left > right
            if isinstance(op, ast.Lt):
                return left < right
            if isinstance(op, ast.GtE):
                return left >= right
            if isinstance(op, ast.LtE):
                return left <= right
            if isinstance(op, ast.In):
                return left in right
            if isinstance(op, ast.NotIn):
                return left not in right
        if isinstance(node, ast.BinOp):
            a, b = v(node.left), v(node.right)
            if isinstance(node.op, ast.Add):
                return a+b
            require(type(a) is int and type(b) is int)
            if isinstance(node.op, ast.Sub):
                return a-b
            if isinstance(node.op, ast.Mult):
                return a*b
            if isinstance(node.op, ast.FloorDiv):
                return a//b
            if isinstance(node.op, ast.Mod):
                return a%b
        raise ValueError("unsupported")

    def assign(self, target, value):
        require(isinstance(target, ast.Name) and target.id not in ("files", "emit") and
                not target.id.startswith("_") and target.id not in FUNCTIONS)
        require(len(self.env) < 64 or target.id in self.env, "limit")
        self.env[target.id] = value

    def block(self, statements):
        for node in statements:
            self.tick()
            self.line = node.lineno
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                self.assign(node.targets[0], self.value(node.value))
            elif isinstance(node, ast.If):
                self.block(node.body if self.value(node.test) else node.orelse)
            elif isinstance(node, ast.For) and not node.orelse:
                values = self.value(node.iter)
                require(isinstance(values, list))
                for item in values:
                    self.assign(node.target, item)
                    self.block(node.body)
            elif isinstance(node, ast.Assert) and node.msg is None:
                require(self.value(node.test) is True, "assertion")
                self.tests += 1
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                call = node.value
                require(isinstance(call.func, ast.Name) and call.func.id == "emit"
                        and len(call.args) == 2 and not call.keywords and self.output is None)
                name, data = map(self.value, call.args)
                require(isinstance(name, str) and isinstance(data, str) and len(name) <= 60)
                self.output = [name, data]
            else:
                raise ValueError("unsupported")

    def run(self, source):
        require(0 < len(source) <= 10000, "limit")
        tree = ast.parse(source, mode="exec")
        require(sum(1 for _ in ast.walk(tree)) <= 1000, "limit")
        self.block(tree.body)
        require(self.output is not None, "no_output")
        return {"ok": True, "tests": self.tests, "output": self.output}


def main():
    if sys.platform.startswith("linux"):
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
        resource.setrlimit(resource.RLIMIT_AS, (64*1024**2, 64*1024**2))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    job = json.loads(sys.stdin.buffer.read(450001))
    recipe = Recipe(job["files"])
    try:
        result = recipe.run(job["source"])
    except Exception as exc:
        code = str(exc) if type(exc) is ValueError else "invalid"
        if code not in {"unsupported", "limit", "unknown", "assertion", "no_output"}:
            code = "invalid"
        result = {"ok": False, "error": code, "line": recipe.line}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode())


if __name__ == "__main__":
    main()
