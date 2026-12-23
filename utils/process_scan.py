#!/usr/bin/env -S uv run
"""
Process scans: HDR, focus stacking, image corrections, overviews, and
stitching if asked to

process_scan.py SCAN...
process_scan.py             all scans that weren't processed yet
"""

from uscope import config
from uscope import stitch
from uscope.imagep.pipeline import process_dir
from uscope.util import add_bool_arg
import argparse
import json
import os


def unprocessed_scans():
    root = config.get_bc().get_scan_dir()
    ret = []
    for basename in sorted(os.listdir(root)):
        directory = os.path.join(root, basename)
        if not os.path.isdir(directory):
            continue
        if stitch.needs_processing(directory):
            ret.append(directory)
        else:
            print(f"{basename}: skip, already processed or not a scan")
    return ret


def main():
    parser = argparse.ArgumentParser(
        description="Process scans: HDR, stacking, corrections, stitching")
    add_bool_arg(parser, "--verbose", default=True)
    add_bool_arg(parser, "--fix", default=False)
    add_bool_arg(parser,
                 "--lazy",
                 default=True,
                 help="Only process unprocessed files")
    add_bool_arg(
        parser,
        "--best-effort",
        default=True,
        help="Best effort in lieu of crashing on error (ex: stack failure)")
    add_bool_arg(parser, "--quick-pano", default=None, help="")
    add_bool_arg(parser,
                 "--fiji-stitch",
                 default=None,
                 help="Also stitch locally with Fiji (see fiji_stitch.py)")
    parser.add_argument(
        "--xystitch",
        choices=("local", "remote", "off"),
        help="Also stitch with xystitch here or on the stitch server")
    parser.add_argument(
        "--stacker",
        choices=("enfuse", "shinestacker"),
        help="Focus stacking program (default: as chosen for the scan). "
        "--no-lazy to redo stacks")
    parser.add_argument("--threads", default=None, type=int)
    parser.add_argument("--ewf")
    parser.add_argument("--microscope")
    parser.add_argument("--json", help="Processing options")
    parser.add_argument("dirs_in", nargs="*", metavar="SCAN")
    args = parser.parse_args()

    j = {}
    if args.json:
        j = json.loads(args.json)
    if args.quick_pano is not None:
        j["write_quick_pano"] = args.quick_pano
    if args.fiji_stitch is not None:
        j["fiji_stitch"] = args.fiji_stitch
    if args.xystitch is not None:
        j["xystitch"] = None if args.xystitch == "off" else args.xystitch
    if args.stacker is not None:
        j["stack_plugin"] = "stack-" + args.stacker

    for directory in args.dirs_in or unprocessed_scans():
        print("*" * 78)
        print(directory)
        print("*" * 78)
        process_dir(directory,
                    microscope_name=args.microscope,
                    ewf=args.ewf,
                    fix=args.fix,
                    best_effort=args.best_effort,
                    lazy=args.lazy,
                    nthreads=args.threads,
                    configj=j,
                    verbose=args.verbose)


if __name__ == "__main__":
    main()
