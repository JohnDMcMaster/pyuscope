"""
utils/stitch.py, also used by Argus to launch stitches: every stitch engine,
see uscope/stitch.py
"""

from uscope import config
from uscope import stitch
from uscope import stitch_queue
import os
import sys
import time
import traceback


def format_status(status):
    ret = status["state"]
    if status["elapsed"] is not None:
        ret += " in " + stitch_queue.format_elapsed(status["elapsed"])
    if status["time"] is not None:
        ret += time.strftime(" (%Y-%m-%d %H:%M)",
                             time.localtime(status["time"]))
    detail = status["error"] or status["output"]
    if detail:
        ret += ": " + " ".join(detail.split())
    return ret


def print_scan(scan):
    print(scan["scan_dir"] + (" (aborted scan)" if scan["aborted"] else ""))
    for name, status in scan["engines"].items():
        print(f"  {name}: {format_status(status)}")
    if not scan["engines"]:
        print("  not marked for stitching")


def cmd_list(args):
    lister = stitch.ScanLister(config.get_bc().get_scan_dir())
    if args.scans:
        for scan_dir in args.scans:
            print_scan(lister.scan(os.path.abspath(scan_dir)))
        return 0
    scans = lister.scans(limit=args.limit, unmarked=args.all)
    for scan in scans:
        print_scan(scan)
    if not scans:
        print(f"No scans marked for stitching in {lister.scan_root}")
    return 0


def cmd_engines(_args):
    for info in stitch.engine_info():
        kind = "this computer" if info["local"] else "remote"
        if info["uploads"]:
            kind += ", uploads the images"
        print("%-16s %-20s %s: %s" %
              (info["name"], info["title"], kind,
               "not available, " +
               info["unavailable"] if info["unavailable"] else "ok"))
    return 0


def run_scan(scan_dir, args, queue_dir):
    """Returns False if something failed"""
    names = args.engine or stitch.marked_engines(scan_dir)
    if not names:
        print(f"{scan_dir}: not marked for stitching, use --engine")
        return False
    # Argus did both before marking them as pending
    ok, refused = stitch.check(scan_dir,
                               names,
                               busy=False if args.checked else None)
    for name, why in refused:
        print(f"Not stitching {stitch.describe(scan_dir, name)}: {why}")
    ret = not refused
    if not args.checked and not args.again:
        status = stitch.scan_status(scan_dir)
        for name in list(ok):
            if name in status and status[name]["state"] in ("done",
                                                            "submitted"):
                print(
                    f"{stitch.describe(scan_dir, name)}: already {status[name]['state']}, use --again to replace it"
                )
                ok.remove(name)
    if not ok:
        return ret

    if stitch.needs_processing(scan_dir):
        stitch.mark_pending(scan_dir, ok)
        try:
            scan_dir = stitch.process_scan(scan_dir, nthreads=args.threads)
        except Exception as e:
            stitch.clear_pending(scan_dir, error=f"post-processing: {e}")
            raise

    for name in ok:
        engine = stitch.get_engine(name)
        what = stitch.describe(scan_dir, name)
        try:
            if engine.local and args.queue:
                stitch_queue.queue_add(
                    queue_dir, stitch_queue.make_job(name,
                                                     scan_dir,
                                                     lazy=False))
                print(f"Queued {what}: runs in Argus or with "
                      f"{stitch_queue.RERUN_CLI}")
            elif engine.local:
                os.makedirs(queue_dir, exist_ok=True)
                stitch.mark_pending(scan_dir, [name])
                with stitch_queue.queue_lock(queue_dir):
                    output = stitch.run(engine, None, scan_dir, lazy=False)
                print(f"Finished {what}: {output}")
            else:
                stitch.run(engine, None, scan_dir, lazy=False)
                print(f"Submitted {what}")
        except Exception as e:
            traceback.print_exc()
            print(f"ERROR: {what}: {e}")
            ret = False
    return ret


def cmd_run(args):
    queue_dir = stitch_queue.default_queue_dir()
    if not args.queue:
        stitch_queue.low_priority()
    failed = []
    for scan_dir in args.scans:
        scan_dir = os.path.abspath(scan_dir)
        try:
            ok = run_scan(scan_dir, args, queue_dir)
        except Exception as e:
            traceback.print_exc()
            print(f"ERROR: {scan_dir}: {e}")
            ok = False
        if not ok:
            failed.append(scan_dir)
    if failed and len(args.scans) > 1:
        print("Failed: " + ", ".join(failed))
    return stitch_queue.EXIT_FAILED if failed else 0


def cmd_queue(args):
    queue_dir = stitch_queue.default_queue_dir()
    jobs = stitch_queue.queue_jobs(queue_dir)
    if not jobs:
        print("Nothing queued")
    if not args.run:
        for _fn, job in jobs:
            status = stitch.get_engine(job["engine"]).status(job["scan_dir"])
            state = status["state"] if status else "queued"
            print(f"{state}: {stitch_queue.describe(job)}: {job['scan_dir']}")
        return 0
    stitch_queue.low_priority()
    ret = 0
    for fn, _job in jobs:
        # EXIT_GONE: Argus was faster
        if stitch_queue.run_queued(fn) == stitch_queue.EXIT_FAILED:
            ret = stitch_queue.EXIT_FAILED
    return ret


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description="Stitch scans with any of the stitch engines")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p = subparsers.add_parser(
        "list", help="Scans marked for stitching and the state of each engine")
    p.add_argument("--all",
                   action="store_true",
                   help="Also scans not marked for stitching")
    p.add_argument("--limit",
                   type=int,
                   default=50,
                   help="Most recent scans to show")
    p.add_argument("scans",
                   nargs="*",
                   help="Scan directories (default: the scan data directory)")
    p.set_defaults(func=cmd_list)

    p = subparsers.add_parser(
        "engines", help="Stitch engines and whether they can be used here")
    p.set_defaults(func=cmd_engines)

    p = subparsers.add_parser(
        "run",
        help="Stitch scans",
        description="Stitch scans. Post-processes them first if that wasn't "
        "done. Remote engines: returns once the scan is sent, Argus' xystitch "
        "tab downloads the result")
    p.add_argument(
        "--engine",
        action="append",
        choices=list(stitch.ENGINES),
        help="Can be repeated (default: what the scan was marked for)")
    p.add_argument("--again",
                   action="store_true",
                   help="Replace previous results")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--now",
                       dest="queue",
                       action="store_false",
                       help="Run local stitches here (default)")
    group.add_argument("--queue",
                       dest="queue",
                       action="store_true",
                       help="Leave local stitches to Argus")
    p.add_argument("--threads", type=int, help="For post-processing")
    p.add_argument("--checked", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("scans", nargs="+", metavar="SCAN", help="Scan directory")
    p.set_defaults(func=cmd_run, queue=False)

    p = subparsers.add_parser("queue", help="Show the queued local stitches")
    p.add_argument("--run",
                   action="store_true",
                   help="Run them here, ex: without Argus")
    p.set_defaults(func=cmd_queue)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
