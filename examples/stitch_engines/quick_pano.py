"""
Example stitch engine plugin: images placed by stage position, no blending
Needs no other software, so it works on any scan right away

To use: add this directory's parent to script_dirs in ~/.pyuscope
    script_dirs: {examples: "/path/to/pyuscope/examples"},
or copy the file to <your script dir>/stitch_engines/. Then
    ./utils/stitch_queue.py engines
    ./utils/pprocess.py --engine quick-pano <scan>
and it is in Argus' scan options, Stitching tab and the web app
"""

from uscope.imagep.summary import write_scan_quick_pano
from uscope.stitch import Engine, make_status

import os


class QuickPanoEngine(Engine):
    name = "quick-pano"
    title = "Quick pano"

    def output_dir(self, scan_dir):
        return os.path.join(scan_dir, "quick_pano_stitch")

    def output(self, scan_dir):
        fn = os.path.join(self.output_dir(scan_dir), "out.jpg")
        return fn if os.path.exists(fn) else None

    def receipt_status(self, scan_dir):
        output = self.output(scan_dir)
        if not output:
            return None
        t = os.path.getmtime(output)
        return make_status("done", ended=t, output=output)

    def start(self, image_dir, scan_dir, name, lazy=True, log=print, **kwargs):
        os.makedirs(self.output_dir(scan_dir), exist_ok=True)
        fn = os.path.join(self.output_dir(scan_dir), "out.jpg")
        write_scan_quick_pano(scan_dir, output_filename=fn)
        return fn


ENGINES = [QuickPanoEngine()]
