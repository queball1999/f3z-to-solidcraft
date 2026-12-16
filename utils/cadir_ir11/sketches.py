"""
Sketches, sketch entities and sketch constraints of an IR 11 dump, in 0.5.5's shape.

IR 11 keeps each entity's curve under a free or defined ``definition``, each
constraint as a ``relation`` between operands, and no profiles (its ``loops``
are empty). cadmpeg 0.5.5 wrote each entity's solved ``geometry``, each
constraint as a ``definition`` shaped by its kind, and each sketch's closed
chains of curves as ``profiles``, found by a loop search over the curve ends.
That search is ported here as it is, so a profile index means what it meant
to 0.5.5 and the features that pick profiles by index can be rewritten.

IR 11's own id strings are kept everywhere; 0.5.5's spelling of them is only
used to sort, as 0.5.5 sorted its records and profiles by id.
"""

from __future__ import annotations

import itertools
import logging
import math
import re
from urllib.parse import quote

from .context import Context

logger = logging.getLogger(__name__)

#: 0.5.5's linear tolerance (mm), within which it joined curve ends into loops (IR 11 states 1e-5).
LINEAR_TOLERANCE = 1e-6
#: Two loci closer than this (mm) are one point, as 0.5.5 matched a coincidence's loci and a midpoint.
LOCUS_TOLERANCE = 1e-9
#: Two directions this close are one ray, in 0.5.5's search for a tangent nested loop.
RAY_TOLERANCE = 1e-10
#: A depth (mm) off the sketch plane beyond which 0.5.5 took a sketch point to be spatial.
DEPTH_TOLERANCE = 1e-9
#: Curve kinds 0.5.5 could not place in a planar sketch: it made a sketch holding
#: one a spatial sketch, which the converter does not read, so such a sketch is left out.
SPATIAL_KINDS = {"ellipse", "parabola", "hyperbola", "spatial"}
#: Curve kinds a profile can be made of, as in 0.5.5.
CURVE_KINDS = {"line", "arc", "circle", "ellipse", "nurbs"}
#: Errors a malformed record can raise; the record is then left out.
RECORD_ERRORS = (KeyError, TypeError, ValueError, IndexError, AttributeError, ZeroDivisionError, OverflowError)
#: Native sketch curve kinds 0.5.5 did not decode, so it listed no entity for them.
UNDECODED_NATIVE_KINDS = {"conic"}


def records(cadir: dict) -> dict:
    """
    Rewrite the planar sketches of an IR 11 dump.

    Args:
    - cadir: cadmpeg 0.7's dump, parsed.

    Returns:
    - ``sketches``, ``sketch_entities`` and ``sketch_constraints`` as 0.5.5 lists them.
    """
    empty: dict = {"sketches": [], "sketch_entities": [], "sketch_constraints": []}
    try:
        ctx = Context(cadir)
    except RECORD_ERRORS as error:
        logger.error("Could not read the IR 11 design: %r", error)
        return empty
    design = ctx.design if isinstance(ctx.design, dict) else {}
    native = ctx.native if isinstance(ctx.native, dict) else {}
    undecoded = undecoded_curves(listed(native, "sketch_curve_identities"))
    by_sketch: dict[str, list[dict]] = {}
    for entity in listed(design, "sketch_entities"):
        if not isinstance(entity, dict) or not isinstance(entity.get("sketch"), str):
            continue
        if isinstance(entity.get("native_ref"), str) and entity["native_ref"] in undecoded:
            # 0.5.5 had no curve for a conic; the converter redraws it from its
            # apex point (conic_guesses), which an IR 11 spline would hide.
            logger.info("IR 11 sketch entity %s is a %s, which cadmpeg 0.5.5 left out; left out", entity.get("id"), undecoded[entity["native_ref"]])
            continue
        by_sketch.setdefault(entity["sketch"], []).append(entity)
    constraints_by_sketch: dict[str, list[dict]] = {}
    for constraint in listed(design, "sketch_constraints"):
        if isinstance(constraint, dict) and isinstance(constraint.get("sketch"), str):
            constraints_by_sketch.setdefault(constraint["sketch"], []).append(constraint)
    placements = {item["id"]: item for item in listed(native, "design_sketch_placements") if isinstance(item, dict) and isinstance(item.get("id"), str)}
    used_refs = {entity["native_ref"] for entities in by_sketch.values() for entity in entities if isinstance(entity.get("native_ref"), str)}
    unused_points = unused_native_points(listed(native, "sketch_points"), used_refs)

    sketches, entities, constraints = [], [], []
    for sketch in listed(design, "sketches"):
        if not isinstance(sketch, dict):
            continue
        try:
            converted = convert_sketch(sketch, by_sketch.get(sketch.get("id"), []), placements, unused_points)
            if converted is None:
                continue
            record, sketch_entities, origin = converted
            sketch_constraints = [
                item for constraint in constraints_by_sketch.get(record["id"], []) for item in convert_constraint(constraint, sketch_entities, origin, ctx)
            ]
        except RECORD_ERRORS as error:
            logger.error("Could not rewrite IR 11 sketch %s: %r", sketch.get("id"), error)
            continue
        sketches.append(record)
        entities += sketch_entities
        constraints += sketch_constraints
    sketches.sort(key=lambda item: legacy_spelling(item["id"]))
    entities.sort(key=lambda item: legacy_spelling(item["id"]))
    constraints.sort(key=lambda item: legacy_spelling(item["id"]))
    return {"sketches": sketches, "sketch_entities": entities, "sketch_constraints": constraints}


def listed(section: dict, key: str) -> list:
    """The records a dump section lists under a key; empty when it lists none or something else."""
    records = section.get(key)
    return records if isinstance(records, list) else []


def profiles_by_sketch(cadir: dict) -> dict[str, list[list[dict]]]:
    """
    Give each sketch's profiles, as ``records`` lists them.

    For the feature converters: a 0.5.5 ``sketch_profiles`` pick is an index
    into these. Nothing is cached: a cache would keep the whole dump alive
    after the conversion, and rewriting the sketches takes well under a second.

    Args:
    - cadir: cadmpeg 0.7's dump, parsed.

    Returns:
    - Sketch id -> its profiles, each a list of ``{"entity", "reversed"}``.
    """
    return {record["id"]: record.get("profiles", []) for record in records(cadir)["sketches"]}


def undecoded_curves(curves: list) -> dict[str, str]:
    """
    Find the native sketch curves of kinds 0.5.5 did not decode.

    Args:
    - curves: The native ``sketch_curve_identities``.

    Returns:
    - Native record id -> its kind, for those curves.
    """
    found = {}
    for curve in curves:
        geometry = curve.get("geometry") if isinstance(curve, dict) else None
        kind = geometry.get("kind") if isinstance(geometry, dict) else None
        if isinstance(kind, str) and kind in UNDECODED_NATIVE_KINDS and isinstance(curve.get("id"), str):
            found[curve["id"]] = kind
    return found


def profile_index(profiles: list[list[dict]], entities) -> int | None:
    """
    Find the profile bounded by a set of curves.

    Args:
    - profiles: A sketch's profiles, from ``profiles_by_sketch``.
    - entities: Ids of the curves of one loop, in any order.

    Returns:
    - The index of the profile with exactly those curves, or None.
    """
    wanted = set(entities)
    return next((index for index, profile in enumerate(profiles) if {use["entity"] for use in profile} == wanted), None)


# Ids
def legacy_spelling(record_id: str) -> str:
    """
    Spell an IR 11 id the way 0.5.5 did, to sort records in 0.5.5's order.

    An entity id is ``<kind>#<n>:<escaped sketch id><suffix>``, where n is the
    length of the escaped sketch id. IR 11 also escapes the sketch id's ``@``,
    which makes it, and n, two characters longer.

    Args:
    - record_id: The IR 11 id.

    Returns:
    - The id as 0.5.5 spelled it.
    """
    match = re.match(r"^([a-z0-9:-]+#)(\d+):(.*)$", record_id)
    if not match or "%40" not in match.group(3)[: int(match.group(2))]:
        return record_id
    length, inner = int(match.group(2)), match.group(3)
    nested = inner[:length]
    head, tail = nested.rsplit("%40", 1)
    return f"{match.group(1)}{length - 2}:{head}@{tail}{inner[length:]}"


def sketch_suffix(sketch_id: str) -> int | None:
    """
    Read the record number at the end of a sketch id.

    Args:
    - sketch_id: The sketch's id, ``...@<number>``.

    Returns:
    - The number, or None when the id does not end with one.
    """
    tail = sketch_id.rsplit("@", 1)[-1]
    return int(tail) if tail.isdigit() else None


def point_entity_id(sketch_id: str, persistent_id: int) -> str:
    """
    Make the id IR 11 gives a sketch point, for one IR 11 leaves out.

    Args:
    - sketch_id: The sketch's id.
    - persistent_id: The point's persistent id.

    Returns:
    - ``f3d:model:sketch-entity#<n>:<escaped sketch id>p<persistent id>``, n
      the escaped sketch id's length.
    """
    nested = quote(sketch_id, safe="[]/")
    return f"f3d:model:sketch-entity#{len(nested)}:{nested}p{persistent_id}"


def native_stream(native_ref: str | None, record: str) -> str | None:
    """
    Read which document stream a native record comes from.

    Args:
    - native_ref: The record's id, ``f3d:<stream>:<record>#<offset>``.
    - record: The record kind, e.g. ``sketch-point``.

    Returns:
    - The stream, or None when the id is not of that kind.
    """
    if not isinstance(native_ref, str):
        return None
    match = re.match(rf"^f3d:(.*):{re.escape(record)}#\d+$", native_ref)
    return match.group(1) if match else None


# Sketches
def convert_sketch(sketch: dict, entities: list[dict], placements: dict, unused_points: dict) -> tuple[dict, list[dict], str | None] | None:
    """
    Rewrite one sketch and its entities.

    Args:
    - sketch: The IR 11 sketch.
    - entities: Its IR 11 entities.
    - placements: Native sketch placements by id, for the name and visibility.
    - unused_points: Native sketch points no IR 11 entity stands for, by (stream, owner).

    Returns:
    - The 0.5.5 sketch record, its entities and the id of its origin point
      (None when the native records hold none); None for a sketch 0.5.5 did
      not list as planar (no resolved plane, or a curve it could not place).
    """
    if not isinstance(sketch.get("id"), str):
        return None
    placement = sketch_placement(sketch.get("plane") or {})
    if placement is None:
        logger.info("IR 11 sketch %s has no resolved plane; left out", sketch.get("id"))
        return None
    converted = []
    for entity in entities:
        curve = entity_curve(entity)
        if (curve or {}).get("kind") in SPATIAL_KINDS:
            logger.info("IR 11 sketch %s holds a %s, which made it a spatial sketch to cadmpeg 0.5.5; left out", sketch["id"], curve.get("kind"))
            return None
        record = convert_entity(entity, curve)
        if record is not None:
            converted.append(record)
    origins = origin_points(sketch, unused_points)
    converted += origins
    converted.sort(key=lambda item: legacy_spelling(item["id"]))
    record = {"id": sketch["id"], "name": sketch.get("name")}
    native_placement = placements.get(sketch["native_ref"]) if isinstance(sketch.get("native_ref"), str) else None
    native_placement = native_placement or {}
    record["name"] = record["name"] or native_placement.get("entity_id")
    if record["name"] is None:
        del record["name"]
    visibility = native_placement.get("visibility")
    if isinstance(visibility, dict) and isinstance(visibility.get("visible"), bool):
        record["visible"] = visibility["visible"]
    record["placement"] = placement
    profiles = closed_profiles(converted)
    if profiles:
        record["profiles"] = profiles
    if sketch.get("native_ref"):
        record["native_ref"] = sketch["native_ref"]
    origin = next((point["id"] for point in origins if point["geometry"]["position"] == {"u": 0.0, "v": 0.0}), None)
    return record, converted, origin


def sketch_placement(plane: dict) -> dict | None:
    """
    Give a sketch's plane as 0.5.5's resolved placement.

    Args:
    - plane: The IR 11 sketch's ``plane``.

    Returns:
    - ``{"kind": "resolved", "origin", "normal", "u_axis"}`` in millimetres, or None.
    """
    resolved = plane.get("resolved") if plane.get("kind") == "placed" else None
    if not isinstance(resolved, dict) or not all(isinstance(resolved.get(key), dict) for key in ("origin", "x_axis", "z_axis")):
        return None
    return {"kind": "resolved", "origin": resolved["origin"], "normal": resolved["z_axis"], "u_axis": resolved["x_axis"]}


def unused_native_points(points: list, used_refs: set) -> dict[tuple[str, int], list[dict]]:
    """
    Find the native sketch points no IR 11 entity stands for.

    IR 11 leaves out each sketch's origin point (constraints name it as the
    ``origin`` frame instead); 0.5.5 listed it as a point like any other.

    Args:
    - points: The native ``sketch_points``.
    - used_refs: The native refs of all IR 11 sketch entities.

    Returns:
    - (stream, owning sketch's record number) -> those points.
    """
    unused: dict[tuple[str, int], list[dict]] = {}
    for point in points:
        if not isinstance(point, dict) or not isinstance(point.get("id"), str) or point["id"] in used_refs:
            continue
        stream = native_stream(point.get("id"), "sketch-point")
        if stream is not None and isinstance(point.get("owner_reference"), int):
            unused.setdefault((stream, point["owner_reference"]), []).append(point)
    return unused


def origin_points(sketch: dict, unused_points: dict) -> list[dict]:
    """
    Rebuild the sketch points of one sketch that IR 11 leaves out.

    Args:
    - sketch: The IR 11 sketch.
    - unused_points: From ``unused_native_points``.

    Returns:
    - 0.5.5 point entities.
    """
    stream, suffix = native_stream(sketch.get("native_ref"), "design-sketch-placement"), sketch_suffix(sketch["id"])
    out = []
    for point in unused_points.get((stream, suffix), []):
        coordinates, persistent_id = point.get("coordinates") or {}, point.get("persistent_id")
        depth = point.get("depth") or 0.0
        if not isinstance(persistent_id, int) or abs(depth) > DEPTH_TOLERANCE or not {"u", "v"} <= set(coordinates):
            continue
        out.append(
            {
                "id": point_entity_id(sketch["id"], persistent_id),
                "sketch": sketch["id"],
                "construction": False,
                "native_ref": point["id"],
                "geometry": {"kind": "point", "position": uv(coordinates)},
            }
        )
    return out


# Entities
def entity_curve(entity: dict) -> dict | None:
    """
    Give an IR 11 entity's solved curve.

    Args:
    - entity: The IR 11 sketch entity.

    Returns:
    - Its curve, ``{"kind", "value"}``, or None when it states none.
    """
    definition = entity.get("definition") or {}
    if definition.get("kind") == "free":
        return definition.get("value")
    if definition.get("kind") == "defined":
        return (definition.get("value") or {}).get("solved")
    return None


def convert_entity(entity: dict, curve: dict | None) -> dict | None:
    """
    Rewrite one sketch entity.

    Args:
    - entity: The IR 11 sketch entity.
    - curve: Its solved curve.

    Returns:
    - The 0.5.5 entity, or None for one with no curve 0.5.5 had a shape for.
    """
    try:
        geometry = convert_geometry(curve or {})
        # A curve whose ends cannot be worked out would stop the sketch's loop search.
        if geometry is not None:
            endpoints(geometry)
    except RECORD_ERRORS as error:
        logger.info("IR 11 sketch entity %s has a malformed curve; left out: %r", entity.get("id"), error)
        return None
    if geometry is None or not isinstance(entity.get("id"), str):
        return None
    record = {"id": entity["id"], "sketch": entity["sketch"], "construction": bool(entity.get("construction"))}
    if entity.get("native_ref"):
        record["native_ref"] = entity["native_ref"]
    record["geometry"] = geometry
    return record


def uv(point: dict) -> dict:
    """A sketch point as 0.5.5 writes it, from IR 11's ``{"u", "v"}``."""
    return {"u": float(point["u"]), "v": float(point["v"])}


def convert_geometry(curve: dict) -> dict | None:
    """
    Rewrite a curve into 0.5.5's sketch geometry.

    Lengths are millimetres and angles radians in both versions.

    Args:
    - curve: IR 11's planar curve, ``{"kind", "value"}``.

    Returns:
    - The 0.5.5 geometry, or None for a kind it had no planar shape for.
    """
    kind, value = curve.get("kind"), curve.get("value")
    if not isinstance(value, dict):
        return None
    if kind == "point":
        return {"kind": "point", "position": uv(value)}
    if kind == "line":
        return {"kind": "line", "start": uv(value["start"]), "end": uv(value["end"])}
    if kind == "circle":
        return {"kind": "circle", "center": uv(value["center"]), "radius": float(value["radius"])}
    if kind == "arc":
        return {"kind": "arc", "center": uv(value["center"]), "radius": float(value["radius"]), "start_angle": float(value["start"]), "end_angle": float(value["end"])}
    if kind == "nurbs":
        return convert_nurbs(value)
    if kind == "ellipse":
        return convert_ellipse(value)
    return None


def convert_nurbs(value: dict) -> dict | None:
    """
    Rewrite a NURBS curve: IR 11 lists poles, 0.5.5 control points and weights.

    Args:
    - value: IR 11's ``nurbs`` value.

    Returns:
    - The 0.5.5 ``nurbs`` geometry, or None when its poles and knots do not make a curve.
    """
    poles = value.get("poles") or {}
    points = poles.get("points") or []
    if not points:
        return None
    rational = poles.get("kind") == "rational"
    degree, knots = int(value["degree"]), [float(knot) for knot in value["knots"]]
    if degree < 1 or len(knots) != len(points) + degree + 1:
        return None
    geometry = {
        "kind": "nurbs",
        "degree": degree,
        "knots": knots,
        "control_points": [uv(point["point"] if rational else point) for point in points],
    }
    if rational:
        geometry["weights"] = [float(point["weight"]) for point in points]
    geometry["periodic"] = bool(value.get("periodic", False))
    return geometry


def convert_ellipse(value: dict) -> dict:
    """
    Rewrite an ellipse: IR 11 gives its axis as a direction, 0.5.5 as an angle.

    Args:
    - value: IR 11's ``ellipse`` value.

    Returns:
    - The 0.5.5 ``ellipse`` geometry, major radius first.
    """
    angle = math.atan2(float(value["major"][1]), float(value["major"][0]))
    radii = [float(radius) for radius in value["radii"]]
    limits = [float(end) for end in value["range"]] if value.get("range") else None
    if radii[0] < radii[1]:
        # The same curve traced the same way with the larger radius first, as IR 11's `major_first`.
        angle, radii = angle + math.pi / 2, radii[::-1]
        limits = [end - math.pi / 2 for end in limits] if limits else None
    geometry = {"kind": "ellipse", "center": uv(value["center"]), "major_angle": angle, "major_radius": radii[0], "minor_radius": radii[1]}
    if limits:
        geometry["start_angle"], geometry["end_angle"] = limits
    return geometry


def nurbs_at(geometry: dict, t: float) -> tuple[float, float]:
    """
    Evaluate a 0.5.5 NURBS geometry by de Boor's algorithm.

    Args:
    - geometry: The ``nurbs`` geometry.
    - t: The parameter.

    Returns:
    - The point at t, (u, v).
    """
    degree, knots = geometry["degree"], geometry["knots"]
    points = geometry["control_points"]
    weights = geometry.get("weights") or [1.0] * len(points)
    span = degree
    while span < len(points) - 1 and knots[span + 1] <= t:
        span += 1
    d = [[points[j + span - degree]["u"] * weights[j + span - degree], points[j + span - degree]["v"] * weights[j + span - degree], weights[j + span - degree]] for j in range(degree + 1)]
    for r in range(1, degree + 1):
        for j in range(degree, r - 1, -1):
            low, high = knots[j + span - degree], knots[j + 1 + span - r]
            alpha = (t - low) / (high - low) if high != low else 0.0
            d[j] = [(1 - alpha) * a + alpha * b for a, b in zip(d[j - 1], d[j], strict=True)]
    return d[degree][0] / d[degree][2], d[degree][1] / d[degree][2]


def endpoints(geometry: dict) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """
    Give where an open curve starts and ends, as 0.5.5's loop search reads it.

    Args:
    - geometry: A 0.5.5 sketch geometry.

    Returns:
    - (start, end), each (u, v); None for a point, a full circle or ellipse, or a periodic spline.
    """
    kind = geometry["kind"]
    if kind == "line":
        return (geometry["start"]["u"], geometry["start"]["v"]), (geometry["end"]["u"], geometry["end"]["v"])
    if kind == "arc":
        cu, cv, radius = geometry["center"]["u"], geometry["center"]["v"], geometry["radius"]
        return tuple((cu + radius * math.cos(geometry[key]), cv + radius * math.sin(geometry[key])) for key in ("start_angle", "end_angle"))
    if kind == "ellipse" and "start_angle" in geometry and "end_angle" in geometry:
        cu, cv, angle = geometry["center"]["u"], geometry["center"]["v"], geometry["major_angle"]

        def at(parameter: float) -> tuple[float, float]:
            x, y = geometry["major_radius"] * math.cos(parameter), geometry["minor_radius"] * math.sin(parameter)
            return cu + x * math.cos(angle) - y * math.sin(angle), cv + x * math.sin(angle) + y * math.cos(angle)

        return at(geometry["start_angle"]), at(geometry["end_angle"])
    if kind == "nurbs" and not geometry.get("periodic"):
        degree, knots, count = geometry["degree"], geometry["knots"], len(geometry["control_points"])
        if count <= degree or len(knots) <= count:
            return None
        return nurbs_at(geometry, knots[degree]), nurbs_at(geometry, knots[count])
    return None


# Profiles: 0.5.5's `closed_sketch_profiles` and its helpers, ported as they are.
def closed_profiles(entities: list[dict], tolerance: float = LINEAR_TOLERANCE) -> list[list[dict]]:
    """
    Find a sketch's closed chains of curves, as 0.5.5 did.

    Every full circle is a profile of its own. Curve ends within the tolerance
    are joined; a set of joined curves where every joint has two curves is one
    profile, walked from its lowest id. A set with branch points is split into
    faces when it is all lines; otherwise it is no profile.

    Args:
    - entities: The sketch's 0.5.5 entities, sorted as 0.5.5 sorted them.
    - tolerance: How close (mm) two curve ends must be to join.

    Returns:
    - The profiles, each a list of ``{"entity", "reversed"}``, ordered by their first entity.
    """
    key = {entity["id"]: legacy_spelling(entity["id"]) for entity in entities}
    drawn = [entity for entity in entities if not entity.get("construction")]
    profiles = [
        [{"entity": entity["id"], "reversed": False}]
        for entity in drawn
        if entity["geometry"]["kind"] == "circle" or (entity["geometry"]["kind"] == "ellipse" and "start_angle" not in entity["geometry"])
    ]
    edges = [(entity, ends) for entity in drawn if entity["geometry"]["kind"] in CURVE_KINDS for ends in [endpoints(entity["geometry"])] if ends]
    if not edges:
        return sorted(profiles, key=lambda profile: key[profile[0]["entity"]])

    # Join the curve ends: union-find over a grid of tolerance-sized cells.
    ends = [point for _, pair in edges for point in pair]
    parents = list(range(len(ends)))

    def root(node: int) -> int:
        while parents[node] != node:
            parents[node] = parents[parents[node]]
            node = parents[node]
        return node

    cells: dict[tuple[int, int], list[int]] = {}
    for index, point in enumerate(ends):
        cell = (math.floor(point[0] / tolerance), math.floor(point[1] / tolerance))
        for du in (-1, 0, 1):
            for dv in (-1, 0, 1):
                for other in cells.get((cell[0] + du, cell[1] + dv), []):
                    if math.hypot(point[0] - ends[other][0], point[1] - ends[other][1]) <= tolerance:
                        first, second = root(index), root(other)
                        if first != second:
                            parents[second] = first
        cells.setdefault(cell, []).append(index)
    nodes = [(root(2 * edge), root(2 * edge + 1)) for edge in range(len(edges))]
    adjacency: dict[int, list[int]] = {}
    for edge, (start, end) in enumerate(nodes):
        adjacency.setdefault(start, []).append(edge)
        adjacency.setdefault(end, []).append(edge)
    edge_key = [key[entity["id"]] for entity, _ in edges]
    for incident in adjacency.values():
        incident.sort(key=lambda edge: edge_key[edge])

    visited = [False] * len(edges)
    for first_edge in sorted(range(len(edges)), key=lambda edge: edge_key[edge]):
        if visited[first_edge]:
            continue
        # The joined set, in 0.5.5's depth-first order (it matters to the tangent nested search).
        component, pending, seen = [], [first_edge], set()
        while pending:
            edge = pending.pop()
            if edge in seen:
                continue
            seen.add(edge)
            component.append(edge)
            for node in nodes[edge]:
                pending.extend(adjacency[node])
        component_nodes = {node for edge in component for node in nodes[edge]}
        if any(len(adjacency[node]) != 2 for node in component_nodes):
            if all(edges[edge][0]["geometry"]["kind"] == "line" for edge in component):
                branched = branched_line_profiles(component, edges, nodes, edge_key, tolerance)
                if branched:
                    profiles += branched
                else:
                    nested = tangent_nested_line_profile(component, edges, nodes, adjacency, tolerance)
                    if nested is not None:
                        profiles.append(nested)
            for edge in component:
                visited[edge] = True
            continue
        component.sort(key=lambda edge: edge_key[edge])
        first = component[0]
        start_node, current = nodes[first]
        profile = [{"entity": edges[first][0]["id"], "reversed": False}]
        visited[first] = True
        while current != start_node:
            following = next((edge for edge in adjacency[current] if not visited[edge]), None)
            if following is None:
                profile = []
                break
            reversed_ = nodes[following][1] == current
            current = nodes[following][0] if reversed_ else nodes[following][1]
            visited[following] = True
            profile.append({"entity": edges[following][0]["id"], "reversed": reversed_})
        if profile and all(visited[edge] for edge in component):
            profiles.append(profile)
    return sorted(profiles, key=lambda profile: key[profile[0]["entity"]])


def branched_line_profiles(component: list[int], edges: list, nodes: list, edge_key: list[str], tolerance: float) -> list[list[dict]]:
    """
    Split a joined set of lines with branch points into its faces.

    Each half-edge is followed by the next one clockwise around the point it
    reaches; each such walk with positive area is a profile.

    Args:
    - component: The set's edges.
    - edges: All edges, (entity, (start, end)).
    - nodes: Each edge's (start node, end node).
    - edge_key: Each edge's sort key.
    - tolerance: The linear tolerance (mm).

    Returns:
    - The profiles; empty when there is none.
    """
    outgoing: dict[int, list[int]] = {}
    for edge in component:
        outgoing.setdefault(nodes[edge][0], []).append(edge * 2)
        outgoing.setdefault(nodes[edge][1], []).append(edge * 2 + 1)

    def direction(half: int) -> float:
        start, end = edges[half // 2][1]
        source, target = (start, end) if half % 2 == 0 else (end, start)
        return math.atan2(target[1] - source[1], target[0] - source[0])

    for halves in outgoing.values():
        halves.sort(key=lambda half: (direction(half), edge_key[half // 2], half))
    following = {}
    for edge in component:
        for half in (edge * 2, edge * 2 + 1):
            around = outgoing[nodes[edge][1 if half % 2 == 0 else 0]]
            position = around.index(half ^ 1)
            following[half] = around[(position + len(around) - 1) % len(around)]

    profiles, visited = [], set()
    for start in sorted((half for edge in component for half in (edge * 2, edge * 2 + 1)), key=lambda half: (edge_key[half // 2], half % 2)):
        if start in visited:
            continue
        current, profile, twice_area = start, [], 0.0
        while True:
            if current in visited:
                if current != start:
                    profile = []
                break
            visited.add(current)
            stored_start, stored_end = edges[current // 2][1]
            reversed_ = current % 2 == 1
            source, target = (stored_end, stored_start) if reversed_ else (stored_start, stored_end)
            twice_area += source[0] * target[1] - source[1] * target[0]
            profile.append({"entity": edges[current // 2][0]["id"], "reversed": reversed_})
            current = following[current]
        if profile and twice_area > 2.0 * tolerance * tolerance:
            profiles.append(profile)
    return profiles


def signed_area(points: list[tuple[float, float]]) -> float:
    """The signed area of a polygon, positive counter-clockwise."""
    return 0.5 * sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(points, points[1:] + points[:1], strict=True))


def point_in_polygon(point: tuple[float, float], polygon: list[tuple[float, float]]) -> bool:
    """Tell whether a point is inside a polygon, by counting crossings."""
    crossings = 0
    for a, b in zip(polygon, polygon[1:] + polygon[:1], strict=True):
        if (a[1] > point[1]) != (b[1] > point[1]) and point[0] < a[0] + (point[1] - a[1]) * (b[0] - a[0]) / (b[1] - a[1]):
            crossings += 1
    return crossings % 2 == 1


def tangent_nested_line_profile(component: list[int], edges: list, nodes: list, adjacency: dict, tolerance: float) -> list[dict] | None:
    """
    Resolve two loops of lines that touch at one corner, one inside the other.

    The face walk cannot order the two rays that leave the shared corner in
    the same direction; 0.5.5 then took the outer loop counter-clockwise and
    the inner one clockwise as one profile.

    Args:
    - component: The joined set's edges, in 0.5.5's depth-first order.
    - edges: All edges, (entity, (start, end)).
    - nodes: Each edge's (start node, end node).
    - adjacency: Node -> its edges.
    - tolerance: The linear tolerance (mm).

    Returns:
    - The profile, or None when the set is not such a pair.
    """
    component_nodes = {node for edge in component for node in nodes[edge]}
    junctions = [node for node in component_nodes if len(adjacency[node]) > 2]
    if len(junctions) != 1 or any(len(adjacency[node]) not in (2, 4) for node in component_nodes) or len(adjacency[junctions[0]]) != 4:
        return None
    junction = junctions[0]
    directions = []
    for edge in adjacency[junction]:
        start, end = edges[edge][1]
        source, target = (start, end) if nodes[edge][0] == junction else (end, start)
        length = math.hypot(target[0] - source[0], target[1] - source[1])
        if not (math.isfinite(length) and length > tolerance):
            return None
        directions.append(((target[0] - source[0]) / length, (target[1] - source[1]) / length))

    def same_ray(a, b) -> bool:
        return a[0] * b[0] + a[1] * b[1] > 1.0 - RAY_TOLERANCE and abs(a[0] * b[1] - a[1] * b[0]) <= RAY_TOLERANCE

    if any(sum(1 for k, other in enumerate(directions) if k != index and same_ray(direction, other)) != 1 for index, direction in enumerate(directions)):
        return None

    members = set(component)
    cycles: list[list[int]] = []
    for first_edge in [edge for edge in component if nodes[edge][0] == junction]:
        used, current, cycle = set(), junction, []
        while True:
            if not cycle:
                edge = first_edge
            else:
                candidates = [edge for edge in component if edge not in used and nodes[edge][0] == current]
                if not candidates:
                    return None
                if len(candidates) > 1:
                    cycle = []
                    break
                edge = candidates[0]
            if edge in used:
                cycle = []
                break
            used.add(edge)
            cycle.append(edge)
            current = nodes[edge][1]
            if current == junction:
                break
        if len(cycle) >= 3 and all(edge in members for edge in cycle) and cycle not in cycles:
            cycles.append(cycle)
    if len(cycles) != 2 or set(cycles[0]) & set(cycles[1]) or len(cycles[0]) + len(cycles[1]) != len(component):
        return None

    points = [[edges[edge][1][0] for edge in cycle] for cycle in cycles]
    areas = [signed_area(polygon) for polygon in points]
    if any(not math.isfinite(area) or abs(area) <= tolerance * tolerance for area in areas) or (areas[0] > 0) == (areas[1] > 0):
        return None

    def probe(cycle: list[int]):
        for edge in cycle:
            if junction not in nodes[edge]:
                start, end = edges[edge][1]
                return (start[0] + end[0]) * 0.5, (start[1] + end[1]) * 0.5
        return None

    def contains(outer: int, inner: int) -> bool:
        point = probe(cycles[inner])
        return point is not None and point_in_polygon(point, points[outer])

    if abs(areas[0]) > abs(areas[1]) and contains(0, 1):
        outer = 0
    elif abs(areas[1]) > abs(areas[0]) and contains(1, 0):
        outer = 1
    else:
        return None

    def oriented(index: int, positive: bool) -> list[dict]:
        if (areas[index] > 0) != positive:
            return [{"entity": edges[edge][0]["id"], "reversed": True} for edge in reversed(cycles[index])]
        return [{"entity": edges[edge][0]["id"], "reversed": False} for edge in cycles[index]]

    profile = oriented(outer, True) + oriented(1 - outer, False)
    by_id = {entity["id"]: entity["geometry"] for entity, _ in edges}
    corners = []
    for use in profile:
        geometry = by_id.get(use["entity"])
        if geometry is None or geometry["kind"] != "line":
            return None
        corner = geometry["end"] if use["reversed"] else geometry["start"]
        corners.append((corner["u"], corner["v"]))
    return profile if signed_area(corners) > 2.0 * tolerance * tolerance else None


# Constraints
def operand_id(operand, origin: str | None, geometries: dict) -> str | None:
    """
    Give the 0.5.5 entity an IR 11 constraint operand names.

    Args:
    - operand: ``{"kind": "entity" | "frame" | "model", "value"}``, or a bare entity id.
    - origin: The id of the sketch's origin point, if it has one.
    - geometries: The sketch's 0.5.5 entities' geometry, by id.

    Returns:
    - The entity id, or None for model geometry, an axis, or an entity 0.5.5 did not list.
    """
    if isinstance(operand, str):
        return operand if operand in geometries else None
    if not isinstance(operand, dict):
        return None
    if operand.get("kind") == "entity":
        return operand.get("value") if operand.get("value") in geometries else None
    if operand.get("kind") == "frame" and operand.get("value") == "origin":
        return origin
    return None


def dimension_parameter(value) -> str | None:
    """
    Give the parameter a dimension value is driven by.

    Args:
    - value: IR 11's dimension value, ``{"kind": "parameter" | "negated", "value": <parameter id>}``.

    Returns:
    - The parameter id, or None for a literal value.
    """
    if isinstance(value, dict) and value.get("kind") in ("parameter", "negated") and isinstance(value.get("value"), str):
        return value["value"]
    return None


def dimension_literal(value):
    """
    Give a dimension's own value, when no parameter drives it.

    Args:
    - value: IR 11's dimension value, ``{"kind": "literal", "value": ...}``.

    Returns:
    - The value, or None for a dimension bound to a parameter.
    """
    return value.get("value") if isinstance(value, dict) and value.get("kind") == "literal" else None


def locus(entity: str) -> dict:
    """A whole entity as a 0.5.5 locus."""
    return {"kind": "entity", "entity": entity}


def coincident_loci(members: list[tuple[str, dict]]) -> list[dict] | None:
    """
    Find which point of each entity a coincidence joins, as 0.5.5 did.

    Args:
    - members: Each entity's id and 0.5.5 geometry.

    Returns:
    - One locus per entity, or None unless exactly one choice puts them all at one point.
    """

    def loci(entity: str, geometry: dict) -> list[tuple[dict, tuple[float, float]]]:
        found = []
        ends = endpoints(geometry)
        if ends:
            found += [({"kind": "start", "entity": entity}, ends[0]), ({"kind": "end", "entity": entity}, ends[1])]
        if geometry["kind"] == "point":
            found.append((locus(entity), (geometry["position"]["u"], geometry["position"]["v"])))
        elif geometry["kind"] in ("circle", "arc", "ellipse"):
            found.append(({"kind": "center", "entity": entity}, (geometry["center"]["u"], geometry["center"]["v"])))
        return found

    if len(members) < 2 or len({entity for entity, _ in members}) != len(members):
        return None
    options = [loci(entity, geometry) for entity, geometry in members]
    solutions = []
    for first, at in options[0]:
        solution = [first]
        for candidates in options[1:]:
            matches = [candidate for candidate, point in candidates if math.hypot(point[0] - at[0], point[1] - at[1]) <= LOCUS_TOLERANCE]
            if len(matches) != 1:
                solution = []
                break
            solution.append(matches[0])
        if len(solution) == len(members) and solution not in solutions:
            solutions.append(solution)
    return solutions[0] if len(solutions) == 1 else None


def paired(kind: str, a: str | None, b: str | None, geometries: dict, allowed: set[str]) -> dict | None:
    """
    Rewrite a constraint between two distinct curves of the kinds 0.5.5 accepted.

    Args:
    - kind: The 0.5.5 kind.
    - a: The first entity's id.
    - b: The second entity's id.
    - geometries: The sketch's geometry by entity id.
    - allowed: The curve kinds each may be.

    Returns:
    - ``{"kind", "first", "second"}``, or None.
    """
    if a and b and a != b and geometries[a]["kind"] in allowed and geometries[b]["kind"] in allowed:
        return {"kind": kind, "first": a, "second": b}
    return None


def equal_definition(a: str | None, b: str | None, geometries: dict) -> dict | None:
    """An equal-size constraint of two lines or two round curves, as 0.5.5 accepted it."""
    if not (a and b and a != b):
        return None
    kinds = {geometries[a]["kind"], geometries[b]["kind"]}
    if kinds == {"line"} or kinds <= {"circle", "arc"} or kinds == {"ellipse"}:
        return {"kind": "equal", "first": a, "second": b}
    return None


def midpoint_definition(point: str | None, line: str | None, geometries: dict) -> dict | None:
    """A point at the middle of a line, as 0.5.5 accepted it: the point must be there."""
    if not (point and line) or geometries[point]["kind"] != "point" or geometries[line]["kind"] != "line":
        return None
    at, start, end = geometries[point]["position"], geometries[line]["start"], geometries[line]["end"]
    middle = ((start["u"] + end["u"]) * 0.5, (start["v"] + end["v"]) * 0.5)
    if abs(at["u"] - middle[0]) <= LOCUS_TOLERANCE and abs(at["v"] - middle[1]) <= LOCUS_TOLERANCE:
        return {"kind": "midpoint", "point": locus(point), "entity": line}
    return None


def axis_definition(kind: str, a: str | None, b: str | None, has_b: bool, geometries: dict) -> dict | None:
    """A horizontal or vertical constraint on a line, or between two points."""
    if not has_b and a and geometries[a]["kind"] == "line":
        return {"kind": kind, "entity": a}
    if has_b and a and b and a != b and geometries[a]["kind"] == geometries[b]["kind"] == "point":
        return {"kind": f"{kind}_loci", "first": locus(a), "second": locus(b)}
    return None


def distance_definition(value: dict, ids, geometries: dict) -> dict | None:
    """
    Rewrite a distance dimension into 0.5.5's dimension kinds.

    Args:
    - value: The IR 11 ``distance`` relation's value.
    - ids: Resolves an operand to an entity id.
    - geometries: The sketch's geometry by entity id.

    Returns:
    - ``horizontal_distance`` / ``vertical_distance`` between two loci, or
      ``distance`` between two entities; None for another kind of axis.
    """
    a, b = ids(value.get("a")), ids(value.get("b"))
    along = (value.get("along") or {"kind": "aligned"}).get("kind")
    parameter = dimension_parameter(value.get("value"))
    if not (a and b) or along not in ("aligned", "horizontal", "vertical"):
        return None
    if parameter is None:
        return None
    if along != "aligned":
        return {"kind": f"{along}_distance", "first": locus(a), "second": locus(b), "parameter": parameter}
    return {"kind": "distance", "entities": [a, b], "parameter": parameter}


def offset_definition(value: dict, ids, ctx: Context) -> dict | None:
    """
    Rewrite an offset: each source curve with its offset result, and the distance.

    Args:
    - value: The IR 11 ``offset`` relation's value.
    - ids: Resolves an operand to an entity id.
    - ctx: The dump, for the distance's parameter.

    Returns:
    - 0.5.5's ``offset``, or None when a curve or the distance is missing.
    """
    pairs = []
    for pair in value.get("pairs") or []:
        source, result = (ids(item) for item in (pair if isinstance(pair, list) and len(pair) == 2 else [None, None]))
        if not (source and result):
            return None
        pairs.append({"source": source, "result": result, "source_reversed": False})
    parameter = dimension_parameter(value.get("distance"))
    # A literal distance is one no parameter drives; 0.5.5 wrote it the same way, without a parameter.
    distance = ctx.parameter_value(parameter) if parameter else dimension_literal(value.get("distance"))
    if not pairs or not isinstance(distance, (int, float)) or isinstance(distance, bool):
        return None
    definition = {"kind": "offset", "pairs": pairs, "distance": abs(float(distance))}
    if parameter:
        definition["parameter"] = parameter
    return definition


def native_option(options: dict, key: str):
    """The literal value of one of IR 11's native options, or None."""
    option = (options.get(key) or {}).get("value") or {}
    return option.get("value") if option.get("kind") == "literal" else None


def native_definition(constraint: dict, kind: str, entities: list[str], parameter: str | None) -> dict:
    """
    Rewrite a constraint 0.5.5 kept as native, or one it had no exact shape for.

    Args:
    - constraint: The IR 11 constraint.
    - kind: The kind to name it by.
    - entities: The entities it refers to.
    - parameter: The parameter that drives it, if any.

    Returns:
    - 0.5.5's ``native`` definition, with the native operands IR 11 kept.
    """
    options = constraint.get("native_options") or {}
    definition: dict = {"kind": "native", "native_kind": native_option(options, "f3d:instance_name") or kind.removeprefix("f3d:")}
    state = native_option(options, "f3d:native_state")
    if isinstance(state, int):
        definition["native_state"] = state
    definition["entities"] = entities
    if parameter:
        definition["parameter"] = parameter
    operands = []
    for index in range(len(options)):
        field_name = native_option(options, f"f3d:operand.{index}.field")
        if field_name is None:
            break
        operand = {"native_kind": native_option(options, f"f3d:operand.{index}.kind"), "native_field": field_name}
        role = native_option(options, f"f3d:operand.{index}.role")
        if isinstance(role, int):
            operand["native_role"] = role
        object_index = native_option(options, f"f3d:operand.{index}.index")
        if isinstance(object_index, int):
            operand["object_index"] = object_index
        operands.append(operand)
    if operands:
        definition["operands"] = operands
    return definition


def referenced_entities(value, ids) -> list[str]:
    """Every sketch entity a relation's value names, in order, for a native definition."""
    found: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("kind") in ("entity", "frame"):
                entity = ids(node)
                if entity:
                    found.append(entity)
                return
            for item in node.values():
                walk(item)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            entity = ids(node)
            if entity:
                found.append(entity)

    walk(value)
    return found


def first_parameter(value) -> str | None:
    """The first parameter a relation's value is driven by, for a native definition."""
    if isinstance(value, dict):
        found = dimension_parameter(value)
        if found:
            return found
        value = list(value.values())
    if isinstance(value, list):
        return next((found for item in value for found in [first_parameter(item)] if found), None)
    return None


def relation_definition(relation: dict, ids, geometries: dict, ctx: Context) -> dict | list[dict] | None:
    """
    Rewrite an IR 11 relation into the exact 0.5.5 definition, when there is one.

    Args:
    - relation: The IR 11 ``relation``.
    - ids: Resolves an operand to an entity id.
    - geometries: The sketch's geometry by entity id.
    - ctx: The dump.

    Returns:
    - The 0.5.5 definition, or a list of them for an equal of more than two
      members; None when 0.5.5 would have kept it as native.
    """
    kind, value = relation.get("kind"), relation.get("value")
    if not isinstance(value, dict):
        return None
    if kind == "coincident":
        a, b = ids(value.get("a")), ids(value.get("b"))
        if not (a and b and a != b):
            return None
        loci = coincident_loci([(a, geometries[a]), (b, geometries[b])])
        return {"kind": "coincident_loci", "loci": loci} if loci else {"kind": "coincident", "entities": [a, b]}
    if kind in ("collinear", "parallel", "perpendicular"):
        return paired(kind, ids(value.get("a")), ids(value.get("b")), geometries, {"line"})
    if kind == "concentric":
        return paired(kind, ids(value.get("a")), ids(value.get("b")), geometries, {"circle", "arc", "ellipse"})
    if kind in ("tangent", "curvature"):
        return paired(kind, ids(value.get("a")), ids(value.get("b")), geometries, CURVE_KINDS)
    if kind == "equal":
        # IR 11 joins two or more members (a repeated dimension's companion
        # names them all); 0.5.5's equal is a pair, so each member is paired with the next.
        members = [ids(member) for member in value.get("members") or []]
        pairs = [equal_definition(a, b, geometries) for a, b in itertools.pairwise(members)]
        return pairs if pairs and all(pairs) else None
    if kind in ("horizontal", "vertical"):
        return axis_definition(kind, ids(value.get("a")), ids(value.get("b")), value.get("b") is not None, geometries)
    if kind == "midpoint":
        return midpoint_definition(ids(value.get("point")), ids(value.get("of")), geometries)
    if kind == "symmetric":
        a, b, axis = ids(value.get("a")), ids(value.get("b")), ids(value.get("about"))
        if a and b and axis and a != b and geometries[axis]["kind"] == "line":
            return {"kind": "symmetric", "first": locus(a), "second": locus(b), "axis": axis}
        return None
    if kind == "fixed":
        entity = ids(value.get("of"))
        return {"kind": "fixed", "entity": entity} if entity else None
    if kind == "polygon":
        members = [ids(item) for item in [value.get("center"), *(value.get("edges") or [])]]
        return {"kind": "polygon", "entities": members} if len(members) >= 3 and all(members) and len(set(members)) == len(members) else None
    if kind == "distance":
        return distance_definition(value, ids, geometries)
    if kind == "radial":
        entity, parameter = ids(value.get("of")), dimension_parameter(value.get("value"))
        measure = {"radius": "radius", "diameter": "diameter"}.get(value.get("measure"))
        return {"kind": measure, "entity": entity, "parameter": parameter} if entity and parameter and measure else None
    if kind == "angle":
        between, parameter = value.get("between") or {}, dimension_parameter(value.get("value"))
        pair = between.get("value") if between.get("kind") == "between" else None
        first, second = (ids(item) for item in pair) if isinstance(pair, list) and len(pair) == 2 else (None, None)
        return {"kind": "angle", "first": first, "second": second, "parameter": parameter} if first and second and parameter else None
    if kind == "length":
        members, parameter = [ids(item) for item in value.get("of") or []], dimension_parameter(value.get("value"))
        if not members or not all(members) or not parameter:
            return None
        return {"kind": "repeated_length", "entities": members, "parameter": parameter} if len(members) > 1 else {"kind": "distance", "entities": members, "parameter": parameter}
    if kind == "offset":
        return offset_definition(value, ids, ctx)
    return None


def convert_constraint(constraint: dict, entities: list[dict], origin: str | None, ctx: Context) -> list[dict]:
    """
    Rewrite one sketch constraint or dimension.

    Args:
    - constraint: The IR 11 constraint.
    - entities: The 0.5.5 entities of its sketch.
    - origin: The id of the sketch's origin point, which IR 11 names as the ``origin`` frame.
    - ctx: The dump.

    Returns:
    - The 0.5.5 constraint records: one, or one per pair of an equal of more
      than two members; none for a constraint with no id or relation, or one
      that cannot be read.
    """
    relation = constraint.get("relation")
    if not isinstance(relation, dict) or not isinstance(constraint.get("id"), str):
        return []
    geometries = {entity["id"]: entity["geometry"] for entity in entities}

    def ids(operand) -> str | None:
        return operand_id(operand, origin, geometries)

    try:
        definition = relation_definition(relation, ids, geometries, ctx)
    except RECORD_ERRORS as error:
        logger.debug("IR 11 constraint %s could not be rewritten exactly: %r", constraint["id"], error)
        definition = None
    try:
        if definition is None:
            value = relation.get("value")
            kind = value.get("kind") if relation.get("kind") == "native" and isinstance(value, dict) else relation.get("kind")
            definition = native_definition(constraint, str(kind), referenced_entities(value, ids), first_parameter(value))
    except RECORD_ERRORS as error:
        # One unreadable constraint must not cost the sketch its others.
        logger.info("IR 11 constraint %s could not be read; left out: %r", constraint["id"], error)
        return []
    if active_literal(constraint.get("active")) is False:
        # A constraint switched off in Fusion holds nothing, as 0.5.5's `disabled`.
        definition = {"kind": "disabled"}
    out = []
    for index, item in enumerate(definition if isinstance(definition, list) else [definition]):
        # The pairs of one IR 11 equal need ids of their own; the first keeps the constraint's.
        record = {"id": constraint["id"] if index == 0 else f"{constraint['id']}/{index}", "sketch": constraint["sketch"], "definition": item}
        if constraint.get("native_ref"):
            record["native_ref"] = constraint["native_ref"]
        out.append(record)
    return out


def active_literal(active) -> bool | None:
    """
    Read a constraint's activity flag when it is a plain value.

    Args:
    - active: IR 11's ``active``, a boolean dimension, or None when the source does not state it.

    Returns:
    - The flag; None when it is not stated or a parameter drives it.
    """
    value = dimension_literal(active)
    return value if isinstance(value, bool) else None
