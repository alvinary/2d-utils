"""primitives.py - the stock primitives a rules file can call: checks, validators and step verbs.

Everything here is registered on registry.REGISTRY, which is what load_rules() checks files
against. This is the *only* place that has to change to give rules a new ability that cannot be
written as data; adding one is a decorated function:

    @check("is_flanked")                        # usable as is_flanked(target) in any expression
    def _(game, c): ...

    @validator("has_ammo")                      # usable as { validator = "has_ammo", args = ["actor"] }
    def _(game, actor): return None if ... else "out of ammo"

    verbs.add("shove", Verb("shove", run=..., parse=...))      # usable as a step: { shove = "target" }

Each function receives the engine ("game") first. The functions are deliberately thin: the logic
lives in Engine methods, so Python code can call the same things (game.checks[...], game.damage(),
game.apply_effect(), ...).

The step verbs come in two groups: those that work anywhere (damage, heal, apply, save, spend,
count, emit), and those tied to one place (attack in spells; set and end in effects; activate,
weapon_attack, move, equip, unequip, begin_battle and advance_turn in commands).
"""
from __future__ import annotations

from registry import REGISTRY, check, validator
from ruleset import ABILITY_KINDS, NAME_RE, DamageSpec, ExprError, RulesError, Verb, _suggest

verbs = REGISTRY.verbs


# =========================================================================== checks
# Predicates and queries for expressions. `game` is the Engine; creatures are ids.

def _pos(game, x):
    """A creature id or a cell -> a cell."""
    return game.ch(x).cell if isinstance(x, int) else x


@check("alive")
def _alive(game, c):
    """True for a known creature with hit points left."""
    return c in game.state.chars and game.ch(c).hp > 0


@check("incapacitated")
def _incapacitated(game, c):
    return game.incapacitated(c)


@check("hp")
def _hp(game, c):
    return game.ch(c).hp


@check("max_hp")
def _max_hp(game, c):
    return game.max_hp(c)


@check("below_max_hp")
def _below_max_hp(game, c):
    return game.ch(c).hp < game.max_hp(c)


@check("has_effect")
def _has_effect(game, c, kind):
    return game.has_effect(c, kind)


@check("threatened")
def _threatened(game, c):
    return game.threatened(c)


@check("allied")
def _allied(game, a, b):
    return game.allied(a, b)


@check("team")
def _team(game, c):
    return game.ch(c).team


@check("within")
def _within(game, a, b, units):
    """Exact Euclidean range between creatures or cells."""
    return game.within(_pos(game, a), _pos(game, b), units)


@check("light")
def _light(game, x):
    """The name of the light level (see config.light_levels) at a creature or a cell."""
    return game.cfg.light_levels[game.light_level(_pos(game, x))]


@check("can_see")
def _can_see(game, a, b):
    return game.can_see_in_rule(a, b)


@check("enemy_melee_near")
def _enemy_melee_near(game, c):
    return game.enemy_melee_near(c)


@check("spell_dc")
def _spell_dc(game, c):
    """A creature's spell DC; 10 for anything that is not a creature (a global rule's `caster`)."""
    return game.ch(c).spell_dc if c in game.state.chars else 10


@check("key")
def _key(game, c):
    """Turn-order sort key: earlier in the order is smaller."""
    return game.key(c)


@check("has_resource")
def _has_resource(game, c, resource):
    """True if the creature still has this resource (action, bonus, ...) this turn."""
    return game.has_resource(c, resource)


@check("battle_started")
def _battle_started(game):
    return game.state.started


@check("battle_over")
def _battle_over(game):
    return game.state.over


@check("is_current")
def _is_current(game, c):
    """True if it is this creature's turn."""
    return c == game.current


@check("weapon_range")
def _weapon_range(game, c):
    return game.weapon_of(c).range


@check("melee_reach")
def _melee_reach(game):
    return game.cfg.melee_reach


for _name, _fn in (("min", min), ("max", max), ("abs", abs)):
    REGISTRY.checks.add(_name, _fn, bind=False, arity=(1, None) if _name != "abs" else (1, 1))


# =========================================================================== validators
# Command legality tests: return an error message, or None when the command is legal.

@validator("ability")
def _v_ability(game, actor, kind, name, targets, cell):
    """Can `actor` activate this spell/feat/item now (cost, uses, target)?"""
    return game.ability_error(actor, kind, name, targets, cell)


@validator("equip")
def _v_equip(game, actor, item, mode):
    """mode is 'equip' or 'unequip'."""
    return game.equip_error(actor, item, mode)


@validator("path")
def _v_path(game, actor, path):
    return game.path_error(actor, list(path))


@validator("begin_battle")
def _v_begin(game, participants):
    return game.begin_battle_error(list(participants))


# =========================================================================== step verbs

def _who(step, key, default, env):
    return int(step.args[key](env)) if key in step.args else default


# ---- damage and healing

def _parse_amount(typed):
    def parse(loader, item, val, sc, w, step):
        step.args["amount"] = loader.amount(val, sc, f"{w} > {'damage' if typed else 'heal'}", typed=typed)
    return parse


def _run_damage(game, step, ctx, env):
    tgt = _who(step, "to", ctx.target, env)
    if tgt is None:
        raise ExprError(f"{ctx.label}: 'damage' has no target here; add to = ...")
    amount = step.args["amount"]
    base = amount if isinstance(amount, DamageSpec) else int(amount(env))
    game.damage(_who(step, "from", ctx.caster, env), tgt, base, label=ctx.label, tags=ctx.tags | step.tags)


def _run_heal(game, step, ctx, env):
    tgt = _who(step, "to", ctx.target, env)
    if tgt is None:
        raise ExprError(f"{ctx.label}: 'heal' has no target here; add to = ...")
    game.heal(ctx.caster, tgt, game.roll_amount(step.args["amount"], env), tags=ctx.tags | step.tags)


verbs.add("damage", Verb("damage", _run_damage, _parse_amount(True), keys=frozenset({"to", "from", "tags"}),
                         text="damage = amount"))
verbs.add("heal", Verb("heal", _run_heal, _parse_amount(False), keys=frozenset({"to"}), text="heal = amount"))


# ---- effects

def _parse_apply(loader, item, val, sc, w, step):
    if not isinstance(val, str):
        raise RulesError(f"{w}: apply = \"effect_name\"")
    loader.reference_effect(val, w)
    step.args["effect"] = val
    step.args["bound"] = bool(item.get("bound", False))
    if "budget" in item:
        step.args["budget"] = loader.expr(item["budget"], sc, w + " > budget")
    step.args["data"] = {k: loader.expr(v, sc, f"{w} > data.{k}") for k, v in (item.get("data") or {}).items()}


def _run_apply(game, step, ctx, env):
    name = step.args["effect"]
    data = {k: e(env) for k, e in step.args["data"].items()}
    bound = ctx.conc_id if step.args["bound"] else None
    if "budget" in step.args:                # affect the lowest-hp targets while the total fits
        limit, total = step.args["budget"](env), 0
        pool = sorted((t for t in ctx.targets if game.ch(t).hp > 0 and not game.has_effect(t, name)),
                      key=lambda t: (game.ch(t).hp, t))
        for t in pool:
            if total + game.ch(t).hp > limit:
                break
            total += game.ch(t).hp
            game.apply_effect(name, t, ctx.caster, data, bound_to=bound)
        return
    t = _who(step, "to", ctx.target, env)
    if t is not None and game.ch(t).hp > 0:
        game.apply_effect(name, t, ctx.caster, data, bound_to=bound)


verbs.add("apply", Verb("apply", _run_apply, _parse_apply, keys=frozenset({"to", "bound", "budget", "data"}),
                        text="apply = effect"))


def _parse_set(loader, item, val, sc, w, step):
    if not isinstance(val, dict) or not val:
        raise RulesError(f"{w}: set = {{ key = expression }}")
    step.args["values"] = {}
    for k, v in val.items():
        step.args["values"][k] = loader.expr(v, sc, f"{w} > set.{k}")
        loader.declare_data_key(k)


def _run_set(game, step, ctx, env):
    for key, expr in step.args["values"].items():
        ctx.eff.data[key] = expr(env)


verbs.add("set", Verb("set", _run_set, _parse_set, scopes=frozenset({"effect"}), text="set = { key = expr }"))


def _parse_end(loader, item, val, sc, w, step):
    step.args["reason"] = val if isinstance(val, str) else "ended"


verbs.add("end", Verb("end", lambda game, step, ctx, env: game.end_effect(ctx.eff.id, step.args["reason"]),
                      _parse_end, scopes=frozenset({"effect"}), text="end = reason"))


# ---- rolls

def _parse_save(loader, item, val, sc, w, step):
    if not isinstance(val, str):
        raise RulesError(f"{w}: save = \"CON\" (the ability to roll)")
    step.args["stat"] = val
    if "dc" in item:
        step.args["dc"] = loader.expr(item["dc"], sc, w + " > dc")


def _run_save(game, step, ctx, env):
    tgt = _who(step, "to", ctx.target, env)
    if "dc" in step.args:
        dc = int(step.args["dc"](env))
    else:
        dc = int(game.cfg.default_save_dc(game.env(caster=ctx.caster, target=ctx.target)))
    ok = game.save(tgt, step.args["stat"], dc, ctx.label, tags=ctx.tags | step.tags, source=ctx.caster)
    game.run_steps(step.blocks.get("on_success" if ok else "on_fail", []), ctx)


verbs.add("save", Verb("save", _run_save, _parse_save, keys=frozenset({"to", "dc", "tags"}),
                       blocks=("on_fail", "on_success"), text="save = STAT"))


def _parse_attack(loader, item, val, sc, w, step):
    if val is not True:
        raise RulesError(f"{w}: write attack = true")
    step.args["ranged"] = bool(item.get("ranged", False))


def _run_attack(game, step, ctx, env):
    game.spell_attack(step, ctx)


verbs.add("attack", Verb("attack", _run_attack, _parse_attack, keys=frozenset({"ranged", "tags"}),
                         blocks=("on_hit", "on_miss"), scopes=frozenset({"spell"}), text="attack = true"))


# ---- resources, counters and events: usable anywhere

def _parse_spend(loader, item, val, sc, w, step):
    resources = loader._c("resources")
    if val not in resources:
        raise RulesError(f"{w}: spend = one of {', '.join(resources)}, got {val!r}")
    step.args["resource"] = val


def _run_spend(game, step, ctx, env):
    game.spend(_who(step, "to", ctx.caster, env), step.args["resource"])


verbs.add("spend", Verb("spend", _run_spend, _parse_spend, keys=frozenset({"to"}),
                        text="spend = resource: use up an action/bonus/reaction (and announce it)"))


def _parse_count(loader, item, val, sc, w, step):
    if not isinstance(val, str) or not NAME_RE.match(val):
        raise RulesError(f"{w}: count = \"counter_name\" (lowercase letters, digits, underscores)")
    step.args["counter"] = val
    step.args["add"] = loader.expr(item.get("add", 1), sc, w + " > add")


def _run_count(game, step, ctx, env):
    game.add_counter(step.args["counter"], _who(step, "to", ctx.caster, env), step.args["add"](env))


verbs.add("count", Verb("count", _run_count, _parse_count, keys=frozenset({"to", "add"}),
                        text="count = name, add = n: a per-creature counter (reset each turn if listed in config.turn_counters)"))


def _parse_emit(loader, item, val, sc, w, step):
    ev = loader.event_def(val, w)
    given = item.get("with") or {}
    if not isinstance(given, dict):
        raise RulesError(f"{w} > with: expected a table like {{ field = expression }}")
    for k in given:
        if k not in ev.fields:
            raise RulesError(f"{w} > with: event '{val}' has no field '{k}'{_suggest(k, ev.fields)}; "
                             f"fields: {', '.join(ev.fields)}")
    lacking = [f for f in ev.fields if f not in given and f not in ev.defaults]
    if lacking:
        raise RulesError(f"{w}: event '{val}' needs field(s) {', '.join(lacking)} (add with = {{ ... }})")
    step.args["event"] = val
    step.args["fields"] = {k: loader.expr(v, sc, f"{w} > with.{k}") for k, v in given.items()}


def _run_emit(game, step, ctx, env):
    game.emit_named(step.args["event"], {k: e(env) for k, e in step.args["fields"].items()},
                    tags=ctx.tags | step.tags)


verbs.add("emit", Verb("emit", _run_emit, _parse_emit, keys=frozenset({"with", "tags"}),
                       text="emit = EventName, with = { field = expr }: announce that something happened"))


# ---- command-only verbs: the actions a command is made of

def _parse_activate(loader, item, val, sc, w, step):
    if val not in ABILITY_KINDS:
        raise RulesError(f"{w}: activate = one of {', '.join(ABILITY_KINDS)}, got {val!r}")
    if "name" not in item:
        raise RulesError(f"{w}: needs name = <expression for the spell, feat or item name>")
    step.args["kind"] = val
    for key in ("name", "targets", "cell"):
        if key in item:
            step.args[key] = loader.expr(item[key], sc, f"{w} > {key}")


def _run_activate(game, step, ctx, env):
    a = step.args
    game.activate(ctx.caster, a["kind"], a["name"](env),
                  list(a["targets"](env)) if "targets" in a else [],
                  a["cell"](env) if "cell" in a else None)


verbs.add("activate", Verb("activate", _run_activate, _parse_activate, keys=frozenset({"name", "targets", "cell"}),
                           scopes=frozenset({"command"}),
                           text="activate = spell|feat|item, name = expr, targets = expr, cell = expr"))


def _single_expr(arg):
    def parse(loader, item, val, sc, w, step):
        step.args[arg] = loader.expr(val, sc, f"{w}")
    return parse


verbs.add("weapon_attack", Verb("weapon_attack",
                                lambda game, step, ctx, env: game.weapon_attack(ctx.caster, int(step.args["target"](env))),
                                _single_expr("target"), scopes=frozenset({"command"}),
                                text="weapon_attack = target: attack with the current weapon"))
verbs.add("move", Verb("move", lambda game, step, ctx, env: game.move(ctx.caster, list(step.args["path"](env)), ctx.cmd),
                       _single_expr("path"), scopes=frozenset({"command"}),
                       text="move = path: declare, re-check, then walk the path"))
verbs.add("equip", Verb("equip", lambda game, step, ctx, env: game.equip(ctx.caster, step.args["item"](env)),
                        _single_expr("item"), scopes=frozenset({"command"}), text="equip = item"))
verbs.add("unequip", Verb("unequip", lambda game, step, ctx, env: game.unequip(ctx.caster, step.args["item"](env)),
                          _single_expr("item"), scopes=frozenset({"command"}), text="unequip = item"))
verbs.add("begin_battle", Verb("begin_battle",
                               lambda game, step, ctx, env: game.begin_battle(list(step.args["participants"](env))),
                               _single_expr("participants"), scopes=frozenset({"command"}),
                               text="begin_battle = participants"))
verbs.add("advance_turn", Verb("advance_turn", lambda game, step, ctx, env: game.advance(), None,
                               scopes=frozenset({"command"}), text="advance_turn = true: pass play to the next creature"))
