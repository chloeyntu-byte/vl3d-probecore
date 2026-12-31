"""The small language of ``PEX TABLE FUNCTION`` in a rule file: a property worked out from ``width()`` and ``density()``.

    PROPERTY T
    TNOM = 0.18
    Y = width()
    if (Y < 0.1) { a = 0.2*pow(Y,2) + 0.01 } else { a = 0.0 }
    T = TNOM*(a*density() + 1.0)

Numbers, names, ``+ - * /``, comparisons, ``&&``, ``||``, a few functions, assignments and ``if`` / ``else``; nothing else runs.
"""
from __future__ import division

import math
import operator
import re

_TOKEN = re.compile(r'\s*(?:(\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?)|([A-Za-z_]\w*)|(<=|>=|==|!=|&&|\|\||[-+*/(){},;=<>]))')
_COMPARE = {'<': operator.lt, '>': operator.gt, '<=': operator.le, '>=': operator.ge, '==': operator.eq, '!=': operator.ne}
_CALLS = {'pow': pow, 'exp': math.exp, 'log': math.log, 'sqrt': math.sqrt, 'abs': abs, 'min': min, 'max': max}


class DeckFunction(object):
    """The program of one property. ``ValueError`` when it is not in the language."""

    def __init__(self, text):
        self.tokens, at = [], 0
        text = text.rstrip()
        while at < len(text):
            m = _TOKEN.match(text, at)
            if not m:
                raise ValueError('unexpected %r' % text[at:at + 12])
            self.tokens.append(float(m.group(1)) if m.group(1) else m.group(2) or m.group(3))
            at = m.end()
        self.tokens.append(None)
        self.at = 0
        self.body = []
        while self._peek() is not None:
            self.body.append(self._statement())

    def __call__(self, **given):
        """The variables after a run; ``given``: ``width``, ``density``, ..."""
        names = {}
        for statement in self.body:
            statement(names, given)
        return names

    # ---------------------------------------------------------------- reading
    def _peek(self):
        return self.tokens[self.at]

    def _take(self, want=None):
        token = self.tokens[self.at]
        if token is None or (want is not None and token != want):
            raise ValueError('expected %r, found %r' % (want, token))
        self.at += 1
        return token

    def _statement(self):
        token = self._take()
        if token == '{':
            body = []
            while self._peek() != '}':
                body.append(self._statement())
            self._take('}')

            def block(names, given):
                for statement in body:
                    statement(names, given)
            return block
        if token == ';':
            return lambda names, given: None
        if token == 'if':
            self._take('(')
            test = self._expression()
            self._take(')')
            yes, no = self._statement(), None
            if self._peek() == 'else':
                self._take()
                no = self._statement()

            def choose(names, given):
                branch = yes if test(names, given) else no
                if branch is not None:
                    branch(names, given)
            return choose
        if not isinstance(token, str) or not re.match(r'[A-Za-z_]', token):
            raise ValueError('unexpected %r' % (token,))
        self._take('=')
        value = self._expression()

        def assign(names, given):
            names[token] = value(names, given)
        return assign

    def _expression(self, level=0):
        """Operators by how loosely they bind: ``||``, ``&&``, comparisons, ``+ -``, ``* /``."""
        if level == 5:
            return self._factor()
        left = self._expression(level + 1)
        while self._peek() in (('||',), ('&&',), tuple(_COMPARE), ('+', '-'), ('*', '/'))[level]:
            sign, right = self._take(), self._expression(level + 1)
            left = self._both(sign, left, right)
        return left

    @staticmethod
    def _both(sign, a, b):
        if sign == '||':
            return lambda n, g: a(n, g) or b(n, g)
        if sign == '&&':
            return lambda n, g: a(n, g) and b(n, g)
        run = _COMPARE.get(sign) or {'+': operator.add, '-': operator.sub, '*': operator.mul, '/': operator.truediv}[sign]
        return lambda n, g: run(a(n, g), b(n, g))

    def _factor(self):
        token = self._take()
        if isinstance(token, float):
            return lambda n, g: token
        if token in ('-', '+'):
            inner = self._factor()
            return (lambda n, g: -inner(n, g)) if token == '-' else inner
        if token == '(':
            inner = self._expression()
            self._take(')')
            return inner
        if not isinstance(token, str) or not re.match(r'[A-Za-z_]', token):
            raise ValueError('unexpected %r' % (token,))
        if self._peek() != '(':
            return lambda n, g: n[token]
        self._take('(')
        args = []
        while self._peek() != ')':
            args.append(self._expression())
            if self._peek() == ',':
                self._take()
        self._take(')')
        if not args:
            return lambda n, g: g[token]
        if token not in _CALLS:
            raise ValueError('unknown function %s' % token)
        return lambda n, g: _CALLS[token](*[a(n, g) for a in args])
