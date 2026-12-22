#!/usr/bin/env -S uv run
"""
Stitch scans with any of the stitch engines: Fiji, xystitch (local or
remote), CloudStitch

stitch.py list                        scans marked for stitching, their state
stitch.py run SCAN...                 stitch with the engines it was marked for
stitch.py run --engine fiji SCAN...   or with another one
stitch.py queue [--run]               local stitches Argus has queued
"""

from uscope.stitch_cli import main
import sys

if __name__ == "__main__":
    sys.exit(main())
