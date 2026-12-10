from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Callable, Iterable


LOGGER = logging.getLogger(__name__)
ProgressCallback = Callable[[float, str], None]
LogCallback = Callable[[str], None]


class OptimizationError(RuntimeError):
    """Raised when analysis, optimization, or validation fails."""


class ProcessingCancelled(OptimizationError):
    """Raised when the user cancels a running operation."""


@dataclass(frozen=True)
class Atom:
    type: str
    size: int
    offset: int


@dataclass(frozen=True)
class MediaInfo:
    path: str
    file_size: int
    duration: float
    streams: list[dict]
    format_name: str
    atoms: list[Atom]
    sample_tables: list[dict] | None = None

    @property
    def video_streams(self) -> list[dict]:
        return [stream for stream in self.streams if stream.get("codec_type") == "video"]

    @property
    def audio_streams(self) -> list[dict]:
        return [stream for stream in self.streams if stream.get("codec_type") == "audio"]

    @property
    def is_faststart(self) -> bool:
        moov = next((atom.offset for atom in self.atoms if atom.type == "moov"), None)
        mdat = next((atom.offset for atom in self.atoms if atom.type == "mdat"), None)
        return moov is not None and mdat is not None and moov < mdat


@dataclass(frozen=True)
class OptimizationResult:
    source: str
    output: str
    original_size: int
    output_size: int
    original_sha256: str
    output_sha256: str
    unchanged: bool
    original_atoms: list[Atom]
    output_atoms: list[Atom]
    original_info: MediaInfo
    output_info: MediaInfo
    packet_hashes: dict[str, dict[str, str]]
    report_path: str


def _tool_path(environment_name: str, executable: str) -> str:
    configured = os.environ.get(environment_name)
    if configured:
        return configured
    bundled_root = getattr(sys, "_MEIPASS", None)
    if bundled_root:
        suffix = ".exe" if os.name == "nt" else ""
        bundled = Path(bundled_root) / f"{executable}{suffix}"
        if bundled.is_file():
            return str(bundled)
    resolved = shutil.which(executable)
    if resolved:
        return resolved
    raise OptimizationError(
        f"{executable} was not found. Install FFmpeg and add it to PATH, "
        f"or set {environment_name} to its full path."
    )


def inspect_atoms(path: str | Path) -> list[Atom]:
    """Read top-level ISO BMFF atom headers without modifying the file."""
    file_path = Path(path)
    file_size = file_path.stat().st_size
    atoms: list[Atom] = []
    offset = 0
    with file_path.open("rb") as media_file:
        while offset < file_size:
            remaining = file_size - offset
            if remaining < 8:
                raise OptimizationError(
                    f"Invalid MP4 container: {remaining} trailing byte(s) at offset {offset}."
                )
            media_file.seek(offset)
            header = media_file.read(8)
            size32 = int.from_bytes(header[:4], "big")
            atom_type = header[4:8].decode("ascii", errors="replace")
            header_size = 8
            if size32 == 1:
                extended = media_file.read(8)
                if len(extended) != 8:
                    raise OptimizationError(f"Truncated extended {atom_type} atom header.")
                atom_size = int.from_bytes(extended, "big")
                header_size = 16
            elif size32 == 0:
                atom_size = remaining
            else:
                atom_size = size32
            if atom_size < header_size or atom_size > remaining:
                raise OptimizationError(
                    f"Invalid {atom_type} atom size {atom_size} at offset {offset}."
                )
            atoms.append(Atom(atom_type, atom_size, offset))
            offset += atom_size
    return atoms


_ATOM_CONTAINERS = {
    "moov",
    "trak",
    "mdia",
    "minf",
    "stbl",
    "edts",
    "dinf",
    "mvex",
    "moof",
    "traf",
}
_SAMPLE_TABLE_TYPES = {"stts", "ctts", "stsc", "stsz", "stz2", "stco", "co64"}


def inspect_sample_tables(path: str | Path, top_level_atoms: list[Atom]) -> list[dict]:
    """Inspect known sample-table boxes; never rewrite or reinterpret their contents."""
    file_path = Path(path)
    file_size = file_path.stat().st_size
    tables: list[dict] = []

    def top_level_header_size(atom: Atom) -> int:
        with file_path.open("rb") as media_file:
            media_file.seek(atom.offset)
            size_field = media_file.read(4)
        return 16 if size_field == b"\x00\x00\x00\x01" else 8

    media_ranges = [
        (atom.offset + top_level_header_size(atom), atom.offset + atom.size)
        for atom in top_level_atoms
        if atom.type == "mdat"
    ]

    def children(start: int, end: int, parent_path: str) -> list[tuple[str, int, int, int]]:
        found = []
        cursor = start
        while cursor < end:
            if end - cursor < 8:
                raise OptimizationError(f"Truncated child atom inside {parent_path}.")
            file.seek(cursor)
            header = file.read(8)
            size32 = int.from_bytes(header[:4], "big")
            atom_type = header[4:8].decode("ascii", errors="replace")
            header_size = 8
            if size32 == 1:
                extended = file.read(8)
                if len(extended) != 8:
                    raise OptimizationError(f"Truncated extended {atom_type} atom header.")
                atom_size = int.from_bytes(extended, "big")
                header_size = 16
            elif size32 == 0:
                atom_size = end - cursor
            else:
                atom_size = size32
            if atom_size < header_size or atom_size > end - cursor:
                raise OptimizationError(
                    f"Invalid nested {atom_type} atom size {atom_size} at offset {cursor}."
                )
            found.append((atom_type, cursor, atom_size, header_size))
            cursor += atom_size
        return found

    def walk(start: int, end: int, parent_path: str) -> None:
        for atom_type, offset, atom_size, header_size in children(start, end, parent_path):
            atom_path = f"{parent_path}/{atom_type}"
            payload = offset + header_size
            atom_end = offset + atom_size
            if atom_type in _SAMPLE_TABLE_TYPES:
                if atom_end - payload < 8:
                    raise OptimizationError(f"Truncated {atom_path} sample table.")
                file.seek(payload)
                filebox = file.read(8)
                if atom_type == "stz2":
                    file.seek(payload + 8)
                    count_bytes = file.read(4)
                    if len(count_bytes) != 4:
                        raise OptimizationError(f"Truncated {atom_path} sample count.")
                    entry_count = int.from_bytes(count_bytes, "big")
                else:
                    entry_count = int.from_bytes(filebox[4:8], "big")
                record: dict[str, object] = {
                    "path": atom_path,
                    "offset": offset,
                    "entries": entry_count,
                }
                if atom_type in {"stco", "co64"}:
                    width = 4 if atom_type == "stco" else 8
                    if entry_count > (atom_end - payload - 8) // width:
                        raise OptimizationError(f"Invalid chunk-offset count in {atom_path}.")
                    minimum: int | None = None
                    maximum: int | None = None
                    valid_count = 0
                    for _ in range(entry_count):
                        encoded = file.read(width)
                        chunk_offset = int.from_bytes(encoded, "big")
                        minimum = chunk_offset if minimum is None else min(minimum, chunk_offset)
                        maximum = chunk_offset if maximum is None else max(maximum, chunk_offset)
                        if any(start <= chunk_offset < finish for start, finish in media_ranges):
                            valid_count += 1
                    record.update(
                        {
                            "first_chunk_offset": minimum,
                            "last_chunk_offset": maximum,
                            "chunk_offsets_inside_mdat": valid_count,
                        }
                    )
                    if entry_count and valid_count != entry_count:
                        raise OptimizationError(
                            f"Validation failed: {atom_path} contains chunk offsets outside mdat."
                        )
                elif atom_type in {"stts", "ctts", "stsc"}:
                    record_size = 12 if atom_type == "stsc" else 8
                    if entry_count > (atom_end - payload - 8) // record_size:
                        raise OptimizationError(f"Invalid entry count in {atom_path}.")
                    total_samples = 0
                    for _ in range(entry_count):
                        encoded = file.read(record_size)
                        if atom_type in {"stts", "ctts"}:
                            total_samples += int.from_bytes(encoded[:4], "big")
                    if atom_type in {"stts", "ctts"}:
                        record["covered_samples"] = total_samples
                elif atom_type == "stsz":
                    fixed_sample_size = int.from_bytes(filebox[:4], "big")
                    record["fixed_sample_size"] = fixed_sample_size
                    if fixed_sample_size == 0 and entry_count * 4 > atom_end - payload - 12:
                        raise OptimizationError(f"Invalid sample-size count in {atom_path}.")
                elif atom_type == "stz2":
                    file.seek(payload + 7)
                    field_size = file.read(1)
                    if len(field_size) != 1 or field_size[0] not in {4, 8, 16}:
                        raise OptimizationError(f"Invalid compact sample-size table in {atom_path}.")
                    bits_per_sample = field_size[0]
                    record["sample_size_field_bits"] = bits_per_sample
                    required_bytes = (entry_count * bits_per_sample + 7) // 8
                    if required_bytes > atom_end - payload - 12:
                        raise OptimizationError(f"Invalid sample-size count in {atom_path}.")
                tables.append(record)
            if atom_type in _ATOM_CONTAINERS:
                walk(payload, atom_end, atom_path)

    with file_path.open("rb") as file:
        for atom in top_level_atoms:
            if atom.type in _ATOM_CONTAINERS:
                walk(
                    atom.offset + top_level_header_size(atom),
                    atom.offset + atom.size,
                    atom.type,
                )
    if file_size == 0:
        raise OptimizationError("Invalid empty MP4 container.")
    return tables


def _parse_frame_rate(value: object) -> float | None:
    if not isinstance(value, str) or value in {"", "0/0"}:
        return None
    try:
        rate = float(Fraction(value))
    except (ValueError, ZeroDivisionError):
        return None
    return rate if rate > 0 else None


def _stream_key(stream: dict, counts: dict[str, int]) -> str:
    kind = stream.get("codec_type", "unknown")
    ordinal = counts.get(kind, 0)
    counts[kind] = ordinal + 1
    return f"{kind}:{ordinal}"


def _signature(stream: dict) -> dict[str, object]:
    keys = (
        "codec_type",
        "codec_name",
        "profile",
        "width",
        "height",
        "pix_fmt",
        "sample_rate",
        "channels",
        "channel_layout",
        "color_range",
        "color_space",
        "color_transfer",
        "color_primaries",
        "sample_aspect_ratio",
        "display_aspect_ratio",
        "field_order",
    )
    signature = {key: stream.get(key) for key in keys if stream.get(key) is not None}
    for key in ("avg_frame_rate", "r_frame_rate"):
        rate = _parse_frame_rate(stream.get(key))
        if rate is not None:
            signature[key] = rate
    rotation = stream.get("tags", {}).get("rotate")
    for side_data in stream.get("side_data_list", []):
        if "rotation" in side_data:
            rotation = side_data["rotation"]
            break
    if rotation is not None:
        signature["rotation"] = str(rotation)
    return signature


def _validate_streams(original: MediaInfo, output: MediaInfo) -> None:
    if not original.video_streams:
        raise OptimizationError("The input contains no video stream.")
    if len(original.video_streams) != len(output.video_streams):
        raise OptimizationError("Validation failed: the number of video streams changed.")
    if len(original.audio_streams) != len(output.audio_streams):
        raise OptimizationError("Validation failed: the number of audio streams changed.")

    for source_stream, output_stream in zip(original.streams, output.streams):
        kind = source_stream.get("codec_type")
        if kind not in {"video", "audio"}:
            continue
        if output_stream.get("codec_type") != kind:
            raise OptimizationError("Validation failed: stream order or type changed.")
        expected = _signature(source_stream)
        actual = _signature(output_stream)
        for key in expected:
            left, right = expected[key], actual.get(key)
            if key in {"avg_frame_rate", "r_frame_rate"} and isinstance(left, float):
                if not isinstance(right, float) or abs(left - right) > max(0.01, left * 0.001):
                    raise OptimizationError(f"Validation failed: {key} changed.")
            elif str(left) != str(right):
                raise OptimizationError(f"Validation failed: stream property {key} changed.")
    tolerance = max(0.1, original.duration * 0.005)
    if abs(original.duration - output.duration) > tolerance:
        raise OptimizationError(
            "Validation failed: duration changed by more than "
            f"{tolerance:.3f} seconds."
        )


def _time_field(value: str) -> str:
    if value in {"", "N/A"}:
        return value
    try:
        return format(Decimal(value).quantize(Decimal("0.000001")), "f")
    except InvalidOperation:
        return value


def _packet_timing(
    path: str | Path,
    ffprobe: str,
    streams: list[dict],
    cancel_event: threading.Event | None = None,
) -> dict[str, object]:
    command = [
        ffprobe,
        "-v",
        "error",
        "-show_packets",
        "-show_entries",
        "packet=stream_index,pts_time,dts_time,duration_time,size",
        "-of",
        "compact=p=0:nk=0",
        str(path),
    ]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as error:
        raise OptimizationError(f"Could not start FFprobe packet inspection: {error}") from error

    events: queue.Queue[tuple[str, str | None]] = queue.Queue(maxsize=256)
    errors: list[str] = []
    packet_counts: dict[str, int] = {}
    digests: dict[str, object] = {}
    order_digest = hashlib.sha256()
    first_last: dict[str, dict[str, str | None]] = {}
    stream_keys: dict[int, str] = {}
    counts: dict[str, int] = {}
    for stream in streams:
        kind = stream.get("codec_type", "unknown")
        key = _stream_key(stream, counts)
        if isinstance(stream.get("index"), int):
            stream_keys[stream["index"]] = key
        digests[key] = hashlib.sha256()
        packet_counts[key] = 0
        first_last[key] = {"first_pts": None, "last_pts": None}

    def read_lines(stream, name: str) -> None:
        try:
            for line in iter(stream.readline, ""):
                events.put((name, line.rstrip("\r\n")))
        finally:
            events.put((name, None))
            stream.close()

    assert process.stdout is not None and process.stderr is not None
    readers = [
        threading.Thread(target=read_lines, args=(process.stdout, "stdout"), daemon=True),
        threading.Thread(target=read_lines, args=(process.stderr, "stderr"), daemon=True),
    ]
    for reader in readers:
        reader.start()
    completed = 0
    while process.poll() is None or completed < len(readers) or not events.empty():
        if cancel_event is not None and cancel_event.is_set() and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise ProcessingCancelled("Processing cancelled.")
        try:
            source, line = events.get(timeout=0.05)
        except queue.Empty:
            continue
        if line is None:
            completed += 1
            continue
        if source == "stderr":
            errors.append(line)
            continue
        fields = {}
        for field in line.split("|"):
            key, separator, value = field.partition("=")
            if separator:
                fields[key] = value
        try:
            stream_index = int(fields["stream_index"])
        except (KeyError, ValueError):
            continue
        key = stream_keys.get(stream_index)
        if key is None:
            continue
        pts = _time_field(fields.get("pts_time", "N/A"))
        record = "|".join(
            (
                pts,
                _time_field(fields.get("dts_time", "N/A")),
                _time_field(fields.get("duration_time", "N/A")),
                fields.get("size", "N/A"),
            )
        )
        hasher = digests[key]
        hasher.update(record.encode("ascii", errors="replace") + b"\n")
        packet_counts[key] += 1
        if first_last[key]["first_pts"] is None:
            first_last[key]["first_pts"] = pts
        first_last[key]["last_pts"] = pts
        order_digest.update(f"{key}\n".encode("ascii"))

    for reader in readers:
        reader.join(timeout=1)
    return_code = process.wait()
    if return_code != 0:
        detail = "\n".join(errors[-30:]).strip() or "FFprobe packet inspection failed."
        raise OptimizationError(detail)
    return {
        "stream_packets": {
            key: {
                "count": packet_counts[key],
                "timing_sha256": digests[key].hexdigest(),
                **first_last[key],
            }
            for key in digests
        },
        "interleave_order_sha256": order_digest.hexdigest(),
    }


def _packet_hash_key(stream_type: str, type_ordinal: int) -> str:
    return f"{stream_type}:{type_ordinal}"


def _parse_streamhashes(output: str, streams: Iterable[dict]) -> dict[str, str]:
    hashes_by_index: dict[int, tuple[str, str]] = {}
    for line in output.splitlines():
        match = re.match(r"\s*(\d+),([vasdtx]),SHA256=([0-9a-fA-F]+)\s*$", line)
        if match:
            index, stream_type, digest = match.groups()
            hashes_by_index[int(index)] = (stream_type, digest.lower())

    stream_list = list(streams)
    ordered = [
        stream
        for kind in ("video", "audio")
        for stream in stream_list
        if stream.get("codec_type") == kind
    ]
    result: dict[str, str] = {}
    counts: dict[str, int] = {}
    for index, stream in enumerate(ordered):
        kind = stream["codec_type"]
        entry = hashes_by_index.get(index)
        if entry is None:
            raise OptimizationError(
                f"FFmpeg did not return a packet hash for {kind} stream {counts.get(kind, 0)}."
            )
        stream_type, digest = entry
        if stream_type != ("v" if kind == "video" else "a"):
            raise OptimizationError(f"FFmpeg returned an unexpected hash for {kind} stream.")
        key = _packet_hash_key(kind, counts.get(kind, 0))
        counts[kind] = counts.get(kind, 0) + 1
        result[key] = digest
    return result


def _sha256_file(path: Path, cancel_event: threading.Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as media_file:
        for chunk in iter(lambda: media_file.read(4 * 1024 * 1024), b""):
            if cancel_event is not None and cancel_event.is_set():
                raise ProcessingCancelled("Processing cancelled.")
            digest.update(chunk)
    return digest.hexdigest()


class MediaTools:
    def __init__(self, ffmpeg: str | None = None, ffprobe: str | None = None) -> None:
        self.ffmpeg = ffmpeg or _tool_path("TIKTOK_OPTIMIZER_FFMPEG", "ffmpeg")
        self.ffprobe = ffprobe or _tool_path("TIKTOK_OPTIMIZER_FFPROBE", "ffprobe")

    def probe(self, path: str | Path) -> MediaInfo:
        file_path = Path(path)
        if not file_path.is_file():
            raise OptimizationError(f"Input file does not exist: {file_path}")
        if file_path.suffix.lower() != ".mp4":
            raise OptimizationError("Please select an MP4 file.")
        try:
            process = subprocess.run(
                [
                    self.ffprobe,
                    "-v",
                    "error",
                    "-show_streams",
                    "-show_format",
                    "-of",
                    "json",
                    str(file_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as error:
            raise OptimizationError(f"Could not start FFprobe: {error}") from error
        if process.returncode != 0:
            detail = process.stderr.strip() or "FFprobe rejected the file."
            raise OptimizationError(f"Could not analyze {file_path.name}: {detail}")
        try:
            metadata = json.loads(process.stdout)
            format_info = metadata.get("format", {})
            duration = float(format_info.get("duration", 0))
            streams = metadata.get("streams", [])
            atoms = inspect_atoms(file_path)
            sample_tables = inspect_sample_tables(file_path, atoms)
        except (json.JSONDecodeError, TypeError, ValueError) as error:
            raise OptimizationError(f"FFprobe returned invalid metadata: {error}") from error
        if not any(stream.get("codec_type") == "video" for stream in streams):
            raise OptimizationError("The input contains no video stream.")
        if not any(atom.type == "mdat" for atom in atoms):
            raise OptimizationError("Invalid MP4: no media-data (mdat) atom was found.")
        return MediaInfo(
            path=str(file_path),
            file_size=file_path.stat().st_size,
            duration=duration,
            streams=streams,
            format_name=str(format_info.get("format_name", "")),
            atoms=atoms,
            sample_tables=sample_tables,
        )

    def packet_hashes(
        self,
        path: str | Path,
        info: MediaInfo,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, str]:
        command = [
            self.ffmpeg,
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:v?",
            "-map",
            "0:a?",
            "-c",
            "copy",
            "-f",
            "streamhash",
            "-hash",
            "sha256",
            "-",
        ]
        process = _run_process(command, cancel_event=cancel_event)
        return _parse_streamhashes(process, info.streams)


def _run_process(
    command: list[str],
    *,
    cancel_event: threading.Event | None = None,
    duration: float = 0,
    progress: ProgressCallback | None = None,
) -> str:
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as error:
        raise OptimizationError(f"Could not start FFmpeg: {error}") from error

    output_lines: list[str] = []
    error_lines: list[str] = []
    events: queue.Queue[tuple[str, str | None]] = queue.Queue(maxsize=256)

    def read_lines(stream, name: str) -> None:
        try:
            for line in iter(stream.readline, ""):
                events.put((name, line.rstrip("\r\n")))
        finally:
            events.put((name, None))
            stream.close()

    assert process.stdout is not None and process.stderr is not None
    readers = [
        threading.Thread(target=read_lines, args=(process.stdout, "stdout"), daemon=True),
        threading.Thread(target=read_lines, args=(process.stderr, "stderr"), daemon=True),
    ]
    for reader in readers:
        reader.start()
    completed_readers = 0
    out_time_seconds = 0.0
    while process.poll() is None or completed_readers < len(readers) or not events.empty():
        if cancel_event is not None and cancel_event.is_set() and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise ProcessingCancelled("Processing cancelled.")
        try:
            source, line = events.get(timeout=0.05)
        except queue.Empty:
            continue
        if line is None:
            completed_readers += 1
        elif source == "stdout":
            output_lines.append(line)
            if line.startswith("out_time_ms="):
                try:
                    out_time_seconds = int(line.partition("=")[2]) / 1_000_000
                except ValueError:
                    pass
                if progress and duration > 0:
                    progress(min(99.0, out_time_seconds / duration * 100), "Remuxing")
        else:
            error_lines.append(line)
    return_code = process.wait()
    for reader in readers:
        reader.join(timeout=1)
    if return_code != 0:
        detail = "\n".join(error_lines[-30:]).strip() or "FFmpeg failed without an error message."
        raise OptimizationError(detail)
    return "\n".join(output_lines)


def _write_report(path: Path, data: dict) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.stem}.",
            suffix=".tmp",
            delete=False,
        ) as report_file:
            temporary_path = Path(report_file.name)
            json.dump(data, report_file, indent=2, ensure_ascii=False)
            report_file.write("\n")
        if path.exists():
            raise OptimizationError(f"Refusing to overwrite existing report: {path}")
        os.rename(temporary_path, path)
    except OSError as error:
        raise OptimizationError(f"Could not save processing report: {error}") from error
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _media_info_report(info: MediaInfo) -> dict:
    return {
        "path": info.path,
        "file_size_bytes": info.file_size,
        "duration_seconds": info.duration,
        "format_name": info.format_name,
        "streams": info.streams,
        "atoms": [asdict(atom) for atom in info.atoms],
        "sample_tables": info.sample_tables or [],
    }


class MediaOptimizer:
    def __init__(self, tools: MediaTools | None = None) -> None:
        self.tools = tools or MediaTools()

    def optimize(
        self,
        source: str | Path,
        output_directory: str | Path,
        *,
        cancel_event: threading.Event | None = None,
        progress: ProgressCallback | None = None,
        log: LogCallback | None = None,
    ) -> OptimizationResult:
        source_path = Path(source)
        output_dir = Path(output_directory)
        if not output_dir.is_dir():
            raise OptimizationError(f"Output directory does not exist: {output_dir}")
        original = self.tools.probe(source_path)
        output_path = output_dir / f"{source_path.stem}_tiktok_optimized.mp4"
        report_path = output_dir / f"{source_path.stem}_tiktok_optimized_report.json"
        for target in (output_path, report_path):
            if target.exists():
                raise OptimizationError(f"Refusing to overwrite existing file: {target}")

        temp_handle = tempfile.NamedTemporaryFile(
            prefix=f".{source_path.stem}.",
            suffix=".tmp.mp4",
            dir=output_dir,
            delete=False,
        )
        temp_path = Path(temp_handle.name)
        temp_handle.close()
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise ProcessingCancelled("Processing cancelled.")
            if original.is_faststart:
                if log:
                    log("The moov atom is already before mdat; copying the file unchanged.")
                self._copy_unchanged(source_path, temp_path, cancel_event, progress)
                unchanged = True
            else:
                if log:
                    log("Remuxing with stream copy and fast-start metadata placement.")
                command = [
                    self.tools.ffmpeg,
                    "-hide_banner",
                    "-nostdin",
                    "-y",
                    "-i",
                    str(source_path),
                    "-map",
                    "0",
                    "-map_metadata",
                    "0",
                    "-map_chapters",
                    "0",
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    "-progress",
                    "pipe:1",
                    "-nostats",
                    str(temp_path),
                ]
                _run_process(
                    command,
                    cancel_event=cancel_event,
                    duration=original.duration,
                    progress=progress,
                )
                unchanged = False

            if progress:
                progress(99.0, "Validating output")
            optimized = self.tools.probe(temp_path)
            _validate_streams(original, optimized)
            if not optimized.is_faststart:
                raise OptimizationError("Validation failed: output MP4 is not fast-start.")
            original_hashes = self.tools.packet_hashes(source_path, original, cancel_event)
            output_hashes = self.tools.packet_hashes(temp_path, optimized, cancel_event)
            if original_hashes != output_hashes:
                raise OptimizationError(
                    "Validation failed: encoded audio/video packet hashes differ."
                )
            original_timing = _packet_timing(
                source_path, self.tools.ffprobe, original.streams, cancel_event
            )
            output_timing = _packet_timing(
                temp_path, self.tools.ffprobe, optimized.streams, cancel_event
            )
            if original_timing["stream_packets"] != output_timing["stream_packets"]:
                raise OptimizationError(
                    "Validation failed: encoded packet timestamps, durations, or boundaries changed."
                )
            original_file_hash = _sha256_file(source_path, cancel_event)
            output_file_hash = _sha256_file(temp_path, cancel_event)
            if unchanged and original_file_hash != output_file_hash:
                raise OptimizationError("Validation failed: unchanged copy differs from original.")
            if cancel_event is not None and cancel_event.is_set():
                raise ProcessingCancelled("Processing cancelled.")

            try:
                os.rename(temp_path, output_path)
            except FileExistsError as error:
                raise OptimizationError(
                    f"Refusing to overwrite existing output: {output_path}"
                ) from error

            result = OptimizationResult(
                source=str(source_path),
                output=str(output_path),
                original_size=original.file_size,
                output_size=output_path.stat().st_size,
                original_sha256=original_file_hash,
                output_sha256=output_file_hash,
                unchanged=unchanged,
                original_atoms=original.atoms,
                output_atoms=optimized.atoms,
                original_info=original,
                output_info=replace(
                    optimized,
                    path=str(output_path),
                    file_size=output_path.stat().st_size,
                ),
                packet_hashes={
                    "original": original_hashes,
                    "output": output_hashes,
                },
                report_path=str(report_path),
            )
            report = {
                "application": "TikTok MP4 Optimizer",
                "source": result.source,
                "output": result.output,
                "unchanged": result.unchanged,
                "original_size_bytes": result.original_size,
                "output_size_bytes": result.output_size,
                "original_sha256": result.original_sha256,
                "output_sha256": result.output_sha256,
                "original_media": _media_info_report(result.original_info),
                "output_media": _media_info_report(result.output_info),
                "packet_hashes": result.packet_hashes,
                "packet_timing": {
                    "original": original_timing,
                    "output": output_timing,
                    "interleave_order_preserved": (
                        original_timing["interleave_order_sha256"]
                        == output_timing["interleave_order_sha256"]
                    ),
                },
                "validation": {
                    "video_and_audio_packet_hashes_identical": True,
                    "stream_properties_preserved": True,
                    "packet_timestamps_and_boundaries_preserved": True,
                    "duration_within_tolerance": True,
                    "output_faststart": True,
                },
                "note": (
                    "Container processing does not prevent TikTok server-side compression. "
                    "No video or audio re-encoding was performed."
                ),
            }
            _write_report(report_path, report)
            if log:
                log(f"Saved optimized video: {output_path}")
                log(f"Saved detailed report: {report_path}")
            if progress:
                progress(100.0, "Complete")
            return result
        except (OptimizationError, OSError):
            if output_path.exists() and not report_path.exists():
                output_path.unlink()
            raise
        finally:
            if temp_path.exists():
                temp_path.unlink()

    @staticmethod
    def _copy_unchanged(
        source: Path,
        target: Path,
        cancel_event: threading.Event | None,
        progress: ProgressCallback | None,
    ) -> None:
        total = source.stat().st_size
        copied = 0
        with source.open("rb") as input_file, target.open("wb") as output_file:
            for chunk in iter(lambda: input_file.read(4 * 1024 * 1024), b""):
                if cancel_event is not None and cancel_event.is_set():
                    raise ProcessingCancelled("Processing cancelled.")
                output_file.write(chunk)
                copied += len(chunk)
                if progress and total:
                    progress(min(95.0, copied / total * 95), "Copying already-fast-start MP4")
