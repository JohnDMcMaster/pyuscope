"""Administration of the shared scan processing and stitching queue."""

from uscope import config
from uscope import stitch
from uscope import stitch_queue
import os
import sys
import time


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


def cmd_queue(args):
    queue_dir = stitch_queue.default_queue_dir()
    jobs = stitch_queue.queue_jobs(queue_dir)
    if not jobs:
        print("Nothing queued")
    if not args.run:
        for fn, job in jobs:
            status = stitch.scan_status(job["scan_dir"]).get(job["engine"])
            state = status["state"] if status else "queued"
            print(f"{os.path.basename(fn)}  {state}: {stitch_queue.describe(job)}: "
                  f"{job['scan_dir']}")
        return 0
    stitch_queue.low_priority()
    ret = 0
    for fn, _job in jobs:
        # EXIT_GONE: Argus was faster
        if stitch_queue.run_queued(fn, verbose=True) == stitch_queue.EXIT_FAILED:
            ret = stitch_queue.EXIT_FAILED
    return ret


def cmd_cancel(args):
    directory = stitch_queue.default_queue_dir()
    manager = stitch_queue.LocalStitchThread(directory)
    found = False
    for fn, job in stitch_queue.queue_jobs(directory):
        if args.job is not None and os.path.basename(fn) != args.job:
            continue
        found = True
        if not manager.cancel(fn):
            print(f"Keeping active or claimed job: {stitch_queue.describe(job)}")
            if args.job:
                return 1
    if args.job and not found:
        print(f"Unknown job: {args.job}")
        return 1
    return 0


def cmd_retry(args):
    """Requeue failed work without repeating successful stages."""
    from uscope.pprocess import process_job
    directory = os.path.abspath(args.scan)
    if not os.path.isdir(directory):
        print(f"Missing scan: {directory}")
        return 1
    queue = stitch_queue.default_queue_dir()
    with stitch_queue.processing_lock(directory):
        if stitch.active(directory):
            print("Already active or queued")
            return 1
        record = stitch.read_record(directory)
        failed = record.get("processing", {})
        if failed.get("state") == "failed" and failed.get("plan"):
            jobs = [process_job(directory, failed["plan"])]
        else:
            jobs = [stitch_queue.make_job(name, directory, lazy=False)
                    for name, status in stitch.scan_status(directory).items()
                    if status["state"] == "failed" and name in stitch.ENGINES
                    and stitch.get_engine(name).local]
        if not jobs:
            print("No failed local jobs to retry")
            return 1
        for job in jobs:
            print("Queued", stitch_queue.queue_add(queue, job))
    return 0


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description="Manage stitch jobs and the local queue")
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

    p = subparsers.add_parser("status", aliases=["queue"],
                              help="Show queued jobs and IDs")
    p.add_argument("--run", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_queue)
    p = subparsers.add_parser("drain", help="Execute queued work here")
    p.set_defaults(func=cmd_queue, run=True)
    p = subparsers.add_parser("cancel", help="Remove a waiting job by ID")
    p.add_argument("job", metavar="JOB")
    p.set_defaults(func=cmd_cancel)
    p = subparsers.add_parser("clear", help="Remove all waiting jobs")
    p.set_defaults(func=cmd_cancel, job=None)
    p = subparsers.add_parser("retry", help="Requeue failed jobs for a scan")
    p.add_argument("scan", metavar="SCAN")
    p.set_defaults(func=cmd_retry)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
