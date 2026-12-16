"""Rewrite each IR 11 feature definition into the flat 0.5.5 definition."""

from __future__ import annotations

import logging

from .context import Context

logger = logging.getLogger(__name__)


def converters() -> dict:
    """Operation kind -> function(feature record, Context) -> 0.5.5 definition dict."""
    from . import feat_bodies, feat_edges, feat_profiles

    table: dict = {"sketch": sketch}
    for module in (feat_profiles, feat_edges, feat_bodies):
        table.update(module.CONVERTERS)
    return table


def sketch(feature: dict, ctx: Context) -> dict:
    """
    Rewrite a sketch feature: the sketch it draws.

    0.5.5 called a sketch planar when it listed it among its sketches, and
    spatial otherwise (one holding an ellipse or a curve off its plane); the
    adapted sketches leave out the same ones.

    Args:
    - feature: The IR 11 feature record; its operation's value is the sketch id.
    - ctx: The dump it comes from.

    Returns:
    - ``{"definition": "sketch", "space": "planar", "sketch": id}``, or
      ``{"definition": "spatial_sketch", "sketch": id}``.
    """
    sketch_id = feature["definition"]["operation"].get("value")
    if not isinstance(sketch_id, str):
        return {}
    if sketch_id in ctx.adapted_sketch_ids:
        return {"definition": "sketch", "space": "planar", "sketch": sketch_id}
    return {"definition": "spatial_sketch", "sketch": sketch_id}


def convert(feature: dict, ctx: Context) -> dict:
    """
    Rewrite one feature's definition.

    Args:
    - feature: The IR 11 feature record.
    - ctx: The dump it comes from.

    Returns:
    - The definition as cadmpeg 0.5.5 writes it; ``{}`` for an operation with no converter.
    """
    definition = feature.get("definition")
    operation = definition.get("operation") if isinstance(definition, dict) else None
    kind = operation.get("kind") if isinstance(operation, dict) else None
    function = converters().get(kind)
    if function is None:
        logger.info("No IR 11 converter for a %s feature (%s)", kind, feature.get("name"))
        return {}
    try:
        result = function(feature, ctx)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError) as error:
        logger.error("Could not rewrite the IR 11 definition of %s (%s): %r", feature.get("name"), kind, error)
        return {}
    return result if isinstance(result, dict) else {}
