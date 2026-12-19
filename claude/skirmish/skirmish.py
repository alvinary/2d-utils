"""skirmish.py - a small turn-based rules engine (commands -> events, rules as data).

Layers:
  1. geometry   : within(), Grid (neighbors, exact line of sight, Dijkstra)
  2. state      : Character, GameState, Effect, Light
  3. events     : classes built from [event.*] in the rules files, each with `tags`
  4. commands   : classes built from [command.*] in the rules files
  5. rules      : config, spells, effects, always-on rules, read from core.toml, rules.toml, ...
  6. Engine     : validate -> resolve -> emit events; effects react depth-first

Design rules
  * Commands are validated, then resolved atomically. Rejected commands change nothing.
  * Every Attack / Cast / Move first emits a *Declared event. Reactions to it run to
    completion (depth-first) before the command continues, and the command then
    re-validates (the actor may have been downed by thorns, say).
  * Nothing about a ruleset is named in this file. Events, commands, resources, slots, tags,
    derived values and which event the engine emits when are DATA (core.toml). What data can
    call is Python, registered in registry.py (checks, validators, step verbs; primitives.py has
    the stock ones). A new rule, event or command is a few lines of TOML; a new kind of
    predicate is one decorated function.
  * Spells and effects are DATA too, validated at load time. An effect can modify derived
    values, react to events, and end on events; a global effect is an always-on rule. Events carry
    tags, so rules can say "any attack", "poison", ...
  * Derived facts (AC, max hp, speed, light, visibility, incapacitated, threatened) are
    computed, never stored, so ending an effect cannot leave a stale value behind.
  * Dice are injected, so a trace is reproducible. Undo restores state and dice position.

Needs Python 3.11+ (tomllib; keyword-only dataclass fields). See RULES_FORMAT.md.
Assumptions where the rules text was silent are marked ASSUMPTION.
"""
from __future__ import annotations

import copy
import dataclasses
import functools
import heapq
import math
import random
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional

import primitives as _stock_primitives         # noqa: F401  (registers the stock checks, validators, verbs)
from registry import REGISTRY
from ruleset import (UNTYPED, DamageSpec, EffectDef, ExprError, FeatDef, ItemDef, RulesError,
                     RulesLoader, SpellDef, parse_damage)

# --------------------------------------------------------------------------- constants
# Geometry defaults only: a Grid built without a unit uses these, and the Engine then sets the
# grid's unit from config.unit. Everything else a ruleset might change is in [config].

UNIT = 5                 # world units per cell side
WALKABLE, OPAQUE = "Walkable", "Opaque"
EPS = 1e-9


# --------------------------------------------------------------------------- geometry

def within(a, b, range_units, unit=UNIT):
    """Exact Euclidean range test between cell centres, integer math only."""
    dx, dy = (a[0] - b[0]) * unit, (a[1] - b[1]) * unit
    return dx * dx + dy * dy <= range_units * range_units


class Grid:
    """cells: {(x, y): [tags]}. A missing cell is unwalkable and opaque."""

    def __init__(self, cells, unit=UNIT):
        self.cells = {c: list(t) for c, t in cells.items()}
        self.unit = unit                      # world units per cell side (the Engine sets it from config.unit)

    def __eq__(self, other):
        return isinstance(other, Grid) and self.cells == other.cells

    @classmethod
    def open(cls, w, h, walls=(), unit=UNIT):
        walls = set(walls)
        cells = {}
        for xy in product(range(w), range(h)):
            cells[xy] = ["Wall", OPAQUE] if xy in walls else [WALKABLE]
        return cls(cells, unit)

    def walkable(self, c):
        return WALKABLE in self.cells.get(c, ())

    def opaque(self, c):
        return c not in self.cells or OPAQUE in self.cells[c]

    def neighbors(self, cell):
        x, y = cell
        out = []
        for dx, dy in product((-1, 0, 1), repeat=2):
            if (dx, dy) == (0, 0) or not self.walkable((x + dx, y + dy)):
                continue
            if dx and dy and not (self.walkable((x + dx, y)) and self.walkable((x, y + dy))):
                continue                      # no corner cutting
            out.append((x + dx, y + dy))
        return out

    def step_cost(self, a, b):
        return self.unit * (math.sqrt(2) if a[0] != b[0] and a[1] != b[1] else 1)

    def segment_cells(self, a, b):
        """Exact grid traversal between two cell centres (tile indices in and out).
        At an exact corner crossing both side cells are recorded."""
        x, y = a
        dx, dy = b[0] - x, b[1] - y
        sx, sy = (1 if dx > 0 else -1), (1 if dy > 0 else -1)
        nx, ny = abs(dx), abs(dy)
        i = j = 0
        cells = [(x, y)]
        while i < nx or j < ny:
            if j >= ny:
                x += sx; i += 1
            elif i >= nx:
                y += sy; j += 1
            else:
                p, q = (2 * i + 1) * ny, (2 * j + 1) * nx
                if p == q:
                    cells.append((x + sx, y))
                    cells.append((x, y + sy))
                    x += sx; y += sy; i += 1; j += 1
                elif p < q:
                    x += sx; i += 1
                else:
                    y += sy; j += 1
            cells.append((x, y))
        return cells

    def line_clear(self, a, b):
        return not any(self.opaque(c) for c in self.segment_cells(a, b))

    def shortest_path(self, start, goal, blocked=()):
        """Dijkstra. Returns the cells after `start` up to `goal`, or None."""
        blocked = set(blocked)
        dist, prev, heap = {start: 0.0}, {}, [(0.0, start)]
        while heap:
            d, cur = heapq.heappop(heap)
            if cur == goal:
                path = []
                while cur != start:
                    path.append(cur)
                    cur = prev[cur]
                return path[::-1]
            if d > dist.get(cur, math.inf):
                continue
            for n in self.neighbors(cur):
                if n in blocked:
                    continue
                nd = d + self.step_cost(cur, n)
                if nd < dist.get(n, math.inf) - EPS:
                    dist[n], prev[n] = nd, cur
                    heapq.heappush(heap, (nd, n))
        return None


# --------------------------------------------------------------------------- state

@dataclass
class Character:
    id: int
    name: str
    team: str
    cell: tuple
    hp: int
    base_max_hp: int = 0
    base_ac: int = 10
    base_speed: int = 30
    init: int = 10
    attack_bonus: int = 0
    weapon_damage: object = 4                      # the natural attack: a number or dice, "1d6 piercing"
    ranged: bool = False
    weapon_range: int = 60
    saves: dict = field(default_factory=lambda: {"DEX": 0, "CON": 0})
    spells: list = field(default_factory=list)
    spell_dc: int = 12
    action: bool = True
    bonus: bool = True
    reaction: bool = True
    feats: list = field(default_factory=list)      # what it IS: permanent, from rules [feat.*]
    items: list = field(default_factory=list)      # what it CARRIES: from rules [item.*]
    equipped: Optional[list] = None                # items worn/wielded; None = equip what fits at battle start
    innate: list = field(default_factory=list)     # raw effects it starts with (monster traits, traps)

    def __post_init__(self):
        if not self.base_max_hp:
            self.base_max_hp = self.hp


@dataclass
class Effect:
    id: int
    kind: str
    owner: int
    source: int
    created_round: int
    data: dict = field(default_factory=dict)
    bound_to: Optional[int] = None


@dataclass
class Light:
    id: int
    cell: tuple
    owner: int
    bright: int = 20
    dim: int = 40


@dataclass
class GameState:
    grid: Grid
    chars: dict
    ambient: Optional[int] = None          # index into config.light_levels; None = the brightest (Engine fills it)
    effects: dict = field(default_factory=dict)
    lights: dict = field(default_factory=dict)
    order: list = field(default_factory=list)
    idx: int = -1
    round: int = 0
    started: bool = False
    over: bool = False
    winner: Optional[str] = None
    # The next two could be effects
    last_attacked: dict = field(default_factory=dict)   # cid -> round
    counters: dict = field(default_factory=dict)        # counter name -> {cid: value}; see config.turn_counters
    next_effect: int = 1
    next_light: int = 1
    uses: dict = field(default_factory=dict)       # (creature id, feat/item name) -> uses left

    def counter(self, name):
        return self.counters.setdefault(name, {})

    moved = property(lambda self: self.counter("moved"))        # the movement counters, as before
    dashes = property(lambda self: self.counter("dashes"))


class DiceExhausted(RuntimeError):
    pass


class Dice:
    """script=[...] gives fixed results for every die in the order they are rolled (tests);
    otherwise a seeded RNG. A scripted value that no die of that size can show is an error."""

    def __init__(self, script=None, seed=0):
        self.script = list(script) if script is not None else None
        self.pos = 0
        self.rng = random.Random(seed)

    def roll(self, sides):
        if self.script is None:
            return self.rng.randint(1, sides)
        if self.pos >= len(self.script):
            raise DiceExhausted("dice script exhausted")
        value = self.script[self.pos]
        if not 1 <= value <= sides:
            raise ValueError(f"scripted die #{self.pos + 1} is {value}, which a d{sides} cannot roll")
        self.pos += 1
        return value

    def d20(self):
        return self.roll(20)

    @property
    def remaining(self):
        return None if self.script is None else len(self.script) - self.pos



# --------------------------------------------------------------------------- events and commands
# The classes are built from the rules (core.toml has the stock ones), so a ruleset can add events
# and commands without touching this file. `Event` is the shared base; commands are plain
# dataclasses. The stock ones are also importable from this module (see the end of the file):
# `from skirmish import Attack, Damaged`.

@dataclass
class Event:
    tags: frozenset = field(default_factory=frozenset, kw_only=True)

    @property
    def name(self):
        return type(self).__name__


@dataclass
class Result:
    ok: bool
    events: list
    reason: Optional[str] = None


def _field_specs(names, defaults):
    return [(f, object, dataclasses.field(default=defaults[f])) if f in defaults else (f, object)
            for f in names]


def build_classes(rules):
    """Make a dataclass for every [event.*] and [command.*] of `rules` (also done by load_rules)."""
    rules.event_classes = {}
    for name, d in rules.events.items():
        cls = dataclasses.make_dataclass(name, _field_specs(d.fields, d.defaults), bases=(Event,))
        cls.__module__ = __name__
        rules.event_classes[name] = cls
    rules.command_classes = {}
    for name, d in rules.commands.items():
        cls = dataclasses.make_dataclass(name, _field_specs(d.fields, d.defaults))
        cls.__module__ = __name__
        rules.command_classes[name] = cls
    return rules


def trace(events):
    """One line per event: handy when simulating encounters on paper."""
    return [f"{e.name}({', '.join(f'{k}={v}' for k, v in vars(e).items() if not (k == 'tags' and not v))})"
            for e in events]


# --------------------------------------------------------------------------- rules (data-driven)
# Config, events, commands, spells, effects and always-on rules are not written here: they are
# read from core.toml, rules.toml (and any extra files) by ruleset.py, which validates every
# condition when the file is loaded. Python supplies only what data can call: registry.py.

# (file, required): library.toml is optional so a folder without it still loads.
CORE_RULES = ((Path(__file__).with_name("core.toml"), True),
              (Path(__file__).with_name("rules.toml"), True),
              (Path(__file__).with_name("library.toml"), False))


def event_fields(rules=None):
    """Event name -> field names (tags excluded): what a rule's condition can read."""
    return (rules or DEFAULT_RULES).event_fields()


def load_rules(*paths, texts=(), core=True, registry=None):
    """Load the core rules plus any extra files (.toml or .json) and/or inline TOML texts.
    A name defined twice is an error unless the later entry says replace = true.
    `registry` is a registry.Toolbox with your own checks/validators/verbs (default: the stock one)."""
    loader = RulesLoader(registry or REGISTRY)
    if core:
        for path, required in CORE_RULES:
            if required or path.exists():
                loader.add_file(path)
    for p in paths:
        loader.add_file(p)
    for t in texts:
        loader.add_text(t)
    return build_classes(loader.finish())


try:
    DEFAULT_RULES = load_rules()
except RulesError as exc:
    needed = ' and '.join(p.name for p, req in CORE_RULES if req)
    raise RulesError(f"{exc}\n(the engine needs {needed} in the same folder as skirmish.py)") from None
SPELLS = DEFAULT_RULES.spells          # name -> SpellDef
KINDS = DEFAULT_RULES.effects          # name -> EffectDef
Spell, Kind = SpellDef, EffectDef
# The stock events and commands as module-level names: Attack, Cast, Damaged, ...
globals().update(DEFAULT_RULES.event_classes)
globals().update(DEFAULT_RULES.command_classes)


# --------------------------------------------------------------------------- engine

class ScriptedChooser:
    """Answers reaction prompts from a fixed list (spell name, or None to pass)."""

    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def __call__(self, engine, creature, options, event):
        self.prompts.append((creature, tuple(options)))
        return self.answers.pop(0) if self.answers else None


class Engine:
    def __init__(self, state, dice=None, chooser=None, rules=None):
        self.state = state
        self.dice = dice or Dice(seed=0)
        self.chooser = chooser or (lambda *a: None)
        self.rules = rules or DEFAULT_RULES
        if not self.rules.event_classes:
            build_classes(self.rules)
        self.cfg = self.rules.config
        self.verbs = self.rules.toolbox.verbs
        self.log = []
        self._depth = 0
        self._history = []
        self._in_visibility = False
        # the Python primitives, bound to this engine: game.checks['below_max_hp'](target)
        self.checks = self._make_checks()
        self.validators = {n: functools.partial(e.fn, self) for n in self.rules.toolbox.validators
                           for e in [self.rules.toolbox.validators[n]]}
        # ambient light and cell size come from the ruleset's config
        if state.ambient is None:
            state.ambient = self.cfg.bright_level
        state.grid.unit = self.cfg.unit
        # always-on rules are effects with no owner; they live outside the state
        self._globals = [Effect(-(i + 1), name, None, None, 0) for i, name in enumerate(self.rules.globals)]

    # ---- small helpers
    def ch(self, cid):
        return self.state.chars[cid]

    def allied(self, a, b):
        return self.ch(a).team == self.ch(b).team

    def key(self, cid):
        return (-self.ch(cid).init, cid)

    def within(self, a, b, range_units):
        return within(a, b, range_units, self.cfg.unit)

    @property
    def current(self):
        st = self.state
        return st.order[st.idx] if st.started and 0 <= st.idx < len(st.order) else None

    def has_effect(self, cid, kind):
        return any(x.owner == cid and x.kind == kind for x in self.state.effects.values())

    def incapacitated(self, cid):
        return self.ch(cid).hp <= 0 or any(
            x.owner == cid and self.cfg.incapacitating_tag in self.rules.effects[x.kind].tags
            for x in self.state.effects.values())

    # ---- resources and counters (names come from config)
    def has_resource(self, cid, resource):
        return getattr(self.ch(cid), resource, True)

    def counter(self, name, cid):
        return self.state.counter(name).get(cid, 0)

    def add_counter(self, name, cid, amount):
        self.state.counter(name)[cid] = self.counter(name, cid) + amount

    # ---- spells, feats and items: three sources, one kind of activatable ability
    def _ability_def(self, kind, name):
        if kind == "spell":
            return self.rules.spells.get(name)
        d = (self.rules.feats if kind == "feat" else self.rules.items).get(name)
        return d.ability if d else None

    def abilities(self, cid):
        """(kind, name, ability) for everything this creature could activate: the spells it knows,
        the abilities of its feats, and of the items it has equipped (or carries, for pack items)."""
        c, out = self.ch(cid), []
        for n in c.spells:
            if n in self.rules.spells:
                out.append(("spell", n, self.rules.spells[n]))
        for n in c.feats:
            d = self.rules.feats.get(n)
            if d and d.ability:
                out.append(("feat", n, d.ability))
        for n in c.items:
            d = self.rules.items.get(n)
            if d and d.ability and (d.slot == self.cfg.pack_slot or n in (c.equipped or [])):
                out.append(("item", n, d.ability))
        return out

    def uses_left(self, cid, kind, name):
        """Uses left per battle (feats) or charges (items); None when unlimited."""
        if kind == "spell":
            return None
        d = (self.rules.feats if kind == "feat" else self.rules.items)[name]
        limit = d.uses if kind == "feat" else d.charges
        return None if limit is None else self.state.uses.get((cid, name), limit)

    def weapon_of(self, cid):
        """The creature's current weapon: its equipped weapon item, else its natural attack."""
        c, cfg = self.ch(cid), self.cfg
        for name in c.equipped or []:
            item = self.rules.items.get(name)
            if item and item.weapon:
                w = item.weapon
                return SimpleNamespace(damage=w.damage, ranged=w.ranged,
                                       range=w.range if w.ranged else cfg.melee_reach, bonus=w.bonus,
                                       label=name, tags=item.tags)
        return SimpleNamespace(damage=c.weapon_damage, ranged=c.ranged,
                               range=c.weapon_range if c.ranged else cfg.melee_reach, bonus=0,
                               label=cfg.natural_weapon_label, tags=frozenset())

    def _all_effects(self):
        return self._globals + sorted(self.state.effects.values(), key=lambda x: x.id)

    # ---- expression environment
    def _make_checks(self):
        """name -> callable, every check an expression can call, bound to this engine. Checks written
        as data ([check.*]) are built on the same primitives; one with the name of a Python
        check replaces it."""
        tb, checks = self.rules.toolbox, {}
        for name in tb.checks:
            e = tb.checks[name]
            checks[name] = functools.partial(e.fn, self) if e.bind else e.fn
        for name, d in self.rules.check_defs.items():
            checks[name] = self._data_check(d)
        return checks

    def _data_check(self, d):
        def run(*args):
            return d.expr(self.env(**dict(zip(d.args, args))))
        return run

    @property
    def _funcs(self):
        return self.checks

    def env(self, **kw):
        """The variables and functions an expression sees: every check, `round`, then `kw`."""
        env = dict(self.checks)
        env["round"] = self.state.round
        env.update(kw)
        return env

    @staticmethod
    def _eff_env(eff):
        return {"owner": eff.owner, "creator": eff.source, "data": eff.data, "created": eff.created_round}

    def _ev_env(self, ev):
        alias = self.rules.events[ev.name].aliases
        return {alias.get(k, k): v for k, v in vars(ev).items()}

    def _command_env(self, cmd):
        return self.env(**{f.name: getattr(cmd, f.name) for f in dataclasses.fields(cmd)}, command=cmd)

    # ---- modifiers: effects and global rules change derived values
    def _mods(self, on, **ctx):
        """Every (effect, rule, env) whose modifier of kind `on` applies in this context."""
        md = self.rules.modifiers[on]
        if "tags" in md.vars:
            ctx.setdefault("tags", frozenset())
        hits = []
        for eff in self._all_effects():
            for rule in self.rules.effects[eff.kind].mods:
                if rule.on != on or (md.mul_vars and rule.mul is not None):
                    continue                          # multipliers of a per-kind modifier are applied per kind
                env = self.env(**self._eff_env(eff), **ctx)
                if rule.when is None or rule.when(env):
                    hits.append((eff, rule, env))
        return hits

    def modifiers(self, stat, **ctx):
        """Numeric bonuses as (effect name, value) pairs. Rolled damage is different: it has dice,
        types and resistances, so ask damage_adds() or just call damage()."""
        if self.rules.modifiers[stat].add == "dice":
            raise ValueError("damage modifiers can roll dice: use damage_adds() or damage()")
        out = []
        for eff, rule, env in self._mods(stat, **ctx):
            if rule.add is not None:
                v = int(rule.add(env))
                if v:
                    out.append((eff.kind, v))
        return out

    def damage_adds(self, source, target, tags=frozenset()):
        """Extra damage that effects add to a hit: (effect name, DamageSpec or expression value)."""
        return [(eff.kind, rule.add) for eff, rule, env in
                self._mods("damage", source=source, target=target, tags=frozenset(tags))
                if rule.add is not None]

    def _damage_muls(self, source, target, tags, dtype):
        """(effect, factor) for every resistance/vulnerability that applies to `dtype` damage."""
        out = []
        for eff in self._all_effects():
            for rule in self.rules.effects[eff.kind].mods:
                if rule.on != "damage" or rule.mul is None:
                    continue
                env = self.env(**self._eff_env(eff), source=source, target=target, tags=tags,
                               damage_type=dtype)
                if rule.when is None or rule.when(env):
                    out.append((eff, float(rule.mul(env))))
        return out

    def _roll_mods(self, on, **ctx):
        """(bonus, advantage reasons, disadvantage reasons) for an attack or save roll."""
        bonus, adv, dis = 0, [], []
        for eff, rule, env in self._mods(on, **ctx):
            if rule.add is not None:
                bonus += int(rule.add(env))
            if rule.advantage:
                adv.append(rule.advantage)
            if rule.disadvantage:
                dis.append(rule.disadvantage)
        return bonus, adv, dis

    def _roll(self, adv, dis):
        mode = "advantage" if adv and not dis else "disadvantage" if dis and not adv else "normal"
        rolls = tuple(self.dice.d20() for _ in range(1 if mode == "normal" else 2))
        pick = max(rolls) if mode == "advantage" else min(rolls) if mode == "disadvantage" else rolls[0]
        return mode, rolls, pick

    # ---- derived stats
    def max_hp(self, cid):
        return self.ch(cid).base_max_hp + sum(v for _, v in self.modifiers("max_hp", creature=cid))

    def light_level(self, cell):
        lvl, cfg = self.state.ambient, self.cfg
        for light in self.state.lights.values():
            if self.within(light.cell, cell, light.bright):
                lvl = max(lvl, cfg.bright_level)
            elif self.within(light.cell, cell, light.dim):
                lvl = max(lvl, cfg.dim_level)
        return lvl

    def ac(self, cid):
        return self.ch(cid).base_ac + sum(v for _, v in self.modifiers("ac", creature=cid))

    def speed(self, cid):
        s = self.ch(cid).base_speed
        for eff, rule, env in self._mods("speed", creature=cid):
            if rule.mul is not None:
                s *= rule.mul(env)
        return int(s)

    def movement_left(self, cid):
        cfg = self.cfg
        total = self.speed(cid) * (1 + self.counter(cfg.dash_counter, cid))
        return max(0, total - self.counter(cfg.movement_counter, cid))

    def threatened(self, cid):
        last = self.state.last_attacked.get(cid)
        return last is not None and self.state.round - last <= 1   # ASSUMPTION: this or last round

    def hidden(self, viewer, creature):
        """True if some visibility rule (darkness, invisibility, ...) hides `creature` from `viewer`."""
        self._in_visibility = True
        try:
            return any(rule.hides for _, rule, _ in self._mods("visibility", creature=creature, viewer=viewer))
        finally:
            self._in_visibility = False

    def can_see(self, a, b):
        if a == b:
            return True
        if self.hidden(a, b):
            return False
        return self.state.grid.line_clear(self.ch(a).cell, self.ch(b).cell)

    def can_see_in_rule(self, a, b):
        if self._in_visibility:
            raise RulesError("can_see() cannot be used inside a visibility rule (it would recurse)")
        return self.can_see(a, b)

    def enemy_melee_near(self, cid):
        me = self.ch(cid)
        return any(c.id != cid and c.team != me.team and c.hp > 0 and not c.ranged
                   and not self.incapacitated(c.id) and self.within(c.cell, me.cell, self.cfg.melee_reach)
                   for c in self.state.chars.values())

    # ---- events and effects
    def emit(self, ev):
        self.log.append(ev)
        self._depth += 1
        if self._depth > self.cfg.max_depth:
            raise RuntimeError("reaction chain too deep")
        try:
            for eff in self._all_effects():                      # a snapshot: the list is rebuilt
                if eff.owner is not None and eff.id not in self.state.effects:
                    continue
                d = self.rules.effects[eff.kind]
                ends = [r for r in d.end_on if r.event == ev.name]
                trigs = [t for t in d.triggers if t.event == ev.name]
                py = d.on.get(ev.name)
                if not (ends or trigs or py):
                    continue
                env = self.env(**self._eff_env(eff), **self._ev_env(ev))
                ended = False
                for r in ends:
                    if r.when is None or r.when(env):
                        self.end_effect(eff.id, r.reason or ev.name)
                        ended = True
                        break
                if ended:
                    continue
                for t in trigs:
                    if eff.owner is not None and eff.id not in self.state.effects:
                        break
                    if t.when is None or t.when(env):
                        self._run_trigger(eff, t, ev)
                if py and (eff.owner is None or eff.id in self.state.effects):
                    py(self, eff, ev)
            if ev.name in self.rules.reaction_events:
                self._reaction_window(ev)
        finally:
            self._depth -= 1

    def make_event(self, name, fields=None, tags=frozenset(), **kw):
        """Build an event of any kind in the rules. Fields the event does not have are ignored, so
        the engine can offer the same facts to events of different shapes."""
        cls = self.rules.event_classes[name]
        known = {f.name for f in dataclasses.fields(cls)}
        values = {**(fields or {}), **kw}
        return cls(**{k: v for k, v in values.items() if k in known}, tags=frozenset(tags))

    def emit_named(self, name, fields=None, tags=frozenset(), **kw):
        """Emit the event called `name`: game.emit_named('Shoved', actor=1, target=2)."""
        return self.emit(self.make_event(name, fields, tags, **kw))

    def emit_role(self, role, tags=frozenset(), **fields):
        """Emit whichever event the ruleset assigned to this role (config.roles)."""
        return self.emit_named(self.cfg.roles[role], fields, tags)

    def command(self, name, **kw):
        """Build a command of any kind in the rules: game.command('Dash', actor=1)."""
        return self.rules.command_classes[name](**kw)

    def _run_trigger(self, eff, trigger, ev):
        ctx = SimpleNamespace(caster=eff.source, target=eff.owner, targets=[], cell=None,
                              tags=self.rules.effects[eff.kind].tags, label=eff.kind, eff=eff,
                              conc_id=None, trigger={}, ev=ev, cmd=None)
        self.run_steps(trigger.steps, ctx)

    def apply_effect(self, kind, owner, source, data=None, bound_to=None):
        st = self.state
        d = self.rules.effects[kind]
        was = self.incapacitated(owner)
        env = self.env(owner=owner, creator=source)
        values = {k: e(env) for k, e in d.data.items()}
        values.update(data or {})                     # explicit data wins over the definition's
        eff = Effect(st.next_effect, kind, owner, source, st.round, values, bound_to)
        st.next_effect += 1
        st.effects[eff.id] = eff
        if d.light:
            lid = st.next_light
            st.next_light += 1
            st.lights[lid] = Light(lid, self.ch(owner).cell, owner, *d.light)
            eff.data["_light"] = lid
        self.emit_role("effect_applied", tags=d.tags, effect_id=eff.id, kind=kind, owner=owner, source=source)
        if not was and self.incapacitated(owner):
            self.emit_role("incapacitated", target=owner, cause=kind)
        return eff

    def end_effect(self, eid, reason):
        """Idempotent: ending an effect that is already gone is a no-op."""
        eff = self.state.effects.get(eid)
        if eff is None:
            return
        d = self.rules.effects[eff.kind]
        was = self.incapacitated(eff.owner)
        del self.state.effects[eid]
        self.state.lights.pop(eff.data.get("_light"), None)
        o = self.ch(eff.owner)
        o.hp = min(o.hp, self.max_hp(eff.owner)) if o.hp > 0 else o.hp
        self.emit_role("effect_ended", tags=d.tags, effect_id=eid, kind=eff.kind, owner=eff.owner, reason=reason)
        for other in [x for x in self.state.effects.values() if x.bound_to == eid]:
            self.end_effect(other.id, "bound")
        if was and not self.incapacitated(eff.owner):
            self.emit_role("recovered", target=eff.owner)

    # ---- rolls, damage, healing
    def save(self, cid, stat, dc, reason, tags=frozenset(), source=None):
        tags = frozenset(tags)
        extra, adv, dis = self._roll_mods("save_roll", creature=cid, source=source, stat=stat, tags=tags)
        mode, rolls, roll = self._roll(adv, dis)
        total = roll + self.ch(cid).saves.get(stat, 0) + extra
        ok = total >= dc
        self.emit_role("save_rolled", tags=tags, actor=cid, stat=stat, dc=dc, roll=roll, total=total,
                       success=ok, reason=reason, rolls=rolls, advantage=mode,
                       adv_reasons=tuple(adv), dis_reasons=tuple(dis))
        return ok

    def _spec(self, value):
        """A number, dice text or DamageSpec -> DamageSpec."""
        if isinstance(value, DamageSpec):
            return value
        cache = self.__dict__.setdefault("_spec_cache", {})
        key = str(value)
        if key not in cache:
            cache[key] = parse_damage(key, f"damage {key!r}", self.rules.damage_types)
        return cache[key]

    def _roll_into(self, spec, comps, rolled, label_for, default_type=None):
        """Roll every part of `spec`; append (label, amount, type) to comps, dice detail to rolled."""
        for part in spec.parts:
            amount, dice = part.bonus, []
            for sign, count, sides in part.terms:
                got = [self.dice.roll(sides) for _ in range(count)]
                dice += got
                amount += sign * sum(got)
            if dice:
                rolled.append((part.text, tuple(dice)))
            dtype = part.type if part.type != UNTYPED else (default_type or UNTYPED)
            comps.append((label_for(part), max(0, amount), dtype))

    def roll_amount(self, arg, env):
        """Total of a rolled amount (healing): a DamageSpec, or an expression."""
        if isinstance(arg, DamageSpec):
            comps = []
            self._roll_into(arg, comps, [], lambda p: "base")
            return sum(a for _, a, _ in comps)
        return int(arg(env))

    def damage(self, src, tgt, base, label="", tags=frozenset()):
        """One pipeline per hit. `base` is a number, dice ("3d8", "1d8+1 slashing, 1d4 fire") or a
        DamageSpec. Dice are rolled; effects may add more damage (itself dice, typed); then each
        damage type is multiplied by resistances/vulnerabilities; one damage event comes out."""
        t = self.ch(tgt)
        if t.hp <= 0:
            return 0
        tags = frozenset(tags)
        comps, rolled = [], []
        self._roll_into(self._spec(base), comps, rolled,
                        lambda p: "base" if p.type == UNTYPED else p.type)
        for eff, rule, env in self._mods("damage", source=src, target=tgt, tags=tags):
            if rule.add is None:
                continue
            if isinstance(rule.add, DamageSpec):
                self._roll_into(rule.add, comps, rolled, lambda p, k=eff.kind: k, default_type=rule.type)
            else:
                comps.append((eff.kind, max(0, int(rule.add(env))), rule.type or UNTYPED))
        parts = tuple((label_, amount) for label_, amount, _ in comps)
        by_type = {}
        for _, amount, dtype in comps:
            by_type[dtype] = by_type.get(dtype, 0) + amount
        adjust = []
        for dtype in list(by_type):
            factor = 1.0
            for eff, f in self._damage_muls(src, tgt, tags, dtype):
                factor *= f
                adjust.append((eff.kind, dtype, f))
            by_type[dtype] = int(by_type[dtype] * factor)
        total = sum(by_type.values())
        tags = tags | {d for d in by_type if d != UNTYPED}
        was = self.incapacitated(tgt)
        t.hp = max(0, t.hp - total)                 # state first, then events
        self.emit_role("damaged", tags=tags, source=src, target=tgt, amount=total, parts=parts, label=label,
                       components=tuple(by_type.items()), adjust=tuple(adjust), rolled=tuple(rolled))
        if t.hp <= 0:
            self.emit_role("downed", target=tgt)
            if not was and self.incapacitated(tgt):
                self.emit_role("incapacitated", target=tgt, cause="downed")
            self._check_battle_end()
        return total

    def heal(self, src, tgt, requested, tags=frozenset()):
        t = self.ch(tgt)
        if t.hp <= 0:                               # heal does not revive
            return 0
        new = min(self.max_hp(tgt), t.hp + requested)
        amount, t.hp = new - t.hp, new
        self.emit_role("healed", tags=frozenset(tags), source=src, target=tgt, amount=amount,
                       requested=requested)         # fires even for 0
        return amount

    def _check_battle_end(self):
        st = self.state
        if st.over:
            return
        teams = {c.team for c in st.chars.values() if c.id in st.order and c.hp > 0}
        if len(teams) <= 1:
            st.over = True
            st.winner = next(iter(teams), None)
            self.emit_role("battle_ended", winner=st.winner)

    # ---- attacks
    def _live(self, attacker, target):
        return (self.ch(attacker).hp > 0 and not self.incapacitated(attacker)
                and self.ch(target).hp > 0)

    def attack(self, attacker, target, *, ranged, tags, on_hit, on_miss=None, bonus=0):
        tags = frozenset(tags)
        self.emit_role("attack_declared", tags=tags, actor=attacker, target=target)   # reactions run inside
        if not self._live(attacker, target):
            self.emit_role("attack_fizzled", tags=tags, actor=attacker, target=target)
            return False
        extra, adv, dis = self._roll_mods("attack_roll", attacker=attacker, target=target,
                                          tags=tags, ranged=ranged)
        mode, rolls, roll = self._roll(adv, dis)
        bonus = self.ch(attacker).attack_bonus + extra + bonus
        ac = self.ac(target)
        hit = roll + bonus >= ac
        self.state.last_attacked[target] = self.state.round
        self.emit_role("attack_rolled", tags=tags, actor=attacker, target=target, rolls=rolls, bonus=bonus,
                       total=roll + bonus, ac=ac, hit=hit, advantage=mode, adv_reasons=tuple(adv),
                       dis_reasons=tuple(dis))
        if hit:
            on_hit()
        elif on_miss:
            on_miss()
        return hit

    def weapon_attack(self, actor, target):
        """An attack with the creature's current weapon (what the `weapon_attack` verb does)."""
        w, t = self.weapon_of(actor), self.cfg.tags
        tags = frozenset({t["attack"], t["weapon"], t["ranged"] if w.ranged else t["melee"]}) | w.tags
        self.attack(actor, target, ranged=w.ranged, tags=tags, bonus=w.bonus,
                    on_hit=lambda: self.damage(actor, target, w.damage, label=w.label, tags=tags))

    def spell_attack(self, step, ctx):
        """The `attack` step of a spell: on_hit / on_miss blocks run with the attack's tags."""
        ranged, t = step.args["ranged"], self.cfg.tags
        tags = frozenset(ctx.tags | step.tags | {t["attack"]} | ({t["ranged"]} if ranged else frozenset()))
        sub = SimpleNamespace(**vars(ctx))
        sub.tags = tags                          # damage dealt by a hit carries the attack tags too
        self.attack(ctx.caster, ctx.target, ranged=ranged, tags=tags,
                    on_hit=lambda: self.run_steps(step.blocks.get("on_hit", []), sub),
                    on_miss=lambda: self.run_steps(step.blocks.get("on_miss", []), sub))

    # ---- reactions: abilities with a trigger are offered after the matching event
    def _event_live(self, ev):
        for f in self.cfg.actor_fields:
            actor = getattr(ev, f, None)
            if isinstance(actor, int) and (self.ch(actor).hp <= 0 or self.incapacitated(actor)):
                return False
        for f in self.cfg.target_fields:
            target = getattr(ev, f, None)
            if isinstance(target, int) and self.ch(target).hp <= 0:
                return False
        return True

    def _reaction_window(self, ev):
        """Offer every creature (in turn order) the reactions that fit `ev`, in one pass. Reactions
        can come from spells, feats and equipped items alike."""
        if not self._event_live(ev):
            return
        evenv = self._ev_env(ev)
        rr = self.cfg.reaction_resource
        for cid in list(self.state.order):
            c = self.ch(cid)
            if not self.has_resource(cid, rr) or c.hp <= 0 or self.incapacitated(cid):
                continue
            opts = {}
            for kind, name, ab in self.abilities(cid):
                if ab.cost != rr or ab.trigger is None or ab.trigger.event != ev.name:
                    continue
                if self.uses_left(cid, kind, name) == 0:
                    continue
                env = self.env(caster=cid, **evenv)
                if ab.trigger.when is None or ab.trigger.when(env):
                    opts[name] = (kind, ab)
            if not opts:
                continue
            choice = self.chooser(self, cid, tuple(opts), ev)
            if choice is None:
                continue
            if choice not in opts:
                raise ValueError(f"{choice!r} is not a legal reaction for {cid}: {list(opts)}")
            kind, ab = opts[choice]
            target = int(ab.trigger.target(self.env(caster=cid, **evenv)))
            self.activate(cid, kind, choice, [target], None, trigger=ev)
            if not self._event_live(ev):
                return

    # ---- resources, abilities and steps
    def spend(self, cid, resource):
        setattr(self.ch(cid), resource, False)
        self.emit_role("action_spent", actor=cid, resource=resource)

    def _use_up(self, cid, kind, name):
        """Spend one use of a feat or one charge of an item. True if the item is now used up."""
        if kind == "spell":
            return False
        d = (self.rules.feats if kind == "feat" else self.rules.items)[name]
        limit = d.uses if kind == "feat" else d.charges
        if limit is None:
            return False
        left = self.state.uses.get((cid, name), limit) - 1
        self.state.uses[(cid, name)] = left
        return kind == "item" and d.consumable and left <= 0

    def _consume(self, cid, name):
        c = self.ch(cid)
        if name in c.items:
            c.items.remove(name)
        if c.equipped and name in c.equipped:
            c.equipped.remove(name)
            fx = next((e for e in self.state.effects.values() if e.owner == cid and e.kind == name), None)
            if fx:
                self.end_effect(fx.id, "consumed")
        self.emit_role("item_consumed", tags=self.rules.items[name].tags | {self.cfg.tags["item"]},
                       actor=cid, item=name)

    def activate(self, caster, kind, name, targets, cell, trigger=None):
        """Cast a spell, use a feat's ability or use an item: the one code path for all three."""
        ab = self._ability_def(kind, name)
        roles = self.cfg.ability_roles[kind]
        tags = frozenset(ab.tags | {kind})
        self.spend(caster, ab.cost)
        consumed = self._use_up(caster, kind, name)
        try:
            self.emit_named(roles["declared"], tags=tags, actor=caster, targets=tuple(targets), cell=cell,
                            **{roles["name_field"]: name})
            c = self.ch(caster)
            if c.hp <= 0 or self.incapacitated(caster) or any(self.ch(t).hp <= 0 for t in targets):
                self.emit_named(roles["fizzled"], tags=tags, actor=caster, kind=kind, name=name,
                                **{roles["name_field"]: name})
                return
            ctx = SimpleNamespace(
                caster=caster, target=None, targets=[], cell=cell, tags=tags, label=name, eff=None,
                conc_id=None, ev=trigger, cmd=None,
                trigger={f"ev_{k}": v for k, v in self._ev_env(trigger).items()} if trigger else {})
            if ab.concentration:
                ce = self.cfg.concentration_effect
                for eff in list(self.state.effects.values()):
                    if eff.kind == ce and eff.owner == caster:
                        self.end_effect(eff.id, "replaced")
                ctx.conc_id = self.apply_effect(ce, caster, caster, {self.cfg.concentration_key: name}).id
            tg = ab.target
            if tg.kind == "self":
                ctx.target = caster
                self.run_steps(ab.steps, ctx)
            elif tg.kind in ("creature", "allies"):
                for t in targets:
                    if self.ch(t).hp > 0:
                        ctx.target = t
                        self.run_steps(ab.steps, ctx)
            else:                                                # a cell, possibly with an area
                hit = sorted(x.id for x in self.state.chars.values()
                             if x.hp > 0 and self.within(cell, x.cell, tg.radius)
                             and not (tg.exclude_allies and self.allied(caster, x.id)))
                if tg.per_target:
                    for t in hit:
                        if self.ch(t).hp > 0:
                            ctx.target = t
                            self.run_steps(ab.steps, ctx)
                else:
                    ctx.targets = hit
                    self.run_steps(ab.steps, ctx)
        finally:
            if consumed:
                self._consume(caster, name)

    def _step_env(self, ctx):
        if ctx.eff is not None:                  # inside an effect: its variables + the event's fields
            return self.env(**self._eff_env(ctx.eff), **self._ev_env(ctx.ev))
        if ctx.cmd is not None:                  # inside a command: its fields
            return self._command_env(ctx.cmd)
        return self.env(caster=ctx.caster, target=ctx.target, cell=ctx.cell, tags=ctx.tags,
                        **ctx.trigger)

    def run_steps(self, steps, ctx):
        for step in steps:
            if ctx.eff is not None and ctx.eff.owner is not None and ctx.eff.id not in self.state.effects:
                return                           # the effect ended: it stops running its own steps
            env = self._step_env(ctx)
            if step.when is not None and not step.when(env):
                continue
            self.verbs[step.kind].run(self, step, ctx, env)

    # ---- turn flow
    def _start_turn(self, cid):
        c, st = self.ch(cid), self.state
        for r in self.cfg.resources:
            setattr(c, r, True)
        for name in self.cfg.turn_counters:
            st.counter(name)[cid] = 0
        self.emit_role("turn_started", actor=cid, round=st.round)

    def advance(self):
        st = self.state
        n = len(st.order)
        for _ in range(3 * n):
            if st.over:
                return
            st.idx += 1
            if st.idx >= n:
                st.idx, st.round = 0, st.round + 1
                self.emit_role("round_started", round=st.round)
            cid = st.order[st.idx]
            if self.ch(cid).hp <= 0:
                continue
            self._start_turn(cid)
            if self.ch(cid).hp > 0 or st.over:      # a start-of-turn tick can down the actor
                return
            self.emit_role("turn_ended", actor=cid)

    # ---- validation helpers (used by the stock validators in primitives.py)
    def target_error(self, actor, targets, cell, spec):
        tg, c = spec.target, self.ch(actor)
        if tg.kind == "self":
            return None
        if tg.kind == "creature":
            if len(targets) != 1:
                return "needs exactly one target"
            (t,) = targets
            if t not in self.state.chars or self.ch(t).hp <= 0:
                return "invalid target"
            if not self.within(c.cell, self.ch(t).cell, tg.range):
                return "target out of range"
            if tg.sight and not self.can_see(actor, t):
                return "target not visible"
            return None
        if tg.kind == "allies":
            ts = list(targets)
            if not 1 <= len(ts) <= tg.max or len(set(ts)) != len(ts):
                return "bad number of targets"
            for t in ts:
                if t not in self.state.chars or self.ch(t).hp <= 0:
                    return "invalid target"
                if not self.allied(actor, t):
                    return "target is not an ally"
                if not self.within(c.cell, self.ch(t).cell, tg.range):
                    return "target out of range"
            return None
        if cell is None or cell not in self.state.grid.cells:
            return "needs a cell"
        if not self.within(c.cell, cell, tg.range):
            return "cell out of range"
        return None

    def path_error(self, cid, path):
        c = self.ch(cid)
        if not path:
            return "empty path"
        occupied = {x.cell for x in self.state.chars.values() if x.id != cid and x.hp > 0}
        cur, cost = c.cell, 0.0
        for cell in path:
            if cell not in self.state.grid.neighbors(cur):
                return f"cannot step {cur} -> {cell}"
            if cell in occupied:
                return f"{cell} is occupied"
            cost += self.state.grid.step_cost(cur, cell)
            cur = cell
        if cost > self.movement_left(cid) + EPS:
            return "not enough movement"
        return None

    def ability_error(self, actor, kind, name, targets, cell):
        a = self.ch(actor)
        ab = next((x for k, n, x in self.abilities(actor) if k == kind and n == name), None)
        if ab is None:
            if kind == "spell":
                return "unknown spell"
            if kind == "feat":
                return "that feat has no ability" if name in a.feats else "you do not have that feat"
            d = self.rules.items.get(name)
            if d is None or name not in a.items:
                return "you do not carry that item"
            return "that item has no ability" if d.ability is None else "that item is not equipped"
        if ab.cost == self.cfg.reaction_resource:
            return f"reaction {kind}s are triggered from a reaction window"
        if not self.has_resource(actor, ab.cost):
            return f"no {ab.cost}"
        if self.uses_left(actor, kind, name) == 0:
            return "no uses left"
        return self.target_error(actor, targets, cell, ab)

    def equip_error(self, actor, item, mode):
        a, slots = self.ch(actor), self.cfg.slots
        d = self.rules.items.get(item)
        if d is None or item not in a.items:
            return "you do not carry that item"
        equipped = a.equipped or []
        if mode == "unequip":
            return None if item in equipped else "that item is not equipped"
        if d.slot == self.cfg.pack_slot:
            return "that item cannot be equipped"
        if item in equipped:
            return "that item is already equipped"
        same = [n for n in equipped if self.rules.items[n].slot == d.slot]
        if len(same) >= slots[d.slot]:
            return f"the {d.slot} slot is full; unequip {same[0]} first"
        return None

    def outfit_error(self, c):
        slots = self.cfg.slots
        for n in c.feats:
            if n not in self.rules.feats:
                return f"{c.name} has an unknown feat '{n}'"
        for n in c.items:
            if n not in self.rules.items:
                return f"{c.name} carries an unknown item '{n}'"
        count = {}
        for n in c.equipped or []:
            if n not in c.items:
                return f"{c.name} has '{n}' equipped but does not carry it"
            slot = self.rules.items[n].slot
            count[slot] = count.get(slot, 0) + 1
            if slot == self.cfg.pack_slot or count[slot] > slots[slot]:
                return f"{c.name} cannot equip '{n}' (slot '{slot}')"
        return None

    def begin_battle_error(self, participants):
        st = self.state
        if any(p not in st.chars for p in participants):
            return "unknown participant"
        for p in participants:
            problem = self.outfit_error(st.chars[p])
            if problem:
                return problem
        if len({st.chars[p].team for p in participants}) < 2:
            return "need at least two teams"
        return None

    def validate(self, cmd):
        """None if legal, else a reason. Pure: the UI can use it to highlight options.
        A command's rules are its guards and `requires`, read from [command.*]."""
        d = self.rules.commands.get(type(cmd).__name__)
        if d is None:
            return f"unknown command {type(cmd).__name__}"
        env = self._command_env(cmd)
        for req in d.requires:
            if req.validator:
                reason = self.validators[req.validator](*[a(env) for a in req.args])
                if reason:
                    return reason
            elif not req.when(env):
                return req.error
        return None

    # ---- command entry point
    def submit(self, cmd):
        reason = self.validate(cmd)
        if reason:
            return Result(False, [], reason)
        self._history.append((copy.deepcopy(self.state), copy.deepcopy(self.dice), len(self.log)))
        start, self._depth = len(self.log), 0
        self.run_command(cmd)
        return Result(True, self.log[start:])

    def run_command(self, cmd):
        """Carry out a validated command: run the steps of its [command.*] entry."""
        d = self.rules.commands[type(cmd).__name__]
        ctx = SimpleNamespace(caster=getattr(cmd, d.actor) if d.actor else None, target=None, targets=[],
                              cell=None, tags=frozenset(), label=d.name, eff=None, conc_id=None,
                              ev=None, trigger={}, cmd=cmd)
        self.run_steps(d.steps, ctx)

    def undo(self):
        state, dice, n = self._history.pop()
        self.state, self.dice = state, dice
        del self.log[n:]

    # ---- the actions the stock command verbs are made of
    def begin_battle(self, participants):
        st = self.state
        st.order = sorted(participants, key=self.key)
        st.started, st.round, st.idx = True, 1, -1
        self.emit_role("battle_began", order=tuple(st.order))
        for cid in st.order:
            self._outfit(cid)
        self.emit_role("round_started", round=1)
        self.advance()

    def _outfit(self, cid):
        """Start of battle: equip what fits, then switch on feats, equipped gear and innate effects."""
        c, slots = self.ch(cid), self.cfg.slots
        if c.equipped is None:
            c.equipped, count = [], {}
            for name in c.items:
                slot = self.rules.items[name].slot
                if slot != self.cfg.pack_slot and count.get(slot, 0) < slots[slot]:
                    count[slot] = count.get(slot, 0) + 1
                    c.equipped.append(name)
        for name in c.feats:
            if self.rules.feats[name].has_effect:
                self.apply_effect(name, cid, cid)
        for name in c.equipped:
            if self.rules.items[name].has_effect:
                self.apply_effect(name, cid, cid)
        for name in c.innate:
            self.apply_effect(name, cid, cid)

    def equip(self, cid, item):
        c, d = self.ch(cid), self.rules.items[item]
        c.equipped = list(c.equipped or []) + [item]
        if d.has_effect:
            self.apply_effect(item, cid, cid)
        self.emit_role("equipped", tags=d.tags | {self.cfg.tags["item"]}, actor=cid, item=item)

    def unequip(self, cid, item):
        c, d = self.ch(cid), self.rules.items[item]
        c.equipped = [n for n in c.equipped if n != item]
        fx = next((e for e in self.state.effects.values() if e.owner == cid and e.kind == item), None)
        if fx:
            self.end_effect(fx.id, "unequipped")
        self.emit_role("unequipped", tags=d.tags | {self.cfg.tags["item"]}, actor=cid, item=item)

    def move(self, cid, path, cmd):
        """Declare the move (reactions run), re-validate, then walk the path."""
        path = list(path)
        self.emit_role("move_declared", actor=cid, path=tuple(path))
        if self.ch(cid).hp <= 0 or self.validate(cmd):          # re-validate after reactions
            self.emit_role("move_fizzled", actor=cid)
            return
        c, st = self.ch(cid), self.state
        origin, cost, cur = c.cell, 0.0, c.cell
        for cell in path:
            cost += st.grid.step_cost(cur, cell)
            cur = cell
        c.cell = path[-1]
        self.add_counter(self.cfg.movement_counter, cid, cost)
        self.emit_role("moved", actor=cid, origin=origin, dest=c.cell, cost=cost)
