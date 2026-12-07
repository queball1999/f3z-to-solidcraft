# rust-port: the converter in Rust

`f3z2sc.exe` is a Rust port of the converter. It does what `main.py` does: it rebuilds a Fusion `.f3z` or `.f3d` design in SolidCraft feature by feature, checks the result against Fusion's own solid, and saves the design, its script and a report. FreeCAD `.FCStd` files go through SolidCraft's own import, as in the Python converter. `--gui` opens the same window as `main.py --gui`, built with egui.

Everything runs in one program:

* [Mitcad](https://github.com/mitcad/Mitcad)'s decoder crates (MIT) read the timeline, sketches, parameters and feature inputs.
* [cadmpeg](https://github.com/cadmpeg/cadmpeg)'s crates (Apache-2.0) write each document's original solid as STEP, in-process, to check the rebuild against.
* SolidCraft is driven through `solidcraft-cli mcp`, as in the Python converter.

Neither ezf3d, cadmpeg.exe nor Python is needed.

## Build

Needs Rust with the `stable-x86_64-pc-windows-gnu` toolchain, MinGW `gcc` at `C:\msys64\mingw64\bin`, and `git`.

```
.\rust-port\tools\setup.ps1
```

This gets cadmpeg 0.5.5's source with the converter's two changes (Fusion manifest revisions 16 to 18, and the board model of an electronics design as its design), writes `rust-port\.cargo\config.toml` to build against it, and builds into `%LOCALAPPDATA%\f3z-to-solidcraft\rust-target`. The first build takes about 8 minutes. The source is the same folder the Python setup's cadmpeg step uses.

Without `.cargo\config.toml`, Cargo takes cadmpeg 0.5.5 from GitHub unpatched; files with manifest revisions 16 to 18 then cannot be checked.

## Run

The options are `main.py`'s:

```
f3z2sc design.f3z                         convert, then ask whether to save or open
f3z2sc design.f3z --save                  save next to design.f3z without asking
f3z2sc design.f3z --save out\part.sc --force
f3z2sc design.f3z --open                  open a temporary copy in the SolidCraft UI
f3z2sc design.f3z --save --exact-on-mismatch
f3z2sc C:\Archive --recursive --save --output-dir D:\Converted --force
f3z2sc --gui                              the window
```

The configuration is `config.yaml` (beside the program, else in the project folder) or `--config`. `cadmpeg` in it is ignored.

The log is `%LOCALAPPDATA%\f3z-to-solidcraft\logs\f3z2sc.log`.

## What is read from the file

| Input | Python converter | Rust port |
|---|---|---|
| What a sketch dimension measures | Guessed: a curve or pair of the right size | Read: the dimension's own points and curves |
| Which regions an extrude, revolve or sweep takes | Inferred from the finished solid | Read: the profile loops the feature stores |
| Which edges a fillet or chamfer rounds | Inferred from the finished solid | Read: each edge, by its midpoint |
| A revolve's axis and angle | Inferred from the finished solid | Read |
| A hole's positions, diameter, depth and type | Partly inferred | Read |
| A shell's removed faces | Inferred from the finished solid | Read |
| A cylinder or sphere primitive's placement | Inferred from the finished solid | Read |
| A move's transform, a combine's bodies | Not rebuilt | Read |
| Construction planes | Taken from the next sketch | Read (offset planes) |

## Rebuilt

Parameters; sketches (lines, arcs, circles, ellipses, splines; elliptical arcs and rational splines are drawn through points on them); constraints (coincident, horizontal, vertical, perpendicular, parallel, collinear, tangent, equal, concentric, midpoint); dimensions (linear, offset, diameter, radius, angle); extrudes (one side, two sides, symmetric, through all, from body faces); revolves; sweeps along sketch curves or edges; holes (simple, counterbore, countersink); fillets (constant radius); chamfers (equal distance, two distances, distance and angle); shells; cylinders and spheres; construction planes; moves; combines.

Not rebuilt yet: patterns, mirrors, lofts, drafts, thin extrudes, variable fillets, offset constraints, sketch texts, delete face, and the placed components of an electronics board (use "Insert the original solid" for those).

## How regions are matched

The loops a Fusion extrude stores can name curves that are no longer in the sketch: an edge redrawn as three lines keeps its old curve in the stored profile. The stored loops are joined end to end into polygons (a missing curve becomes a straight chord), each region SolidCraft lists gets a point inside it, and the regions inside the stored loops are taken, named by their curves.

## Fillets and chamfers

Each edge is picked at the midpoint the file stores. When SolidCraft refuses the whole set, it is tried without tangent chaining, then together with the next step when that is the same kind and size (SolidCraft often builds a corner only when every edge meeting there is cut at once), then edge by edge, keeping the edges SolidCraft accepts. The report says how many of the file's edges were taken.

## Known problems

* Mitcad's decoder does not finish on `HexCup v5.f3d`.
