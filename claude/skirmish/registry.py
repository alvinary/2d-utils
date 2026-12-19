"""registry.py - the extension points: Python primitives that rules files can name.

A rules file is data, but data needs something to call. Three kinds of primitive exist, each in
its own registry:

    checks      predicates and queries usable inside any expression:  below_max_hp(target)
    validators  command legality tests that return an error message or None
    verbs       step verbs (damage, heal, spend, emit, ...): how a step is parsed and how it runs

Adding a primitive is one decorated function; nothing else changes:

    from registry import check

    @check("below_max_hp")
    def _(game, c):                       # the engine comes first, then the arguments
        return game.ch(c).hp < game.max_hp(c)

after which a rules file may write  when = "below_max_hp(target)"  anywhere an expression is
allowed, and Python code may write  game.checks['below_max_hp'](target).

Rules can also define checks as data, composed from other checks ([check.NAME] in a rules file),
so a Python function is only needed when the logic cannot be written as an expression.

Registration happens before the rules are loaded, because loading validates every name and
argument count. To keep experiments out of the shared defaults, copy the registry:

    reg = REGISTRY.copy()
    reg.checks.add("my_check", fn)
    rules = load_rules("my.toml", registry=reg)
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Callable, Optional


@dataclass(frozen=True)
class Entry:
    name: str
    fn: Callable
    min_args: int                 # arguments the rules file must give (the engine is not counted)
    max_args: Optional[int]       # None = any number
    bind: bool                    # True: fn(game, *args); False: a plain function, fn(*args)
    doc: str = ""


def _arity(fn, bind):
    params = list(inspect.signature(fn).parameters.values())
    if bind:
        params = params[1:]                              # the leading `game`
    lo = sum(1 for p in params if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD))
    var = any(p.kind is p.VAR_POSITIONAL for p in params)
    hi = None if var else sum(1 for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD))
    return lo, hi


class Registry:
    """name -> Entry. `register` is a decorator; `add` is the same without the decorator."""

    def __init__(self, label):
        self.label, self._items = label, {}

    def add(self, name, fn, *, bind=True, doc=None, replace=False, arity=None):
        if name in self._items and not replace:
            raise ValueError(f"{self.label} '{name}' is already registered (pass replace=True to override)")
        lo, hi = arity if arity is not None else _arity(fn, bind)
        self._items[name] = Entry(name, fn, lo, hi, bind, doc or (inspect.getdoc(fn) or ""))
        return fn

    def register(self, name=None, **kw):
        def deco(fn):
            self.add(name or fn.__name__, fn, **kw)
            return fn
        return deco

    def __getitem__(self, name):
        return self._items[name]

    def __contains__(self, name):
        return name in self._items

    def __iter__(self):
        return iter(self._items)

    def __len__(self):
        return len(self._items)

    def get(self, name, default=None):
        return self._items.get(name, default)

    def names(self):
        return sorted(self._items)

    def copy(self):
        new = type(self)(self.label)
        new._items = dict(self._items)
        return new


class VerbRegistry(Registry):
    """Step verbs are not plain functions: see ruleset.Verb. add() takes a ready-made Verb."""

    def add(self, name, verb, *, replace=False, **_):
        if name in self._items and not replace:
            raise ValueError(f"verb '{name}' is already registered (pass replace=True to override)")
        self._items[name] = verb
        return verb

    def register(self, name=None, **_):
        raise TypeError("use registry.verbs.add(name, Verb(...)), or the @verb decorator in primitives")


class Toolbox:
    """Everything a rules file can call. One default instance (REGISTRY) holds the built-ins."""

    def __init__(self):
        self.checks = Registry("check")
        self.validators = Registry("validator")
        self.verbs = VerbRegistry("verb")

    def copy(self):
        new = Toolbox()
        new.checks, new.validators, new.verbs = self.checks.copy(), self.validators.copy(), self.verbs.copy()
        return new


REGISTRY = Toolbox()


def check(name=None, **kw):
    """Register a predicate/query on the default toolbox. First parameter is the engine."""
    return REGISTRY.checks.register(name, **kw)


def validator(name=None, **kw):
    """Register a command validator: fn(game, *args) -> error message, or None when legal."""
    return REGISTRY.validators.register(name, **kw)
