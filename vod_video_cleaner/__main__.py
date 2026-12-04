"""Allow running via `python -m vod_video_cleaner`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
