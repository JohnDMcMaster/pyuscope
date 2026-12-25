# .pyuscope

Info on ~/.pyuscope file

## xystitch

Stitch scans with [xystitch](https://github.com/JohnDMcMaster/xystitch), selected per scan under Panorama => Post-processing => xystitch. Results go to `<scan>/xystitch/out/` (`out.jpg`, `out.pto`, `preview.jpg`, `xysolve.json`), the log to `<scan>/xystitch/log/stitch.log`

Local: runs `xy-job` here (needs xystitch, hugin and enblend). Found on PATH, or:

    {
        "xystitch": {
            "job_cli": "/home/me/xystitch/.venv/bin/xy-job",
        }
    }

Remote: sends the scan to an xystitch job server (`xy-server`, see xystitch remote.md). Needs the client in pyuscope's environment (`uv pip install /path/to/xystitch/client`). The server is what `xy-remote` uses (`~/.xyremote.json`, ex from `xy-remote login`), or:

    {
        "xystitch": {
            "remote_url": "http://192.168.1.10:8377",
            "remote_token": "xy_...",
        }
    }

With a server configured Argus has an xystitch tab: jobs and their progress, log, cancel / retry / delete. Results of scans sent from this machine are downloaded into the scan directory when done

Stitch options for both (see xystitch remote.md):

    {
        "xystitch": {
            "options": {"optimizer": "solver", "out_ext": ".jpg"},
        }
    }

## Processing and stitching scans

Use `utils/pprocess.py` for manual post-processing. Pass one or more scan directories. With no directory, the default command looks for unprocessed scans.

    utils/pprocess.py SCAN
    utils/pprocess.py --xystitch SCAN
    utils/pprocess.py --xystitch-remote SCAN
    utils/pprocess.py --no-stitch SCAN
    utils/pprocess.py --stitch-only SCAN
    utils/pprocess.py --force SCAN
    utils/pprocess.py --queue SCAN

The first command uses the settings saved at acquisition. Explicit options override saved settings. `--xystitch` runs locally. `--xystitch-remote` uploads to the configured server and returns after submission. A scan originally configured for remote stitching retains that setting unless overridden. Use `--no-stitch` to process images only. For plugins use `--engine NAME`.

Completed stages are reused. `--stitch-only` uses existing processed tiles and defaults to local xystitch when no engine was selected. Combine it with `--force` to replace the stitch without rebuilding the tiles. A normal invocation runs in the foreground, claims matching queued work and follows an active job. `--queue` defers the entire request until Argus or a queue drain runs it.

Local xystitch output streams to the terminal and stays in `SCAN/xystitch/log/stitch.log`. Use `--no-verbose` for stage summaries.

### Queue administration

    utils/stitch_queue.py list
    utils/stitch_queue.py engines
    utils/stitch_queue.py status
    utils/stitch_queue.py drain
    utils/stitch_queue.py cancel JOB
    utils/stitch_queue.py retry SCAN
    utils/stitch_queue.py clear

`list` shows recent scans and engine results. `status` shows queue IDs for `cancel`. `drain` runs the jobs currently queued. `retry` requeues failed work. `clear` removes all waiting jobs and leaves running work alone. Results, logs and `stitch.json` stay in the scan directory. Queue entries live under `<data dir>/stitch/`.

## Write local image viewer

    {
        "ipp": {
            "write_html_viewer": true,
            "write_summary_image": true,
        }
    }

## More script directories

    {
        "script_dirs":{
            "kitchen": "/home/labsmore/pyuscope-kitchen/script",
        },
    }

## Turn down system velocity / acceleration

This is useful if you have samples that aren't bolted down well

    {
        "systems": [
            {
                "microscope": "lip-x1",
                //Merged on top of microscope.j5: dicts merge, lists and values replace, null deletes
                "dconfig": {
                    //Keep motion config the same except this one key
                    "motion": {
                        //Half max velocity, half max acceleration
                        "damper": 0.5
                    },
                }
            }
        ]
    }

## Custom joystick configuration

    {
        "joysticks": [
            {
                "guid": "030032a18e060000ca00000011010000",
                "dconfig": {
                    "axis_move_z": {
                        "args": {
                            "id": 2,
                        },
                        "threshold": 0.1,
                        "scalar": 1.0
                    }
                }
            }
        ]
    }

Your own engines: `<script dir>/stitch_engines/*.py`, see `examples/stitch_engines/`

## Focus stacking

Stacks are merged with enfuse. [ShineStacker](https://github.com/lucalista/shinestacker) can be used instead, installed in its own environment (over 1 GB):

    ./install_shinestacker.sh

This installs to `/opt/shinestacker`, which is found automatically. Installed elsewhere:

    {
        "shinestacker": {
            "python": "/path/to/bin/python",
        }
    }

Restart Argus and select it: Imager => Stacking => Stack with. Snapshots and scans both use it, and it's saved with each scan. For a scan taken earlier:

    utils/pprocess.py --stacker shinestacker --no-lazy SCAN

Optional, in microscope.j5: the default until something is selected (more options: see `uscope/imagep/shinestacker.py`)

    ipp: {
        stack_plugin: "stack-shinestacker",
    }

## Tests and scripts

`PYUSCOPE_CONFIG=/path/to/file` is used instead of `~/.pyuscope`. The unit tests set it to a file that doesn't exist
