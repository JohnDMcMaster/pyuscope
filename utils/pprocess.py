#!/usr/bin/env -S uv run
"""Run or schedule post-processing and stitching for scan directories."""

from uscope.pprocess import main
import sys

if __name__ == "__main__":
    sys.exit(main())
