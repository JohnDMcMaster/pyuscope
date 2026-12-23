"""
Focus stacking with ShineStacker instead of enfuse

ShineStacker brings its own GUI toolkit (PySide6, > 1 GB) and OpenCV, so it
isn't a pyuscope dependency. Install it in an environment of its own:
    ./install_shinestacker.sh
/opt/shinestacker is found automatically, elsewhere: bc config
    shinestacker: {python: "/path/to/bin/python"},
or PYUSCOPE_SHINESTACKER_PYTHON

Then select it in Argus: Panorama => Post-processing => Stack with, or
    utils/process_scan.py --stacker shinestacker SCAN

Options, and the default of a microscope (microscope.j5):
    ipp: {
        stack_plugin: "stack-shinestacker",
        plugins: {"stack-shinestacker": {algorithm: "pyramid", align: true}},
    }
algorithm: "pyramid" (default) or "depth-map" (smooth surfaces, few edges)
align: register the images first (default false, as for stack-enfuse)
balance: match brightness (default false)
options: arguments of the ShineStacker algorithm, ex: {min_size: 32}
"""

from uscope import config
from uscope.imagep.plugins import IPPlugin

import json
import os
import subprocess
import sys

ALGORITHMS = ("pyramid", "depth-map")
TIMEOUT = 600
# Where install_shinestacker.sh puts it
DEFAULT_PYTHON = "/opt/shinestacker/bin/python"


def find_python():
    """
    Python with shinestacker, None if there is none
    Raises ValueError if the configured one doesn't exist
    """
    fn = os.getenv("PYUSCOPE_SHINESTACKER_PYTHON") or config.get_bc(
    ).shinestacker_python()
    if fn:
        fn = os.path.expanduser(fn)
        if not os.path.exists(fn):
            raise ValueError(f"shinestacker python {fn} doesn't exist")
        return fn
    return DEFAULT_PYTHON if os.path.exists(DEFAULT_PYTHON) else None


def unavailable():
    """
    Why it can't be used here, None if it can
    """
    try:
        if find_python():
            return None
    except ValueError as e:
        return str(e)
    return ("ShineStacker isn't installed. Run ./install_shinestacker.sh "
            "(see Focus stacking in CONFIG.MD), then restart")


class StackShineStackerPlugin(IPPlugin):

    def __init__(self, log, default_options={}, microscope=None):
        super().__init__(log=log,
                         microscope=microscope,
                         default_options=default_options,
                         need_tmp_dir=True)
        j = self.usc.ipp.get_plugin("stack-shinestacker")
        self.algorithm = j.get("algorithm", "pyramid")
        self.align = bool(j.get("align", False))
        self.balance = bool(j.get("balance", False))
        self.options = dict(j.get("options", {}))

    def _run(self, data_in, data_out, options={}):
        # Not in __init__(): every plugin is constructed even if unused
        if self.algorithm not in ALGORITHMS:
            raise ValueError(f"stack-shinestacker: bad algorithm "
                             f"{self.algorithm!r}, have {ALGORITHMS}")
        python = find_python()
        if not python:
            raise RuntimeError(
                "stack-shinestacker: ShineStacker isn't installed. Run "
                "./install_shinestacker.sh, or stack with enfuse")
        work = os.path.join(self.get_tmp_dir(), "work")
        os.mkdir(work)
        fns = []
        for i, image_in in enumerate(data_in["images"]):
            fn = os.path.join(self.get_tmp_dir(), "in_%04u.tif" % i)
            image_in.to_filename_tif(fn)
            fns.append(fn)
        raw_out = os.path.join(self.get_tmp_dir(), "out.tif")
        params = {
            "images": fns,
            "output": raw_out,
            "work": work,
            "algorithm": self.algorithm,
            "align": self.align,
            "balance": self.balance,
            "options": self.options,
        }
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", MPLBACKEND="Agg")
        # Ours, for another Python version
        for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
            env.pop(k, None)
        worker = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "shinestacker_worker.py")
        p = subprocess.run([python, "-I", worker, json.dumps(params)],
                           env=env,
                           cwd=work,
                           stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT,
                           text=True,
                           timeout=TIMEOUT)
        if p.returncode or not os.path.exists(raw_out):
            sys.stdout.write(p.stdout)
            last = (p.stdout.strip().splitlines() or ["no output"])[-1]
            raise RuntimeError(f"stack-shinestacker failed: {last}")
        self.save(raw_out, data_out["image"].get_filename())

    @staticmethod
    def save(fn_in, fn_out):
        """To the wanted format"""
        import cv2
        im = cv2.imread(fn_in, cv2.IMREAD_UNCHANGED)
        if im is None:
            raise RuntimeError(f"stack-shinestacker: can't read {fn_in}")
        args = []
        if os.path.splitext(fn_out)[1].lower() in (".jpg", ".jpeg"):
            if im.dtype != "uint8":
                im = (im // 257).astype("uint8")
            args = [cv2.IMWRITE_JPEG_QUALITY, 95]
        if not cv2.imwrite(fn_out, im, args):
            raise RuntimeError(f"stack-shinestacker: can't write {fn_out}")
