"""The timeline of an IR 11 dump: its features, in 0.5.5's shape."""

from __future__ import annotations

import logging
import re
from collections import defaultdict

from .context import Context
from .definitions import convert
from .misc import dig

logger = logging.getLogger(__name__)

# The record number that ends an IR 11 feature or timeline-item id, as in ``...:Sketch1:178``.
TRAILING_NUMBER = re.compile(r":(\d+)$")
# The kinds 0.5.5 checks for a feature with no history state, which it reports
# as suppressed: a feature of these kinds that Fusion never evaluated.
STATEFUL_KINDS = {"Extrude", "Extrusion", "Extrusão", "Fillet", "Congé", "Abrundung", "Arredondamento", "Chamfer", "Chanfrein"}
# Timeline items with no parameter scope, by what IR 11 says they are.
ITEM_TAGS = {"f3d:NewComponent": "NewComponent", "f3d:Position": "Position"}


def features(cadir: dict) -> list:
    """
    Each timeline feature as 0.5.5 lists it.

    The ordinal is the entry's place in Fusion's timeline record, which also
    lists timeline groups: like 0.5.5, a group takes a number but gives no
    feature. Unlike 0.5.5, the entries that are no parameter scope (a new
    component, a captured position, an extrude cadmpeg cannot decode) are kept,
    so a timeline with no group is as long as ezf3d's, which the parameters are
    matched against. IR 11 records that are no timeline entry of their own (the
    base feature inside a copy-paste, the owner IR 11 makes up for a sketch
    outside the timeline) are left out, as 0.5.5 left them out, unless one
    stands in for an entry IR 11 otherwise does not list.

    Args:
    - cadir: cadmpeg 0.7's dump, parsed.

    Returns:
    - Records with ``id``, ``ordinal``, ``name``, ``suppressed``, ``source_tag``,
      ``dependencies``, ``native_ref``, ``definition`` (from ``definitions.convert``)
      and ``outputs``, in timeline order. ``outputs`` names the bodies a feature
      makes or changes as IR 11 numbers them (``f3d:brep:entity#2``), not as
      0.5.5 did; the rebuild only compares them with each other, to keep each
      Fusion body a body of its own.
    """
    ctx = Context(cadir)
    timeline = Timeline(ctx)
    placed = timeline.place([record for record in ctx.design.get("features") or [] if isinstance(record, dict) and isinstance(record.get("id"), str)])
    sketch_features = sketch_owners(placed)
    kept = {record["id"] for _, record, _ in placed}
    owners = parameter_owners(ctx)
    out = []
    for ordinal, record, scope in placed:
        feature = {"id": record["id"], "ordinal": ordinal}
        feature.update(labels(record, scope))
        feature["suppressed"] = suppressed(scope)
        dependencies = timeline.predecessors(scope, record["id"])
        dependencies += referenced_features(record, ctx, sketch_features, owners)
        # Only features of this timeline: IR 11 also lists records 0.5.5 does not.
        unique = list(dict.fromkeys(item for item in dependencies if item != record["id"] and item in kept))
        if unique:
            feature["dependencies"] = unique
        native_ref = (scope or {}).get("id") or native_ref_of(record)
        if native_ref:
            feature["native_ref"] = native_ref
        feature["definition"] = definition(record, ctx)
        outputs = [item for item in record.get("outputs") or [] if isinstance(item, str)]
        if outputs:
            feature["outputs"] = outputs
        out.append(feature)
    return out


def definition(record: dict, ctx: Context) -> dict:
    """
    A feature's definition in 0.5.5's shape, or none when it cannot be rewritten.

    ``definitions.convert`` lets an AttributeError through, and one bad
    feature must not stop the whole document: the rebuild skips a feature
    with an empty definition instead.

    Args:
    - record: The IR 11 feature.
    - ctx: The dump.

    Returns:
    - The definition; ``{}`` when the record has none or it cannot be read.
    """
    if not isinstance(record.get("definition"), dict):
        return {}
    try:
        return convert(record, ctx)
    except (AttributeError, KeyError, TypeError, ValueError, IndexError) as error:
        logger.error("Could not rewrite the IR 11 definition of %s: %r", record.get("id"), error)
        return {}


def stream_of(native_id) -> str:
    """
    The Fusion stream a native record belongs to.

    Args:
    - native_id: A native record id, as in ``f3d:<stream>:design-parameter-scope#45176``.

    Returns:
    - The id up to its last colon; empty for anything else.
    """
    return native_id.rsplit(":", 1)[0] if isinstance(native_id, str) and ":" in native_id else ""


def native_ref_of(record: dict) -> str | None:
    """
    The native record an IR 11 record names, when it names one by a string id.

    Args:
    - record: The IR 11 record.

    Returns:
    - Its ``native_ref``, or None.
    """
    native_ref = record.get("native_ref")
    return native_ref if isinstance(native_ref, str) else None


def trailing_number(text) -> int | None:
    """
    The record number at the end of an IR 11 id.

    Args:
    - text: The id.

    Returns:
    - The number after its last colon, or None.
    """
    match = TRAILING_NUMBER.search(text) if isinstance(text, str) else None
    return int(match.group(1)) if match else None


class Timeline:
    """
    Fusion's timeline record of one IR 11 dump, with the scopes its entries name.

    The record lists each entry by its record number, in timeline order; the
    parameter scope of a feature carries the same number.
    """

    def __init__(self, ctx: Context):
        native = ctx.native if isinstance(ctx.native, dict) else {}
        self.scopes = {item["id"]: item for item in native.get("design_parameter_scopes") or [] if isinstance(item, dict) and isinstance(item.get("id"), str)}
        self.new_components = {item["id"]: item for item in native.get("design_new_components") or [] if isinstance(item, dict) and isinstance(item.get("id"), str)}
        self.positions: dict[tuple[str, int], int] = {}
        timelines = [item for item in native.get("design_feature_timelines") or [] if isinstance(item, dict)]
        for record in sorted(timelines, key=lambda item: (stream_of(item.get("id")), item.get("source_ordinal") if isinstance(item.get("source_ordinal"), int) else 0)):
            stream = stream_of(record.get("id"))
            numbers = record.get("item_record_indices")
            for number in numbers if isinstance(numbers, list) else []:
                if isinstance(number, int):
                    self.positions.setdefault((stream, number), len(self.positions))
        self.members = container_order(ctx.design)
        self.naming_spaces = [item for item in native.get("design_component_naming_spaces") or [] if isinstance(item, dict)]
        self.by_state = self.states()
        # Scope id -> the id of the feature made from it, once the features are placed.
        self.feature_ids: dict = {}

    def entry(self, record: dict) -> tuple[int | None, dict | None]:
        """
        Where one IR 11 feature sits in the timeline record.

        Args:
        - record: The IR 11 feature.

        Returns:
        - Its position (None when it is no entry of its own) and the parameter scope
          0.5.5 made the feature from (None for an entry with no scope).
        """
        native_ref = native_ref_of(record)
        stream = stream_of(native_ref)
        scope = self.scopes.get(native_ref)
        if scope is not None:
            return self.positions.get((stream, scope.get("record_index"))), scope
        component = self.new_components.get(native_ref)
        if component is not None:
            return self.positions.get((stream, component.get("record_index"))), None
        # A timeline item with no record of its own names the timeline record and ends in its own number.
        return self.positions.get((stream, trailing_number(record.get("id")))), None

    def owner(self, scope: dict | None) -> tuple[int | None, dict | None]:
        """
        The timeline entry a scope inside another feature belongs to.

        IR 11 can list a copy-paste by the base feature it holds, whose own
        scope is no timeline entry; the base feature names its owner. When
        cadmpeg did not decode the owner's scope, the base feature's scope
        stands in for it, under the kind and number the base feature gives
        its owner.

        Args:
        - scope: The scope of a feature that is no timeline entry.

        Returns:
        - The owner's position and scope, or (None, None).
        """
        construction = (scope or {}).get("base_feature_construction") or {}
        number = construction.get("owner_record") if isinstance(construction, dict) else None
        stream = stream_of((scope or {}).get("id"))
        position = self.positions.get((stream, number))
        if position is None:
            return None, None
        owner = next((item for item in self.scopes.values() if item.get("record_index") == number and stream_of(item.get("id")) == stream), None)
        if owner is not None:
            return position, owner
        named = construction.get("owner_timeline_name")
        kind = dig(named, "kind", "value")
        if not isinstance(kind, str):
            return position, scope
        ordinal = dig(named, "ordinal", "value")
        return position, dict(scope, kind=kind, feature_ordinal=ordinal if isinstance(ordinal, int) else None)

    def place(self, records: list) -> list:
        """
        Number the IR 11 features as 0.5.5 numbered them.

        Args:
        - records: The IR 11 features.

        Returns:
        - (ordinal, record, scope) for each feature kept, in timeline order.
        """
        if not self.positions:
            # No timeline record: IR 11's own ordered container is the order.
            ranked = sorted(records, key=lambda item: self.members.get(item["id"], len(self.members)))
            placed = [(ordinal, record, self.scopes.get(native_ref_of(record))) for ordinal, record in enumerate(ranked)]
            self.feature_ids = {scope["id"]: record["id"] for _, record, scope in placed if scope is not None}
            return placed
        taken: dict[int, tuple[dict, dict | None]] = {}
        inner = []
        for record in records:
            position, scope = self.entry(record)
            if position is None:
                inner.append((record, scope))
            elif position not in taken:
                taken[position] = (record, scope)
        for record, scope in inner:
            position, owner = self.owner(scope)
            if position is not None and position not in taken:
                taken[position] = (record, owner)
        self.feature_ids = {scope["id"]: record["id"] for record, scope in taken.values() if scope is not None}
        return [(position, *taken[position]) for position in sorted(taken)]

    def states(self) -> dict:
        """
        Index the scopes by the history state they leave behind.

        Returns:
        - (stream, component, state) -> the scopes that end in that state.
        """
        out = defaultdict(list)
        for scope in self.scopes.values():
            state = scope.get("history_state_id")
            if state is not None:
                out[(stream_of(scope.get("id")), self.component(scope), state)].append(scope)
        return out

    def component(self, scope: dict) -> int | None:
        """
        The component whose history a scope belongs to.

        Fusion numbers history states per component: a scope belongs to the
        last component created before it.

        Args:
        - scope: The scope.

        Returns:
        - The component's record number; None when the stream records no component.
        """
        stream = stream_of(scope.get("id"))
        number = scope.get("record_index") if isinstance(scope.get("record_index"), int) else 0
        starts = [item.get("component_record_index") for item in self.naming_spaces if stream_of(item.get("id")) == stream]
        earlier = [start for start in starts if isinstance(start, int) and start <= number]
        return max(earlier) if earlier else None

    def predecessors(self, scope: dict | None, feature_id: str) -> list:
        """
        The feature whose result this one starts from, as 0.5.5 found it.

        The scope's previous history state is the state another scope ends in;
        scopes that are no timeline feature are passed through.

        Args:
        - scope: The feature's scope.
        - feature_id: The feature's own id, which is never its own predecessor.

        Returns:
        - That feature's id, alone in a list; empty when there is none or it is ambiguous.
        """
        if scope is None or scope.get("previous_history_state_id") is None:
            return []
        state, seen = scope["previous_history_state_id"], set()
        key = (stream_of(scope.get("id")), self.component(scope))
        while True:
            candidates = self.by_state.get((*key, state)) or []
            if len(candidates) != 1:
                return []
            candidate = candidates[0]
            if candidate is scope or candidate.get("id") in seen:
                return []
            feature = self.feature_ids.get(candidate.get("id"))
            if feature is not None:
                return [feature] if feature != feature_id else []
            seen.add(candidate.get("id"))
            previous = candidate.get("previous_history_state_id")
            if previous is None or previous == candidate.get("history_state_id"):
                return []
            state = previous


def container_order(design) -> dict:
    """
    IR 11's own timeline order: the members of its ordered timeline containers, groups opened.

    Args:
    - design: The dump's ``design`` section; anything else counts as empty.

    Returns:
    - Feature id -> its place.
    """
    order: dict = {}

    def walk(members) -> None:
        for member in members if isinstance(members, list) else []:
            if not isinstance(member, dict):
                continue
            value = member.get("value")
            if member.get("kind") == "feature" and isinstance(value, str):
                order.setdefault(value, len(order))
            elif isinstance(value, dict):
                walk(value.get("members"))

    containers = design.get("containers") if isinstance(design, dict) else None
    for container in containers if isinstance(containers, list) else []:
        if isinstance(container, dict) and isinstance(container.get("value"), dict):
            walk(container["value"].get("members"))
    return order


def labels(record: dict, scope: dict | None) -> dict:
    """
    A feature's name and source tag, as 0.5.5 wrote them.

    0.5.5 named a feature by its kind and its number among features of that
    kind (``Sketch 1``), never by the name a user gave it, and tagged it with
    Fusion's own kind, which the rebuild dispatches on.

    Args:
    - record: The IR 11 feature.
    - scope: The parameter scope it comes from, if any.

    Returns:
    - ``{"name", "source_tag"}``, either left out when there is nothing to give.
    """
    out: dict = {}
    if scope is not None and isinstance(scope.get("kind"), str) and scope["kind"]:
        out["name"] = f"{scope['kind']} {scope.get('feature_ordinal')}" if scope.get("feature_ordinal") is not None else scope["kind"]
        out["source_tag"] = scope["kind"]
        return out
    operation = dig(record, "definition", "operation")
    operation = operation if isinstance(operation, dict) else {}
    value = operation.get("value") if isinstance(operation.get("value"), dict) else {}
    item_kind = dig(value, "source_settings", "f3d:item_kind", "value")
    item_kind = item_kind if isinstance(item_kind, dict) else {}
    tag = (ITEM_TAGS.get(value["kind"]) if isinstance(value.get("kind"), str) else None) or (item_kind.get("value") if isinstance(item_kind.get("value"), str) else None)
    if operation.get("kind") == "unresolved":
        # An entry cadmpeg could not decode: no tag, so the rebuild skips it rather than misreading it.
        family = value.get("family")
        out["name"] = f"{str(family).replace('_', ' ').capitalize()} (not decoded)" if family else record.get("name") or "Not decoded"
        return out
    if tag:
        out["source_tag"] = tag
    if record.get("name") or tag:
        out["name"] = record.get("name") or tag
    return out


def suppressed(scope: dict | None) -> bool:
    """
    Whether 0.5.5 reported a feature suppressed.

    0.5.5 called an extrude, fillet or chamfer suppressed when its scope holds
    no history state, so Fusion never evaluated it, and every other feature
    not suppressed, whatever Fusion's own flag says. Nothing reads the field;
    it follows 0.5.5 so the two dumps read alike.

    Args:
    - scope: The feature's parameter scope, if any.

    Returns:
    - True when 0.5.5 would call the feature suppressed.
    """
    if scope is None or not isinstance(scope.get("kind"), str) or scope["kind"] not in STATEFUL_KINDS:
        return False
    return scope.get("history_state_id") is None and scope.get("previous_history_state_id") is None


def sketch_owners(placed: list) -> dict:
    """
    The feature that makes each sketch.

    Args:
    - placed: (ordinal, record, scope) for each kept feature.

    Returns:
    - Sketch id -> the id of the feature whose operation is that sketch.
    """
    out = {}
    for _, record, _ in placed:
        operation = dig(record, "definition", "operation")
        operation = operation if isinstance(operation, dict) else {}
        if operation.get("kind") == "sketch" and isinstance(operation.get("value"), str):
            out.setdefault(operation["value"], record["id"])
    return out


def parameter_owners(ctx: Context) -> dict:
    """
    The feature that owns each parameter.

    Args:
    - ctx: The dump.

    Returns:
    - Parameter id -> owning feature id.
    """
    out = {}
    for parameter_id, record in ctx.parameters.items():
        owner = record.get("owner") or {}
        if isinstance(owner, dict) and owner.get("kind") == "feature" and isinstance(owner.get("value"), str):
            out[parameter_id] = owner["value"]
    return out


def referenced_features(record: dict, ctx: Context, sketch_features: dict, owners: dict) -> list:
    """
    The features a feature's definition and parameters refer to.

    0.5.5 added a feature's profile and path sketches, pattern seeds and datum
    inputs to its dependencies, and the owners of the parameters its own
    parameters' expressions name; the rebuild falls back on them to find a
    feature's sketch.

    Args:
    - record: The IR 11 feature.
    - ctx: The dump.
    - sketch_features: Sketch id -> the feature that makes it.
    - owners: Parameter id -> owning feature id.

    Returns:
    - Feature ids, in the order first met.
    """
    found: list = []
    operation = dig(record, "definition", "operation")
    operation = operation if isinstance(operation, dict) else {}
    if operation.get("kind") != "sketch":
        collect_references(operation.get("value"), ctx, sketch_features, found)
    for parameter_id, owner in owners.items():
        if owner != record.get("id"):
            continue
        neutral = dig(ctx.parameters[parameter_id], "definition", "value", "value")
        for reference in (neutral.get("refs") or []) if isinstance(neutral, dict) else []:
            value = dig(reference, "target", "value")
            if dig(reference, "target", "kind") == "parameter" and isinstance(value, str) and owners.get(value):
                found.append(owners[value])
    return found


def collect_references(node, ctx: Context, sketch_features: dict, found: list) -> None:
    """
    Gather the feature and sketch ids anywhere inside an operand tree.

    Args:
    - node: Part of an IR 11 operation.
    - ctx: The dump, to tell feature ids apart.
    - sketch_features: Sketch id -> the feature that makes it.
    - found: Feature ids, added to in place.
    """
    if isinstance(node, str):
        if node in ctx.features:
            found.append(node)
        elif node in sketch_features:
            found.append(sketch_features[node])
        elif node in ctx.sketch_entities:
            sketch = ctx.sketch_entities[node].get("sketch")
            if sketch in sketch_features:
                found.append(sketch_features[sketch])
    elif isinstance(node, dict):
        for value in node.values():
            collect_references(value, ctx, sketch_features, found)
    elif isinstance(node, list):
        for value in node:
            collect_references(value, ctx, sketch_features, found)
