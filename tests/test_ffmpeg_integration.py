from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tiktok_mp4_optimizer.media import MediaOptimizer, MediaTools


RUN_INTEGRATION = os.environ.get("TIKTOK_OPTIMIZER_RUN_INTEGRATION") == "1"


@unittest.skipUnless(
    RUN_INTEGRATION,
    "Set TIKTOK_OPTIMIZER_RUN_INTEGRATION=1 to generate and verify media fixtures.",
)
class FFmpegIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ffmpeg = shutil.which("ffmpeg")
        cls.ffprobe = shutil.which("ffprobe")
        if not cls.ffmpeg or not cls.ffprobe:
            raise unittest.SkipTest("FFmpeg and FFprobe are required for integration tests.")
        encoders = subprocess.run(
            [cls.ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            check=False,
        )
        cls.available_encoders = encoders.stdout

    def _exercise(self, name: str, video_args: list[str], audio: bool = True) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / f"{name}.mp4"
            command = [
                self.ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=1280x720:rate=60:duration=1",
            ]
            if audio:
                command.extend(
                    [
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=1000:sample_rate=48000:duration=1",
                    ]
                )
            command.extend(video_args)
            if audio:
                command.extend(["-c:a", "aac", "-shortest"])
            command.extend(["-y", str(source)])
            generated = subprocess.run(command, capture_output=True, text=True, check=False)
            if generated.returncode != 0:
                self.skipTest(f"Could not generate {name} fixture: {generated.stderr.strip()}")
            result = MediaOptimizer(MediaTools(self.ffmpeg, self.ffprobe)).optimize(source, folder)
            self.assertEqual(
                result.packet_hashes["original"],
                result.packet_hashes["output"],
                f"Encoded packet hashes changed for {name}",
            )

    def test_h264_1080p_60_fps_with_aac(self) -> None:
        self._exercise(
            "h264_1080p60",
            ["-c:v", "libx264", "-preset", "ultrafast", "-vf", "scale=1920:1080"],
        )

    def test_h264_4k_60_fps(self) -> None:
        self._exercise(
            "h264_4k60",
            ["-c:v", "libx264", "-preset", "ultrafast", "-vf", "scale=3840:2160"],
        )

    def test_h265_with_aac(self) -> None:
        if "libx265" not in self.available_encoders:
            self.skipTest("FFmpeg was built without libx265.")
        self._exercise("h265", ["-c:v", "libx265", "-preset", "ultrafast"])

    def test_hdr_hevc_when_supported(self) -> None:
        if "libx265" not in self.available_encoders:
            self.skipTest("FFmpeg was built without libx265.")
        self._exercise(
            "hdr_hevc",
            [
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p10le",
                "-color_primaries",
                "bt2020",
                "-color_trc",
                "smpte2084",
                "-colorspace",
                "bt2020nc",
                "-x265-params",
                "hdr-opt=1",
            ],
        )

    def test_variable_frame_rate(self) -> None:
        self._exercise(
            "vfr_h264",
            [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-vf",
                "select='not(mod(n,3))+not(mod(n,5))'",
                "-fps_mode",
                "vfr",
            ],
        )


if __name__ == "__main__":
    unittest.main()
