#!/usr/bin/env -S uv run
"""
Run the local (Fiji, xystitch) stitches Argus still had queued when it was
closed. Argus also does this by itself the next time it is started
"""

from uscope.local_stitch import main
import sys

if __name__ == "__main__":
    sys.exit(main())
