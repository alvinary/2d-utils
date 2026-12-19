"""cli.py - a text interface for skirmish.py.

    python cli.py [--seed N] [--ambient LEVEL] [--dice 10,5,17,...] [--rules extras.toml]
                  [--scenario MAP.toml --creatures LIBRARY.toml ...]

The interface only does three things: parse a line into a command, submit it, and render.
Events are printed *as they happen* (the engine's emit is wrapped), so reactions appear in
their real depth-first order and a reaction prompt appears at the right moment.

Board: x runs right, y runs DOWN (row 0 on top). Cell = 3 characters.

Nothing here names a ruleset's content: resources, light levels and commands come from the rules in
use (config.resources, config.light_levels, [command.*]). Commands a rules file defines that this
interface has no special syntax for can be typed by name: `shove gruk` builds the Shove command
from its fields (you are the actor; creature names, x,y cells and numbers are recognised).
"""
from __future__ import annotations

import argparse
import sys
import textwrap
from pathlib import Path

from content import ContentError, load_scenario
from skirmish import *

DIRS = {"n": (0, -1), "ne": (1, -1), "e": (1, 0), "se": (1, 1),
        "s": (0, 1), "sw": (-1, 1), "w": (-1, 0), "nw": (-1, -1)}
RESOURCE = {"action": "action", "bonus": "bonus action", "reaction": "reaction"}      # nicer names; others show as is
LIGHT_BY_NAME = {"bright": ".", "dim": ":", "dark": "`"}                          # glyph per light level name
LIGHT_CHAR = {i: LIGHT_BY_NAME[n] for i, n in enumerate(DEFAULT_RULES.config.light_levels)}   # compat: by index
QUIET = {"TurnEnded", "MoveDeclared"}                       # stock events deliberately not printed


def resource_name(r):
    return RESOURCE.get(r, r)


LIGHT_SCALE = "`',;:-+."                                    # darkest .. brightest, for levels with other names


def light_char(eng, lvl):
    """The board glyph for a light level: the usual ones for bright/dim/dark, else a scale by position."""
    levels = eng.cfg.light_levels
    if levels[lvl] in LIGHT_BY_NAME:
        return LIGHT_BY_NAME[levels[lvl]]
    return LIGHT_SCALE[round(lvl * (len(LIGHT_SCALE) - 1) / max(1, len(levels) - 1))]


def resource_letters(eng):
    """(letter, resource) for the status line: the first free letter of each resource's name."""
    used, out = set(), []
    for r in eng.cfg.resources:
        letter = next((ch for ch in r.upper() + "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if ch.isalpha() and ch not in used), "?")
        used.add(letter)
        out.append((letter, r))
    return out

HELP = """\
Commands (they apply to the creature whose turn it is; names or ids, prefixes allowed):
  attack <target>              weapon attack            (alias: a)
  cast <spell> [targets|x,y]   cast a spell you KNOW    (alias: c)   e.g. cast firebolt gruk
                               area spells take x,y or a creature to centre on
  feat <feat> [targets|x,y]    use the ability of a feat you HAVE   (alias: f)  e.g. feat second_wind
  use <item> [targets|x,y]     use an item you CARRY    (alias: u)   e.g. use potion_of_healing
  equip <item> | unequip <item>  wield / wear gear (free); only equipped gear works
  move <x,y>                   walk by shortest path    (alias: m)
  move <n ne e se s sw w nw>   walk step by step        e.g. move e e se
  dash                         spend the action for extra movement
  assist <target>              help an adjacent creature (wakes sleepers)
  interact                     touch an object (ends invisibility)
  end                          end the turn             (alias: e)
  undo                         take back the last command
  spellbook [creature|spell]   your spells with costs and rules text; a spell name shows just
                               that spell, a creature name shows theirs   (aliases: spells, sb)
  feats [creature]             your feats: category, uses left, what they do
  items [creature]             what you carry: equipped or not, weapons, charges
  status | board               redraw state / board
  log [n]                      show the last n events (default 15)
  help | quit"""


# --------------------------------------------------------------------------- rendering

def glyphs_for(eng):
    """One unique letter per character, from the name's initial."""
    used, out = set(), {}
    for c in eng.state.chars.values():
        for ch in [x.upper() for x in c.name if x.isalpha()] + list("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
            if ch not in used:
                used.add(ch)
                out[c.id] = ch
                break
    return out


def _plain(kind, text, cid=None):
    """Default style: no decoration. The full-screen interface passes a colouring function."""
    return text


def render_board(eng, glyphs, style=_plain):
    st = eng.state
    xs = [x for x, _ in st.grid.cells]
    ys = [y for _, y in st.grid.cells]
    w, h = max(xs) + 1, max(ys) + 1
    alive = {c.cell: c for c in st.chars.values() if c.hp > 0}
    downed = {c.cell: c for c in st.chars.values() if c.hp <= 0}
    lines = ["   " + "".join(f"{x:^3}" for x in range(w))]
    for y in range(h):
        row = []
        for x in range(w):
            cell = (x, y)
            if cell in alive:
                c = alive[cell]
                mark = "*" if c.id == eng.current else "z" if eng.has_effect(c.id, "asleep") else " "
                row.append(style("current" if c.id == eng.current else "char",
                                 f" {glyphs[c.id]}{mark}", c.id))
            elif cell in downed:
                row.append(style("downed", f" {glyphs[downed[cell].id].lower()}!", downed[cell].id))
            elif cell not in st.grid.cells:
                row.append("   ")
            elif not st.grid.walkable(cell):
                row.append(style("wall", "###"))
            else:
                lvl = eng.light_level(cell)
                row.append(style(f"light{lvl}", f" {light_char(eng, lvl)} "))
        lines.append(f"{y:>2} " + "".join(row))
    return lines


def render_legend(eng, glyphs):
    st = eng.state
    parts = [f"{glyphs[c.id]}={c.name}({c.team})" for c in st.chars.values()]
    lights = "  ".join(f"{light_char(eng, i)}={name}" for i, name in reversed(list(enumerate(eng.cfg.light_levels))))
    return ["   " + "  ".join(parts),
            f"   *=acting  z=asleep  lowercase+!=downed  ###=wall  {lights}"]


def render_status(eng, glyphs, style=_plain):
    st = eng.state
    lines = []
    for c in st.chars.values():
        res = "".join(ch if eng.has_resource(c.id, a) else "-" for ch, a in resource_letters(eng))
        fx = ",".join(x.kind for x in st.effects.values() if x.owner == c.id) or "-"
        hp = f"hp {c.hp:>2}/{eng.max_hp(c.id):<2}" if c.hp > 0 else "DOWN     "
        turn = ">" if c.id == eng.current else " "
        lines.append(f"{turn}{glyphs[c.id]} {style('name', f'{c.name:<8}', c.id)} "
                     f"{style('team', f'{c.team:<8}', c.id)} {style('hp', hp, c.id)} AC {eng.ac(c.id):>2} "
                     f"move {eng.movement_left(c.id):>5.1f}/{eng.speed(c.id) * (1 + eng.counter(eng.cfg.dash_counter, c.id))} "
                     f"[{res}] fx: {fx}")
    return lines


def _wrap(text="", indent=8, width=78):
    return textwrap.wrap(text, width=width, initial_indent=" " * indent, subsequent_indent=" " * indent)


def render_spell(spec):
    """Full entry for one spell: header line plus wrapped rules text."""
    conc = ", concentration" if spec.concentration else ""
    tags = [f"tags: {', '.join(sorted(spec.tags))}"] if spec.tags else []
    return [f"  {spec.name} ({spec.cost}{conc}) - {spell_hint(spec)}", *_wrap(spec.text), *_wrap(*tags)]


def render_spellbook(eng, cid):
    """Everything a creature can cast, with whether its resource is still available."""
    c = eng.ch(cid)
    lines = [f"{c.name}'s spellbook:"]
    if not c.spells:
        return lines + ["  (no spells)"]
    for name in c.spells:
        spec = eng.rules.spells[name]
        ready = eng.has_resource(cid, spec.cost)
        mark = "ready" if ready else "spent"
        conc = " *" if spec.concentration else ""
        lines.append(f"  {name + conc:<15}{resource_name(spec.cost):<13}{spell_hint(spec):<40}{mark}")
        lines += _wrap(spec.text)
    if any(eng.rules.spells[n].concentration for n in c.spells):
        lines.append("  (* needs concentration: casting another one ends the first)")
    return lines


def render_feats(eng, cid):
    """What a creature IS: feats with their category, uses left and what they do."""
    c = eng.ch(cid)
    lines = [f"{c.name}'s feats:"]
    if not c.feats:
        return lines + ["  (no feats)"]
    for name in c.feats:
        f = eng.rules.feats[name]
        if f.ability:
            left = eng.uses_left(cid, "feat", name)
            use = f"{f.ability.cost}, {spell_hint(f.ability)}" + ("" if left is None else f", {left}/{f.uses} left")
        else:
            use = "passive"
        lines.append(f"  {name:<22}{f.category:<9}{use}")
        lines += _wrap(f.text)
    return lines


def render_items(eng, cid):
    """What a creature CARRIES: where it is worn, weapons, charges."""
    c = eng.ch(cid)
    lines = [f"{c.name}'s items:"]
    if not c.items:
        return lines + ["  (nothing carried)"]
    for name in c.items:
        d = eng.rules.items[name]
        state = "equipped" if name in (c.equipped or []) else "carried"
        bits = []
        if d.weapon:
            w = d.weapon
            bits.append(f"{w.damage.text}" + (f", ranged {w.range}" if w.ranged else "")
                        + (f", {w.bonus:+d} to hit" if w.bonus else ""))
        if d.ability:
            left = eng.uses_left(cid, "item", name)
            bits.append(f"use: {d.ability.cost}, {spell_hint(d.ability)}"
                        + ("" if left is None else f", {left} charge{'s' if left != 1 else ''}"))
        lines.append(f"  {name:<24}{d.slot:<9}{state:<10}{'; '.join(bits)}".rstrip())
        lines += _wrap(d.text)
    return lines


def describe(eng, ev):
    """One human-readable line for an event, or None for events not worth showing. Events the stock
    rules do not define (yours, from a rules file) are shown generically: `Shoved: actor=Ann, ...`."""
    line = _describe_stock(eng, ev)
    if line is None and ev.name not in DEFAULT_RULES.events and ev.name not in QUIET:
        return _describe_generic(eng, ev)
    return line


def _describe_generic(eng, ev):
    cfg = eng.cfg
    who = set(cfg.actor_fields) | set(cfg.target_fields) | {"source", "owner", "creator", "caster", "affected"}

    def show(k, v):
        if k in who and isinstance(v, int) and v in eng.state.chars:
            return eng.ch(v).name
        if isinstance(v, (tuple, list)) and v and all(isinstance(x, int) and x in eng.state.chars for x in v) and k.endswith("s"):
            return ", ".join(eng.ch(x).name for x in v)
        return v

    bits = ", ".join(f"{k}={show(k, v)}" for k, v in vars(ev).items() if k != "tags")
    return f"  {ev.name}: {bits}"


def _describe_stock(eng, ev):
    n = lambda i: eng.ch(i).name
    k = ev.name
    if k == "BattleBegan":
        return "The battle begins. Turn order: " + ", ".join(n(i) for i in ev.order)
    if k == "RoundStarted":
        return f"=== Round {ev.round} ==="
    if k == "TurnStarted":
        return f"--- {n(ev.actor)}'s turn ---"
    if k == "ActionSpent":
        return f"  {n(ev.actor)} uses their {resource_name(ev.resource)}."
    if k == "AttackDeclared":
        return f"  {n(ev.actor)} attacks {n(ev.target)}."
    if k == "AttackFizzled":
        return f"  {n(ev.actor)}'s attack on {n(ev.target)} fizzles."
    if k == "AttackRolled":
        why = ev.adv_reasons if ev.advantage == "advantage" else ev.dis_reasons
        mode = f" [{ev.advantage}: {', '.join(why) or 'cancelled'}]" if ev.advantage != "normal" else ""
        dice = "/".join(map(str, ev.rolls))
        return (f"    d20 {dice}{mode} {ev.bonus:+d} = {ev.total} vs AC {ev.ac}: "
                f"{'HIT' if ev.hit else 'miss'}")
    if k == "SpellDeclared":
        who = ", ".join(n(t) for t in ev.targets)
        at = f" on {who}" if who else f" at {ev.cell}" if ev.cell else ""
        return f"  {n(ev.actor)} casts {ev.spell}{at}."
    if k == "SpellFizzled":
        return f"  {n(ev.actor)}'s {ev.spell} fizzles."
    if k == "Moved":
        return f"  {n(ev.actor)} moves {ev.origin} -> {ev.dest} ({ev.cost:.1f} units)."
    if k == "MoveFizzled":
        return f"  {n(ev.actor)}'s movement is interrupted."
    if k == "Dashed":
        return f"  {n(ev.actor)} dashes."
    if k == "Helped":
        return f"  {n(ev.actor)} helps {n(ev.target)}."
    if k == "Interacted":
        return f"  {n(ev.actor)} interacts with the {ev.obj}."
    if k == "SaveRolled":
        why = ev.adv_reasons if ev.advantage == "advantage" else ev.dis_reasons
        mode = f" [{ev.advantage}: {', '.join(why) or 'cancelled'}]" if ev.advantage != "normal" else ""
        dice = "/".join(map(str, ev.rolls)) if ev.rolls else str(ev.roll)
        return (f"    {n(ev.actor)} {ev.stat} save vs DC {ev.dc} ({ev.reason}): "
                f"d20 {dice}{mode} = {ev.total} -> {'success' if ev.success else 'FAIL'}")
    if k == "Damaged":
        types, bits = eng.rules.damage_types, []
        for lbl, v in ev.parts:                      # base damage, then what effects added
            bits.append(f"{v}" if lbl == "base" else f"{v} {lbl}" if lbl in types else f"+{v} {lbl}")
        note = ""
        if ev.adjust:
            note += "; " + ", ".join(f"{t} x{f:g} ({eff})" for eff, t, f in ev.adjust)
        if ev.adjust or any(lbl != "base" and lbl not in types for lbl, _ in ev.parts):
            note += "; as " + ", ".join(f"{a} {t}" for t, a in ev.components)    # differs from the parts shown
        if ev.rolled:
            note += "; rolled " + ", ".join(f"{text}: {'+'.join(map(str, dice))}" for text, dice in ev.rolled)
        return f"    {n(ev.target)} takes {ev.amount} damage ({' '.join(bits)}{note}) [{ev.label}]."
    if k in ("FeatUsed", "ItemUsed"):
        who = ", ".join(n(t) for t in ev.targets)
        at = f" on {who}" if who else f" at {ev.cell}" if ev.cell else ""
        what = f"the {ev.feat} feat" if k == "FeatUsed" else f"their {ev.item}"
        return f"  {n(ev.actor)} uses {what}{at}."
    if k == "AbilityFizzled":
        return f"  {n(ev.actor)}'s {ev.name} fizzles."
    if k == "ItemConsumed":
        return f"    {n(ev.actor)}'s {ev.item} is used up."
    if k in ("Equipped", "Unequipped"):
        return f"  {n(ev.actor)} {'equips' if k == 'Equipped' else 'puts away'} {ev.item}."
    if k == "Healed":
        return f"    {n(ev.target)} is healed for {ev.amount} (up to {ev.requested})."
    if k == "Downed":
        return f"    *** {n(ev.target)} is downed! ***"
    if k == "Incapacitated":
        return f"    {n(ev.target)} is incapacitated ({ev.cause})."
    if k == "Recovered":
        return f"    {n(ev.target)} can act again."
    if k == "EffectApplied":
        return f"    {n(ev.owner)} gains {ev.kind}."
    if k == "EffectEnded":
        return f"    {n(ev.owner)} loses {ev.kind} ({ev.reason})."
    if k == "BattleEnded":
        return f"*** The battle is over. Winner: {ev.winner} ***"
    return None                                  # TurnEnded, MoveDeclared, ...


# --------------------------------------------------------------------------- parsing

class ParseError(Exception):
    pass


def custom_commands(eng):
    """Commands the rules define beyond the stock ones, that a creature can issue (they have an actor)."""
    return [n for n, d in eng.rules.commands.items() if n not in DEFAULT_RULES.commands and d.actor]


def spell_hint(spec):
    t = spec.target
    if t.kind == "creature":
        return f"one creature within {t.range}" + (", visible" if t.sight else "")
    if t.kind == "allies":
        return f"up to {t.max} allies within {t.range}"
    if t.kind == "cell":
        return f"a cell within {t.range}" + (f", radius {t.radius}" if t.radius else "")
    return "self"


class Cli:
    def __init__(self, engine, sink=None, ask=None):
        # resolved late (not as default arguments) so print/input can be swapped out
        self.eng = engine
        self.sink = sink if sink is not None else (lambda line: print(line))
        self.ask = ask if ask is not None else (lambda prompt: input(prompt))
        self.glyphs = glyphs_for(engine)
        self.done = False
        self._emit = engine.emit
        engine.emit = self._streaming_emit       # print events live, in reaction order
        engine.chooser = self._choose

    # ---- plumbing
    def write(self, *lines):
        for line in lines:
            self.sink(line)

    def _streaming_emit(self, ev):
        line = describe(self.eng, ev)
        if line:
            self.write(line)
        return self._emit(ev)

    def _choose(self, eng, cid, options, ev):
        if ev.name == "AttackDeclared":
            what = f"{eng.ch(ev.actor).name} attacking {eng.ch(ev.target).name}"
        else:
            what = (describe(eng, ev) or ev.name).strip().rstrip(".")
        self.write(f"  ? {eng.ch(cid).name} may react to {what}: {', '.join(options)} (or 'pass')")
        while True:
            try:
                ans = self.ask("  reaction> ").strip().lower()
            except EOFError:
                return None
            if ans in ("", "pass", "no", "n"):
                return None
            if ans in options:
                return ans
            self.write(f"  choose one of: {', '.join(options)}, pass")

    def prompt(self):
        e = self.eng
        if e.state.over:
            return "(battle over) > "
        c = e.ch(e.current)
        return f"[round {e.state.round}] {c.name} hp {c.hp}/{e.max_hp(c.id)} > "

    def show_state(self):
        self.write("", *render_board(self.eng, self.glyphs), *render_legend(self.eng, self.glyphs),
                   "", *render_status(self.eng, self.glyphs), "")

    # ---- name / target resolution
    def who(self, token):
        chars = self.eng.state.chars
        if token.isdigit() and int(token) in chars:
            return int(token)
        hits = [c.id for c in chars.values() if c.name.lower().startswith(token.lower())]
        exact = [c.id for c in chars.values() if c.name.lower() == token.lower()]
        if len(exact) == 1:
            return exact[0]
        if len(hits) == 1:
            return hits[0]
        raise ParseError(f"unknown creature '{token}'" if not hits else f"'{token}' is ambiguous")

    @staticmethod
    def as_cell(token):
        if "," in token:
            try:
                x, y = token.split(",")
                return int(x), int(y)
            except ValueError:
                raise ParseError(f"bad cell '{token}', expected x,y")
        return None

    # ---- command construction
    @staticmethod
    def _pick(token, store, what):
        """An exact name or a unique prefix among the rules' spells / feats / items."""
        token = token.lower()
        if token in store:
            return token
        hits = [n for n in store if n.startswith(token)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise ParseError(f"'{token}' could be {', '.join(hits)}")
        raise ParseError(f"unknown {what} '{token}'")

    def _aim(self, verb, name, ab, rest):
        """The targets or cell for an ability, from the words after its name."""
        if ab.target.kind == "cell":
            if len(rest) != 1:
                raise ParseError(f"usage: {verb} {name} <x,y | creature>")
            return (), self.as_cell(rest[0]) or self.eng.ch(self.who(rest[0])).cell
        return tuple(self.who(t) for t in rest), None

    def build(self, verb, args):
        e, me = self.eng, self.eng.current
        if verb in ("attack", "a"):
            if len(args) != 1:
                raise ParseError("usage: attack <target>")
            return Attack(me, self.who(args[0]))
        if verb in ("cast", "c", "feat", "f", "use", "u"):
            kind = {"c": "spell", "f": "feat", "u": "item"}.get(verb[0], "spell")
            if not args:
                raise ParseError(f"usage: {verb} <{kind}> [targets | x,y]")
            store = {"spell": e.rules.spells, "feat": e.rules.feats, "item": e.rules.items}[kind]
            name = self._pick(args[0], store, kind)
            ab = e._ability_def(kind, name)
            targets, cell = (), None
            if ab is not None:
                targets, cell = self._aim(verb, name, ab, args[1:])
            return {"spell": Cast, "feat": UseFeat, "item": UseItem}[kind](me, name, targets, cell)
        if verb in ("equip", "unequip"):
            if len(args) != 1:
                raise ParseError(f"usage: {verb} <item>")
            return {"equip": Equip, "unequip": Unequip}[verb](me, self._pick(args[0], e.rules.items, "item"))
        if verb in ("move", "m"):
            if not args:
                raise ParseError("usage: move <x,y> | move <n ne e se s sw w nw ...>")
            cur = e.ch(me).cell
            goal = self.as_cell(args[0]) if len(args) == 1 else None
            if goal:
                blocked = {c.cell for c in e.state.chars.values() if c.id != me and c.hp > 0}
                path = e.state.grid.shortest_path(cur, goal, blocked)
                if not path:
                    raise ParseError(f"no path to {goal}")
                return Move(me, path)
            path = []
            for d in args:
                if d.lower() not in DIRS:
                    raise ParseError(f"unknown direction '{d}'")
                dx, dy = DIRS[d.lower()]
                cur = (cur[0] + dx, cur[1] + dy)
                path.append(cur)
            return Move(me, path)
        if verb == "dash":
            return Dash(me)
        if verb == "assist":
            if len(args) != 1:
                raise ParseError("usage: assist <target>")
            return Help(me, self.who(args[0]))
        if verb == "interact":
            return Interact(me)
        if verb in ("end", "e"):
            return EndTurn(me)
        custom = {name.lower(): name for name in custom_commands(e)}
        if verb in custom:
            return self.build_generic(custom[verb], args)
        raise ParseError(f"unknown command '{verb}' (try 'help')")

    def coerce(self, token):
        """A word from the command line -> a cell, a creature id, a number or the word itself."""
        cell = self.as_cell(token)
        if cell:
            return cell
        chars = self.eng.state.chars
        if (token.isdigit() and int(token) in chars) or any(c.name.lower().startswith(token.lower()) for c in chars.values()):
            return self.who(token)
        return int(token) if token.lstrip("-").isdigit() else token

    def build_generic(self, name, args):
        """Any command from the rules: you act, and the words after its name fill its other fields in
        order (a field whose default is a tuple, like `targets`, takes all the remaining words)."""
        e = self.eng
        d, me = e.rules.commands[name], e.current
        fields = [f for f in d.fields if f != d.actor]
        required = [f for f in fields if f not in d.defaults]
        usage = f"usage: {name.lower()} " + " ".join(f"<{f}>" if f in required else f"[{f}]" for f in fields)
        values, rest = {d.actor: me}, list(args)
        for f in fields:
            if not rest:
                break
            if isinstance(d.defaults.get(f), tuple):
                values[f], rest = tuple(self.coerce(t) for t in rest), []
            else:
                values[f] = self.coerce(rest.pop(0))
        if rest or any(f not in values for f in required):
            raise ParseError(usage)
        return e.command(name, **values)

    def spellbook(self, args):
        e = self.eng
        if not args:
            self.write(*render_spellbook(e, e.current))
            return
        if len(args) > 1:
            raise ParseError("usage: spellbook [creature | spell]")
        token = args[0].lower()
        spells = e.rules.spells
        hits = [n for n in spells if n.startswith(token)]
        if token in spells or len(hits) == 1:
            self.write(*render_spell(spells[token if token in spells else hits[0]]))
            return
        try:
            self.write(*render_spellbook(e, self.who(args[0])))
        except ParseError:
            raise ParseError(f"no creature or spell called '{args[0]}'")

    # ---- one line in, output through the sink
    def execute(self, line):
        words = line.strip().split()
        if not words:
            return
        verb, args = words[0].lower(), words[1:]
        e = self.eng
        try:
            if verb in ("quit", "exit", "q"):
                self.done = True
            elif verb in ("help", "?"):
                extra = [f"  {n.lower()} " + " ".join(f"<{f}>" for f in e.rules.commands[n].fields if f != e.rules.commands[n].actor)
                         for n in custom_commands(e)]
                self.write(HELP, *(["Commands from your rules:"] + extra if extra else []))
            elif verb == "status":
                self.show_state()
            elif verb == "board":
                self.write(*render_board(e, self.glyphs), *render_legend(e, self.glyphs))
            elif verb in ("spellbook", "spells", "sb"):
                self.spellbook(args)
            elif verb in ("feats", "items"):
                who = self.who(args[0]) if args else e.current
                self.write(*(render_feats if verb == "feats" else render_items)(e, who))
            elif verb == "log":
                n = int(args[0]) if args else 15
                lines = [d for d in (describe(e, ev) for ev in e.log) if d]
                self.write(*lines[-n:])
            elif verb == "undo":
                if not e._history or len(e._history) == 1:
                    self.write("! nothing to undo")
                else:
                    e.undo()
                    self.write("(undone)")
                    self.show_state()
            else:
                cmd = self.build(verb, args)
                res = e.submit(cmd)
                if not res.ok:
                    self.write(f"! {res.reason}")
                else:
                    self.show_state()
        except ParseError as exc:
            self.write(f"! {exc}")

    def run(self):
        self.write("skirmish - type 'help' for commands")
        self.show_state()
        while not self.done:
            try:
                line = self.ask(self.prompt())
            except EOFError:
                break
            self.execute(line)


# --------------------------------------------------------------------------- demo scenario

CONTENT = Path(__file__).with_name("content")


def build_engine(seed=1, ambient=None, script=None, rules=None, scenario=None, creatures=()):
    """An Engine for a scenario: a map file plus creature libraries made with mapedit.py and
    creatured.py. With no scenario, the demo in content/ is used. `ambient` ("bright"/"dim"/"dark")
    overrides the map's own light level."""
    rules = rules or DEFAULT_RULES
    demo = scenario is None
    if demo:
        scenario, creatures = CONTENT / "cave.map.toml", (CONTENT / "heroes.toml", CONTENT / "bestiary.toml")
    st = load_scenario(scenario, *creatures, rules=rules, ambient=ambient)
    if demo:                       # if extras.toml is loaded, hand out its spells and gear to try them
        kit = {4: ("spells", "poison_dart"), 6: ("spells", "poison_dart"), 1: ("items", "antivenom_amulet"),
               2: ("feats", "thick_skin")}
        for cid, (where, name) in kit.items():
            if cid in st.chars and (name in rules.spells or name in rules.feats or name in rules.items):
                getattr(st.chars[cid], where).append(name)
    dice = Dice(script=script) if script is not None else Dice(seed=seed)
    return Engine(st, dice, rules=rules)


demo_engine = build_engine


def add_game_arguments(p):
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--ambient", default=None, metavar="LEVEL",
                   help="light level, one of the ruleset's config.light_levels (default: the map's own)")
    p.add_argument("--dice", help="comma-separated scripted dice results, in the order they are rolled")
    p.add_argument("--rules", action="append", default=[], metavar="FILE",
                   help="extra rules file (.toml/.json), may be repeated; e.g. --rules extras.toml")
    p.add_argument("--scenario", metavar="MAP", help="a map file made with mapedit.py (default: the demo)")
    p.add_argument("--creatures", action="append", default=[], metavar="LIBRARY",
                   help="creature library for the map's placements, may be repeated")


def engine_from_args(a):
    """Shared by cli.py and tui.py: build the engine, or exit with a message that says what is wrong."""
    script = [int(x) for x in a.dice.split(",")] if a.dice else None
    try:
        rules = load_rules(*a.rules)
        return build_engine(a.seed, a.ambient, script, rules, a.scenario, a.creatures)
    except RulesError as exc:
        raise SystemExit(f"rules error: {exc}")
    except ContentError as exc:
        raise SystemExit(f"content error: {exc}")


def main(argv=None):
    p = argparse.ArgumentParser(description="skirmish text interface")
    add_game_arguments(p)
    eng = engine_from_args(p.parse_args(argv))
    cli = Cli(eng)
    assert eng.submit(BeginBattle(list(eng.state.chars))).ok
    cli.run()


if __name__ == "__main__":
    main()
