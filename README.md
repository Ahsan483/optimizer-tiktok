# TikTok MP4 Optimizer

A Windows-first PySide6 desktop application for safe MP4 container optimization. It uses FFmpeg stream copy and fast-start metadata placement; it does **not** encode or improve the underlying video/audio quality.

## What this does (and does not do)

MP4 container optimization changes the arrangement of container metadata, not the compressed video or audio samples. When an MP4 has its `moov` index after its media data, the app uses FFmpeg with `-c copy -movflags +faststart` to place the index up front. It maps all streams, metadata, and chapters. If `moov` is already before `mdat`, it copies the original file byte-for-byte instead of remuxing unnecessarily.

The app validates FFprobe stream properties, duration, fast-start layout, SHA-256 file digests, and per-stream FFmpeg `streamhash` digests before delivering output. A failed validation does not produce a successful result. Output names are `original_filename_tiktok_optimized.mp4`; existing input, output, or report files are never overwritten.

This cannot prevent or control TikTok's server-side compression and does not promise better upload quality. It simply avoids unnecessary generation loss in this local processing step. No arbitrary atom/table edits, filters, scaling, frame-rate changes, or audio/video encoding are used.

## Requirements

- Python 3.12 or newer
- FFmpeg and FFprobe available on `PATH`, or explicit executable paths configured below
- Windows 10/11 for the supplied desktop build instructions

### Install FFmpeg

Install a trusted FFmpeg Windows build and ensure both `ffmpeg.exe` and `ffprobe.exe` are available in the same `bin` directory. Add that directory to `PATH`, then open a new PowerShell window and check:

```powershell
ffmpeg -version
ffprobe -version
```

Alternatively, configure explicit executable paths for the current PowerShell session:

```powershell
$env:TIKTOK_OPTIMIZER_FFMPEG = "C:\Tools\ffmpeg\bin\ffmpeg.exe"
$env:TIKTOK_OPTIMIZER_FFPROBE = "C:\Tools\ffmpeg\bin\ffprobe.exe"
```

For persistent configuration, set those variables in Windows Environment Variables. The app never downloads tools or runs shell commands assembled from user-provided filenames.

## Install and run from source

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip install .
python -m tiktok_mp4_optimizer
```

Use **Add MP4 files** or drag and drop one or more files, inspect metadata, select **Start optimization**, and choose the output folder. Batch processing is sequential. The **Cancel** button stops an active FFmpeg process. Preview uses the Qt Multimedia backend and depends on system codec support.

Logs are written to `%LOCALAPPDATA%\TikTokMP4Optimizer\logs\optimizer.log` on Windows. Each successful output gets a JSON metadata, atom-layout, hash, and validation report next to it.

## Windows executable

From the repository root in PowerShell:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\build_windows.ps1
```

The script installs the declared requirements and builds `dist\TikTokMP4Optimizer.exe` with PyInstaller. If both FFmpeg and FFprobe can be located (or their environment variables are set), the binaries are bundled in the one-file executable. Otherwise the app requires FFmpeg/FFprobe installed on each target PC. Distribute FFmpeg according to the license and terms of the specific build you choose.

## Tests

Pure-Python validation tests:

```powershell
python -m pytest
```

Optional end-to-end tests generate short H.264 1080p60 and 4K60, H.265, HDR HEVC, and VFR samples (with AAC where applicable), then run the optimizer and compare packet hashes and timestamps. They require a local FFmpeg build with the requested encoders and can take time, especially for 4K:

```powershell
$env:TIKTOK_OPTIMIZER_RUN_INTEGRATION = "1"
python -m pytest -v tests\test_ffmpeg_integration.py
```

HDR, HEVC, and variable-frame-rate inputs are supported only insofar as the installed FFmpeg build and source MP4 support them. Their encoded packets are verified just like other streams; unsupported stream/container combinations fail explicitly rather than being transcoded. The optimizer does not invent HDR metadata or alter source color information.
