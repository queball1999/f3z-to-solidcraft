"""
Read cadmpeg's IR 11 dump (cadmpeg 0.7 onward) as the 0.5.5 layout the converter reads.

cadmpeg 0.7 moved the design records from ``model`` to ``design``, the surfaces
to ``geometry``, dropped the ``arenas`` level under ``native.f3d``, and turned
each feature's flat definition into a nested operand IR. ``to_legacy`` rewrites
such a dump into the layout of cadmpeg 0.5.5, so the rest of the converter
reads both the same way.
"""

from __future__ import annotations


def is_ir11(cadir: dict) -> bool:
    """
    Tell whether a dump has cadmpeg 0.7's layout.

    Args:
    - cadir: cadmpeg's dump, parsed.

    Returns:
    - True when the design records sit under ``design``.
    """
    return isinstance(cadir.get("design"), dict)


def to_legacy(cadir: dict) -> dict:
    """
    Rewrite an IR 11 dump into cadmpeg 0.5.5's layout.

    Args:
    - cadir: cadmpeg 0.7's dump, parsed.

    Returns:
    - ``{"model": {...}, "native": {"f3d": {"arenas": {...}}}}`` as 0.5.5 lays it out.
    """
    from . import misc, sketches, timeline

    model: dict = {}
    arenas = misc.arenas(cadir)
    model["surfaces"] = misc.surfaces(cadir)
    model["occurrences"] = misc.occurrences(cadir)
    model["parameters"] = misc.parameters(cadir)
    model.update(sketches.records(cadir))
    model["features"] = timeline.features(cadir)
    return {"ir_version": cadir.get("ir_version"), "model": model, "native": {"f3d": {"arenas": arenas}}}
