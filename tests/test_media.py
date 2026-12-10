from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tiktok_mp4_optimizer.media import (
    Atom,
    MediaInfo,
    MediaOptimizer,
    OptimizationError,
    _parse_frame_rate,
    _parse_streamhashes,
    _signature,
    _validate_streams,
    inspect_atoms,
    inspect_sample_tables,
)


def make_mp4_atoms(*atoms: tuple[bytes, bytes]) -> bytes:
    output = bytearray()
    for atom_type, payload in atoms:
        output.extend((len(payload) + 8).to_bytes(4, "big"))
        output.extend(atom_type)
        output.extend(payload)
    return bytes(output)


def make_box(atom_type: bytes, payload: bytes) -> bytes:
    return (len(payload) + 8).to_bytes(4, "big") + atom_type + payload


class AtomInspectionTests(unittest.TestCase):
    def test_reads_atom_layout_and_faststart_order(self) -> None:
        data = make_mp4_atoms((b"ftyp", b"isom"), (b"moov", b"metadata"), (b"mdat", b"video"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.mp4"
            path.write_bytes(data)
            atoms = inspect_atoms(path)
        self.assertEqual([atom.type for atom in atoms], ["ftyp", "moov", "mdat"])
        self.assertTrue(
            MediaInfo(str(path), len(data), 1.0, [], "mov", atoms).is_faststart
        )

    def test_rejects_truncated_or_invalid_atom(self) -> None:
        for content in (b"short", (4).to_bytes(4, "big") + b"moov"):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "broken.mp4"
                path.write_bytes(content)
                with self.assertRaises(OptimizationError):
                    inspect_atoms(path)

    def test_reads_extended_size_atom(self) -> None:
        content = (1).to_bytes(4, "big") + b"free" + (16).to_bytes(8, "big")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "extended.mp4"
            path.write_bytes(content)
            atoms = inspect_atoms(path)
        self.assertEqual(atoms, [Atom("free", 16, 0)])

    def test_reads_sample_count_and_checks_chunk_offsets(self) -> None:
        stco_payload = bytes(4) + (1).to_bytes(4, "big") + bytes(4)
        stco = make_box(b"stco", stco_payload)
        nested = make_box(
            b"moov",
            make_box(b"trak", make_box(b"mdia", make_box(b"minf", make_box(b"stbl", stco)))),
        )
        ftyp = make_box(b"ftyp", b"isom")
        chunk_offset = len(ftyp) + len(nested) + 8
        stco_payload = bytes(4) + (1).to_bytes(4, "big") + chunk_offset.to_bytes(4, "big")
        nested = make_box(
            b"moov",
            make_box(
                b"trak",
                make_box(
                    b"mdia",
                    make_box(b"minf", make_box(b"stbl", make_box(b"stco", stco_payload))),
                ),
            ),
        )
        content = ftyp + nested + make_box(b"mdat", b"sample")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tables.mp4"
            path.write_bytes(content)
            atoms = inspect_atoms(path)
            tables = inspect_sample_tables(path, atoms)
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0]["entries"], 1)
        self.assertEqual(tables[0]["chunk_offsets_inside_mdat"], 1)

    def test_rejects_chunk_offset_outside_mdat(self) -> None:
        stco = make_box(b"stco", bytes(4) + (1).to_bytes(4, "big") + (4).to_bytes(4, "big"))
        nested = make_box(
            b"moov",
            make_box(
                b"trak",
                make_box(b"mdia", make_box(b"minf", make_box(b"stbl", stco))),
            ),
        )
        content = make_box(b"ftyp", b"isom") + nested + make_box(b"mdat", b"sample")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad-offset.mp4"
            path.write_bytes(content)
            atoms = inspect_atoms(path)
            with self.assertRaisesRegex(OptimizationError, "outside mdat"):
                inspect_sample_tables(path, atoms)


class ValidationTests(unittest.TestCase):
    def test_frame_rate_parsing(self) -> None:
        self.assertEqual(_parse_frame_rate("60000/1001"), 60000 / 1001)
        self.assertIsNone(_parse_frame_rate("0/0"))

    def test_stream_signature_preserves_hdr_and_rotation(self) -> None:
        stream = {
            "codec_type": "video",
            "codec_name": "hevc",
            "color_primaries": "bt2020",
            "color_transfer": "smpte2084",
            "color_space": "bt2020nc",
            "tags": {"rotate": "90"},
        }
        signature = _signature(stream)
        self.assertEqual(signature["color_transfer"], "smpte2084")
        self.assertEqual(signature["rotation"], "90")

    def test_rejects_changed_video_dimensions(self) -> None:
        source = {
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1920,
            "height": 1080,
            "avg_frame_rate": "60/1",
        }
        changed = dict(source, width=1280)
        original_info = MediaInfo("source.mp4", 1, 1, [source], "mov", [])
        output_info = MediaInfo("output.mp4", 1, 1, [changed], "mov", [])
        with self.assertRaisesRegex(OptimizationError, "width"):
            _validate_streams(original_info, output_info)

    def test_accepts_streamhash_lines_by_output_stream_order(self) -> None:
        streams = [
            {"codec_type": "video"},
            {"codec_type": "audio"},
        ]
        hashes = _parse_streamhashes(
            "0,v,SHA256=abcd\n1,a,SHA256=1234\n",
            streams,
        )
        self.assertEqual(hashes, {"video:0": "abcd", "audio:0": "1234"})

    def test_hash_stream_order_matches_ffmpeg_maps_when_audio_is_first(self) -> None:
        streams = [
            {"codec_type": "audio"},
            {"codec_type": "video"},
        ]
        hashes = _parse_streamhashes(
            "0,v,SHA256=aabb\n1,a,SHA256=ccdd\n",
            streams,
        )
        self.assertEqual(
            hashes,
            {"video:0": "aabb", "audio:0": "ccdd"},
        )

    def test_reports_missing_streamhash(self) -> None:
        with self.assertRaisesRegex(OptimizationError, "did not return"):
            _parse_streamhashes("", [{"codec_type": "video"}])


class OptimizerWorkflowTests(unittest.TestCase):
    class CopyOnlyTools:
        ffprobe = "ffprobe"

        def probe(self, path: str | Path) -> MediaInfo:
            target = Path(path)
            atoms = inspect_atoms(target)
            stream = {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "width": 1920,
                "height": 1080,
                "avg_frame_rate": "60/1",
                "r_frame_rate": "60/1",
            }
            return MediaInfo(
                str(target),
                target.stat().st_size,
                1.0,
                [stream],
                "mov",
                atoms,
            )

        @staticmethod
        def packet_hashes(path, info, cancel_event=None):
            return {"video:0": "a" * 64}

    def test_faststart_file_is_copied_and_reported_without_remux(self) -> None:
        content = make_mp4_atoms((b"ftyp", b"isom"), (b"moov", b"index"), (b"mdat", b"sample"))
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / "source.mp4"
            source.write_bytes(content)
            timing = {
                "stream_packets": {
                    "video:0": {
                        "count": 1,
                        "timing_sha256": "timing",
                        "first_pts": "0.000000",
                        "last_pts": "0.000000",
                    }
                },
                "interleave_order_sha256": "order",
            }
            with patch("tiktok_mp4_optimizer.media._packet_timing", return_value=timing):
                result = MediaOptimizer(self.CopyOnlyTools()).optimize(source, folder)
            output = Path(result.output)
            self.assertTrue(result.unchanged)
            self.assertEqual(output.read_bytes(), content)
            self.assertTrue(Path(result.report_path).is_file())
            self.assertEqual(result.original_sha256, result.output_sha256)

    def test_existing_output_is_not_overwritten(self) -> None:
        content = make_mp4_atoms((b"ftyp", b"isom"), (b"moov", b"index"), (b"mdat", b"sample"))
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / "source.mp4"
            source.write_bytes(content)
            output = folder / "source_tiktok_optimized.mp4"
            output.write_bytes(b"keep")
            with self.assertRaisesRegex(OptimizationError, "Refusing to overwrite"):
                MediaOptimizer(self.CopyOnlyTools()).optimize(source, folder)
            self.assertEqual(output.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
