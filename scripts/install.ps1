# UFO DAP installer: checks Python, installs the Python packages, optionally ffmpeg and a desktop shortcut.
# Run it by double-clicking "Install UFO DAP.bat" in the UFO DAP folder. Safe to run again at any time.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Say($msg, $color = "Gray") { Write-Host $msg -ForegroundColor $color }
function Ask($q) { (Read-Host "$q [Y/n]") -notmatch '^[nN]' }

Say ""
Say "=== UFO DAP setup ===" Cyan
Say "Folder: $root"
Say ""

# 1. Python 3.11 or newer
Say "[1/4] Python" Cyan
$py = $null
foreach ($c in @("py -3", "python")) {
    try {
        $v = & ([scriptblock]::Create("$c -c `"import sys; print('%d.%d' % sys.version_info[:2])`"")) 2>$null
        if ($LASTEXITCODE -eq 0 -and $v -match '^(\d+)\.(\d+)$' -and ([int]$Matches[1] -gt 3 -or [int]$Matches[2] -ge 11)) {
            $py = $c; break
        }
    } catch { }
}
if (-not $py) {
    Say "  Python 3.11 or newer was not found." Yellow
    Say "  Install it from https://www.python.org/downloads/ and tick 'Add python.exe to PATH'"
    Say "  on the first page of the installer. Then run this setup again."
    if (Ask "  Open the Python download page now?") { Start-Process "https://www.python.org/downloads/" }
    Read-Host "Press Enter to close"
    exit 1
}
$pyver = & ([scriptblock]::Create("$py --version"))
Say "  OK: $pyver ($py)" Green

# 2. Python packages
Say ""
Say "[2/4] Python packages (numpy, OpenCV, satellite names, sensor unit)" Cyan
& ([scriptblock]::Create("$py -m pip install --disable-pip-version-check -q -r `"$root\requirements.txt`""))
if ($LASTEXITCODE -ne 0) {
    Say "  Package install failed - check the internet connection and run this setup again." Red
    Read-Host "Press Enter to close"
    exit 1
}
& ([scriptblock]::Create("$py -c `"import numpy, cv2; print('  OK: numpy', numpy.__version__, '/ OpenCV', cv2.__version__)`""))

# 3. ffmpeg (records event videos)
Say ""
Say "[3/4] ffmpeg (records event videos)" Cyan
$ff = Get-Command ffmpeg -ErrorAction SilentlyContinue
if ($ff) {
    Say "  OK: $($ff.Source)" Green
} elseif (Test-Path "C:\Program Files (x86)\OTDAU\_internal\ffmpeg.exe") {
    Say "  OK: using the copy inside the OTDAU install" Green
} else {
    Say "  Not found. Without it UFO DAP runs, but events are saved without video." Yellow
    if ((Get-Command winget -ErrorAction SilentlyContinue) -and (Ask "  Install ffmpeg now with winget (Gyan.FFmpeg)?")) {
        winget install --id Gyan.FFmpeg -e --accept-source-agreements
        Say "  Done. It is found after the next restart of UFO DAP (a new window picks up the PATH)." Green
    } else {
        Say "  Later: 'winget install Gyan.FFmpeg' or put ffmpeg.exe on PATH."
    }
}

# 4. Desktop shortcut
Say ""
Say "[4/4] Desktop shortcut" Cyan
$lnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "UFO DAP.lnk"
if (Test-Path $lnk) {
    Say "  Already there." Green
} elseif (Ask "  Put a 'UFO DAP' shortcut on the desktop?") {
    $s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
    $s.TargetPath = Join-Path $root "UFO DAP.bat"
    $s.WorkingDirectory = $root
    $s.WindowStyle = 7
    $s.Save()
    Say "  Created." Green
}

Say ""
Say "=== Ready ===" Cyan
Say "Start UFO DAP with the desktop shortcut or 'UFO DAP.bat'."
Say "With no camera set up it starts on the simulated sky (labelled SIM). Then SETUP -> RUN SETUP WIZARD."
Say "Hardware guide: docs\FIELD_SETUP.md"
Say ""
if (Ask "Start UFO DAP now?") { Start-Process -FilePath (Join-Path $root "UFO DAP.bat") -WorkingDirectory $root }
