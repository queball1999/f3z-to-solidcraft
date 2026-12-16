"""
IR 11 edge and face treatments -> 0.5.5 definitions.

Fillets, chamfers, shells, drafts, face offsets, thickens, face deletions,
splits, holes and threads. IR 11 names the edges and faces a treatment works
on by the native operand records it picks; the native records under
``native.f3d`` still carry what 0.5.5 resolved them to (each operand group's
``selected`` slots, each face operand's ``resolved_face_slots``, each scope's
``previous_history_state_id``), so the selections are rebuilt from those, in
0.5.5's ``history-input`` spelling.

Lengths are millimetres and angles radians in both versions.
"""

from __future__ import annotations

import math
import re
import weakref

from .context import Context

#: Construction-operand group roles, as Fusion stores them.
ROLE_BODIES = 0x0000_0004_0000_0000
ROLE_FACES = 0x0000_0010_0000_0000
ROLE_PLANE = 0x0000_0021_0000_0000
#: Characters 0.5.5 percent-encodes in a key it nests in another id.
ENCODED = re.compile(r"[:#%\s]")
#: A literal with its unit in brackets, as IR 11 writes ``90[deg]``.
BRACKETED_UNIT = re.compile(r"\[([^\]]+)\]")
#: IR 11 delete-face heal kinds that close the gap (``open`` leaves it open).
HEALING = ("extend", "fill")


class NativeIndex:
    """
    The native records a treatment's selections are resolved from, indexed.

    A native id is ``<stream>:design-<record>#<offset>``; record numbers are
    unique only within a stream, so every key carries the stream.
    """

    def __init__(self, native: dict):
        self.scopes: dict = {}
        self.groups_by_member: dict = {}
        self.groups_by_scope: dict = {}
        self.face_operands: dict = {}
        for scope in records(native, "design_parameter_scopes"):
            if isinstance(scope.get("id"), str):
                self.scopes[scope["id"]] = scope
        for group in records(native, "design_construction_operand_groups"):
            key = record_key(group, "scope_record_index")
            self.groups_by_scope.setdefault(key, []).append(group)
            for member in listed(group.get("members")):
                if isinstance(member, int):
                    self.groups_by_member.setdefault((key[0], member), []).append(group)
        for groups in self.groups_by_scope.values():
            groups.sort(key=lambda group: ordinal(group.get("scope_reference_ordinal")))
        for operand in records(native, "design_face_operands"):
            key = record_key(operand, "scope_record_index")
            self.face_operands.setdefault(key, []).append(operand)


#: Context -> its NativeIndex, built on first use and dropped with the Context.
INDEXES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def native_index(ctx: Context) -> NativeIndex:
    """
    The native index of a dump, built once per Context.

    Args:
    - ctx: The dump.

    Returns:
    - Its NativeIndex.
    """
    index = INDEXES.get(ctx)
    if index is None:
        index = INDEXES[ctx] = NativeIndex(ctx.native if isinstance(ctx.native, dict) else {})
    return index


def records(section: dict, key: str) -> list:
    """
    The dict records a section lists under a key.

    Args:
    - section: A dict of record lists.
    - key: The list's name.

    Returns:
    - Its dict records; empty when there are none.
    """
    items = section.get(key) if isinstance(section, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def listed(value) -> list:
    """
    A record's list field.

    Args:
    - value: The field as the record gives it.

    Returns:
    - It when it is a list, else an empty one.
    """
    return value if isinstance(value, list) else []


def ordinal(value) -> int:
    """
    A record's ordinal, for sorting.

    Args:
    - value: The ordinal as the record gives it.

    Returns:
    - It when it is an int, else 0.
    """
    return value if isinstance(value, int) else 0


def slot_list(value) -> list[int]:
    """
    The int slots of a native slot list.

    Args:
    - value: The list as the record gives it.

    Returns:
    - Its ints; empty when it is not a list.
    """
    return [item for item in value if isinstance(item, int) and not isinstance(item, bool)] if isinstance(value, list) else []


def record_key(record: dict, field: str) -> tuple[str, int | None]:
    """
    A native record's stream with one of its record numbers, as an index key.

    Args:
    - record: The native record.
    - field: The record-number field, such as ``scope_record_index``.

    Returns:
    - (stream, the number, or None when it is not an int).
    """
    value = record.get(field)
    return stream(record.get("id")), value if isinstance(value, int) else None


def stream(native_id) -> str:
    """
    The stream a native record id belongs to.

    Args:
    - native_id: Such as ``f3d:FusionAssetName[Active]/Design1/BulkStream.dat:design-parameter-scope#64468``.

    Returns:
    - The part before ``:design-``; the id itself when it has none.
    """
    text = str(native_id or "")
    return text.split(":design-", 1)[0]


# ---------------------------------------------------------------------------
# Values


def dimension(value, ctx: Context):
    """
    The number an IR 11 dimension stands for.

    Args:
    - value: ``{"kind": "literal" | "parameter" | "negated", "value": ...}``.
    - ctx: The dump, for the parameters a dimension binds to.

    Returns:
    - The number (millimetres, radians), a bool for a boolean dimension, or None.
    """
    if not isinstance(value, dict):
        return None
    kind, inner = value.get("kind"), value.get("value")
    if kind == "literal":
        return inner if isinstance(inner, (int, float)) else None
    if kind in ("parameter", "negated") and isinstance(inner, str):
        number = ctx.parameter_value(inner)
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            return None
        return -number if kind == "negated" else number
    return None


def number(value, ctx: Context) -> float | None:
    """
    A numeric dimension as a float.

    Args:
    - value: The IR 11 dimension.
    - ctx: The dump.

    Returns:
    - Its value, or None when it is not a number.
    """
    result = dimension(value, ctx)
    return float(result) if isinstance(result, (int, float)) and not isinstance(result, bool) else None


def flag(value, ctx: Context) -> bool | None:
    """
    A boolean dimension as a bool.

    Args:
    - value: The IR 11 dimension.
    - ctx: The dump.

    Returns:
    - Its value (negated when the binding is), or None.
    """
    if not isinstance(value, dict):
        return None
    if value.get("kind") == "literal" and isinstance(value.get("value"), bool):
        return value["value"]
    bound = ctx.parameter_value(value.get("value")) if isinstance(value.get("value"), str) else None
    if isinstance(bound, (int, float)):
        return bool(bound) != (value.get("kind") == "negated")
    return None


def tagged(value) -> tuple[str | None, object]:
    """
    Split an IR 11 ``{"kind", "value"}`` enum.

    Args:
    - value: The enum.

    Returns:
    - Its kind and value; (None, None) when it is not one.
    """
    if not isinstance(value, dict):
        return None, None
    return value.get("kind"), value.get("value")


def operation_of(feature: dict) -> dict:
    """
    The operand record of a feature's operation.

    Args:
    - feature: The IR 11 feature.

    Returns:
    - ``definition.operation.value``; empty when it is not a dict.
    """
    definition = feature.get("definition") if isinstance(feature.get("definition"), dict) else {}
    operation = definition.get("operation") if isinstance(definition.get("operation"), dict) else {}
    value = operation.get("value")
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# Native scopes and history-input ids


def scope_of(feature: dict, ctx: Context) -> dict:
    """
    The native parameter scope behind a feature.

    Args:
    - feature: The IR 11 feature; its ``native_ref`` is the scope's id.
    - ctx: The dump.

    Returns:
    - The scope record; empty when the dump has none.
    """
    ref = feature.get("native_ref")
    return (native_index(ctx).scopes.get(ref) if isinstance(ref, str) else None) or {}


def scope_groups(scope: dict, ctx: Context) -> list:
    """
    The construction-operand groups a scope owns, in its reference order.

    Args:
    - scope: The native scope.
    - ctx: The dump.

    Returns:
    - The group records.
    """
    if not scope:
        return []
    return native_index(ctx).groups_by_scope.get(record_key(scope, "record_index"), [])


def single_group(scope: dict, ctx: Context, role: int) -> dict | None:
    """
    The one non-empty group of a role that a scope owns, as 0.5.5 looked it up.

    Args:
    - scope: The native scope.
    - ctx: The dump.
    - role: The group role.

    Returns:
    - The group, or None when there is not exactly one.
    """
    matching = [group for group in scope_groups(scope, ctx) if group.get("role") == role and group.get("members")]
    return matching[0] if len(matching) == 1 else None


def history_prefix(feature_id: str, state) -> str:
    """
    The shared body of 0.5.5's ``history-input`` ids for a feature.

    0.5.5 percent-encodes the feature's key, prefixes its length and appends
    the history state the feature starts from.

    Args:
    - feature_id: The feature's id.
    - state: The history state id.

    Returns:
    - ``{len}:{encoded key}:{state}``.
    """
    key = feature_id.split("#", 1)[1] if "#" in feature_id else feature_id
    encoded = ENCODED.sub(lambda match: "".join(f"%{byte:02X}" for byte in match.group(0).encode()), key)
    return f"{len(encoded)}:{encoded}:{state}"


def historical(feature: dict, state, entity: str, slots: list, native: str, partial: list | None = None) -> dict:
    """
    A historical edge or face selection, as 0.5.5 writes it.

    Args:
    - feature: The feature whose input the slots are in.
    - state: The history state the slots name.
    - entity: ``edge`` or ``face``.
    - slots: The entity slots, in order, without repeats.
    - native: The native record the selection comes from.
    - partial: Native ids of the members left unresolved, for a partial selection.

    Returns:
    - ``{"kind": "historical" | "historical_partial", "value": {...}}``.
    """
    prefix = history_prefix(str(feature.get("id") or ""), state)
    value = {"state": f"f3d:history-input:state#{prefix}", f"{entity}s": [f"f3d:history-input:{entity}#{prefix}:{slot}" for slot in slots]}
    if partial:
        value["unresolved"] = partial
        value["native"] = native
        return {"kind": "historical_partial", "value": value}
    value["native"] = native
    return {"kind": "historical", "value": value}


def unique(items) -> list:
    """
    The items in order, each once.

    Args:
    - items: Hashable items.

    Returns:
    - The list without repeats.
    """
    return list(dict.fromkeys(items))


# ---------------------------------------------------------------------------
# Selections


def picks_of(selection) -> list:
    """
    Every pick of an IR 11 selection: named picks, rule seeds and resolved members.

    Args:
    - selection: ``{"at", "picks": {"kind": "named" | "rule" | "unread", ...}}``.

    Returns:
    - The pick records.
    """
    kind, value = tagged((selection or {}).get("picks") if isinstance(selection, dict) else None)
    if kind == "named" and isinstance(value, list):
        return [pick for pick in value if isinstance(pick, dict)]
    if kind == "rule" and isinstance(value, dict):
        picks = [seed for term in listed(value.get("terms")) if isinstance(term, dict) for seed in listed(term.get("seeds"))]
        picks += listed(value.get("resolved"))
        return [pick for pick in picks if isinstance(pick, dict)]
    return []


def native_members(selection) -> list[int]:
    """
    The native operand records a selection's picks name.

    Args:
    - selection: The IR 11 selection.

    Returns:
    - The record numbers, in order, without repeats.
    """
    found = []
    for pick in picks_of(selection):
        native = pick.get("native") or {}
        kind, value = tagged(native.get("value") if isinstance(native, dict) else None)
        if kind == "integers" and isinstance(value, list):
            found += [item for item in value if isinstance(item, int) and not isinstance(item, bool)]
    return unique(found)


def resolved_slots(selection, entity: str) -> list[int]:
    """
    The B-rep slots a selection's picks resolved to.

    A resolved entity is ``f3d:...brep:entity#<slot>``; the slot is the same
    number the native records and 0.5.5's history-input ids use.

    Args:
    - selection: The IR 11 selection.
    - entity: ``edge`` or ``face``.

    Returns:
    - The slots, in order, without repeats.
    """
    slots = []
    for pick in picks_of(selection):
        for ref in listed(pick.get("resolved")):
            kind, value = tagged(ref)
            if kind == entity and isinstance(value, str) and "#" in value:
                text = value.rsplit("#", 1)[1].split(":", 1)[0]
                if text.isdigit():
                    slots.append(int(text))
    return unique(slots)


def group_of(selection, scope: dict, ctx: Context, taken: set) -> dict | None:
    """
    The construction-operand group a selection was read from.

    Its picks name the group's member records; the group holding most of
    them is the one.

    Args:
    - selection: The IR 11 selection.
    - scope: The feature's native scope, whose stream the records are in.
    - ctx: The dump.
    - taken: Ids of the groups earlier selections of the feature took.

    Returns:
    - The group, or None when the picks name none.
    """
    if not scope:
        return None
    index, where = native_index(ctx), stream(scope.get("id"))
    counts: dict = {}
    for member in native_members(selection):
        for group in index.groups_by_member.get((where, member), []):
            # Record numbers are only unique per stream; a group of another scope is never this feature's.
            if group.get("scope_record_index") != scope.get("record_index"):
                continue
            entry = counts.setdefault(group.get("id"), [0, group])
            entry[0] += 1
    if not counts:
        return None
    ranked = sorted(counts.values(), key=lambda entry: (entry[1].get("id") in taken, -entry[0]))
    return ranked[0][1]


def next_group(scope: dict, ctx: Context, taken: set, entity: str) -> dict | None:
    """
    The scope's next group, in reference order, that no earlier selection took.

    For a selection whose picks name no record (IR 11 lists none).

    Args:
    - scope: The feature's native scope.
    - ctx: The dump.
    - taken: Ids of the groups already taken.
    - entity: ``edge`` or ``face``: a group whose selection is of the other kind is skipped.

    Returns:
    - The group, or None.
    """
    for group in scope_groups(scope, ctx):
        selected = group.get("selected") if isinstance(group.get("selected"), dict) else {}
        if group.get("id") not in taken and group.get("members") and selected.get("entity", entity) == entity:
            return group
    return None


def group_selection(feature: dict, group: dict | None, entity: str) -> dict | None:
    """
    A group's selection as 0.5.5 resolved it, from the group's ``selected`` record.

    0.5.5 named the slots in the history state the feature starts from. A
    group whose slots are a guess (``inferred``) or incomplete stays native, as
    0.5.5 left those, so the converter infers the edges from the finished solid
    rather than trusting them.

    Args:
    - feature: The feature.
    - group: The native group, or None.
    - entity: ``edge`` or ``face``.

    Returns:
    - The historical selection; the native one when the slots are not known; None without a group.
    """
    if group is None:
        return None
    selected = group.get("selected")
    if isinstance(selected, dict) and selected.get("entity") == entity and not selected.get("inferred"):
        slots = slot_list(selected.get("slots"))
        if slots and selected.get("state_id") is not None:
            return historical(feature, selected["state_id"], entity, unique(slots), group.get("id"))
    return {"kind": "native", "value": group.get("id")}


def edge_selections(feature: dict, selections: list, scope: dict, ctx: Context) -> list[dict | None]:
    """
    Each fillet or chamfer set's edges, as 0.5.5 names them.

    ``recorded_edges`` in timeline_builder reads only a ``historical``
    selection, taking each edge's slot from the end of its id and its end
    points from the native records.

    The sets whose picks name their group take it first, so that a set with
    no named records (picks ``unread``) cannot take another set's group on
    the way to its own.

    Args:
    - feature: The feature.
    - selections: Each set's IR 11 edge selection, in set order.
    - scope: The feature's native scope.
    - ctx: The dump.

    Returns:
    - The 0.5.5 edge selection of each set, in set order; None for a set
      whose every edge another set of the feature already names (see ``claimed_once``).
    """
    taken: set = set()
    groups: list = []
    for selection in selections:
        group = group_of(selection, scope, ctx, taken)
        if group is not None:
            taken.add(group.get("id"))
        groups.append(group)
    for position, group in enumerate(groups):
        if group is None:
            group = groups[position] = next_group(scope, ctx, taken, "edge")
            if group is not None:
                taken.add(group.get("id"))
    found = [edge_selection(feature, selection, group, scope) for selection, group in zip(selections, groups)]
    return claimed_once(found, [group is not None and group.get("role") == ROLE_FACES for group in groups])


def edge_selection(feature: dict, selection, group: dict | None, scope: dict) -> dict:
    """
    One fillet or chamfer set's edges, as 0.5.5 names them.

    Args:
    - feature: The feature.
    - selection: The set's IR 11 edge selection.
    - group: The native group it was read from, or None.
    - scope: The feature's native scope.

    Returns:
    - The 0.5.5 edge selection.
    """
    if group is not None:
        return group_selection(feature, group, "edge")
    # No native group: the picks' own resolution is all there is.
    slots, state = resolved_slots(selection, "edge"), scope.get("previous_history_state_id")
    if slots and state is not None and len(slots) == len(picks_of(selection)):
        return historical(feature, state, "edge", slots, scope.get("id") or "")
    return {"kind": "unresolved"}


def claimed_once(selections: list[dict], from_faces: list[bool]) -> list[dict | None]:
    """
    Leave out the edges another set of the same feature already names.

    One fillet or chamfer cannot treat an edge twice, yet 0.7.8 gives a set
    picked as "the edges of a face" (a group of the faces role) the edges of
    a sibling set: in old10 Chamfer4 the edge named by one set lies 1.5 mm
    off the plane face the other set picks, and both resolve to it. Rebuilt
    twice, the second group finds its edge gone and fails the whole feature.
    So the sets picked edge by edge claim their edges first, the face-picked
    ones lose the repeats, and a set left with no edge is reported as None
    (to be dropped) rather than made native, which would have the converter
    infer edges of a later treatment of the same size.

    Args:
    - selections: Each set's 0.5.5 edge selection.
    - from_faces: Whether each set's group is of the faces role.

    Returns:
    - The selections without the repeats, None where nothing is left; the
      selections unchanged when every one would go.
    """
    claimed: set = set()
    kept: list = list(selections)
    order = sorted(range(len(selections)), key=lambda position: (from_faces[position], position))
    for position in order:
        selection = selections[position]
        value = selection.get("value") if isinstance(selection.get("value"), dict) else {}
        edges = value.get("edges") if selection.get("kind") == "historical" and isinstance(value.get("edges"), list) else None
        if edges is None:
            continue
        fresh = [edge for edge in edges if str(edge).rsplit(":", 1)[-1] not in claimed]
        claimed.update(str(edge).rsplit(":", 1)[-1] for edge in edges)
        if not fresh:
            kept[position] = None
        elif len(fresh) < len(edges):
            kept[position] = {**selection, "value": {**value, "edges": fresh}}
    return kept if any(selection is not None for selection in kept) else list(selections)


def face_group_selection(feature: dict, group: dict | None, scope: dict, ctx: Context) -> dict | None:
    """
    A face group's selection, as 0.5.5 resolved it.

    0.5.5 took the slots its face operands resolved to, in the state the
    feature starts from; failing that, the group's ``selected`` faces.

    Args:
    - feature: The feature.
    - group: The native face group, or None.
    - scope: The feature's native scope.
    - ctx: The dump.

    Returns:
    - The selection; None without a group.
    """
    if group is None:
        return None
    operands = [
        operand
        for operand in native_index(ctx).face_operands.get(record_key(scope, "record_index"), [])
        if operand.get("group_record_index") == group.get("record_index")
    ]
    operands.sort(key=lambda operand: ordinal(operand.get("group_member_ordinal")))
    state = scope.get("previous_history_state_id")
    if operands and state is not None and all(slot_list(operand.get("resolved_face_slots")) for operand in operands):
        slots = unique(slot for operand in operands for slot in slot_list(operand.get("resolved_face_slots")))
        return historical(feature, state, "face", slots, group.get("id"))
    return group_selection(feature, group, "face")


def direct_face_selection(feature: dict, scope: dict, ctx: Context) -> dict | None:
    """
    The faces of a direct face operation (shell, offset), as 0.5.5's ``direct_face_selection``.

    Args:
    - feature: The feature.
    - scope: Its native scope.
    - ctx: The dump.

    Returns:
    - The selection, named after the scope; None when the scope has no face operands.
    """
    operands = sorted(
        native_index(ctx).face_operands.get(record_key(scope, "record_index"), []),
        key=lambda operand: ordinal(operand.get("scope_reference_ordinal")),
    )
    if not operands:
        return None
    state, native = scope.get("previous_history_state_id"), scope.get("id")
    resolved = [operand for operand in operands if slot_list(operand.get("resolved_face_slots"))]
    if state is None or not resolved:
        return {"kind": "native", "value": native}
    slots = unique(slot for operand in resolved for slot in slot_list(operand.get("resolved_face_slots")))
    missing = [operand.get("id") for operand in operands if not slot_list(operand.get("resolved_face_slots"))]
    return historical(feature, state, "face", slots, native, missing)


def face_selection(feature: dict, selection, scope: dict, ctx: Context, role: int | None = None) -> dict:
    """
    The faces an IR 11 selection names, as 0.5.5 names them.

    Args:
    - feature: The feature.
    - selection: The IR 11 face selection.
    - scope: The feature's native scope.
    - ctx: The dump.
    - role: The role of the scope's group to fall back on when the picks name no record.

    Returns:
    - The 0.5.5 face selection; ``unresolved`` when nothing names the faces.
    """
    group = group_of(selection, scope, ctx, set())
    if group is None and role is not None:
        group = single_group(scope, ctx, role)
    found = face_group_selection(feature, group, scope, ctx)
    if found is not None:
        return found
    slots, state = resolved_slots(selection, "face"), scope.get("previous_history_state_id")
    if slots and state is not None:
        return historical(feature, state, "face", slots, scope.get("id") or "")
    return {"kind": "unresolved"}


# ---------------------------------------------------------------------------
# Fillets and chamfers


def fillet_radius(size, ctx: Context) -> dict:
    """
    A fillet set's size as 0.5.5's radius law.

    Args:
    - size: The set's ``section.size``.
    - ctx: The dump.

    Returns:
    - ``{"kind": "constant", "radius"}``, ``chordal``, ``asymmetric`` or
      ``variable``; ``unresolved`` (with its form when known) when the value is not.
    """
    kind, value = tagged(size)
    if kind == "radius":
        radius = number(value, ctx)
        return {"kind": "constant", "radius": radius} if radius is not None else {"kind": "unresolved", "form": "constant"}
    if kind == "chord":
        chord = number(value, ctx)
        return {"kind": "chordal", "chord_length": chord} if chord is not None else {"kind": "unresolved", "form": "chordal"}
    if kind == "offsets" and isinstance(value, dict):
        one, two = number(value.get("first"), ctx), number(value.get("second"), ctx)
        if one is not None and two is not None:
            return {"kind": "asymmetric", "offset_one": one, "offset_two": two}
        return {"kind": "unresolved", "form": "asymmetric"}
    if kind == "variable" and isinstance(value, dict):
        points = [variable_point(station, ctx) for station in listed(value.get("points"))]
        if points and None not in points:
            return {"kind": "variable", "points": points}
        return {"kind": "unresolved", "form": "variable"}
    return {"kind": "unresolved"}


def variable_point(station, ctx: Context) -> dict | None:
    """
    One station of a variable fillet radius.

    Args:
    - station: ``{"at": {"kind": "parameter", "value": {"fraction"}}, "value"}``.
    - ctx: The dump.

    Returns:
    - ``{"parameter", "radius"}``, or None when either is not known.
    """
    if not isinstance(station, dict):
        return None
    kind, at = tagged(station.get("at"))
    fraction = number(at.get("fraction"), ctx) if kind == "parameter" and isinstance(at, dict) else None
    radius = number(station.get("value"), ctx)
    return {"parameter": fraction, "radius": radius} if fraction is not None and radius is not None else None


def fillet(feature: dict, ctx: Context) -> dict:
    """
    A fillet, as 0.5.5's ``fillet`` definition.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "fillet", "groups": [{"edges", "radius", "tangency_weight"}]}``;
      a full-round fillet as ``full_round_fillet``.
    """
    operation = operation_of(feature)
    sets = [item for item in listed(operation.get("sets")) if isinstance(item, dict)]
    scope = scope_of(feature, ctx)
    if sets and all(item.get("kind") == "full_round" for item in sets):
        return full_round(feature, sets, scope, ctx)
    # A blend between two face sets has no edges to round; 0.5.5 made it a face blend.
    sets = [item for item in sets if item.get("kind") in (None, "edges")]
    groups = []
    for item, edges in zip(sets, edge_selections(feature, [item.get("edges") for item in sets], scope, ctx)):
        if edges is None:
            continue
        section = item.get("section") if isinstance(item.get("section"), dict) else {}
        group = {"edges": edges, "radius": fillet_radius(section.get("size"), ctx)}
        weight = number(section.get("weight"), ctx)
        if weight is not None and math.isfinite(weight):
            group["tangency_weight"] = weight
        groups.append(group)
    if not groups:
        return native(feature, ctx)
    return {"definition": "fillet", "groups": groups}


def full_round(feature: dict, sets: list, scope: dict, ctx: Context) -> dict:
    """
    A full-round fillet, as 0.5.5's ``full_round_fillet``.

    Args:
    - feature: The IR 11 feature.
    - sets: Its full-round sets.
    - scope: Its native scope.
    - ctx: The dump.

    Returns:
    - ``{"definition": "full_round_fillet", "groups": [...]}``.
    """
    groups = []
    for item in sets:
        sides = []
        for side in (item.get("first"), item.get("second")):
            kind, value = tagged(side)
            sides.append({"kind": "explicit", "value": face_selection(feature, value, scope, ctx)} if kind == "faces" else {"kind": "automatic"})
        groups.append({"center_faces": face_selection(feature, item.get("center"), scope, ctx, ROLE_BODIES), "side_one_faces": sides[0], "side_two_faces": sides[1]})
    return {"definition": "full_round_fillet", "groups": groups}


def chamfer_spec(size, ctx: Context) -> dict:
    """
    A chamfer set's size as 0.5.5's chamfer spec.

    Args:
    - size: The set's ``size``.
    - ctx: The dump.

    Returns:
    - ``{"kind": "distance", "distance"}``, ``two_distances`` (``first``, ``second``) or
      ``distance_angle``; ``unresolved`` (with its form when known) otherwise.
    """
    kind, value = tagged(size)
    if kind == "distance":
        distance = number(value, ctx)
        return {"kind": "distance", "distance": distance} if distance is not None else {"kind": "unresolved", "form": "distance"}
    value = value if isinstance(value, dict) else {}
    if kind == "distances":
        first, second = number(value.get("first"), ctx), number(value.get("second"), ctx)
        if first is not None and second is not None:
            return {"kind": "two_distances", "first": first, "second": second}
        return {"kind": "unresolved", "form": "two_distances"}
    if kind == "distance_angle":
        distance, angle = number(value.get("distance"), ctx), number(value.get("angle"), ctx)
        if distance is not None and angle is not None:
            return {"kind": "distance_angle", "distance": distance, "angle": angle}
        return {"kind": "unresolved", "form": "distance_angle"}
    return {"kind": "unresolved"}


def chamfer(feature: dict, ctx: Context) -> dict:
    """
    A chamfer, as 0.5.5's ``chamfer`` definition.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "chamfer", "groups": [{"edges", "spec"}], "flip_direction"}``.
    """
    operation = operation_of(feature)
    sets = [item for item in listed(operation.get("sets")) if isinstance(item, dict)]
    if not sets:
        return native(feature, ctx)
    scope = scope_of(feature, ctx)
    edges = edge_selections(feature, [item.get("edges") for item in sets], scope, ctx)
    groups = [{"edges": selection, "spec": chamfer_spec(item.get("size"), ctx)} for item, selection in zip(sets, edges) if selection is not None]
    flips = [flag(item.get("flip"), ctx) for item in sets]
    return {"definition": "chamfer", "groups": groups, "flip_direction": any(flips)}


# ---------------------------------------------------------------------------
# Shells, drafts and other face operations


def shell(feature: dict, ctx: Context) -> dict:
    """
    A shell, as 0.5.5's ``shell`` definition.

    0.5.5 read the thickness (cm) and side from the scope's direct face
    operation; IR 11's own thickness stands in when the scope has none.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "shell", "bodies"?, "removed_faces", "thickness", "outward"}``.
    """
    operation = operation_of(feature)
    scope = scope_of(feature, ctx)
    out: dict = {"definition": "shell"}
    bodies = single_group(scope, ctx, ROLE_BODIES)
    if bodies is not None:
        out["bodies"] = {"kind": "native", "value": bodies.get("id")}
    removed = direct_face_selection(feature, scope, ctx)
    if removed is None:
        group = single_group(scope, ctx, ROLE_FACES)
        removed = {"kind": "native", "value": group.get("id")} if group is not None else None
    if removed is None and bodies is not None:
        removed = {"kind": "faces", "value": []}
    if removed is None:
        removed = face_selection(feature, operation.get("removed"), scope, ctx)
    out["removed_faces"] = removed
    direct = scope.get("direct_face_operation") if isinstance(scope.get("direct_face_operation"), dict) else {}
    if direct.get("operation") == "shell" and isinstance(direct.get("thickness"), (int, float)):
        out["thickness"] = float(direct["thickness"]) * 10.0
        if isinstance(direct.get("outward"), bool):
            out["outward"] = direct["outward"]
        return out
    kind, value = tagged(operation.get("thickness"))
    if kind == "one_side" and isinstance(value, dict):
        thickness = number(value.get("value"), ctx)
        if thickness is not None:
            out["thickness"] = thickness
        side, _ = tagged(value.get("side"))
        if side in ("inside", "outside"):
            out["outward"] = side == "outside"
    elif kind == "symmetric":
        thickness = number(value, ctx)
        if thickness is not None:
            out["thickness"] = thickness
    return out


def draft(feature: dict, ctx: Context) -> dict:
    """
    A draft, as 0.5.5's ``draft`` definition.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "draft", "faces", "neutral_plane", "pull_direction", "angle", "outward"}``;
      the angle in radians, outward when it is negative, as 0.5.5 read it.
    """
    operation = operation_of(feature)
    scope = scope_of(feature, ctx)
    sets = [item for item in listed(operation.get("sets")) if isinstance(item, dict)]
    first = sets[0] if sets else {}
    faces = single_group(scope, ctx, ROLE_FACES)
    out: dict = {"definition": "draft"}
    out["faces"] = face_group_selection(feature, faces, scope, ctx) if faces is not None else face_selection(feature, first.get("faces"), scope, ctx)
    planes = [group for group in scope_groups(scope, ctx) if group.get("role") == ROLE_PLANE and group.get("members")]
    out["neutral_plane"] = {"kind": "native", "value": planes[0].get("id")} if len(planes) == 1 else {"kind": "unresolved"}
    out["pull_direction"] = None
    construction = scope.get("draft_operation") if isinstance(scope.get("draft_operation"), dict) else {}
    angle = construction.get("angle")
    if not isinstance(angle, (int, float)):
        kind, value = tagged(first.get("angle"))
        angle = number(value, ctx) if kind in ("one", "symmetric") else None
    if isinstance(angle, (int, float)):
        out["angle"] = float(angle)
        out["outward"] = angle < 0.0
    return out


def offset_faces(feature: dict, ctx: Context) -> dict:
    """
    An offset of faces, as 0.5.5's ``move_face`` by an offset.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "move_face", "faces", "motion": {"kind": "offset", "distance"}}``;
      a native definition when the distance is not known.
    """
    operation = operation_of(feature)
    scope = scope_of(feature, ctx)
    sets = [item for item in listed(operation.get("sets")) if isinstance(item, dict)]
    distance = number(sets[0].get("distance"), ctx) if len(sets) == 1 else None
    direct = scope.get("direct_face_operation") if isinstance(scope.get("direct_face_operation"), dict) else {}
    if distance is None and direct.get("operation") == "offset_faces" and isinstance(direct.get("distance"), (int, float)):
        distance = float(direct["distance"]) * 10.0
    if distance is None:
        return native(feature, ctx)
    faces = direct_face_selection(feature, scope, ctx)
    if faces is None:
        group = single_group(scope, ctx, ROLE_FACES)
        faces = {"kind": "native", "value": group.get("id")} if group is not None else face_selection(feature, sets[0].get("faces") if sets else None, scope, ctx)
    return {"definition": "move_face", "faces": faces, "motion": {"kind": "offset", "distance": distance}}


def thicken(feature: dict, ctx: Context) -> dict:
    """
    A thicken, as 0.5.5's ``thicken`` definition.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "thicken", "faces", "thickness", "side": "forward" | "reverse"}``.
    """
    operation = operation_of(feature)
    scope = scope_of(feature, ctx)
    faces = direct_face_selection(feature, scope, ctx) or face_selection(feature, operation.get("faces"), scope, ctx)
    out: dict = {"definition": "thicken", "faces": faces}
    direct = scope.get("direct_face_operation") if isinstance(scope.get("direct_face_operation"), dict) else {}
    signed = direct.get("signed_thickness")
    if isinstance(signed, (int, float)):
        out["thickness"] = abs(float(signed)) * 10.0
        out["side"] = "forward" if signed > 0 else "reverse"
        return out
    kind, value = tagged(operation.get("thickness"))
    if kind == "one_side" and isinstance(value, dict):
        thickness = number(value.get("value"), ctx)
        if thickness is not None:
            out["thickness"] = abs(thickness)
    return out


def delete_faces(feature: dict, ctx: Context) -> dict:
    """
    A face deletion, as 0.5.5's ``delete_face`` definition.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "delete_face", "faces", "heal"}``; heal is whether the gap is closed.
    """
    operation = operation_of(feature)
    scope = scope_of(feature, ctx)
    groups = scope_groups(scope, ctx)
    group = groups[0] if len(groups) == 1 else None
    faces = face_group_selection(feature, group, scope, ctx) if group is not None else face_selection(feature, operation.get("faces"), scope, ctx)
    heal, _ = tagged(operation.get("heal"))
    return {"definition": "delete_face", "faces": faces, "heal": heal in HEALING}


def split(feature: dict, ctx: Context) -> dict:
    """
    A split, as 0.5.5's ``split_face`` or ``split_body`` definition.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "split_face", "targets", "tool"}`` or
      ``{"definition": "split_body", "targets", "tools"}``.
    """
    operation = operation_of(feature)
    mode = operation.get("mode") if isinstance(operation.get("mode"), dict) else {}
    scope = scope_of(feature, ctx)
    kept = mode.get("kept") if isinstance(mode.get("kept"), dict) else {}
    form = (kept.get("value") or {}).get("form") if isinstance(kept.get("value"), dict) else None
    tool_selection = split_tools(mode.get("tools"))
    tool_group = group_of(tool_selection, scope, ctx, set())
    if form == "bodies" or (form is None and scope.get("kind") == "SplitBody"):
        targets = group_of(mode.get("targets"), scope, ctx, set())
        return {
            "definition": "split_body",
            "targets": {"kind": "native", "value": targets.get("id")} if targets is not None else {"kind": "unresolved"},
            "tools": face_selection(feature, tool_selection, scope, ctx),
        }
    targets = group_of(mode.get("targets"), scope, ctx, set()) or single_group(scope, ctx, ROLE_FACES)
    found = face_group_selection(feature, targets, scope, ctx) if targets is not None else face_selection(feature, mode.get("targets"), scope, ctx)
    return {"definition": "split_face", "targets": found, "tool": split_tool(tool_selection, tool_group, ctx)}


def split_tools(tools) -> dict:
    """
    The picks a split cuts with, as one selection.

    Args:
    - tools: The split's ``mode.tools``: ``geometry`` with a selection, or
      ``plane`` with the constructions' references.

    Returns:
    - ``{"picks": {"kind": "named", "value": [...]}}`` holding every tool pick.
    """
    tools = tools if isinstance(tools, dict) else {}
    if tools.get("kind") == "geometry":
        return tools.get("tools") if isinstance(tools.get("tools"), dict) else {}
    picks = []
    for item in listed(tools.get("inputs")):
        kind, reference = tagged(item.get("reference") if isinstance(item, dict) else None)
        if kind == "picks":
            picks += picks_of(reference)
    return {"picks": {"kind": "named", "value": picks}}


def split_tool(selection, group: dict | None, ctx: Context) -> dict:
    """
    The tool a face split cuts along.

    Args:
    - selection: The IR 11 tool selection.
    - group: Its native group, or None.
    - ctx: The dump.

    Returns:
    - The sketch curves as ``{"kind": "path", "value": {"kind": "sketch_curves", ...}}``
      when every pick is a curve of one sketch; else the native group.
    """
    curves = []
    for pick in picks_of(selection):
        kind, value = tagged(pick.get("target"))
        if kind == "sketch_entity" and isinstance(value, str):
            curves.append(value)
    sketches = {(ctx.sketch_entities.get(curve) or {}).get("sketch") for curve in curves}
    if curves and len(curves) == len(picks_of(selection)) and len(sketches) == 1 and None not in sketches:
        return {"kind": "path", "value": {"kind": "sketch_curves", "value": {"sketch": sketches.pop(), "curves": unique(curves)}}}
    native_id = group.get("id") if group is not None else None
    return {"kind": "path", "value": {"kind": "native", "value": native_id}} if native_id else {"kind": "path", "value": {"kind": "unresolved", "value": ""}}


# ---------------------------------------------------------------------------
# Holes and threads


def hole(feature: dict, ctx: Context) -> dict:
    """
    A hole, as 0.5.5's ``hole`` definition.

    0.5.5 named no profile; the sketch whose points it drills is given as
    ``profile`` here when the holes sit on sketch points, for ``sketch_of``.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "hole", "profile"?, "face", "position"?, "direction"?, "kind",
      "diameter", "extent", "bottom"?}``.
    """
    operation = operation_of(feature)
    scope = scope_of(feature, ctx)
    out: dict = {"definition": "hole"}
    sketch = hole_sketch(operation.get("positions"), ctx)
    if sketch:
        out["profile"] = {"kind": "sketch", "value": sketch}
    out["face"] = {"kind": "native", "value": scope.get("id")} if scope else {"kind": "unresolved"}
    construction = scope.get("hole_construction") if isinstance(scope.get("hole_construction"), dict) else {}
    position, direction = construction.get("position"), construction.get("direction")
    if is_vector(position) and is_vector(direction):
        out["position"] = {"x": position[0] * 10.0, "y": position[1] * 10.0, "z": position[2] * 10.0}
        out["direction"] = {"x": direction[0], "y": direction[1], "z": direction[2]}
    shape = operation.get("shape") if isinstance(operation.get("shape"), dict) else {}
    diameter = number(shape.get("diameter"), ctx)
    kind, bottom = hole_kind(shape, ctx)
    out["kind"] = kind
    if diameter is not None:
        out["diameter"] = diameter
    extent_kind, extent = tagged(operation.get("extent"))
    depth = number(extent, ctx) if extent_kind == "amount" else None
    out["extent"] = {"kind": "blind", "length": depth} if depth is not None else {"kind": "through_all"} if extent_kind == "through_all" else {"kind": "unresolved"}
    if bottom is not None:
        out["bottom"] = bottom
    return out


def is_vector(value) -> bool:
    """
    Tell whether a value is three numbers.

    Args:
    - value: Anything.

    Returns:
    - True for a list of three numbers.
    """
    return isinstance(value, list) and len(value) == 3 and all(isinstance(item, (int, float)) for item in value)


def hole_sketch(positions, ctx: Context) -> str | None:
    """
    The sketch whose points a hole is drilled at.

    Args:
    - positions: The hole's ``positions``.
    - ctx: The dump.

    Returns:
    - The sketch's id, or None when the holes are not placed on one sketch's points.
    """
    kind, value = tagged(positions)
    if kind != "points" or not isinstance(value, dict):
        return None
    sketches = set()
    for pick in picks_of(value.get("points")):
        target, entity = tagged(pick.get("target"))
        if target == "sketch_entity" and isinstance(entity, str):
            sketches.add((ctx.sketch_entities.get(entity) or {}).get("sketch"))
    return sketches.pop() if len(sketches) == 1 and None not in sketches else None


def hole_kind(shape: dict, ctx: Context) -> tuple[dict, dict | None]:
    """
    A hole's kind and bottom, as 0.5.5 classed them.

    A drill point of 180 degrees is a flat bottom.

    Args:
    - shape: The hole's ``shape``.
    - ctx: The dump.

    Returns:
    - The ``kind`` record and the ``bottom`` record (None for a drilled point).
    """
    bottom_kind, bottom = tagged(shape.get("bottom"))
    tip = number(bottom.get("angle"), ctx) if bottom_kind == "drill_point" and isinstance(bottom, dict) else None
    flat = bottom_kind == "flat" or (tip is not None and math.isclose(tip, math.pi))
    head_kind, head = tagged(shape.get("head"))
    head = head if isinstance(head, dict) else {}
    if head_kind == "counterbore":
        bore, depth = number(head.get("diameter"), ctx), number(head.get("depth"), ctx)
        if bore is None or depth is None:
            return {"kind": "unresolved", "form": "counterbore"}, None
        if flat:
            return {"kind": "counterbore", "diameter": bore, "depth": depth}, {"kind": "flat"}
        if tip is not None:
            return {"kind": "counterbore_drilled", "diameter": bore, "depth": depth, "drill_point_angle": tip}, None
        return {"kind": "unresolved", "form": "counterbore", "counterbore_diameter": bore, "counterbore_depth": depth}, None
    if head_kind == "countersink":
        sink, angle = number(head.get("diameter"), ctx), number(head.get("angle"), ctx)
        if sink is not None and angle is not None:
            return {"kind": "countersink", "diameter": sink, "angle": angle}, {"kind": "flat"} if flat else None
        return {"kind": "unresolved", "form": "countersink"}, None
    if head_kind not in (None, "plain"):
        return {"kind": "unresolved"}, None
    if flat:
        return {"kind": "simple"}, {"kind": "flat"}
    if tip is not None:
        return {"kind": "simple_drilled", "drill_point_angle": tip}, None
    return {"kind": "unresolved", "form": "simple"}, None


def thread(feature: dict, ctx: Context) -> dict:
    """
    A thread, as 0.5.5's ``cosmetic_thread`` definition.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "cosmetic_thread", "face", "diameter"?, "extent"?}``;
      the diameter is the nominal (major) one.
    """
    operation = operation_of(feature)
    scope = scope_of(feature, ctx)
    out: dict = {"definition": "cosmetic_thread", "face": face_selection(feature, operation.get("face"), scope, ctx, ROLE_FACES)}
    spec = operation.get("spec") if isinstance(operation.get("spec"), dict) else {}
    diameter = number(spec.get("major_diameter"), ctx)
    if diameter is not None:
        out["diameter"] = diameter
    kind, value = tagged(spec.get("length"))
    if kind == "full":
        out["extent"] = {"kind": "through"}
    elif kind == "blind" and number(value, ctx) is not None:
        out["extent"] = {"kind": "blind", "length": number(value, ctx)}
    return out


# ---------------------------------------------------------------------------
# Native fallback


def native(feature: dict, ctx: Context) -> dict:
    """
    A feature 0.5.5 could not project, as its ``native`` definition.

    Args:
    - feature: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - ``{"definition": "native", "kind", "parameters": {name: expression}, "properties"}``.
    """
    scope = scope_of(feature, ctx)
    owned = [
        record
        for record in ctx.parameters.values()
        if isinstance(record.get("owner"), dict) and record["owner"].get("value") == feature.get("id")
    ]
    owned.sort(key=lambda record: record.get("position") or 0)
    parameters = {record.get("name"): expression(record) for record in owned if record.get("name")}
    properties = {f"reference:{position}": str(member) for position, member in enumerate(listed(scope.get("reference_members")))}
    return {"definition": "native", "kind": scope.get("kind") or feature.get("name"), "parameters": parameters, "properties": properties}


def expression(record: dict) -> str:
    """
    A parameter's expression, written as 0.5.5 wrote it (``1.6 mm``).

    Args:
    - record: The IR 11 parameter.

    Returns:
    - Its neutral expression with ``[unit]`` written `` unit``; else its value.
    """
    definition = record.get("definition") if isinstance(record.get("definition"), dict) else {}
    neutral = (definition.get("value") or {}).get("value") if isinstance(definition.get("value"), dict) else None
    text = neutral.get("text") if isinstance(neutral, dict) else None
    if isinstance(text, str) and "$" not in text:
        return BRACKETED_UNIT.sub(r" \1", text)
    value = (record.get("value") or {}).get("value") if isinstance(record.get("value"), dict) else None
    return f"{value:.12g}" if isinstance(value, (int, float)) else ""


#: Operation kind -> function(feature record, Context) -> 0.5.5 definition.
CONVERTERS: dict = {
    "fillet": fillet,
    "chamfer": chamfer,
    "shell": shell,
    "draft": draft,
    "offset": offset_faces,
    "thicken": thicken,
    "delete_faces": delete_faces,
    "split": split,
    "hole": hole,
    "thread": thread,
}
