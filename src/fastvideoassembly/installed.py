"""Entry point using Windows Setup's private FFmpeg installation."""

import sys
from pathlib import Path

from . import app

MODULE = "fastvideoassembly.installed"


def main():
    root = Path(sys.prefix).parents[1]
    tools = root / "tools/ffmpeg/ffmpeg-8.1.2-essentials_build/bin"
    return app.main(
        str(tools / "ffmpeg.exe"),
        str(tools / "ffprobe.exe"),
        launcher_module=MODULE,
    )


if __name__ == "__main__":
    sys.exit(main())
