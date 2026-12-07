from __future__ import annotations

import logging
import math

logger = logging.getLogger(__name__)

#: Largest angle (radians) one straight piece of a drawn arc or circle spans.
ARC_STEP = math.radians(3.0)
#: Two points closer than this (mm) are the same point.
JOIN_TOLERANCE = 1e-3
#: A face whose area is off SolidCraft's by more than this share is not the region.
AREA_TOLERANCE = 0.02
#: ...or by more than this (mm2), whichever is larger: a sliver between a curve and
#: a curve drawn with chords has an area of a few thousandths that chords miss by tenths.
AREA_FLOOR = 1e-3
#: How far (mm, at least) a face's centroid may be from the region's.
CENTROID_TOLERANCE = 0.5
#: Straight pieces a conic is drawn with.
CONIC_STEPS = 48
#: Straight pieces a control point spline is drawn with.
SPLINE_STEPS = 32


class Shape:
    """
    One sketch curve as geometry: a line segment, an arc or a circle.

    SolidCraft's arcs turn counter-clockwise from their start to their end.
    """

    def __init__(self, curve: dict) -> None:
        """
        Read a curve as ``sketch.inspect`` lists it.

        Args:
        - curve: The curve; its ``type`` is line, arc or circle.

        Raises:
        - ValueError: For another kind of curve, or one without positions.
        """
        self.kind = curve.get("type")
        if self.kind == "line" and curve.get("start_at") and curve.get("end_at"):
            self.start, self.end = tuple(curve["start_at"]), tuple(curve["end_at"])
        elif self.kind == "arc" and curve.get("center_at") and curve.get("start_at") and curve.get("end_at"):
            self.center, self.start, self.end = tuple(curve["center_at"]), tuple(curve["start_at"]), tuple(curve["end_at"])
            self.radius = math.dist(self.center, self.start)
            self.first = self.angle(self.start)
            self.span = (self.angle(self.end) - self.first) % math.tau or math.tau
        elif self.kind == "circle" and curve.get("center_at") and curve.get("radius"):
            self.center, self.radius = tuple(curve["center_at"]), float(curve["radius"])
            self.first, self.span = 0.0, math.tau
        else:
            raise ValueError(f"a {self.kind} curve is not drawn")

    def angle(self, point: tuple[float, float]) -> float:
        """
        Give a point's angle about the centre.

        Args:
        - point: The point.

        Returns:
        - The angle in radians.
        """
        return math.atan2(point[1] - self.center[1], point[0] - self.center[0])

    def position(self, point: tuple[float, float]) -> float | None:
        """
        Say how far along the curve a point on it is.

        Args:
        - point: A point on the curve's line or circle.

        Returns:
        - 0 at the start to 1 at the end (a share of the turn for a circle), or
          None when the point is off the curve's span.
        """
        if self.kind == "line":
            dx, dy = self.end[0] - self.start[0], self.end[1] - self.start[1]
            length2 = dx * dx + dy * dy
            if length2 == 0:
                return None
            t = ((point[0] - self.start[0]) * dx + (point[1] - self.start[1]) * dy) / length2
            slack = JOIN_TOLERANCE / math.sqrt(length2)
            return min(max(t, 0.0), 1.0) if -slack <= t <= 1 + slack else None
        offset = (self.angle(point) - self.first) % math.tau
        slack = JOIN_TOLERANCE / max(self.radius, JOIN_TOLERANCE)
        if self.kind == "circle":
            return offset / math.tau
        if offset <= self.span + slack:
            return min(offset / self.span, 1.0)
        # Just before the start, by rounding.
        return 0.0 if offset >= math.tau - slack else None

    def distance(self, point: tuple[float, float]) -> float:
        """
        Say how far a point is from the curve's line or circle.

        Args:
        - point: The point.

        Returns:
        - The distance in millimetres, ignoring where the curve's span ends.
        """
        if self.kind == "line":
            dx, dy = self.end[0] - self.start[0], self.end[1] - self.start[1]
            length = math.hypot(dx, dy)
            if length == 0:
                return math.dist(point, self.start)
            return abs((point[0] - self.start[0]) * dy - (point[1] - self.start[1]) * dx) / length
        return abs(math.dist(point, self.center) - self.radius)

    def at(self, share: float) -> tuple[float, float]:
        """
        Give the point a share of the way along the curve.

        Args:
        - share: 0 at the start to 1 at the end.

        Returns:
        - The point.
        """
        if self.kind == "line":
            return (self.start[0] + share * (self.end[0] - self.start[0]), self.start[1] + share * (self.end[1] - self.start[1]))
        angle = self.first + share * self.span
        return (self.center[0] + self.radius * math.cos(angle), self.center[1] + self.radius * math.sin(angle))

    def between(self, low: float, high: float) -> list[tuple[float, float]]:
        """
        Draw the part of the curve between two positions.

        Args:
        - low: Where it starts, 0 to 1.
        - high: Where it ends, above ``low``.

        Returns:
        - Points from one end to the other.
        """
        if self.kind == "line":
            return [self.at(low), self.at(high)]
        steps = max(1, math.ceil((high - low) * self.span / ARC_STEP))
        return [self.at(low + (high - low) * i / steps) for i in range(steps + 1)]

    def ends(self) -> list[tuple[float, float]]:
        """
        Give the curve's end points.

        Returns:
        - Start and end; none for a circle.
        """
        return [self.start, self.end] if self.kind in ("line", "arc") else []


def line_line(a: Shape, b: Shape) -> list[tuple[float, float]]:
    """
    Find where the lines through two segments cross.

    Args:
    - a: A line.
    - b: Another line.

    Returns:
    - The crossing, or nothing when they are parallel.
    """
    (x1, y1), (x2, y2), (x3, y3), (x4, y4) = a.start, a.end, b.start, b.end
    denominator = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(denominator) < 1e-12:
        return []
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / denominator
    return [(x1 + t * (x2 - x1), y1 + t * (y2 - y1))]


def line_circle(line: Shape, round_: Shape) -> list[tuple[float, float]]:
    """
    Find where the line through a segment meets a circle.

    Args:
    - line: The line.
    - round_: An arc or a circle.

    Returns:
    - Up to two points; a line that only grazes the circle gives its touching point.
    """
    (x1, y1), (x2, y2), (cx, cy) = line.start, line.end, round_.center
    dx, dy = x2 - x1, y2 - y1
    a = dx * dx + dy * dy
    if a == 0:
        return []
    # The foot of the perpendicular from the centre, and how far either way the circle reaches.
    t = ((cx - x1) * dx + (cy - y1) * dy) / a
    fx, fy = x1 + t * dx, y1 + t * dy
    gap2 = round_.radius**2 - ((fx - cx) ** 2 + (fy - cy) ** 2)
    if gap2 < -(JOIN_TOLERANCE**2):
        return []
    reach = math.sqrt(max(gap2, 0.0) / a)
    return [(fx - reach * dx, fy - reach * dy), (fx + reach * dx, fy + reach * dy)]


def circle_circle(a: Shape, b: Shape) -> list[tuple[float, float]]:
    """
    Find where two circles meet.

    Args:
    - a: An arc or a circle.
    - b: Another.

    Returns:
    - Up to two points.
    """
    d = math.dist(a.center, b.center)
    if d < 1e-12 or d > a.radius + b.radius + JOIN_TOLERANCE or d < abs(a.radius - b.radius) - JOIN_TOLERANCE:
        return []
    along = (a.radius**2 - b.radius**2 + d * d) / (2 * d)
    height = math.sqrt(max(a.radius**2 - along**2, 0.0))
    ux, uy = (b.center[0] - a.center[0]) / d, (b.center[1] - a.center[1]) / d
    mx, my = a.center[0] + along * ux, a.center[1] + along * uy
    return [(mx - height * uy, my + height * ux), (mx + height * uy, my - height * ux)]


def crossings(a: Shape, b: Shape) -> list[tuple[float, float]]:
    """
    Find every point where two curves meet: shared ends and crossings.

    Args:
    - a: A curve.
    - b: Another.

    Returns:
    - The points on both curves' spans.
    """
    if a.kind == "line" and b.kind == "line":
        found = line_line(a, b)
    elif a.kind == "line":
        found = line_circle(a, b)
    elif b.kind == "line":
        found = line_circle(b, a)
    else:
        found = circle_circle(a, b)
    found += [p for p in a.ends() for q in b.ends() if math.dist(p, q) < JOIN_TOLERANCE]
    return [p for p in found if a.position(p) is not None and b.position(p) is not None]


class Graph:
    """
    Curves split where they meet, as a planar graph whose faces are the regions they close.
    """

    def __init__(self) -> None:
        """
        Start with no nodes or edges.
        """
        self.nodes: list[tuple[float, float]] = []
        # Half-edges: (from node, to node, points from one to the other).
        self.edges: list[tuple[int, int, list[tuple[float, float]]]] = []

    def node(self, point: tuple[float, float]) -> int:
        """
        Find the node at a point, adding one when there is none.

        Args:
        - point: The point.

        Returns:
        - The node's number.
        """
        for number, there in enumerate(self.nodes):
            if math.dist(there, point) < JOIN_TOLERANCE:
                return number
        self.nodes.append(point)
        return len(self.nodes) - 1

    def add(self, points: list[tuple[float, float]]) -> None:
        """
        Add one piece of curve as a pair of half-edges.

        Args:
        - points: The piece, end to end.
        """
        start, end = self.node(points[0]), self.node(points[-1])
        if start == end and len(points) <= 2:
            return
        # A curve drawn over part of another, such as a short line along a longer
        # one, gives the same piece twice; a second copy would close a face of no area.
        middle = points[len(points) // 2] if len(points) > 2 else ((points[0][0] + points[-1][0]) / 2, (points[0][1] + points[-1][1]) / 2)
        for there, back, other in self.edges:
            if (there, back) == (start, end):
                theirs = other[len(other) // 2] if len(other) > 2 else ((other[0][0] + other[-1][0]) / 2, (other[0][1] + other[-1][1]) / 2)
                if math.dist(middle, theirs) < JOIN_TOLERANCE:
                    return
        self.edges.append((start, end, points))
        self.edges.append((end, start, points[::-1]))

    def faces(self) -> list[list[tuple[float, float]]]:
        """
        Trace every face of the graph with its inside on the left.

        Returns:
        - Each bounded face as a polygon, counter-clockwise.
        """
        leaving: dict[int, list[int]] = {}
        for number, (start, _, points) in enumerate(self.edges):
            leaving.setdefault(start, []).append(number)

        def heading(number: int) -> float:
            points = self.edges[number][2]
            return math.atan2(points[1][1] - points[0][1], points[1][0] - points[0][0])

        for start in leaving:
            leaving[start].sort(key=heading)
        twin = {number: number ^ 1 for number in range(len(self.edges))}
        used: set[int] = set()
        found = []
        for first in range(len(self.edges)):
            if first in used:
                continue
            polygon: list[tuple[float, float]] = []
            number = first
            while number not in used:
                used.add(number)
                start, end, points = self.edges[number]
                polygon += points[:-1]
                around = leaving[end]
                # The next edge is the one just clockwise of the way back.
                number = around[(around.index(twin[number]) - 1) % len(around)]
            if signed_area(polygon) > 0:
                found.append(polygon)
        return found


def signed_area(polygon: list[tuple[float, float]]) -> float:
    """
    Measure a polygon, positive when it runs counter-clockwise.

    Args:
    - polygon: Its corners, in order.

    Returns:
    - Its signed area.
    """
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(polygon, polygon[1:] + polygon[:1], strict=True)) / 2.0


def centroid(polygon: list[tuple[float, float]]) -> tuple[float, float]:
    """
    Find a polygon's centroid.

    Args:
    - polygon: Its corners, in order; its area is not zero.

    Returns:
    - The centroid.
    """
    area = signed_area(polygon)
    cx = cy = 0.0
    for a, b in zip(polygon, polygon[1:] + polygon[:1], strict=True):
        cross = a[0] * b[1] - b[0] * a[1]
        cx += (a[0] + b[0]) * cross
        cy += (a[1] + b[1]) * cross
    return (cx / (6 * area), cy / (6 * area))


def contains(polygon: list[tuple[float, float]], point: tuple[float, float]) -> bool:
    """
    Tell whether a point is inside a polygon (even-odd rule).

    Args:
    - polygon: Its corners, in order.
    - point: The point, (u, v).

    Returns:
    - True when the point is inside.
    """
    x, y = point
    inside = False
    for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1], strict=True):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def conic_lines(curve: dict) -> list[dict]:
    """
    Draw a conic as straight lines.

    A conic is a rational quadratic Bezier from its start to its end, pulled
    toward its apex with the weight rho / (1 - rho).

    Args:
    - curve: The conic as ``sketch.inspect`` lists it.

    Returns:
    - Line records, start to end.

    Raises:
    - ValueError: When its positions are not given.
    """
    if not (curve.get("start_at") and curve.get("end_at") and curve.get("apex_at")):
        raise ValueError("a conic without positions is not drawn")
    start, apex, end = curve["start_at"], curve["apex_at"], curve["end_at"]
    rho = min(max(float(curve.get("rho", 0.5)), 1e-6), 1 - 1e-6)
    weight = rho / (1 - rho)
    points = []
    for i in range(CONIC_STEPS + 1):
        t = i / CONIC_STEPS
        a, b, c = (1 - t) ** 2, 2 * weight * t * (1 - t), t * t
        total = a + b + c
        points.append([(a * start[k] + b * apex[k] + c * end[k]) / total for k in range(2)])
    return [{"type": "line", "start_at": p, "end_at": q} for p, q in zip(points, points[1:], strict=False)]


def spline_lines(curve: dict) -> list[dict]:
    """
    Draw a control point spline as straight lines.

    The converter draws a spline as Bezier pieces: control point splines whose
    point count is their degree plus one.

    Args:
    - curve: The spline as ``sketch.inspect`` lists it.

    Returns:
    - Line records, start to end.

    Raises:
    - ValueError: For a fit point spline, or one that is not a single Bezier piece.
    """
    points = curve.get("points_at") or []
    if not curve.get("control") or len(points) != int(curve.get("degree", 0)) + 1:
        raise ValueError("only a single Bezier piece of a spline is drawn")
    n = len(points) - 1
    along = []
    for i in range(SPLINE_STEPS + 1):
        s = i / SPLINE_STEPS
        along.append([sum(math.comb(n, j) * (1 - s) ** (n - j) * s**j * points[j][k] for j in range(n + 1)) for k in range(2)])
    return [{"type": "line", "start_at": a, "end_at": b} for a, b in zip(along, along[1:], strict=False)]


def as_drawn(curve: dict) -> list[dict]:
    """
    Give a curve as the lines, arcs and circles the face finder reads.

    Args:
    - curve: The curve as ``sketch.inspect`` lists it.

    Returns:
    - The curve itself, or the lines a conic or spline is drawn with.
    """
    kind = curve.get("type")
    return conic_lines(curve) if kind == "conic" else spline_lines(curve) if kind == "spline" else [curve]


def loop_faces(ids: list[str], curves: dict[str, dict]) -> list[list[tuple[float, float]]] | None:
    """
    Find every face a set of curves closes.

    Args:
    - ids: The curves' ids.
    - curves: Every curve of the sketch, by id.

    Returns:
    - The bounded faces, or None when a curve is missing or of a kind not drawn.
    """
    try:
        shapes = [
            Shape(part)
            for curve_id in dict.fromkeys(ids)
            for part in as_drawn(curves[curve_id])
        ]
    except (KeyError, ValueError) as error:
        logger.debug("Curves %s cannot be drawn: %r", ids, error)
        return None
    graph = Graph()
    for shape in shapes:
        cuts = {0.0, 1.0} if shape.kind != "circle" else {0.0}
        for other in shapes:
            if other is not shape:
                cuts.update(at for at in (shape.position(p) for p in crossings(shape, other)) if at is not None)
                # A curve that ends on this one meets it there, even where the two only
                # graze, which the crossing test can miss by a rounding error.
                touching = (end for end in other.ends() if shape.distance(end) < JOIN_TOLERANCE)
                cuts.update(at for at in (shape.position(end) for end in touching) if at is not None)
        ordered = sorted(cuts)
        if shape.kind == "circle":
            ordered.append(1.0)
        for low, high in zip(ordered, ordered[1:], strict=False):
            if (high - low) * (shape.span if shape.kind != "line" else 1.0) > 1e-9:
                graph.add(shape.between(low, high))
    return graph.faces()


def pick_face(faces: list[list[tuple[float, float]]], area: float, middle: list[float] | None) -> list[tuple[float, float]] | None:
    """
    Pick the face that is a region SolidCraft lists.

    Args:
    - faces: Candidate faces.
    - area: The region's area as SolidCraft gives it, holes included.
    - middle: Its centroid, when SolidCraft gives one.

    Returns:
    - The face whose area and centroid match best, or None when none is close enough.
    """
    best, best_error = None, math.inf
    reach = max(CENTROID_TOLERANCE, 0.05 * math.sqrt(area)) if area > 0 else math.inf
    for face in faces:
        face_area = signed_area(face)
        if area > 0 and abs(face_area - area) > max(AREA_TOLERANCE * area, AREA_FLOOR):
            continue
        off = math.dist(centroid(face), middle) if middle else 0.0
        error = abs(face_area - area) / max(area, 1e-9) + off / reach
        if error < best_error:
            best, best_error = face, error
    return best


def profile_shape(profile: dict, curves: dict[str, dict]) -> tuple[list, list[list]] | None:
    """
    Draw one region SolidCraft lists: its outer loop and its holes.

    Args:
    - profile: The region from ``sketch.inspect`` (``curves``, ``holes``, ``area_mm2``, ``centroid_sketch``).
    - curves: Every curve of the sketch, by id.

    Returns:
    - The outer polygon and the hole polygons, or None when they cannot be drawn.
    """
    holes = []
    for hole in profile.get("holes", []):
        faces = loop_faces(hole, curves)
        if not faces:
            return None
        # A hole is one loop: the largest face its curves close.
        holes.append(max(faces, key=signed_area))
    faces = loop_faces(profile.get("curves", []), curves)
    if not faces:
        return None
    net = float(profile.get("area_mm2") or 0.0)
    hole_area = sum(signed_area(hole) for hole in holes)
    # The centroid SolidCraft gives is the region's, holes taken out; it is put back to the outer loop's.
    middle = profile.get("centroid_sketch")
    if middle and holes and net > 0:
        moments = [(signed_area(hole), centroid(hole)) for hole in holes]
        total = net + hole_area
        middle = [(net * middle[k] + sum(a * c[k] for a, c in moments)) / total for k in range(2)]
    outer = pick_face(faces, net + hole_area, middle)
    return (outer, holes) if outer is not None else None


def group_points(inspected: dict, points: list[tuple[float, float]]) -> list[list[tuple[float, float]]] | None:
    """
    Sort sample points into the regions ``sketch.inspect`` lists.

    Args:
    - inspected: The reply of ``sketch.inspect``, with ``profiles`` and ``curves``.
    - points: Sample points, (u, v).

    Returns:
    - The points in each region that has any, in the order their first point
      comes, then the centre SolidCraft gives for each region that cannot be
      drawn; None when no region can be drawn, so the caller falls back.
    """
    curves = {curve["id"]: curve for curve in inspected.get("curves", [])}
    shapes = []
    undrawn = []
    for profile in inspected.get("profiles", []):
        shape = profile_shape(profile, curves)
        if shape is None:
            logger.debug(
                "Region %s of %s cannot be drawn: %s; its curves %s",
                profile.get("index"),
                inspected.get("name"),
                profile,
                [curves.get(curve_id) for curve_id in profile.get("curves", []) + [i for hole in profile.get("holes", []) for i in hole]],
            )
            # The centre of a region with holes can fall in a hole, and a sliver of no area is no region.
            if not profile.get("holes") and float(profile.get("area_mm2") or 0.0) > AREA_FLOOR:
                undrawn.append(profile.get("centroid_sketch"))
            continue
        shapes.append((float(profile.get("area_mm2") or 0.0), profile.get("index"), shape))
    if undrawn and (not shapes or None in undrawn):
        return None
    # The smallest region holding a point is the one it is in, should two outer loops nest.
    shapes.sort(key=lambda entry: entry[0])
    grouped: dict[object, list] = {}
    for point in points:
        for _, index, (outer, holes) in shapes:
            if contains(outer, point) and not any(contains(hole, point) for hole in holes):
                grouped.setdefault(index, []).append(point)
                break
    # A region whose curves cannot be traced is picked at the centre SolidCraft gives for
    # it, unless that centre lies in a region traced, as it does for a hollow or bent one.
    centres = [(float(middle[0]), float(middle[1])) for middle in undrawn]
    clear = [[centre] for centre in centres if not any(contains(outer, centre) and not any(contains(hole, centre) for hole in holes) for _, _, (outer, holes) in shapes)]
    if len(clear) < len(centres):
        logger.debug("%d region(s) of %s can be neither drawn nor picked at their centre; left out", len(centres) - len(clear), inspected.get("name"))
    return list(grouped.values()) + clear
