$ErrorActionPreference = "Stop"

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Python 3.12 or newer is required."
}

$pythonVersion = & python -c "import sys; print('%d.%d' % sys.version_info[:2])"
$major, $minor = $pythonVersion.Split(".") | ForEach-Object { [int]$_ }
if ($major -lt 3 -or ($major -eq 3 -and $minor -lt 12)) {
    throw "Python 3.12 or newer is required; found $pythonVersion."
}

& python -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "Could not install application requirements." }
& python -m pip install .
if ($LASTEXITCODE -ne 0) { throw "Could not install the application package." }

$arguments = @(
    "--noconfirm",
    "--clean",
    "--windowed",
    "--onefile",
    "--name", "TikTokMP4Optimizer",
    "--hidden-import", "PySide6.QtMultimedia",
    "--hidden-import", "PySide6.QtMultimediaWidgets",
    "--paths", "src",
    "src\tiktok_mp4_optimizer\__main__.py"
)

$ffmpegPath = if ($env:TIKTOK_OPTIMIZER_FFMPEG) {
    $env:TIKTOK_OPTIMIZER_FFMPEG
} else {
    (Get-Command ffmpeg -ErrorAction SilentlyContinue).Source
}
$ffprobePath = if ($env:TIKTOK_OPTIMIZER_FFPROBE) {
    $env:TIKTOK_OPTIMIZER_FFPROBE
} else {
    (Get-Command ffprobe -ErrorAction SilentlyContinue).Source
}
if ($ffmpegPath -and $ffprobePath) {
    $arguments += @("--add-binary", "$ffmpegPath;.")
    $arguments += @("--add-binary", "$ffprobePath;.")
    Write-Host "Bundling FFmpeg and FFprobe in the executable."
} else {
    Write-Warning "FFmpeg/FFprobe were not both found; install them on each target PC or set their environment paths."
}

& python -m PyInstaller @arguments
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }
Write-Host "Build complete: dist\TikTokMP4Optimizer.exe"
