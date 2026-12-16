from __future__ import annotations

import itertools
import json
import logging
import math
import re
import struct
import subprocess
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import numpy as np
from ezf3d import model
from ezf3d.asm.brep import Shape

from .cadir_ir11 import is_ir11, to_legacy
from .conversion_errors import ConversionError

logger = logging.getLogger(__name__)

CM_TO_MM = 10.0
#: Two sketch points closer than this (mm) are the same point.
LOOSE_TOLERANCE = 1e-3
#: Most loose ends paired up into conics; more would take too long to try.
MAX_CONIC_ENDS = 8
#: Chords an arc is cut into for the inside-a-loop test, per full turn.
ARC_CHORDS = 48
#: Chords each Bezier piece of a spline is cut into for the same test.
SPLINE_STEPS = 16
#: A sketch line shorter than this (mm) is left out: it is no curve.
DEGENERATE_LENGTH = 1e-4
#: What ezf3d raises on a record it cannot read.
EZF3D_ERRORS = (model.Ef3dError, struct.error, ValueError, KeyError, IndexError)


def nurbs_point(degree: int, knots: list[float], control: np.ndarray, t: float) -> np.ndarray:
    """
    Evaluate a non-rational B-spline by de Boor's algorithm.

    Args:
    - degree: Its degree.
    - knots: Its knot vector.
    - control: Its control points, one row each.
    - t: The parameter, inside the knots' working range.

    Returns:
    - The point at t.
    """
    count = len(control)
    span = degree
    while span < count - 1 and knots[span + 1] <= t:
        span += 1
    d = [control[j + span - degree].astype(float) for j in range(degree + 1)]
    for r in range(1, degree + 1):
        for j in range(degree, r - 1, -1):
            low, high = knots[j + span - degree], knots[j + 1 + span - r]
            alpha = 0.0 if high == low else (t - low) / (high - low)
            d[j] = (1.0 - alpha) * d[j - 1] + alpha * d[j]
    return d[degree]


def elevate(points: np.ndarray) -> np.ndarray:
    """
    Raise a Bezier curve's degree by one without changing its shape.

    Args:
    - points: Its control points, one row each.

    Returns:
    - One more control point for the same curve.
    """
    n = len(points)
    raised = [points[0]]
    raised += [(i / n) * points[i - 1] + (1 - i / n) * points[i] for i in range(1, n)]
    raised.append(points[-1])
    return np.array(raised)


def bezier_pieces(data: dict) -> list[list[tuple[float, float]]] | None:
    """
    Split a NURBS sketch curve into the Bezier pieces SolidCraft draws exactly.

    A control point spline with degree + 1 points is one Bezier piece, and every
    knot span of a non-rational B-spline is a polynomial: its Bezier points are
    found by sampling it and solving the Bernstein system, then raised to the
    degree SolidCraft has, 3 or 5.

    Args:
    - data: The curve's geometry as cadmpeg decodes it.

    Returns:
    - Each piece's control points, 4 or 6 of them, first to last; None for a
      rational curve or one of a degree above 5.
    """
    degree, knots = int(data["degree"]), [float(k) for k in data["knots"]]
    control = np.array([[p["u"], p["v"]] for p in data["control_points"]], float)
    weights = data.get("weights") or []
    if degree < 1 or degree > 5 or (weights and max(weights) - min(weights) > 1e-12):
        return None
    target = 3 if degree <= 3 else 5
    low, high = knots[degree], knots[len(control)]
    breaks = sorted({k for k in knots if low <= k <= high})
    samples = [i / degree for i in range(degree + 1)]
    bernstein = np.array([[math.comb(degree, i) * s**i * (1 - s) ** (degree - i) for i in range(degree + 1)] for s in samples])
    pieces: list[list[tuple[float, float]]] = []
    for start, end in zip(breaks, breaks[1:], strict=False):
        if end - start <= 1e-12:
            continue
        values = np.array([nurbs_point(degree, knots, control, start + (end - start) * s) for s in samples])
        points = np.linalg.solve(bernstein, values)
        while len(points) < target + 1:
            points = elevate(points)
        piece = [tuple(map(float, p)) for p in points]
        if pieces:
            piece[0] = pieces[-1][-1]
        pieces.append(piece)
    return pieces


def bezier_at(points: list[tuple[float, float]], s: float) -> tuple[float, float]:
    """
    Evaluate a Bezier curve.

    Args:
    - points: Its control points.
    - s: The parameter, 0 to 1.

    Returns:
    - The point at s.
    """
    n = len(points) - 1
    return tuple(sum(math.comb(n, i) * (1 - s) ** (n - i) * s**i * p[k] for i, p in enumerate(points)) for k in (0, 1))


@dataclass
class Curve:
    """
    A sketch line, arc, circle or NURBS spline, in the sketch's own millimetres.
    """

    id: str
    kind: str
    construction: bool
    data: dict

    def polyline(self) -> list[tuple[float, float]]:
        """
        Approximate the curve by straight pieces.

        Returns:
        - The points along it, first to last; an arc runs counter-clockwise.
        """
        if self.kind == "line":
            return [(self.data["start"]["u"], self.data["start"]["v"]), (self.data["end"]["u"], self.data["end"]["v"])]
        if self.kind == "nurbs":
            pieces = bezier_pieces(self.data) or []
            points = [bezier_at(piece, i / SPLINE_STEPS) for piece in pieces for i in range(SPLINE_STEPS)]
            return points + [pieces[-1][-1]] if pieces else [(p["u"], p["v"]) for p in self.data["control_points"]]
        cu, cv, radius = self.data["center"]["u"], self.data["center"]["v"], self.data["radius"]
        start, end = (0.0, math.tau) if self.kind == "circle" else (self.data["start_angle"], self.data["end_angle"])
        sweep = (end - start) % math.tau or math.tau
        count = max(4, math.ceil(ARC_CHORDS * sweep / math.tau))
        return [(cu + radius * math.cos(start + sweep * i / count), cv + radius * math.sin(start + sweep * i / count)) for i in range(count + 1)]

    def identity(self) -> tuple:
        """
        Describe the curve's shape, so duplicates can be told.

        Returns:
        - A key equal for two curves drawn on top of one another.
        """
        points = self.polyline()
        ends = sorted((round(points[0][0], 5), round(points[0][1], 5), round(points[-1][0], 5), round(points[-1][1], 5)))
        middle = points[len(points) // 2]
        return (self.kind, *ends, round(middle[0], 5), round(middle[1], 5))


@dataclass
class Sketch:
    """
    A sketch: its plane, its curves and the closed chains they form.
    """

    id: str
    origin: np.ndarray
    x_dir: np.ndarray
    y_dir: np.ndarray
    normal: np.ndarray
    curves: dict[str, Curve]
    #: Closed chains of curve ids, as the file lists them.  A curve named twice
    #: in one chain is a slit, not a boundary.
    loops: list[list[str]]
    #: Its points as the file lists them: point id -> (u, v), millimetres.
    points: dict[str, tuple[float, float]] = field(default_factory=dict)
    #: Its constraints, as cadmpeg decodes them.
    constraints: list[dict] = field(default_factory=list)
    #: The name it was drawn under in SolidCraft, once it has been.
    drawn_as: str = ""
    #: Curve id in the file -> the id SolidCraft gave the curve drawn for it.
    drawn_ids: dict[str, str] = field(default_factory=dict)
    #: Its regions as SolidCraft finds them: the sample points in each.
    regions: list[list[tuple[float, float]]] | None = None

    def world(self, point) -> np.ndarray:
        """
        Place a sketch point in the model.

        Args:
        - point: (u, v) in the sketch, millimetres.

        Returns:
        - The same point as model x, y, z.
        """
        return self.origin + point[0] * self.x_dir + point[1] * self.y_dir

    def local(self, point) -> tuple[float, float]:
        """
        Drop a model point onto the sketch.

        Args:
        - point: Model x, y, z in millimetres.

        Returns:
        - Its (u, v) in the sketch.
        """
        offset = np.asarray(point, float) - self.origin
        return float(offset @ self.x_dir), float(offset @ self.y_dir)

    def slits(self) -> set[str]:
        """
        Find the curves that are slits rather than boundaries.

        Returns:
        - Ids of curves a chain names more than once.
        """
        return {name for loop in self.loops for name in loop if loop.count(name) > 1}

    def inside_loop(self, index: int, point) -> bool:
        """
        Tell whether a point is inside one closed chain.

        An even-odd test: a slit is crossed twice and cancels.

        Args:
        - index: Which chain of `loops`.
        - point: (u, v) in the sketch.

        Returns:
        - True when the point is inside the chain.
        """
        x, y = point
        crossings = 0
        for name in self.loops[index]:
            line = self.curves[name].polyline() if name in self.curves else []
            for (x1, y1), (x2, y2) in zip(line, line[1:], strict=False):
                if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
                    crossings += 1
        return crossings % 2 == 1

    def sample_points(self, offsets: tuple[float, ...] = (0.15, 1.0, 3.0), per_segment: int = 8) -> list[tuple[float, float]]:
        """
        Scatter points to either side of every curve, close by and further off.

        Every region of a sketch is bounded by curves, so the close ones reach
        every region wider than the smallest offset without working the regions
        out.  The further ones sit clear of the rounding a later fillet leaves
        along a region's edge, which the close ones would mistake for a cut.

        Args:
        - offsets: Distances from the curve, in millimetres.
        - per_segment: Points along each straight line, per side and offset.

        Returns:
        - The points, as (u, v) in the sketch.
        """
        points: list[tuple[float, float]] = []
        seen: set[tuple] = set()
        for curve in self.curves.values():
            if curve.identity() in seen:
                continue
            seen.add(curve.identity())
            line = curve.polyline()
            steps = per_segment if curve.kind == "line" else 1
            for start, end in zip(line, line[1:], strict=False):
                points += points_beside(start, end, steps, offsets)
        return points


def points_beside(start, end, steps: int, offsets: tuple[float, ...]) -> list[tuple[float, float]]:
    """
    Scatter points to either side of one straight piece of a curve.

    Args:
    - start: Where the piece starts, (u, v).
    - end: Where it ends.
    - steps: Points along it, per side and offset.
    - offsets: Distances from it, in millimetres.

    Returns:
    - The points; none for a piece of no length.
    """
    (x1, y1), (x2, y2) = start, end
    length = math.hypot(x2 - x1, y2 - y1)
    if length < 1e-9:
        return []
    nx, ny = -(y2 - y1) / length, (x2 - x1) / length
    points = []
    for i in range(steps):
        t = (i + 0.5) / steps
        mx, my = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
        for offset in offsets:
            points += [(mx + nx * offset, my + ny * offset), (mx - nx * offset, my - ny * offset)]
    return points


@dataclass
class Feature:
    """
    One entry of the Fusion timeline.
    """

    ordinal: int
    #: Fusion's own label: ``Extrude 2``.
    name: str
    #: ``Sketch``, ``Extrude``, ``Fillet``, ``Hole``, ``WorkPlane``...
    kind: str
    definition: dict
    dependencies: list[str]
    #: The same timeline entry as ezf3d reads it, for its parameters.
    ez: object | None = None
    #: The Fusion bodies the entry makes or changes (``f3d:brep:entity#2``); empty when not decoded.
    outputs: list[str] = field(default_factory=list)

    def parameter(self, role: str):
        """
        Look up the parameter filling one slot of the feature.

        Args:
        - role: The slot's name, such as ``AlongDistance`` or ``Radius``.

        Returns:
        - The ezf3d parameter, or None when the feature has none in that slot.
        """
        return self.ez.role(role) if self.ez is not None else None


@dataclass
class Design:
    """
    One Fusion document, read.
    """

    name: str
    linked: bool
    f3d: Path
    features: list[Feature] = field(default_factory=list)
    sketches: dict[str, Sketch] = field(default_factory=dict)
    feature_ids: dict[str, Feature] = field(default_factory=dict)
    parameters: list = field(default_factory=list)
    #: Cylinders of the finished solid: (point on axis, axis, radius), mm.
    cylinders: list[tuple[np.ndarray, np.ndarray, float]] = field(default_factory=list)
    #: Axes of the finished solid's cylinders, cones and tori: (point on axis, direction), mm.
    turn_axes: list[tuple[np.ndarray, np.ndarray]] = field(default_factory=list)
    #: ASM edge slot -> the end points the file records for it, mm.
    edge_ends: dict[int, list[tuple[np.ndarray, np.ndarray]]] = field(default_factory=dict)
    #: The document's file name inside the archive, which a design inserting it refers to.
    source: str = ""
    #: The documents this one inserts, in order: file name, and where it is placed as a 4x4 matrix in mm.
    placements: list[tuple[str, np.ndarray]] = field(default_factory=list)
    #: Id of a native group of picked curves or edges -> how many it holds.
    group_sizes: dict[str, int] = field(default_factory=dict)
    #: (min xyz, max xyz) of the finished bodies' vertices in mm, as ezf3d reads them.
    bounds: tuple[list[float], list[float]] | None = None
    notes: list[str] = field(default_factory=list)


def vector(value: dict) -> np.ndarray:
    """
    Turn a CADIR point or direction into an array.

    Args:
    - value: A mapping with ``x``, ``y`` and ``z``.

    Returns:
    - The three numbers.
    """
    return np.array([value["x"], value["y"], value["z"]], float)


def collect_edges(node, out: dict[int, list]) -> None:
    """
    Gather the end points of every edge the native records place.

    A record with ``edge_slots`` and ``positions`` of equal length describes a
    face boundary: edge i runs from position i to position i + 1.

    Args:
    - node: Any part of the CADIR native section.
    - out: Edge slot -> list of (start, end), added to in place.
    """
    if isinstance(node, dict):
        slots, positions = node.get("edge_slots"), node.get("positions")
        if isinstance(slots, list) and isinstance(positions, list) and slots and len(slots) == len(positions):
            for i, slot in enumerate(slots):
                out.setdefault(slot, []).append((vector(positions[i]), vector(positions[(i + 1) % len(positions)])))
        for value in node.values():
            collect_edges(value, out)
    elif isinstance(node, list):
        for value in node:
            collect_edges(value, out)


def sketch_frame(record: dict, placements: dict[int, list]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Work out where a sketch sits.

    Args:
    - record: The sketch's CADIR record.
    - placements: Sketch number -> Fusion's own 4x4 matrix for it.

    Returns:
    - Origin (mm), x direction, y direction and normal.
    """
    suffix = int(record["id"].rsplit("@", 1)[-1])
    if suffix not in placements:
        placement = record["placement"]
        origin, normal, x_dir = vector(placement["origin"]), vector(placement["normal"]), vector(placement["u_axis"])
        return origin, x_dir, np.cross(normal, x_dir), normal
    # Fusion's matrix is in centimetres: columns x, y, normal, origin.
    matrix = np.array(placements[suffix], float)
    x_dir, y_dir, normal, origin = matrix[:3, 0], matrix[:3, 1], matrix[:3, 2], matrix[:3, 3] * CM_TO_MM
    # Curve coordinates are measured from the model origin dropped onto the
    # plane, not from the matrix's own origin: a sketch on a work plane
    # carries an in-plane offset its curves do not include.
    return (origin @ normal) * normal, x_dir, y_dir, normal


def is_degenerate(geometry: dict) -> bool:
    """
    Tell whether a sketch line is too short to be one.

    Some sketches hold lines one millionth of a millimetre long, which Fusion
    leaves out of its profiles; SolidCraft would make each one a region of its
    own and a hole in the region around it.

    Args:
    - geometry: The curve's geometry as cadmpeg decodes it.

    Returns:
    - True for a line shorter than DEGENERATE_LENGTH.
    """
    if geometry["kind"] != "line":
        return False
    start, end = geometry["start"], geometry["end"]
    return math.hypot(end["u"] - start["u"], end["v"] - start["v"]) < DEGENERATE_LENGTH


def build_sketch(record: dict, entities: list[dict], constraints: list[dict], placements: dict[int, list]) -> Sketch:
    """
    Build a sketch from its CADIR records.

    Args:
    - record: The sketch's record.
    - entities: The records of its points and curves.
    - constraints: The definitions of its constraints.
    - placements: Sketch number -> Fusion's own 4x4 matrix for it.

    Returns:
    - The sketch, with its lines, arcs, circles, points and constraints.
    """
    origin, x_dir, y_dir, normal = sketch_frame(record, placements)
    curves = {
        entity["id"]: Curve(entity["id"], entity["geometry"]["kind"], bool(entity.get("construction")), entity["geometry"])
        for entity in entities
        if entity["geometry"]["kind"] in ("line", "arc", "circle", "nurbs") and not is_degenerate(entity["geometry"])
    }
    points = {
        entity["id"]: (float(entity["geometry"]["position"]["u"]), float(entity["geometry"]["position"]["v"]))
        for entity in entities
        if entity["geometry"]["kind"] == "point" and "position" in entity["geometry"]
    }
    loops = [[item["entity"] for item in loop] for loop in record.get("profiles", [])]
    return Sketch(record["id"], origin, x_dir, y_dir, normal, curves, loops, points, constraints)


def loose_ends(sketch: Sketch) -> list[tuple[float, float]]:
    """
    Find the curve ends no other curve meets.

    Args:
    - sketch: The sketch.

    Returns:
    - Each loose end, (u, v).
    """
    ends = [
        end
        for curve in sketch.curves.values()
        if curve.kind in ("line", "arc", "nurbs") and not curve.construction
        for end in (curve.polyline()[0], curve.polyline()[-1])
    ]
    return [end for number, end in enumerate(ends) if not any(math.dist(end, other) < LOOSE_TOLERANCE for k, other in enumerate(ends) if k != number)]


def lone_points(sketch: Sketch) -> list[tuple[float, float]]:
    """
    Find the sketch points that are no curve's end or centre.

    Args:
    - sketch: The sketch.

    Returns:
    - Each such point once, (u, v).
    """
    used = [end for curve in sketch.curves.values() if curve.kind != "circle" for end in (curve.polyline()[0], curve.polyline()[-1])]
    used += [(curve.data["center"]["u"], curve.data["center"]["v"]) for curve in sketch.curves.values() if curve.kind in ("arc", "circle")]
    lone: list[tuple[float, float]] = []
    for point in sketch.points.values():
        if all(math.dist(point, other) >= LOOSE_TOLERANCE for other in used + lone):
            lone.append(point)
    return lone


def conic_guesses(sketch: Sketch) -> list[tuple[tuple[float, float], tuple[float, float], tuple[float, float]]]:
    """
    Work out the conic curves a sketch had, which cadmpeg does not decode.

    A conic is drawn from a start through the pull of an apex point to an end.
    cadmpeg drops the curve but keeps its apex as a point that no curve uses,
    and its ends show as loose ends of the curves beside it. When there are
    exactly two loose ends per such point, each point is paired with two ends
    so the conics are as short as they can be.

    Args:
    - sketch: The sketch.

    Returns:
    - (start, apex, end) for each conic, or nothing when the sketch shows no
      such gap or it cannot be paired up.
    """
    apexes, ends = lone_points(sketch), loose_ends(sketch)
    if not apexes or len(ends) != 2 * len(apexes) or len(ends) > MAX_CONIC_ENDS:
        return []
    best, best_length = [], math.inf
    for order in itertools.permutations(range(len(ends))):
        pairs = [(ends[order[2 * k]], apex, ends[order[2 * k + 1]]) for k, apex in enumerate(apexes)]
        # Each pair is counted once whichever end comes first.
        if any(order[2 * k] > order[2 * k + 1] for k in range(len(apexes))):
            continue
        if any(abs((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])) < LOOSE_TOLERANCE for a, b, c in pairs):
            continue
        length = sum(math.dist(a, b) + math.dist(b, c) for a, b, c in pairs)
        if length < best_length:
            best, best_length = pairs, length
    return best


@cache
def cadmpeg_version(cadmpeg: Path) -> tuple[int, ...]:
    """
    Ask cadmpeg which release it is.

    Releases from 0.6 on take different options and write the IR 11 dump.

    Args:
    - cadmpeg: The cadmpeg executable.

    Returns:
    - Its version, as (major, minor, patch); () when it cannot be told.
    """
    try:
        run = subprocess.run([str(cadmpeg), "--version"], check=False, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        logger.error("cadmpeg --version could not be run: %s", error)
        return ()
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", run.stdout + run.stderr)
    version = tuple(int(part) for part in found.groups()) if found else ()
    logger.info("cadmpeg at %s is version %s", cadmpeg, ".".join(map(str, version)) or "unknown")
    return version


def dump_cadir(cadmpeg: Path, f3d: Path) -> dict:
    """
    Have cadmpeg decode a Fusion document.

    Args:
    - cadmpeg: The cadmpeg executable.
    - f3d: The Fusion document.

    Returns:
    - cadmpeg's CADIR dump of it, parsed, in cadmpeg 0.5.5's layout: a dump
      from cadmpeg 0.7 on (IR 11) is rewritten into it.

    Raises:
    - ConversionError: If cadmpeg cannot be run, fails, or writes something unreadable.
    """
    target = f3d.with_suffix(".cadir.json")
    # The document is always Fusion; without the format named, cadmpeg guesses from
    # its content and refuses some small documents as ambiguous between f3d, FCStd and STEP.
    command = [str(cadmpeg), "dump", str(f3d), "--input-format", "f3d", "-o", str(target), "--force"]
    try:
        subprocess.run(command, capture_output=True, check=True)
        cadir = json.loads(target.read_text(encoding="utf-8"))
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode("utf-8", "replace").strip()
        logger.error("cadmpeg dump of %s failed with code %s: %s", f3d, error.returncode, detail)
        raise ConversionError(f"cadmpeg could not decode {f3d.name}: {detail[-500:]}") from error
    except (OSError, json.JSONDecodeError) as error:
        logger.error("cadmpeg dump of %s could not be run or read: %s", f3d, error)
        raise ConversionError(f"cadmpeg's dump of {f3d.name} could not be run or read: {error}") from error
    if not is_ir11(cadir):
        return cadir
    logger.info("%s: cadmpeg wrote an IR %s dump; reading it as cadmpeg 0.5.5's layout", f3d.name, cadir.get("ir_version"))
    try:
        return to_legacy(cadir)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        logger.exception("cadmpeg's IR %s dump of %s could not be rewritten", cadir.get("ir_version"), f3d)
        raise ConversionError(f"cadmpeg's dump of {f3d.name} is not laid out as expected: {error!r}") from error


def read_sketches(design: Design, records: dict, arenas: dict) -> None:
    """
    Fill in a design's sketches.

    Args:
    - design: The design being read; its `sketches` are set.
    - records: The CADIR ``model`` section.
    - arenas: The CADIR native Fusion records.
    """
    placements = {item["entity_suffix"]: item["transform"] for item in arenas.get("design_sketch_placements", [])}
    by_sketch: dict[str, list[dict]] = {}
    for entity in records.get("sketch_entities", []):
        by_sketch.setdefault(entity["sketch"], []).append(entity)
    constraints: dict[str, list[dict]] = {}
    for constraint in records.get("sketch_constraints", []):
        constraints.setdefault(constraint.get("sketch", ""), []).append(constraint.get("definition") or {})
    for record in records.get("sketches", []):
        design.sketches[record["id"]] = build_sketch(record, by_sketch.get(record["id"], []), constraints.get(record["id"], []), placements)


def read_parameters(design: Design, doc) -> list:
    """
    Fill in a design's parameters and read its timeline as ezf3d sees it.

    Args:
    - design: The design being read; its `parameters` are set.
    - doc: The document as ezf3d opened it.

    Returns:
    - ezf3d's timeline entries, each with the parameters that drive it; empty
      when the document has no design or ezf3d cannot read it.
    """
    if doc.design is None:
        return []
    try:
        parameters = model.read_parameters(doc.design)
        design.parameters = list(parameters)
        return list(model.read_timeline(doc.design, parameters.values))
    except EZF3D_ERRORS as error:
        logger.error("ezf3d could not read the parameters or timeline of %s: %r", design.name, error)
        design.notes.append(f"ezf3d could not read the parameters ({error}); features use plain values")
        design.parameters = []
        return []


def read_features(design: Design, records: dict, ez_features: list) -> None:
    """
    Fill in a design's timeline.

    Args:
    - design: The design being read; its `features` and `feature_ids` are set.
    - records: The CADIR ``model`` section.
    - ez_features: The same timeline as ezf3d reads it.
    """
    ordered = sorted(records.get("features", []), key=lambda item: item["ordinal"])
    aligned = len(ordered) == len(ez_features)
    if not aligned and ordered:
        logger.error("%s: cadmpeg lists %d timeline entries, ezf3d %d", design.name, len(ordered), len(ez_features))
        design.notes.append("ezf3d and cadmpeg disagree on the timeline length; features use plain values, not parameters")
    for record in ordered:
        feature = Feature(
            ordinal=record["ordinal"],
            name=record.get("name") or record.get("source_tag") or f"Feature {record['ordinal'] + 1}",
            kind=record.get("source_tag") or "",
            definition=record.get("definition") or {},
            dependencies=record.get("dependencies") or [],
            ez=ez_features[record["ordinal"]] if aligned else None,
            outputs=[item for item in record.get("outputs") or [] if isinstance(item, str)],
        )
        design.features.append(feature)
        design.feature_ids[record["id"]] = feature


def read_placements(design: Design, records: dict) -> None:
    """
    Fill in where a design places the documents it inserts.

    Args:
    - design: The design being read; its `placements` are set.
    - records: The CADIR ``model`` section.
    """
    for occurrence in sorted(records.get("occurrences", []), key=lambda item: item.get("ordinal", 0)):
        path = occurrence.get("prototype", {}).get("document", {}).get("path")
        matrix = np.array(occurrence.get("transform") or [], float)
        if not path or matrix.shape != (4, 4):
            continue
        # The translation is in the last column; a matrix that has it in the last row is the other way round.
        if np.any(np.abs(matrix[3, :3]) > 1e-12) and not np.any(np.abs(matrix[:3, 3]) > 1e-12):
            matrix = matrix.T
        design.placements.append((Path(path).name, matrix))


def read_cylinders(design: Design, records: dict) -> None:
    """
    Fill in the cylinders of a design's finished solid.

    Args:
    - design: The design being read; its `cylinders` are set.
    - records: The CADIR ``model`` section.
    """
    for surface in records.get("surfaces", []):
        geometry = surface.get("geometry", {})
        if geometry.get("kind") == "cylinder":
            design.cylinders.append((vector(geometry["origin"]), vector(geometry["axis"]), float(geometry["radius"])))
        if geometry.get("kind") in ("cylinder", "cone", "torus") and "origin" in geometry and "axis" in geometry:
            design.turn_axes.append((vector(geometry["origin"]), vector(geometry["axis"])))


def read_bounds(design: Design, doc) -> None:
    """
    Fill in the bounds of a design's finished bodies, as ezf3d reads them.

    Args:
    - design: The design being read; its `bounds` are set when ezf3d can read the bodies.
    - doc: The document as ezf3d opened it.
    """
    try:
        bodies = [body for body in doc.bodies if body.has_history] or doc.bodies
        points = [
            coedge.edge.start.position
            for body in bodies
            for face in Shape(body.model()).faces()
            for loop in face.loops()
            for coedge in loop.coedges()
            if coedge.edge is not None and coedge.edge.start is not None and coedge.edge.start.position is not None
        ]
    except EZF3D_ERRORS as error:
        logger.error("ezf3d could not read the bodies of %s: %r", design.name, error)
        design.notes.append(f"ezf3d could not read the bodies ({error})")
        return
    if points:
        design.bounds = (
            [round(min(float(p[i]) for p in points) * CM_TO_MM, 6) for i in range(3)],
            [round(max(float(p[i]) for p in points) * CM_TO_MM, 6) for i in range(3)],
        )


def read_design(doc, name: str, linked: bool, f3d: Path, cadir: dict) -> Design:
    """
    Combine cadmpeg's dump of a document with ezf3d's reading of it.

    Args:
    - doc: The document as ezf3d opened it.
    - name: The document's name.
    - linked: Whether it is a document the root design inserts.
    - f3d: The document on disk.
    - cadir: cadmpeg's dump of it.

    Returns:
    - The design: timeline, sketches, parameters and what its finished solid shows.

    Raises:
    - ConversionError: If the dump lacks a section the rebuild cannot do without.
    """
    design = Design(name=name, linked=linked, f3d=f3d, source=Path(str(doc.source).rsplit("!", 1)[-1]).name)
    try:
        records = cadir["model"]
        arenas = cadir.get("native", {}).get("f3d", {}).get("arenas", {})
        read_sketches(design, records, arenas)
        read_features(design, records, read_parameters(design, doc))
        read_cylinders(design, records)
        read_placements(design, records)
        design.group_sizes = {group["id"]: len(group.get("members") or []) for group in arenas.get("design_construction_operand_groups", []) if "id" in group}
        collect_edges(arenas, design.edge_ends)
    except (KeyError, TypeError, ValueError) as error:
        logger.error("cadmpeg's dump of %s is not laid out as expected: %r", name, error)
        raise ConversionError(f"cadmpeg's dump of {name} is not laid out as expected: {error!r}") from error
    read_bounds(design, doc)
    logger.info("%s: %d timeline steps, %d sketches, %d parameters", name, len(design.features), len(design.sketches), len(design.parameters))
    return design
