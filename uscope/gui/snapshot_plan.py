"""Describe the next Argus snapshot using cached settings, without capturing.

This is a preflight view. Calibration files are not decoded and a plugin's
runtime success is not known until the frame has passed through it.
"""
from dataclasses import dataclass
import os

from uscope.cal.store import scope_matches
from uscope.imagep.plugins import get_plugin_ctors
from uscope.imagep.snapshot import (CaptureModifiers, COMPOSITE_EXTENSION,
                                    color_gains, frame_plan, scalebar_height)
from uscope.imager import pixel_format
from uscope.imager.crop import transform_wh


@dataclass(frozen=True)
class Stage:
    key: str
    group: str
    name: str
    value: str
    detail: str
    source: str
    state: str = "Planned"


@dataclass(frozen=True)
class SnapshotPlan:
    context: str
    stages: tuple
    summary: str
    output: str


def dimensions(wh):
    return "%u × %u" % tuple(wh)


def illumination_stage(usc, group, enabled):
    imager = usc.imager
    source = imager.illumination_source() if enabled else None
    if source:
        filename, key, dark_off = source
        dark = key == "imager.dark"
        return Stage(
            "flat", group, "Dark frame" if dark else "Flat field",
            "Dark only" if dark else "Calibrated",
            "Correct each frame before scaling. " +
            ("Dark subtraction disabled. " if dark_off else "") +
            "Table compatibility is checked at capture.",
            key + "  ·  " + os.path.basename(filename))
    if enabled:
        return Stage(
            "flat", group, "Flat field", "File missing",
            "A matching calibration is configured but its file is unavailable.",
            "Calibration store", "Warning")

    # Show a near match only for the same objective and pixel format. A
    # calibration for an unrelated lens is not evidence of a size mismatch.
    store = usc.microscope.cal_store
    if store:
        scope = imager._illumination_scope()
        for entry in store.entries(include_disabled=False):
            if entry.key != "imager.illumination" or not entry.scope.get("wh"):
                continue
            other = dict(entry.scope)
            size = other.pop("wh")
            if scope_matches(other, scope) and tuple(size) != imager.raw_wh():
                return Stage(
                    "flat", group, "Flat field", "Size mismatch",
                    "Calibration %s does not match camera %s. Matching uses the size before cropping."
                    % (dimensions(size), dimensions(imager.raw_wh())),
                    entry.key, "Skipped")
    return Stage(
        "flat", group, "Flat field", "Off",
        "No enabled flat field or dark frame matches this camera mode and objective.",
        "Calibration store", "Inactive")


def merge_steps(modifiers):
    """DirCSIP combines the innermost capture loop first."""
    repeats = (modifiers.stabilization or {}).get("n", 1)
    exposures = (modifiers.hdr or {}).get("properties_list", [])
    planes = (modifiers.stacker or {}).get("number", 1)
    total = repeats * (len(exposures) or 1) * planes
    if total < 1:
        raise ValueError("Invalid frame count")
    remaining = total
    steps = []
    for key, title, settings, count, description in [
        ("stabilize", "Stabilization", modifiers.stabilization, repeats,
         "Median of %u repeated captures at each exposure and focus position."
         % repeats),
        ("hdr", "HDR", modifiers.hdr, len(exposures),
         "Fuse exposures at each focus position. Exposure times (µs): " +
         ", ".join(str(next(iter(x.values()))) for x in exposures)),
        ("stack", "Stacking", modifiers.stacker, planes,
         "Combine %u focus planes into one image." % planes),
    ]:
        active = settings is not None
        if active and not count:
            raise ValueError("Empty " + title + " capture settings")
        if key == "stack" and active and "distance" in settings:
            description += " Z range %g mm." % settings["distance"]
        after = remaining // count if active else remaining
        name = {
            "stack": "Focus stack",
            "stabilize": "Stabilize"
        }.get(key, title)
        steps.append(
            Stage(key, "Combine", name,
                  "%u → %u" % (remaining, after) if active else "Off",
                  description if active else title + " is disabled.",
                  "Imager → " + title, "Planned" if active else "Inactive"))
        remaining = after
    return total, steps


def build_plan(ac):
    widget = ac.snapshot_widget
    ext = widget.save_extension()
    # Do not call snapshot_fn(): no timestamp, filesystem name lookup or
    # directory creation is needed to inspect the requested output format.
    options = widget.snapshot_options("…_" + widget.job_name_le.text() + ext)
    modifiers = CaptureModifiers.from_session(ac)
    return describe_snapshot(ac.usc, ac.objective_config(), modifiers, options)


def describe_snapshot(usc, objective, modifiers, options):
    imager = usc.imager
    fmt = imager.active_format()
    multi = modifiers.composite
    frames, merges = merge_steps(modifiers)
    jpeg = options["save_filename"].lower().endswith(".jpg")
    raw = not jpeg and not multi and pixel_format.is_raw(fmt)
    native_rgb = not jpeg and not multi and fmt == "ARGB64"
    group = "Per frame × %u" % frames if multi else "Per frame"
    stages = []
    add = stages.append
    warnings = []
    gains_error = None
    try:
        gains = color_gains(imager)
    except ValueError as e:
        gains, gains_error = None, str(e)
    plan = frame_plan(usc, {} if multi else options, gains)
    raw_wh = imager.raw_wh()
    cropped = imager.cropped_wh()
    flip = imager.frames_flip_method()
    wh = imager.final_wh()
    scale = options["scale_factor"]
    add(
        Stage(
            "camera", "Capture", "Camera", dimensions(raw_wh),
            "%s · %s · %u frame%s" % (imager.source(), pixel_format.label(fmt),
                                      frames, "" if frames == 1 else "s"),
            "Camera resolution / Video → Capture format"))
    crop = imager.crop_tblr()
    add(
        Stage(
            "crop", "Capture", "Crop",
            dimensions(cropped) if crop else "Off",
            ("Remove {left} px left, {right} px right, {top} px top and {bottom} px bottom."
             .format(**crop) if crop else "The full camera frame is used."),
            "Imager → Advanced → Enable camera ROI",
            "Planned" if crop else "Inactive"))
    if flip and flip != "none":
        add(
            Stage("flip", "Capture", "Orientation", str(flip),
                  "The incoming frame already has this transform.",
                  "GStreamer · imager.videoflip_method"))
    add(illumination_stage(usc, group, plan.flat_field))
    add(
        Stage(
            "scale", group, "Scale %g×" % scale, dimensions(wh),
            "%s → %s using nearest neighbor.%s" %
            (dimensions(cropped), dimensions(wh),
             " Raw TIFF keeps the unscaled pixels." if raw else ""),
            "imager.scalar", "Preview only" if raw and scale != 1 else
            ("Planned" if scale != 1 else "Inactive")))
    if not flip and imager.videoflip_method():
        add(
            Stage("flip", group, "Orientation", imager.videoflip_method(),
                  "Applied after scaling by the snapshot processor.",
                  "imager.videoflip_method"))

    def plugin(key, section, name, source):
        nonlocal wh
        if name == "annotate-scalebar":
            width, height = wh
            band = scalebar_height(height)
            wh = width, height + band
            calibrated = float(objective.get("um_per_pixel") or 0) > 0
            add(
                Stage(
                    key, section, "Scalebar", "+%u px" % band,
                    "Append a band below the image. %s" %
                    ("Scale %g µm/px." %
                     float(objective["um_per_pixel"]) if calibrated else
                     "The label will say “Missing calibration”."), source,
                    "Preview only" if raw else
                    ("Planned" if calibrated else "Warning")))
            return
        detail = "Run %s." % name
        state = "Planned"
        ctor = get_plugin_ctors().get(name)
        if ctor is None:
            detail = "Unknown processing plugin: " + name
            warnings.append(detail)
            state = "Warning"
        elif native_rgb and "rgb" not in ctor.native_kinds:
            detail = "This plugin cannot process native RGB pixels."
            warnings.append("Native TIFF cannot be saved with %s." % name)
            state = "Warning"
        elif raw and "raw" not in ctor.native_kinds:
            state = "Preview only"
            detail = "This plugin leaves the raw sensor pixels unchanged."
        add(Stage(key, section, name, "Plugin", detail, source, state))

    for i, name in enumerate(plan.corrections):
        plugin("config:%u:%s" % (i, name), group, name,
               "ipp.snapshot_correction")
    if not plan.corrections:
        add(
            Stage("plugins", group, "Corrections", "None",
                  "No additional correction plugins are configured.",
                  "ipp.snapshot_correction", "Inactive"))
    if "correct-wb" not in plan.corrections:
        detail = gains_error or "No software color adjustment is needed."
        if plan.auto_gains:
            detail = "Effective RGB multipliers: %.4g, %.4g, %.4g." % tuple(
                plan.auto_gains)
            if raw:
                detail += " Raw TIFF only receives scalar gain."
        add(
            Stage(
                "color", group, "WB / gain",
                "RGB gains" if plan.auto_gains else
                ("Invalid" if gains_error else "Unity"), detail,
                "imager.white_balance · imager.software_gain",
                "Planned" if plan.auto_gains else
                ("Skipped" if gains_error else "Inactive")))

    if multi:
        temp_format = "JPEG" if COMPOSITE_EXTENSION == ".jpg" else "TIFF"
        add(
            Stage("temp", group, "Temp. " + temp_format, "%u files" % frames,
                  "Processed frames are saved as lossy JPEGs before merging.",
                  "Composite capture", "Warning" if not jpeg else "Planned"))
        for i, entry in enumerate(usc.ipp.pipeline_first()):
            plugin("first:%u" % i, group, entry["plugin"],
                   "ipp.pipeline_first")
    stages.extend(merges)
    requests = options.get("plugins", ()) if multi else plan.request
    for name in requests:
        plugin(
            "request:" + name, "Output", name, "Snapshots → Add scalebar"
            if name == "annotate-scalebar" else "Snapshot request")
    if "annotate-scalebar" not in requests and "annotate-scalebar" not in plan.corrections:
        add(
            Stage("request:annotate-scalebar", "Output", "Scalebar", "Off",
                  "No scalebar requested.", "Snapshots → Add scalebar",
                  "Inactive"))
    if options.get("qr_regex"):
        add(
            Stage(
                "qr", "Output", "QR suffix",
                "Check path" if multi else "If matched",
                "A QR match can rename the temporary directory before the composite is loaded."
                if multi else
                "Append the first matching QR code to the filename.",
                "qr_regex", "Warning" if multi else "Planned"))

    size = dimensions(transform_wh(cropped, flip) if raw else wh)
    if jpeg:
        label = "JPEG"
        value = "Quality %u" % options["save_quality"]
    else:
        label = "TIFF"
        value = pixel_format.label(fmt) if not multi else "8-bit RGB"
        if multi:
            warnings.append(
                "The composite uses JPEG intermediates. TIFF cannot restore native depth."
            )
        if raw:
            warnings.append(
                "Raw TIFF keeps sensor samples. Preview edits can differ.")
    add(
        Stage(
            "save", "Output", "Save " + label, value, " ".join(
                ["%s · %s · %s px." %
                 (options["save_filename"], value, size)] + warnings),
            "Snapshots → File name", "Warning" if warnings else "Planned"))
    return SnapshotPlan(
        "%s  ·  %s  ·  %s" %
        (usc.microscope.name, objective.get(
            "name", "No objective"), "Composite" if multi else "Single frame"),
        tuple(stages),
        "%u frame%s → 1 file" % (frames, "" if frames == 1 else "s"),
        "%s  ·  %s px" % (label, size))
