# Rules file format

Spells, feats, items, effects and always-on rules are data. The engine ships with `core.toml`
(the engine's vocabulary: config, events, commands, modifiers), `rules.toml` (spells, effects,
always-on rules) and `library.toml` (weapons, armour, potions, feats; optional); you add your own
in more files: `extras.toml` has working examples. Everything in `core.toml` can be extended or
replaced too: see *Extending the ruleset* below.

```python
rules = load_rules("extras.toml", "my_gear.toml")        # core rules + your files
eng = Engine(state, rules=rules)
```

```
python cli.py --rules extras.toml       # the same, from the command line
```

Files are TOML (Python 3.11+) or JSON (by extension). A name defined twice is an error unless
the later entry says `replace = true`. Mistakes are reported when the file loads, with the
file, the entry and the field, and a suggestion when a name is nearly right:

```
extras.toml: effect 'poisoned' > on[0] > when: unknown name 'targt' (did you mean 'target'?); available here: ...
```

Entries come in two families. *Content*: **spells**, **feats** and **items** (what a creature can use, three different
things, below), and **effects** (what lingers on a creature, or with `global = true` applies to
everyone). `[meta]` declares the damage types.

---

## Spells, feats and items

All three are built from the same notation: an *active part* (an ability: cost, target, steps) and,
for feats and items, a *passive part* (`modify`, `on`, `data`, `light`: exactly what an effect has).
What differs is what they **mean** for a creature:

| | spell | feat | item |
|---|---|---|---|
| it is something a creature... | **knows** | **is** or has trained | **carries** |
| given in | `Character.spells` | `Character.feats` | `Character.items` (+ `equipped`) |
| command | `Cast` | `UseFeat` | `UseItem`, `Equip`, `Unequip` |
| declared by event | `SpellDeclared` | `FeatUsed` | `ItemUsed` |
| tag on everything it causes | `spell` | `feat` | `item` |
| passive part | no | yes, always on | yes, **while equipped** |
| active part | the spell itself | `[feat.x.ability]` | `[item.x.ability]`, if equipped (or if slot is `pack`) |
| limit | resource cost only | `uses` per battle | `charges`; `consumable` items are used up |
| can be lost | no | never | unequipped, used up, handed on |
| category | | `class`, `race`, `general` | `slot`: `weapon armor shield neck ring trinket pack` |
| engine-only extra | concentration | | `weapon = { ... }`, equipment slots |

Because the kinds share one machinery, a rule can tell them apart through the tags
(`'item' in tags`, "spells deal no damage to the antimagic-warded") or ignore the difference.
Names of spells, feats, items and (plain) effects must be different from each other, with one
exception: a spell and an effect may share a name, by the convention that a spell applies the
effect of the same name. A feat's or item's passive part is registered as an effect with the
feat's/item's own name, which is why those names are unique.

```toml
[feat.second_wind]                          # a feat: permanent, 1 use per battle
category = "class"
uses = 1
text = "Once per battle, as a bonus action, recover 1d10+3 hit points."
[feat.second_wind.ability]
cost = "bonus"
target = { kind = "self" }
steps = [ { heal = "1d10+3" } ]

[item.flame_tongue]                         # an item: a weapon with a passive part, while wielded
slot = "weapon"
tags = ["magic", "flaming"]
weapon = { damage = "1d8+1 slashing", bonus = 1 }
modify = [ { on = "damage", when = "source == owner and 'flaming' in tags", add = "1d6 fire" } ]

[item.potion_of_healing]                    # an item: carried, used up when drunk
text = "Drink (bonus action): heal 2d4+2."
consumable = true
[item.potion_of_healing.ability]
cost = "bonus"
target = { kind = "self" }
steps = [ { heal = "2d4+2" } ]
```

**Feat keys:** `text`, `category`, `uses`, `tags`, the passive keys (`data`, `light`, `modify`, `on`)
and `ability` (keys as in a spell, except `text`). A feat needs a passive part or an ability.
A feat has no `duration` or `end_on`: it cannot end.

**Item keys:** `text`, `slot`, `tags`, `weapon`, `charges`, `consumable`, the passive keys and
`ability`. `weapon = { damage, ranged, range, bonus }` is for slot `weapon` only (`range` in
units, needed when `ranged`; `bonus` is added to attack rolls made with it). `consumable` and
`charges` need an `ability`. An item with slot `pack` is carried, not worn, so it has no passive
part. Slots hold: weapon 1, armor 1, shield 1, neck 1, ring 2, trinket 2.

At the start of a battle a creature equips what fits (or exactly the list in `equipped`), then
its feats' and equipped items' passive parts switch on. `Equip`/`Unequip` are free actions on
your own turn. An item's ability can only be used while it is equipped (items in the `pack`
slot always can). `Character.innate` still exists for raw effects such as monster traits.

---

## Spells

```toml
[spell.firebolt]
cost = "action"                      # action | bonus | reaction
tags = ["fire"]                      # labels carried by every event the spell causes
target = { kind = "creature", range = 60 }
text = "Ranged attack roll against one creature. On a hit: 5 damage."
steps = [ { attack = true, ranged = true, on_hit = [ { damage = 5 } ] } ]
```

| key | meaning |
|---|---|
| `cost` | the resource spent: `action`, `bonus` or `reaction` |
| `tags` | strings. `spell` is always added. Rules can test them: `'fire' in tags` |
| `target` | see below |
| `steps` | what happens, per target |
| `concentration` | `true`: casting ends the caster's previous concentration; effects applied with `bound = true` end with it |
| `trigger` | reaction spells only; see *Reactions* |
| `text` | shown by the spellbook |

**Targets** (`range`, `radius` in world units; a cell is 5 units):

| kind | keys | steps run for |
|---|---|---|
| `creature` | `range`, `sight` (must be visible) | the one target |
| `allies` | `range`, `max` (default 6) | each chosen ally |
| `cell` (alias `area`) | `range`, `radius`, `per_target` (default true), `exclude_allies` | each creature within `radius` of the cell, in id order. With `per_target = false` the steps run once and see all of them (needed for `budget`) |
| `self` | none | the caster |

### Steps

A step is a table with exactly **one verb** plus optional keys. Every step accepts
`when = "expression"` (skipped if false).

| verb | value | other keys |
|---|---|---|
| `damage` | amount: a number, dice, typed dice or an expression | `to`, `from`, `tags` |
| `heal` | amount: a number, dice or an expression (no damage types) | `to` |
| `apply` | effect name | `to`, `bound`, `data = { key = expr }`, `budget` |
| `save` | ability ("CON") | `dc`, `to`, `tags`, `on_fail = [...]`, `on_success = [...]` |
| `attack` | `true` | `ranged`, `tags`, `on_hit = [...]`, `on_miss = [...]` |
| `set` | `{ key = expr }` | *(effects only)* change the effect's own data |
| `end` | reason string | *(effects only)* the effect ends itself |
| `spend` | resource name | `to`: use up an action/bonus/reaction (announces `ActionSpent`) |
| `count` | counter name | `add` (default 1), `to`: add to a per-creature counter |
| `emit` | event name | `with = { field = expr }`, `tags`: announce an event (any kind in the rules) |

Commands also have `activate`, `weapon_attack`, `move`, `equip`, `unequip`, `begin_battle` and
`advance_turn` (see *Commands*).

### Damage, healing and dice

An amount is any of:

| write | meaning |
|---|---|
| `5` | a flat number (untyped) |
| `"3d8"`, `"2d6-1d4"`, `"1d4+1"` | dice and a flat bonus, rolled one die at a time, left to right |
| `"1d8+1 slashing"` | the same with a **damage type** after it |
| `"1d8+1 slashing, 1d4 fire"` | several sources, each with its own dice and type |
| `"hp(target) // 4"` | an expression (anything that is not dice) |

Types come from `[meta] damage_types = [...]` (the core file declares the thirteen SRD ones; a
typo such as `slashign` is rejected with a suggestion). A part never goes below 0, and a hit with
no type is "untyped". One hit is **one** `Damaged` event, however many parts it has.

What happens to a hit, in order: roll the parts; let effects add damage (`modify on = "damage"` with
`add`, which can itself be dice and typed); sum each damage *type*; multiply each type by the
resistances and vulnerabilities that apply (`mul`, rounded down); sum; subtract from hit points.
The `Damaged` event keeps all of it: `parts` (before resistance), `components` (per type, after),
`adjust` (which effect changed which type, by what factor) and `rolled` (every die). The tag set
of the event includes the damage types, so `'fire' in tags` works on `Damaged` too.

Weapons roll their `weapon.damage`; a creature with no weapon rolls its natural attack, which is
any amount too (`Character.weapon_damage = "1d6+2 piercing"`).

**Conditional notation.** `attack` runs `on_hit` or `on_miss`; `save` runs `on_fail` or
`on_success`; any step can add `when`. Blocks nest:

```toml
[spell.backfire]
cost = "action"
target = { kind = "creature", range = 30 }

[[spell.backfire.steps]]
attack = true
ranged = true
on_hit = [ { damage = 2 }, { save = "CON", on_fail = [ { apply = "wither" } ] } ]
on_miss = [ { damage = 1, to = "caster", from = "caster" } ]
```
TOML 1.0 does not allow line breaks inside `{ ... }`, so each inline table stays on one line.
For long steps use `[[spell.NAME.steps]]` (one table per step, as above) or
`[[effect.NAME.on]]`, or write the file as JSON.

Defaults: the **target** of `damage`/`heal`/`save`/`apply` is the spell's current target (in an
effect: its owner). The **source** of damage is the caster (in an effect: whoever created it).
The save **DC** is the caster's `spell_dc`. `tags` default to the spell's (plus `attack`/`ranged`
inside an attack).

`apply ... budget = 24` (area spells with `per_target = false`) applies to the lowest-hp creatures
first while their running hit-point total stays within the budget, skipping those that already
have the effect. That is how Sleep works.

---

## Effects

```toml
[effect.wither]
text = "Loses 2 hit points at the start of each of its turns, for 5 turns or until healed."
data = { remaining = 5 }
end_on = [ { event = "Healed", when = "target == owner" }, { event = "Downed", when = "target == owner" } ]

[[effect.wither.on]]
event = "TurnStarted"
when = "actor == owner"
do = [
  { damage = 2 },
  { set = { remaining = "data['remaining'] - 1" } },
  { end = "expired", when = "data['remaining'] <= 0" },
]
```

| key | meaning |
|---|---|
| `tags` | labels. The tag `incapacitating` makes the owner incapacitated. Events the effect causes carry them |
| `global` | `true`: an always-on rule with no owner (`owner` is `None`). It cannot have `data`, `duration`, `light` or `end_on` |
| `data` | initial values (numbers or expressions), readable as `data['key']` |
| `duration` | `{ rounds = N }`: ends at the start of round `created + N` |
| `light` | `{ bright = 20, dim = 40 }`: a light on the owner's cell when applied, removed when it ends |
| `modify` | change a derived value (below) |
| `on` | run steps when an event happens |
| `end_on` | end when an event happens (`reason` defaults to the event's name) |

An effect that ends in the middle of its own steps stops running them.

### `modify`

```toml
modify = [ { on = "save_roll", when = "creature == owner and 'poison' in tags", advantage = "antivenom" } ]
```

| `on` | variables (besides the effect's) | can use |
|---|---|---|
| `attack_roll` | `attacker`, `target`, `tags`, `ranged` | `add`, `advantage`, `disadvantage` |
| `save_roll` | `creature`, `source`, `stat`, `tags` | `add`, `advantage`, `disadvantage` |
| `damage` | `source`, `target`, `tags` | `add` (dice, typed) with optional `type`, **or** `mul` (per damage type) |
| `ac`, `max_hp` | `creature` | `add` |
| `speed` | `creature` | `mul` |
| `visibility` | `creature` (being seen), `viewer` | `hides = true` |

**Damage modifiers.** Extra damage and resistance are different modifiers (a rule has either):

```toml
# extra damage: dice, optionally typed; or a flat number with a separate type
modify = [ { on = "damage", when = "source == owner and 'flaming' in tags", add = "1d6 fire" } ]
modify = [ { on = "damage", when = "source == owner", add = 3, type = "necrotic" } ]
# resistance / vulnerability / immunity: a factor on one damage type (`damage_type` is available)
modify = [ { on = "damage", when = "target == owner and damage_type == 'fire'", mul = 0.5 } ]   # resist
modify = [ { on = "damage", when = "target == owner and damage_type == 'cold'", mul = 2 } ]     # vulnerable
modify = [ { on = "damage", when = "target == owner and damage_type == 'poison'", mul = 0 } ]   # immune
```

Factors multiply (two resistances to the same type make a quarter), and a vulnerability cancels a
resistance. Extra damage that an effect adds is rolled as well, and resisted like any other.

`advantage` / `disadvantage` take a short reason that is shown in the log. If both apply they
cancel, and only one d20 is rolled when neither (or both) do.

---

## Expressions

The language in `when`, `add`, `mul`, `dc`, `to`, `from`, amounts and `data` is a safe subset of
Python expressions: numbers, strings, `True/False/None`, tuples, `+ - * / // %`, comparisons,
`and or not`, `in`, `is None`, `x if c else y`, and calls to the functions below. There is no
attribute access, indexing (except `data['key']`), lambda, comprehension or import: those are
rejected when the file loads.

**Variables.** `owner` (who has the effect), `creator` (who cast it), `data`, `created` (round
it was applied), `round` are always there inside effects. After that it depends on where you are:

| where | also available |
|---|---|
| `modify` | see the table above |
| `on` / `end_on` (`when`, steps) | the triggering event's fields (table below), and `tags` = the event's tags |
| spell steps | `caster`, `target` (current), `cell`, `tags`, `round` |
| reaction `trigger` | `caster` (the reactor), `round`, and the event's fields |
| reaction spell steps | as spell steps, plus the event's fields as `ev_<field>` (`ev_actor`) |
| effect `data` | `owner`, `creator`, `round` |

**Functions** (creatures are ids; `within` also accepts cells):

| | |
|---|---|
| `alive(c)`, `incapacitated(c)`, `hp(c)`, `max_hp(c)`, `below_max_hp(c)` | state of a creature |
| `has_effect(c, 'name')`, `threatened(c)` | effects; attacked this round or the last |
| `allied(a, b)`, `team(c)`, `within(a, b, units)` | relations and exact Euclidean range |
| `light(x)` | `'dark'`, `'dim'` or `'bright'` at a creature or cell |
| `can_see(a, b)` | not usable inside a `visibility` rule (it would recurse) |
| `enemy_melee_near(c)`, `spell_dc(c)`, `key(c)` | melee threat, spell DC, turn-order key |
| `has_resource(c, 'action')`, `is_current(c)`, `battle_started()`, `battle_over()` | turn state |
| `weapon_range(c)`, `melee_reach()` | reach, in units |
| `enemies(a, b)` | not allied *(written as data in `core.toml`)* |
| `min`, `max`, `abs` | |

This list is not fixed: every function is either a Python **check** or a **check written as data**,
and you can add your own (next section). A wrong name or argument count is rejected on load.

## Events and tags

Every event has `tags`. They flow down: a spell's tags (plus `spell`) are on its declaration, its
attack roll (plus `attack`, and `ranged`), the damage and the saving throw it causes. A weapon
attack carries `attack`, `weapon` and `melee` or `ranged`. An effect's tags are on its own
application/removal and on the damage and saves it causes.

These are the stock events (`core.toml`); you can define more (see *Events*). Events you can listen for, and the fields their conditions can read (`EffectApplied`/`EffectEnded`
expose the affected creature as `affected`, so `owner` keeps meaning the effect's owner):

| event | fields |
|---|---|
| `BattleBegan` | `order` |
| `RoundStarted` | `round` |
| `TurnStarted` | `actor`, `round` |
| `TurnEnded` | `actor` |
| `ActionSpent` | `actor`, `resource` |
| `AttackDeclared` | `actor`, `target` |
| `AttackFizzled` | `actor`, `target` |
| `AttackRolled` | `actor`, `target`, `rolls`, `bonus`, `total`, `ac`, `hit`, `advantage`, `adv_reasons`, `dis_reasons` |
| `SpellDeclared` | `actor`, `spell`, `targets`, `cell` |
| `SpellFizzled` | `actor`, `spell` |
| `MoveDeclared` | `actor`, `path` |
| `MoveFizzled` | `actor` |
| `Moved` | `actor`, `origin`, `dest`, `cost` |
| `FeatUsed` | `actor`, `feat`, `targets`, `cell` |
| `ItemUsed` | `actor`, `item`, `targets`, `cell` |
| `AbilityFizzled` | `actor`, `kind`, `name` |
| `ItemConsumed` | `actor`, `item` |
| `Equipped` | `actor`, `item` |
| `Unequipped` | `actor`, `item` |
| `Dashed` | `actor` |
| `Helped` | `actor`, `target` |
| `Interacted` | `actor`, `obj` |
| `SaveRolled` | `actor`, `stat`, `dc`, `roll`, `total`, `success`, `reason`, `rolls`, `advantage`, `adv_reasons`, `dis_reasons` |
| `Damaged` | `source`, `target`, `amount`, `parts`, `label`, `components`, `adjust`, `rolled` |
| `Healed` | `source`, `target`, `amount`, `requested` |
| `Downed` | `target` |
| `Incapacitated` | `target`, `cause` |
| `Recovered` | `target` |
| `EffectApplied` | `effect_id`, `kind`, `affected`, `source` |
| `EffectEnded` | `effect_id`, `kind`, `affected`, `reason` |
| `BattleEnded` | `winner` |

`AttackDeclared`, `SpellDeclared`, `FeatUsed`, `ItemUsed` and `MoveDeclared` happen *before* the action resolves, and
whatever they trigger finishes first. Damage is applied before `Damaged` is emitted, so a
condition on `Damaged` already sees the new hit points.

## Reactions

A `reaction` spell has a trigger. After the named event, every creature that knows the spell, has
its reaction and passes `when` is offered it; the chooser (the player, or `ScriptedChooser` in
tests) decides. `target` says who the spell applies to (default: the event's `target`).

```toml
[spell.parry]
cost = "reaction"
target = { kind = "creature", range = 30 }
trigger = { event = "AttackDeclared", when = "allied(caster, target) and within(caster, target, 30)", target = "actor" }
steps = [ { damage = 1, to = "ev_actor", from = "caster" } ]
```

## Extending the ruleset

The engine names nothing a ruleset might want to change. Python supplies **primitives**: checks,
validators and step verbs, registered in `registry.py` (the stock ones are in `primitives.py`).
Data **composes** them. Adding to the game is therefore one of three things:

| you want | you write |
|---|---|
| a new predicate, e.g. `below_max_hp(target)` | a `[check.*]` in data, or one decorated Python function |
| a new kind of event, or a new command | a few lines of TOML; no code |
| a new *kind of action* no existing verb can express | one Python function (a verb); then data uses it |

### Checks

A check is a predicate or query usable in any `when`, `add`, `dc`, amount... Write it as data when
it can be said with other checks:

```toml
[check.wounded]
args = ["c"]
expr = "alive(c) and hp(c) * 2 <= max_hp(c)"       # then:  when = "wounded(target)"
```

Write it in Python when it cannot. The engine comes first, then the arguments:

```python
from registry import check, REGISTRY

@check("below_max_hp")                              # registered on the default toolbox
def below_max_hp(game, c):
    return game.ch(c).hp < game.max_hp(c)

# a rules file now says   when = "below_max_hp(target)"
# and Python code can say game.checks['below_max_hp'](target)
```

Checks must be registered before the rules load, because loading checks every name and argument
count. To keep experiments out of the defaults, copy the toolbox:

```python
reg = REGISTRY.copy()
reg.checks.add("is_flanked", lambda game, c: ...)
rules = load_rules("my.toml", registry=reg)
```

A data check can call other checks but not itself. A later file may replace one with `replace = true`.

### Events

```toml
[event.Shoved]
fields = ["actor", "target"]                        # what a rule's condition can read

[event.Rallied]
fields = ["actor", "target", "amount"]
defaults = { amount = 3 }                           # fields with a default come last (`optional = [...]` = none)
```

Once defined, an effect can listen (`event = "Shoved"`), a step can announce it
(`{ emit = "Shoved", with = { actor = "actor", target = "target" } }`) and Python gets a class
(`rules.event_classes["Shoved"]`, or `game.emit_named("Shoved", actor=1, target=2)`). The stock events are
importable from `skirmish` (`from skirmish import Damaged`). `aliases = { owner = "affected" }`
renames a field inside rules, where its name would clash with the effect's own variable.

### Commands

A command is a dataclass (`fields`), preconditions (`guards`, `requires`) and steps (`do`):

```toml
[command.Shove]
fields = ["actor", "target"]
requires = [
  { when = "has_resource(actor, 'bonus')", error = "no bonus action" },
  { when = "alive(target) and enemies(actor, target)", error = "invalid target" },
  { when = "within(actor, target, melee_reach())", error = "target out of reach" },
]
do = [ { spend = "bonus" }, { emit = "Shoved", with = { actor = "actor", target = "target" } } ]
```

```python
game.submit(game.command("Shove", actor=1, target=3))      # or rules.command_classes["Shove"](...)
```

In `cli.py`, a command you define is typed by its lowercase name, and the words after it fill its
fields in order: `shove gruk` (you are the actor; creature names, `x,y` cells and numbers are recognised, and a
field whose default is a tuple, like `targets`, takes all the remaining words). `help` lists them, and events
the stock rules do not define are printed generically (`Shoved: actor=Aldric, target=Gruk`). `shove.toml` is a
working example.

The first failing precondition rejects the command with its `error`; a `validator` entry
(`{ validator = "path", args = ["actor", "path"] }`) is a Python function that returns the message.
`do` runs in order, and every step sees the command's fields as variables, plus `command` and `round`.
Any step verb that works everywhere (`damage`, `heal`, `apply`, `save`, `spend`, `count`, `emit`) works here; give
`to = ...` where a step needs a target. `actor` names the field of who acts (default: `actor`).

Only the commands' **actions** need Python, and they are verbs: `activate = "spell"|"feat"|"item"`
(with `name`, `targets`, `cell`), `weapon_attack`, `move`, `equip`, `unequip`, `begin_battle`,
`advance_turn`. The stock commands in `core.toml` (Attack, Cast, Move, Dash, ...) are built exactly this
way and are replaceable (`replace = true`).

**Guards** are named bundles of preconditions that commands share. By default a command gets
`config.default_guards` (`in_battle`, `my_turn`, `capable`); `guards = [...]` overrides it (EndTurn
may be used while incapacitated; BeginBattle needs `not_started`):

```toml
[guard.has_bonus]
requires = [ { when = "has_resource(actor, 'bonus')", error = "no bonus action" } ]
```

### Modifiers

`modify = [ { on = "ac", ... } ]` works on any `[modifier.*]`. Add one to make a new derived value
that effects can change; ask for it from Python with `game.modifiers("name", creature=...)`:

```toml
[modifier.initiative]
vars = ["creature"]                # names a rule's `when` / `add` can read
ops = ["add"]                      # add | mul | advantage | disadvantage | hides
```

`add = "dice"` makes the amount rolled, typed damage; `mul_vars = ["damage_type"]` makes a multiplier apply once per
kind. The engine's own pipelines query `attack_roll`, `save_roll`, `damage`, `ac`, `max_hp`, `speed` and
`visibility` by name, so those must exist.

### Config

`[config]` holds every number and name the engine used to hardcode: `unit`, `melee_reach`, `max_depth`,
`resources` (and `reaction_resource`), `turn_counters`, `slots`, `pack_slot`, `weapon_slot`,
`feat_categories`, `incapacitating_tag`, `concentration_effect`, `light_levels`, `default_save_dc`
(an expression), `default_guards`, the `tags` the engine puts on events, and **roles**:

```toml
[config.roles]
damaged = "Damaged"                # which event the engine emits when a hit lands
```

Point a role at your own event to change what the engine announces; the event must carry the
fields the engine supplies (checked on load; others need defaults). `[config.ability_roles.*]` does the
same for spells, feats and items. A later file can override single keys; tables merge.
Add a resource by listing it in `resources` (`cost = "free"` then works in spells and
`has_resource(actor, 'free')` in commands).

### What stays in Python

The *shape* of the loop: `emit` (effects' `end_on`, then `on` triggers, then the reaction window,
depth-first), *Declared* events whose reactions finish before the action resolves and
re-validation after them, the damage pipeline (roll, add, resist, sum, apply), and the three sources
of abilities (spell, feat, item) with their targeting kinds. Everything they *name* is data.

---

## Cookbook

| you want | write |
|---|---|
| a rule that applies to everyone | an effect with `global = true` and `modify` or `on` |
| "attacks against an incapacitated creature have advantage" | `modify = [ { on = "attack_roll", when = "'attack' in tags and incapacitated(target)", advantage = "incapacitated" } ]` (see `incapacity_advantage`) |
| gear: advantage on saves against poison | an `item` with `modify on = "save_roll"`, `when = "creature == owner and 'poison' in tags"` (see `antivenom_amulet`) |
| gear that reacts to events | an `item` with `on` (see `spiked_armor`) |
| a flat bonus racial trait | a `feat` with `modify` and `add` (see `thick_skin`) |
| a weapon with dice | an `item` in slot `weapon`: `weapon = { damage = "1d8+1 slashing" }` |
| armour or a shield | an `item` in slot `armor` / `shield` with `modify on = "ac"` |
| fire resistance | `modify on = "damage"` with `damage_type == 'fire'`, `mul = 0.5`: as a ring (item) or a racial feat |
| a potion | an `item` with `consumable = true` and an `ability` |
| a once-per-battle class feature | a `feat` with `uses = 1` and an `ability` |
| a trap on a cell | a global effect: `on = [ { event = "Moved", when = "dest == (3, 1)", do = [ { damage = 3, to = "actor" } ] } ]` |
| something that wears off | `duration = { rounds = N }`, or a counter in `data` ticked by an `on` rule |
| a poison / curse tag | put `tags = ["poison"]` on the spell and on its effect |
| a new predicate | `[check.name]` with `args` and `expr`, or `@check("name")` in Python |
| a new command | `[command.Name]`: `fields`, `requires`, `do` (see *Commands*) |
| a new event others can react to | `[event.Name]`, then `{ emit = "Name", ... }` and `on = [ { event = "Name", ... } ]` |

## Limits

* There are no critical hits: a hit is a hit, and dice are not doubled.
* Resistances multiply and do not merge ("resistance does not stack" is not enforced).
* Dice amounts are fixed in the file. To scale with a variable, use an expression, which gives a
  number, not dice.
* Items have no weight, attunement or recharge; `Equip` and `Unequip` are free.
* Feat uses and item charges last for one battle (they are not restored by a rest).
* Traps are rules keyed on cells (`dest == (x, y)`), not objects placed on the map.
* Applying an effect twice gives two instances; prevent that with a `when` such as
  `not has_effect(target, 'name')`.
* Durations are in rounds. `light` is placed where the owner stood when it was applied.
* Which global rules are on is decided by which files you load; there is no per-battle switch.
