from __future__ import annotations

import logging
import math
import re
import statistics
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import numpy as np

from .conversion_common import (
    BOUNDS_TOLERANCE,
    EXACT,
    FAILED,
    INFERRED,
    MAJORITY,
    POINT_TOLERANCE,
    PROBE,
    SKIPPED,
    SNAP,
    VOLUME_TOLERANCE,
    Outcome,
    Part,
    Progress,
    Solid,
    measured,
    numbers,
    slug,
)
from .fusion_design import Curve, Design, Feature, Sketch, bezier_pieces, conic_guesses
from .sketch_constraints import DIMENSION_ROLE, Carried, Constrainer
from .sketch_regions import group_points
from .solid_oracle import Mesh
from .solvecraft_session import Session

logger = logging.getLogger(__name__)

PARAM_UNITS = {"mm", "cm", "m", "in", "ft", "deg", "rad", ""}
OPERATIONS = {"NewBody": "new", "Join": "join", "Cut": "cut", "new_body": "new", "join": "join", "cut": "cut", "intersect": "intersect"}
#: Most fillet or chamfer features one Fusion fillet or chamfer may be split into.
MAX_FILLET_PASSES = 4
#: Cosine of the turn (46 degrees) up to which one edge runs on into the next. SolidCraft 0.8
#: carries a fillet or chamfer on through a 45 degree corner, and not through a square one.
SMOOTH = math.cos(math.radians(46.0))
#: A placement closer than this to another, entry by entry, is the same placement.
PLACEMENT_TOLERANCE = 1e-6
#: Which outcome wins when a feature has several parts: the later in this list.
SEVERITY = [EXACT, INFERRED, FAILED]
#: What a feature method may raise on data that is not laid out as expected.
#: One feature failing this way must not take the rest of the timeline with it.
FEATURE_ERRORS = (KeyError, IndexError, TypeError, ValueError, AttributeError, ArithmeticError)


def leaves_plane(sketch: Sketch, chain: list[Curve], end: tuple[float, float], section: Sketch) -> bool:
    """
    Tell whether a sweep path starts on a profile's plane and leaves it.

    Args:
    - sketch: The path's sketch.
    - chain: The path's curves, from the end it starts at.
    - end: That end, (u, v) in the path's sketch.
    - section: The profile's sketch.

    Returns:
    - True when the end lies on the profile's plane and the path heads out of it there.
    """
    start = sketch.world(end)
    if abs(float(np.dot(start - section.origin, section.normal))) > PATH_ON_PLANE:
        return False
    line = chain[0].polyline()
    nearer = line if math.dist(line[0], end) <= math.dist(line[-1], end) else line[::-1]
    heading = sketch.world(nearer[1]) - start
    length = float(np.linalg.norm(heading))
    return length > 0 and abs(float(np.dot(heading, section.normal))) / length > PATH_LEAVES


def profile_sketch(definition: dict) -> str | None:
    """
    Find the sketch an extrude's decoded profile names.

    cadmpeg names it in one of two ways: a profile of ``kind`` sketch whose
    ``value`` is the sketch's id (the whole sketch), or a ``value`` holding
    the ``sketch`` with the regions or profiles taken from it.

    Args:
    - definition: The feature's decoded definition.

    Returns:
    - The sketch's id, or None when the definition names none.
    """
    profile = definition.get("profile")
    if not isinstance(profile, dict):
        return None
    value = profile.get("value")
    if isinstance(value, str):
        return value
    return value.get("sketch") if isinstance(value, dict) else None


#: Most sweep paths tried before a sweep is given up.
MAX_SWEEP_PATHS = 12
#: A sweep path's end this close (mm) to the profile's plane starts on it.
PATH_ON_PLANE = 0.01
#: Least share of a sweep path's first step that leaves the profile's plane.
PATH_LEAVES = 0.05
#: The point SolidCraft names when a profile pick is in no closed region.
POINT_IN_ERROR = re.compile(r"\[\s*(-?[\d.eE+-]+)\s*,\s*(-?[\d.eE+-]+)\s*\]")


def in_profiles(sketch: Sketch, chosen: list[int], others: list[int], point) -> bool:
    """
    Tell whether a sketch point is in the chains an extrude names.

    Args:
    - sketch: The sketch.
    - chosen: Indices of the chains the extrude names.
    - others: Indices of the sketch's other chains; a point inside one is in an island.
    - point: (u, v) in the sketch.

    Returns:
    - True when the point is inside a chosen chain and outside every other.
    """
    return any(sketch.inside_loop(i, point) for i in chosen) and not any(sketch.inside_loop(i, point) for i in others)


def in_regions(sketch: Sketch, regions: list[dict], point) -> bool:
    """
    Tell whether a sketch point is in the regions an extrude names.

    Args:
    - sketch: The sketch.
    - regions: Each region's ``outer`` chain index and its ``holes``.
    - point: (u, v) in the sketch.

    Returns:
    - True when the point is inside a region's outer chain and outside its holes.
    """
    return any(
        sketch.inside_loop(region["outer"], point) and not any(sketch.inside_loop(hole, point) for hole in region.get("holes", []))
        for region in regions
    )


def on_span(point: np.ndarray, a: np.ndarray, b: np.ndarray) -> bool:
    """
    Tell whether a point lies on the straight span between two others.

    Args:
    - point: The point.
    - a: One end of the span.
    - b: The other end.

    Returns:
    - True when the point is on the span, ends included.
    """
    span = b - a
    length = float(np.linalg.norm(span))
    if length < POINT_TOLERANCE:
        return False
    t = float((point - a) @ span) / length**2
    return -1e-6 <= t <= 1 + 1e-6 and float(np.linalg.norm(a + t * span - point)) < POINT_TOLERANCE


def on_circle(point: np.ndarray, start: np.ndarray, middle: np.ndarray, end: np.ndarray) -> bool:
    """
    Tell whether a point lies on the circle an arc is part of.

    Args:
    - point: The point.
    - start: Where the arc starts.
    - middle: The arc's midpoint.
    - end: Where the arc ends; the same as its start for a full circle.

    Returns:
    - True when the point is on that circle; False when it is not, or the
      three points are in line and so give no circle.
    """
    if np.linalg.norm(start - end) < POINT_TOLERANCE:
        # A full circle: its midpoint is opposite its start. Any direction across it gives its plane's normal.
        centre = (start + middle) / 2.0
        across = point - centre
        normal = np.cross(start - centre, across)
    else:
        u, v = middle - start, end - start
        normal = np.cross(u, v)
        if float(normal @ normal) < POINT_TOLERANCE**2:
            return False
        # The centre is equally far from all three points and in their plane.
        centre = start + (float(v @ v) * np.cross(u, normal) - float(u @ u) * np.cross(v, normal)) / (-2.0 * float(normal @ normal))
    radius = float(np.linalg.norm(start - centre))
    off_plane = abs(float((point - centre) @ normal)) / (float(np.linalg.norm(normal)) or 1.0)
    return radius > POINT_TOLERANCE and off_plane < POINT_TOLERANCE and abs(float(np.linalg.norm(point - centre)) - radius) < POINT_TOLERANCE


def same_edge(edge: dict, a: np.ndarray, b: np.ndarray) -> bool:
    """
    Tell whether a SolidCraft edge is a span the Fusion file records.

    Args:
    - edge: The edge, with ``start``, ``end`` and ``mid``.
    - a: One end of the recorded span.
    - b: The other end.

    Returns:
    - True when the edge has those ends, or is a straight piece of the span.
    """
    start, end, middle = np.array(edge["start"]), np.array(edge["end"]), np.array(edge["mid"])
    if np.linalg.norm(a - b) < POINT_TOLERANCE:
        # A closed edge is recorded by the one point it starts and ends at. SolidCraft
        # starts its own elsewhere and may split it in arcs: an arc of the circle through that point is part of the edge.
        return on_circle(a, start, middle, end)
    forward = np.linalg.norm(start - a) < POINT_TOLERANCE and np.linalg.norm(end - b) < POINT_TOLERANCE
    backward = np.linalg.norm(start - b) < POINT_TOLERANCE and np.linalg.norm(end - a) < POINT_TOLERANCE
    return bool(forward or backward) or (on_span(start, a, b) and on_span(end, a, b) and on_span(middle, a, b))


def is_straight(edge: dict) -> bool:
    """
    Tell whether an edge is a straight line.

    Args:
    - edge: The edge, with ``start``, ``end`` and ``mid``.

    Returns:
    - True when its midpoint is halfway between its ends.
    """
    start, end, middle = np.array(edge["start"]), np.array(edge["end"]), np.array(edge["mid"])
    return float(np.linalg.norm((start + end) / 2.0 - middle)) < POINT_TOLERANCE


def still_edge(edge: dict, target: dict) -> bool:
    """
    Tell whether an edge of a body is one picked earlier, or what is left of it.

    A fillet or chamfer on a neighbouring edge shortens a straight edge, which
    moves its midpoint; what is left still lies on the span it had.

    Args:
    - edge: The edge as the body has it now.
    - target: The edge as it was when it was picked.

    Returns:
    - True when the two have the same midpoint, or the edge is a piece of a straight target.
    """
    if float(np.linalg.norm(np.array(edge["mid"]) - np.array(target["mid"]))) < POINT_TOLERANCE:
        return True
    a, b = np.array(target["start"]), np.array(target["end"])
    return is_straight(target) and all(on_span(np.array(edge[key]), a, b) for key in ("start", "end", "mid"))


def leaving(edge: dict, key: str) -> np.ndarray | None:
    """
    Find the direction an edge sets off in from one of its ends.

    Args:
    - edge: The edge, with ``start``, ``end`` and ``mid``.
    - key: ``start`` or ``end``: the end to set off from.

    Returns:
    - The unit direction, taking a curved edge for an arc through its three
      points; None for an edge of no length or one closed on itself.
    """
    here, there = np.array(edge[key]), np.array(edge["end" if key == "start" else "start"])
    middle = np.array(edge["mid"])
    if float(np.linalg.norm(there - here)) < POINT_TOLERANCE:
        return None
    if is_straight(edge):
        return (there - here) / np.linalg.norm(there - here)
    u, v = middle - here, there - here
    normal = np.cross(u, v)
    if float(normal @ normal) < POINT_TOLERANCE**2:
        return None
    # The centre is equally far from all three points and in their plane; the arc leaves square to its radius.
    centre = here + (float(v @ v) * np.cross(u, normal) - float(u @ u) * np.cross(v, normal)) / (-2.0 * float(normal @ normal))
    tangent = np.cross(normal, here - centre)
    tangent /= np.linalg.norm(tangent)
    return tangent if float(tangent @ u) > 0 else -tangent


def smooth_runs(edges: list[dict]) -> list[list[dict]]:
    """
    Group edges into runs in which each edge runs on into the next without a sharp turn.

    Args:
    - edges: Edges of the bodies, each with its ``body``.

    Returns:
    - The runs, each a list of edges; an edge no other runs on from is a run of one.
    """
    run_of = list(range(len(edges)))

    def root(index: int) -> int:
        """
        Find the run an edge is in.

        Args:
        - index: The edge's place in `edges`.

        Returns:
        - The place of the edge that stands for its run.
        """
        while run_of[index] != index:
            index = run_of[index]
        return index

    for i, first in enumerate(edges):
        for j in range(i + 1, len(edges)):
            second = edges[j]
            if first.get("body") != second.get("body"):
                continue
            for a in ("start", "end"):
                for b in ("start", "end"):
                    if float(np.linalg.norm(np.array(first[a]) - np.array(second[b]))) >= POINT_TOLERANCE:
                        continue
                    out, back = leaving(first, a), leaving(second, b)
                    # Two edges that leave their shared end in opposite directions run straight on into one another.
                    # Straight on gives -1; the limit allows the turn SolidCraft still carries on through.
                    if out is not None and back is not None and float(out @ back) < -SMOOTH:
                        run_of[root(j)] = root(i)
    runs: dict[int, list[dict]] = {}
    for index, edge in enumerate(edges):
        runs.setdefault(root(index), []).append(edge)
    return list(runs.values())


def edge_groups(runs: list[list[dict]], limit: int) -> list[list[list[dict]]]:
    """
    Pack runs of edges into groups of at most a given number of edges.

    Runs are kept whole, since SolidCraft carries a fillet along a run; a run
    longer than the limit is a group of its own. Runs keep their order.

    Args:
    - runs: The runs of edges.
    - limit: The most edges a group holds.

    Returns:
    - The groups, each a list of runs.
    """
    groups: list[list[list[dict]]] = []
    count = 0
    for run in runs:
        if not groups or count + len(run) > limit:
            groups.append([])
            count = 0
        groups[-1].append(run)
        count += len(run)
    return groups


def axis_angle(rotation: np.ndarray) -> tuple[list[float], float] | None:
    """
    Describe a rotation matrix as a turn about an axis.

    Args:
    - rotation: The 3x3 matrix.

    Returns:
    - The axis and the angle in degrees (angle 0 for no rotation), or None
      when the matrix mirrors, scales or shears and so is no rotation.
    """
    if not np.allclose(rotation @ rotation.T, np.eye(3), atol=1e-6) or np.linalg.det(rotation) < 0:
        return None
    angle = math.acos(max(-1.0, min(1.0, (float(np.trace(rotation)) - 1.0) / 2.0)))
    if angle < 1e-9:
        return [0.0, 0.0, 1.0], 0.0
    if math.pi - angle < 1e-6:
        # A half turn: the axis is the direction the rotation leaves alone.
        column = (rotation + np.eye(3))[:, int(np.argmax(np.diag(rotation)))]
        return numbers(column / np.linalg.norm(column), 9), 180.0
    axis = np.array([rotation[2, 1] - rotation[1, 2], rotation[0, 2] - rotation[2, 0], rotation[1, 0] - rotation[0, 1]])
    return numbers(axis / np.linalg.norm(axis), 9), round(math.degrees(angle), 9)


def chains_of_one(sketch: Sketch) -> list[Curve]:
    """
    List a drawn sketch's curves a path can be made of, each once.

    Args:
    - sketch: A drawn sketch.

    Returns:
    - Its drawn curves that are not construction, slits or circles.
    """
    slits, taken, found = sketch.slits(), set(), []
    for curve in sketch.curves.values():
        drawn = sketch.drawn_ids.get(curve.id)
        if drawn and drawn not in taken and not curve.construction and curve.id not in slits and curve.kind != "circle":
            taken.add(drawn)
            found.append(curve)
    return found


def chains(sketch: Sketch) -> list[tuple[list[Curve], tuple[float, float], tuple[float, float]]]:
    """
    Group a drawn sketch's curves into chains joined end to end.

    Args:
    - sketch: A drawn sketch.

    Returns:
    - Each chain's curves in order, and the points it starts and ends at;
      a closed chain starts and ends at the same point.
    """
    slits, taken, left = sketch.slits(), set(), []
    for curve in sketch.curves.values():
        drawn = sketch.drawn_ids.get(curve.id)
        if drawn and drawn not in taken and not curve.construction and curve.id not in slits and curve.kind != "circle":
            taken.add(drawn)
            left.append(curve)
    found = []
    while left:
        chain = [left.pop(0)]
        head, tail = chain[0].polyline()[0], chain[0].polyline()[-1]
        grown = True
        while grown:
            grown = False
            for curve in left:
                start, end = curve.polyline()[0], curve.polyline()[-1]
                if math.dist(start, tail) < SNAP or math.dist(end, tail) < SNAP:
                    chain.append(curve)
                    tail = end if math.dist(start, tail) < SNAP else start
                elif math.dist(start, head) < SNAP or math.dist(end, head) < SNAP:
                    chain.insert(0, curve)
                    head = end if math.dist(start, head) < SNAP else start
                else:
                    continue
                left.remove(curve)
                grown = True
                break
        found.append((chain, head, tail))
    return found


@dataclass
class EdgeTreatment:
    """
    How a kind of edge feature is rebuilt: a fillet or a chamfer.
    """

    #: The SolidCraft command, and the name of its size parameter.
    command: str
    size: str
    #: The slot the size's parameter fills in the Fusion feature.
    role: str
    #: The word for doing it, and the word for the feature.
    verb: str
    noun: str
    #: How far the old edge is left off the finished surface, per unit of size, when the faces meet at 90 degrees.
    offset: float

    def measure(self, size: float) -> str:
        """
        Write a size for the report.

        Args:
        - size: The radius or distance, in millimetres.

        Returns:
        - ``R2.5`` for a fillet, ``2.5 mm`` for a chamfer.
        """
        return f"R{round(size, 4)}" if self.size == "radius" else f"{round(size, 4)} mm"


#: How a symmetric extrude's distance is read: on each side, as the converter sends it.
PER_SIDE = "legacy_per_side"
FILLET = EdgeTreatment("solid.fillet", "radius", "Radius", "round", "fillet", math.sqrt(2.0) - 1.0)
CHAMFER = EdgeTreatment("solid.chamfer", "distance", "Distance", "chamfer", "chamfer", 1.0 / math.sqrt(2.0))


class EndSnapper:
    """
    Moves computed arc ends onto the line ends they were meant to meet.

    An arc is stored as centre, radius and angles, so its ends are computed and
    can miss the line ends they should meet by a rounding error, which leaves
    an outline open.
    """

    def __init__(self, sketch: Sketch) -> None:
        """
        Collect the ends of the sketch's lines.

        Args:
        - sketch: The sketch being drawn.
        """
        self.anchors = [
            numbers(end) for curve in sketch.curves.values() if curve.kind == "line" for end in (curve.polyline()[0], curve.polyline()[-1])
        ]

    def snap(self, point) -> list[float]:
        """
        Move a point onto a known end if it is close enough to be meant for it.

        Args:
        - point: (u, v) in the sketch.

        Returns:
        - The end it belongs on, or the point itself, which then becomes a known end.
        """
        point = numbers(point)
        near = min(self.anchors, key=lambda anchor: math.dist(anchor, point), default=point)
        if math.dist(near, point) < SNAP:
            return near
        self.anchors.append(point)
        return point


@dataclass
class ExtrudeJob:
    """
    One extrude being worked out: what is known, and what had to be inferred.
    """

    feature: Feature
    sketch: Sketch
    operation: str
    #: The finished solid, and the document's bodies as rebuilt so far.
    final: Mesh | None
    current: Mesh | None
    #: What the finished solid was asked for, for the report.
    inferred: list[str] = field(default_factory=list)

    def changes(self, point, sign: float) -> bool:
        """
        Ask the finished solid whether this extrude acted at a sketch point.

        Args:
        - point: (u, v) in the sketch.
        - sign: Which side of the sketch plane to look on: 1 along its normal, -1 against.

        Returns:
        - True when, just off the sketch there, a cut has removed material or
          a join or new body has added it.
        """
        probe = self.sketch.world(point) + sign * PROBE * self.sketch.normal
        in_current = self.current is not None and self.current.inside(probe)
        if self.operation == "cut":
            return in_current and not self.final.inside(probe)
        return self.final.inside(probe) and not in_current

    def changes_either_side(self, point) -> bool:
        """
        Ask the finished solid whether this extrude acted on either side of a sketch point.

        Args:
        - point: (u, v) in the sketch.

        Returns:
        - True when it did, along the normal or against it.
        """
        return self.changes(point, 1) or self.changes(point, -1)


def length_mm(text) -> float | None:
    """
    Read a length as the file writes it.

    Args:
    - text: Such as ``-10.00 mm`` or ``2.5 cm``.

    Returns:
    - The length in millimetres, or None when it is not one.
    """
    match = re.fullmatch(r"\s*([-+]?[\d.]+(?:e[-+]?\d+)?)\s*(mm|cm|m|in)?\s*", str(text))
    if match is None:
        return None
    scale = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "in": 25.4, None: 1.0}[match.group(2)]
    return float(match.group(1)) * scale


def cylinder_size(definition: dict) -> tuple[float, float, str | None] | None:
    """
    Read a cylinder primitive's size.

    cadmpeg decodes some fully (radius, height, operation); of the others it
    gives only the two dimensions, height first (negative when it runs the
    other way, which the placement settles) and then the diameter.

    Args:
    - definition: The feature's definition, as cadmpeg decodes it.

    Returns:
    - Radius and height in millimetres and the operation, which is None
      when the file does not say; None when the size is not decoded.
    """
    solid = definition.get("solid") or {}
    if solid.get("kind") == "cylinder" and solid.get("radius") and solid.get("height"):
        return float(solid["radius"]), abs(float(solid["height"])), OPERATIONS.get(definition.get("op"))
    values = [length_mm(value) for value in (definition.get("parameters") or {}).values()]
    if len(values) == 2 and None not in values and values[0] and values[1]:
        return abs(values[1]) / 2.0, abs(values[0]), None
    return None


def cylinder_samples(base: np.ndarray, axis: np.ndarray, radius: float, height: float) -> np.ndarray:
    """
    Spread points through a cylinder, clear of its surface.

    Args:
    - base: The centre of its bottom.
    - axis: Its unit direction, bottom to top.
    - radius: Its radius.
    - height: Its height.

    Returns:
    - The points, one per row.
    """
    side = np.cross(axis, [1.0, 0.0, 0.0] if abs(axis[0]) < 0.9 else [0.0, 1.0, 0.0])
    side /= np.linalg.norm(side)
    other = np.cross(axis, side)
    points = []
    for along in (0.1, 0.3, 0.5, 0.7, 0.9):
        centre = base + along * height * axis
        points.append(centre)
        for out in (0.35, 0.7, 0.92):
            for turn in np.linspace(0.0, 2.0 * math.pi, 8, endpoint=False) + 0.3:
                points.append(centre + out * radius * (math.cos(turn) * side + math.sin(turn) * other))
    return np.array(points)


def cylinder_agreement(samples: np.ndarray, operation: str, final: Mesh, current: Mesh | None) -> float | None:
    """
    Measure how well a primitive placed one way agrees with the original solid.

    Args:
    - samples: Points through the primitive.
    - operation: ``new``, ``join`` or ``cut``.
    - final: The original solid.
    - current: The bodies before the primitive, or None when there are none.

    Returns:
    - The share of the points the original agrees with: inside it for
      material added, outside it for material cut; None for a cut that would
      remove almost nothing.
    """
    if operation != "cut":
        return sum(final.inside(point) for point in samples) / len(samples)
    if current is None:
        return None
    cut = [point for point in samples if current.inside(point)]
    if len(cut) < 0.1 * len(samples):
        return None
    return sum(not final.inside(point) for point in cut) / len(cut)


def revolve_regions(sketch: Sketch, regions: list[list], origin: np.ndarray, direction: np.ndarray, operation: str, final: Mesh | None, current: Mesh | None) -> list[int]:
    """
    Pick the sketch regions a revolve turns.

    Args:
    - sketch: The sketch.
    - regions: Sample points of each of its regions.
    - origin: A point on the revolve's axis.
    - direction: The axis's unit direction.
    - operation: ``new``, ``join`` or ``cut``.
    - final: The original solid, or None.
    - current: The bodies before the revolve, or None.

    Returns:
    - Indexes of the regions wholly on one side of the axis that the original
      shows as material added (or, for a cut, removed); every region on one
      side when there is no original to tell.
    """
    side = np.cross(direction, sketch.normal)
    chosen = []
    for index, points in enumerate(regions):
        world = [sketch.world(p) for p in points]
        offsets = [(p - origin) @ side for p in world]
        if min(offsets) < -POINT_TOLERANCE and max(offsets) > POINT_TOLERANCE:
            continue
        if final is None:
            chosen.append(index)
        elif operation == "cut":
            if current is not None and sum(current.inside(p) and not final.inside(p) for p in world) > len(world) / 2:
                chosen.append(index)
        elif sum(final.inside(p) and (current is None or not current.inside(p)) for p in world) > len(world) / 2:
            chosen.append(index)
    return chosen


def solid_agreement(mesh: Mesh, final: Mesh, steps: int = 9) -> float:
    """
    Measure how alike two solids are.

    Args:
    - mesh: One solid.
    - final: The other, whose bounds the points are spread through.
    - steps: Points per side of the grid.

    Returns:
    - The share of grid points both put on the same side, inside or out.
    """
    corners = np.concatenate([final.a, final.a + final.ab, final.a + final.ac])
    low, high = corners.min(axis=0), corners.max(axis=0)
    grid = np.linspace(0.04, 0.96, steps)
    agree = total = 0
    for i in grid:
        for j in grid:
            for k in grid:
                point = low + (high - low) * np.array([i, j, k])
                agree += mesh.inside(point) == final.inside(point)
                total += 1
    return agree / total


def end_anchored(centre: np.ndarray, axis: np.ndarray, radius: float, current: Mesh | None) -> bool:
    """
    Tell whether an end of a cylinder lies on an origin plane or on a face of the body so far.

    Args:
    - centre: The centre of the end.
    - axis: The cylinder's unit direction.
    - radius: Its radius.
    - current: The bodies before the cylinder, or None when there are none.

    Returns:
    - True when it does.
    """
    world = int(np.argmax(np.abs(axis)))
    if abs(abs(axis[world]) - 1.0) < 1e-6 and abs(centre[world]) < POINT_TOLERANCE:
        return True
    if current is None:
        return False
    side = np.cross(axis, [1.0, 0.0, 0.0] if abs(axis[0]) < 0.9 else [0.0, 1.0, 0.0])
    side /= np.linalg.norm(side)
    other = np.cross(axis, side)
    step = min(PROBE, radius / 4.0) * axis
    for out in (side, other, -side, -other):
        point = centre + 0.5 * radius * out
        if current.inside(point + step) != current.inside(point - step):
            return True
    return False


class Builder:
    """
    Replays one document's timeline into a session.
    """

    def __init__(self, session: Session, part: Part, work: Path, components: list[Design], shown: Progress, split_edges: int = 0) -> None:
        """
        Get ready to rebuild a document.

        Args:
        - session: The SolidCraft session to build in.
        - part: The document, and where its outcomes are recorded.
        - work: A folder for temporary files.
        - components: The linked documents, built as components already; a Component Insert places them.
        - shown: The progress display.
        - split_edges: A fillet or chamfer of more edges than this is made in
          groups of at most this many; 0 tries all its edges as one first.
        """
        self.session = session
        self.split_edges = split_edges
        self.shown = shown
        self.part = part
        self.design = part.design
        self.work = work
        self.components = components
        self.prefix = f"{self.design.name}: " if self.design.linked else ""
        #: Fusion parameter name -> the name it has in SolidCraft.
        self.names: dict[str, str] = {}
        self.before = {body.get("name") for body in session.bodies()}
        #: Names of the bodies this document has made so far.
        self.bodies: list[str] = []
        #: Fusion body (``f3d:brep:entity#2``) -> the SolidCraft bodies that stand for it.
        self.fusion_bodies: dict[str, list[str]] = {}
        #: Bodies made by entries that do not say which Fusion body they made,
        #: oldest first; the next Fusion body met that has none takes the newest.
        self.unclaimed: list[str] = []
        #: The timeline entry being rebuilt.
        self.feature: Feature | None = None
        self.last_sketch: Sketch | None = None
        #: The sketches drawn so far, in order.
        self.drawn: list[Sketch] = []
        #: How many Component Insert entries have been met.
        self.inserts = 0

    # Bookkeeping
    def label(self, feature: Feature) -> str:
        """
        Name a feature as it will appear in SolidCraft's timeline.

        Args:
        - feature: The Fusion timeline entry.

        Returns:
        - Fusion's own name, prefixed with the document's for a linked document.
        """
        return f"{self.prefix}{feature.name}"

    def done(self, feature: Feature, status: str, detail: str = "") -> None:
        """
        Record what became of a timeline entry.

        Args:
        - feature: The entry.
        - status: One of the outcome statuses.
        - detail: What was done, or why it was not.
        """
        self.part.outcomes.append(Outcome(feature.name, status, detail))
        log = logger.error if status == FAILED else logger.info
        log("%s: %s %s: %s", self.design.name, feature.name, status, detail)

    def refresh(self) -> list[dict]:
        """
        Measure the bodies this document has made.

        Returns:
        - SolidCraft's record of each; `bodies` is updated to their names.
        """
        own = [body for body in self.session.bodies() if body.get("name") not in self.before]
        self.bodies = [body["name"] for body in own]
        return own

    def current(self) -> Mesh | None:
        """
        Export this document's bodies as they stand.

        Returns:
        - Their triangles, or None when the document has no body yet.
        """
        return self.session.mesh(self.bodies, self.work / f"{slug(self.design.name)}.current.stl")

    def volume(self) -> float:
        """
        Measure the volume of this document's bodies.

        Returns:
        - Their total volume in cubic millimetres.
        """
        return sum(body.get("volume_mm3") or 0.0 for body in self.refresh())

    def expression(self, feature: Feature, role: str, value_mm: float) -> str:
        """
        Write a feature's value as SolidCraft should hold it.

        Args:
        - feature: The feature.
        - role: The slot the value fills, such as ``AlongDistance``.
        - value_mm: The value, in millimetres.

        Returns:
        - The name of the parameter filling that slot when it has that value, else the value itself.
        """
        parameter = feature.parameter(role)
        if parameter is not None and parameter.name in self.names and abs(abs(parameter.value) * 10.0 - abs(value_mm)) < 1e-6:
            return self.names[parameter.name]
        return f"{round(abs(value_mm), 6)} mm"

    # The timeline
    def run(self) -> None:
        """
        Rebuild the document: its parameters, then each timeline entry in order.
        """
        logger.info("%s: rebuilding %d timeline steps", self.design.name, len(self.design.features))
        self.parameters()
        for feature in self.design.features:
            self.shown.start(f"{self.design.name}: {feature.name}")
            self.build(feature)
            outcome = self.part.outcomes[-1]
            self.shown.finish(f"{self.design.name}: {feature.name}", outcome.status)
            solid = measured(self.refresh())
            if solid is not None and feature.kind != "Sketch":
                volume = "open surfaces" if solid.volume is None else f"{solid.volume:.0f} mm3"
                outcome.detail += f"  [now {solid.size} mm, {volume}]"
        self.part.result = measured(self.refresh())
        logger.info("%s: rebuilt; result %s", self.design.name, self.part.result)

    def build(self, feature: Feature) -> None:
        """
        Rebuild one timeline entry, recording its outcome whatever happens.

        Args:
        - feature: The entry.
        """
        builders = {
            "Sketch": self.sketch,
            "Extrude": self.extrude,
            "Fillet": self.fillet,
            "Chamfer": self.chamfer,
            "Sweep": self.sweep,
            "Hole": self.hole,
            "CylinderPrimitive": self.cylinder,
            "Revolve": self.revolve,
            "Shell": self.shell,
            "WorkPlane": self.work_plane,
            "Component Insert": self.component_insert,
        }
        self.feature = feature
        build = builders.get(feature.kind)
        if build is None:
            self.done(feature, SKIPPED, f"{feature.kind or 'unknown'} features are not rebuilt yet")
            return
        try:
            late = self.late_dimensions(feature) if feature.kind != "Sketch" else ""
            build(feature)
        except FEATURE_ERRORS as error:
            logger.exception("%s: %s could not be rebuilt", self.design.name, feature.name)
            self.done(feature, FAILED, f"{type(error).__name__}: {error}")
            return
        self.part.outcomes[-1].detail += late

    def late_dimensions(self, feature: Feature) -> str:
        """
        Place the sketch dimensions the file lists with a feature that is not a sketch.

        A dimension added to a sketch after later features were made is listed
        with the last of those, not with its sketch. The feature's own sketch
        is tried first, then the others, newest first.

        Args:
        - feature: A timeline entry that is not a sketch.

        Returns:
        - A clause for the report, starting with ``; ``; empty when the feature lists no sketch dimension.
        """
        waiting = [p for p in getattr(feature.ez, "parameters", None) or [] if DIMENSION_ROLE.match(p.role or "")]
        listed, homes = len(waiting), []
        own = self.sketch_of(feature) if self.drawn else None
        for sketch in ([own] if own is not None else []) + [s for s in reversed(self.drawn) if s is not own]:
            if not waiting:
                break
            mark = len(self.session.script)
            ok, error = self.session.execute("sketch.edit", {"sketch": sketch.drawn_as})
            if not ok:
                logger.error("%s: %s could not be opened again for the dimensions of %s: %s", self.design.name, sketch.drawn_as, feature.name, error)
                continue
            left = Constrainer(self.session, sketch, self.design.name).dimensions(waiting, self.names, Carried())
            self.session.execute("sketch.finish", {})
            if len(left) < len(waiting):
                homes.append(sketch.drawn_as)
            else:
                # Nothing was added: opening and closing the sketch need not be in the script.
                del self.session.script[mark:]
            waiting = left
        if not listed:
            return ""
        logger.info("%s: %s lists %d sketch dimensions; %d placed on %s", self.design.name, feature.name, listed, listed - len(waiting), homes or "no sketch")
        placed = f"{listed - len(waiting)} of {listed} sketch dimensions the file lists with it placed by their value"
        return f"; {placed} on {', '.join(homes)}" if homes else f"; {placed}"

    def parameters(self) -> None:
        """
        Create the document's parameters in SolidCraft.
        """
        self.shown.start(f"{self.design.name}: parameters")
        prefix = f"{slug(self.design.name)}_" if self.design.linked else ""
        wanted = {p.name: f"{prefix}{p.name}" for p in self.design.parameters if p.unit in PARAM_UNITS}
        for parameter in self.design.parameters:
            self.set_parameter(parameter, wanted, bool(prefix))
        self.shown.finish(f"{self.design.name}: {len(self.names)} of {len(self.design.parameters)} parameters")
        logger.info("%s: %d of %d parameters set", self.design.name, len(self.names), len(self.design.parameters))

    def set_parameter(self, parameter, wanted: dict[str, str], renamed: bool) -> None:
        """
        Create one parameter in SolidCraft.

        Args:
        - parameter: The Fusion parameter.
        - wanted: Fusion parameter name -> the name it gets in SolidCraft.
        - renamed: Whether names differ, so expressions must be rewritten to match.
        """
        if parameter.name not in wanted:
            logger.error("%s: parameter %s has unit %r, which SolidCraft does not have", self.design.name, parameter.name, parameter.unit)
            self.part.notes.append(f"parameter {parameter.name} has unit {parameter.unit!r}; left out")
            return
        expression = parameter.expression
        if renamed:
            expression = re.sub(r"[A-Za-z_]\w*", lambda m: wanted.get(m.group(0), m.group(0)), expression)
        params = {"name": wanted[parameter.name], "expression": expression, "unit": parameter.unit}
        if parameter.comment:
            params["comment"] = parameter.comment
        ok, error = self.session.execute("parameters.change", params)
        if ok:
            self.names[parameter.name] = wanted[parameter.name]
        else:
            logger.error("%s: parameter %s = %r was refused: %s", self.design.name, parameter.name, parameter.expression, error)
            self.part.notes.append(f"parameter {parameter.name} = {parameter.expression!r} was refused: {error}")

    def component_insert(self, feature: Feature) -> None:
        """
        Account for a Component Insert; the linked documents were built as components already.

        Args:
        - feature: The timeline entry.
        """
        index, self.inserts = self.inserts, self.inserts + 1
        if not self.components:
            self.done(feature, SKIPPED, "the inserted document is not in the archive")
            return
        if index >= len(self.design.placements):
            names = ", ".join(component.name for component in self.components)
            self.done(feature, INFERRED, f"component {names} (left at the origin; the file gives no placement for this insert)")
            return
        source, matrix = self.design.placements[index]
        component = next((c for c in self.components if c.source == source), None)
        if component is None:
            self.done(feature, SKIPPED, f"the inserted document {source} is not in the archive")
            return
        status, where = self.place(component, matrix)
        self.done(feature, status, f"component {component.name} {where}")

    def place(self, component: Design, matrix: np.ndarray) -> tuple[str, str]:
        """
        Move a component to where the file places it.

        Args:
        - component: The linked document, built as a component at the origin.
        - matrix: Its placement: a 4x4 matrix, millimetres.

        Returns:
        - The outcome status, and where the component now is, for the report.
        """
        if np.allclose(matrix, np.eye(4), atol=PLACEMENT_TOLERANCE):
            return EXACT, "at the origin, where the file places it"
        turn = axis_angle(matrix[:3, :3])
        if turn is None:
            return FAILED, "left at the origin: its placement mirrors or scales it, which is not rebuilt"
        axis, angle = turn
        # SolidCraft grounds a design's first component and refuses to move it unless told to.
        params: dict = {"occurrence": f"{component.name}:1", "space": "world", "translate": numbers(matrix[:3, 3]), "move_grounded": True}
        if angle:
            params |= {"axis": axis, "angle": f"{angle} deg"}
        ok, result = self.session.execute("occurrence.move", params)
        if not ok:
            return FAILED, f"left at the origin: {result}"
        # SolidCraft answers with the placement it holds, column by column.
        held = np.array(result.get("transform", []), float) if isinstance(result, dict) else np.empty(0)
        if held.shape != (4, 4) or not np.allclose(held.T, matrix, atol=PLACEMENT_TOLERANCE):
            logger.error("%s: %s was moved to %s, not %s", self.design.name, component.name, held.tolist(), matrix.tolist())
            return FAILED, "moved, but SolidCraft holds a placement other than the file's"
        moved = f"moved {numbers(matrix[:3, 3])} mm" + (f" and turned {angle} deg about {axis}" if angle else "")
        return EXACT, f"{moved}, as the file places it"

    # Sketches
    def sketch(self, feature: Feature) -> None:
        """
        Draw a sketch on its own plane.

        Args:
        - feature: The timeline entry.
        """
        sketch = self.design.sketches.get(feature.definition.get("sketch", ""))
        if sketch is None or not sketch.curves:
            self.done(feature, SKIPPED, "no curves were decoded for this sketch")
            return
        name = self.label(feature)
        ok, error = self.session.execute("sketch.create", {"plane": self.plane(sketch), "name": name})
        if not ok:
            self.done(feature, FAILED, str(error))
            return
        drawn, refused = self.draw(sketch)
        conics = self.draw_conics(sketch)
        sketch.drawn_as = name
        carried = Constrainer(self.session, sketch, self.design.name).run(list(getattr(feature.ez, "parameters", None) or []), self.names)
        self.session.execute("sketch.finish", {})
        self.last_sketch = sketch
        self.drawn.append(sketch)
        detail = f"{drawn} curves on its own plane" + (f", {refused} curves refused" if refused else "") + f"; {carried.summary()}"
        if conics:
            detail += f"; {conics} conic curve(s) not decoded, drawn from their points with rho 0.5 (the file's rho is not read)"
        # A dimension is put on a curve of its size, which the file does not name.
        self.done(feature, FAILED if drawn == 0 else INFERRED if carried.dimensions or conics else EXACT, detail)

    def draw_conics(self, sketch: Sketch) -> int:
        """
        Draw the conic curves cadmpeg left out of a sketch, from the points it kept.

        Args:
        - sketch: The sketch, already created and active.

        Returns:
        - How many conics were drawn.
        """
        drawn = 0
        for start, apex, end in conic_guesses(sketch):
            params = {"start": numbers(start), "end": numbers(end), "apex": numbers(apex)}
            ok, result = self.session.execute("sketch.conic", params)
            if not ok:
                logger.error("%s: the conic %s of %s was refused: %s", self.design.name, params, sketch.id, result)
                continue
            logger.info("%s: %s: drew a conic %s, which cadmpeg did not decode", self.design.name, sketch.id, params)
            drawn += 1
        return drawn

    @staticmethod
    def plane(sketch: Sketch) -> object:
        """
        Describe a sketch's plane for `sketch.create`.

        Args:
        - sketch: The sketch.

        Returns:
        - ``XY`` when it is that plane, else its origin and axes.
        """
        axes = np.round([sketch.x_dir, sketch.y_dir], 9)
        if not np.any(np.abs(sketch.origin) > 1e-9) and np.array_equal(axes, [[1, 0, 0], [0, 1, 0]]):
            return "XY"
        return {"origin": numbers(sketch.origin), "x_dir": numbers(sketch.x_dir, 9), "y_dir": numbers(sketch.y_dir, 9)}

    def draw(self, sketch: Sketch) -> tuple[int, int]:
        """
        Draw a sketch's lines, arcs and circles, once each.

        Args:
        - sketch: The sketch, already created and active.

        Returns:
        - How many curves were drawn, and how many SolidCraft refused.
        """
        slits, snapper = sketch.slits(), EndSnapper(sketch)
        #: Shape of a curve -> the id SolidCraft gave it; curves drawn on top of one another share one.
        seen: dict[tuple, str] = {}
        sketch.drawn_ids = {}
        drawn = refused = 0
        for curve in sketch.curves.values():
            identity = curve.identity()
            if identity in seen:
                if seen[identity]:
                    sketch.drawn_ids[curve.id] = seen[identity]
                continue
            made, ok = [], True
            # A spline is drawn as several pieces; it counts as drawn when all of them are.
            for command, params in self.curve_commands(curve, snapper):
                if curve.construction or curve.id in slits:
                    params["construction"] = True
                done, result = self.session.execute(command, params)
                if not done:
                    logger.error("%s: a %s of %s was refused: %s", self.design.name, curve.kind, sketch.id, result)
                made += result.get("created", {}).get("curves", []) if done and isinstance(result, dict) else []
                ok = ok and done
            seen[identity] = made[0] if made else ""
            if made:
                sketch.drawn_ids[curve.id] = made[0]
            drawn, refused = drawn + ok, refused + (not ok)
        return drawn, refused

    @staticmethod
    def curve_commands(curve: Curve, snapper: EndSnapper) -> list[tuple[str, dict]]:
        """
        Work out the commands that draw one curve.

        Args:
        - curve: The curve.
        - snapper: Moves arc and spline ends onto the line ends they meet.

        Returns:
        - Each command id and its parameters: one for a line, arc or circle, one
          per Bezier piece for a spline.
        """
        if curve.kind == "nurbs":
            pieces = bezier_pieces(curve.data)
            if pieces is None:
                # Rational or above degree 5: drawn through points on it, close but not exact.
                through = [numbers(p) for p in curve.polyline()]
                through[0], through[-1] = snapper.snap(through[0]), snapper.snap(through[-1])
                return [("sketch.spline.fit_point", {"points": through})]
            commands = []
            for number, piece in enumerate(pieces):
                points = [numbers(p) for p in piece]
                if number == 0:
                    points[0] = snapper.snap(piece[0])
                if number == len(pieces) - 1:
                    points[-1] = snapper.snap(piece[-1])
                if number:
                    points[0] = commands[-1][1]["points"][-1]
                commands.append(("sketch.spline.control_point" if len(piece) == 4 else "sketch.spline.control_point_5", {"points": points}))
            return commands
        points = curve.polyline()
        if curve.kind == "line":
            return [("sketch.line", {"points": [numbers(points[0]), numbers(points[-1])]})]
        centre = numbers([curve.data["center"]["u"], curve.data["center"]["v"]])
        if curve.kind == "circle":
            return [("sketch.circle.center", {"center": centre, "radius": round(curve.data["radius"], 6)})]
        return [("sketch.arc.center_point", {"center": centre, "start": snapper.snap(points[0]), "end": snapper.snap(points[-1])})]

    def sketch_of(self, feature: Feature) -> Sketch | None:
        """
        Find the sketch a feature works from.

        Args:
        - feature: The feature.

        Returns:
        - The drawn sketch it names, or one among its dependencies, or the one
          drawn before it; None when no sketch has been drawn.
        """
        definition = feature.definition
        named = profile_sketch(definition) or definition.get("properties", {}).get("profile")
        candidates = [named] + [self.design.feature_ids[d].definition.get("sketch") for d in feature.dependencies if d in self.design.feature_ids]
        for candidate in candidates:
            sketch = self.design.sketches.get(candidate or "")
            if sketch is not None and sketch.drawn_as:
                return sketch
        return self.last_sketch

    # Sketch regions
    def regions(self, sketch: Sketch) -> list[list[tuple[float, float]]]:
        """
        List a sketch's regions as SolidCraft finds them.

        SolidCraft does not list a sketch's regions, so a trial extrude picking
        every sample point is made, read back for the region each pick resolved
        to, and undone.

        Args:
        - sketch: A drawn sketch.

        Returns:
        - The sample points in each region; empty when the sketch has no closed region.
        """
        if sketch.regions is not None:
            return sketch.regions
        candidates = list(dict.fromkeys(tuple(numbers(p)) for p in sketch.sample_points()))
        listed = self.listed_regions(sketch, candidates)
        if listed is not None:
            sketch.regions = listed
            logger.debug("%s: %s has %d regions, as SolidCraft lists them", self.design.name, sketch.drawn_as, len(listed))
            return sketch.regions
        sketch.regions = []
        points = self.trial_extrude(sketch, candidates)
        if not points:
            return sketch.regions
        keys = self.trial_regions(len(points))
        grouped: dict[str, list] = {}
        for point, key in zip(points, keys, strict=False):
            grouped.setdefault(str(sorted(key) if isinstance(key, list) else key), []).append(point)
        sketch.regions = list(grouped.values()) if keys else []
        logger.debug("%s: %s has %d regions", self.design.name, sketch.drawn_as, len(sketch.regions))
        return sketch.regions

    def listed_regions(self, sketch: Sketch, points: list) -> list[list[tuple[float, float]]] | None:
        """
        Sort sample points into the regions SolidCraft lists for a sketch.

        Newer builds list a sketch's regions with ``sketch.inspect`` and refuse
        an extrude with more picks than the sketch has regions, which the trial
        extrude needs.

        Args:
        - sketch: A drawn sketch.
        - points: Candidate picks, (u, v).

        Returns:
        - The sample points in each region, or None when SolidCraft does not
          list regions or one cannot be drawn, so the trial extrude is used.
        """
        ok, info = self.session.execute("sketch.inspect", {"sketch": sketch.drawn_as}, record=False)
        if not ok or not isinstance(info, dict) or "profiles" not in info:
            return None
        grouped = group_points(info, points)
        if grouped is None:
            logger.info("%s: the regions SolidCraft lists for %s could not all be drawn; trying a trial extrude", self.design.name, sketch.drawn_as)
        return grouped

    def trial_extrude(self, sketch: Sketch, points: list) -> list:
        """
        Extrude every point that is in a region of a sketch, as a trial left in place.

        SolidCraft refuses the whole extrude when one pick is in no closed
        region and names that point; it is dropped and the rest tried again.

        Args:
        - sketch: A drawn sketch.
        - points: Candidate picks, (u, v).

        Returns:
        - The picks SolidCraft accepted, in order; empty when no trial was made.
        """
        while points:
            params = {"sketch": sketch.drawn_as, "profiles": [{"point": list(p)} for p in points], "distance": 1, "operation": "new", "name": "__probe"}
            ok, error = self.session.execute("solid.extrude", params, record=False)
            if ok:
                return points
            at = POINT_IN_ERROR.search(str(error))
            if at is None:
                logger.error("%s: the trial extrude of %s failed: %s", self.design.name, sketch.drawn_as, error)
                return []
            bad = (float(at.group(1)), float(at.group(2)))
            points.remove(min(points, key=lambda p: math.dist(p, bad)))
        return []

    def trial_regions(self, picks: int) -> list:
        """
        Read back which region each pick of the trial extrude resolved to, and undo the trial.

        Args:
        - picks: How many picks the trial had.

        Returns:
        - One key per pick (the region's curve loop or its index, depending
          on how SolidCraft stored it), or an empty list when it stored something else.
        """
        ok, info = self.session.execute("timeline.inspect", {"feature": "__probe"}, record=False)
        self.session.undo()
        profiles = info.get("definition", {}).get("profiles", {}) if ok and isinstance(info, dict) else {}
        keys = profiles.get("loops") or profiles.get("indices") or []
        if len(keys) != picks:
            logger.error("%s: SolidCraft stored %d regions for %d picks: %s", self.design.name, len(keys), picks, profiles.get("type"))
            return []
        return keys

    # Extrudes
    def extrude(self, feature: Feature) -> None:
        """
        Rebuild an extrude: its regions, its extent and its operation.

        Args:
        - feature: The timeline entry.
        """
        sketch = self.sketch_of(feature)
        if sketch is None and (feature.definition.get("profile") or {}).get("kind") == "historical_faces":
            self.face_extrude(feature)
            return
        if sketch is None:
            self.done(feature, FAILED, "no sketch to extrude")
            return
        operation = OPERATIONS.get(feature.definition.get("op") or getattr(getattr(feature.ez, "extrude", None), "operation", ""))
        current = self.current()
        guessed = operation is None
        if guessed:
            operation = self.infer_operation(sketch, current)
        if operation is None:
            self.done(feature, FAILED, "the operation (new body, join or cut) was not decoded and the finished solid does not show it")
            return
        job = ExtrudeJob(feature, sketch, operation, self.part.final, current)
        if guessed:
            job.inferred.append("operation")
        regions = self.regions(sketch)
        if not regions:
            self.done(feature, FAILED, f"SolidCraft finds no closed region in {sketch.drawn_as}")
            return
        chosen = self.choose_regions(job, regions)
        if not chosen:
            self.done(feature, FAILED, "its profile was not decoded and the finished solid does not show it")
            return
        extent = self.extent(job, [p for i in chosen for p in regions[i]])
        if extent is None:
            self.done(feature, FAILED, "its extent was not decoded and there is no finished solid to infer it from")
            return
        params = {"sketch": sketch.drawn_as, "operation": operation, "name": self.label(feature)} | extent | self.taper(feature)
        params["profiles"] = [{"point": list(regions[i][0])} for i in chosen]
        ok, error, apart = self.make("solid.extrude", params, operation)
        if not ok:
            self.done(feature, FAILED, str(error))
            return
        what = f"{operation}, {len(chosen)} region(s) of {sketch.drawn_as}"
        if job.inferred:
            what += f"; {', '.join(job.inferred)} inferred from the finished solid"
        if apart:
            what += f"; {apart}"
        self.done(feature, INFERRED if job.inferred or apart else EXACT, what)

    def face_extrude(self, feature: Feature) -> None:
        """
        Rebuild an extrude of a face of the body, rather than of a sketch.

        The file names the face only by its place in a history state, which is
        not decoded; the face is the planar one whose extrusion adds or
        removes material where the original solid shows it.

        Args:
        - feature: The timeline entry.
        """
        length = self.blind_length(feature)
        operation = OPERATIONS.get(feature.definition.get("op"))
        final, current = self.part.final, self.current()
        if length is None or operation not in ("join", "cut") or final is None or current is None:
            self.done(feature, FAILED, "an extrude of a body face needs a plain distance, a join or cut, and the original solid to find the face by")
            return
        found = []
        for face in self.faces():
            normal = face.get("plane_normal")
            if normal is None:
                continue
            normal = np.array(normal, float)
            for sign, direction in ((1.0, "positive"), (-1.0, "negative")):
                probes = [np.array(face[key], float) + sign * abs(length) / 2.0 * normal for key in ("point", "centroid")]
                if operation == "join":
                    fits = all(final.inside(p) and not current.inside(p) for p in probes)
                else:
                    fits = all(current.inside(p) and not final.inside(p) for p in probes)
                if fits:
                    found.append((face["area"], face, direction))
        if not found:
            self.done(feature, FAILED, "no planar face of the body extrudes into the material the original solid shows")
            return
        _, face, direction = max(found, key=lambda item: item[0])
        params = {
            "face": numbers(face["point"]),
            "face_body": face["body"],
            "distance": self.expression(feature, "AlongDistance", abs(length)),
            "direction": direction,
            "operation": operation,
            "name": self.label(feature),
        }
        ok, error, apart = self.make("solid.extrude", params, operation)
        if not ok:
            self.done(feature, FAILED, str(error))
            return
        detail = f"{operation} {round(abs(length), 4)} mm from a face of the body; the face inferred from the finished solid"
        self.done(feature, INFERRED, f"{detail}; {apart}" if apart else detail)

    def faces(self) -> list[dict]:
        """
        List the faces of this document's bodies.

        Returns:
        - SolidCraft's record of each face, with the name of its body added.
        """
        found = []
        for body in self.bodies:
            ok, topology = self.session.call("body_topology", {"body": body})
            if ok and isinstance(topology, dict):
                found += [face | {"body": body} for face in topology.get("faces", [])]
            else:
                logger.error("%s: SolidCraft could not list the faces of %s: %s", self.design.name, body, topology)
        return found

    def infer_operation(self, sketch: Sketch, current: Mesh | None) -> str | None:
        """
        Work out whether an extrude added or removed material, from the finished solid.

        Just off the sketch, on either side, the finished solid is compared with
        the bodies rebuilt so far: material it has that they lack was added,
        and material they have that it lacks was cut away.

        Args:
        - sketch: The extrude's sketch, drawn.
        - current: The document's bodies as rebuilt so far.

        Returns:
        - ``new`` or ``join`` when material was added (``new`` when there is no
          body yet), ``cut`` when it was removed, or None when the solid does not say.
        """
        final = self.part.final
        regions = self.regions(sketch)
        if final is None or not regions:
            return None
        added = removed = 0
        for point in (p for region in regions for p in region):
            for sign in (1, -1):
                probe = sketch.world(point) + sign * PROBE * sketch.normal
                there, here = final.inside(probe), current is not None and current.inside(probe)
                added += there and not here
                removed += here and not there
        logger.debug("%s: %s: %d probes show material added, %d removed", self.design.name, sketch.drawn_as, added, removed)
        if added > removed:
            return "join" if self.bodies else "new"
        return "cut" if removed else None

    @staticmethod
    def region_test(sketch: Sketch, profile: dict):
        """
        Build the test for the profile a decoded extrude names.

        Args:
        - sketch: The extrude's sketch.
        - profile: The ``profile`` of the extrude's definition.

        Returns:
        - A function telling whether a sketch point is in that profile, or
          None when the definition names none.
        """
        value = profile.get("value", {})
        if profile.get("kind") == "sketch":
            # The whole sketch: every region it closes.
            return lambda point: True
        if profile.get("kind") == "sketch_profiles":
            chosen = [i for i in value.get("profiles", []) if i < len(sketch.loops)]
            if chosen:
                return partial(in_profiles, sketch, chosen, [i for i in range(len(sketch.loops)) if i not in chosen])
        if profile.get("kind") == "sketch_regions":
            regions = [r for r in value.get("regions", []) if r.get("outer", len(sketch.loops)) < len(sketch.loops)]
            if regions:
                return partial(in_regions, sketch, regions)
        return None

    def choose_regions(self, job: ExtrudeJob, regions: list[list]) -> list[int]:
        """
        Pick the sketch regions an extrude sweeps.

        The decoded profile is a chain of curves, which is not always the region
        Fusion swept; it is kept only where the finished solid bears it out.

        Args:
        - job: The extrude; ``profile`` is added to what it inferred when the solid decided.
        - regions: The sketch's regions, as sample points.

        Returns:
        - Indices of the chosen regions; empty when neither source shows any.
        """

        def holding(predicate) -> list[int]:
            """
            List the regions most of whose points satisfy a test.

            Args:
            - predicate: The test, of one sketch point.

            Returns:
            - Indices of those regions.
            """
            return [i for i, region in enumerate(regions) if sum(map(predicate, region)) >= MAJORITY * len(region)]

        test = self.region_test(job.sketch, job.feature.definition.get("profile", {}))
        decoded = holding(test) if test is not None else []
        shown = holding(job.changes_either_side) if job.final is not None and job.operation != "intersect" else []
        shown = self.own_regions(job, regions, shown)
        use_decoded = bool(decoded) and (decoded == shown or job.final is None or not shown)
        logger.debug("%s: %s %s, %d regions, decoded %s, shown by the solid %s", self.design.name, job.feature.name, job.operation, len(regions), decoded, shown)
        if not use_decoded and shown:
            job.inferred.append("profile")
        return decoded if use_decoded else shown

    def own_regions(self, job: ExtrudeJob, regions: list[list], shown: list[int]) -> list[int]:
        """
        Leave out the regions a later extrude of the same sketch fills.

        Just off the sketch plane, material added by this extrude and material
        added by a later one of the same sketch look alike. They differ in how
        far they reach: a region whose material stops short of this extrude's
        length is the later one's.

        Args:
        - job: The extrude.
        - regions: The sketch's regions, as sample points.
        - shown: Indices of the regions the finished solid shows material in.

        Returns:
        - The regions that reach this extrude's length; all of them when the
          length is not decoded, no later extrude shares the sketch, or none reaches.
        """
        length = self.blind_length(job.feature)
        if length is None or job.operation == "cut" or not self.extruded_again(job):
            return shown
        direction = math.copysign(1.0, length) * job.sketch.normal
        kept = []
        for index in shown:
            hits = [job.final.first_hit(job.sketch.world(point) + PROBE * direction, direction) for point in regions[index]]
            reach = [hit + PROBE for hit in hits if hit is not None]
            if not reach or statistics.median(reach) >= abs(length) - BOUNDS_TOLERANCE:
                kept.append(index)
        if kept and len(kept) < len(shown):
            logger.debug("%s: %s leaves %d region(s) of %s to a later extrude", self.design.name, job.feature.name, len(shown) - len(kept), job.sketch.drawn_as)
        return kept or shown

    def extruded_again(self, job: ExtrudeJob) -> bool:
        """
        Tell whether a later extrude adds material from the same sketch.

        Args:
        - job: The extrude.

        Returns:
        - True when a later join or new-body extrude names the same sketch.
        """
        for feature in self.design.features:
            definition = feature.definition
            named = profile_sketch(definition)
            if feature.ordinal > job.feature.ordinal and feature.kind == "Extrude" and named == job.sketch.id and OPERATIONS.get(definition.get("op")) in ("new", "join"):
                return True
        return False

    @staticmethod
    def blind_length(feature: Feature) -> float | None:
        """
        Read an extrude's length where the file gives it as a plain distance from its sketch.

        Args:
        - feature: The extrude.

        Returns:
        - The length in millimetres, negative when it runs against the sketch's
          normal; None when the file gives another kind of extent.
        """
        definition = feature.definition
        extent = definition.get("extent", {})
        termination = extent.get("side", {}).get("termination", {})
        if extent.get("kind") != "one_sided" or termination.get("kind") != "blind" or definition.get("start", {}).get("kind") != "profile_plane":
            return None
        length = float(termination["length"])
        return -length if definition.get("direction", {}).get("kind") == "reversed_profile_normal" else length

    def extent(self, job: ExtrudeJob, points: list) -> dict | None:
        """
        Work out how far an extrude goes, and which way.

        Args:
        - job: The extrude.
        - points: Sample points of its regions.

        Returns:
        - The extent parameters for `solid.extrude`, or None when the extent is
          not decoded and there is no finished solid to infer it from.
        """
        decoded = self.decoded_extent(job)
        if decoded is not None:
            return decoded
        if job.final is None:
            return None
        if getattr(getattr(job.feature.ez, "extrude", None), "direction", "OneSide") == "Symmetric":
            return self.symmetric_extent(job, points)
        return self.one_sided_extent(job, points)

    def decoded_extent(self, job: ExtrudeJob) -> dict | None:
        """
        Read an extrude's extent where the file gives it as a plain distance.

        Args:
        - job: The extrude.

        Returns:
        - The extent parameters, or None when the file gives another kind of extent.
        """
        definition = job.feature.definition
        extent = definition.get("extent", {})
        termination = extent.get("side", {}).get("termination", {})
        if extent.get("kind") != "one_sided" or termination.get("kind") != "blind" or definition.get("start", {}).get("kind") != "profile_plane":
            return None
        length = float(termination["length"])
        params = {"distance": self.expression(job.feature, "AlongDistance", length)}
        # Fusion flips an extrude either with a negative distance or with the direction
        # turned against the profile's normal; both together cancel out.
        reversed_ = definition.get("direction", {}).get("kind") == "reversed_profile_normal"
        if (length < 0) != reversed_:
            params["direction"] = "negative"
        return params

    def symmetric_extent(self, job: ExtrudeJob, points: list) -> dict:
        """
        Work out a symmetric extrude's distance per side.

        The distance is sent per side, which SolidCraft 0.12 and newer are told
        with ``convention`` (their default is the whole thickness) and older
        builds take without it. Fusion's is the whole or the half,
        and the file does not say which, so the finished solid is measured.

        Args:
        - job: The extrude; what was inferred is added to it.
        - points: Sample points of its regions.

        Returns:
        - The extent parameters.
        """
        normal = job.sketch.normal
        reach = [r + PROBE for r in (job.final.first_hit(job.sketch.world(p) + PROBE * normal, normal) for p in points) if r is not None]
        half = statistics.median(reach) if reach else 0.0
        along = job.feature.parameter("AlongDistance")
        stated = abs(along.value) * 10.0 if along is not None else 0.0
        if not stated:
            # cadmpeg decodes the length of a symmetric extent too, without its parameter.
            termination = job.feature.definition.get("extent", {}).get("side", {}).get("termination", {})
            stated = abs(float(termination.get("length") or 0.0)) if termination.get("kind") == "blind" else 0.0
        if stated and not reach:
            # A cut leaves no material on its plane to measure: Fusion's own default, the
            # distance on each side, is taken.
            job.inferred.append("distance taken as per side, Fusion's default")
            return {"direction": "symmetric", "convention": PER_SIDE, "distance": self.expression(job.feature, "AlongDistance", stated)}
        job.inferred.append("whole or half length")
        if stated and abs(half - stated / 2) <= abs(half - stated):
            name = self.names.get(along.name)
            return {"direction": "symmetric", "convention": PER_SIDE, "distance": f"{name} / 2" if name else f"{round(stated / 2, 6)} mm"}
        if stated:
            return {"direction": "symmetric", "convention": PER_SIDE, "distance": self.expression(job.feature, "AlongDistance", stated)}
        return {"direction": "symmetric", "convention": PER_SIDE, "distance": f"{round(half, 6)} mm"}

    def one_sided_extent(self, job: ExtrudeJob, points: list) -> dict:
        """
        Work out which way a one-sided extrude goes, and how far.

        Args:
        - job: The extrude; what was inferred is added to it.
        - points: Sample points of its regions.

        Returns:
        - The extent parameters.
        """
        ahead, behind = sum(job.changes(p, 1) for p in points), sum(job.changes(p, -1) for p in points)
        along = job.feature.parameter("AlongDistance")
        if along is None and min(ahead, behind) > len(points) / 2:
            # Material changed on both sides of the sketch: an extent the file
            # does not decode, such as Fusion's symmetric or two-sided one.
            return self.two_sided_extent(job, points)
        sign = 1.0 if ahead >= behind else -1.0
        params: dict = {"direction": "negative"} if sign < 0 else {}
        job.inferred.append("side")
        if along is not None:
            return params | {"distance": self.expression(job.feature, "AlongDistance", abs(along.value) * 10.0)}
        job.inferred.append("depth")
        return params | self.depth(job, points, sign)

    def two_sided_extent(self, job: ExtrudeJob, points: list) -> dict:
        """
        Measure an extrude that changed the material on both sides of its sketch.

        Args:
        - job: The extrude; what was inferred is added to it.
        - points: Sample points of its regions.

        Returns:
        - The extent: the first side along the sketch normal, `distance2` against it.
        """
        job.inferred.append("both sides and their depths")
        ahead, behind = self.depth(job, points, 1.0), self.depth(job, points, -1.0)
        if "distance" in behind:
            return ahead | {"distance2": behind["distance"]}
        if "distance" in ahead:
            return {"direction": "negative", "through_all": True, "distance2": ahead["distance"]}
        # Through all both ways: the second side as long as the original solid is across.
        corners = np.concatenate([job.final.a, job.final.a + job.final.ab, job.final.a + job.final.ac])
        across = float(np.linalg.norm(corners.max(axis=0) - corners.min(axis=0)))
        return {"through_all": True, "distance2": f"{round(across + 1.0, 3)} mm"}

    def depth(self, job: ExtrudeJob, points: list, sign: float) -> dict:
        """
        Measure how deep a to-object or through-all extrude goes in the finished solid.

        Args:
        - job: The extrude.
        - points: Sample points of its regions.
        - sign: Which way it goes: 1 along the sketch normal, -1 against.

        Returns:
        - A ``distance``, or ``through_all`` when most of it runs out of the solid.
        """
        reach, open_ended = [], 0
        for point in points:
            end, runs_out = self.reach(job, point, sign)
            open_ended += runs_out
            reach += [end] if end is not None else []
        if reach and open_ended <= len(reach) / 2:
            return {"distance": f"{round(statistics.median(reach) + PROBE, 6)} mm"}
        return {"through_all": True}

    @staticmethod
    def reach(job: ExtrudeJob, point, sign: float) -> tuple[float | None, bool]:
        """
        Measure how far an extrude goes from one sketch point.

        A cut ends where the material being cut does, short of where the
        finished solid resumes: the gap between may be space that was already
        empty.  A join or new body ends where the finished solid does.

        Args:
        - job: The extrude.
        - point: (u, v) in the sketch.
        - sign: Which way it goes.

        Returns:
        - The distance, or None when this point says nothing; and whether the
          cut runs out of the finished solid here.
        """
        direction = sign * job.sketch.normal
        start = job.sketch.world(point) + PROBE * direction
        stop = job.final.first_hit(start, direction)
        if job.operation != "cut":
            return stop, False
        if job.current is None or not job.current.inside(start):
            return None, False
        return job.current.last_exit(start, direction, stop), stop is None

    def taper(self, feature: Feature) -> dict:
        """
        Read an extrude's taper angle.

        Args:
        - feature: The extrude.

        Returns:
        - The ``taper`` parameter, or nothing when the sides are straight.
        """
        taper = feature.parameter("TaperAngle")
        if taper is None or abs(taper.value) <= 1e-12:
            return {}
        return {"taper": self.names.get(taper.name) or f"{round(math.degrees(taper.value), 6)} deg"}

    def bodies_for(self, operation: str) -> dict:
        """
        Say which bodies an extrude makes or acts on.

        Args:
        - operation: ``new``, ``join``, ``cut`` or ``intersect``.

        Returns:
        - A name for a new body, or the bodies it acts on as targets: the
          ones standing for the Fusion bodies the entry changed, so a join
          does not fuse bodies Fusion kept apart; this document's bodies
          when the entry does not say, so a cut does not reach into another
          document's. A join whose Fusion bodies have none yet makes a new
          body for them instead.
        """
        if operation == "new":
            taken = set(self.bodies)
            name, number = self.design.name, len(self.bodies) + 1
            while name in taken:
                name, number = f"{self.design.name} {number}", number + 1
            return {"body_name": name}
        own = self.own_bodies()
        if not own and operation == "join" and self.feature is not None and self.feature.outputs:
            # The Fusion body it joins was made by an entry not rebuilt (a new-body
            # extrude whose profile was not decoded): its material stands in for that
            # body, rather than fusing every body this document has.
            logger.warning("%s: %s joins %s, which is not rebuilt, so it is made as a body of its own", self.design.name, self.feature.name, self.feature.outputs)
            return {"operation": "new"} | self.bodies_for("new")
        targets = own or list(self.bodies)
        return {"targets": targets} if targets else {}

    def own_bodies(self) -> list[str]:
        """
        The SolidCraft bodies standing for the Fusion bodies the entry being rebuilt changes.

        A Fusion body met for the first time takes the newest body made by an
        entry that did not say which Fusion body it made (an entry IR 11 has
        no record of, such as an inferred new-body extrude).

        Returns:
        - Their names; empty when the entry does not say, or none of them is known.
        """
        if self.feature is None:
            return []
        present = set(self.bodies)
        found: list[str] = []
        for entity in self.feature.outputs:
            mapped = [body for body in self.fusion_bodies.get(entity, []) if body in present]
            if not mapped:
                spare = [body for body in self.unclaimed if body in present]
                if spare:
                    mapped = [spare[-1]]
                    self.unclaimed.remove(spare[-1])
                    self.fusion_bodies[entity] = mapped
                    logger.info("%s: %s stands for Fusion's %s", self.design.name, spare[-1], entity)
            found += mapped
        return list(dict.fromkeys(found))

    def note_made(self, before: set[str]) -> None:
        """
        Record which Fusion bodies the bodies an entry just made stand for.

        Bodies new since `before` go to the entry's Fusion bodies that have no
        body yet, in order, the last of those taking any left over (a new-body
        extrude of several apart regions). When all of them already have one
        (a join SolidCraft made apart), the new bodies join the first one's.
        An entry that does not say leaves them unclaimed.

        Args:
        - before: The names of this document's bodies before the entry ran.
        """
        self.refresh()
        made = [body for body in self.bodies if body not in before]
        if not made:
            return
        outputs = self.feature.outputs if self.feature is not None else []
        if not outputs:
            self.unclaimed += made
            return
        present = set(self.bodies)
        missing = [entity for entity in outputs if not any(body in present for body in self.fusion_bodies.get(entity, []))]
        if not missing:
            self.fusion_bodies.setdefault(outputs[0], []).extend(made)
            return
        for index, body in enumerate(made):
            if index < len(missing):
                self.fusion_bodies[missing[index]] = [body]
            else:
                self.fusion_bodies[missing[-1]].append(body)
        logger.info("%s: %s made %s for %s", self.design.name, self.feature.name if self.feature else "?", made, missing)

    def make(self, command: str, params: dict, operation: str) -> tuple[bool, object, str]:
        """
        Run an extrude or a sweep, keeping a join SolidCraft refuses as a body of its own.

        From 0.8 SolidCraft refuses a join it cannot fuse exactly, such as
        curved bodies that only touch, where older builds moved the new
        material a little to make them overlap.

        Args:
        - command: ``solid.extrude`` or ``solid.sweep``.
        - params: Its parameters, without the bodies it makes or acts on.
        - operation: ``new``, ``join``, ``cut`` or ``intersect``.

        Returns:
        - Whether it worked, SolidCraft's refusal if not, and a note for the
          report when the material was made but not joined.
        """
        before = set(self.bodies)
        ok, error = self.session.execute(command, params | self.bodies_for(operation))
        if ok:
            self.note_made(before)
        if ok or operation != "join" or not self.bodies:
            return ok, error, ""
        apart, _ = self.session.execute(command, params | {"operation": "new"} | self.bodies_for("new"))
        if not apart:
            return False, error, ""
        self.note_made(before)
        logger.warning("%s: SolidCraft refused to join %s, so it is a body of its own: %s", self.design.name, params.get("name"), error)
        return True, error, f"made as a body of its own, which SolidCraft refused to join to the rest ({error})"

    # Fillets
    def edges(self) -> list[dict]:
        """
        List the edges of this document's bodies.

        Returns:
        - SolidCraft's record of each edge, with the name of its body added.
        """
        found = []
        for body in self.bodies:
            ok, topology = self.session.call("body_topology", {"body": body})
            if ok and isinstance(topology, dict):
                found += [edge | {"body": body} for edge in topology.get("edges", [])]
            else:
                logger.error("%s: SolidCraft could not list the edges of %s: %s", self.design.name, body, topology)
        return found

    def fillet(self, feature: Feature) -> None:
        """
        Rebuild a fillet, one SolidCraft fillet per radius group.

        Args:
        - feature: The timeline entry.
        """
        self.edge_feature(feature, FILLET)

    def chamfer(self, feature: Feature) -> None:
        """
        Rebuild a chamfer, one SolidCraft chamfer per group of edges.

        Args:
        - feature: The timeline entry.
        """
        self.edge_feature(feature, CHAMFER)

    def edge_feature(self, feature: Feature, treatment: EdgeTreatment) -> None:
        """
        Rebuild a fillet or a chamfer, group by group.

        Args:
        - feature: The timeline entry.
        - treatment: Whether it is a fillet or a chamfer.
        """
        groups = feature.definition.get("groups") or [{}]
        status, notes, made = EXACT, [], 0
        for number, group in enumerate(groups, start=1):
            name = self.label(feature) if len(groups) == 1 else f"{self.label(feature)} ({number})"
            treated, group_status, group_notes = self.edge_group(feature, group, name, treatment)
            made += treated
            notes += group_notes
            status = max(status, group_status, key=SEVERITY.index)
        self.done(feature, status if made else FAILED, "; ".join(notes))

    def edge_group(self, feature: Feature, group: dict, name: str, treatment: EdgeTreatment) -> tuple[int, str, list[str]]:
        """
        Rebuild one group of a fillet or chamfer: the edges that share a size.

        Args:
        - feature: The fillet or chamfer.
        - group: The group's definition; empty when the file does not decode it.
        - name: The name the SolidCraft feature gets.
        - treatment: Whether it is a fillet or a chamfer.

        Returns:
        - How many edges were treated, the group's outcome status, and notes for the report.
        """
        size, why = self.edge_size(feature, group, treatment)
        if not size:
            return 0, FAILED, [why]
        candidates = self.edges()
        status, notes = EXACT, []
        chosen, known, slots = self.recorded_edges(group, candidates)
        logger.debug("%s: %s names %d edges, %d of them with known positions; %d edges of the body match", self.design.name, name, slots, known, len(chosen))
        if slots and known < slots:
            notes.append(f"positions known for {known} of its {slots} edges")
            status = INFERRED
        if not chosen and slots and known == slots:
            # Inferring here would take edges that belong to a later fillet or chamfer.
            return 0, FAILED, [f"the {slots} edges it names are not on the body as rebuilt so far"]
        if not chosen and self.part.final is not None:
            chosen = self.inferred_edges(candidates, size * treatment.offset)
            notes.append("edges inferred from the finished solid")
            status = INFERRED
        if not chosen:
            return 0, FAILED, notes + ["no edges found for it"]
        treated, passes, error = self.treat_edges(chosen, treatment, self.expression(feature, treatment.role, size), name)
        if treated:
            notes.append(f"{treatment.measure(size)} on {treated} edge(s)" if treated == len(chosen) else f"{treatment.measure(size)} on {treated} of {len(chosen)} edge(s)")
        if passes > 1 and self.split_edges and len(chosen) > self.split_edges:
            notes.append(f"made as {passes} {treatment.noun}s of at most {self.split_edges} edges (fillet_split_edges)")
            status = INFERRED
        elif passes > 1:
            notes.append(f"SolidCraft would not {treatment.verb} them in one {treatment.noun}, so it took {passes}")
            status = INFERRED
        if treated < len(chosen):
            notes.append(f"SolidCraft could not {treatment.verb} the rest ({error})")
            status = INFERRED if treated else FAILED
        return treated, status, notes

    @staticmethod
    def edge_size(feature: Feature, group: dict, treatment: EdgeTreatment) -> tuple[float | None, str]:
        """
        Read the size of a fillet or chamfer group.

        Args:
        - feature: The fillet or chamfer.
        - group: The group's definition.
        - treatment: Whether it is a fillet or a chamfer.

        Returns:
        - The radius or distance in millimetres, or None and why there is none.
        """
        if treatment is FILLET:
            radius = group.get("radius", {})
            if radius.get("kind") == "constant":
                return radius.get("radius"), ""
        else:
            spec = group.get("spec", {})
            if spec.get("kind") == "distance":
                return spec.get("distance"), ""
            if spec.get("kind"):
                # Two distances, or a distance and an angle: which face gets which is not decoded.
                return None, f"a {spec['kind'].replace('_', ' ')} chamfer is not rebuilt yet, only one of equal distances"
        parameter = feature.parameter(treatment.role)
        if parameter is None:
            return None, f"{treatment.size} not decoded"
        return abs(parameter.value) * 10.0, ""

    def recorded_edges(self, group: dict, candidates: list[dict]) -> tuple[list[dict], int, int]:
        """
        Find the edges a fillet or chamfer group names in the file.

        The file names the edges by their slot in the solid as it stood before
        the feature; other records give the end points of some slots.

        Args:
        - group: The group's definition.
        - candidates: The edges of the bodies as rebuilt so far.

        Returns:
        - The matching edges, how many named slots have known end points, and
          how many slots are named (0 when the file names none).
        """
        selection = group.get("edges", {})
        if selection.get("kind") != "historical":
            return [], 0, 0
        slots = [int(edge.rsplit(":", 1)[-1]) for edge in selection.get("value", {}).get("edges", [])]
        spans = [span for slot in slots for span in self.design.edge_ends.get(slot, [])]
        chosen = [edge for edge in candidates if any(same_edge(edge, a, b) for a, b in spans)]
        return chosen, sum(1 for slot in slots if slot in self.design.edge_ends), len(slots)

    def inferred_edges(self, candidates: list[dict], expected: float) -> list[dict]:
        """
        Find the edges the finished solid shows rounded or chamfered by some size.

        A rounded 90-degree edge leaves its old midline r(sqrt 2 - 1) off the
        finished surface; a chamfered one, its distance over sqrt 2.

        Args:
        - candidates: The edges of the bodies as rebuilt so far.
        - expected: How far off the finished surface the old edge is left, in millimetres.

        Returns:
        - The edges whose midpoints are that far from the finished solid.
        """
        return [edge for edge in candidates if abs(self.part.final.distance(edge["mid"]) - expected) <= 0.25 * expected]

    def treat_edges(self, chosen: list[dict], treatment: EdgeTreatment, size: str, name: str) -> tuple[int, int, object]:
        """
        Fillet or chamfer the chosen edges, in as few features as SolidCraft allows.

        SolidCraft does not take every edge combination Fusion does. When it
        refuses the whole set, the largest set it handles is treated first and
        the edges left over are tried again as a further feature.

        Args:
        - chosen: The edges to treat.
        - treatment: Whether to fillet or chamfer them.
        - size: The radius or distance, as an expression.
        - name: The name of the feature.

        Returns:
        - How many edges were treated, how many features it took, and
          SolidCraft's last refusal.
        """
        # Edge indices change with every fillet; where the edges are does not.
        targets = list(chosen)
        if self.split_edges and len(targets) > self.split_edges:
            accepted, passes, refusal = self.treat_in_groups(targets, treatment, size, name)
            treated = sum(1 for target in targets if any(still_edge(edge, target) for edge in accepted))
            return treated, passes, refusal
        treated, passes, refusal = 0, 0, ""
        while targets and passes < MAX_FILLET_PASSES:
            picks = [edge for edge in self.edges() if any(still_edge(edge, target) for target in targets)]
            if not picks:
                break
            before = measured(self.refresh())
            pass_name = name if passes == 0 else f"{name} (part {passes + 1})"
            ok, error = self.attempt_edges(picks, treatment, size, pass_name, before, record=True)
            accepted, sound = (picks, picks) if ok else self.largest_set(picks, treatment, size, pass_name, before)
            if not ok:
                refusal = error
            if not accepted:
                break
            left = [target for target in targets if not any(still_edge(edge, target) for edge in accepted)]
            treated += len(targets) - len(left)
            passes += 1
            # An edge SolidCraft refuses on its own is not tried again: each refusal takes seconds,
            # and the edges treated since seldom change it.
            targets = [target for target in left if any(still_edge(edge, target) for edge in sound)]
        return treated, passes, refusal

    def attempt_edges(self, edges: list[dict], treatment: EdgeTreatment, size: str, name: str, before: Solid | None, record: bool) -> tuple[bool, object]:
        """
        Fillet or chamfer some edges, keeping the result only if it is sound.

        Neither ever makes a body larger than it was; one that did has gone
        wrong and is undone.  A trial is undone either way.

        Args:
        - edges: The edges to treat.
        - treatment: Whether to fillet or chamfer them.
        - size: The radius or distance, as an expression.
        - name: The name of the feature.
        - before: The bodies as measured before it.
        - record: Whether to keep a sound result; False for a trial.

        Returns:
        - Whether SolidCraft made a sound feature of these edges, and its refusal if not.
        """
        # From SolidCraft 0.42 a picked edge brings its tangent chain unless told not to; Fusion names every edge it treats.
        params = {"edges": [{"body": edge["body"], "index": edge["index"]} for edge in edges], treatment.size: size, "name": name, "tangent_chain": False}
        ok, error = self.session.execute(treatment.command, params, record)
        if not ok:
            return False, error
        after = measured(self.refresh())
        grew = after is None or before is None or not after.inside_bounds_of(before)
        if grew or not record:
            self.session.undo()
            if record:
                self.session.script.pop()
        if grew:
            # Expected while a trial is looking for the edges SolidCraft handles; an error when it was meant to stay.
            log = logger.error if record else logger.debug
            log("%s: SolidCraft's %s %s of %d edges made the body larger; undone", self.design.name, treatment.noun, name, len(edges))
        return (not grew), f"SolidCraft's {treatment.noun} of these edges together made the body larger"

    def largest_set(self, picks: list[dict], treatment: EdgeTreatment, size: str, name: str, before: Solid | None) -> tuple[list[dict], list[dict]]:
        """
        Fillet or chamfer the largest set of edges SolidCraft handles together.

        Args:
        - picks: The edges wanted.
        - treatment: Whether to fillet or chamfer them.
        - size: The radius or distance, as an expression.
        - name: The name of the feature.
        - before: The bodies as measured before it.

        Returns:
        - The edges treated, empty when SolidCraft handles none; and the edges
          it handles on their own, treated or not.
        """
        # SolidCraft carries a fillet or chamfer along edges that run on into one
        # another, so such a run stands or falls together: one trial tells for all of it.
        runs = smooth_runs(picks)
        sound = [run for run in runs if self.attempt_edges(run, treatment, size, name, before, record=False)[0]]
        alone = [edge for run in sound for edge in run]
        logger.debug("%s: %s: SolidCraft takes %d of %d edges on their own, in %d of %d run(s)", self.design.name, name, len(alone), len(picks), len(sound), len(runs))
        if alone and self.attempt_edges(alone, treatment, size, name, before, record=True)[0]:
            return alone, alone
        # The runs it takes one by one are not always taken together: add them one at a time.
        accepted: list[dict] = []
        for run in sound if len(sound) > 1 else []:
            if self.attempt_edges(accepted + run, treatment, size, name, before, record=False)[0]:
                accepted += run
        if accepted and self.attempt_edges(accepted, treatment, size, name, before, record=True)[0]:
            return accepted, alone
        return [], alone

    def treat_in_groups(self, targets: list[dict], treatment: EdgeTreatment, size: str, name: str) -> tuple[list[dict], int, str]:
        """
        Fillet or chamfer many edges in groups, without trying them all as one feature.

        Some SolidCraft builds take many minutes to refuse a fillet of a hundred
        or more edges, and a quarter of a second to take one run of them. Each
        run of edges that continue into one another is tried on its own; the runs
        SolidCraft takes are then made as features of at most ``split_edges``
        edges each. A group it refuses is halved, and each half tried again,
        down to single runs.

        Args:
        - targets: The edges to treat.
        - treatment: Whether to fillet or chamfer them.
        - size: The radius or distance, as an expression.
        - name: The name of the first feature; later ones add "(part N)".

        Returns:
        - The edges treated, how many features it took, and SolidCraft's last refusal.
        """
        picks = [edge for edge in self.edges() if any(still_edge(edge, target) for target in targets)]
        before = measured(self.refresh())
        runs = smooth_runs(picks)
        sound, refusal = [], ""
        for run in runs:
            ok, error = self.attempt_edges(run, treatment, size, name, before, record=False)
            if ok:
                sound.append(run)
            else:
                refusal = error
        groups = edge_groups(sound, self.split_edges)
        logger.info(
            "%s: %s: %d edges, over the split limit of %d: SolidCraft takes %d of %d run(s) on their own, made in %d group(s)",
            self.design.name, name, len(picks), self.split_edges, len(sound), len(runs), len(groups),
        )
        accepted: list[dict] = []
        passes = 0
        pending = list(reversed(groups))
        while pending:
            group = pending.pop()
            ok, error = self.record_group(group, treatment, size, name, passes)
            if ok:
                accepted += [edge for run in group for edge in run]
                passes += 1
                continue
            refusal = error
            # Runs SolidCraft takes on their own can clash with fillets made since; halve the group and try each half.
            if len(group) > 1:
                middle = len(group) // 2
                pending += [group[middle:], group[:middle]]
        return accepted, passes, refusal

    def record_group(self, group: list[list[dict]], treatment: EdgeTreatment, size: str, name: str, passes: int) -> tuple[bool, str]:
        """
        Make one fillet or chamfer feature of a group of edge runs.

        The edges are looked up again first, since every feature made before
        this one has renumbered them.

        Args:
        - group: The runs of edges, as found before any of the groups was made.
        - treatment: Whether to fillet or chamfer them.
        - size: The radius or distance, as an expression.
        - name: The name of the first feature of the set.
        - passes: How many features of the set have been made so far.

        Returns:
        - Whether SolidCraft made a sound feature of the group, and its refusal if not.
        """
        wanted = [edge for run in group for edge in run]
        picks = [edge for edge in self.edges() if any(still_edge(edge, target) for target in wanted)]
        if not picks:
            logger.debug("%s: %s: a group of %d edges is no longer on the body", self.design.name, name, len(wanted))
            return False, "the edges are no longer on the body"
        pass_name = name if passes == 0 else f"{name} (part {passes + 1})"
        ok, error = self.attempt_edges(picks, treatment, size, pass_name, measured(self.refresh()), record=True)
        if not ok:
            logger.debug("%s: %s: SolidCraft refused a group of %d edges: %s", self.design.name, pass_name, len(picks), error)
        return ok, "" if ok else str(error)

    # Sweeps
    def sweep(self, feature: Feature) -> None:
        """
        Rebuild a sweep: a sketch region carried along a chain of sketch curves.

        The file names the profile's sketch but not its region, and names the
        path only by how many curves it has; the finished solid and the drawn
        sketches fill both in.

        Args:
        - feature: The timeline entry.
        """
        definition = feature.definition
        mode = definition.get("mode", {})
        section = self.design.sketches.get(definition.get("section", {}).get("value", {}).get("value", ""))
        operation = OPERATIONS.get(mode.get("op"))
        if section is None or not section.drawn_as:
            self.done(feature, FAILED, "the sketch of its profile was not decoded or not drawn")
            return
        if mode.get("mode", "solid") != "solid" or operation is None:
            self.done(feature, FAILED, f"a {mode.get('mode', 'solid')} sweep with operation {mode.get('op')!r} is not rebuilt yet")
            return
        job = ExtrudeJob(feature, section, operation, self.part.final, self.current())
        regions = self.regions(section)
        chosen = self.choose_regions(job, regions) if regions else []
        if not chosen:
            self.done(feature, FAILED, f"its profile is not decoded and the finished solid does not show which region of {section.drawn_as} it is")
            return
        candidates = self.sweep_paths(feature, section, section.world(regions[chosen[0]][0]))
        if not candidates:
            self.done(feature, FAILED, "no chain of sketch curves to sweep along was found")
            return
        ok, error, apart = False, "", ""
        # The file does not say whether the profile turns with the path, so both ways are tried.
        tries = [(path_sketch, path, distance, turn) for path_sketch, path, distance in candidates[:MAX_SWEEP_PATHS] for turn in ("perpendicular", "parallel")]
        for path_sketch, path, distance, turn in tries:
            params = {"sketch": section.drawn_as, "path_sketch": path_sketch.drawn_as, "path": path, "operation": operation, "name": self.label(feature)}
            params["profiles"] = [{"point": list(regions[i][0])} for i in chosen]
            if turn == "parallel":
                params["orientation"] = turn
            ok, error, apart = self.try_sweep(params, operation)
            logger.debug("%s: %s along %d curve(s) of %s, %.3f mm from its profile, %s: %s", self.design.name, feature.name, len(path), path_sketch.drawn_as, distance, turn, "kept" if ok else error)
            if ok:
                break
        if not ok:
            self.done(feature, FAILED, f"no path tried gives a sweep inside the original solid (last: {error})")
            return
        what = f"{operation}, {len(chosen)} region(s) of {section.drawn_as} along {len(path)} curve(s) of {path_sketch.drawn_as}; profile and path inferred"
        if apart:
            what += f"; {apart}"
        extent = definition.get("path_extent", {})
        if extent.get("along_fraction", 1.0) != 1.0 or extent.get("against_fraction", 0.0) != 0.0:
            what += "; swept along the whole path, not the part of it the file gives"
        self.done(feature, INFERRED, what)

    def sweep_paths(self, feature: Feature, section: Sketch, start: np.ndarray) -> list[tuple[Sketch, list[str], float]]:
        """
        List the chains of curves a sweep may run along, likeliest first.

        Every chain of curves joined end to end is a candidate, and so is every
        curve on its own, since a chain runs on through a point where several
        curves meet. A path that starts on the profile's plane and leaves it
        comes first, then one of as many curves as the file gives, then the
        one whose end is nearest the profile.

        Args:
        - feature: The sweep.
        - section: The sketch of its profile, which the path is not in.
        - start: A point of the profile, in the model; a path starts at its end nearest this.

        Returns:
        - Each candidate's sketch, its curves' SolidCraft ids in order from its
          start, and how far that start is from the profile point.
        """
        wanted = self.design.group_sizes.get(feature.definition.get("path", {}).get("value", ""))
        ranked = []
        seen: set[tuple] = set()
        for sketch in reversed(self.drawn):
            if sketch is section:
                continue
            singles = [([curve], curve.polyline()[0], curve.polyline()[-1]) for curve in chains_of_one(sketch)]
            for chain, head, tail in chains(sketch) + singles:
                from_head, from_tail = (float(np.linalg.norm(sketch.world(end) - start)) for end in (head, tail))
                ordered, first = (chain, head) if from_head <= from_tail else (chain[::-1], tail)
                ids = [sketch.drawn_ids[curve.id] for curve in ordered]
                if (sketch.drawn_as, tuple(ids)) in seen:
                    continue
                seen.add((sketch.drawn_as, tuple(ids)))
                leaving = leaves_plane(sketch, ordered, first, section)
                sized = bool(wanted) and len(ordered) == wanted
                ranked.append(((not leaving, not sized, min(from_head, from_tail)), sketch, ids))
        ranked.sort(key=lambda entry: entry[0])
        return [(sketch, ids, rank[2]) for rank, sketch, ids in ranked]

    def try_sweep(self, params: dict, operation: str) -> tuple[bool, object, str]:
        """
        Sweep, keeping the result only if it stays inside the original solid's bounds.

        A sweep along the wrong path reaches out past the finished part; it is
        undone so the next path can be tried.

        Args:
        - params: The sweep's parameters.
        - operation: ``new``, ``join``, ``cut`` or ``intersect``.

        Returns:
        - Whether the sweep was kept, SolidCraft's refusal or why it was undone, and the note from `make`.
        """
        ok, error, apart = self.make("solid.sweep", params, operation)
        if not ok:
            return False, error, ""
        reference = self.part.reference
        now = measured(self.refresh())
        if reference is None or now is None or now.inside_bounds_of(reference):
            return True, error, apart
        self.session.undo()
        self.session.script.pop()
        self.refresh()
        return False, f"it reaches past the original solid (to {now.low}..{now.high})", ""

    # Holes
    def hole(self, feature: Feature) -> None:
        """
        Rebuild a hole feature.

        The file does not say which sketch points were drilled; the holes left
        in the finished solid do.

        Args:
        - feature: The timeline entry.
        """
        sketch = self.sketch_of(feature)
        diameter = feature.parameter("HoleDiameter")
        if sketch is None or diameter is None:
            self.done(feature, FAILED, "its sketch or diameter was not decoded")
            return
        radius = abs(diameter.value) * 10.0 / 2.0
        spots = self.hole_spots(sketch, radius)
        if not spots:
            self.done(feature, FAILED, f"no hole of diameter {round(radius * 2, 4)} mm survives in the finished solid to place it by")
            return
        params = self.hole_params(feature, radius)
        detail = f"{params['type']}, {len(spots)} position(s) inferred from the finished solid"
        # Holes by position are the reference: SolidCraft's hole at sketch points
        # does not always remove the same material, so it is kept only if it does.
        before, current = self.volume(), self.current()
        drilled, error = self.drill_by_position(feature, sketch, spots, params, current, record=False)
        removed = before - self.volume()
        for _ in range(drilled):
            self.session.undo()
        if not drilled:
            self.done(feature, FAILED, str(error))
            return
        why = self.drill_at_sketch_points(feature, sketch, spots, params, before, removed)
        if not why:
            self.done(feature, INFERRED, detail)
            return
        drilled, _ = self.drill_by_position(feature, sketch, spots, params, current, record=True)
        self.done(feature, INFERRED, f"{detail}; made as {drilled} separate hole(s) ({why})")

    def hole_spots(self, sketch: Sketch, radius: float) -> list[tuple[float, float]]:
        """
        Find where a hole feature drilled, from the cylinders left in the finished solid.

        Args:
        - sketch: The hole's sketch.
        - radius: The hole's radius, in millimetres.

        Returns:
        - The positions, as (u, v) in the sketch.
        """
        spots: dict[tuple, tuple[float, float]] = {}
        for origin, axis, size in self.design.cylinders:
            if abs(size - radius) < POINT_TOLERANCE and abs(abs(axis @ sketch.normal) - 1.0) < 1e-6:
                u, v = sketch.local(origin)
                spots.setdefault((round(u, 3), round(v, 3)), (u, v))
        return list(spots.values())

    def hole_params(self, feature: Feature, radius: float) -> dict:
        """
        Collect a hole's size parameters.

        Args:
        - feature: The hole.
        - radius: Its radius, in millimetres.

        Returns:
        - Diameter, depth, tip angle and counterbore for `solid.hole`.
        """
        params: dict = {"diameter": self.expression(feature, "HoleDiameter", radius * 2), "type": "simple"}
        depth, tip = feature.parameter("HoleDepth"), feature.parameter("TipAngle")
        if depth is not None:
            params["depth"] = self.expression(feature, "HoleDepth", abs(depth.value) * 10.0)
        if tip is not None:
            params["tip_angle"] = f"{round(math.degrees(abs(tip.value)), 6)} deg"
        bore, bore_depth = feature.parameter("CBDiameter"), feature.parameter("CBDepth")
        if bore is not None and bore_depth is not None:
            params |= {
                "type": "counterbore",
                "cb_diameter": self.expression(feature, "CBDiameter", abs(bore.value) * 10.0),
                "cb_depth": self.expression(feature, "CBDepth", abs(bore_depth.value) * 10.0),
            }
        return params

    def drill_by_position(self, feature: Feature, sketch: Sketch, spots: list, params: dict, current: Mesh | None, record: bool) -> tuple[int, object]:
        """
        Drill one hole per position, into whichever side has material.

        Args:
        - feature: The hole feature.
        - sketch: Its sketch.
        - spots: The positions, as (u, v) in the sketch.
        - params: The holes' size parameters.
        - current: The bodies as they stand, to tell which side has material.
        - record: Whether the holes go into the script; False for a trial.

        Returns:
        - How many holes SolidCraft drilled, and its last refusal.
        """
        drilled, error = 0, ""
        for number, spot in enumerate(spots, start=1):
            position = sketch.world(spot)
            into = 1.0 if current is not None and current.inside(position + PROBE * sketch.normal) else -1.0
            name = self.label(feature) if number == 1 else f"{self.label(feature)} ({number})"
            ok, error = self.session.execute("solid.hole", params | {"position": numbers(position), "direction": numbers(into * sketch.normal), "name": name}, record)
            drilled += ok
        return drilled, error

    def drill_at_sketch_points(self, feature: Feature, sketch: Sketch, spots: list, params: dict, before: float, removed: float) -> str:
        """
        Drill the holes as Fusion has them: one feature at points of the sketch.

        Args:
        - feature: The hole feature.
        - sketch: Its sketch.
        - spots: The positions, as (u, v) in the sketch.
        - params: The holes' size parameters.
        - before: The bodies' volume before drilling.
        - removed: The volume holes by position remove; the result must match it.

        Returns:
        - An empty string when the feature was made, else why it was not (and it is undone).
        """
        ok, info = self.session.execute("sketch.inspect", {"sketch": sketch.drawn_as}, record=False)
        drawn = [p for p in (info.get("points", []) if ok and isinstance(info, dict) else []) if p.get("id") != "origin"]
        ids = [next((p["id"] for p in drawn if math.dist(p["at"], spot) < POINT_TOLERANCE), None) for spot in spots]
        if not all(ids):
            return "the sketch has no point at every position"
        ok, error = self.session.execute("solid.hole", params | {"sketch": sketch.drawn_as, "points": ids, "name": self.label(feature)})
        if not ok:
            return str(error)
        if abs(before - self.volume() - removed) <= VOLUME_TOLERANCE * max(removed, 1.0):
            return ""
        self.session.undo()
        self.session.script.pop()
        return "SolidCraft's hole at sketch points removes the wrong material"

    # Primitives
    def cylinder(self, feature: Feature) -> None:
        """
        Rebuild a cylinder primitive.

        The file gives its radius and height but not where it stands; the
        cylinder faces left in the finished solid do, and the original solid
        tells which end it starts from and, when the file does not say, whether
        it joins or cuts.

        Args:
        - feature: The timeline entry.
        """
        size = cylinder_size(feature.definition)
        if size is None:
            self.done(feature, FAILED, "its radius and height were not decoded")
            return
        radius, height, operation = size
        if operation in (None, "join") and not self.bodies:
            operation = "new"
        lines = self.cylinder_lines(radius)
        if not lines:
            self.done(feature, FAILED, f"no cylinder of radius {round(radius, 4)} mm survives in the finished solid to place it by")
            return
        best = self.cylinder_placement(lines, radius, height, operation)
        if best is None:
            self.done(feature, FAILED, "no placement on the finished solid's cylinders of that radius fits the original")
            return
        base, axis, operation, score = best
        params = {
            "radius": f"{round(radius, 6)} mm",
            "height": f"{round(height, 6)} mm",
            "base": numbers(base),
            "axis": numbers(axis),
            "operation": operation,
            "name": self.label(feature),
        }
        ok, error, note = self.make("solid.cylinder", params, operation)
        if not ok:
            self.done(feature, FAILED, str(error))
            return
        detail = f"{operation}, radius {round(radius, 4)} mm, height {round(height, 4)} mm; placed on the finished solid's cylinder ({score:.0%} agrees with the original)"
        self.done(feature, INFERRED, f"{detail}; {note}" if note else detail)

    def cylinder_lines(self, radius: float) -> list[tuple[np.ndarray, np.ndarray]]:
        """
        Find the axes of the finished solid's cylinders of one radius.

        Args:
        - radius: The radius, in millimetres.

        Returns:
        - A point on each axis and its unit direction, each axis once.
        """
        lines: list[tuple[np.ndarray, np.ndarray]] = []
        for origin, axis, size in self.design.cylinders:
            if abs(size - radius) > POINT_TOLERANCE:
                continue
            axis = axis / np.linalg.norm(axis)
            same = any(abs(abs(axis @ a) - 1.0) < 1e-6 and np.linalg.norm(np.cross(origin - o, a)) < POINT_TOLERANCE for o, a in lines)
            if not same:
                lines.append((origin, axis))
        return lines

    def cylinder_placement(self, lines: list, radius: float, height: float, operation: str | None) -> tuple[np.ndarray, np.ndarray, str, float] | None:
        """
        Choose where a cylinder primitive stands, and how it combines when the file does not say.

        Each axis offers two spans: one from each end of the cylinder face the
        finished solid keeps, which a later feature may have shortened.

        Args:
        - lines: Axes the cylinder may stand on: a point on each and its direction.
        - radius: Its radius, in millimetres.
        - height: Its height, in millimetres.
        - operation: How it combines, or None when the file does not say.

        Returns:
        - Base centre, axis, operation and how much of it agrees with the
          original, or None when no candidate agrees with most of it.
        """
        final = self.part.final
        current = self.current() if self.bodies else None
        operations = [operation] if operation else ["join", "cut"]
        found = []
        for origin, axis in lines:
            for start in self.cylinder_starts(final, origin, axis, radius, height):
                base = origin + start * axis
                if final is None:
                    return base, axis, operations[0], 0.0
                samples = cylinder_samples(base, axis, radius, height)
                # The start counts double: it is where Fusion's dialog placed the circle.
                anchored = 2 * end_anchored(base, axis, radius, current) + end_anchored(base + height * axis, axis, radius, current)
                for candidate in operations:
                    score = cylinder_agreement(samples, candidate, final, current)
                    if score is not None and score >= 0.5:
                        found.append((score, anchored, base, axis, candidate))
        if not found:
            return None
        # Both ends of a cylinder face can fit the original about as well; Fusion
        # starts a primitive on an origin plane or on a face of the body it is added to.
        top = max(item[0] for item in found)
        score, _, base, axis, candidate = max((item for item in found if item[0] >= top - 0.05), key=lambda item: (item[1], item[0]))
        return base, axis, candidate, score

    @staticmethod
    def cylinder_starts(final: Mesh | None, origin: np.ndarray, axis: np.ndarray, radius: float, height: float) -> list[float]:
        """
        Find where along its axis a cylinder primitive may start.

        Args:
        - final: The original solid's triangles, or None.
        - origin: A point on the axis.
        - axis: Its unit direction.
        - radius: The cylinder's radius, in millimetres.
        - height: Its height, in millimetres.

        Returns:
        - Distances along the axis from `origin`: one from each end of the
          original's cylinder face, or just `origin` when that is not known.
        """
        if final is None:
            return [0.0]
        points = np.concatenate([final.a, final.a + final.ab, final.a + final.ac])
        along = (points - origin) @ axis
        off = np.linalg.norm(points - origin - np.outer(along, axis), axis=1)
        on = along[np.abs(off - radius) < max(0.01, radius * 1e-3)]
        if not len(on):
            return [0.0]
        low, high = float(on.min()), float(on.max())
        return [low] if abs(high - height - low) < POINT_TOLERANCE else [low, high - height]

    # Shells
    def shell(self, feature: Feature) -> None:
        """
        Rebuild a shell.

        Which faces it opened is not decoded: an open face is one of the body's
        planar faces with no wall behind it in the original solid.

        Args:
        - feature: The timeline entry.
        """
        definition = feature.definition
        thickness = definition.get("thickness")
        if thickness is None:
            values = [length_mm(value) for value in (definition.get("parameters") or {}).values()]
            thickness = values[0] if len(values) == 1 else None
        final = self.part.final
        if not thickness or final is None or not self.bodies:
            self.done(feature, FAILED, "its thickness was not decoded, or there is no body or original solid to shell by")
            return
        thickness = abs(float(thickness))
        outward = bool(definition.get("outward"))
        # The wall is on the side of the face the body is on, or past it for an outward shell.
        into = 1.0 if outward else -1.0
        opened = []
        for face in self.faces():
            normal = face.get("plane_normal")
            if normal is None:
                continue
            probes = [np.array(face[key], float) + into * thickness / 2.0 * np.array(normal, float) for key in ("point", "centroid")]
            if not any(final.inside(p) for p in probes):
                opened.append(face)
        # The removed faces are a native id or a bare list when they were not resolved.
        removed = (definition.get("removed_faces") or {}).get("value")
        wanted = removed.get("faces") if isinstance(removed, dict) else None
        params = {
            "faces": [numbers(face["point"]) for face in opened],
            "thickness": f"{round(thickness, 6)} mm",
            "direction": "outside" if outward else "inside",
        }
        if not opened:
            params["body"] = (self.own_bodies() or self.bodies)[0]
        logger.debug("%s: %s opens %s", self.design.name, feature.name, [face.get("name") for face in opened])
        ok, error = self.session.execute("solid.shell", params)
        if not ok:
            self.done(feature, FAILED, str(error))
            return
        detail = f"{round(thickness, 4)} mm {params['direction']}, {len(opened)} face(s) opened, inferred from the finished solid"
        if isinstance(wanted, list) and len(wanted) != len(opened):
            detail += f" (the file names {len(wanted)})"
        self.done(feature, INFERRED, detail)

    # Revolves
    def revolve(self, feature: Feature) -> None:
        """
        Rebuild a revolve as a full turn of regions of its sketch.

        Neither its axis, its angle nor how it combines is decoded. The axis is
        a line in the sketch's plane on which the finished solid has a
        cylinder, cone or torus; the regions are those on one side of it that
        the original solid shows; join or cut is the one agreeing best with
        the original.

        Args:
        - feature: The timeline entry.
        """
        sketch = self.sketch_of(feature)
        if sketch is None:
            self.done(feature, FAILED, "no sketch to revolve")
            return
        axes = self.revolve_axes(sketch)
        if not axes:
            self.done(feature, FAILED, f"no axis of the finished solid's round faces lies in the plane of {sketch.drawn_as}")
            return
        regions = self.regions(sketch)
        if not regions:
            self.done(feature, FAILED, f"SolidCraft finds no closed region in {sketch.drawn_as}")
            return
        final, current = self.part.final, self.current()
        operations = ["new"] if not self.bodies else ["join", "cut"]
        best = None
        for axis, origin, direction in axes:
            for operation in operations:
                chosen = revolve_regions(sketch, regions, origin, direction, operation, final, current)
                if not chosen:
                    continue
                params = {"sketch": sketch.drawn_as, "profiles": [{"point": list(regions[i][0])} for i in chosen], "axis": axis, "operation": operation, "name": self.label(feature)}
                score = self.trial_agreement("solid.revolve", params | self.bodies_for(operation))
                if score is not None and (best is None or score > best[0]):
                    best = (score, params, operation, len(chosen))
        if best is None:
            self.done(feature, FAILED, "no axis and regions tried make a revolve SolidCraft accepts")
            return
        score, params, operation, count = best
        ok, error, apart = self.make("solid.revolve", params, operation)
        if not ok:
            self.done(feature, FAILED, str(error))
            return
        detail = f"{operation}, full turn of {count} region(s) of {sketch.drawn_as}; axis, regions and operation inferred from the finished solid ({score:.0%} agrees with the original)"
        self.done(feature, INFERRED, f"{detail}; {apart}" if apart else detail)

    def revolve_axes(self, sketch: Sketch) -> list[tuple[object, np.ndarray, np.ndarray]]:
        """
        List the lines a sketch may be revolved about.

        Args:
        - sketch: The drawn sketch.

        Returns:
        - Each axis of the finished solid's round faces that lies in the
          sketch's plane, once: as `solid.revolve` takes it (a drawn line of
          the sketch where one lies on it), a point on it and its direction.
        """
        found: list[tuple[object, np.ndarray, np.ndarray]] = []
        for origin, direction in self.design.turn_axes:
            direction = direction / np.linalg.norm(direction)
            if abs(direction @ sketch.normal) > 1e-6 or abs((origin - sketch.origin) @ sketch.normal) > POINT_TOLERANCE:
                continue
            if any(abs(abs(direction @ d) - 1.0) < 1e-6 and np.linalg.norm(np.cross(origin - o, d)) < POINT_TOLERANCE for _, o, d in found):
                continue
            axis: object = {"origin": numbers(origin), "dir": numbers(direction)}
            for curve in sketch.curves.values():
                ends = [sketch.world(p) for p in curve.polyline()] if curve.kind == "line" else []
                if ends and curve.id in sketch.drawn_ids and all(np.linalg.norm(np.cross(end - origin, direction)) < POINT_TOLERANCE for end in ends):
                    axis = sketch.drawn_ids[curve.id]
                    break
            found.append((axis, origin, direction))
        return found

    def trial_agreement(self, command: str, params: dict) -> float | None:
        """
        Try a feature, measure how well the bodies then agree with the original, and undo it.

        Args:
        - command: The command.
        - params: Its parameters.

        Returns:
        - The share of points through the original's bounds that both put on
          the same side; None when SolidCraft refuses the feature.
        """
        ok, error = self.session.execute(command, params, record=False)
        if not ok:
            logger.debug("%s: trial %s refused: %s", self.design.name, command, error)
            return None
        self.refresh()
        after = self.current()
        self.session.undo()
        self.refresh()
        if after is None or self.part.final is None:
            return 0.0
        return solid_agreement(after, self.part.final)

    # Construction
    def work_plane(self, feature: Feature) -> None:
        """
        Rebuild a work plane as an offset plane where the next sketch sits.

        How Fusion defined the plane is not decoded.

        Args:
        - feature: The timeline entry.
        """
        following = next((f for f in self.design.features if f.ordinal > feature.ordinal and f.kind == "Sketch"), None)
        sketch = self.design.sketches.get(following.definition.get("sketch", "")) if following else None
        if sketch is None:
            self.done(feature, SKIPPED, "its definition is not decoded and no sketch follows it")
            return
        for base, axis in (("XY", 2), ("XZ", 1), ("YZ", 0)):
            if abs(abs(sketch.normal[axis]) - 1.0) < 1e-9:
                offset = round(float(sketch.origin[axis]), 6)
                ok, error = self.session.execute("construct.plane.offset", {"base": base, "offset": f"{offset} mm", "name": self.label(feature)})
                detail = f"offset plane {offset} mm from {base}, taken from {following.name} (its own definition is not decoded)"
                self.done(feature, INFERRED if ok else FAILED, detail if ok else str(error))
                return
        self.done(feature, SKIPPED, "its definition is not decoded and the next sketch is not parallel to an origin plane")
