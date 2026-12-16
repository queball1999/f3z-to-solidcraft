# f3z-to-solidcraft

Convert Autodesk Fusion `.f3z` and `.f3d` designs, and FreeCAD `.FCStd` files, into [SolidCraft](https://github.com/tangency-labs/solidcraft) designs, keeping the feature history.

The converter replays the Fusion timeline as SolidCraft features. You get the same sketches, extrudes, holes and fillets, in the same order and with the same names. Each part is then measured against its original solid, and a report tells you what matched and what did not.

## Disclaimer

This is a personal project. It has no affiliation with Autodesk, Inc. or Fusion 360, and Autodesk does not endorse it. It is also not affiliated with [SolidCraft](https://github.com/bherbruck/solidcraft), and the SolidCraft developers do not currently endorse it.

## Status

This is an early tool. There are likely to be small errors in any file you currently attempt to convert.

No design matches its original fully yet.

Known issues:

* SolidCraft refuses to fillet or chamfer some edges that Fusion accepts, so those edges stay sharp.
* SolidCraft 0.11.1 refuses to join some curved bodies that only touch, so that material is left as a body of its own. The fix is in SolidCraft's main branch (#1164) and is not in a release yet.
* The check against the original can report a mismatch that is not in the rebuild, because cadmpeg alters some round surfaces of the original solid.

Each of these is described under Known limits below.

What is rebuilt today:

* Parameters
* Sketches (lines, arcs and circles, on their real planes)
* Sketch constraints: coincident, horizontal, vertical, parallel, perpendicular, tangent, equal, concentric, collinear, midpoint and symmetric
* Sketch dimensions (lengths, radii, diameters and distances between points and lines), driven by the same parameters as in Fusion
* Extrudes (new body, join and cut)
* Sweeps of a sketch region along sketch curves
* Fillets
* Chamfers of equal distance, including round edges
* Holes
* Work planes (as offset planes)
* Linked components, moved and turned to where the design places them

What is not rebuilt yet:

* Any other feature type (revolve, loft, shell, patterns and so on).
* Sketch offset constraints. SolidCraft's offset command draws new curves and has no way to tie existing ones together.
* Chamfers of two distances or of a distance and an angle.
* A linked component that is mirrored or scaled. It is left at the origin.

Known limits:

* The file gives a dimension's value but not what it measures. The converter puts each dimension on something of that size and leaves it out when it finds nothing. It tries, in this order: a curve of that size, the origin and a line that far from it, two parallel lines that far apart, and two points that far apart. The dimension therefore holds the right value, but may measure something other than it did in Fusion.
* A dimension added to a sketch after later features were made is listed in the file with one of those features, not with its sketch. The converter tries that feature's own sketch first, then the other sketches, newest first.
* A constraint or dimension is kept only if the sketch stays exactly where it was drawn. One that SolidCraft refuses, or that moves a curve, is taken back and counted in the report.
* The file does not say which region a sweep carries, and names its path only by the number of curves. Both are worked out from the finished solid and the drawn sketches.
* The placement of a linked component has only been tested on a component placed at the origin. A moved or turned placement is checked against what SolidCraft reports, but the units cadmpeg gives it in are assumed to be millimetres.
* SolidCraft refuses to fillet or chamfer some edge combinations that Fusion accepts. The converter treats the edges SolidCraft allows and reports the rest. This is still so in SolidCraft 0.11.1. In 0.8 each refusal also took about three seconds instead of a fraction of one. To keep that short, edges that run on into one another are tried as one, and an edge SolidCraft refuses on its own is not tried again.
* Before SolidCraft 0.10, the "hole at sketch points" mode removes the wrong material. The converter makes one hole feature at the sketch's points, as Fusion does, and checks the material it removes. When that is wrong, it makes one hole feature per position instead.
* SolidCraft 0.8 to 0.11.1 refuse to join curved bodies that only touch, where 0.6 moved the new material a little to make them overlap. When a join by an extrude or a sweep is refused, the converter makes the material as a body of its own and says so in the report. The part then has the right volume and size, in more than one body.
* When two extrudes use the same sketch, the file may not say which regions each one takes. The converter gives a region to the later extrude when its material in the finished solid stops short of the earlier extrude's length.
* A fillet or chamfer whose edges are on material an earlier failed step should have made is reported as failed. It does not guess other edges instead.
* The check can report a mismatch that is not in the rebuild. cadmpeg alters some round surfaces to write the original solid as STEP, and the report has a note when it does. In one test design, a corner mount, four rounded edges around its holes come out bulging the wrong way, as rings of material, which adds about 500 mm3 to the original's volume of about 45000 mm3. Away from those rings the rebuilt mount is within about 25 mm3 of the original, at the corners where SolidCraft does not round two short edges. cadmpeg 0.6.1 writes the same rings.
* Setup installs cadmpeg 0.7.8. It reads designs saved by recent Fusion releases (manifest format 3-2-0-0), which 0.5.5 refuses, and the board model of an electronics design. Releases from 0.7 on lay out their dump as IR 11, which `utils/cadir_ir11` rewrites into 0.5.5's layout before the rebuild reads it. A 0.5.5 built by an earlier setup still works: the converter tells the two layouts apart. 0.7.8 decodes more feature definitions than 0.5.5 did (some extrudes, revolves, sweeps, fillets and chamfers 0.5.5 left undecoded). It gives no extrude profile as a loop index where the regions it stores are bounded by parts of curves; those extrudes take their regions from the finished solid instead.
* ezf3d reads only part of the timeline of a 3-2-0-0 design. When its timeline is shorter than cadmpeg's, features use plain values instead of parameter expressions, and the report says so.

## How it works

The Fusion file does not store everything needed to replay a feature. The converter uses three sources:

1. [cadmpeg](https://github.com/cadmpeg/cadmpeg) decodes the timeline, the sketches and some full feature definitions.
2. [ezf3d](https://github.com/AlexSabaka/ezf3d) reads the parameters and which parameter drives which feature.
3. The finished solid fills the gaps. When the file does not say which sketch region an extrude used, how deep a cut went, or which edges a fillet rounded, the converter works it out from the original solid.

Commands are sent to SolidCraft one at a time through `solidcraft-cli`. A command that fails is reported and the rest of the timeline carries on. The commands that worked are saved as a script.

A FreeCAD `.FCStd` file takes a shorter route. SolidCraft 0.42 and newer read FreeCAD files themselves and rebuild their sketches and features (Pad, Pocket, Revolution, Groove, Fillet, Chamfer and primitives). The converter opens the file twice in a private SolidCraft session: once for its solids alone, to have something to check against, and once with its history. When SolidCraft cannot rebuild the history so it makes what the file holds, it brings in the solids only and says why; the report shows this. The file is copied to a local temporary folder first, because SolidCraft's session does not open files on a network drive.

Each Fusion timeline step ends up with one of four results:

| Result | Meaning |
|---|---|
| `exact` | Rebuilt from what the file records |
| `inferred` | Rebuilt, with some details worked out from the finished solid |
| `FAILED` | Could not be rebuilt |
| `skipped` | Feature type not supported yet |

## Requirements

* Windows
* [SolidCraft](https://github.com/tangency-labs/solidcraft/releases) portable build, which provides `solidcraft-cli.exe` and `solidcraft.exe`. 0.42.0 is the newest the converter is written for. Builds older than 0.5 name them `solvecraft-cli.exe` and `solvecraft.exe`, and those work too. FreeCAD files need 0.42 or newer.
* [uv](https://docs.astral.sh/uv/), which creates the Python 3.13 environment
* GNU Make
* Rust with the `stable-x86_64-pc-windows-gnu` toolchain and a MinGW `gcc`, used to build cadmpeg
* A copy of ezf3d in `vendor/ezf3d`

## Setup

1. Put ezf3d in the `vendor` folder:

   ```
   git clone https://github.com/AlexSabaka/ezf3d vendor/ezf3d
   ```

2. Edit `config.yaml` and set `solidcraft_dir` to the folder that holds `solidcraft-cli.exe`.

3. Install everything else:

   ```
   make setup
   ```

   This creates the Python environment, builds cadmpeg (about 15 minutes the first time) and checks that every tool is found.

   Without make, run `.\tools\setup.ps1` in PowerShell or `tools/setup.sh` in Git Bash instead; both do the same three steps.

The Python environment and cadmpeg are installed under `%LOCALAPPDATA%\f3z-to-solidcraft`, not in the project folder. This keeps the project usable from a network drive.

## Usage

Convert one file. The converter asks at the end whether to save or open the result:

```
make run FILE="C:\path\to\design.f3z"
```

Convert and save without being asked:

```
make save FILE="C:\path\to\design.f3z"
```

Convert and open the result in the SolidCraft UI:

```
make open FILE="C:\path\to\design.f3z"
```

Convert every `.f3z` and `.f3d` file in a folder:

```
make save FOLDER="C:\path\to\archive"
make save FOLDER="C:\path\to\archive" RECURSIVE=1
```

For a folder, the converter asks once at the start what to do with the results. A file that fails is reported and the rest carry on. A summary is printed at the end.

Pass extra options with `ARGS`:

```
make save FILE="C:\path\to\design.f3z" ARGS="--output-dir D:\Converted --force"
```

One file takes about two minutes in the test case.

### Window

Open a window instead of converting at the terminal:

```
make gui
```

Drop `.f3z` or `.f3d` files, or folders of them, on the window. The export options then appear: where to save, and whether to open each design in SolidCraft. The Advanced section holds the rest: subfolders, overwriting, inserting the original solid on a mismatch, and the SolidCraft and cadmpeg paths. Press Convert. The window always saves; a design that already exists is left alone unless Overwrite is ticked.

The fields start from `config.yaml` and from any options given with `--gui`. What you change in the window lasts until it is closed.

### Without make

`main.py` is the only entry point. Run it with the project's Python environment:

```
"%LOCALAPPDATA%\f3z-to-solidcraft\venv\Scripts\python.exe" main.py design.f3z --save
```

Run `main.py --help` for the full list of options.

### Options

| Option | What it does |
|---|---|
| `--save [PATH]` | Save without asking. `PATH` is the `.sc` file and is for a single file only. Give it a `.json` name to save plain JSON instead (SolidCraft 0.6 and newer), or a `.solidcraft` name for a SolidCraft build older than 0.25. |
| `--open` | Open the result in the SolidCraft UI |
| `--force` | Overwrite an existing design |
| `--recursive` | With a folder, include its subfolders |
| `--gui` | Open the window. `SOURCE` is optional and the other options set what the window starts with. |
| `--exact-on-mismatch` | If a part's rebuilt history does not match the original solid, insert the original solid instead. That part then has no feature history. |
| `--config FILE` | Use another configuration file |
| `--solidcraft-dir DIR` | Override `solidcraft_dir` from the configuration |
| `--cadmpeg FILE` | Override `cadmpeg` from the configuration |
| `--output-dir DIR` | Override `output_dir` from the configuration |
| `--fillet-split-edges N` | Override `fillet_split_edges` from the configuration. A fillet or chamfer of more than `N` edges is made in groups of at most `N`, without first trying all its edges as one feature. 0 turns it off. |

## Configuration

`config.yaml` sits beside `main.py`:

```yaml
# Folder holding solidcraft-cli.exe and solidcraft.exe.
solidcraft_dir: 'C:\Tools\solidcraft-0.42.0-windows-x64-portable'

# Path of cadmpeg.exe. "make cadmpeg" installs it here.
cadmpeg: '%LOCALAPPDATA%\f3z-to-solidcraft\cadmpeg-0.7.8\bin\cadmpeg.exe'

# Where saved designs go. Empty means next to the source file.
output_dir: ''

# Make a fillet or chamfer of more edges than this in groups of at most
# this many. 0 = off.
fillet_split_edges: 0
```

`fillet_split_edges` is for SolidCraft builds that are slow to refuse a large fillet. SolidCraft 0.55 took about 20 minutes to refuse one fillet of 152 edges, and the converter tries such a set twice before splitting it. With the setting at 24, the same part took about 6 minutes and rounded the same edges, in 19 fillet features instead of a few. Each run of edges is tried on its own first; the runs SolidCraft takes are made in groups, and a group it refuses is halved and tried again.

Environment variables such as `%LOCALAPPDATA%` are expanded. A command line option always wins over the same setting in the file.

## Output

Saving writes three files side by side:

| File | Contents |
|---|---|
| `NAME.sc` | The SolidCraft design |
| `NAME.script.json` | The commands that build the design. You can replay it with `solidcraft-cli run`. For a FreeCAD file it is the design's history as `solidcraft-cli script` writes it. |
| `NAME.report.txt` | What became of every timeline step, and the check against the original |

The report ends with one of these lines:

```
RESULT: every part matches its original
RESULT: NOT every part matches its original
```

A part matches when its volume and bounding box equal those of the original solid. A FreeCAD file's report ends with `RESULT: the design matches the file's solids` or `RESULT: the design does NOT match the file's solids`.

SolidCraft 0.25 and newer name new designs `.sc`, and still open and save `.solidcraft` designs under their own name. The converter saves `.sc` unless `--save` names another extension. SolidCraft 0.6 and newer save the design as a zip container. SolidCraft 0.5 and older cannot open it, as a container or as JSON. Older builds still work with the converter: they write plain JSON under the same `.solidcraft` name. A design can be opened by the build that saved it and by newer ones, not by older ones: SolidCraft 0.7, 0.8, 0.9, 0.10 and 0.11 each changed the format, so one saved through 0.11.1 (format `solidcraft/20`) opens only in 0.11 and newer. Designs saved as `.solvecraft` or `.solidcraft` by earlier versions of the converter still open in every build.

## Logs

Each run is logged to:

```
%LOCALAPPDATA%\f3z-to-solidcraft\logs\f3z2solvecraft.log
```

Show the last lines with `make log`. Remove the log files with `make clean-logs`.

## Make targets

| Target | What it does |
|---|---|
| `make help` | List the targets |
| `make run`, `make save`, `make open` | Convert a `FILE` or a `FOLDER` |
| `make gui` | Open the window |
| `make setup` | Run the setup script (`tools\setup.ps1` on Windows, `tools/setup.sh` elsewhere): the Python environment, cadmpeg, then the check |
| `make create-venv` | Create the Python environment and install dependencies |
| `make recreate-venv` | Delete the Python environment and build it again |
| `make cadmpeg` | Build and install cadmpeg if it is missing |
| `make check` | Check that Python, ezf3d, cadmpeg and SolidCraft are usable |
| `make lint` | Run flake8 on the project code |
| `make log` | Show the end of the log file |
| `make clean` | Remove `__pycache__` folders and leftover temporary run folders |
| `make clean-logs` | Remove the log files |

## Project layout

```
main.py              Entry point
config.yaml          Settings
Makefile             Setup and run targets
requirements.txt     Python dependencies
utils/
  converter.py           Reads the file, rebuilds it, reports, saves or opens
  timeline_builder.py    Turns each Fusion timeline step into SolidCraft commands
  sketch_constraints.py  Adds a sketch's constraints and dimensions to the drawn sketch
  freecad_import.py      Opens a FreeCAD file through SolidCraft's own reader and checks it
  fusion_design.py       Reads a Fusion document through cadmpeg and ezf3d
  cadir_ir11/            Rewrites cadmpeg 0.7's IR 11 dump into the 0.5.5 layout the rebuild reads
  solvecraft_session.py  Configuration and the session with solidcraft-cli
  solid_oracle.py        Questions asked of the finished solid
  conversion_common.py   Shared settings, measurements, results and progress display
  conversion_errors.py   The error raised when a conversion cannot go on
  logging_utils.py       Rotating log file handler
ui/
  window.py              The window opened by --gui
  conversion_worker.py   Runs conversions off the window's thread
  theme.py               Dark and light style sheets
  widgets/               Drop zone, collapsible section, path field
vendor/ezf3d/        The ezf3d library
```

## Credits

* [ezf3d](https://github.com/AlexSabaka/ezf3d), MIT license
* [cadmpeg](https://github.com/cadmpeg/cadmpeg), Apache 2.0 license
* [SolidCraft](https://github.com/bherbruck/solidcraft), MIT or Apache 2.0 license
