"""ruleset.py - the data format for rules: what a ruleset can say, and the checks that keep it honest.

This module only *describes and validates* rules. It knows nothing about how the engine runs
them: skirmish.py interprets the definitions that come out of here. See RULES_FORMAT.md.

Files are TOML (Python 3.11+) or JSON. Entries, in the order a file is read:

    [meta]             damage_types = [...]                  the damage types dice may name
    [config]           unit, resources, slots, roles, ...    every number and name the engine used to hardcode
    [check.NAME]       args, expr                            a predicate/query composed from other checks
    [event.NAME]       fields, defaults, optional, aliases   a kind of event (what happened)
    [modifier.NAME]    vars, ops, add, mul_vars              a kind of derived value effects may change
    [effect.hex]       tags, data, modify, on, end_on, ...   what lingers on a creature (or, with
                                                             global = true, applies to everyone)
    [feat.second_wind] category, uses, passive part, ability something a creature IS or has trained
    [item.longsword]   slot, weapon, charges, passive, ...   something a creature CARRIES
    [spell.firebolt]   cost, tags, target, steps, ...        something a creature KNOWS and casts
    [guard.NAME]       requires                              a reusable bundle of command preconditions
    [command.NAME]     fields, guards, requires, do          a kind of command (what a creature may ask for)

What the data can *call* lives in Python, in registries (registry.py): checks (predicates usable
in any expression), validators (command legality tests) and step verbs. Adding one is a decorated
function; adding a rule, event or command is a few lines of TOML. Nothing is named in the engine
that a ruleset could want to change.

Damage and healing amounts are numbers, dice ("3d8", "1d4+1"), several typed sources
("1d8+1 slashing, 1d4 fire"), or expressions.

Conditions are written in a small expression language (a safe subset of Python expressions).
Every expression is parsed and checked when the file is loaded: unknown names, unknown
functions, wrong argument counts, attribute access, lambdas, comprehensions and the like are
rejected with a message that says where the problem is, so a typo in a rules file fails at load
time, not mid-battle.
"""
from __future__ import annotations

import ast
import difflib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from registry import REGISTRY, Toolbox

try:
    import tomllib
except ModuleNotFoundError:          # Python < 3.11: only JSON files can be read
    tomllib = None


class RulesError(ValueError):
    """A problem in a rules file. The message says which file, entry and field."""


class ExprError(RulesError):
    """An expression failed while the game was running (for example a missing data key)."""


# --------------------------------------------------------------------------- vocabulary
# Only the *grammar* lives here: shapes the loader must know to read a file. Every value a
# ruleset might want to change (resources, slots, tag names, event names, ...) is in [config].

UNTYPED = "untyped"
MAX_DICE, MAX_SIDES = 100, 1000
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
EVENT_NAME_RE = re.compile(r"^[A-Z][A-Za-z0-9]*$")
FIELD_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# The three sources of an ability. The engine treats them uniformly; their *names* are rules data.
ABILITY_KINDS = ("spell", "feat", "item")
# Variables every expression scope can read. The engine builds exactly these (skirmish._env).
EFFECT_VARS = {"owner", "creator", "data", "created", "round"}
SPELL_VARS = {"caster", "target", "cell", "tags", "round"}
COMMAND_BASE_VARS = {"round", "command"}           # plus the command's own fields
SCOPES = ("spell", "effect", "command")

# What a [modifier.*] entry may allow: the operations a rule can perform on a derived value.
MOD_OPS = ("add", "mul", "advantage", "disadvantage", "hides")
# Modifiers the engine's own pipelines query by name (damage, attack rolls, AC, ...). A ruleset
# must define them (core.toml does); it may add any number of others and query them via
# game.modifiers("name", ...).
REQUIRED_MODIFIERS = ("attack_roll", "save_roll", "damage", "ac", "max_hp", "speed", "visibility")

# [config.roles]: which event the engine emits in each situation, and the fields it supplies.
# The event may have more fields (they need defaults), but not fewer.
ROLE_FIELDS = {
    "battle_began": {"order"},
    "round_started": {"round"},
    "turn_started": {"actor", "round"},
    "turn_ended": {"actor"},
    "action_spent": {"actor", "resource"},
    "attack_declared": {"actor", "target"},
    "attack_fizzled": {"actor", "target"},
    "attack_rolled": {"actor", "target", "rolls", "bonus", "total", "ac", "hit", "advantage",
                      "adv_reasons", "dis_reasons"},
    "save_rolled": {"actor", "stat", "dc", "roll", "total", "success", "reason", "rolls", "advantage",
                    "adv_reasons", "dis_reasons"},
    "damaged": {"source", "target", "amount", "parts", "label", "components", "adjust", "rolled"},
    "healed": {"source", "target", "amount", "requested"},
    "downed": {"target"},
    "incapacitated": {"target", "cause"},
    "recovered": {"target"},
    "effect_applied": {"effect_id", "kind", "owner", "source"},
    "effect_ended": {"effect_id", "kind", "owner", "reason"},
    "battle_ended": {"winner"},
    "item_consumed": {"actor", "item"},
    "equipped": {"actor", "item"},
    "unequipped": {"actor", "item"},
    "move_declared": {"actor", "path"},
    "move_fizzled": {"actor"},
    "moved": {"actor", "origin", "dest", "cost"},
}
# [config.ability_roles.<kind>]: the events around using a spell, feat or item.
ABILITY_ROLE_FIELDS = {"declared": {"actor", "targets", "cell"}, "fizzled": {"actor"}}
TAG_ROLES = ("attack", "ranged", "melee", "weapon", "item")

# [config] keys and the shape of their values.
_STR, _INT = str, int
CONFIG_SCHEMA = {
    "unit": _INT,                       # world units per cell side
    "melee_reach": _INT,                # units: how far a melee attack or help reaches
    "max_depth": _INT,                  # cap on nested reactions, to catch ping-pong loops
    "resources": [_STR],                # what an ability can cost: action, bonus, reaction, ...
    "reaction_resource": _STR,          # the resource whose abilities wait for a trigger
    "turn_counters": [_STR],            # per-creature counters reset at the start of its turn
    "movement_counter": _STR,           # the counter holding units moved this turn
    "dash_counter": _STR,               # the counter holding dashes this turn (each adds a full move)
    "slots": {_STR: _INT},              # equipment slot -> how many items fit (0 = carried only)
    "pack_slot": _STR,                  # the slot of items that are carried, not worn
    "weapon_slot": _STR,                # the slot whose items have weapon = { ... }
    "feat_categories": [_STR],
    "default_feat_category": _STR,
    "incapacitating_tag": _STR,         # an effect tagged this makes its owner incapacitated
    "concentration_effect": _STR,       # the effect that tracks concentration
    "concentration_key": _STR,          # the data key naming the concentrated spell
    "default_save_dc": _STR,            # expression: the DC of a save step that gives none
    "light_levels": [_STR],             # darkest first
    "bright_light": _STR,               # the level a bright radius gives
    "dim_light": _STR,                  # the level a dim radius gives
    "default_guards": [_STR],           # [guard.*] bundles every command gets unless it lists its own
    "natural_weapon_label": _STR,
    "actor_fields": [_STR],             # event fields that name a creature that must be able to react
    "target_fields": [_STR],            # event fields that name a creature that must still be alive
    "tags": {_STR: _STR},               # TAG_ROLES -> the tag text the engine puts on events
    "roles": {_STR: _STR},              # ROLE_FIELDS -> event name
    "ability_roles": {_STR: dict},      # ABILITY_KINDS -> { declared, fizzled, name_field }
}

def _suggest(name, options):
    close = difflib.get_close_matches(name, sorted(options), n=1)
    return f" (did you mean '{close[0]}'?)" if close else ""
# --------------------------------------------------------------------------- expressions

_NODES = (
    ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.BinOp, ast.Add, ast.Sub, ast.Mult,
    ast.FloorDiv, ast.Div, ast.Mod, ast.UnaryOp, ast.Not, ast.USub, ast.UAdd, ast.Compare,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot,
    ast.Name, ast.Load, ast.Constant, ast.Call, ast.IfExp, ast.Tuple, ast.List, ast.Set,
    ast.Subscript,
)
MAX_EXPR_LEN = 300


class Expr:
    """A checked, compiled expression. Call it with an environment dict."""
    __slots__ = ("src", "code", "names", "data_keys", "where", "calls")

    def __init__(self, src, code, names, data_keys, where, calls=frozenset()):
        self.src, self.code, self.names, self.data_keys, self.where = src, code, names, data_keys, where
        self.calls = calls                                   # names of the functions it calls

    def __call__(self, env):
        try:
            return eval(self.code, {"__builtins__": {}}, env)
        except RulesError:
            raise
        except Exception as exc:
            raise ExprError(f"{self.where}: expression {self.src!r} failed: "
                            f"{type(exc).__name__}: {exc}") from exc

    def __repr__(self):
        return f"Expr({self.src!r})"


class _Checker(ast.NodeVisitor):
    def __init__(self, where, names, functions):
        self.where, self.allowed = where, set(names)
        # functions: a set of names, or {name: (min_args, max_args or None)} to check argument counts
        self.arity = dict(functions) if isinstance(functions, dict) else {n: None for n in functions}
        self.functions = set(self.arity)
        self.used, self.data_keys, self.calls = set(), set(), set()

    def fail(self, msg):
        raise RulesError(f"{self.where}: {msg}")

    def generic_visit(self, node):
        if not isinstance(node, _NODES):
            self.fail(f"'{type(node).__name__}' is not allowed in expressions "
                      f"(no attribute access, lambdas, comprehensions or f-strings)")
        super().generic_visit(node)

    def visit_Constant(self, node):
        if not (node.value is None or isinstance(node.value, (bool, int, float, str))):
            self.fail(f"constant {node.value!r} is not allowed")

    def visit_Name(self, node):
        if node.id in self.functions:
            self.fail(f"'{node.id}' is a function: call it like {node.id}(...)")
        if node.id not in self.allowed:
            self.fail(f"unknown name '{node.id}'{_suggest(node.id, self.allowed | self.functions)}; "
                      f"available here: {', '.join(sorted(self.allowed))}")
        self.used.add(node.id)

    def visit_Call(self, node):
        if not isinstance(node.func, ast.Name) or node.func.id not in self.functions:
            name = node.func.id if isinstance(node.func, ast.Name) else "that"
            self.fail(f"unknown function '{name}'{_suggest(name, self.functions)}")
        if node.keywords or any(isinstance(a, ast.Starred) for a in node.args):
            self.fail("functions take plain positional arguments only")
        self.calls.add(node.func.id)
        limits = self.arity[node.func.id]
        if limits is not None:
            lo, hi = limits
            n = len(node.args)
            if n < lo or (hi is not None and n > hi):
                want = f"{lo}" if lo == hi else f"{lo}+" if hi is None else f"{lo} to {hi}"
                self.fail(f"{node.func.id}() takes {want} argument(s), got {n}")
        for a in node.args:
            self.visit(a)

    def visit_Subscript(self, node):
        ok = (isinstance(node.value, ast.Name) and node.value.id == "data"
              and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str))
        if not ok:
            self.fail("only data['key'] may be indexed")
        if "data" not in self.allowed:
            self.fail("'data' is not available here")
        self.used.add("data")
        self.data_keys.add(node.slice.value)


def compile_expr(src, *, names, functions, where):
    if not isinstance(src, str):
        raise RulesError(f"{where}: expected an expression string, got {src!r}")
    if len(src) > MAX_EXPR_LEN:
        raise RulesError(f"{where}: expression is too long ({len(src)} > {MAX_EXPR_LEN} characters)")
    try:
        tree = ast.parse(src.strip(), mode="eval")
    except SyntaxError as exc:
        raise RulesError(f"{where}: bad expression {src!r}: {exc.msg}") from exc
    checker = _Checker(where, names, functions)
    checker.visit(tree)
    return Expr(src, compile(tree, f"<{where}>", "eval"), frozenset(checker.used),
                frozenset(checker.data_keys), where, frozenset(checker.calls))

# --------------------------------------------------------------------------- dice and damage

_TERM = re.compile(r"\s*([+-]?)\s*(?:(\d+)[dD](\d+)|(\d+))\s*")
_PART = re.compile(r"^(?P<expr>[0-9dD+\-\s]+?)(?:\s+(?P<type>[A-Za-z_][A-Za-z_]*))?\s*$")


@dataclass(frozen=True)
class DamagePart:
    """One source of damage: dice, a flat bonus and a type. '1d8+1 slashing'."""
    terms: tuple          # ((sign, count, sides), ...)
    bonus: int
    type: str             # a damage type, or UNTYPED
    text: str

    @property
    def low(self):
        return self.bonus + sum(s * c if s > 0 else s * c * d for s, c, d in self.terms)

    @property
    def high(self):
        return self.bonus + sum(s * c * d if s > 0 else s * c for s, c, d in self.terms)

    @property
    def average(self):
        return self.bonus + sum(s * c * (d + 1) / 2 for s, c, d in self.terms)


@dataclass(frozen=True)
class DamageSpec:
    """Everything one hit rolls: one or more parts, each with its own type."""
    parts: tuple
    text: str

    low = property(lambda self: sum(max(0, p.low) for p in self.parts))
    high = property(lambda self: sum(max(0, p.high) for p in self.parts))
    average = property(lambda self: sum(max(0, p.average) for p in self.parts))
    types = property(lambda self: tuple(dict.fromkeys(p.type for p in self.parts)))


def looks_like_dice(text):
    """Starts with a number and has none of the characters only expressions use."""
    return bool(re.match(r"\s*[+-]?\s*\d", text)) and not re.search(r"[()\[\]'\"*/%<>=!]", text)


def parse_damage(text, where="damage", valid_types=None, typed=True):
    """'3d8', '1d4+1', '5 fire', '1d8+1 slashing, 1d4 fire' -> DamageSpec."""
    if not isinstance(text, str) or not text.strip():
        raise RulesError(f"{where}: expected dice like '3d8' or '1d8+1 slashing, 1d4 fire'")
    parts = []
    for piece in text.split(","):
        m = _PART.match(piece)
        if not m:
            raise RulesError(f"{where}: cannot read {piece.strip()!r} as dice "
                             f"(examples: '3d8', '1d4+1', '1d8+1 slashing')")
        expr, pos, terms, bonus = m.group("expr"), 0, [], 0
        while pos < len(expr):
            t = _TERM.match(expr, pos)
            if not t or t.end() == pos:
                raise RulesError(f"{where}: cannot read {expr.strip()!r} as dice")
            if pos > 0 and not t.group(1):
                raise RulesError(f"{where}: missing + or - in {expr.strip()!r}")
            sign = -1 if t.group(1) == "-" else 1
            if t.group(2):
                count, sides = int(t.group(2)), int(t.group(3))
                if not (1 <= count <= MAX_DICE and 2 <= sides <= MAX_SIDES):
                    raise RulesError(f"{where}: '{count}d{sides}' is out of range "
                                     f"(1-{MAX_DICE} dice with 2-{MAX_SIDES} sides)")
                terms.append((sign, count, sides))
            else:
                bonus += sign * int(t.group(4))
            pos = t.end()
        dtype = UNTYPED
        if m.group("type"):
            dtype = m.group("type").lower()
            if not typed:
                raise RulesError(f"{where}: healing has no damage type (got '{dtype}')")
            if valid_types is not None and dtype not in valid_types:
                known = ", ".join(sorted(valid_types)) or "none declared; add [meta] damage_types = [...]"
                raise RulesError(f"{where}: unknown damage type '{dtype}'{_suggest(dtype, valid_types)}; "
                                 f"known: {known}")
        parts.append(DamagePart(tuple(terms), bonus, dtype, piece.strip()))
    return DamageSpec(tuple(parts), text.strip())


# --------------------------------------------------------------------------- definitions

@dataclass
class Step:
    kind: str                                   # damage heal apply save attack set end
    args: dict = field(default_factory=dict)    # compiled expressions / literals
    when: Optional[Expr] = None
    blocks: dict = field(default_factory=dict)  # on_hit/on_miss/on_fail/on_success -> [Step]
    tags: frozenset = frozenset()


@dataclass
class TargetSpec:
    kind: str                                   # creature allies cell self
    range: int = 0
    sight: bool = False
    max: int = 1
    radius: int = 0
    per_target: bool = True
    exclude_allies: bool = False


@dataclass
class Trigger:
    """When a reaction spell is offered: after `event`, if `when` holds for the reactor."""
    event: str
    when: Optional[Expr]
    target: Expr


@dataclass
class SpellDef:
    name: str
    cost: str
    target: TargetSpec
    steps: list
    tags: frozenset = frozenset()
    concentration: bool = False
    text: str = ""
    trigger: Optional[Trigger] = None
    origin: str = ""
    kind: str = "spell"                         # spell | feat | item: where the ability comes from


@dataclass
class ModRule:
    on: str
    when: Optional[Expr] = None
    add: object = None                          # an Expr, or a DamageSpec when on == "damage"
    mul: Optional[Expr] = None
    type: Optional[str] = None                  # damage type of a flat `add` to damage
    advantage: Optional[str] = None
    disadvantage: Optional[str] = None
    hides: bool = False


@dataclass
class EndRule:
    event: str
    when: Optional[Expr] = None
    reason: Optional[str] = None


@dataclass
class TriggerRule:
    event: str
    when: Optional[Expr]
    steps: list


@dataclass
class EffectDef:
    name: str
    tags: frozenset = frozenset()
    text: str = ""
    is_global: bool = False
    data: dict = field(default_factory=dict)         # key -> Expr (initial values)
    mods: list = field(default_factory=list)
    end_on: list = field(default_factory=list)
    triggers: list = field(default_factory=list)
    light: Optional[tuple] = None                    # (bright, dim) radii in units
    on: dict = field(default_factory=dict)           # escape hatch: event -> python handler(engine, eff, ev)
    origin: str = ""
    source_kind: str = ""                            # "feat" / "item" when this is a feat's or item's passive part


@dataclass
class FeatDef:
    """Something a creature is or has trained. Permanent: it cannot be unequipped or used up."""
    name: str
    category: str = "general"
    text: str = ""
    tags: frozenset = frozenset()
    uses: Optional[int] = None                       # uses per battle for its ability; None = unlimited
    ability: Optional[SpellDef] = None
    has_effect: bool = False                         # True if the feat has a passive part (an effect of the same name)
    origin: str = ""


@dataclass
class WeaponDef:
    damage: DamageSpec
    ranged: bool = False
    range: int = 0                                   # units; melee weapons use the engine's reach
    bonus: int = 0                                   # added to attack rolls made with it


@dataclass
class ItemDef:
    """Something a creature carries. Passive parts work while it is equipped."""
    name: str
    slot: str = "pack"
    text: str = ""
    tags: frozenset = frozenset()
    charges: Optional[int] = None                    # uses of its ability; None = unlimited
    consumable: bool = False                         # destroyed when the charges run out
    weapon: Optional[WeaponDef] = None
    ability: Optional[SpellDef] = None
    has_effect: bool = False
    origin: str = ""


@dataclass
class Verb:
    """A step verb: how a step using it is read (parse) and carried out (run).

    `parse` fills step.args / step.tags from the written step; `run` is called with the engine.
    `keys` are the extra keys the step may carry, `blocks` those holding nested step lists
    (on_hit, on_fail, ...), `scopes` where it may be used (spell, effect, command).
    """
    name: str
    run: Callable                                    # (game, step, ctx, env)
    parse: Optional[Callable] = None                 # (loader, item, value, scope, where, step)
    keys: frozenset = frozenset()
    blocks: tuple = ()
    scopes: frozenset = frozenset(SCOPES)
    text: str = ""


@dataclass
class ModifierDef:
    """A kind of derived value that effects can change: [modifier.attack_roll]."""
    name: str
    vars: tuple                                      # names a rule's `when` / `add` / `mul` can read
    ops: tuple                                       # MOD_OPS this modifier accepts
    add: str = "number"                              # "number" (an expression) or "dice" (typed damage)
    mul_vars: tuple = ()                             # extra names visible to `mul`; non-empty = multiplied per kind
    text: str = ""
    origin: str = ""


@dataclass
class EventDef:
    """A kind of event: [event.Damaged]. Its fields become readable names in rules."""
    name: str
    fields: tuple
    defaults: dict = field(default_factory=dict)     # field -> default (fields with one come last)
    aliases: dict = field(default_factory=dict)      # field -> the name rules use for it
    text: str = ""
    origin: str = ""


@dataclass
class CheckDef:
    """A predicate or query written as data: [check.wounded] args = ["c"], expr = "...". """
    name: str
    args: tuple
    expr: Expr
    text: str = ""
    origin: str = ""


@dataclass
class Requirement:
    """One precondition of a command: `when` must hold, else `error`; or a validator names the error."""
    when: Optional[Expr] = None
    error: str = ""
    validator: Optional[str] = None
    args: tuple = ()


@dataclass
class CommandDef:
    """A kind of command: [command.Dash]. Validated by `requires`, carried out by `steps`."""
    name: str
    fields: tuple
    defaults: dict = field(default_factory=dict)
    actor: Optional[str] = None                      # the field naming who acts (None: nobody)
    requires: list = field(default_factory=list)     # [Requirement], guards first
    steps: list = field(default_factory=list)
    text: str = ""
    origin: str = ""


@dataclass
class Config:
    """[config]: every number and name the engine used to hardcode. See CONFIG_SCHEMA."""
    unit: int
    melee_reach: int
    max_depth: int
    resources: tuple
    reaction_resource: str
    turn_counters: tuple
    movement_counter: str
    dash_counter: str
    slots: dict
    pack_slot: str
    weapon_slot: str
    feat_categories: tuple
    default_feat_category: str
    incapacitating_tag: str
    concentration_effect: str
    concentration_key: str
    default_save_dc: Expr
    light_levels: tuple
    bright_light: str
    dim_light: str
    default_guards: tuple
    natural_weapon_label: str
    actor_fields: tuple
    target_fields: tuple
    tags: dict
    roles: dict
    ability_roles: dict

    @property
    def bright_level(self):
        return self.light_levels.index(self.bright_light)

    @property
    def dim_level(self):
        return self.light_levels.index(self.dim_light)


@dataclass
class Ruleset:
    spells: dict = field(default_factory=dict)
    effects: dict = field(default_factory=dict)
    feats: dict = field(default_factory=dict)
    items: dict = field(default_factory=dict)
    damage_types: set = field(default_factory=set)
    globals: list = field(default_factory=list)       # names of always-on effects
    reaction_events: set = field(default_factory=set)
    config: Optional[Config] = None
    events: dict = field(default_factory=dict)        # name -> EventDef
    commands: dict = field(default_factory=dict)      # name -> CommandDef
    guards: dict = field(default_factory=dict)        # name -> [raw requirement tables]
    modifiers: dict = field(default_factory=dict)     # name -> ModifierDef
    check_defs: dict = field(default_factory=dict)    # name -> CheckDef (checks written as data)
    toolbox: Optional[Toolbox] = None                 # the Python primitives these rules were checked against
    event_classes: dict = field(default_factory=dict)    # built by skirmish from `events`
    command_classes: dict = field(default_factory=dict)  # built by skirmish from `commands`

    def abilities(self):
        """Every activatable thing, whatever its source: (kind, name, SpellDef)."""
        yield from (("spell", n, s) for n, s in self.spells.items())
        yield from (("feat", n, f.ability) for n, f in self.feats.items() if f.ability)
        yield from (("item", n, i.ability) for n, i in self.items.items() if i.ability)

    def event_fields(self):
        """Event name -> field names (tags excluded): what a rule's condition can read."""
        return {n: list(e.fields) for n, e in self.events.items()}


# --------------------------------------------------------------------------- reading files

def read_file(path):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RulesError(f"cannot read rules file {path}: {exc}") from exc
    return parse_text(text, path.suffix.lstrip(".").lower() or "toml", str(path))


def parse_text(text, fmt="toml", source="<text>"):
    try:
        if fmt == "json":
            return json.loads(text)
        if fmt == "toml":
            if tomllib is None:
                raise RulesError(f"{source}: TOML needs Python 3.11+ (or write the file as JSON)")
            return tomllib.loads(text)
    except (json.JSONDecodeError, getattr(tomllib, "TOMLDecodeError", ValueError)) as exc:
        raise RulesError(f"{source}: {exc}") from exc
    raise RulesError(f"{source}: unknown rules format '{fmt}' (use .toml or .json)")


# --------------------------------------------------------------------------- the loader

class _StepCtx:
    """Where a step is being read: the names it may use, and its scope (spell, effect or command)."""

    def __init__(self, names, scope):
        self.names, self.scope = frozenset(names), scope

    @property
    def in_effect(self):
        return self.scope == "effect"


def _freeze(value):
    """TOML/JSON lists become tuples, so defaults are immutable and shareable."""
    return tuple(_freeze(v) for v in value) if isinstance(value, list) else value


def _type_ok(value, spec):
    """Does `value` have the shape CONFIG_SCHEMA describes?"""
    if spec is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if spec is str:
        return isinstance(value, str)
    if spec is dict:
        return isinstance(value, dict)
    if isinstance(spec, list):
        return isinstance(value, list) and all(_type_ok(v, spec[0]) for v in value)
    if isinstance(spec, dict):
        (kt, vt), = spec.items()
        return isinstance(value, dict) and all(_type_ok(k, kt) and _type_ok(v, vt) for k, v in value.items())
    return False


def _describe(spec):
    if isinstance(spec, list):
        return f"a list of {_describe(spec[0])}s"
    if isinstance(spec, dict):
        (kt, vt), = spec.items()
        return f"a table of {_describe(kt)} -> {_describe(vt)}"
    return {int: "a whole number", str: "a string", dict: "a table"}[spec]


class RulesLoader:
    """Collects entries from any number of files, then cross-checks them in finish().

    `toolbox` holds the Python primitives (checks, validators, verbs) a rules file may name;
    it defaults to registry.REGISTRY."""

    def __init__(self, toolbox=None):
        self.tb = toolbox or REGISTRY
        self.rules = Ruleset(toolbox=self.tb)
        # every callable name an expression may use -> (min args, max args)
        self.functions = {n: (e.min_args, e.max_args) for n, e in ((n, self.tb.checks[n]) for n in self.tb.checks)}
        self._cfg = {}                            # [config] merged over all files
        self._refs = []                           # (effect name, where) from `apply` steps
        self._cur = None                          # expressions of the effect being parsed
        self._declared = None

    # ---- public API
    def add_file(self, path):
        self.add(read_file(path), str(path))

    def add_text(self, text, fmt="toml", source="<text>"):
        self.add(parse_text(text, fmt, source), source)

    def add(self, data, source):
        if not isinstance(data, dict):
            raise RulesError(f"{source}: the file must contain tables like [spell.name]")
        self._keys(data, {"meta", "config", "check", "event", "modifier", "effect", "feat", "item",
                          "spell", "guard", "command"}, source)
        self._meta(data.get("meta") or {}, source)
        self._config(data.get("config") or {}, source)
        # vocabulary first (checks, events, modifiers), so the content below can use it
        for name, t in (data.get("check") or {}).items():
            self._check(name, t, source)
        for name, t in (data.get("event") or {}).items():
            self._event_def(name, t, source)
        for name, t in (data.get("modifier") or {}).items():
            self._modifier(name, t, source)
        for name, t in (data.get("effect") or {}).items():
            self._effect(name, t, source)
        for name, t in (data.get("feat") or {}).items():
            self._feat(name, t, source)
        for name, t in (data.get("item") or {}).items():
            self._item(name, t, source)
        for name, t in (data.get("spell") or {}).items():
            self._spell(name, t, source)
        for name, t in (data.get("guard") or {}).items():
            self._guard(name, t, source)
        for name, t in (data.get("command") or {}).items():
            self._command(name, t, source)

    def _meta(self, meta, source):
        where = f"{source}: meta"
        self._keys(meta, {"damage_types"}, where)
        types = meta.get("damage_types", [])
        if not (isinstance(types, list) and all(isinstance(t, str) and NAME_RE.match(t) for t in types)):
            raise RulesError(f"{where} > damage_types: a list of lowercase names, like [\"fire\", \"cold\"]")
        self.rules.damage_types |= set(types)

    def _config(self, cfg, source):
        where = f"{source}: config"
        self._keys(cfg, set(CONFIG_SCHEMA), where)
        for key, value in cfg.items():
            if not _type_ok(value, CONFIG_SCHEMA[key]):
                raise RulesError(f"{where} > {key}: expected {_describe(CONFIG_SCHEMA[key])}, got {value!r}")
            if isinstance(value, dict) and isinstance(self._cfg.get(key), dict):
                self._cfg[key] = {**self._cfg[key], **value}       # tables merge across files
            else:
                self._cfg[key] = value

    def _c(self, key):
        """A [config] value that parsing needs now."""
        if key not in self._cfg:
            raise RulesError(f"config.{key} is not set: define it in a [config] table "
                             f"(core.toml has them all; load it first)")
        return self._cfg[key]

    def finish(self):
        r = self.rules
        r.config = self._build_config()
        cfg = r.config
        for name, where in self._refs:
            if name not in r.effects:
                raise RulesError(f"{where}: unknown effect '{name}'{_suggest(name, r.effects)}")
        for kind, name, ab in r.abilities():
            if ab.concentration and cfg.concentration_effect not in r.effects:
                raise RulesError(f"{ab.origin}: {kind} '{name}' needs concentration, but no effect "
                                 f"named '{cfg.concentration_effect}' is defined")
        for m in REQUIRED_MODIFIERS:
            if m not in r.modifiers:
                raise RulesError(f"the engine needs a [modifier.{m}] entry (core.toml defines it)")
        r.globals = [n for n, e in r.effects.items() if e.is_global]
        r.reaction_events = {ab.trigger.event for _, _, ab in r.abilities() if ab.trigger}
        return r

    def _build_config(self):
        missing = [k for k in CONFIG_SCHEMA if k not in self._cfg]
        if missing:
            raise RulesError(f"config is missing: {', '.join(missing)} (core.toml defines them all)")
        c = self._cfg
        where = "config"
        events = self.rules.events

        def need(cond, msg):
            if not cond:
                raise RulesError(f"{where}: {msg}")

        need(c["reaction_resource"] in c["resources"], f"reaction_resource '{c['reaction_resource']}' "
             f"is not one of resources {c['resources']}")
        for key in ("movement_counter", "dash_counter"):
            need(c[key] in c["turn_counters"], f"{key} '{c[key]}' is not one of turn_counters")
        for key in ("pack_slot", "weapon_slot"):
            need(c[key] in c["slots"], f"{key} '{c[key]}' is not a slot (slots: {', '.join(c['slots'])})")
        need(c["default_feat_category"] in c["feat_categories"],
             f"default_feat_category '{c['default_feat_category']}' is not one of feat_categories")
        for key in ("bright_light", "dim_light"):
            need(c[key] in c["light_levels"], f"{key} '{c[key]}' is not one of light_levels")
        need(set(c["tags"]) == set(TAG_ROLES), f"tags needs exactly these keys: {', '.join(TAG_ROLES)}")
        need(set(c["roles"]) == set(ROLE_FIELDS), "roles needs exactly these keys: "
             + ", ".join(sorted(ROLE_FIELDS)))
        need(set(c["ability_roles"]) == set(ABILITY_KINDS),
             f"ability_roles needs exactly these keys: {', '.join(ABILITY_KINDS)}")
        for g in c["default_guards"]:
            need(g in self.rules.guards, f"default_guards names unknown guard '{g}'")

        def event_for(role, event, required, extra_ok, what):
            ev = events.get(event)
            need(ev is not None, f"{what} names unknown event '{event}'{_suggest(event, events)}")
            lacking = required - set(ev.fields)
            need(not lacking, f"{what}: event '{event}' lacks field(s) the engine supplies: "
                 f"{', '.join(sorted(lacking))}")
            extra = [f for f in ev.fields if f not in required | extra_ok and f not in ev.defaults]
            need(not extra, f"{what}: event '{event}' has field(s) the engine does not supply, "
                 f"so they need defaults: {', '.join(extra)}")

        for role, event in c["roles"].items():
            event_for(role, event, ROLE_FIELDS[role], set(), f"roles.{role}")
        for kind, spec in c["ability_roles"].items():
            what = f"ability_roles.{kind}"
            bad = set(spec) - {"declared", "fizzled", "name_field"}
            need(not bad and len(spec) == 3, f"{what} needs exactly declared, fizzled and name_field")
            nf = spec["name_field"]
            event_for(kind, spec["declared"], ABILITY_ROLE_FIELDS["declared"] | {nf}, set(), what + ".declared")
            event_for(kind, spec["fizzled"], ABILITY_ROLE_FIELDS["fizzled"], {"kind", "name", nf}, what + ".fizzled")
        dc = compile_expr(c["default_save_dc"], names={"caster", "target", "round"},
                          functions=self.functions, where="config > default_save_dc")
        known = set(CONFIG_SCHEMA) - {"default_save_dc"}
        return Config(default_save_dc=dc, **{k: (tuple(v) if isinstance(v, list) else v)
                                              for k, v in c.items() if k in known})

    # ---- helpers
    def _keys(self, table, allowed, where):
        if not isinstance(table, dict):
            raise RulesError(f"{where}: expected a table, got {table!r}")
        for k in table:
            if k not in allowed:
                raise RulesError(f"{where}: unknown key '{k}'{_suggest(k, allowed)}; "
                                 f"allowed: {', '.join(sorted(allowed))}")

    def _name(self, name, kind, where):
        if not NAME_RE.match(name):
            raise RulesError(f"{where}: {kind} name '{name}' must be lowercase letters, digits, "
                             f"and underscores, starting with a letter")

    def _stores(self):
        r = self.rules
        return (("spell", r.spells), ("effect", r.effects), ("feat", r.feats), ("item", r.items))

    def _claim(self, name, table, kind, origin):
        """A name may be used once. Spells and plain effects may share a name (a spell conventionally
        applies the effect of the same name); feats and items may not share one with anything,
        because they register a passive effect under their own name."""
        for label, store in self._stores():
            if name not in store:
                continue
            old = store[name]
            if label == "effect" and old.source_kind:
                label = old.source_kind                   # the passive part of a feat or item: say so
            same = label == kind
            if {kind, label} == {"spell", "effect"}:
                continue
            if same and table.get("replace"):
                continue
            hint = "add replace = true to override it" if same else \
                "spells, feats, items and effects (except a spell and an effect) need different names"
            article = "an" if label[0] in "aeiou" else "a"
            raise RulesError(f"{origin}: {kind} '{name}' is already defined as {article} {label} in "
                             f"{old.origin}; {hint}")
        if table.get("replace"):                          # drop the passive effect the old entry registered
            old_fx = self.rules.effects.get(name)
            if old_fx is not None and old_fx.source_kind == kind:
                del self.rules.effects[name]

    def _unique(self, name, store, kind, table, origin):
        if name in store and not table.get("replace"):
            raise RulesError(f"{origin}: {kind} '{name}' is already defined in {store[name].origin}; "
                             f"add replace = true to override it")

    def _x(self, value, names, where):
        if isinstance(value, bool):
            src = "True" if value else "False"
        elif isinstance(value, (int, float)):
            src = repr(value)
        elif isinstance(value, str):
            src = value
        else:
            raise RulesError(f"{where}: expected a number or an expression string, got {value!r}")
        e = compile_expr(src, names=names, functions=self.functions, where=where)
        if self._cur is not None:
            self._cur.append(e)
        return e

    def _amount(self, value, names, where, typed):
        """Damage or healing: a number, dice with optional types, or an expression."""
        types = self.rules.damage_types
        if isinstance(value, int) and not isinstance(value, bool):
            return parse_damage(str(value), where, types, typed)
        if isinstance(value, str) and looks_like_dice(value):
            try:
                return parse_damage(value, where, types, typed)
            except RulesError as dice_error:
                try:
                    return self._x(value, names, where)       # "2 if x else 1" starts like dice
                except RulesError:
                    raise dice_error from None
        return self._x(value, names, where)

    def _tags(self, value, where):
        if not (isinstance(value, list) and all(isinstance(t, str) for t in value)):
            raise RulesError(f"{where}: tags must be a list of strings, like [\"fire\", \"ranged\"]")
        return frozenset(value)

    def _event_vars(self, event, where):
        ev = self.rules.events.get(event)
        if ev is None:
            raise RulesError(f"{where}: unknown event '{event}'{_suggest(event, self.rules.events)}")
        return {ev.aliases.get(f, f) for f in ev.fields} | {"tags"}

    def _field_list(self, t, where, reserved=()):
        """`fields`, `defaults` and `optional` of an event or a command."""
        fields = t.get("fields")
        if not (isinstance(fields, list) and all(isinstance(f, str) for f in fields)):
            raise RulesError(f"{where}: fields = [\"name\", ...] (a list of field names) is required")
        for f in fields:
            if not FIELD_RE.match(f):
                raise RulesError(f"{where} > fields: '{f}' must be lowercase letters, digits and underscores")
            if f in reserved or f == "tags":
                raise RulesError(f"{where} > fields: '{f}' is reserved")
        if len(set(fields)) != len(fields):
            raise RulesError(f"{where} > fields: a field is listed twice")
        defaults = {k: _freeze(v) for k, v in (t.get("defaults") or {}).items()}
        opt = t.get("optional", [])
        if not (isinstance(opt, list) and all(isinstance(o, str) for o in opt)):
            raise RulesError(f"{where} > optional: a list of field names that default to none")
        for o in opt:
            if o in defaults:
                raise RulesError(f"{where}: '{o}' is both optional and has a default")
            defaults[o] = None
        for k in defaults:
            if k not in fields:
                raise RulesError(f"{where}: default for '{k}', which is not a field{_suggest(k, fields)}")
        seen_default = None
        for f in fields:
            if f in defaults:
                seen_default = seen_default or f
            elif seen_default:
                raise RulesError(f"{where} > fields: '{f}' has no default but follows '{seen_default}', "
                                 f"which has one; put fields with defaults last")
        return tuple(fields), defaults

    # ---- checks (predicates written as data)
    def _check(self, name, t, origin):
        where = f"{origin}: check '{name}'"
        self._name(name, "check", where)
        self._keys(t, {"args", "expr", "text", "replace"}, where)
        if (name in self.rules.check_defs or name in self.tb.checks) and not t.get("replace"):
            old = self.rules.check_defs[name].origin if name in self.rules.check_defs else "the engine (Python)"
            raise RulesError(f"{where}: already defined in {old}; add replace = true to override it")
        args = t.get("args", [])
        if not (isinstance(args, list) and all(isinstance(a, str) and NAME_RE.match(a) for a in args)):
            raise RulesError(f"{where} > args: a list of lowercase names, like [\"c\"]")
        if len(set(args)) != len(args):
            raise RulesError(f"{where} > args: an argument is listed twice")
        for a in args:
            if a in self.functions:
                raise RulesError(f"{where} > args: '{a}' is also the name of a check; pick another")
        if "expr" not in t:
            raise RulesError(f"{where}: needs expr = \"...\"")
        expr = compile_expr(str(t["expr"]), names=set(args) | {"round"}, functions=self.functions,
                            where=where + " > expr")
        if name in expr.calls:
            raise RulesError(f"{where} > expr: a check cannot call itself")
        self.rules.check_defs[name] = CheckDef(name, tuple(args), expr, str(t.get("text", "")), origin)
        self.functions[name] = (len(args), len(args))

    # ---- events and modifiers (vocabulary)
    def _event_def(self, name, t, origin):
        where = f"{origin}: event '{name}'"
        if not EVENT_NAME_RE.match(name):
            raise RulesError(f"{where}: event names are CamelCase, like 'SpellDeclared'")
        self._keys(t, {"fields", "defaults", "optional", "aliases", "text", "replace"}, where)
        self._unique(name, self.rules.events, "event", t, origin)
        if name in self.rules.commands:
            raise RulesError(f"{where}: a command is already named '{name}'; events and commands need different names")
        fields, defaults = self._field_list(t, where)
        aliases = t.get("aliases") or {}
        self._keys(aliases, set(fields), where + " > aliases")
        for f, a in aliases.items():
            if not isinstance(a, str) or not FIELD_RE.match(a) or a in fields or a == "tags":
                raise RulesError(f"{where} > aliases.{f}: '{a}' must be a new lowercase name")
        self.rules.events[name] = EventDef(name, fields, defaults, dict(aliases), str(t.get("text", "")), origin)

    def _modifier(self, name, t, origin):
        where = f"{origin}: modifier '{name}'"
        self._name(name, "modifier", where)
        self._keys(t, {"vars", "ops", "add", "mul_vars", "text", "replace"}, where)
        self._unique(name, self.rules.modifiers, "modifier", t, origin)
        names = {}
        for key in ("vars", "mul_vars"):
            v = t.get(key, [])
            if not (isinstance(v, list) and all(isinstance(x, str) and FIELD_RE.match(x) for x in v)):
                raise RulesError(f"{where} > {key}: a list of variable names")
            names[key] = tuple(v)
        ops = t.get("ops")
        if not (isinstance(ops, list) and ops and all(o in MOD_OPS for o in ops)):
            raise RulesError(f"{where} > ops: a non-empty list of: {', '.join(MOD_OPS)}")
        add = t.get("add", "number")
        if add not in ("number", "dice"):
            raise RulesError(f"{where} > add: \"number\" or \"dice\"")
        if add == "dice" and "add" not in ops:
            raise RulesError(f"{where}: add = \"dice\" needs \"add\" in ops")
        if names["mul_vars"] and "mul" not in ops:
            raise RulesError(f"{where}: mul_vars needs \"mul\" in ops")
        self.rules.modifiers[name] = ModifierDef(name, names["vars"], tuple(ops), add, names["mul_vars"],
                                                 str(t.get("text", "")), origin)

    # ---- effects
    _PASSIVE_KEYS = {"data", "light", "modify", "on", "tags"}

    def _effect(self, name, t, origin):
        where = f"{origin}: effect '{name}'"
        self._name(name, "effect", where)
        self._keys(t, {"text", "tags", "global", "data", "light", "duration", "modify", "on",
                       "end_on", "replace"}, where)
        self._claim(name, t, "effect", origin)
        is_global = bool(t.get("global", False))
        if is_global:
            for k in ("data", "light", "duration", "end_on"):
                if k in t:
                    raise RulesError(f"{where}: a global rule is always on, so it cannot have '{k}'")
        self.rules.effects[name] = self._effect_body(name, t, where, origin, is_global)

    def _effect_body(self, name, t, where, origin, is_global=False):
        """The passive machinery shared by effects, feats and items."""
        self._cur, self._declared = [], set()
        d = EffectDef(name, tags=self._tags(t.get("tags", []), where + " > tags"),
                      text=str(t.get("text", "")), is_global=is_global, origin=origin)

        base = EFFECT_VARS
        init_names = {"owner", "creator", "round"}
        for k, v in (t.get("data") or {}).items():
            d.data[k] = self._x(v, init_names, f"{where} > data.{k}")
            self._declared.add(k)

        if "duration" in t:
            dur = t["duration"]
            self._keys(dur, {"rounds"}, where + " > duration")
            n = dur.get("rounds")
            if not isinstance(n, int) or n < 1:
                raise RulesError(f"{where} > duration: rounds must be a whole number of at least 1")
            d.data["expires"] = self._x(f"round + {n}", init_names, where + " > duration")
            self._declared.add("expires")
            d.end_on.append(EndRule(self._c("roles")["round_started"],
                                    self._x("round >= data['expires']", base | {"round"},
                                            where + " > duration"), None))

        if "light" in t:
            lt = t["light"]
            self._keys(lt, {"bright", "dim"}, where + " > light")
            b, dm = lt.get("bright"), lt.get("dim")
            if not (isinstance(b, int) and isinstance(dm, int) and 0 <= b <= dm):
                raise RulesError(f"{where} > light: needs whole numbers with 0 <= bright <= dim")
            d.light = (b, dm)

        for i, m in enumerate(t.get("modify", [])):
            d.mods.append(self._mod(m, base, f"{where} > modify[{i}]"))

        for i, m in enumerate(t.get("end_on", [])):
            w = f"{where} > end_on[{i}]"
            self._keys(m, {"event", "when", "reason"}, w)
            ev = self._event(m, w)
            names = base | self._event_vars(ev, w)
            when = self._x(m["when"], names, w + " > when") if "when" in m else None
            d.end_on.append(EndRule(ev, when, m.get("reason")))

        for i, m in enumerate(t.get("on", [])):
            w = f"{where} > on[{i}]"
            self._keys(m, {"event", "when", "do"}, w)
            ev = self._event(m, w)
            names = base | self._event_vars(ev, w)
            when = self._x(m["when"], names, w + " > when") if "when" in m else None
            steps = self._steps(m.get("do", []), _StepCtx(names, "effect"), w + " > do")
            d.triggers.append(TriggerRule(ev, when, steps))

        for e in self._cur:
            for key in e.data_keys:
                if key not in self._declared:
                    raise RulesError(f"{e.where}: uses data['{key}'], but the effect never defines it "
                                     f"(add it under data = {{ ... }} or set it in a step)")
        self._cur = self._declared = None
        return d

    def _passive(self, name, t, where, origin, kind):
        """A feat's or item's passive part: an effect of the same name, applied while it is in force."""
        passive = {k: v for k, v in t.items() if k in self._PASSIVE_KEYS}
        if not any(k in passive for k in ("data", "light", "modify", "on")):
            return False
        d = self._effect_body(name, {**passive, "text": t.get("text", "")}, where, origin)
        d.source_kind = kind
        self.rules.effects[name] = d
        return True

    def _feat(self, name, t, origin):
        where = f"{origin}: feat '{name}'"
        self._name(name, "feat", where)
        self._keys(t, {"text", "category", "uses", "tags", "data", "light", "modify", "on",
                       "ability", "replace"}, where)
        self._claim(name, t, "feat", origin)
        categories = self._c("feat_categories")
        category = t.get("category", self._c("default_feat_category"))
        if category not in categories:
            raise RulesError(f"{where}: category must be one of {', '.join(categories)}, got {category!r}")
        uses = t.get("uses")
        if uses is not None and (not isinstance(uses, int) or isinstance(uses, bool) or uses < 1):
            raise RulesError(f"{where}: uses must be a whole number of at least 1 (per battle)")
        tags = self._tags(t.get("tags", []), where + " > tags")
        has_effect = self._passive(name, t, where, origin, "feat")
        ability = self._ability(name, t["ability"], origin, "feat", where + " > ability",
                                text=str(t.get("text", "")), parent_tags=tags) if "ability" in t else None
        if not has_effect and ability is None:
            raise RulesError(f"{where}: a feat needs a passive part (modify, on, data or light) or an ability")
        if uses is not None and ability is None:
            raise RulesError(f"{where}: 'uses' counts uses of the feat's ability, but it has none")
        self.rules.feats[name] = FeatDef(name, category, str(t.get("text", "")), tags, uses, ability,
                                         has_effect, origin)

    def _item(self, name, t, origin):
        where = f"{origin}: item '{name}'"
        self._name(name, "item", where)
        self._keys(t, {"text", "slot", "tags", "weapon", "charges", "consumable", "data", "light",
                       "modify", "on", "ability", "replace"}, where)
        self._claim(name, t, "item", origin)
        slots, pack, weapon_slot = self._c("slots"), self._c("pack_slot"), self._c("weapon_slot")
        slot = t.get("slot", pack)
        if slot not in slots:
            raise RulesError(f"{where}: slot must be one of {', '.join(slots)}{_suggest(str(slot), slots)}")
        tags = self._tags(t.get("tags", []), where + " > tags")
        weapon = None
        if "weapon" in t:
            if slot != weapon_slot:
                raise RulesError(f"{where}: only items in the '{weapon_slot}' slot have a weapon = {{ ... }}")
            weapon = self._weapon(t["weapon"], where + " > weapon")
        elif slot == weapon_slot:
            raise RulesError(f"{where}: a weapon needs weapon = {{ damage = \"1d8 slashing\" }}")
        passive = any(k in t for k in ("data", "light", "modify", "on"))
        if passive and slot == pack:
            raise RulesError(f"{where}: an item that is only carried (slot = \"{pack}\") has no passive part; "
                             f"give it a slot so it can be equipped")
        consumable = bool(t.get("consumable", False))
        charges = t.get("charges")
        if consumable and charges is None:
            charges = 1
        if charges is not None and (not isinstance(charges, int) or isinstance(charges, bool) or charges < 1):
            raise RulesError(f"{where}: charges must be a whole number of at least 1")
        has_effect = self._passive(name, t, where, origin, "item")
        ability = self._ability(name, t["ability"], origin, "item", where + " > ability",
                                text=str(t.get("text", "")), parent_tags=tags) if "ability" in t else None
        if (consumable or charges is not None) and ability is None:
            raise RulesError(f"{where}: charges and consumable need an ability to use")
        self.rules.items[name] = ItemDef(name, slot, str(t.get("text", "")), tags, charges, consumable,
                                         weapon, ability, has_effect, origin)

    def _weapon(self, w, where):
        self._keys(w, {"damage", "ranged", "range", "bonus"}, where)
        if "damage" not in w:
            raise RulesError(f"{where}: needs damage = \"1d8 slashing\"")
        spec = parse_damage(w["damage"], where + " > damage", self.rules.damage_types)
        ranged = bool(w.get("ranged", False))
        rng = w.get("range", 0)
        if not isinstance(rng, int) or isinstance(rng, bool) or rng < 0 or (ranged and rng < 1):
            raise RulesError(f"{where}: a ranged weapon needs range = <units>")
        bonus = w.get("bonus", 0)
        if not isinstance(bonus, int) or isinstance(bonus, bool):
            raise RulesError(f"{where}: bonus must be a whole number")
        return WeaponDef(spec, ranged, rng, bonus)

    def _event(self, table, where):
        if "event" not in table:
            raise RulesError(f"{where}: needs event = \"EventName\"")
        ev = table["event"]
        self._event_vars(ev, where)
        return ev

    def _mod(self, m, base, where):
        self._keys(m, {"on", "when", "add", "mul", "type", "advantage", "disadvantage", "hides"}, where)
        on = m.get("on")
        mods = self.rules.modifiers
        if on not in mods:
            raise RulesError(f"{where}: 'on' must be one of {', '.join(sorted(mods))}{_suggest(str(on), mods)}")
        md = mods[on]
        names = base | set(md.vars)
        if "mul" in m:
            names = names | set(md.mul_vars)                 # a multiplier may see e.g. the damage type
        rule = ModRule(on)
        if "when" in m:
            rule.when = self._x(m["when"], names, where + " > when")
        if "add" in m:
            if "add" not in md.ops:
                raise RulesError(f"{where}: 'add' does not apply to '{on}'")
            if md.add == "dice":
                rule.add = self._amount(m["add"], names, where + " > add", typed=True)
            else:
                rule.add = self._x(m["add"], names, where + " > add")
        if "mul" in m:
            if "mul" not in md.ops:
                raise RulesError(f"{where}: 'mul' does not apply to '{on}'")
            if "add" in m:
                raise RulesError(f"{where}: a modifier either adds or multiplies; write two modifiers")
            rule.mul = self._x(m["mul"], names, where + " > mul")
        if "type" in m:
            if not (md.add == "dice" and "add" in m):
                raise RulesError(f"{where}: 'type' only applies to a modifier that adds typed damage")
            if isinstance(rule.add, DamageSpec) and any(p.type != UNTYPED for p in rule.add.parts):
                raise RulesError(f"{where}: give the damage type in 'add' or in 'type', not both")
            t = m["type"]
            if t not in self.rules.damage_types:
                raise RulesError(f"{where} > type: unknown damage type {t!r}"
                                 f"{_suggest(str(t), self.rules.damage_types)}")
            rule.type = t
        for key in ("advantage", "disadvantage"):
            if key in m:
                if key not in md.ops:
                    raise RulesError(f"{where}: '{key}' does not apply to '{on}'")
                if not isinstance(m[key], str) or not m[key]:
                    raise RulesError(f"{where}: {key} must be a short reason string, like \"flanking\"")
                setattr(rule, key, m[key])
        if m.get("hides"):
            if "hides" not in md.ops:
                raise RulesError(f"{where}: 'hides' does not apply to '{on}'")
            rule.hides = True
        if not (rule.add or rule.mul or rule.advantage or rule.disadvantage or rule.hides):
            raise RulesError(f"{where}: does nothing; give it one of: {', '.join(md.ops)}")
        return rule

    # ---- spells
    def _spell(self, name, t, origin):
        where = f"{origin}: spell '{name}'"
        self._name(name, "spell", where)
        self._keys(t, {"text", "cost", "tags", "target", "steps", "concentration", "trigger",
                       "replace"}, where)
        self._claim(name, t, "spell", origin)
        self.rules.spells[name] = self._ability(name, t, origin, "spell", where,
                                                text=str(t.get("text", "")))

    def _ability(self, name, t, origin, kind, where, text="", parent_tags=frozenset()):
        """The part shared by spells and the active side of feats and items: cost, target, steps."""
        if kind != "spell":
            self._keys(t, {"cost", "target", "steps", "tags", "concentration", "trigger"}, where)
        costs = self._c("resources")
        cost = t.get("cost")
        if cost not in costs:
            raise RulesError(f"{where}: cost must be one of {', '.join(costs)}, got {cost!r}")
        target = self._target(t.get("target"), where + " > target")
        names = set(SPELL_VARS)
        trigger = None
        if cost == self._c("reaction_resource"):
            if "trigger" not in t:
                raise RulesError(f"{where}: a reaction needs trigger = {{ event = ..., when = ... }}")
            trigger, ev_names = self._trigger(t["trigger"], where + " > trigger")
            names |= {f"ev_{n}" for n in ev_names}
        elif "trigger" in t:
            raise RulesError(f"{where}: only reactions have a trigger")
        self._cur = None
        steps = self._steps(t.get("steps", []), _StepCtx(names, "spell"), where + " > steps")
        tags = frozenset(parent_tags) | self._tags(t.get("tags", []), where + " > tags")
        return SpellDef(name, cost, target, steps, tags=tags,
                        concentration=bool(t.get("concentration", False)), text=text,
                        trigger=trigger, origin=origin, kind=kind)

    def _target(self, t, where):
        if t is None:
            raise RulesError(f"{where}: missing; use target = {{ kind = \"creature\", range = 60 }}")
        kind = t.get("kind") if isinstance(t, dict) else None
        kind = "cell" if kind == "area" else kind
        allowed = {"creature": {"kind", "range", "sight"}, "allies": {"kind", "range", "max"},
                   "cell": {"kind", "range", "radius", "per_target", "exclude_allies"},
                   "self": {"kind"}}
        if kind not in allowed:
            raise RulesError(f"{where}: kind must be one of creature, allies, cell, self; got {kind!r}")
        self._keys(t, allowed[kind] | ({"kind"}), where)
        spec = TargetSpec(kind)
        if kind != "self":
            rng = t.get("range")
            if not isinstance(rng, int) or rng < 0:
                raise RulesError(f"{where}: range must be a whole number of units")
            spec.range = rng
        if kind == "creature":
            spec.sight = bool(t.get("sight", False))
        if kind == "allies":
            spec.max = t.get("max", 6)
            if not isinstance(spec.max, int) or spec.max < 1:
                raise RulesError(f"{where}: max must be a whole number of at least 1")
        if kind == "cell":
            spec.radius = t.get("radius", 0)
            if not isinstance(spec.radius, int) or spec.radius < 0:
                raise RulesError(f"{where}: radius must be a whole number of units")
            spec.per_target = bool(t.get("per_target", True))
            spec.exclude_allies = bool(t.get("exclude_allies", False))
        return spec

    def _trigger(self, t, where):
        self._keys(t, {"event", "when", "target"}, where)
        ev = self._event(t, where)
        ev_names = self._event_vars(ev, where)
        names = {"caster", "round"} | ev_names
        when = self._x(t["when"], names, where + " > when") if "when" in t else None
        if "target" in t:
            target = self._x(t["target"], names, where + " > target")
        elif "target" in ev_names:
            target = self._x("target", names, where + " > target")
        else:
            raise RulesError(f"{where}: event '{ev}' has no 'target' field, so say who the spell "
                             f"applies to: target = \"actor\"")
        return Trigger(ev, when, target), ev_names

    # ---- commands and their guards
    def _req_shape(self, r, where):
        """A precondition is { when = expr, error = text } or { validator = name, args = [...] }."""
        self._keys(r, {"when", "error", "validator", "args"}, where)
        if ("when" in r) == ("validator" in r):
            raise RulesError(f"{where}: give either when = \"...\" (with error = \"...\") or validator = \"name\"")
        if "when" in r and not isinstance(r.get("error"), str):
            raise RulesError(f"{where}: a 'when' precondition needs error = \"why it failed\"")
        if "validator" in r and ("error" in r or "when" in r):
            raise RulesError(f"{where}: a validator supplies its own error message")

    def _guard(self, name, t, origin):
        where = f"{origin}: guard '{name}'"
        self._name(name, "guard", where)
        self._keys(t, {"requires", "text", "replace"}, where)
        if name in self.rules.guards and not t.get("replace"):
            raise RulesError(f"{where}: already defined; add replace = true to override it")
        reqs = t.get("requires", [])
        if not isinstance(reqs, list):
            raise RulesError(f"{where} > requires: must be a list")
        for i, r in enumerate(reqs):
            self._req_shape(r, f"{where} > requires[{i}]")
        self.rules.guards[name] = list(reqs)

    def _requirement(self, r, names, where):
        self._req_shape(r, where)
        if "validator" in r:
            v = r["validator"]
            entry = self.tb.validators.get(v)
            if entry is None:
                raise RulesError(f"{where}: unknown validator '{v}'{_suggest(str(v), self.tb.validators)}")
            args = tuple(self._x(a, names, f"{where} > args[{i}]") for i, a in enumerate(r.get("args", [])))
            if len(args) < entry.min_args or (entry.max_args is not None and len(args) > entry.max_args):
                raise RulesError(f"{where}: validator '{v}' takes {entry.min_args}"
                                 f"{'' if entry.max_args == entry.min_args else '+'} argument(s), got {len(args)}")
            return Requirement(validator=v, args=args)
        return Requirement(when=self._x(r["when"], names, where + " > when"), error=r["error"])

    def _command(self, name, t, origin):
        where = f"{origin}: command '{name}'"
        if not EVENT_NAME_RE.match(name):
            raise RulesError(f"{where}: command names are CamelCase, like 'UseItem'")
        self._keys(t, {"fields", "defaults", "optional", "actor", "guards", "requires", "do", "text",
                       "replace"}, where)
        self._unique(name, self.rules.commands, "command", t, origin)
        if name in self.rules.events:
            raise RulesError(f"{where}: an event is already named '{name}'; events and commands need different names")
        fields, defaults = self._field_list(t, where, reserved=COMMAND_BASE_VARS)
        actor = t.get("actor", "actor" if "actor" in fields else None)
        if actor is not None and actor not in fields:
            raise RulesError(f"{where}: actor = '{actor}' is not one of the fields")
        guards = t.get("guards", list(self._c("default_guards")))
        if not (isinstance(guards, list) and all(isinstance(g, str) for g in guards)):
            raise RulesError(f"{where} > guards: a list of [guard.*] names")
        names = set(fields) | COMMAND_BASE_VARS
        requires = []
        for g in guards:
            if g not in self.rules.guards:
                raise RulesError(f"{where} > guards: unknown guard '{g}'{_suggest(g, self.rules.guards)}")
            for i, r in enumerate(self.rules.guards[g]):
                requires.append(self._requirement(r, names, f"{where} > guard '{g}'[{i}]"))
        for i, r in enumerate(t.get("requires", [])):
            requires.append(self._requirement(r, names, f"{where} > requires[{i}]"))
        self._cur = None
        steps = self._steps(t.get("do", []), _StepCtx(names, "command"), where + " > do")
        self.rules.commands[name] = CommandDef(name, fields, defaults, actor, requires, steps,
                                               str(t.get("text", "")), origin)

    # ---- steps: one verb each; what a verb accepts and how it is read comes from the registry
    def _steps(self, items, sc, where):
        if not isinstance(items, list):
            raise RulesError(f"{where}: must be a list of steps")
        verbs = self.tb.verbs
        out = []
        for i, item in enumerate(items):
            w = f"{where}[{i}]"
            if not isinstance(item, dict):
                raise RulesError(f"{w}: a step is a table like {{ damage = 5 }}")
            found = [k for k in item if k in verbs]
            if len(found) != 1:
                raise RulesError(f"{w}: a step needs exactly one of {', '.join(verbs.names())}; "
                                 f"found {found or 'none'}")
            name = found[0]
            verb = verbs[name]
            if sc.scope not in verb.scopes:
                raise RulesError(f"{w}: '{name}' cannot be used in {'an' if sc.scope[0] in 'aeiou' else 'a'} {sc.scope} "
                                 f"(only in: {', '.join(s for s in SCOPES if s in verb.scopes)})")
            self._keys(item, {name, "when"} | set(verb.keys) | set(verb.blocks), w)
            step = Step(name)
            if "when" in item:
                step.when = self._x(item["when"], sc.names, w + " > when")
            for key in ("to", "from"):
                if key in item:
                    step.args[key] = self._x(item[key], sc.names, f"{w} > {key}")
            if "tags" in item:
                step.tags = self._tags(item["tags"], w + " > tags")
            if verb.parse:
                verb.parse(self, item, item[name], sc, w, step)
            for block in verb.blocks:
                if block in item:
                    step.blocks[block] = self._steps(item[block], sc, f"{w} > {block}")
            out.append(step)
        return out

    # ---- the small API verb parsers use (verbs live outside this module)
    def expr(self, value, sc, where):
        """Compile an expression (or number) in the step's scope."""
        return self._x(value, sc.names, where)

    def amount(self, value, sc, where, typed):
        return self._amount(value, sc.names, where, typed)

    def reference_effect(self, name, where):
        """Record that a step applies effect `name`; checked once every file has been read."""
        self._refs.append((name, where))

    def declare_data_key(self, key):
        """A `set` step defines this effect-data key."""
        self._declared.add(key)

    def event_def(self, name, where):
        ev = self.rules.events.get(name)
        if ev is None:
            raise RulesError(f"{where}: unknown event '{name}'{_suggest(str(name), self.rules.events)}")
        return ev
