"""
Focus stack with ShineStacker (https://github.com/lucalista/shinestacker)

Run by the Python that has shinestacker installed, not pyuscope's: must not
import anything of pyuscope. See uscope/imagep/shinestacker.py

shinestacker_worker.py '{"images": [...], "output": "x.tif", "work": dir,
    "algorithm": "pyramid", "align": true, "balance": false, "options": {}}'
"""

import json
import os
import shutil
import sys


def main():
    params = json.loads(sys.argv[1])
    from shinestacker.algorithms.align import AlignFrames
    from shinestacker.algorithms.balance import BalanceFrames
    from shinestacker.algorithms.depth_map import DepthMapStack
    from shinestacker.algorithms.pyramid import PyramidStack
    from shinestacker.algorithms.stack import FocusStack
    from shinestacker.algorithms.stack_framework import CombinedActions, StackJob

    algorithm = {
        "pyramid": PyramidStack,
        "depth-map": DepthMapStack
    }[params["algorithm"]](**params.get("options", {}))
    work = params["work"]
    src = os.path.join(work, "src")
    os.mkdir(src)
    for i, fn in enumerate(params["images"]):
        # In stack order whatever the names were
        ext = os.path.splitext(fn)[1]
        os.symlink(os.path.abspath(fn), os.path.join(src, "f%04u%s" % (i, ext)))
    job = StackJob("job", work, input_path="src")
    corrections = []
    if params.get("align"):
        corrections.append(AlignFrames())
    if params.get("balance"):
        corrections.append(BalanceFrames())
    if corrections:
        job.add_action(CombinedActions("aligned", corrections))
    job.add_action(FocusStack("stacked", algorithm))
    if job.run() is False:
        sys.exit("shinestacker: job failed")
    out = os.path.join(work, "stacked")
    outputs = [fn for fn in os.listdir(out) if not fn.startswith(".")]
    if len(outputs) != 1:
        sys.exit("shinestacker: expected one output, have %s" % outputs)
    shutil.copy(os.path.join(out, outputs[0]), params["output"])


if __name__ == "__main__":
    main()
