"""A real half-second video with sound: uploads that no player can open are refused."""
import functools
import subprocess
import tempfile
from pathlib import Path


@functools.lru_cache(maxsize=1)
def tiny_video() -> bytes:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "v.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=90x160:rate=10:duration=0.5",
                        "-f", "lavfi", "-i", "sine=duration=0.5", "-c:a", "aac", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)], check=True)
        return path.read_bytes()
