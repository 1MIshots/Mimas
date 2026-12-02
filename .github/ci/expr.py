"""A small evaluator of GitHub Actions expressions, for tests of ci.yml.

It covers what the workflow's `concurrency` uses: contexts (a.b.c), string,
number, boolean and null literals, ! && || == != ( ), and the functions
format, startsWith and endsWith. Semantics follow the GitHub documentation:
&& and || return one of their operands; '' 0 false null are falsy; string
comparison ignores case; a missing property is null.
"""

import re

TOKEN = re.compile(r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<num>-?\d+(?:\.\d+)?)|(?P<op>&&|\|\||==|!=|!|\(|\)|,|\.)"
                   r"|(?P<id>[A-Za-z_][A-Za-z0-9_-]*))")


def tokens(text):
    out, i = [], 0
    while i < len(text):
        m = TOKEN.match(text, i)
        if not m or m.end() == i:
            if text[i:].strip() == "":
                break
            raise ValueError("cannot read %r" % text[i:])
        kind = m.lastgroup
        out.append((kind, m.group(kind)))
        i = m.end()
    return out


def truthy(v):
    return v not in (None, False, 0, "") or v is True


def equal(a, b):
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    return a == b


def _format(fmt, *args):
    return re.sub(r"\{(\d+)\}", lambda m: text(args[int(m.group(1))]), fmt)


def text(v):
    if v is None:
        return ""
    if v is True or v is False:
        return "true" if v else "false"
    return str(v)


FUNCTIONS = {
    "format": _format,
    "startswith": lambda s, p: text(s).lower().startswith(text(p).lower()),
    "endswith": lambda s, p: text(s).lower().endswith(text(p).lower()),
}


class Parser:
    def __init__(self, source, context):
        self.t, self.i, self.ctx = tokens(source), 0, context

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self, value=None):
        tok = self.peek()
        if value is not None and tok[1] != value:
            raise ValueError("expected %r, got %r" % (value, tok[1]))
        self.i += 1
        return tok

    def parse(self):
        v = self.or_()
        if self.i != len(self.t):
            raise ValueError("trailing %r" % (self.t[self.i:],))
        return v

    def or_(self):
        v = self.and_()
        while self.peek()[1] == "||":
            self.take()
            w = self.and_()
            v = v if truthy(v) else w
        return v

    def and_(self):
        v = self.cmp()
        while self.peek()[1] == "&&":
            self.take()
            w = self.cmp()
            v = w if truthy(v) else v
        return v

    def cmp(self):
        v = self.unary()
        if self.peek()[1] in ("==", "!="):
            op = self.take()[1]
            w = self.unary()
            return equal(v, w) if op == "==" else not equal(v, w)
        return v

    def unary(self):
        if self.peek()[1] == "!":
            self.take()
            return not truthy(self.unary())
        return self.primary()

    def primary(self):
        kind, value = self.take()
        if value == "(":
            v = self.or_()
            self.take(")")
            return v
        if kind == "str":
            return value[1:-1].replace("''", "'")
        if kind == "num":
            return float(value) if "." in value else int(value)
        if kind != "id":
            raise ValueError("unexpected %r" % value)
        if value in ("true", "false"):
            return value == "true"
        if value == "null":
            return None
        if self.peek()[1] == "(":
            self.take()
            args = []
            while self.peek()[1] != ")":
                args.append(self.or_())
                if self.peek()[1] == ",":
                    self.take()
            self.take(")")
            return FUNCTIONS[value.lower()](*args)
        v = self.ctx.get(value)
        while self.peek()[1] == ".":
            self.take()
            name = self.take()[1]
            v = v.get(name) if isinstance(v, dict) else None
        return v


def evaluate(expression, context):
    return Parser(expression, context).parse()


def interpolate(template, context):
    """A workflow value with ${{ }} parts, as GitHub renders it to a string."""
    return re.sub(r"\$\{\{(.*?)\}\}", lambda m: text(evaluate(m.group(1), context)), template)
