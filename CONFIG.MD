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

## Stitching scans

Post-processing stitches a scan with the engines selected when it was taken. To stitch it later, or again: Panorama => Stitching, or

    utils/stitch.py list
    utils/stitch.py run [--engine fiji|xystitch-local|xystitch-remote] [--again] [--now|--queue] SCAN...
    utils/stitch.py queue [--run]

`list` shows recent scans marked for stitching and the state of each engine. `run` uses the engines the scan was marked for unless given, local ones are run right away or left to Argus (`--queue`). `queue --run` runs what Argus still had queued

Results, log (`stitch.log`) and the state of each engine (`stitch.json`) are in the scan directory. `<data dir>/stitch/` is only the queue of local stitches: nothing else is lost if it is deleted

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

    uv venv --python 3.12 ~/shinestacker
    uv pip install --python ~/shinestacker/bin/python shinestacker

`~/shinestacker` is found automatically, elsewhere:

    {
        "shinestacker": {
            "python": "/path/to/bin/python",
        }
    }

Restart Argus and select it: Panorama => Post-processing => Stack with. The choice is saved with each scan. For a scan taken earlier:

    utils/process_scan.py --stacker shinestacker --no-lazy SCAN

Optional, in microscope.j5: the default until something is selected (more options: see `uscope/imagep/shinestacker.py`)

    ipp: {
        stack_plugin: "stack-shinestacker",
    }

## Tests and scripts

`PYUSCOPE_CONFIG=/path/to/file` is used instead of `~/.pyuscope`. The unit tests set it to a file that doesn't exist
