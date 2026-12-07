<#
.SYNOPSIS
Builds the Rust port of the converter (f3z2sc.exe).

.DESCRIPTION
Gets cadmpeg 0.5.5's source with the converter's two changes (Fusion manifest
revisions 16 to 18, and the board model of an electronics design as its design),
points Cargo at it in .cargo\config.toml for this machine, and builds f3z2sc.exe.
Everything is built under %LOCALAPPDATA%\f3z-to-solidcraft, because the project
sits on a network share. The source is the one the Python setup's cadmpeg step
uses, so either setup can make it.

.PARAMETER Step
The step to run: source, config, build, or all three (the default).

.EXAMPLE
.\rust-port\tools\setup.ps1

.EXAMPLE
.\rust-port\tools\setup.ps1 -Step build
#>
[CmdletBinding()]
param(
    [ValidateSet('all', 'source', 'config', 'build')][string]$Step = 'all'
)

$ErrorActionPreference = 'Stop'

$CrateDir = Split-Path -Parent $PSScriptRoot
$AppDir = Join-Path $env:LOCALAPPDATA 'f3z-to-solidcraft'
$CadmpegSource = Join-Path $AppDir 'src\cadmpeg-0.5.5'
$CadmpegRepo = 'https://github.com/cadmpeg/cadmpeg'
$CadmpegTag = 'v0.5.5'
$CadmpegManifest = 'crates\cadmpeg-codec-f3d\src\manifest.rs'
$CadmpegRevisionsOld = '11 | 12 | 13 | 14 | 15 | 19 | 20 =>'
$CadmpegRevisionsNew = '11 | 12 | 13 | 14 | 15 | 16 | 17 | 18 | 19 | 20 =>'
$CadmpegDesignOld = 'header.asset_type == DESIGN_ASSET_TYPE && header.fusion_subtype.is_none()'
$CadmpegDesignNew = 'header.asset_type == DESIGN_ASSET_TYPE && header.fusion_subtype.as_deref().map_or(true, |subtype| subtype == "PCBAssetSubType")'
# The cadmpeg crates the port links; each is taken from the patched source.
$CadmpegCrates = @('cadmpeg-asm', 'cadmpeg-core', 'cadmpeg-container', 'cadmpeg-ir', 'cadmpeg-protein', 'cadmpeg-codec-f3d', 'cadmpeg-codec-step')
$TargetDir = Join-Path $AppDir 'rust-target'
# No MSVC linker is installed; the GNU toolchain links with MinGW gcc.
$RustToolchain = 'stable-x86_64-pc-windows-gnu'
$MingwBin = 'C:\msys64\mingw64\bin'
$LogFile = Join-Path $AppDir 'logs\setup-rust.log'

function Write-Log {
    <#
    .SYNOPSIS
    Writes one line, with its time and level, to the log file and to the console.

    .PARAMETER Message
    The text of the line.

    .PARAMETER Level
    INFO, DEBUG or ERROR.
    #>
    param(
        [Parameter(Mandatory)][string]$Message,
        [ValidateSet('INFO', 'DEBUG', 'ERROR')][string]$Level = 'INFO'
    )
    $line = '{0} [{1}] {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Level, $Message
    Add-Content -Path $LogFile -Value $line -Encoding utf8
    if ($Level -eq 'ERROR') { Write-Host $line -ForegroundColor Red } else { Write-Host $line }
}

function Initialize-Log {
    <#
    .SYNOPSIS
    Creates the log folder.
    #>
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $LogFile) | Out-Null
}

function Invoke-Tool {
    <#
    .SYNOPSIS
    Runs a program and stops the setup if it fails.

    .PARAMETER FilePath
    The program.

    .PARAMETER Arguments
    Its arguments.
    #>
    param([Parameter(Mandatory)][string]$FilePath, [string[]]$Arguments = @())
    Write-Log -Level DEBUG -Message "Running $FilePath $($Arguments -join ' ')"
    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$FilePath exited with code $LASTEXITCODE"
    }
}

function Install-Source {
    <#
    .SYNOPSIS
    Clones cadmpeg 0.5.5 if it is missing and applies the converter's two changes if they are not there yet.
    #>
    if (-not (Test-Path (Join-Path $CadmpegSource 'Cargo.toml'))) {
        Write-Log "Fetching the cadmpeg $CadmpegTag source"
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $CadmpegSource) | Out-Null
        Invoke-Tool -FilePath 'git' -Arguments @('clone', '--depth', '1', '--branch', $CadmpegTag, $CadmpegRepo, $CadmpegSource)
    }
    $manifest = Join-Path $CadmpegSource $CadmpegManifest
    $text = Get-Content -Raw -Path $manifest
    $changed = $text.Replace($CadmpegRevisionsOld, $CadmpegRevisionsNew).Replace($CadmpegDesignOld, $CadmpegDesignNew)
    if ($changed -ne $text) {
        Write-Log 'Adding manifest revisions 16 to 18 and board models to cadmpeg'
        Set-Content -Path $manifest -Value $changed -NoNewline -Encoding utf8
    }
    if (-not $changed.Contains($CadmpegRevisionsNew) -or -not $changed.Contains($CadmpegDesignNew)) {
        throw "cadmpeg's $CadmpegManifest does not have the lines the converter changes; the source is not $CadmpegTag"
    }
    Write-Log "cadmpeg source ready at $CadmpegSource"
}

function Write-CargoConfig {
    <#
    .SYNOPSIS
    Writes .cargo\config.toml, which takes the cadmpeg crates from the patched source on this machine.
    #>
    $root = $CadmpegSource.Replace('\', '/')
    $lines = @(
        '# Written by tools/setup.ps1 for this machine; not committed. Takes cadmpeg from the local clone that',
        "# carries the converter's patch (Fusion manifest revisions 16 to 18 and board models).",
        "[patch.""$CadmpegRepo""]"
    )
    foreach ($crate in $CadmpegCrates) {
        $lines += "$crate = { path = ""$root/crates/$crate"" }"
    }
    $config = Join-Path $CrateDir '.cargo\config.toml'
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $config) | Out-Null
    # Without a byte-order mark: Cargo reads TOML as plain UTF-8.
    [System.IO.File]::WriteAllLines($config, [string[]]$lines, (New-Object System.Text.UTF8Encoding($false)))
    Write-Log "Wrote $config"
}

function Invoke-Build {
    <#
    .SYNOPSIS
    Builds f3z2sc.exe in release mode into the local target folder.
    #>
    $env:CARGO_TARGET_DIR = $TargetDir
    if (Test-Path $MingwBin) { $env:PATH = "$MingwBin;$env:PATH" }
    Push-Location $CrateDir
    try {
        Write-Log 'Building f3z2sc (about 8 minutes the first time)'
        Invoke-Tool -FilePath 'cargo' -Arguments @("+$RustToolchain", 'build', '--release')
    }
    finally {
        Pop-Location
    }
    Write-Log "Built $(Join-Path $TargetDir 'release\f3z2sc.exe')"
}

function Invoke-Setup {
    <#
    .SYNOPSIS
    Runs the chosen steps, logging their start, their end and anything that stops them.
    #>
    Initialize-Log
    Write-Log "Setup of the Rust port started (step $Step)"
    try {
        if ($Step -in 'all', 'source') { Install-Source }
        if ($Step -in 'all', 'config') { Write-CargoConfig }
        if ($Step -in 'all', 'build') { Invoke-Build }
    }
    catch {
        Write-Log -Level ERROR -Message "Setup failed: $($_.Exception.Message)"
        Write-Log -Level ERROR -Message $_.ScriptStackTrace
        exit 1
    }
    Write-Log 'Setup finished'
}

Invoke-Setup
