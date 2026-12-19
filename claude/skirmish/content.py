"""content.py - the files the game plays, and the plumbing the two editors share.

    map file       one map: a grid of tile characters, a legend, an ambient light level and the
                   creatures standing on it ([[placement]] entries)       -> MapData
    creature file  a library of creature templates, [creature.<id>]       -> CreatureData
    scenario       a map plus the libraries its placements refer to       -> GameState

The editors (mapedit.py, creatured.py) only change these objects and write them back; the game
(cli.py, tui.py) reads them with load_scenario(). Nothing here knows how a battle is fought.

A map file:

    name = "Goblin Cave"
    ambient = "bright"                 # bright | dim | dark
    rows = [ "#####", "#...#", "#####" ]

    [legend]                           # tile character -> cell tags (Walkable, Opaque, anything)
    "." = ["Walkable"]
    "#" = ["Wall", "Opaque"]

    [[placement]]
    creature = "goblin"                # an id in a creature library
    cell = [2, 1]
    name = "Gruk"                      # optional; team = "..." optionally overrides the template's

A creature library:

    [creature.goblin]
    name = "Goblin"
    team = "goblins"
    hp = 12
    weapon = "1d6+2 slashing"          # the natural attack, in dice
    spells = []                        # known spells    (rules [spell.*])
    feats = []                         # what it is      (rules [feat.*])
    items = ["scimitar"]               # what it carries (rules [item.*]); `equipped` is optional
"""
from __future__ import annotations

import copy
import json
import re
import tomllib
from collections import deque
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Optional

from ruleset import RulesError, parse_damage
from skirmish import DEFAULT_RULES, Character, GameState, Grid


def ambients(rules=DEFAULT_RULES):
    """Light level name -> index, as the ruleset defines them (config.light_levels, darkest first)."""
    return {name: i for i, name in enumerate(rules.config.light_levels)}


AMBIENTS = ambients()                              # the default ruleset's; kept for the editors
DEFAULT_AMBIENT = DEFAULT_RULES.config.bright_light
DEFAULT_LEGEND = {".": ["Walkable"], "#": ["Wall", "Opaque"], "~": ["Water"]}


class ContentError(ValueError):
    """A problem in a map or creature file (or in the way a scenario fits together)."""


# --------------------------------------------------------------------------- writing TOML
# Python reads TOML but cannot write it, so here is the small subset these files need:
# strings, numbers, booleans, lists, tables and arrays of tables.

_BARE = re.compile(r"^[A-Za-z0-9_-]+$")


def _key(k):
    return k if _BARE.match(k) else json.dumps(k)


def _scalar(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v)                      # a JSON string is a valid TOML basic string
    if isinstance(v, (list, tuple)):
        items = [_scalar(x) for x in v]
        if len(items) > 1 and sum(map(len, items)) > 60 and all(isinstance(x, str) for x in v):
            return "[\n" + "".join(f"  {i},\n" for i in items) + "]"
        return "[" + ", ".join(items) + "]"
    raise TypeError(f"cannot write {v!r} as TOML")


def _is_array_of_tables(v):
    return isinstance(v, list) and bool(v) and all(isinstance(x, dict) for x in v)


def dump_toml(data):
    out = []

    def table(path, t):
        for k, v in t.items():
            if not isinstance(v, dict) and not _is_array_of_tables(v):
                out.append(f"{_key(k)} = {_scalar(v)}")
        for k, v in t.items():
            if isinstance(v, dict):
                container = bool(v) and all(isinstance(x, dict) for x in v.values())
                if not container:                        # a table of tables needs no header of its own
                    header(f"[{'.'.join(_key(p) for p in path + [k])}]")
                table(path + [k], v)
        for k, v in t.items():
            if _is_array_of_tables(v):
                for item in v:
                    header(f"[[{'.'.join(_key(p) for p in path + [k])}]]")
                    table(path + [k], item)

    def header(line):
        if out and out[-1] != "":
            out.append("")
        out.append(line)

    table([], data)
    return "\n".join(out).rstrip() + "\n"


def _read(path):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ContentError(f"cannot read {path}: {exc}") from exc
    try:
        return json.loads(text) if path.suffix == ".json" else tomllib.loads(text)
    except (json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ContentError(f"{path}: {exc}") from exc


def _unknown(table, allowed, where):
    for k in table:
        if k not in allowed:
            raise ContentError(f"{where}: unknown key '{k}'; allowed: {', '.join(sorted(allowed))}")


# --------------------------------------------------------------------------- maps

@dataclass
class Placement:
    creature: str
    cell: tuple
    name: Optional[str] = None
    team: Optional[str] = None


@dataclass
class MapData:
    name: str = "untitled"
    ambient: str = DEFAULT_AMBIENT
    rows: list = field(default_factory=list)
    legend: dict = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_LEGEND.items()})
    placements: list = field(default_factory=list)

    @classmethod
    def blank(cls, width, height, name="untitled", fill="."):
        return cls(name=name, rows=[fill * width for _ in range(height)])

    @property
    def width(self):
        return len(self.rows[0]) if self.rows else 0

    @property
    def height(self):
        return len(self.rows)

    def in_bounds(self, x, y):
        return 0 <= x < self.width and 0 <= y < self.height

    def char(self, x, y):
        return self.rows[y][x]

    def set_char(self, x, y, ch):
        row = self.rows[y]
        self.rows[y] = row[:x] + ch + row[x + 1:]

    def tags(self, x, y):
        return self.legend[self.char(x, y)]

    def walkable(self, x, y):
        return self.in_bounds(x, y) and "Walkable" in self.tags(x, y)

    def grid(self):
        return Grid({(x, y): self.tags(x, y) for y, x in product(range(self.height), range(self.width))})

    def placement_at(self, cell):
        return next((p for p in self.placements if tuple(p.cell) == tuple(cell)), None)

    # ---- files
    def to_dict(self):
        d = {"name": self.name, "ambient": self.ambient, "rows": list(self.rows),
             "legend": {k: list(v) for k, v in self.legend.items()}}
        if self.placements:
            d["placement"] = []
            for p in self.placements:
                item = {"creature": p.creature, "cell": list(p.cell)}
                if p.name:
                    item["name"] = p.name
                if p.team:
                    item["team"] = p.team
                d["placement"].append(item)
        return d

    @classmethod
    def from_dict(cls, d, source="<map>", levels=None):
        """`levels`: the light level names the map may use (default: the default ruleset's);
        `False` skips the check (the caller overrides the map's light level anyway)."""
        levels = list(AMBIENTS) if levels is None else levels
        _unknown(d, {"name", "ambient", "rows", "legend", "placement"}, source)
        rows = d.get("rows")
        if not (isinstance(rows, list) and rows and all(isinstance(r, str) for r in rows)):
            raise ContentError(f"{source}: rows must be a list of strings, one per map row")
        if len({len(r) for r in rows}) != 1 or not rows[0]:
            raise ContentError(f"{source}: all rows must have the same, non-zero, width "
                               f"(got widths {sorted({len(r) for r in rows})})")
        legend = d.get("legend", DEFAULT_LEGEND)
        if not isinstance(legend, dict) or not all(
                len(k) == 1 and isinstance(v, list) and all(isinstance(t, str) for t in v)
                for k, v in legend.items()):
            raise ContentError(f"{source}: legend must map single characters to lists of tags")
        ambient = d.get("ambient", DEFAULT_AMBIENT)
        if levels is not False and ambient not in levels:
            raise ContentError(f"{source}: ambient must be one of {', '.join(levels)}, got {ambient!r}")
        m = cls(name=str(d.get("name", "untitled")), ambient=ambient, rows=list(rows),
                legend={k: list(v) for k, v in legend.items()})
        for y, row in enumerate(rows):
            for x, ch in enumerate(row):
                if ch not in m.legend:
                    raise ContentError(f"{source}: tile {ch!r} at ({x}, {y}) is not in the legend")
        for i, p in enumerate(d.get("placement", [])):
            w = f"{source}: placement[{i}]"
            _unknown(p, {"creature", "cell", "name", "team"}, w)
            cell = p.get("cell")
            if not (isinstance(p.get("creature"), str) and isinstance(cell, list) and len(cell) == 2
                    and all(isinstance(c, int) and not isinstance(c, bool) for c in cell)):
                raise ContentError(f"{w}: needs creature = \"id\" and cell = [x, y]")
            if not m.in_bounds(*cell):
                raise ContentError(f"{w}: cell {cell} is outside the {m.width}x{m.height} map")
            m.placements.append(Placement(p["creature"], tuple(cell), p.get("name"), p.get("team")))
        return m


def load_map(path, levels=None):
    return MapData.from_dict(_read(path), str(path), levels)


def save_map(path, m):
    Path(path).write_text(dump_toml(m.to_dict()), encoding="utf-8")


def check_map(m, creatures=None):
    """Problems worth knowing about before playing. Each is a short sentence."""
    out = []
    seen = {}
    for p in m.placements:
        label = p.name or p.creature
        if not m.in_bounds(*p.cell):
            out.append(f"{label} is placed outside the map at {p.cell}")
            continue
        if not m.walkable(*p.cell):
            out.append(f"{label} stands on {m.char(*p.cell)!r} at {p.cell}, which is not walkable")
        if p.cell in seen:
            out.append(f"{label} and {seen[p.cell]} share the cell {p.cell}")
        seen[p.cell] = label
        if creatures is not None and p.creature not in creatures:
            out.append(f"{label} refers to '{p.creature}', which is not in the loaded creature libraries")
    if creatures is not None:
        grid, team_of = m.grid(), {}
        for p in m.placements:
            if p.creature in creatures:
                team_of[p.cell] = p.team or creatures[p.creature].team
        for cell, team in team_of.items():
            foes = [c for c, t in team_of.items() if t != team]
            if foes and not _connected(grid, cell, foes):
                out.append(f"nothing of another team can reach {m.placement_at(cell).creature} at {cell}")
        if len(set(team_of.values())) < 2 and m.placements:
            out.append("a battle needs creatures from at least two teams")
    return out


def _connected(grid, start, goals):
    goals, seen, queue = set(goals), {start}, deque([start])
    while queue:
        cur = queue.popleft()
        if cur in goals:
            return True
        for n in grid.neighbors(cur):
            if n not in seen:
                seen.add(n)
                queue.append(n)
    return False


# --------------------------------------------------------------------------- creatures

CREATURE_FIELDS = ("name", "team", "hp", "ac", "speed", "init", "attack_bonus", "weapon", "ranged",
                   "weapon_range", "dex_save", "con_save", "spell_dc", "spells", "feats", "items",
                   "equipped")
INT_FIELDS = ("hp", "ac", "speed", "init", "attack_bonus", "weapon_range", "dex_save", "con_save", "spell_dc")


@dataclass
class CreatureData:
    id: str
    name: str = ""
    team: str = "heroes"
    hp: int = 10
    ac: int = 10
    speed: int = 30
    init: int = 10
    attack_bonus: int = 0
    weapon: str = "1d4 bludgeoning"
    ranged: bool = False
    weapon_range: int = 60
    dex_save: int = 0
    con_save: int = 0
    spell_dc: int = 12
    spells: list = field(default_factory=list)
    feats: list = field(default_factory=list)
    items: list = field(default_factory=list)
    equipped: Optional[list] = None

    @property
    def display_name(self):
        return self.name or self.id.replace("_", " ").title()

    def to_dict(self):
        d = {"name": self.display_name}
        for f in CREATURE_FIELDS[1:]:
            v = getattr(self, f)
            if f == "equipped" and v is None:
                continue
            d[f] = list(v) if isinstance(v, list) else v
        return d

    @classmethod
    def from_dict(cls, cid, d, source="<creatures>"):
        where = f"{source}: creature '{cid}'"
        _unknown(d, set(CREATURE_FIELDS), where)
        c = cls(cid)
        for f in CREATURE_FIELDS:
            if f not in d:
                continue
            v = d[f]
            if f in INT_FIELDS and (not isinstance(v, int) or isinstance(v, bool)):
                raise ContentError(f"{where}: {f} must be a whole number, got {v!r}")
            if f in ("name", "team", "weapon") and not isinstance(v, str):
                raise ContentError(f"{where}: {f} must be text, got {v!r}")
            if f == "ranged" and not isinstance(v, bool):
                raise ContentError(f"{where}: ranged must be true or false")
            if f in ("spells", "feats", "items", "equipped") and not (
                    isinstance(v, list) and all(isinstance(x, str) for x in v)):
                raise ContentError(f"{where}: {f} must be a list of names")
            setattr(c, f, list(v) if isinstance(v, list) else v)
        return c

    def problems(self, rules=DEFAULT_RULES):
        """Everything wrong with this creature against a ruleset (empty list = fine)."""
        out = []
        if not self.team.strip():
            out.append("team is empty")
        if self.hp < 1:
            out.append("hp must be at least 1")
        if self.speed < 0:
            out.append("speed cannot be negative")
        try:
            parse_damage(self.weapon, "weapon", rules.damage_types)
        except RulesError as exc:
            out.append(str(exc))
        for kind, names, store in (("spell", self.spells, rules.spells), ("feat", self.feats, rules.feats),
                                   ("item", self.items, rules.items)):
            for n in names:
                if n not in store:
                    out.append(f"unknown {kind} '{n}'")
        count = {}
        for n in self.equipped or []:
            if n not in self.items:
                out.append(f"'{n}' is equipped but not carried")
            elif n in rules.items:
                slot, slots = rules.items[n].slot, rules.config.slots
                count[slot] = count.get(slot, 0) + 1
                if slot == rules.config.pack_slot:
                    out.append(f"'{n}' cannot be equipped (it is only carried)")
                elif count[slot] > slots[slot]:
                    out.append(f"too many items for the {slot} slot (at most {slots[slot]})")
        return out

    def to_character(self, cid, cell, name=None, team=None):
        return Character(
            id=cid, name=name or self.display_name, team=team or self.team, cell=tuple(cell), hp=self.hp,
            base_ac=self.ac, base_speed=self.speed, init=self.init, attack_bonus=self.attack_bonus,
            weapon_damage=self.weapon, ranged=self.ranged, weapon_range=self.weapon_range,
            saves={"DEX": self.dex_save, "CON": self.con_save}, spell_dc=self.spell_dc,
            spells=list(self.spells), feats=list(self.feats), items=list(self.items),
            equipped=None if self.equipped is None else list(self.equipped))


def load_creatures(*paths):
    """One or more creature libraries -> {id: CreatureData}. An id may appear only once."""
    out = {}
    for path in paths:
        data = _read(path)
        _unknown(data, {"creature"}, str(path))
        for cid, d in (data.get("creature") or {}).items():
            if cid in out:
                raise ContentError(f"{path}: creature '{cid}' is defined in two libraries")
            out[cid] = CreatureData.from_dict(cid, d, str(path))
    return out


def save_creatures(path, creatures):
    Path(path).write_text(dump_toml({"creature": {cid: c.to_dict() for cid, c in creatures.items()}}),
                          encoding="utf-8")


# --------------------------------------------------------------------------- scenarios

def build_state(m, creatures, rules=DEFAULT_RULES, ambient=None):
    """A map plus creature templates -> a GameState ready for BeginBattle."""
    grid, chars, taken = m.grid(), {}, {}
    unnamed = {}
    for p in m.placements:
        if not p.name:
            unnamed[p.creature] = unnamed.get(p.creature, 0) + 1
    index = {}
    for i, p in enumerate(m.placements, 1):
        if p.creature not in creatures:
            raise ContentError(f"placement at {p.cell}: unknown creature '{p.creature}'"
                               f"{_near(p.creature, creatures)}")
        tpl = creatures[p.creature]
        problems = tpl.problems(rules)
        if problems:
            raise ContentError(f"creature '{tpl.id}': {'; '.join(problems)}")
        if not m.walkable(*p.cell):
            raise ContentError(f"{p.name or p.creature} is placed at {p.cell}, which is not walkable")
        if p.cell in taken:
            raise ContentError(f"{p.name or p.creature} and {taken[p.cell]} share the cell {p.cell}")
        name = p.name
        if not name:
            index[p.creature] = index.get(p.creature, 0) + 1
            name = tpl.display_name + (f" {index[p.creature]}" if unnamed[p.creature] > 1 else "")
        if any(c.name == name for c in chars.values()):
            raise ContentError(f"two creatures are called '{name}'; give one a name in its placement")
        taken[p.cell] = name
        chars[i] = tpl.to_character(i, p.cell, name, p.team)
    levels = ambients(rules)
    wanted = ambient or m.ambient
    if wanted not in levels:
        raise ContentError(f"light level must be one of {', '.join(levels)}, got {wanted!r}")
    return GameState(grid, chars, ambient=levels[wanted])


def _near(name, options):
    import difflib
    close = difflib.get_close_matches(name, list(options), n=1)
    return f" (did you mean '{close[0]}'?)" if close else ""


def load_scenario(map_path, *creature_paths, rules=DEFAULT_RULES, ambient=None):
    """Read a map and the creature libraries it uses; return the GameState."""
    levels = False if ambient else ambients(rules)          # an explicit light level overrides the map's own
    return build_state(load_map(map_path, levels), load_creatures(*creature_paths), rules, ambient)


# --------------------------------------------------------------------------- the editors' shared base

class EditorError(Exception):
    """A command the editor refuses; the message is shown to the user. Nothing was changed."""


class EditorBase:
    """A line-command editor: parse a line, run `cmd_<verb>`, keep undo/redo, remember unsaved changes.
    Subclasses set `data`, list the verbs that change it in MUTATING, and write the commands."""

    title = "editor"
    MUTATING = frozenset()
    ALIASES = {"q": "quit", "?": "help", "u": "undo"}

    def __init__(self, sink=None, ask=None):
        self.sink = sink or (lambda line: print(line))
        self.ask = ask or (lambda prompt: input(prompt))
        self.data = None
        self.path = None
        self.dirty = False
        self.done = False
        self._undo, self._redo = [], []

    # ---- plumbing
    def write(self, *lines):
        for line in lines:
            self.sink(line)

    def reset_history(self):
        self._undo.clear()
        self._redo.clear()
        self.dirty = False

    def execute(self, line):
        words = line.split()
        if not words:
            return
        verb, args = words[0].lower(), words[1:]
        if verb == "quit!":
            verb, args = "quit", ["!"]
        verb = self.ALIASES.get(verb, verb)
        fn = getattr(self, "cmd_" + verb, None)
        if fn is None:
            self.write(f"! unknown command '{verb}' (try 'help')")
            return
        before = copy.deepcopy(self.data) if verb in self.MUTATING else None
        try:
            fn(args)
        except EditorError as exc:
            if before is not None:
                self.data = before                       # a refused command changes nothing
            self.write(f"! {exc}")
            return
        if before is not None:
            self._undo.append(before)
            self._redo.clear()
            self.dirty = True

    def run(self):
        self.write(f"{self.title} - type 'help' for commands")
        while not self.done:
            try:
                line = self.ask(self.prompt())
            except (EOFError, KeyboardInterrupt):
                break
            self.execute(line)

    def prompt(self):
        return f"{self.title}{'*' if self.dirty else ''}> "

    # ---- shared commands
    def cmd_undo(self, args):
        if not self._undo:
            raise EditorError("nothing to undo")
        self._redo.append(copy.deepcopy(self.data))
        self.data = self._undo.pop()
        self.dirty = True
        self.write("(undone)")

    def cmd_redo(self, args):
        if not self._redo:
            raise EditorError("nothing to redo")
        self._undo.append(copy.deepcopy(self.data))
        self.data = self._redo.pop()
        self.dirty = True
        self.write("(redone)")

    def cmd_quit(self, args):
        if self.dirty and args != ["!"]:
            raise EditorError("unsaved changes: 'save' first, or 'quit!' to discard them")
        self.done = True

    def cmd_help(self, args):
        self.write(self.HELP)

    # ---- argument helpers
    @staticmethod
    def cell(token):
        try:
            x, y = token.split(",")
            return int(x), int(y)
        except ValueError:
            raise EditorError(f"'{token}' is not a cell; write it as x,y") from None

    @staticmethod
    def integer(token, what):
        try:
            return int(token)
        except ValueError:
            raise EditorError(f"{what} must be a whole number, got '{token}'") from None
