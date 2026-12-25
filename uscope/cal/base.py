"""Calibration ABC, results, preflight checks."""

import os


class ScopeKind:
    UNIT = "unit"
    OBJECTIVE = "objective"
    OBJECTIVE_IMAGER = "objective_imager"
    # Sensor only (resolution, pixel format): independent of the optics
    IMAGER = "imager"


class Quality:
    QUICK = "quick"
    FULL = "full"


ALL_RESOLUTIONS = "all_resolutions"


class Check:
    def __init__(self, name, ok, hint="", blocking=True):
        self.name = name
        self.ok = bool(ok)
        self.hint = hint
        self.blocking = blocking

    def __repr__(self):
        return "Check(%s, ok=%s)" % (self.name, self.ok)


class CalOption:
    """
    A user selectable value for a calibration
    kind
        "bool": checkbox
        "text": free form string (line edit), ex: a note saved with the run
    """
    def __init__(self, key, label, default=False, tooltip="", kind="bool"):
        assert kind in ("bool", "text"), kind
        self.key = key
        self.label = label
        self.default = default
        self.tooltip = tooltip
        self.kind = kind


def note_option():
    return CalOption("note",
                     "Note",
                     "",
                     "Free form text saved with the run (dataset metadata), "
                     "ex: what was changed since the last run",
                     kind="text")


def all_resolutions_option():
    return CalOption(
        ALL_RESOLUTIONS, "All resolutions", False,
        "Run at every resolution the camera offers, each with its own "
        "calibration. The camera returns to the current one afterwards")


class Result:
    def __init__(self,
                 name,
                 values=None,
                 ok=True,
                 message="",
                 plots=None,
                 stats=None,
                 entries=None,
                 extra=None):
        self.name = name
        self.values = values or {}
        self.ok = bool(ok)
        self.message = message
        self.plots = plots or []  # list of image paths or matplotlib figs
        self.stats = stats or {}
        self.entries = entries or []  # CalEntry list ready to apply
        self.extra = extra or {}

    def applicable(self):
        """Has entries that passed. All resolutions: per resolution"""
        modes = self.extra.get("mode_results")
        if modes is not None:
            return any(r.applicable() for r in modes)
        return self.ok and bool(self.entries)

    def summary_lines(self):
        lines = ["%s: %s" % (self.name, "PASS" if self.ok else "FAIL")]
        if self.message:
            lines.append("  " + self.message)
        for k, v in self.values.items():
            if isinstance(v, float):
                lines.append("  %s: %0.6g" % (k, v))
            else:
                lines.append("  %s: %s" % (k, v))
        return lines


# Calibration.result_tables() entry: following tables start a new row
ROW_BREAK = None


class Calibration:
    name = "unnamed"
    title = "Unnamed"
    description = ""
    scope_kind = ScopeKind.UNIT
    # Must run first (auto-included)
    requires = ()
    # Recommended to run first (setup / verification), not auto-included
    soft_requires = ()
    # CalOption list
    options = ()
    # Setup / verification step: nothing to apply. GUI offers Evaluate
    # (options off) and Evaluate + tune (selected options on)
    evaluate_only = False
    # Also offer Evaluate / Evaluate + tune on a calibration with Apply.
    evaluate_and_tune = False
    # Calibration store keys this writes: GUI shows factory / per-unit / new
    cal_keys = ()
    # GUI can turn the cal_keys entries in use off / on without removing them
    can_disable = False
    # Scope fields ("objective", "wh", "pixel_format") of cal_keys entries
    cal_scope_fields = ()
    # Image in the dataset the GUI shows with the results
    result_plot = None
    # Entries carry the measurement median (extra) / std: GUI shows them
    cal_stats = False
    # GUI splits configuration (factory / current / proposed / editable new
    # value to apply) from measured (median / std dev / proposed). Needs
    # cal_stats
    split_values = False
    # Header of the proposed value column and its tooltip (how it's derived)
    derived_label = "Proposed"
    derived_help = None
    # GUI shows these cal_keys in another unit than stored:
    # {key: (unit, scale from stored, decimals)}
    display_units = {}
    # GUI offers Global or one objective (option "objective": name or None)
    objective_target = False
    # GUI shows / selects the active objective
    select_objective = False
    needs_z = False
    # Tracks a target: fiducial dot or stage features (option "track")
    needs_fiducial = False
    # GUI selects the calibration slide and records its feature positions
    select_target = False
    # Can measure at every calibration target fiducial (see cal.sites)
    multi_site = False
    sites_default = False
    needs_dark = False
    needs_flat = False
    # Collect with the crop off. Correction crops the result to the active crop
    needs_full_sensor = False
    # Sleep the calibration flow's XY sleep (CalContext.xy_sleep) after XY
    # moves. Off for calibrations that measure settling themselves
    xy_sleep = True

    def preflight(self, ctx):
        return []

    def option(self, ctx, key):
        for opt in self.options:
            if opt.key == key:
                return ctx.option(self.name, key, opt.default)
        raise KeyError("%s: unknown option %s" % (self.name, key))

    def option_values(self, ctx):
        return {opt.key: self.option(ctx, opt.key) for opt in self.options}

    def cal_key_scopes(self, current, objective=None):
        """
        (key, scope) the GUI shows: the entries that apply now
        current: {"objective", "objectives", "wh", "pixel_format", "axes"}
        objective: Applies to selection (objective_target), None => global
        """
        scope = {
            k: current[k]
            for k in self.cal_scope_fields if current.get(k) is not None
        }
        return [(key, scope) for key in self.cal_keys]

    def result_tables(self, values, stats, params):
        """
        Measured results the GUI shows as tables (processed.json values /
        stats, manifest params). Lets measurement only calibrations show
        their numbers and the settings they were taken with
        Returns [(title, columns, [(label, [cell, ...], tooltip)])], each
        optionally followed by [(text, tooltip)] shown below the table.
        Tables go side by side; ROW_BREAK starts a new row
        """
        return []

    def input_rows(self, microscope, options, quality):
        """
        Current settings / calibration values a run would use, shown before
        running: [(label, value text, tooltip)]
        options: this calibration's GUI options (ex: "objective")
        """
        return []

    def estimate_seconds(self, ctx, quality=Quality.QUICK):
        return 60.0

    def collect(self, ctx, ds, quality=Quality.QUICK):
        raise NotImplementedError

    def analyze(self, ds, log=None):
        raise NotImplementedError

    def apply(self, result, store, source=None):
        applied = []
        for entry in result.entries:
            if source and not entry.source:
                entry.source = source
            store.set(entry)
            applied.append(entry)
        return applied

    def default_scope(self, ctx):
        scope = {}
        if self.scope_kind in (ScopeKind.OBJECTIVE, ScopeKind.OBJECTIVE_IMAGER):
            obj = ctx.objective_config() if ctx else None
            if obj:
                scope["objective"] = obj.get("name")
        if self.scope_kind in (ScopeKind.OBJECTIVE_IMAGER,
                               ScopeKind.IMAGER) and ctx:
            fmt = ctx.capture_format()
            if fmt:
                scope["pixel_format"] = fmt
        if self.scope_kind == ScopeKind.OBJECTIVE_IMAGER and ctx:
            wh = ctx.imager_wh()
            if wh:
                scope["wh"] = list(wh)
        return scope


def session_root(microscope):
    root = os.path.join(microscope.bc.get_data_dir(), "cal",
                        microscope.model_serial_string())
    os.makedirs(root, exist_ok=True)
    return root
