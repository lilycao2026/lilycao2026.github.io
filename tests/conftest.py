import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]


def clip(path, seconds=2, size="360x640", rate=25, color="testsrc2", audio=True, codec="libx264", extra=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"{color}=s={size}:r={rate}:d={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=440:d={seconds}:r=44100", "-c:a", "aac", "-ac", "2"]
    subprocess.run([*cmd, "-c:v", codec, "-preset", "ultrafast", "-pix_fmt", "yuv420p", *extra, "-shortest", str(path)], check=True)
    return path


@pytest.fixture(scope="session")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("clips")
    return {"a": clip(d / "a.mp4"), "b": clip(d / "b.mp4", 3), "big": clip(d / "big.mp4", 2, "720x1280"),
            "fps": clip(d / "fps.mp4", 2, rate=30), "mute": clip(d / "mute.mp4", 2, audio=False),
            "sar": clip(d / "sar.mp4", 2, "360x640", extra=("-vf", "setsar=2/1"))}
