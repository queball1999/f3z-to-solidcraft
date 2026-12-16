"""
Body-level, assembly and construction features of an IR 11 dump, as 0.5.5 defines them.

cadmpeg 0.5.5 built these definitions from Fusion's native parameter scope of
each feature rather than from a neutral operation: a Combine named its bodies
by native record, a pattern stayed ``unresolved`` with only the seed bodies it
could bind, and most other kinds (Move, WorkPlane, Component Insert, Canvas...)
were ``{"definition": "native", "kind": <scope kind>}`` with the scope's
parameter expressions and reference records. IR 11 still lists those native
scopes under ``native.f3d``, so the definitions are rebuilt from them, with the
IR 11 operation filling in what the scope lacks.
"""

from __future__ import annotations

import math
import re
import weakref
from collections import defaultdict

from .context import Context

#: The ``role`` of a construction operand group selecting bodies to move or delete.
BODY_GROUP_ROLE = 0x4 << 32
#: The ``role`` of a construction operand group selecting a pattern's seed bodies.
SEED_GROUP_ROLE = 0x8 << 32
#: The group roles whose members 0.5.5 binds to history-input bodies.
BINDABLE_GROUP_ROLES = (0x4 << 32, 0x5 << 32, 0x8 << 32)
#: A Fusion entity id ends in its record number, as in ``Sketch_9661``.
ENTITY_SUFFIX = re.compile(r"_(\d+)$")
#: Characters 0.5.5 percent-encodes in a key that goes inside another id.
KEY_ESCAPED = ":#%"
#: Characters IR 11 percent-encodes in a key that goes inside another id (whitespace too).
IR11_KEY_ESCAPED = ":#%@"
#: Stands for an index key nothing looks up.
UNINDEXED = object()

#: Scope kinds (as Fusion names them, localized spellings included) -> 0.5.5's pattern form.
PATTERN_FORMS = {
    "C-Pattern": "circular",
    "Circular Pattern": "circular",
    "Réseau C": "circular",
    "R-Pattern": "linear",
    "Rectangular Pattern": "linear",
    "Mirror": "mirror",
    "Symétrie miroir": "mirror",
}
#: IR 11 pattern layouts -> 0.5.5's pattern form, for a pattern without a native scope.
LAYOUT_FORMS = {
    "linear": "linear",
    "circular": "circular",
    "mirror": "mirror",
    "path": "curve_driven",
    "f3d:rectangular": "linear",
    "f3d:circular": "circular",
}
#: Scope kinds whose native fallback 0.5.5 wrote without the scope's parameters.
WITHOUT_PARAMETERS = {
    "Combine",
    "Draft",
    "Revolve",
    "Loft",
    "Sweep",
    "SurfacePatch",
    "SurfaceExtend",
    "SurfaceOffset",
    "SurfaceTrim",
    "BoundaryFill",
    "Split",
    "Scale",
    "Maßstab",
    "BaseFlange",
    "RemoveBody",
    "SurfaceStitch",
    "SplitFace",
    "DeleteFace",
    "SurfaceDeleteFace",
    "CopyPasteBodies",
    "CopyPaste",
    "Base Feature",
}
#: IR 11 Boolean operations -> 0.5.5's ``op``.
BOOLEAN_OPS = {"join": "join", "cut": "cut", "intersect": "intersect"}
#: A native primitive's operation -> 0.5.5's ``op``; unlike a Combine it may make a new body.
SOLID_OPS = {**BOOLEAN_OPS, "new_body": "new_body"}


def native_stream(native_id) -> str | None:
    """
    The stream a native record id belongs to, as 0.5.5 splits it.

    Args:
    - native_id: A native id such as ``f3d:<stream>:design-parameter-scope#123``.

    Returns:
    - Everything before its last colon; None for anything else.
    """
    if not isinstance(native_id, str) or ":" not in native_id:
        return None
    return native_id.rsplit(":", 1)[0]


def key_component(value: str, escaped: str = KEY_ESCAPED) -> str:
    """
    Escape a key that goes inside another id, as 0.5.5's ``identity_key_component`` does.

    Args:
    - value: The key.
    - escaped: The characters to encode besides whitespace; IR 11 also encodes ``@``.

    Returns:
    - It with those characters and whitespace percent-encoded.
    """
    out = []
    for character in value:
        if character in escaped or character.isspace():
            out.extend(f"%{byte:02X}" for byte in character.encode("utf-8"))
        else:
            out.append(character)
    return "".join(out)


class NativeIndex:
    """
    The native records of one dump that body-level definitions follow, indexed.

    Every index is keyed by stream as well, since a record index is only
    unique within its stream.
    """

    def __init__(self, ctx: Context):
        native = ctx.native if isinstance(ctx.native, dict) else {}
        self.scopes: dict = {}
        self.scope_at: dict = {}
        for scope in self.items(native, "design_parameter_scopes"):
            if isinstance(scope.get("id"), str):
                self.scopes[scope["id"]] = scope
            self.scope_at[key(scope, "record_index")] = scope
        self.owners = self.grouped(native, "design_parameter_owners", "scope_record_index")
        self.parameters = {key(item, "record_index"): item for item in self.items(native, "design_parameters")}
        self.groups = self.grouped(native, "design_construction_operand_groups", "scope_record_index")
        self.operands = self.grouped(native, "design_body_recipe_operands", "scope_record_index")
        self.bindings: dict = defaultdict(set)
        for binding in self.items(native, "design_body_bindings"):
            if isinstance(binding.get("body"), str):
                self.bindings[key(binding, "entity_suffix")].add(binding["body"])
        self.placements: dict = {}
        for placement in self.items(native, "design_sketch_placements"):
            self.placements.setdefault(key(placement, "entity_id"), placement)
        # An IR 11 sketch names the native placement it comes from, which is
        # sturdier than rebuilding its id: a sketch of an archive member's
        # stream has its member key in the id's namespace.
        sketches = ctx.design.get("sketches") if isinstance(ctx.design, dict) else None
        self.sketch_of_placement = {
            sketch["native_ref"]: sketch["id"]
            for sketch in (sketches if isinstance(sketches, list) else [])
            if isinstance(sketch, dict) and isinstance(sketch.get("native_ref"), str) and isinstance(sketch.get("id"), str)
        }

    @staticmethod
    def items(native: dict, key: str) -> list:
        """The dict records of one native arena; empty when it is missing or not a list."""
        records = native.get(key)
        return [item for item in records if isinstance(item, dict)] if isinstance(records, list) else []

    @classmethod
    def grouped(cls, native: dict, arena: str, field: str) -> dict:
        """The records of one native arena, listed by (stream, ``field``)."""
        out: dict = defaultdict(list)
        for item in cls.items(native, arena):
            out[key(item, field)].append(item)
        return out


def key(record: dict, field: str) -> tuple:
    """
    A native record's (stream, ``field``) index key.

    Args:
    - record: The native record.
    - field: The field that, within a stream, identifies what the record is indexed by.

    Returns:
    - ``(stream, value)``; a key nothing looks up when the value is not a plain
      scalar, so an odd record can never stop the dump from being indexed.
    """
    return at(native_stream(record.get("id")), record.get(field))


def at(stream, value) -> tuple:
    """
    The index key of ``value`` within ``stream``.

    Args:
    - stream: The native stream.
    - value: What the record is indexed by.

    Returns:
    - ``(stream, value)``; a key no index holds when the value is not a plain scalar.
    """
    return stream, value if isinstance(value, (str, int, float, bool, type(None))) else UNINDEXED


def named(table: dict, name):
    """``table[name]`` for a string ``name`` it holds; None for anything else."""
    return table.get(name) if isinstance(name, str) else None


#: Context -> its NativeIndex, so each dump is indexed once however many features it has.
_INDEXES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def native_index(ctx: Context) -> NativeIndex:
    """
    The native index of a dump, built on first use.

    Args:
    - ctx: The dump.

    Returns:
    - Its NativeIndex.
    """
    index = _INDEXES.get(ctx)
    if index is None:
        index = _INDEXES[ctx] = NativeIndex(ctx)
    return index


def dig(value, *keys):
    """
    Follow keys down nested dicts.

    Args:
    - value: Where to start.
    - keys: The keys, outermost first.

    Returns:
    - What the last key holds; None when a level is missing or not a dict.
    """
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def operation_value(feature: dict) -> dict:
    """The ``value`` of a feature's IR 11 operation; empty when it has none."""
    value = dig(feature, "definition", "operation", "value")
    return value if isinstance(value, dict) else {}


def operation_kind(feature: dict) -> str:
    """The ``kind`` of a feature's IR 11 operation; empty when it has none."""
    return str(dig(feature, "definition", "operation", "kind") or "")


def scope_of(feature: dict, ctx: Context) -> dict | None:
    """
    The native parameter scope a feature comes from.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump it comes from.

    Returns:
    - The scope its ``native_ref`` names; None for a timeline item that has none.
    """
    native_ref = feature.get("native_ref")
    return native_index(ctx).scopes.get(native_ref) if isinstance(native_ref, str) else None


def scope_kind(scope: dict) -> str:
    """
    A scope's kind as Fusion wrote it, which 0.5.5 kept verbatim.

    IR 11 turns localized kinds into the English ones and keeps Fusion's own
    spelling in ``source_kind``.

    Args:
    - scope: The native scope.

    Returns:
    - The kind, localized as in the file.
    """
    return str(scope.get("source_kind") or scope.get("kind") or "")


def picked_records(selection) -> list[int]:
    """
    The native record numbers an IR 11 selection picks, in order.

    Args:
    - selection: An IR 11 selection: ``{"at": ..., "picks": {"kind": "named", "value": [...]}}``.

    Returns:
    - Each pick's native integers, flattened; empty when the selection names none.
    """
    picks = (selection or {}).get("picks") if isinstance(selection, dict) else None
    if not isinstance(picks, dict) or not isinstance(picks.get("value"), list):
        return []
    out = []
    for pick in picks["value"]:
        native = dig(pick, "native", "value")
        if isinstance(native, dict) and native.get("kind") == "integers" and isinstance(native.get("value"), list):
            out += [number for number in native["value"] if isinstance(number, int)]
    return out


def native_parameters(scope: dict, index: NativeIndex) -> dict:
    """
    The expressions of a scope's parameters, as 0.5.5's native definitions list them.

    Args:
    - scope: The native scope.
    - index: The dump's native records.

    Returns:
    - Parameter name -> its expression, such as ``{"d38": "-slotDimension / 2"}``.
    """
    stream = native_stream(scope.get("id"))
    out = {}
    for owner in index.owners.get(at(stream, scope.get("record_index")), []):
        parameter = index.parameters.get(at(stream, owner.get("parameter_record_index")))
        if parameter and isinstance(parameter.get("name"), str) and isinstance(parameter.get("expression"), str):
            out[parameter["name"]] = parameter["expression"]
    return dict(sorted(out.items()))


def native_properties(scope: dict, index: NativeIndex, ctx: Context) -> dict:
    """
    A scope's reference records, and the sketch of its profile, as 0.5.5's native definitions list them.

    Args:
    - scope: The native scope.
    - index: The dump's native records.
    - ctx: The dump, whose sketches a profile must name.

    Returns:
    - ``{"reference:<i>": "<record>", ..., "profile": <sketch id>}``; the profile only
      when the scope has one and its sketch is in the dump.
    """
    members = scope.get("reference_members")
    out = {f"reference:{ordinal}": str(record) for ordinal, record in enumerate(members if isinstance(members, list) else [])}
    profile = scope.get("extrude_profile") or scope.get("base_flange_profile")
    if isinstance(profile, dict):
        sketch = profile_sketch(scope, profile, index, ctx)
        if sketch is not None:
            out["profile"] = sketch
    # 0.5.5 wrote a BTreeMap, so the keys come in string order.
    return dict(sorted(out.items()))


def profile_sketch(scope: dict, profile: dict, index: NativeIndex, ctx: Context) -> str | None:
    """
    The sketch a scope's profile lies in.

    Args:
    - scope: The native scope.
    - profile: Its ``extrude_profile`` or ``base_flange_profile``.
    - index: The dump's native records.
    - ctx: The dump.

    Returns:
    - The id of the IR 11 sketch record; None when the dump has no such sketch.
    """
    stream = native_stream(scope.get("id"))
    placement = index.placements.get(at(stream, profile.get("entity_id")))
    suffix = profile.get("entity_suffix")
    if placement is not None:
        sketch_id = named(index.sketch_of_placement, placement.get("id"))
        if sketch_id is not None:
            return sketch_id
        found = ENTITY_SUFFIX.search(str(placement.get("entity_id") or ""))
        suffix = placement.get("entity_suffix", int(found.group(1)) if found else suffix)
    if stream is None or suffix is None:
        return None
    # IR 11 spells a sketch id as its placement's escaped stream and entity suffix.
    sketch = f"f3d:model:sketch#{key_component(stream, IR11_KEY_ESCAPED)}@{suffix}"
    return sketch if sketch in ctx.sketches else None


def fallback_kind(feature: dict) -> str:
    """
    A kind for a feature with no native scope, from its IR 11 operation.

    Args:
    - feature: The IR 11 feature record.

    Returns:
    - The Fusion tag the operation carries (``NewComponent``, ``Canvas``...), else the operation's family.
    """
    value = operation_value(feature)
    tag = value.get("kind")
    if isinstance(tag, str) and tag:
        return tag.split(":", 1)[-1]
    item_kind = dig(value, "source_settings", "f3d:item_kind", "value", "value")
    if isinstance(item_kind, str) and item_kind:
        return item_kind
    family = value.get("family")
    return family if isinstance(family, str) and family else operation_kind(feature)


def native_definition(feature: dict, ctx: Context) -> dict:
    """
    A feature as 0.5.5 wrote one it had no neutral definition for.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump it comes from.

    Returns:
    - ``{"definition": "native", "kind": ..., "parameters": ..., "properties": ...}``,
      leaving out empty parameters and properties as 0.5.5 did.
    """
    scope = scope_of(feature, ctx)
    if scope is None:
        return {"definition": "native", "kind": fallback_kind(feature)}
    index = native_index(ctx)
    out: dict = {"definition": "native", "kind": scope_kind(scope)}
    if scope.get("kind") not in WITHOUT_PARAMETERS and scope_kind(scope) not in WITHOUT_PARAMETERS:
        parameters = native_parameters(scope, index)
        if parameters:
            out["parameters"] = parameters
    properties = native_properties(scope, index, ctx)
    if properties:
        out["properties"] = properties
    return out


def history_prefix(feature: dict, previous_state) -> str:
    """
    The shared part of 0.5.5's history-input ids for a feature's input state.

    Args:
    - feature: The IR 11 feature record.
    - previous_state: The history state the feature starts from.

    Returns:
    - ``<length>:<escaped feature key>:<state>``.
    """
    key = key_component(str(feature.get("id", "")).split("#", 1)[-1])
    return f"{len(key.encode('utf-8'))}:{key}:{previous_state}"


def historical(feature: dict, previous_state, slots: list, native) -> dict:
    """
    A body selection named by history-input slots, as 0.5.5 writes it.

    Args:
    - feature: The IR 11 feature record.
    - previous_state: The history state the slots belong to.
    - slots: The body slots, in order.
    - native: The native record or records the selection comes from.

    Returns:
    - A ``historical`` selection, or ``historical_set`` when ``native`` is a list.
    """
    prefix = history_prefix(feature, previous_state)
    value = {
        "state": f"f3d:history-input:state#{prefix}",
        "bodies": [f"f3d:history-input:body#{prefix}:{slot}" for slot in slots],
        "native": native,
    }
    return {"kind": "historical_set" if isinstance(native, list) else "historical", "value": value}


def scope_groups(scope: dict, index: NativeIndex, roles) -> list:
    """
    A scope's construction operand groups of some roles that have members.

    Args:
    - scope: The native scope.
    - index: The dump's native records.
    - roles: The roles wanted.

    Returns:
    - The groups, in file order.
    """
    stream = native_stream(scope.get("id"))
    groups = index.groups.get(at(stream, scope.get("record_index")), [])
    return [group for group in groups if group.get("role") in roles and isinstance(group.get("members"), list) and group["members"]]


def bind_group(feature: dict, scope: dict, group: dict, index: NativeIndex) -> dict:
    """
    A group of bodies, bound to history-input slots when its operands name them.

    0.5.5 binds each member of the group to the one body recipe operand that
    names it, and keeps the native group when any member has no body slot.

    Args:
    - feature: The IR 11 feature record.
    - scope: Its native scope.
    - group: A body group of the scope.
    - index: The dump's native records.

    Returns:
    - A ``historical`` selection, else ``{"kind": "native", "value": <group id>}``.
    """
    native = {"kind": "native", "value": group.get("id")}
    previous_state = scope.get("previous_history_state_id")
    if previous_state is None or group.get("role") not in BINDABLE_GROUP_ROLES:
        return native
    stream = native_stream(scope.get("id"))
    operands = index.operands.get(at(stream, scope.get("record_index")), [])
    slots: list = []
    for ordinal, member in enumerate(group.get("members") or []):
        matching = [
            operand
            for operand in operands
            if operand.get("group_record_index") == group.get("record_index")
            and operand.get("group_member_ordinal") == ordinal
            and operand.get("record_index") == member
        ]
        if len(matching) != 1 or matching[0].get("resolved_body_slot") is None:
            return native
        if matching[0]["resolved_body_slot"] not in slots:
            slots.append(matching[0]["resolved_body_slot"])
    return historical(feature, previous_state, slots, group.get("id"))


def reference_slot(scope: dict, record, index: NativeIndex):
    """
    The history-input body slot of one body a scope references directly.

    Args:
    - scope: The native scope.
    - record: The record number of the reference.
    - index: The dump's native records.

    Returns:
    - The slot of the one body recipe operand naming that reference; None when there is no such operand.
    """
    stream = native_stream(scope.get("id"))
    matching = [
        operand
        for operand in index.operands.get(at(stream, scope.get("record_index")), [])
        if operand.get("record_index") == record and operand.get("group_record_index") is None
    ]
    return matching[0].get("resolved_body_slot") if len(matching) == 1 else None


def combine(feature: dict, ctx: Context) -> dict:
    """
    A Combine, as 0.5.5's ``combine`` definition.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump it comes from.

    Returns:
    - ``{"definition": "combine", "target", "tools", "op", "keep_tools"}``; the native
      fallback when the operation names no tools or makes a new body.
    """
    scope = scope_of(feature, ctx)
    stream = native_stream((scope or {}).get("id") or feature.get("native_ref"))
    targets, tools, op, keep_tools = combine_inputs(feature, scope)
    if stream is None or not targets or not tools or op is None:
        return native_definition(feature, ctx)
    target_native = f"{stream}:design-record#{targets[0]}"
    tool_natives = [f"{stream}:design-record#{tool}" for tool in tools]
    out: dict = {
        "definition": "combine",
        "target": {"kind": "native", "value": target_native},
        "tools": {"kind": "native", "value": tool_natives[0]} if len(tool_natives) == 1 else {"kind": "native_set", "value": tool_natives},
        "op": op,
    }
    if keep_tools:
        out["keep_tools"] = True
    if scope is not None:
        bind_combine(feature, scope, out, targets[0], tools, tool_natives, native_index(ctx))
    return out


def combine_inputs(feature: dict, scope: dict | None) -> tuple[list, list, str | None, bool]:
    """
    A Combine's target and tool records, operation and whether it keeps its tools.

    0.5.5 read them off the native scope's combine operation, which IR 11
    still carries; the IR 11 operation's picks stand in when a scope lacks
    it (an ``unresolved`` Combine has no picks at all).

    Args:
    - feature: The IR 11 feature record.
    - scope: Its native scope, if any.

    Returns:
    - The target's record numbers (the first is the target), the tools'
      record numbers, the 0.5.5 ``op`` (None for a new body or an unknown
      one) and whether the tools are kept.
    """
    native = (scope or {}).get("combine_operation")
    if isinstance(native, dict):
        target = dig(native, "target", "record_index")
        tool_list = native.get("tools")
        tools = [dig(tool, "record_index") for tool in tool_list] if isinstance(tool_list, list) else []
        if isinstance(target, int) and tools and all(isinstance(tool, int) for tool in tools):
            # 0.5.5 read the operation byte one field early (where 0.7.8 finds
            # the keep-tools flag) and wrote join for every Combine; the real
            # operation is kept, and nothing downstream reads it.
            return [target], tools, named(BOOLEAN_OPS, native.get("operation")), native.get("keep_tools") is True
    value = operation_value(feature)
    op = named(BOOLEAN_OPS, dig(value, "op", "kind"))
    return picked_records(value.get("target")), picked_records(value.get("tools")), op, value.get("tools_after") == "kept"


def bind_combine(feature: dict, scope: dict, out: dict, target, tools: list, tool_natives: list, index: NativeIndex) -> None:
    """
    Name a Combine's bodies by history-input slots where the file binds them, as 0.5.5 did.

    0.5.5 found the target's slot from the ASM history; the body recipe
    operand of the target gives the same slot wherever the samples have both.

    Args:
    - feature: The IR 11 feature record.
    - scope: Its native scope.
    - out: The definition being built; its target and tools are replaced.
    - target: The target's record number.
    - tools: The tools' record numbers.
    - tool_natives: The tools' native ids.
    - index: The dump's native records.
    """
    previous_state = scope.get("previous_history_state_id")
    if scope.get("history_state_id") is None or previous_state is None:
        return
    target_slot = reference_slot(scope, target, index)
    if target_slot is None:
        return
    out["target"] = historical(feature, previous_state, [target_slot], out["target"]["value"])
    slots = [reference_slot(scope, tool, index) for tool in tools]
    if None not in slots and len(set(slots)) == len(slots):
        out["tools"] = historical(feature, previous_state, slots, tool_natives)


def pattern(feature: dict, ctx: Context) -> dict:
    """
    A rectangular or circular pattern or a mirror, as 0.5.5's ``pattern`` definition.

    0.5.5 resolved none of the samples' pattern layouts, so the pattern stays
    ``unresolved`` with its form; the seeds are the scope's seed bodies when
    it has one group of them.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump it comes from.

    Returns:
    - ``{"definition": "pattern", "seeds": [...], "pattern": {"kind": "unresolved", "form": ...}}``;
      the native fallback for a pattern family 0.5.5 had no form for (a path pattern).
    """
    scope = scope_of(feature, ctx)
    if scope is None:
        layout = operation_value(feature).get("layout")
        name = dig(layout, "value") if dig(layout, "kind") == "native" else dig(layout, "kind")
        form = LAYOUT_FORMS.get(name) if isinstance(name, str) else None
        return {"definition": "pattern", "seeds": [], "pattern": {"kind": "unresolved", **({"form": form} if form else {})}}
    form = PATTERN_FORMS.get(scope_kind(scope)) or PATTERN_FORMS.get(str(scope.get("kind")))
    if form is None:
        return native_definition(feature, ctx)
    groups = scope_groups(scope, native_index(ctx), (SEED_GROUP_ROLE,))
    seeds = [{"kind": "bodies", "value": bind_group(feature, scope, groups[0], native_index(ctx))}] if len(groups) == 1 else []
    return {"definition": "pattern", "seeds": seeds, "pattern": {"kind": "unresolved", "form": form}}


def delete_bodies(feature: dict, ctx: Context) -> dict:
    """
    A Remove (delete bodies), as 0.5.5's ``delete_body`` definition.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump it comes from.

    Returns:
    - ``{"definition": "delete_body", "bodies": ..., "mode": ...}``; the native
      fallback when the scope has not exactly one body group.
    """
    scope = scope_of(feature, ctx)
    groups = scope_groups(scope, native_index(ctx), (BODY_GROUP_ROLE,)) if scope is not None else []
    if len(groups) != 1:
        return native_definition(feature, ctx)
    retain = operation_value(feature).get("retain")
    mode = retain if retain in ("delete_selected", "keep_selected") else "delete_selected"
    return {"definition": "delete_body", "bodies": bind_group(feature, scope, groups[0], native_index(ctx)), "mode": mode}


def body_selection(scope: dict, suffixes: list, index: NativeIndex, fallback=None) -> dict:
    """
    Bodies a scope names by entity suffix, as 0.5.5's ``design_body_selection``.

    Args:
    - scope: The native scope; its id is the selection's native record.
    - suffixes: The bodies' entity suffixes.
    - index: The dump's native records.
    - fallback: Body ids to use when the suffixes do not each name one body.

    Returns:
    - A ``resolved`` selection, else ``{"kind": "native", "value": <scope id>}``.
    """
    stream = native_stream(scope.get("id"))
    bodies = []
    for suffix in suffixes:
        found = index.bindings.get(at(stream, suffix), set())
        if len(found) == 1:
            bodies.append(next(iter(found)))
    if suffixes and len(bodies) == len(suffixes):
        return {"kind": "resolved", "value": {"bodies": bodies, "native": scope.get("id")}}
    if fallback:
        return {"kind": "resolved", "value": {"bodies": list(fallback), "native": scope.get("id")}}
    return {"kind": "native", "value": scope.get("id")}


def pasted_bodies(feature: dict, ctx: Context) -> dict:
    """
    A Base Feature, or the CopyPasteBodies that owns one, as 0.5.5 defines it.

    IR 11 lists a CopyPasteBodies as the Base Feature it creates (``extract``,
    or ``stored`` for one whose source is gone); 0.5.5 listed the
    CopyPasteBodies itself as ``insert_bodies``.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump it comes from.

    Returns:
    - ``insert_bodies`` for a pasted body, ``base_feature`` for any other Base
      Feature, the native fallback for anything else.
    """
    scope = scope_of(feature, ctx)
    stored = operation_value(feature).get("bodies")
    stored = [body for body in stored if isinstance(body, str)] if isinstance(stored, list) else []
    if scope is None:
        if stored:
            return {"definition": "base_feature", "bodies": {"kind": "bodies", "value": stored}}
        return native_definition(feature, ctx)
    index = native_index(ctx)
    construction = scope.get("base_feature_construction")
    if scope.get("kind") != "Base Feature" or not isinstance(construction, dict):
        return native_definition(feature, ctx)
    suffixes = [item for item in construction.get("body_entity_suffixes") or [] if isinstance(item, int)]
    owner_kind = dig(construction, "owner_timeline_name", "kind", "value")
    if owner_kind != "CopyPasteBodies":
        return {"definition": "base_feature", "bodies": body_selection(scope, suffixes, index, stored)}
    owner = index.scope_at.get(at(native_stream(scope.get("id")), construction.get("owner_record")))
    pasted = (owner or {}).get("copy_paste_bodies_operation")
    if isinstance(pasted, dict):
        copied = [item for item in pasted.get("copied_body_entity_suffixes") or [] if isinstance(item, int)]
        return {"definition": "insert_bodies", "bodies": body_selection(owner, copied, index, stored)}
    return {"definition": "insert_bodies", "bodies": body_selection(scope, suffixes, index, stored)}


def copy_paste_bodies(feature: dict, scope: dict, ctx: Context) -> dict:
    """
    A CopyPasteBodies that IR 11 lists in its own right, as 0.5.5's ``insert_bodies``.

    Args:
    - feature: The IR 11 feature record.
    - scope: Its native scope.
    - ctx: The dump it comes from.

    Returns:
    - The pasted bodies; the native fallback when the scope's paste is not decoded.
    """
    pasted = scope.get("copy_paste_bodies_operation")
    if not isinstance(pasted, dict):
        return native_definition(feature, ctx)
    copied = [item for item in pasted.get("copied_body_entity_suffixes") or [] if isinstance(item, int)]
    return {"definition": "insert_bodies", "bodies": body_selection(scope, copied, native_index(ctx))}


def solid_definition(solid: dict) -> dict | None:
    """
    A box, cylinder, sphere or torus primitive's native construction, as 0.5.5 defines it.

    The native sizes are in centimetres and diameters; 0.5.5 wrote millimetres and radii.

    Args:
    - solid: The scope's ``solid_primitive``.

    Returns:
    - ``block``, ``primitive`` (a cylinder), ``sphere`` or ``torus``; None when a size or the operation is missing.
    """
    op = named(SOLID_OPS, solid.get("operation"))
    kind = solid.get("primitive")

    def number(name: str) -> float | None:
        value = solid.get(name)
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    if op is None:
        return None
    if kind == "box":
        sizes = [number(name) for name in ("length", "width", "height", "offset_x", "offset_y")]
        if None in sizes:
            return None
        length, width, height, offset_x, offset_y = sizes
        placement = [[1.0, 0.0, 0.0, offset_x * 10.0], [0.0, 1.0, 0.0, offset_y * 10.0], [0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 0.0, 1.0]]
        return {"definition": "block", "dimensions": [length * 10.0, width * 10.0, height * 10.0], "placement": placement, "op": op}
    if kind == "cylinder":
        height, diameter = number("height"), number("diameter")
        if height is None or diameter is None:
            return None
        return {"definition": "primitive", "solid": {"kind": "cylinder", "radius": diameter * 5.0, "height": height * 10.0, "angle": math.tau}, "op": op}
    frame = matrix(solid.get("transform"))
    if frame is None:
        return None
    center = {"x": frame[0][3] * 10.0, "y": frame[1][3] * 10.0, "z": frame[2][3] * 10.0}
    if kind == "sphere" and number("diameter") is not None:
        return {"definition": "sphere", "center": center, "radius": number("diameter") * 5.0, "op": op}
    major, minor = number("major_diameter"), number("minor_diameter")
    if kind == "torus" and major is not None and minor is not None:
        axis = {"x": frame[0][2], "y": frame[1][2], "z": frame[2][2]}
        return {"definition": "torus", "center": center, "axis": axis, "major_radius": major * 5.0, "minor_radius": minor * 5.0, "op": op}
    return None


def matrix(value) -> list | None:
    """A native 4x4 row-major matrix, or None when ``value`` is not one."""
    if isinstance(value, dict):
        # A located matrix keeps it under ``value``, beside its byte offset.
        value = value.get("value")
    if not isinstance(value, list) or len(value) != 4:
        return None
    if not all(isinstance(row, list) and len(row) == 4 and all(isinstance(x, (int, float)) for x in row) for row in value):
        return None
    return value


def primitive(feature: dict, ctx: Context) -> dict:
    """
    A box, cylinder, sphere or torus primitive, as 0.5.5 defines it.

    0.5.5 defined these from the native scope's primitive construction and
    left anything else native, whose two parameters the cylinder rebuild
    reads as height and diameter.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump it comes from.

    Returns:
    - The primitive's definition; the native fallback when the scope has no complete construction.
    """
    solid = (scope_of(feature, ctx) or {}).get("solid_primitive")
    definition = solid_definition(solid) if isinstance(solid, dict) else None
    return definition or native_definition(feature, ctx)


def unclaimed(feature: dict, ctx: Context) -> dict:
    """
    An operation kind no module claims, defined by its native scope as 0.5.5 left it.

    The other feature modules are asked first, at call time, since this
    module's table is merged last and would otherwise hide a converter they add.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump it comes from.

    Returns:
    - Their definition, else the one ``by_scope`` gives.
    """
    from . import feat_edges, feat_profiles

    for module in (feat_profiles, feat_edges):
        other = getattr(module, "CONVERTERS", {}).get(operation_kind(feature))
        if callable(other) and other is not unclaimed:
            return other(feature, ctx)
    return by_scope(feature, ctx)


def by_scope(feature: dict, ctx: Context) -> dict:
    """
    A feature IR 11 left native or unresolved, defined by the kind of its native scope.

    IR 11 keeps some kinds 0.5.5 did define, such as a Base Feature it could
    not tie to a body, as a ``native`` or ``unresolved`` operation.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump it comes from.

    Returns:
    - The definition for the scope's kind; the native fallback for any kind 0.5.5 left native.
    """
    scope = scope_of(feature, ctx) or {}
    kind = str(scope.get("kind") or "")
    if kind == "Base Feature":
        return pasted_bodies(feature, ctx)
    if isinstance(scope.get("solid_primitive"), dict):
        return primitive(feature, ctx)
    if kind == "Combine":
        return combine(feature, ctx)
    if kind == "CopyPasteBodies":
        return copy_paste_bodies(feature, scope, ctx)
    if kind in PATTERN_FORMS:
        return pattern(feature, ctx)
    if kind == "RemoveBody":
        return delete_bodies(feature, ctx)
    return native_definition(feature, ctx)


#: Operation kind -> function(feature record, Context) -> 0.5.5 definition.
CONVERTERS: dict = {
    "combine": combine,
    "pattern": pattern,
    "delete_bodies": delete_bodies,
    "extract": pasted_bodies,
    "stored": pasted_bodies,
    # 0.5.5 decoded none of these beyond the native scope: a Move's transform,
    # a WorkPlane's plane, a Component Insert's occurrence. The rebuild reads
    # a WorkPlane's plane off the next sketch and an insert's placement off
    # the occurrences, so the native form loses nothing it uses.
    "transform_bodies": native_definition,
    "datum": native_definition,
    "place": native_definition,
    "place_set": native_definition,
    "joint": native_definition,
    "rigid_group": native_definition,
    "component_pattern": native_definition,
    "mirror_components": native_definition,
    "template_instance": native_definition,
    "flex": native_definition,
    "graft": native_definition,
    "mesh": native_definition,
    "native": by_scope,
    "unresolved": by_scope,
    "primitive": primitive,
}
# Operation kinds 0.7.8 can emit that no module converts yet: 0.5.5 decoded
# none of them beyond the native scope.
for _kind in (
    "rib",
    "loft",
    "emboss",
    "dome",
    "decal",
    "move_faces",
    "replace_faces",
    "patch",
    "knit",
    "unsew",
    "unsew_faces",
    "extend",
    "implicit_sweep",
    "boundary_fill",
    "curve",
    "form",
    "sheet_metal",
    "material_removal",
):
    CONVERTERS.setdefault(_kind, unclaimed)
