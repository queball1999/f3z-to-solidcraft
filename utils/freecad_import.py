from __future__ import annotations

import logging
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .conversion_common import EXACT, INFERRED, Solid, measured
from .conversion_errors import ConversionError
from .solvecraft_session import Config, Session

logger = logging.getLogger(__name__)

#: The kinds of file read through SolidCraft's own FreeCAD import (lower case).
FREECAD_SUFFIXES = {".fcstd"}
#: Seconds `solidcraft-cli script` is given to write a design's history as a script.
SCRIPT_TIMEOUT = 300


@dataclass
class FreecadImport:
    """
    What became of one FreeCAD file opened in SolidCraft.
    """

    source: Path
    # "features" when SolidCraft rebuilt the sketches and features, "solids" when only the solids came in.
    history: str = "solids"
    features: int = 0
    errors: int = 0
    bodies: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # What SolidCraft measures of the rebuild, and of the file's own solids.
    result: Solid | None = None
    reference: Solid | None = None
    # The design as SolidCraft saved it, in the work folder.
    saved: Path | None = None


def is_freecad(path: Path) -> bool:
    """
    Tell whether a file is read through SolidCraft's FreeCAD import.

    Args:
    - path: The file.

    Returns:
    - True for a ``.FCStd`` file, in any case.
    """
    return path.suffix.lower() in FREECAD_SUFFIXES


def copy_to_work(source: Path, work: Path) -> Path:
    """
    Copy the FreeCAD file into the work folder.

    SolidCraft's session only opens files on a local drive inside the folders it
    is told of, and the source may be on a network share.

    Args:
    - source: The ``.FCStd`` file.
    - work: The temporary folder of this conversion.

    Returns:
    - The path of the copy.

    Raises:
    - ConversionError: If the file cannot be copied.
    """
    local = work / source.name
    try:
        shutil.copyfile(source, local)
    except OSError as error:
        logger.error("Could not copy %s to %s: %s", source, local, error)
        raise ConversionError(f"could not copy {source.name} to the work folder: {error}") from error
    return local


def open_file(session: Session, path: Path, history: str) -> dict:
    """
    Open the FreeCAD file as the session's design.

    Args:
    - session: The SolidCraft session.
    - path: The ``.FCStd`` file, inside the session's folders.
    - history: ``features`` to rebuild its sketches and features, ``solids`` for its solids only.

    Returns:
    - What ``doc.open`` replied: ``features``, ``errors``, ``bodies``, ``warnings`` and ``history``.

    Raises:
    - ConversionError: If SolidCraft cannot open the file.
    """
    ok, opened = session.execute("doc.open", {"path": str(path), "history": history}, record=False)
    if not ok:
        logger.error("SolidCraft could not open %s (history %s): %s", path, history, opened)
        raise ConversionError(f"SolidCraft could not open {path.name}: {opened}")
    return opened if isinstance(opened, dict) else {}


def save_copy(session: Session, design: Path) -> None:
    """
    Save the session's design.

    Args:
    - session: The SolidCraft session.
    - design: Where it is saved, inside the session's folders.

    Raises:
    - ConversionError: If SolidCraft cannot save it.
    """
    ok, error = session.execute("file.save_as", {"path": str(design)}, record=False)
    if not ok or not design.is_file():
        logger.error("SolidCraft could not save %s: %s", design, error)
        raise ConversionError(f"SolidCraft could not save {design.name}: {error}")


def import_freecad(config: Config, source: Path, work: Path, design_name: str, shown) -> FreecadImport:
    """
    Open a FreeCAD file in SolidCraft with its feature history and save it as a design.

    The file's solids are measured first, opened on their own, so the rebuilt
    history can be checked against them as a Fusion part is checked against its
    original solid.

    Args:
    - config: Where SolidCraft is.
    - source: The ``.FCStd`` file.
    - work: The temporary folder of this conversion.
    - design_name: The file name the design is saved under, such as ``part.sc``.
    - shown: The progress display.

    Returns:
    - What became of the file; its ``saved`` design is in the work folder.

    Raises:
    - ConversionError: If SolidCraft cannot open or save the file.
    """
    logger.info("Importing %s through SolidCraft's FreeCAD reader", source)
    shown.expect(3)
    local = copy_to_work(source, work)
    outcome = FreecadImport(source)
    session = Session(config.cli, [work])
    try:
        shown.start(f"{source.name}: reading its solids")
        open_file(session, local, "solids")
        outcome.reference = measured(session.bodies())
        shown.finish(f"{source.name}: solids {outcome.reference.size if outcome.reference else 'not measured'}")

        shown.start(f"{source.name}: rebuilding its sketches and features")
        opened = open_file(session, local, "features")
        outcome.history = opened.get("history") or "solids"
        outcome.features = int(opened.get("features") or 0)
        outcome.errors = int(opened.get("errors") or 0)
        outcome.bodies = list(opened.get("bodies") or [])
        outcome.warnings = [str(warning) for warning in opened.get("warnings") or []]
        outcome.result = measured(session.bodies())
        status = EXACT if outcome.history == "features" and not outcome.errors else INFERRED
        shown.finish(f"{source.name}: {outcome.features} features, history {outcome.history}", status)

        shown.start(f"{source.name}: saving")
        outcome.saved = work / design_name
        save_copy(session, outcome.saved)
        shown.finish(f"{source.name}: saved")
    finally:
        session.close()
    for warning in outcome.warnings:
        logger.warning("%s: %s", source.name, warning)
    logger.info("%s: history %s, %d features, %d failed, bodies %s", source.name, outcome.history, outcome.features, outcome.errors, outcome.bodies)
    return outcome


def check_import(outcome: FreecadImport) -> str:
    """
    Compare the rebuilt history with the file's own solids.

    Args:
    - outcome: The import.

    Returns:
    - Why the design is not the file's solids, or an empty string when it is.
    """
    if outcome.result is None:
        return "no body was made"
    if outcome.errors:
        return f"{outcome.errors} of {outcome.features} features failed to rebuild"
    if outcome.reference is None:
        return "the file's solids could not be measured to check against"
    return outcome.result.differs_from(outcome.reference)


def import_report(outcome: FreecadImport) -> str:
    """
    Describe what became of a FreeCAD file.

    Args:
    - outcome: The import.

    Returns:
    - The report as text, ending with whether the design matches the file's solids.
    """
    if outcome.history == "features":
        how = f"{outcome.features} features rebuilt from its history, {outcome.errors} failed"
    else:
        how = "solids only (SolidCraft could not rebuild its history to match the file; see the warnings)"
    lines = [f"{outcome.source.name}: FreeCAD file, {how}", f"    bodies: {', '.join(outcome.bodies) or 'none'}"]
    if outcome.result is not None:
        lines.append(f"    result: size {outcome.result.size} mm, {outcome.result.volume_text}, {outcome.result.faces} faces")
    if outcome.reference is not None:
        lines.append(f"    original: size {outcome.reference.size} mm, {outcome.reference.volume_text}, {outcome.reference.faces} faces")
    problem = check_import(outcome)
    lines.append(f"    check: {'MISMATCH: ' + problem if problem else 'same volume and bounds as the file solids'}")
    lines += [f"    warning: {warning}" for warning in outcome.warnings]
    lines += ["", "RESULT: " + ("the design matches the file's solids" if not problem else "the design does NOT match the file's solids")]
    return "\n".join(lines)


def write_history_script(config: Config, design: Path, script: Path) -> bool:
    """
    Write a saved design's history as a SolidCraft command script.

    Args:
    - config: Where SolidCraft is.
    - design: The saved design, on a local drive.
    - script: Where the script is written.

    Returns:
    - Whether the script was written; a failure is logged and does not stop the conversion.
    """
    try:
        subprocess.run(
            [str(config.cli), "script", str(design), "--out", str(script)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=SCRIPT_TIMEOUT,
        )
    except subprocess.CalledProcessError as error:
        logger.error("SolidCraft could not write the history of %s as a script (code %s): %s", design, error.returncode, error.stderr)
        return False
    except (OSError, subprocess.TimeoutExpired) as error:
        logger.error("SolidCraft could not be run to write the history of %s: %r", design, error)
        return False
    return script.is_file()


def save_import(config: Config, outcome: FreecadImport, text: str, design: Path) -> None:
    """
    Save the design, its history as a script and the report, side by side.

    Args:
    - config: Where SolidCraft is.
    - outcome: The import; its ``saved`` design is copied to ``design``.
    - text: The report.
    - design: Where the design is saved.

    Raises:
    - ConversionError: If a file cannot be written.
    """
    if outcome.saved is None:
        raise ConversionError(f"{outcome.source.name} was not saved by SolidCraft")
    script, notes = design.with_suffix(".script.json"), design.with_suffix(".report.txt")
    local_script = outcome.saved.with_suffix(".script.json")
    try:
        design.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text(text + "\n", encoding="utf-8")
        shutil.copyfile(outcome.saved, design)
        if write_history_script(config, outcome.saved, local_script):
            shutil.copyfile(local_script, script)
    except OSError as error:
        logger.error("Could not write the result of %s to %s: %s", outcome.source, design.parent, error)
        raise ConversionError(f"could not write {design}: {error}") from error
    logger.info("Saved %s", design)
