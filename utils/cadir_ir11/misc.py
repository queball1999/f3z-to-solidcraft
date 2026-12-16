"""Surfaces, occurrences, parameters and native arenas of an IR 11 dump."""

from __future__ import annotations

import re

# A Fusion entity id ends in its record number, as in ``Sketch_9661``.
ENTITY_SUFFIX = re.compile(r"_(\d+)$")
# A reference to the i-th entry of an IR 11 expression's ``refs``.
EXPRESSION_REF = re.compile(r"\$(\d+)")
# A literal with its unit in brackets, as IR 11 writes ``90[deg]``.
BRACKETED_UNIT = re.compile(r"\[([^\]]+)\]")
IDENTITY = ([1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 0.0, 1.0])
IDENTITY_ROW = IDENTITY[3]
# An edge operand's recipe context names the face boundaries IR 11 lists apart, in ``asm_face_boundaries``.
BOUNDARY_ID_SUFFIX = "_face_boundary_ids"


def records(section, key: str) -> list:
    """
    The records an IR 11 section lists under a key.

    Args:
    - section: A section of the dump, such as ``design``; anything else counts as empty.
    - key: The record list's name.

    Returns:
    - The dict records under it; an empty list when there are none.
    """
    items = section.get(key) if isinstance(section, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def dig(node, *keys):
    """
    Follow nested keys through dicts, stopping at anything else.

    Args:
    - node: Where to start.
    - keys: The keys, outermost first.

    Returns:
    - The value at the end, or None when a step is missing or not a dict.
    """
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def arenas(cadir: dict) -> dict:
    """
    The native Fusion records, as 0.5.5 lists them under ``native.f3d.arenas``.

    IR 11 keeps them straight under ``native.f3d``, no longer writes a sketch
    placement's ``entity_suffix``, which ``sketch_frame`` looks sketches up by,
    and lists the face boundaries an edge operand's recipe contexts held in an
    arena of their own, ``asm_face_boundaries``. ``collect_edges`` walks the
    boundaries where 0.5.5 put them, so they go back inline and the separate
    arena, which also lists boundaries no operand names, is left out.

    Args:
    - cadir: cadmpeg 0.7's dump, parsed.

    Returns:
    - Arena name -> records.
    """
    native = dig(cadir, "native", "f3d") or {}
    out = dict(native) if isinstance(native, dict) else {}
    boundaries = {item.get("id"): item for item in records(native, "asm_face_boundaries")}
    out.pop("asm_face_boundaries", None)
    placements = [sketch_placement(item) for item in records(native, "design_sketch_placements")]
    # read_sketches keys every placement by its suffix and reads its matrix: one without either would stop the whole document.
    out["design_sketch_placements"] = [item for item in placements if isinstance(item.get("entity_suffix"), int) and isinstance(item.get("transform"), list)]
    if "design_edge_operands" in native:
        out["design_edge_operands"] = [edge_operand(item, boundaries) for item in records(native, "design_edge_operands")]
    return out


def edge_operand(record: dict, boundaries: dict) -> dict:
    """
    One edge operand with its recipe contexts' face boundaries inline, as 0.5.5 wrote them.

    Args:
    - record: The IR 11 native edge operand.
    - boundaries: Face boundary id -> its ``asm_face_boundaries`` record.

    Returns:
    - A copy in which each ``<role>_face_boundary_ids`` list is ``<role>_face_boundaries``.
    """
    contexts = record.get("recipe_reference_contexts")
    if not isinstance(contexts, list):
        return record
    out = dict(record)
    out["recipe_reference_contexts"] = [reference_context(item, boundaries) if isinstance(item, dict) else item for item in contexts]
    return out


def reference_context(context: dict, boundaries: dict) -> dict:
    """
    One recipe reference context with its face boundaries inline.

    Args:
    - context: The IR 11 context.
    - boundaries: Face boundary id -> its ``asm_face_boundaries`` record.

    Returns:
    - A copy with ``{"face_slot", "loops"}`` boundaries in place of their ids; an id
      that names no boundary is left out.
    """
    out = {}
    for key, value in context.items():
        if not key.endswith(BOUNDARY_ID_SUFFIX) or not isinstance(value, list):
            out[key] = value
            continue
        resolved = [boundaries[item] for item in value if isinstance(item, str) and item in boundaries]
        out[key[: -len(BOUNDARY_ID_SUFFIX)] + "_face_boundaries"] = [{"face_slot": item.get("face_slot"), "loops": item.get("loops") or []} for item in resolved]
    return out


def sketch_placement(record: dict) -> dict:
    """
    One sketch placement with the ``entity_suffix`` 0.5.5 gave it.

    Args:
    - record: The IR 11 native placement record.

    Returns:
    - A copy carrying ``entity_suffix``, the number ending its ``entity_id``, when it has one.
    """
    out = dict(record)
    match = ENTITY_SUFFIX.search(str(record.get("entity_id") or ""))
    if "entity_suffix" not in out and match:
        out["entity_suffix"] = int(match.group(1))
    return out


def surfaces(cadir: dict) -> list:
    """
    The finished solid's surfaces, as 0.5.5 lists them.

    Args:
    - cadir: cadmpeg 0.7's dump, parsed.

    Returns:
    - ``{"id", "geometry"}`` records with 0.5.5's flat geometry (millimetres, radians, as in both versions).
    """
    out = []
    for record in records(cadir.get("geometry"), "surfaces"):
        geometry = surface_geometry(record.get("geometry"))
        if geometry is not None:
            out.append({"id": record.get("id"), "geometry": geometry})
    return out


def surface_geometry(geometry) -> dict | None:
    """
    Flatten an IR 11 surface geometry into 0.5.5's.

    IR 11 wraps the shape as ``{"kind": "solved", "value": {...}}``, which is
    0.5.5's own record. A procedural carrier stays procedural, as 0.5.5 wrote
    it, even when IR 11 keeps a solved cache: 0.5.5 never offered that shape
    to the converter, so reading it would change which turn axes it sees.

    Args:
    - geometry: The IR 11 ``geometry`` value.

    Returns:
    - The 0.5.5 geometry dict, or None for a shape that is not one.
    """
    if not isinstance(geometry, dict):
        return None
    kind, value = geometry.get("kind"), geometry.get("value")
    if kind == "solved" and isinstance(value, dict):
        return dict(value) if turnable(value) else None
    if kind == "procedural" and isinstance(value, dict):
        return {"kind": "procedural", "construction": value.get("construction")}
    return None


def turnable(geometry: dict) -> bool:
    """
    Tell whether read_cylinders can read a surface it looks at.

    read_cylinders indexes a cylinder's origin, axis and radius, and the origin
    and axis of a cone or torus that has them, without checking them; one bad
    record would stop the whole document, so it is left out instead.

    Args:
    - geometry: The flat 0.5.5 geometry.

    Returns:
    - False for a cylinder, cone or torus whose fields are not numbers.
    """
    kind = geometry.get("kind")
    if kind not in ("cylinder", "cone", "torus"):
        return True
    fields = [geometry.get(key) for key in ("origin", "axis") if kind == "cylinder" or key in geometry]
    if not all(isinstance(field, dict) and all(is_number(field.get(axis)) for axis in "xyz") for field in fields):
        return False
    return kind != "cylinder" or is_number(geometry.get("radius"))


def is_number(value) -> bool:
    """Whether a value is a JSON number (not a boolean)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def occurrences(cadir: dict) -> list:
    """
    The occurrences of the documents the design inserts, as 0.5.5 lists them.

    0.5.5 listed only the occurrences of external documents; read_placements
    pairs them, in order, with the Component Insert features, so they are
    numbered in the timeline order of the features that place them. IR 11
    points each at a product definition holding the document's path, and gives
    the placement as three rows in millimetres where 0.5.5 had four, in the
    frame of the component that holds it: an occurrence inside another is
    carried into the design's frame, as read_placements places it there.

    Args:
    - cadir: cadmpeg 0.7's dump, parsed.

    Returns:
    - ``{"id", "prototype": {"scope", "document": {"path", "resolution"}}, "parent",
      "ordinal", "transform" (4x4, millimetres), "prototype_transform", "scale", "native_ref"}`` records.
    """
    model = cadir.get("model") or {}
    definitions = {item.get("id"): item for item in records(model, "product_definitions") if isinstance(item.get("id"), str)}
    listed = [item for item in records(model, "occurrences") if isinstance(item.get("id"), str)]
    external = []
    for record in listed:
        prototype = record.get("prototype")
        storage = dig(definitions.get(prototype) if isinstance(prototype, str) else None, "storage") or {}
        if isinstance(storage, dict) and storage.get("kind") == "external" and isinstance(storage.get("path"), str) and storage["path"]:
            external.append((record, storage["path"]))
    rank = placing_order(cadir)
    external.sort(key=lambda pair: rank.get(pair[0]["id"], len(rank)))
    frames = Frames(definitions, listed)
    out = []
    for record, path in external:
        occurrence = {
            "id": record["id"],
            "prototype": {"scope": "external", "document": {"path": path, "resolution": "unresolved"}},
            "parent": {"kind": "root"},
            "ordinal": len(out),
            "prototype_transform": [list(row) for row in IDENTITY],
            "scale": [1.0, 1.0, 1.0],
        }
        transform = frames.world(record)
        if transform is not None:
            occurrence["transform"] = transform
        if record.get("native_ref"):
            occurrence["native_ref"] = record["native_ref"]
        out.append(occurrence)
    return out


def placing_order(cadir: dict) -> dict:
    """
    Rank occurrences by the timeline place of the feature that places each.

    Args:
    - cadir: cadmpeg 0.7's dump, parsed.

    Returns:
    - Occurrence id -> rank; an occurrence no feature places is not listed.
    """
    from .timeline import container_order

    features = records(cadir.get("design"), "features")
    order = container_order(cadir.get("design"))
    ranked = sorted(enumerate(features), key=lambda pair: (order.get(pair[1].get("id"), len(order)) if isinstance(pair[1].get("id"), str) else len(order), pair[0]))
    out: dict = {}
    for _, feature in ranked:
        operation = dig(feature, "definition", "operation") or {}
        occurrence = dig(operation, "value", "occurrence") if isinstance(operation, dict) and operation.get("kind") == "place" else None
        if isinstance(occurrence, str):
            out.setdefault(occurrence, len(out))
    return out


class Frames:
    """
    Carry occurrence placements into the design's frame.

    An IR 11 occurrence is placed in the frame of the product definition that
    lists it; when that definition is a component placed once by another
    occurrence, that occurrence's placement comes first.
    """

    def __init__(self, definitions: dict, listed: list):
        # Occurrence id -> the embedded component definition that lists it; the
        # design's own definition lists the occurrences already in its frame.
        self.holder: dict = {}
        for definition in definitions.values():
            storage = dig(definition, "storage", "kind")
            for child in definition.get("occurrences") or [] if isinstance(definition.get("occurrences"), list) else []:
                if isinstance(child, str) and storage == "embedded":
                    self.holder.setdefault(child, definition.get("id"))
        self.placers: dict = {}
        for item in listed:
            if isinstance(item.get("prototype"), str):
                self.placers.setdefault(item["prototype"], []).append(item)

    def world(self, record: dict, seen: frozenset = frozenset()) -> list | None:
        """
        An occurrence's placement in the design's frame.

        Args:
        - record: The IR 11 occurrence.
        - seen: The occurrences already on the way up, against a cycle.

        Returns:
        - The 4x4 rows (millimetres), or None when the occurrence states no usable placement.
        """
        own = square(record.get("transform"))
        if own is None:
            return None
        placers = self.placers.get(self.holder.get(record["id"])) or []
        # A component placed more than once gives no single frame: its own placement is kept.
        if len(placers) != 1 or placers[0]["id"] in seen or placers[0]["id"] == record["id"]:
            return own
        outer = self.world(placers[0], seen | {record["id"]})
        return own if outer is None else multiply(outer, own)


def multiply(left: list, right: list) -> list:
    """
    The product of two 4x4 matrices.

    Args:
    - left: The outer placement.
    - right: The inner one.

    Returns:
    - left x right, as rows.
    """
    return [[sum(left[i][k] * right[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def square(rows) -> list | None:
    """
    Complete an affine matrix to 4x4.

    Args:
    - rows: Three (or already four) rows of four numbers.

    Returns:
    - The 4x4 rows, or None when they are not such a matrix (read_placements
      would otherwise fail on the whole document).
    """
    if not isinstance(rows, list) or len(rows) not in (3, 4):
        return None
    if not all(isinstance(row, list) and len(row) == 4 and all(is_number(value) for value in row) for row in rows):
        return None
    return [[float(value) for value in row] for row in rows[:3]] + [[float(value) for value in rows[3]] if len(rows) == 4 else list(IDENTITY_ROW)]


def parameters(cadir: dict) -> list:
    """
    The design's feature parameters, in 0.5.5's shape.

    The converter takes its parameters from ezf3d, so this is for completeness;
    0.5.5 listed only parameters a feature owns.

    Args:
    - cadir: cadmpeg 0.7's dump, parsed.

    Returns:
    - ``{"id", "owner", "ordinal", "name", "expression", "value", "properties", "native_ref"}`` records.
    """
    design = cadir.get("design") or {}
    listed = records(design, "parameters")
    names = {item.get("id"): item.get("name") for item in listed if isinstance(item.get("id"), str)}
    out = []
    for record in listed:
        owner = record.get("owner") or {}
        if not isinstance(owner, dict) or owner.get("kind") != "feature":
            continue
        parameter = {"id": record.get("id"), "owner": owner.get("value"), "ordinal": record.get("position", 0), "name": record.get("name")}
        expression = parameter_expression(record.get("definition"), names)
        if expression is not None:
            parameter["expression"] = expression
        value = parameter_value(record)
        if value is not None:
            parameter["value"] = value
        role = dig(record, "source_settings", "f3d:role", "value", "value")
        parameter["properties"] = {"source_kind": role} if isinstance(role, str) else {}
        if record.get("native_ref"):
            parameter["native_ref"] = record["native_ref"]
        out.append(parameter)
    return out


def parameter_expression(definition, names: dict) -> str | None:
    """
    The expression text of an IR 11 parameter, written as Fusion shows it.

    Args:
    - definition: The parameter's ``definition``.
    - names: Parameter id -> name, for the parameters an expression refers to.

    Returns:
    - The expression, with ``$i`` replaced by the name it refers to and ``7[mm]`` written ``7 mm``; None without one.
    """
    neutral = dig(definition, "value", "value")
    text = neutral.get("text") if isinstance(neutral, dict) else None
    if not isinstance(text, str):
        return None
    refs = neutral.get("refs") if isinstance(neutral.get("refs"), list) else []

    def name(match: re.Match) -> str:
        index = int(match.group(1))
        target = dig(refs[index], "target", "value") if index < len(refs) else None
        return (names.get(target) if isinstance(target, str) else None) or match.group(0)

    return BRACKETED_UNIT.sub(r" \1", EXPRESSION_REF.sub(name, text))


def parameter_value(record: dict) -> dict | None:
    """
    An IR 11 parameter's value as 0.5.5 typed it.

    Args:
    - record: The IR 11 parameter.

    Returns:
    - ``{"kind": "length" | "angle" | "real", "value": number}`` (millimetres, radians), or None.
    """
    value = record.get("value") or {}
    number = value.get("value") if isinstance(value, dict) else None
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        return None
    kind = record.get("kind") or {}
    dimensions = (kind.get("value") or {}) if isinstance(kind, dict) and kind.get("kind") == "quantity" else {}
    dimensions = dimensions if isinstance(dimensions, dict) else {}
    others = sum(abs(v) for k, v in dimensions.items() if k not in ("length", "angle") and isinstance(v, (int, float)))
    if dimensions.get("length") == 1 and not dimensions.get("angle") and not others:
        return {"kind": "length", "value": float(number)}
    if dimensions.get("angle") == 1 and not dimensions.get("length") and not others:
        return {"kind": "angle", "value": float(number)}
    return {"kind": "real", "value": float(number)}
