"""
IR 11 profile and path driven features -> 0.5.5 definitions: extrude, revolve, sweeps, loft, rib.

cadmpeg 0.5.5 gave these flat: a ``profile`` naming sketch loops by their index
in the sketch's ``profiles``, an ``extent`` of terminations holding plain
millimetres, an ``op`` word. cadmpeg 0.7 nests them as operands: picks of
sketch regions by their curves, spans of limits bound to parameters, an
output with a boolean. The converters here fold the second back into the
first, reading lengths and angles from the feature's own parameters by their
Fusion role as 0.5.5 did (millimetres and radians in both versions).
"""

from __future__ import annotations

import logging
import re
from urllib.parse import unquote

from .context import Context

logger = logging.getLogger(__name__)

#: Fusion's role word of a group naming the body an extrude runs up to.
TARGET_SHAPE_ROLE = 0x5_0000_0000
#: IR 11 boolean word -> 0.5.5 ``op``.
BOOLEANS = {"new_body": "new_body", "join": "join", "cut": "cut", "intersect": "intersect"}
#: IR 11 limits with no value -> 0.5.5 termination kind.
BARE_LIMITS = {"through_all": "through_all", "next": "to_first", "last": "to_last"}
#: Where this module keeps its indexes on a Context.
CACHE_ATTRIBUTE = "_feat_profiles_lookups"


# Values
def as_dict(value) -> dict:
    """The value when it is a mapping, else an empty one: IR 11 shapes vary, the rewrite must not raise."""
    return value if isinstance(value, dict) else {}


def as_list(value) -> list:
    """The value when it is a list, else an empty one."""
    return value if isinstance(value, list) else []


def dimension_value(dimension, ctx: Context) -> float | None:
    """
    Evaluate an IR 11 dimension.

    Args:
    - dimension: ``{"kind": "literal" | "parameter" | "negated", "value": ...}``.
    - ctx: The dump, for the parameters a dimension binds.

    Returns:
    - The number, in IR 11's units (mm, rad, plain fractions); None when it does not evaluate.
    """
    if not isinstance(dimension, dict):
        return None
    kind, value = dimension.get("kind"), dimension.get("value")
    if kind == "literal":
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    if kind in ("parameter", "negated") and isinstance(value, str):
        number = ctx.parameter_value(value)
        if not isinstance(number, (int, float)):
            return None
        return -float(number) if kind == "negated" else float(number)
    return None


def stored_value(dimension, ctx: Context, sign: float = 1.0) -> float | None:
    """
    Read the number Fusion stores behind a dimension, as 0.5.5 gave it.

    cadmpeg 0.7 turns a stored number to the side it measures along, as a
    negated parameter or a literal times ``sign``; 0.5.5 gave the parameter's
    own value.

    Args:
    - dimension: The IR 11 dimension.
    - ctx: The dump.
    - sign: The sign cadmpeg 0.7 multiplied a literal by.

    Returns:
    - The stored number; None when it does not evaluate.
    """
    if isinstance(dimension, dict) and dimension.get("kind") in ("parameter", "negated"):
        return number(ctx.parameter_value(dimension["value"])) if isinstance(dimension.get("value"), str) else None
    value = dimension_value(dimension, ctx)
    return None if value is None else value * sign


def parameter_role(dimension, ctx: Context) -> str | None:
    """
    Name the Fusion role (``AlongDistance``, ``TaperAngle``...) of the parameter a dimension binds.

    Args:
    - dimension: The IR 11 dimension.
    - ctx: The dump.

    Returns:
    - The role, or None for a literal or a parameter without one.
    """
    if not isinstance(dimension, dict) or dimension.get("kind") not in ("parameter", "negated") or not isinstance(dimension.get("value"), str):
        return None
    record = as_dict(ctx.parameters.get(dimension.get("value")))
    role = as_dict(as_dict(as_dict(record.get("source_settings")).get("f3d:role")).get("value")).get("value")
    return role if isinstance(role, str) else None


def operation_of(feature: dict) -> dict:
    """The value of an IR 11 feature's operation: the operands of its definition."""
    return as_dict(as_dict(as_dict(feature.get("definition")).get("operation")).get("value"))


def number(value) -> float | None:
    """A float, or None for anything that is not a number."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


# Indexes kept per dump
class Lookups:
    """
    The indexes the converters share over one dump, built once.

    Attributes:
    - roles: Feature id -> Fusion role -> its parameter's id.
    - groups: (stream, scope record index) -> the operand and extrude selection groups of that scope.
    - scopes: (stream, record index) -> the native parameter scope.
    - curves: (stream, owning sketch's suffix, primary id) -> the sketch curve identities.
    - profiles: Sketch id -> its loops as the adapted 0.5.5 sketch lists them, as sets of entity keys.
    """

    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.roles: dict[str, dict[str, str]] = {}
        for parameter in ctx.parameters.values():
            owner = as_dict(parameter.get("owner"))
            role = as_dict(as_dict(as_dict(parameter.get("source_settings")).get("f3d:role")).get("value")).get("value")
            if owner.get("kind") == "feature" and isinstance(owner.get("value"), str) and isinstance(role, str):
                self.roles.setdefault(owner.get("value"), {}).setdefault(role, parameter["id"])
        self.groups: dict[tuple, list[dict]] = {}
        for key in ("design_construction_operand_groups", "design_extrude_selection_groups"):
            for group in as_list(ctx.native.get(key)):
                if isinstance(group, dict) and isinstance(group.get("id"), str):
                    scope = (stream_of(group["id"]), group.get("scope_record_index"))
                    self.groups.setdefault(scope, []).append(group)
        for groups in self.groups.values():
            groups.sort(key=lambda group: (group.get("scope_reference_ordinal") or 0, group.get("record_index") or 0))
        self.scopes: dict[tuple, dict] = {}
        for scope in as_list(ctx.native.get("design_parameter_scopes")):
            if isinstance(scope, dict) and isinstance(scope.get("id"), str):
                self.scopes[(stream_of(scope["id"]), scope.get("record_index"))] = scope
        self.curves: dict[tuple, list[dict]] = {}
        for curve in as_list(ctx.native.get("sketch_curve_identities")):
            if isinstance(curve, dict) and isinstance(curve.get("id"), str):
                key = (stream_of_curve(curve["id"]), curve.get("owner_reference"), curve.get("primary_id"))
                self.curves.setdefault(key, []).append(curve)
        self._profiles: dict[str, list[set]] | None = None

    @property
    def profiles(self) -> dict[str, list[set]]:
        """The adapted sketches' loops, read on first use: only sketch profiles need them."""
        if self._profiles is None:
            self._profiles = adapted_profiles(self.ctx)
        return self._profiles

    def parameter(self, feature: dict, role: str) -> float | None:
        """
        Read the value of the feature's parameter in a role, as 0.5.5 did.

        Args:
        - feature: The IR 11 feature record.
        - role: The Fusion role, such as ``AlongDistance``.

        Returns:
        - Its value (mm or rad), or None when the feature has no such parameter.
        """
        parameter_id = self.roles.get(feature.get("id"), {}).get(role)
        return number(self.ctx.parameter_value(parameter_id)) if parameter_id else None

    def scope_groups(self, feature: dict) -> list[dict]:
        """
        List the native groups of a feature's parameter scope.

        Args:
        - feature: The IR 11 feature record.

        Returns:
        - Its construction operand groups and extrude selection groups, in scope order.
        """
        key = scope_key(feature)
        return self.groups.get(key, []) if key else []

    def scope_of(self, feature: dict) -> dict | None:
        """The native parameter scope of a feature, which holds what IR 11 leaves unresolved."""
        key = scope_key(feature)
        return self.scopes.get(key) if key else None

    def group_of(self, feature: dict, members: list[int]) -> dict | None:
        """
        Find the construction operand group of a feature's scope that holds some picked records.

        IR 11 names a pick of an unresolved selection by the record indices of
        the group's members; 0.5.5 named the group itself.

        Args:
        - feature: The IR 11 feature record.
        - members: The picked record indices.

        Returns:
        - The first group holding every one of them, else the first holding any; None when none does.
        """
        wanted = set(members)
        if not wanted:
            return None
        groups = [group for group in self.scope_groups(feature) if ":design-construction-operand-group#" in group["id"]]
        held = [group for group in groups if wanted <= set(member_values(group))]
        some = [group for group in groups if wanted & set(member_values(group))]
        return (held or some or [None])[0]


def lookups(ctx: Context) -> Lookups:
    """The indexes of one dump, built on first use and kept on the Context."""
    found = getattr(ctx, CACHE_ATTRIBUTE, None)
    if found is None:
        found = Lookups(ctx)
        setattr(ctx, CACHE_ATTRIBUTE, found)
    return found


def scope_key(feature: dict) -> tuple[str, int] | None:
    """
    Name a feature's native parameter scope by its stream and record index.

    An IR 11 feature's id ends with the record index of its scope, which the
    scope's groups name as theirs, and its ``native_ref`` is the scope's id.

    Args:
    - feature: The IR 11 feature record.

    Returns:
    - (stream, record index), or None when the feature's ids do not give them.
    """
    native_ref = feature.get("native_ref")
    suffix = str(feature.get("id", "")).rsplit(":", 1)[-1]
    if not isinstance(native_ref, str) or not suffix.isdigit():
        return None
    return stream_of(native_ref), int(suffix)


def stream_of(native_id: str) -> str:
    """The Fusion stream a native record id lies in: everything before ``:design-...#n``."""
    return native_id.rsplit(":design-", 1)[0]


def stream_of_curve(native_id: str) -> str:
    """The Fusion stream a sketch curve identity lies in."""
    return native_id.rsplit(":sketch-curve-identity#", 1)[0]


def member_values(group: dict) -> list[int]:
    """The record indices a native group holds."""
    out = []
    for member in as_list(group.get("members")):
        value = member.get("value") if isinstance(member, dict) else member
        if isinstance(value, int):
            out.append(value)
    return out


def entity_key(entity_id: str) -> str:
    """
    Spell a sketch entity id one way whatever its encoding.

    cadmpeg percent-encodes ids to different depths and prefixes nested ids
    with their length (``#83:``); the adapted sketch and the features name
    the same entities, but this keeps a difference in spelling from losing a match.
    """
    text = unquote(unquote(unquote(entity_id)))
    return re.sub(r"#\d+:", "#", text)


def adapted_profiles(ctx: Context) -> dict[str, list[set]]:
    """
    List each sketch's loops as the adapted 0.5.5 sketch records give them.

    0.5.5 names a profile by its index in the sketch record's ``profiles``,
    which the converter reads as the sketch's chains; ``sketches.records``
    builds those, so their order is the one to index.

    Args:
    - ctx: The dump.

    Returns:
    - Sketch id -> its loops, each the set of its entities' keys.
    """
    from . import sketches

    try:
        records = as_list(as_dict(sketches.records(ctx.cadir)).get("sketches"))
    except Exception:  # another module's failure must not lose the feature
        logger.exception("Could not read the adapted sketches' profiles")
        return {}
    out: dict[str, list[set]] = {}
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            continue
        loops = []
        for loop in as_list(record.get("profiles")):
            loops.append({entity_key(use["entity"]) for use in as_list(loop) if isinstance(use, dict) and isinstance(use.get("entity"), str)})
        out[record["id"]] = loops
    return out


# Selections
def picks_of(selection) -> list[dict]:
    """
    List what an IR 11 selection picks.

    Args:
    - selection: ``{"at": ..., "picks": {"kind": "named" | "rule" | "unread", ...}}``.

    Returns:
    - The picked members: a rule's resolved members, else its seeds; empty when unread.
    """
    picks = as_dict(as_dict(selection).get("picks"))
    value = picks.get("value")
    if picks.get("kind") == "named" and isinstance(value, list):
        return [pick for pick in value if isinstance(pick, dict)]
    if picks.get("kind") == "rule" and isinstance(value, dict):
        resolved = value.get("resolved")
        if isinstance(resolved, list) and resolved:
            return [pick for pick in resolved if isinstance(pick, dict)]
        return rule_seeds(value)
    return []


def rule_seeds(rule: dict) -> list[dict]:
    """The seed picks of a rule selection's terms."""
    return [seed for term in as_list(rule.get("terms")) if isinstance(term, dict) for seed in as_list(term.get("seeds")) if isinstance(seed, dict)]


def selection_members(selection) -> list[int]:
    """
    List the record indices every pick of a selection names, a rule's seeds included.

    A rule's resolved members name the faces it reached, its seeds the
    native records it was stored as; 0.5.5 named the group of the latter.
    """
    picks = list(picks_of(selection))
    value = as_dict(as_dict(selection).get("picks")).get("value")
    if isinstance(value, dict):
        picks += rule_seeds(value)
    return list(dict.fromkeys(member for pick in picks for member in native_members(pick)))


def native_members(pick: dict) -> list[int]:
    """The record indices a pick of an unresolved native selection names."""
    native = as_dict(as_dict(pick.get("native")).get("value"))
    values = native.get("value") if native.get("kind") == "integers" else None
    return [value for value in as_list(values) if isinstance(value, int) and not isinstance(value, bool)]


def picked_sketch(pick: dict) -> str | None:
    """The sketch a pick lies in, or None for a pick outside sketches."""
    target = as_dict(pick.get("target"))
    value = target.get("value")
    kind = target.get("kind")
    if kind == "sketch" and isinstance(value, str):
        return value
    if kind in ("sketch_region", "sketch_loop_region", "sketch_frame") and isinstance(value, dict):
        return value.get("sketch") if isinstance(value.get("sketch"), str) else None
    if kind == "sketch_entity" and isinstance(value, str):
        return sketch_of_entity(value)
    if kind == "native" and isinstance(value, dict):
        within = as_dict(value.get("within"))
        if within.get("kind") == "sketch" and isinstance(within.get("value"), str):
            return within["value"]
    return None


def sketch_of_entity(entity_id: str) -> str | None:
    """
    Find the sketch an IR 11 sketch entity id lies in.

    An entity id nests its sketch's id, percent-encoded, before ``c<curve>:<n>``.
    """
    text = unquote(entity_id)
    found = re.search(r"(f3d:model:sketch#.*@\d+)c\d+:\d+$", text)
    return found.group(1) if found else None


# Sketch loops
#: A boundary: its curves' entity keys, each with whether the boundary runs along the whole curve.
Boundary = list[tuple[str, bool]]


def sketch_loops(ctx: Context, sketch_id: str) -> list[set]:
    """The adapted loops of a sketch; empty when it has none."""
    return lookups(ctx).profiles.get(sketch_id, [])


def boundary_of(uses) -> Boundary | None:
    """
    Read an IR 11 region boundary.

    Args:
    - uses: Its curve uses, ``{"entity", "reversed"?, "fragment"?}``.

    Returns:
    - The boundary; None when it is not a list of uses.
    """
    if not isinstance(uses, list):
        return None
    out: Boundary = []
    for use in uses:
        if not isinstance(use, dict) or not isinstance(use.get("entity"), str):
            return None
        fragment = use.get("fragment")
        count = as_dict(fragment).get("count")
        whole = not (isinstance(count, (int, float)) and count > 1)
        out.append((entity_key(use["entity"]), whole))
    return out


def exact_loop(boundary: Boundary, loops: list[set]) -> int | None:
    """The adapted loop made of exactly a boundary's curves, each run whole; None when there is none."""
    if not boundary or not all(whole for _, whole in boundary):
        return None
    keys = {key for key, _ in boundary}
    return next((index for index, loop in enumerate(loops) if loop == keys), None)


def dominant_loop(boundary: Boundary, loops: list[set]) -> int | None:
    """
    Find the adapted loop most of a boundary's curves lie in.

    A region bounded by parts of curves (where other curves cross them) is
    no loop of 0.5.5's; like 0.5.5, it is named by the loop its curves come
    from, which the converter then tests against the finished solid.

    Args:
    - boundary: The boundary.
    - loops: The sketch's adapted loops.

    Returns:
    - The loop holding at least half of the curves and more than any other; None when no loop does.
    """
    keys = [key for key, _ in boundary]
    counts = [sum(key in loop for key in keys) for loop in loops]
    if not counts or not keys:
        return None
    best = max(counts)
    if best * 2 < len(keys) or counts.count(best) > 1:
        return None
    return counts.index(best)


def loops_ref(sketch_id: str, regions: list[tuple[Boundary, list[Boundary]]], ctx: Context) -> dict | None:
    """
    Name picked regions by the adapted sketch's loop indices.

    Args:
    - sketch_id: The sketch.
    - regions: Each region's outer boundary and hole boundaries.
    - ctx: The dump.

    Returns:
    - ``sketch_regions`` when each boundary is an adapted loop, or the loop it
      mostly lies in (see `dominant_loop`); else ``sketch_profiles`` of the
      loops the outer boundaries mostly lie in; None when neither names them all.
    """
    loops = sketch_loops(ctx, sketch_id)
    if not loops or not regions:
        return None

    def index(boundary: Boundary) -> int | None:
        found = exact_loop(boundary, loops)
        return found if found is not None else dominant_loop(boundary, loops)

    named = []
    for outer, holes in regions:
        indices = [index(boundary) for boundary in [outer, *holes]]
        if indices[0] is None:
            return None
        named.append((indices[0], indices[1:]))
    if all(None not in holes and outer not in holes for outer, holes in named):
        return regions_ref(sketch_id, [{"outer": outer, "holes": list(dict.fromkeys(holes))} for outer, holes in named])
    # A hole that is no loop cannot be left out; the converter then reads the outer
    # loops as 0.5.5 did, without whatever other loops lie inside them.
    return {"kind": "sketch_profiles", "value": {"sketch": sketch_id, "profiles": list(dict.fromkeys(outer for outer, _ in named))}}


def regions_ref(sketch_id: str, regions: list[dict]) -> dict:
    """
    Name regions given by loop indices as 0.5.5's ``sketch_regions``.

    0.5.5 named most regions as ``sketch_profiles``, loops the converter
    reads as inside the loop and outside every other loop, which leaves
    nothing of a loop drawn inside another; an outer loop with its holes is
    the region exactly.

    Args:
    - sketch_id: The sketch.
    - regions: Each ``{"outer", "holes"}``.

    Returns:
    - The 0.5.5 profile.
    """
    out: list[dict] = []
    for region in regions:
        named = {"outer": region["outer"], "holes": region["holes"]} if region["holes"] else {"outer": region["outer"]}
        if named not in out:
            out.append(named)
    return {"kind": "sketch_regions", "value": {"sketch": sketch_id, "regions": out}}


def picked_regions(picks: list[dict], ctx: Context) -> list[tuple[Boundary, list[Boundary]]] | None:
    """
    Read the boundaries of picked sketch regions.

    Args:
    - picks: Picks of ``sketch_region`` or ``sketch_loop_region`` (by the IR 11 sketch's loop indices).
    - ctx: The dump.

    Returns:
    - Each region's outer boundary and holes; None when one cannot be read.
    """
    out = []
    for pick in picks:
        target = as_dict(pick.get("target"))
        value = as_dict(target.get("value"))
        if target.get("kind") == "sketch_region":
            region = as_dict(value.get("region"))
            outer, holes = region.get("outer"), as_list(region.get("holes"))
        else:
            outer = ir11_loop(ctx, value.get("sketch"), value.get("outer"))
            holes = [ir11_loop(ctx, value.get("sketch"), hole) for hole in as_list(value.get("holes"))]
        boundaries = [boundary_of(uses) for uses in [outer, *holes]]
        if any(boundary is None for boundary in boundaries):
            return None
        out.append((boundaries[0], boundaries[1:]))
    return out


def ir11_loop(ctx: Context, sketch_id, index) -> list | None:
    """The uses of loop ``index`` of an IR 11 sketch record, for a pick by loop index."""
    loops = as_list(as_dict(ctx.sketches.get(sketch_id) if isinstance(sketch_id, str) else None).get("loops"))
    if not isinstance(index, int) or not 0 <= index < len(loops):
        return None
    # A loop is ``{"kind": "boundary", "value": [uses]}``, or ``unread``.
    loop = as_dict(loops[index])
    return loop.get("value") if loop.get("kind") == "boundary" and isinstance(loop.get("value"), list) else None


def stored_regions(sketch_id: str, feature: dict, ctx: Context) -> list[tuple[Boundary, list[Boundary]]] | None:
    """
    Read the regions an extrude's native profile operand stores, which 0.5.5 resolved its profile by.

    The operand lists the boundary loops of the picked regions by their
    sketch curves' persistent ids, each loop with the region it bounds and
    whether it is a hole of it.

    Args:
    - sketch_id: The sketch the extrude picks in.
    - feature: The extrude.
    - ctx: The dump.

    Returns:
    - Each region's outer boundary and holes; None when the operand is not
      stored or names a union of faces of the sketch's arrangement.
    """
    found = lookups(ctx)
    scope = as_dict(found.scope_of(feature))
    operand = as_dict(scope.get("extrude_profile"))
    selection = as_dict(operand.get("region_selection"))
    owner, stored = operand.get("entity_suffix"), selection.get("regions")
    if not isinstance(owner, int) or not isinstance(stored, list) or not stored or selection.get("atomic_regions"):
        return None
    stream = stream_of(scope["id"])
    regions: dict[int, list] = {}
    for loop in stored:
        if not isinstance(loop, dict):
            return None
        boundary = stored_boundary(loop, sketch_id, owner, stream, found)
        if boundary is None:
            return None
        ordinal = loop.get("region_ordinal")
        region = regions.setdefault(ordinal if isinstance(ordinal, int) else 0, [None, []])
        if loop.get("hole"):
            region[1].append(boundary)
        elif region[0] is None:
            region[0] = boundary
        else:
            return None
    if any(outer is None for outer, _ in regions.values()):
        return None
    return [(regions[ordinal][0], regions[ordinal][1]) for ordinal in sorted(regions)] or None


def stored_boundary(loop: dict, sketch_id: str, owner: int, stream: str, found: Lookups) -> Boundary | None:
    """
    Read a stored boundary loop as the sketch's entity keys.

    Args:
    - loop: The native loop, its ``members`` naming curves by persistent id.
    - sketch_id: The sketch.
    - owner: The sketch's entity suffix, which its curve identities name as their owner.
    - stream: The Fusion stream of the feature.
    - found: The dump's indexes.

    Returns:
    - The boundary, a curve not found exactly once marked as not run whole; None when it has no curve.
    """
    out: Boundary = []
    for member in as_list(loop.get("members")):
        member = member if isinstance(member, dict) else {}
        curves = found.curves.get((stream, owner, member.get("curve_primary_id")), [])
        secondary = member.get("curve_secondary_id")
        if secondary is not None:
            curves = [curve for curve in curves if curve.get("secondary_id") == secondary]
        if len(curves) != 1:
            # A curve the sketch no longer has (or names twice) is in no loop: the
            # boundary is then no loop, though most of it may lie on one.
            out.append((f"unknown curve {member.get('curve_primary_id')}", False))
            continue
        curve = curves[0]
        # cadmpeg names a sketch curve by its sketch and its primary and secondary persistent ids.
        out.append((entity_key(f"f3d:model:sketch-entity#0:{sketch_id}c{curve.get('primary_id')}:{curve.get('secondary_id')}"), True))
    return out or None


def entity_profiles(sketch_id: str, entities: list[str], ctx: Context) -> dict:
    """
    Name picked sketch curves as 0.5.5 did: the loops holding them, else the curves themselves.

    Args:
    - sketch_id: The sketch.
    - entities: The picked entity ids.
    - ctx: The dump.

    Returns:
    - A ``sketch_profiles`` profile when every curve is in exactly one loop, else ``sketch_entities``.
    """
    loops = sketch_loops(ctx, sketch_id)
    chosen: list[int] = []
    for entity in entities:
        matches = [index for index, loop in enumerate(loops) if entity_key(entity) in loop]
        if len(matches) != 1:
            return {"kind": "sketch_entities", "value": {"sketch": sketch_id, "entities": list(entities)}}
        if matches[0] not in chosen:
            chosen.append(matches[0])
    return {"kind": "sketch_profiles", "value": {"sketch": sketch_id, "profiles": chosen}}


def unresolved_in_sketch(sketch_id: str, picks: list[dict], feature: dict, ctx: Context) -> dict:
    """
    Name a selection within a sketch that IR 11 leaves unresolved.

    Args:
    - sketch_id: The sketch.
    - picks: The picks.
    - feature: The feature, whose scope holds the native records.
    - ctx: The dump.

    Returns:
    - The regions the feature's native profile operand stores; else the
      sketch's only loop when it has one (as 0.5.5 took it); else a
      ``sketch_selection`` naming the native selection groups.
    """
    stored = stored_regions(sketch_id, feature, ctx)
    resolved = loops_ref(sketch_id, stored, ctx) if stored else None
    if resolved is not None:
        return resolved
    if len(sketch_loops(ctx, sketch_id)) == 1:
        return {"kind": "sketch_profiles", "value": {"sketch": sketch_id, "profiles": [0]}}
    found = lookups(ctx)
    # 0.5.5 named a feature's extrude selection groups; a feature without them, the group of the picks.
    selections = [group["id"] for group in found.scope_groups(feature) if ":design-extrude-selection-group#" in group["id"]]
    if not selections:
        for pick in picks:
            group = found.group_of(feature, native_members(pick))
            if group is not None and group["id"] not in selections:
                selections.append(group["id"])
    return {"kind": "sketch_selection", "value": {"sketch": sketch_id, "selections": selections}}


def profile_ref(selection, feature: dict, ctx: Context) -> dict | None:
    """
    Rewrite an IR 11 profile selection as a 0.5.5 ``profile``.

    Args:
    - selection: The IR 11 selection (``profile`` of an extrude or a revolve).
    - feature: The feature it belongs to.
    - ctx: The dump.

    Returns:
    - ``{"kind": ..., "value": ...}`` as 0.5.5 spells a ProfileRef; None when nothing is picked.
    """
    picks = picks_of(selection)
    if not picks:
        return None
    sketches = [sketch for sketch in (picked_sketch(pick) for pick in picks) if sketch]
    if not sketches:
        return face_profile(picks, selection_members(selection), feature, ctx)
    # A profile lies in one sketch; picks in another are left to the solid to show.
    sketch_id = sketches[0]
    mine = [pick for pick in picks if picked_sketch(pick) == sketch_id]
    kinds = {as_dict(pick.get("target")).get("kind") for pick in mine}
    if kinds == {"sketch"}:
        return {"kind": "sketch", "value": sketch_id}
    if kinds <= {"sketch_region", "sketch_loop_region"}:
        regions = picked_regions(mine, ctx)
        resolved = loops_ref(sketch_id, regions, ctx) if regions else None
        if resolved is not None:
            return resolved
    if kinds == {"sketch_entity"}:
        return entity_profiles(sketch_id, [pick["target"]["value"] for pick in mine], ctx)
    return unresolved_in_sketch(sketch_id, mine, feature, ctx)


def face_profile(picks: list[dict], members: list[int], feature: dict, ctx: Context) -> dict:
    """
    Name a profile picked outside sketches: faces of the body, or an unresolved native selection.

    Args:
    - picks: The picks.
    - members: The record indices the selection names.
    - feature: The feature.
    - ctx: The dump.

    Returns:
    - ``historical_faces`` when the picks resolve to faces, else ``native`` naming their group.
    """
    found = lookups(ctx)
    groups: list[str] = []
    for pick in picks:
        group = found.group_of(feature, native_members(pick))
        if group is not None and group["id"] not in groups:
            groups.append(group["id"])
    if not groups:
        group = found.group_of(feature, members)
        groups = [group["id"]] if group is not None else []
    faces = [
        resolved["value"]
        for pick in picks
        for resolved in as_list(pick.get("resolved"))
        if isinstance(resolved, dict) and resolved.get("kind") == "face" and isinstance(resolved.get("value"), str)
    ]
    if faces:
        # 0.5.5 also named the history state the faces are in, which IR 11 does not give.
        return {"kind": "historical_faces", "value": {"faces": faces, "native": groups}}
    return {"kind": "native", "value": groups[0] if groups else str(feature.get("native_ref", ""))}


def section_sketch(selection) -> str | None:
    """The sketch a sweep's section lies in, or None when it lies in none."""
    for pick in picks_of(selection):
        sketch = picked_sketch(pick)
        if sketch:
            return sketch
    return None


def native_group(selection, feature: dict, ctx: Context) -> str | None:
    """
    Name the native group an IR 11 selection was read from.

    Args:
    - selection: The IR 11 selection.
    - feature: The feature, whose scope holds the group.
    - ctx: The dump.

    Returns:
    - The group's id, or None when its picks name no group of the scope.
    """
    group = lookups(ctx).group_of(feature, selection_members(selection))
    return group["id"] if group is not None else None


def face_selection(selection, feature: dict, ctx: Context) -> dict | None:
    """A 0.5.5 FaceSelection for an IR 11 selection of faces: the native group it was read from."""
    group = native_group(selection, feature, ctx)
    return {"kind": "native", "value": group} if group else None


def construction_selection(construction) -> dict | None:
    """The selection an IR 11 construction (a plane, axis or point) was built from."""
    for item in as_list(as_dict(construction).get("inputs")):
        reference = as_dict(as_dict(item).get("reference"))
        if reference.get("kind") == "picks" and isinstance(reference.get("value"), dict):
            return reference["value"]
    return None


# Booleans and bodies
def boolean(output) -> str | None:
    """The 0.5.5 ``op`` of an IR 11 output, or None when it states none."""
    flag = as_dict(as_dict(output).get("boolean"))
    if flag.get("kind") == "new_body":
        return "new_body"
    if flag.get("kind") == "apply":
        return BOOLEANS.get(as_dict(flag.get("op")).get("kind"))
    return None


def is_solid(output) -> bool | None:
    """Whether an IR 11 output is a solid (a thin wall is one), None when it does not say."""
    body = as_dict(as_dict(output).get("body"))
    kind = body.get("kind")
    if kind in ("solid", "thin"):
        return True
    if kind == "sheet":
        return False
    return None


# Extrude
def extrude(feature: dict, ctx: Context) -> dict:
    """
    Rewrite an IR 11 extrude as 0.5.5's.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump.

    Returns:
    - ``{"definition": "extrude", "profile", "direction"?, "start", "extent"?, "op"?, "solid"?}``.
    """
    operation = operation_of(feature)
    out: dict = {"definition": "extrude"}
    profile = profile_ref(operation.get("profile"), feature, ctx)
    if profile is not None:
        out["profile"] = profile
    reversed_ = extrude_reversed(operation.get("direction"), ctx)
    direction = extrude_direction(operation.get("direction"), reversed_)
    if direction is not None:
        out["direction"] = direction
    sign = -1.0 if reversed_ else 1.0
    out["start"] = extrude_start(operation.get("origin"), feature, ctx, sign)
    directed = reversed_ is not None or as_dict(operation.get("direction")).get("kind") == "along"
    extent = extrude_extent(operation, feature, ctx, directed)
    if extent is not None:
        tapers = extrude_tapers(operation, feature, ctx)
        for side, taper in zip(sides_of(extent), tapers, strict=True):
            if side is not None and taper:
                side["draft"] = taper
        out["extent"] = extent
    op = boolean(operation.get("output"))
    if op is not None:
        out["op"] = op
    solid = is_solid(operation.get("output"))
    if solid is not None:
        out["solid"] = solid
    return out


def extrude_reversed(direction, ctx: Context) -> bool | None:
    """Whether an IR 11 extrude runs against its profile's normal; None when it does not say."""
    if not isinstance(direction, dict) or direction.get("kind") != "profile_normal":
        return None
    flag = direction.get("reversed")
    if not isinstance(flag, dict):
        return False
    if flag.get("kind") == "literal" and isinstance(flag.get("value"), bool):
        return flag["value"]
    value = dimension_value(flag, ctx) if flag.get("kind") == "literal" else None
    return None if value is None else bool(value)


def extrude_direction(direction, reversed_: bool | None) -> dict | None:
    """
    The 0.5.5 ``direction`` of an extrude, which 0.5.5 leaves out along the profile normal.

    Args:
    - direction: IR 11's ``direction``.
    - reversed_: From `extrude_reversed`.

    Returns:
    - ``reversed_profile_normal``, an ``explicit`` vector, or None for the profile normal or an unread direction.
    """
    if reversed_:
        return {"kind": "reversed_profile_normal"}
    if isinstance(direction, dict) and direction.get("kind") == "along":
        resolved = as_dict(as_dict(direction.get("direction")).get("resolved"))
        vector = resolved.get("direction") if isinstance(resolved.get("direction"), dict) else resolved
        if isinstance(vector, dict) and all(isinstance(vector.get(axis), (int, float)) for axis in "xyz"):
            return {"kind": "explicit", "value": {axis: float(vector[axis]) for axis in "xyz"}}
        return {"kind": "unresolved"}
    return None


def extrude_start(origin, feature: dict, ctx: Context, sign: float) -> dict:
    """
    The 0.5.5 ``start`` of an extrude.

    Args:
    - origin: IR 11's ``origin``.
    - feature: The feature.
    - ctx: The dump.
    - sign: -1 where the extrude runs against its profile's normal; cadmpeg 0.7
      gives the profile offset along the direction of travel, 0.5.5 along the normal.

    Returns:
    - ``profile_plane``, ``offset_profile_plane`` or ``from_face``, as 0.5.5 spells them;
      ``unresolved`` when IR 11 does not state it.
    """
    found = lookups(ctx)
    stored = found.parameter(feature, "ProfileOffset")
    if not isinstance(origin, dict):
        # cadmpeg 0.7 leaves the origin out only where an offset start's distance does not
        # agree with its record; 0.5.5 read the parameter alone. Without one, reading the
        # start as the profile plane would extrude from the wrong place.
        return {"kind": "offset_profile_plane", "offset": stored} if stored is not None else {"kind": "unresolved"}
    kind = origin.get("kind")
    if kind == "offset":
        offset = stored if stored is not None else stored_value(origin.get("value"), ctx, sign)
        return {"kind": "offset_profile_plane", "offset": offset} if offset is not None else {"kind": "unresolved"}
    if kind in ("faces", "plane"):
        value = as_dict(origin.get("value"))
        selection = value.get("faces") if kind == "faces" else construction_selection(value)
        start: dict = {"kind": "from_face"}
        face = face_selection(selection, feature, ctx)
        start["face"] = face if face is not None else {"kind": "native", "value": str(feature.get("native_ref", ""))}
        if stored is None and kind == "faces":
            stored = stored_value(value.get("offset"), ctx)
        if stored:
            start["offset"] = stored
        return start
    if kind == "profile_plane":
        return {"kind": "profile_plane"}
    return {"kind": "unresolved"}


def extrude_extent(operation: dict, feature: dict, ctx: Context, directed: bool) -> dict | None:
    """
    The 0.5.5 ``extent`` of an extrude.

    Args:
    - operation: IR 11's extrude operation.
    - feature: The feature, whose parameters give the distances as 0.5.5 read them.
    - ctx: The dump.
    - directed: Whether the side the extrude runs to is known; without it a
      distance cannot be placed, and 0.5.5 gave no extent.

    Returns:
    - ``one_sided``, ``two_sided`` or ``symmetric`` with their terminations; None when the span is not read.
    """
    span = operation.get("span")
    if not isinstance(span, dict) or not directed:
        return None
    if span.get("kind") == "symmetric":
        amount = span.get("amount")
        if amount is not None:
            length = length_of(amount, "AlongDistance", feature, ctx)
            termination = {"kind": "blind", "length": length} if length is not None else {"kind": "unresolved"}
        else:
            termination = termination_of(span.get("limit"), feature, ctx, "Side1Offset")
        return {"kind": "symmetric", "side": {"termination": termination}}
    if span.get("kind") != "between":
        return None
    start, end = as_dict(span.get("start")), as_dict(span.get("end"))
    if start.get("kind") == "at_origin":
        return {"kind": "one_sided", "side": {"termination": termination_of(end, feature, ctx, "Side1Offset")}}
    if start.get("kind") == "through_all" and end.get("kind") == "through_all":
        # cadmpeg 0.7 spells a symmetric through-all extrude as through-all both ways.
        return {"kind": "symmetric", "side": {"termination": {"kind": "through_all"}}}
    # cadmpeg 0.7 always reads a target at the span's end with the first side's offset
    # (Side1Offset) and one at its start with the second side's (Side2Offset).
    ends = {
        "end": {"termination": termination_of(end, feature, ctx, "Side1Offset", "AlongDistance")},
        "start": {"termination": termination_of(start, feature, ctx, "Side2Offset", "AgainstDistance")},
    }
    first, second = "end", "start"
    # The span's ends are measured with and against the direction; 0.5.5's first side is
    # the AlongDistance one, which cadmpeg 0.7 puts at the start where it is the shorter.
    if parameter_role(start.get("value"), ctx) == "AlongDistance" or parameter_role(end.get("value"), ctx) == "AgainstDistance":
        first, second = "start", "end"
    return {"kind": "two_sided", "first": ends[first], "second": ends[second]}


def length_of(dimension, role: str, feature: dict, ctx: Context) -> float | None:
    """
    A blind distance as 0.5.5 gave it: the size of the stored distance.

    Args:
    - dimension: IR 11's amount.
    - role: The role of the parameter 0.5.5 read for it when the amount binds none.
    - feature: The feature.
    - ctx: The dump.

    Returns:
    - The distance in mm, never negative (0.5.5 gives the side by the direction); None when it does not evaluate.
    """
    value = dimension_value(dimension, ctx)
    if value is None and not isinstance(dimension, dict):
        value = lookups(ctx).parameter(feature, role)
    return abs(value) if value is not None else None


def termination_of(limit, feature: dict, ctx: Context, offset_role: str, length_role: str = "AlongDistance") -> dict:
    """
    Rewrite an IR 11 limit as a 0.5.5 termination.

    Args:
    - limit: The limit.
    - feature: The feature.
    - ctx: The dump.
    - offset_role: The role of the parameter offsetting this side from a face (``Side1Offset``, ``Side2Offset``).
    - length_role: The role of this side's distance.

    Returns:
    - ``blind``, ``through_all``, ``through_next``, ``to_first``, ``to_last``,
      ``to_face``, ``to_shape``, ``to_vertex`` or ``unresolved``, as 0.5.5 spells them.
    """
    if not isinstance(limit, dict):
        return {"kind": "unresolved"}
    kind = limit.get("kind")
    if kind == "amount":
        length = length_of(limit.get("value"), length_role, feature, ctx)
        return {"kind": "blind", "length": length} if length is not None else {"kind": "unresolved"}
    if kind in BARE_LIMITS:
        return {"kind": BARE_LIMITS[kind]}
    if kind == "native":
        return {"kind": "through_next"} if limit.get("value") == "f3d:through_next" else {"kind": "unresolved"}
    if kind == "to_geometry":
        value = as_dict(limit.get("value"))
        return to_geometry(value.get("target"), value.get("offset"), feature, ctx, offset_role)
    if kind == "to_plane":
        return to_geometry(construction_selection(limit.get("value")), None, feature, ctx, offset_role)
    if kind == "to_point":
        group = native_group(construction_selection(limit.get("value")), feature, ctx)
        return {"kind": "to_vertex", "vertex": {"kind": "native", "value": group}} if group else {"kind": "unresolved"}
    return {"kind": "unresolved"}


def to_geometry(selection, offset, feature: dict, ctx: Context, offset_role: str) -> dict:
    """
    A 0.5.5 termination at picked faces or bodies.

    0.5.5 told a face termination (``to_face``) from a body one (``to_shape``)
    by the role word of the native group holding the pick.

    Args:
    - selection: The IR 11 selection of the target.
    - offset: IR 11's offset of the limit, if any.
    - feature: The feature.
    - ctx: The dump.
    - offset_role: The role of the parameter of this side's offset.

    Returns:
    - The termination.
    """
    found = lookups(ctx)
    group = found.group_of(feature, selection_members(selection))
    target = {"kind": "native", "value": group["id"]} if group is not None else None
    bodies = any(isinstance(resolved, dict) and resolved.get("kind") == "body" for pick in picks_of(selection) for resolved in as_list(pick.get("resolved")))
    shape = group is not None and group.get("role") == TARGET_SHAPE_ROLE
    if target is not None and (shape or bodies):
        return {"kind": "to_shape", "target": target}
    if target is None:
        return {"kind": "unresolved"}
    termination = {"kind": "to_face", "face": target}
    stored = found.parameter(feature, offset_role)
    if stored is None and isinstance(offset, dict) and offset.get("kind") == "distance":
        stored = stored_value(offset.get("value"), ctx)
    if stored:
        termination["offset"] = stored
    return termination


def sides_of(extent: dict) -> list:
    """An extent's sides in the order of their tapers: the first side, then the second."""
    if extent.get("kind") == "two_sided":
        return [extent.get("first"), extent.get("second")]
    return [extent.get("side"), None]


def extrude_tapers(operation: dict, feature: dict, ctx: Context) -> list:
    """
    An extrude's taper on each side, as 0.5.5 gave them.

    0.5.5 read the ``TaperAngle`` and ``Side2TaperAngle`` parameters as they
    are; cadmpeg 0.7 gives a taper that adds material from the profile plane
    as a ``draft`` (negated) and the others as native options.

    Args:
    - operation: IR 11's extrude operation.
    - feature: The feature.
    - ctx: The dump.

    Returns:
    - [first side's taper, second side's], in radians, None or 0 for a straight side.
    """
    found = lookups(ctx)
    tapers = [found.parameter(feature, "TaperAngle"), found.parameter(feature, "Side2TaperAngle")]
    options = as_dict(operation.get("native_options"))
    draft = as_dict(operation.get("draft"))
    fallbacks = [
        as_dict(options.get("f3d:TaperAngle")).get("value"),
        as_dict(options.get("f3d:Side2TaperAngle")).get("value"),
    ]
    signs = [1.0, 1.0]
    for index, key in enumerate(("end", "start")):
        if draft.get(key) is not None and fallbacks[index] is None:
            fallbacks[index], signs[index] = draft[key], -1.0
    for index in range(2):
        if tapers[index] is None and fallbacks[index] is not None:
            tapers[index] = stored_value(fallbacks[index], ctx, signs[index])
    return [taper if taper else None for taper in tapers]


# Revolve
def revolve(feature: dict, ctx: Context) -> dict:
    """
    Rewrite an IR 11 revolve as 0.5.5's.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump.

    Returns:
    - ``{"definition": "revolve", "construction": {"profile", "axis", "extent", "axis_reference", "solid"}, "op"}``,
      with what IR 11 states of them.
    """
    operation = operation_of(feature)
    construction: dict = {}
    profile = profile_ref(operation.get("profile"), feature, ctx)
    if profile is not None:
        construction["profile"] = profile
    axis = as_dict(operation.get("axis"))
    resolved = as_dict(axis.get("resolved"))
    origin, direction = resolved.get("origin"), resolved.get("direction")
    if all(isinstance(point, dict) and all(isinstance(point.get(c), (int, float)) for c in "xyz") for point in (origin, direction)):
        construction["axis"] = {"origin": {c: float(origin[c]) for c in "xyz"}, "direction": {c: float(direction[c]) for c in "xyz"}}
    reference = axis_reference(construction_selection(axis), feature, ctx)
    if reference is not None:
        construction["axis_reference"] = reference
    extent = revolve_extent(operation.get("span"), ctx)
    if extent is not None:
        construction["extent"] = extent
    solid = is_solid(operation.get("output"))
    if solid is not None:
        construction["solid"] = solid
    out: dict = {"definition": "revolve", "construction": construction}
    op = boolean(operation.get("output"))
    if op is not None:
        out["op"] = op
    return out


def axis_reference(selection, feature: dict, ctx: Context) -> dict | None:
    """
    The 0.5.5 PathRef of a revolve's axis: the sketch line it is, else the native group.

    Args:
    - selection: The selection the axis was built from.
    - feature: The feature.
    - ctx: The dump.

    Returns:
    - ``sketch_curves`` or ``native``; None when nothing is picked.
    """
    picks = picks_of(selection)
    entities = [as_dict(pick.get("target")).get("value") for pick in picks if as_dict(pick.get("target")).get("kind") == "sketch_entity"]
    entities = [entity for entity in entities if isinstance(entity, str)]
    if entities and len(entities) == len(picks):
        sketch = sketch_of_entity(entities[0])
        if sketch:
            return {"kind": "sketch_curves", "value": {"sketch": sketch, "curves": entities}}
    group = native_group(selection, feature, ctx)
    return {"kind": "native", "value": group} if group else None


def angle_termination(limit, ctx: Context) -> dict:
    """A 0.5.5 termination of a revolve's side: an angle (rad), a full turn, or unresolved."""
    if not isinstance(limit, dict):
        return {"kind": "unresolved"}
    if limit.get("kind") == "amount":
        angle = dimension_value(limit.get("value"), ctx)
        return {"kind": "angle", "angle": abs(angle)} if angle is not None else {"kind": "unresolved"}
    if limit.get("kind") in BARE_LIMITS:
        return {"kind": BARE_LIMITS[limit["kind"]]}
    return {"kind": "unresolved"}


def revolve_extent(span, ctx: Context) -> dict | None:
    """
    The 0.5.5 RevolveExtent of an IR 11 angular span.

    Args:
    - span: IR 11's ``span``.
    - ctx: The dump.

    Returns:
    - ``one_sided``, ``two_sided`` or ``symmetric`` with their terminations; None when the span is not read.
    """
    if not isinstance(span, dict):
        return None
    if span.get("kind") == "symmetric":
        amount = span.get("amount")
        termination = angle_termination({"kind": "amount", "value": amount}, ctx) if amount is not None else angle_termination(span.get("limit"), ctx)
        return {"kind": "symmetric", "termination": termination}
    if span.get("kind") != "between":
        return None
    start, end = as_dict(span.get("start")), as_dict(span.get("end"))
    if start.get("kind") == "at_origin":
        return {"kind": "one_sided", "termination": angle_termination(end, ctx)}
    return {"kind": "two_sided", "first": angle_termination(end, ctx), "second": angle_termination(start, ctx)}


# Sweeps
def sweep(feature: dict, ctx: Context) -> dict:
    """
    Rewrite an IR 11 sweep as 0.5.5's.

    0.5.5 named a sweep's section by its whole sketch and its path by the
    native group of the path's curves (whose member count the converter
    matches path candidates against); both are kept so.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump.

    Returns:
    - ``{"definition": "sweep", "section", "path"?, "mode", "path_tangent", "linearize", "path_extent"?}``.
    """
    operation = operation_of(feature)
    out: dict = {"definition": "sweep", "section": sweep_section(operation.get("section"), feature, ctx)}
    path = native_group(operation.get("path"), feature, ctx)
    if path is not None:
        out["path"] = {"kind": "native", "value": path}
    out["mode"] = sweep_mode(operation.get("output"))
    out["path_tangent"] = False
    out["linearize"] = False
    extent = operation.get("extent")
    if isinstance(extent, dict):
        along, against = dimension_value(extent.get("along"), ctx), dimension_value(extent.get("against"), ctx)
        if along is not None and against is not None:
            out["path_extent"] = {"along_fraction": along, "against_fraction": against}
    return out


def sweep_section(section, feature: dict, ctx: Context) -> dict:
    """
    The 0.5.5 SweepSection of an IR 11 section.

    Args:
    - section: IR 11's ``section``.
    - feature: The feature.
    - ctx: The dump.

    Returns:
    - ``{"kind": "profile", "value": {"kind": "sketch", "value": id}}`` for a
      section in a sketch, ``generated`` for a section the sweep makes, else a
      ``native`` (or ``unresolved``) profile.
    """
    section = as_dict(section)
    if section.get("kind") == "generated":
        # 0.5.5 gave a generated section's shape and sizes, which the converter does not read.
        return {"kind": "generated", "value": {"shape": as_dict(section.get("shape")).get("kind")}}
    sketch = section_sketch(section)
    if sketch:
        return {"kind": "profile", "value": {"kind": "sketch", "value": sketch}}
    # The converter reads a section's sketch id at ``value.value``, so another section is
    # a profile there too: the native group it was read from, as 0.5.5 named one it did not resolve.
    group = native_group(section, feature, ctx)
    profile = {"kind": "native", "value": group} if group else {"kind": "unresolved", "value": str(feature.get("native_ref", ""))}
    return {"kind": "profile", "value": profile}


def sweep_mode(output) -> dict:
    """The 0.5.5 SweepMode of an IR 11 output: ``solid`` with its op, ``surface``, or ``unresolved``."""
    solid = is_solid(output)
    op = boolean(output)
    if solid is False:
        return {"mode": "surface"}
    if op is None:
        return {"mode": "unresolved"}
    return {"mode": "solid", "op": op}


def helical_sweep(feature: dict, ctx: Context) -> dict:
    """
    Rewrite an IR 11 helical sweep (Fusion's coil) as far as 0.5.5's shape allows.

    0.5.5's HelicalSweep needs the helix's axis, pitch, height and turns
    resolved, which IR 11 states as a construction and a law; the converter
    rebuilds no coil, so only the profile and the boolean are carried.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump.

    Returns:
    - ``{"definition": "helical_sweep", "construction": {"profile"?}, "op"?}``.
    """
    operation = operation_of(feature)
    construction: dict = {}
    section = as_dict(operation.get("section"))
    if isinstance(section, dict) and section.get("kind") != "generated":
        profile = profile_ref(section, feature, ctx)
        if profile is not None:
            construction["profile"] = profile
    out: dict = {"definition": "helical_sweep", "construction": construction}
    op = boolean(operation.get("output"))
    if op is not None:
        out["op"] = op
    return out


def loft(feature: dict, ctx: Context) -> dict:
    """
    Rewrite an IR 11 loft as 0.5.5's, as far as the converter could use it: its sections and boolean.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump.

    Returns:
    - ``{"definition": "loft", "sections", "op"?, "closed", "solid", "ruled", "linearize"}``.
    """
    operation = operation_of(feature)
    sections = []
    for section in as_list(operation.get("sections")):
        profile = profile_ref(loft_selection(as_dict(section).get("form")), feature, ctx)
        if profile is not None:
            sections.append(profile)
    ruled = as_dict(as_dict(operation.get("shape")).get("ruled"))
    out: dict = {"definition": "loft", "sections": sections}
    op = boolean(operation.get("output"))
    if op is not None:
        out["op"] = op
    out["closed"] = False
    out["solid"] = is_solid(operation.get("output")) is not False
    out["ruled"] = ruled.get("value") is True if ruled.get("kind") == "literal" else False
    out["linearize"] = False
    return out


def loft_selection(form) -> dict | None:
    """
    The profile selection of an IR 11 loft section's form.

    The form is tagged by ``kind`` alone: a ``profile`` form carries the
    selection's own keys beside the tag, a ``placed`` one holds it under ``profile``.

    Args:
    - form: The section's ``form``.

    Returns:
    - The selection, or None when the form holds none.
    """
    form = as_dict(form)
    if "picks" in form:
        return form
    held = form.get("profile") if isinstance(form.get("profile"), dict) else form.get("value")
    held = as_dict(held)
    return held if "picks" in held else as_dict(held.get("profile")) or None


def rib(feature: dict, ctx: Context) -> dict:
    """
    Rewrite an IR 11 rib (Fusion's rib and web) as 0.5.5's, as far as the converter could use it.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump.

    Returns:
    - ``{"definition": "rib", "construction": {"profile"?, "draft"}, "op"?}``; the draft in radians.
    """
    operation = operation_of(feature)
    construction: dict = {}
    profile = profile_ref(operation.get("profile"), feature, ctx)
    if profile is not None:
        construction["profile"] = profile
    draft = dimension_value(operation.get("draft"), ctx)
    construction["draft"] = {"kind": "angle", "angle": draft} if draft else {"kind": "none" if operation.get("draft") is None else "unresolved"}
    out: dict = {"definition": "rib", "construction": construction}
    # A rib states its boolean on its own, with no body form beside it.
    op = boolean({"boolean": operation.get("boolean")})
    if op is not None:
        out["op"] = op
    return out


#: Operation kind -> function(feature record, Context) -> 0.5.5 definition.
CONVERTERS: dict = {
    "extrude": extrude,
    "revolve": revolve,
    "sweep": sweep,
    "helical_sweep": helical_sweep,
    "loft": loft,
    "rib": rib,
}
