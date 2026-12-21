# .pyuscope

Info on ~/.pyuscope file

## CloudStitch

Please email support@labsmore.com for credentials

    {
        "labsmore_stitch": {
            "aws_access_key": "XXX",
            "aws_secret_key": "XXX",
            "aws_id_key": "XXX",
            "notification_email": "you@example.com",
            //Optional / experimental
            //"use_xyfstitch": true,
        }
    }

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

