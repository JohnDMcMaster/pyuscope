#!/usr/bin/env -S uv run
"""Inspect and administer background jobs. Use pprocess.py to process scans."""

from uscope.stitch_cli import main
import sys

if __name__ == "__main__":
    sys.exit(main())
