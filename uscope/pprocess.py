"""Shared entry point for manual processing and Argus scan processing."""

import argparse
import json
import os
import sys
import traceback

from uscope import config, stitch, stitch_queue
from uscope.util import add_bool_arg, utcnow


def unprocessed_scans():
    root = config.get_bc().get_scan_dir()
    for name in sorted(os.listdir(root)):
        directory = os.path.join(root, name)
        if stitch.needs_processing(directory):
            yield directory


def parser():
    p = argparse.ArgumentParser(
        description="Process scans using their saved settings. Run here by "
        "default, including matching queued jobs. Skip completed work.")
    p.add_argument("--verbose", action="store_true", default=True,
                   help="Stream full local xystitch output (default)")
    p.add_argument("--no-verbose", dest="verbose", action="store_false",
                   help="Show stage summaries instead of full xystitch output")
    add_bool_arg(p, "--fix", default=False)
    p.add_argument("--lazy", action="store_true", default=True, help=argparse.SUPPRESS)
    p.add_argument("--no-lazy", dest="lazy", action="store_false",
                   help="Alias for --force")
    add_bool_arg(p, "--best-effort", default=True)
    add_bool_arg(p, "--quick-pano", default=None)
    add_bool_arg(p, "--fiji-stitch", default=None)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--xystitch", dest="xy", action="store_const",
                      const="local", help="Stitch on this computer")
    mode.add_argument("--xystitch-remote", dest="xy", action="store_const",
                      const="remote", help="Upload to the configured server")
    mode.add_argument("--no-xystitch", dest="xy", action="store_const",
                      const="off", help="Disable xystitch")
    p.add_argument("--engine", action="append", choices=list(stitch.ENGINES),
                   help="Use exactly these stitch engines (repeatable)")
    stages = p.add_mutually_exclusive_group()
    stages.add_argument("--no-stitch", action="store_true",
                        help="Process images without stitching")
    stages.add_argument("--stitch-only", action="store_true",
                        help="Use existing tiles, default to local xystitch if unmarked")
    p.add_argument("--force", action="store_true",
                   help="Redo selected stages even if complete")
    p.add_argument("--queue", action="store_true",
                   help="Schedule the whole request for Argus or queue drain")
    p.add_argument("--stacker", choices=("enfuse", "shinestacker"))
    p.add_argument("--threads", type=int)
    p.add_argument("--ewf")
    p.add_argument("--microscope")
    p.add_argument("--json", help="Processing settings overriding the scan")
    p.add_argument("scans", nargs="*", metavar="SCAN",
                   help="Scan directories (default: unprocessed scans)")
    return p


def request(directory, args):
    """Resolve settings separately for each scan. Never inherit a queue path."""
    ipp = dict(stitch.scan_ippj(stitch.read_uscan(directory)))
    # stackers.scan_stacker also understands points-stacker.plugin, which
    # takes precedence over the old acquisition-time ipp.stack_plugin.
    ipp.pop("stack_plugin", None)
    overrides = json.loads(args.json) if args.json else {}
    ipp.update(overrides)
    if args.quick_pano is not None:
        ipp["write_quick_pano"] = args.quick_pano
    if args.stacker:
        ipp["stack_plugin"] = "stack-" + args.stacker
    if args.fiji_stitch is not None:
        ipp["fiji_stitch"] = args.fiji_stitch
    if args.xy:
        ipp["xystitch"] = None if args.xy == "off" else args.xy
    engines = [] if args.no_stitch else (args.engine or stitch.requested_engines(ipp))
    if args.stitch_only and not engines and not args.xy:
        engines = ["xystitch-local"]
    # Engine selection is explicit below, including an empty selection.
    ipp.pop("stitch_queue", None)
    return dict(ipp=ipp, engines=list(dict.fromkeys(engines)),
                stitch_only=args.stitch_only,
                redo=args.force or not args.lazy,
                refresh=bool(args.quick_pano is not None or args.fix or
                             args.stacker or args.json),
                options=dict(nthreads=args.threads, microscope_name=args.microscope,
                             ewf=args.ewf, fix=args.fix, best_effort=args.best_effort,
                             verbose=args.verbose),
                queue_dir=overrides.get("stitch_queue"))


def execute(directory, plan, log=print, job=None):
    """Publish ownership for Argus and for other foreground invocations."""
    started = stitch.now()
    stitch.record(directory, "processing", "running", started=started, job=job)
    try:
        directory = execute_stages(directory, plan, log)
    except Exception as error:
        stitch.record(directory, "processing", "failed", started=started,
                      ended=stitch.now(), error=str(error), plan=plan)
        raise
    stitch.record(directory, "processing", "done", started=started, ended=stitch.now())
    return directory


def execute_stages(directory, plan, log):
    """Run under the scan lock. Argus can defer just the local stitches."""
    names = plan["engines"]
    redo = plan["redo"]
    marker = os.path.join(directory, "processing.json")
    process = not plan["stitch_only"] and (
        redo or plan["refresh"] or not os.path.isfile(marker))
    todo = []
    for name in names:
        engine = stitch.get_engine(name)
        status = engine.status(directory)
        if not redo and status and (status["state"] == "submitted" or
                                     (status["state"] == "done" and status["output"])):
            log(f"{engine.title}: {status['state']} {status['output'] or ''}")
        else:
            todo.append(name)
    ok, refused = stitch.check(directory, todo, busy=False)
    if refused:
        raise ValueError(", ".join(f"{name}: {why}" for name, why in refused))
    if process:
        from uscope.imagep.pipeline import process_dir
        ipp = dict(plan["ipp"], stitch_queue=plan["queue_dir"])
        directory = process_dir(directory, configj=ipp, lazy=not redo,
                                engines=ok, **plan["options"])
    else:
        log("Using existing processed images")
        for name in ok:
            engine = stitch.get_engine(name)
            if plan["queue_dir"] and engine.local:
                stitch_queue.queue_add(plan["queue_dir"], stitch_queue.make_job(
                    name, directory, lazy=not redo))
            else:
                log(f"Starting {engine.title}")
                stitch.run(engine, None, directory, lazy=not redo, log=log,
                           verbose=plan["options"]["verbose"])
    for name in ok:
        status = stitch.get_engine(name).status(directory)
        if status:
            log(f"{name}: {status['state']} {status['output'] or status['error'] or ''}")
            if status["state"] == "failed":
                raise RuntimeError(f"{name}: {status['error']}")
    return directory


def process_job(directory, plan):
    return dict(type="process", engine="processing", scan_dir=directory,
                name=stitch.scan_name(directory), plan=plan,
                queued=utcnow().isoformat())


def claim(directory, jobs, plan, args):
    """Run only this scan's jobs. A bare SCAN preserves their original options."""
    if args.queue:
        print("Already queued")
        return True
    if args.no_stitch or (not plan["engines"] and
                          (args.xy == "off" or args.fiji_stitch is False)):
        if any(job["type"] == "process" for _, job in jobs):
            raise ValueError("Processing already queued. Cancel it before changing stages.")
        print("Leaving queued stitches untouched")
        execute(directory, plan)
        return True

    specified = args.xy or args.engine or args.fiji_stitch is not None
    selected = [(fn, job) for fn, job in jobs
                if job["type"] == "process" or not specified or
                job["engine"] in plan["engines"]]
    if not selected:
        raise ValueError("A different engine is queued. Cancel it before changing engines.")
    success = True
    for fn, job in selected:
        print(f"Claiming queued job {stitch_queue.describe(job)}", flush=True)
        if job["type"] == "process":
            saved = job["plan"]
            # Apply explicit overrides without dropping a previously requested
            # engine or suddenly enabling an upload from the acquisition settings.
            if not specified:
                plan["engines"] = saved["engines"]
            if not plan["refresh"]:
                plan["ipp"] = saved["ipp"]
            plan["redo"] |= saved["redo"]
            plan["refresh"] |= saved["refresh"]
            plan["stitch_only"] |= saved["stitch_only"]
            plan["options"] = {k: v if v is not None else saved["options"][k]
                               for k, v in plan["options"].items()}
            job = process_job(directory, plan)
        elif plan["redo"] or plan["refresh"]:
            job = process_job(directory, dict(plan, engines=[job["engine"]]))
        if stitch_queue.run_job(fn, job, verbose=args.verbose) != 0:
            success = False
    return success


def run_scan(directory, args):
    directory = os.path.abspath(directory)
    if not os.path.isdir(directory):
        raise ValueError(f"Not a scan directory: {directory}")
    print(directory, flush=True)
    plan = request(directory, args)
    queue = plan["queue_dir"] or stitch_queue.default_queue_dir()
    # Argus marks a scan pending before launching its own child process.
    owner = os.environ.get("PYUSCOPE_PROCESS_OWNER")
    if stitch_queue.running(directory, pending_owner=owner):
        return stitch_queue.follow(directory, verbose=args.verbose)
    with stitch_queue.processing_lock(directory, verbose=args.verbose) as followed:
        jobs = [(fn, job) for fn, job in stitch_queue.queue_jobs(queue)
                if os.path.realpath(job["scan_dir"]) == os.path.realpath(directory)]
        if jobs:
            return claim(directory, jobs, plan, args)
        if followed:
            return stitch_queue.follow_result(directory)
        if args.queue:
            fn = stitch_queue.queue_add(queue, process_job(directory, plan))
            print(f"Queued {os.path.basename(fn)}")
            return True
        execute(directory, plan)
        return True


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    if args.no_stitch and (args.engine or args.xy in ("local", "remote")
                           or args.fiji_stitch):
        p.error("--no-stitch conflicts with a selected stitch engine")
    if args.stitch_only and args.xy == "off" and not args.fiji_stitch:
        p.error("choose a stitch engine for --stitch-only")
    if args.engine and (args.xy or args.fiji_stitch is not None):
        p.error("choose --engine or individual stitch flags")
    if (args.xy == "local" and args.scans and
            args.scans[0] in ("local", "remote", "off") and
            not os.path.isdir(args.scans[0])):
        p.error("use --xystitch SCAN, --xystitch-remote SCAN or --no-xystitch SCAN")
    if not args.scans and (args.xy == "remote" or args.engine or
                           args.force or not args.lazy):
        p.error("give a SCAN directory for these options")
    failed = False
    for directory in args.scans or unprocessed_scans():
        try:
            if not run_scan(directory, args):
                failed = True
        except Exception as exc:
            if args.verbose and not isinstance(exc, (ValueError, RuntimeError)):
                traceback.print_exc()
            print(f"Error processing {directory}: {exc}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
