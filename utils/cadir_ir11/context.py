"""Indexes over an IR 11 dump that the converters share."""

from __future__ import annotations

from functools import cached_property


def section(parent: dict, key: str) -> dict:
    """A dump section that is a mapping, or an empty one when it is missing or null."""
    value = parent.get(key) if isinstance(parent, dict) else None
    return value if isinstance(value, dict) else {}


class Context:
    """
    One IR 11 dump with its records indexed by id.

    Converters receive it alongside the record they rewrite, to follow the
    references an IR 11 record holds (parameters, sketches, entities).
    """

    def __init__(self, cadir: dict):
        self.cadir = cadir
        self.design: dict = section(cadir, "design")
        self.model: dict = section(cadir, "model")
        self.native: dict = section(section(cadir, "native"), "f3d")

    @staticmethod
    def index(records) -> dict:
        return {item["id"]: item for item in records or [] if isinstance(item, dict) and "id" in item}

    @cached_property
    def features(self) -> dict:
        return self.index(self.design.get("features"))

    @cached_property
    def sketches(self) -> dict:
        return self.index(self.design.get("sketches"))

    @cached_property
    def sketch_entities(self) -> dict:
        return self.index(self.design.get("sketch_entities"))

    @cached_property
    def parameters(self) -> dict:
        return self.index(self.design.get("parameters"))

    def parameter_value(self, parameter_id: str):
        """The evaluated value of a parameter, in IR 11's units, or None."""
        record = self.parameters.get(parameter_id)
        value = record.get("value") if isinstance(record, dict) else None
        return value.get("value") if isinstance(value, dict) and value.get("kind") == "number" else None

    @cached_property
    def adapted_sketch_ids(self) -> set:
        """The ids of the sketches the adapted dump lists: the planar ones, as 0.5.5 had them."""
        from .sketches import records

        return {item["id"] for item in records(self.cadir).get("sketches", [])}

