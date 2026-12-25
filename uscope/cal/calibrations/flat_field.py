"""Flat field from a grid of images of a uniform target."""

import os

import numpy as np
from PIL import Image

from uscope.cal.analysis.color import center_roi
from uscope.cal.analysis.illumination import (
    MASK_MAX_FRAC,
    IlluminationTables,
    frame_full_scale,
    gain_map,
    load_frame,
    stack_median,
)
from uscope.cal.analysis.linearity import (CameraResponse,
                                           response_controls_differ)
from uscope.cal.base import (CalOption, Calibration, Check, Quality, Result,
                             ScopeKind, all_resolutions_option)
from uscope.cal.dataset import (Dataset, imager_scope, record_capture_format,
                                table_meta)
from uscope.cal.store import CalEntry, illumination_filename

# Auto exposure: bright end of the target this fraction of full scale
LEVEL_PCT = 99.5
LEVEL_TARGET = 0.75
# but no more than this fraction of pixels clipped
CLIP_LEVEL = 0.98
CLIP_MAX_FRAC = 0.001


def _clamp(v, rng):
    if rng is None:
        return max(1, v)
    return max(rng[0], min(rng[1], v))


def settled_capture(ctx):
    ctx.wait_imaging_ok()
    ctx.sleep(0.3)
    # The frame in flight may predate the last setting change
    ctx.image()
    return ctx.image_captured(mode="raw")


def restore_exposure(ctx, exposure, auto_exposure):
    # Under auto exposure the camera picks its own
    if exposure is not None and not auto_exposure and ctx.exposure(
    ) != exposure:
        ctx.set_exposure(exposure)
    if auto_exposure is not None and ctx.get_auto_exposure() != auto_exposure:
        ctx.set_auto_exposure(auto_exposure)


def raw_levels(cap, roi_fraction=1.0):
    """(LEVEL_PCT percentile, clipped fraction) of a capture, 0 to 1"""
    arr = cap.data if cap.data is not None else np.asarray(cap.image)
    if roi_fraction < 1.0:
        arr = center_roi(arr, roi_fraction)
    full = frame_full_scale(arr)
    if arr.ndim == 3:
        arr = arr.max(axis=2)
    arr = arr[::4, ::4].astype(np.float32) / full
    return (float(np.percentile(arr, LEVEL_PCT)),
            float(np.mean(arr >= CLIP_LEVEL)))


def auto_expose_target(ctx, max_iter=8, roi_fraction=1.0, target=LEVEL_TARGET):
    """
    Adjust exposure so the target is bright but not clipped (raw data)
    Returns the final exposure or None
    """
    exp = ctx.exposure()
    if exp is None:
        if ctx.get_auto_exposure() is not None:
            ctx.log("Camera has no manual exposure: using its auto "
                    "exposure")
            ctx.set_auto_exposure(True)
            ctx.sleep(2.0)
        else:
            ctx.log("Camera has no exposure control: skipping")
        return None
    if ctx.get_auto_exposure():
        ctx.log("Turning off camera auto exposure")
        ctx.set_auto_exposure(False)
    rng = ctx.exposure_range()
    for _i in range(max_iter):
        ctx.check_running()
        level, clipped = raw_levels(settled_capture(ctx), roi_fraction)
        ctx.log("  exposure %s: level %0.3f, clipped %0.4f" %
                (exp, level, clipped))
        if clipped > CLIP_MAX_FRAC:
            factor = 0.5 if level >= CLIP_LEVEL else min(
                0.9, target / max(level, 1e-3))
        elif abs(level - target) < 0.05:
            break
        else:
            factor = min(4.0,
                         max(0.25, target / max(level, 1e-3)))
        new = int(round(_clamp(exp * factor, rng)))
        if new == exp:
            ctx.log("  exposure limit reached")
            break
        ctx.set_exposure(new)
        exp = new
    else:
        ctx.log("  exposure did not converge")
    return exp


class FlatFieldCal(Calibration):
    name = "flat_field"
    title = "Flat field"
    description = (
        "Before starting, position the stage over the lower left of the "
        "uniform calibration target: the grid moves up and right from there, "
        "covering about 3 (quick) or 6.5 (full) fields of view each way. "
        "Grid-averages the target into a per-pixel gain map, in linear "
        "exposure if an Exposure linearity result is available.")
    scope_kind = ScopeKind.OBJECTIVE_IMAGER
    soft_requires = ("dark_frame", "exposure_linearity")
    cal_keys = ("imager.illumination", )
    can_disable = True
    cal_scope_fields = ("objective", "wh", "pixel_format")
    needs_flat = True
    needs_full_sensor = True
    options = (CalOption(
        "auto_exposure", "Exposure", True,
        "Before the grid, set exposure so the bright end of the target is "
        "about %u%% of full scale without clipping. Turns off the camera's "
        "auto exposure so every image uses the same exposure. Both are "
        "restored afterwards" % (LEVEL_TARGET * 100)), all_resolutions_option())

    def estimate_seconds(self, ctx, quality=Quality.QUICK):
        return 80 if quality == Quality.QUICK else 250

    def preflight(self, ctx):
        obj = ctx.objective_config()
        return [
            Check("Objective selected", bool(obj),
                  obj.get("name") if obj else "Select an objective"),
            Check("FF target", True,
                  "Place a uniform white/gray target in the field",
                  blocking=False),
        ]

    def collect(self, ctx, ds, quality=Quality.QUICK):
        obj = ctx.objective_config()
        sites = 5 if quality == Quality.QUICK else 10
        x_pitch = obj["x_view"] * 0.7
        y_pitch = obj["y_view"] * 0.7
        ds.manifest["params"] = {
            "x_sites": sites,
            "y_sites": sites,
            "x_pitch": x_pitch,
            "y_pitch": y_pitch,
            "options": self.option_values(ctx),
        }
        ds.manifest["objective"] = obj
        exposure_was = ctx.exposure()
        ae_was = ctx.get_auto_exposure()
        ds.manifest["exposure_start"] = exposure_was
        ds.manifest["dark_file"] = self._store_dark(ctx, ds)
        ds.manifest["response_file"] = self._store_response(ctx, ds)
        ds.save_manifest()
        origin = ctx.save_origin()
        with ctx.camera_auto_exposure_off():
            try:
                if self.option(ctx, "auto_exposure"):
                    ctx.progress(0.0, "Auto exposure")
                    self.auto_expose(ctx)
                ds.manifest["exposure"] = ctx.exposure()
                ds.manifest["disp_properties"] = ctx.get_disp_properties()
                ds.save_manifest()
                total = sites * sites
                i = 0
                for row in range(sites):
                    for col in range(sites):
                        ctx.check_running()
                        pos = {
                            "x": origin["x"] + col * x_pitch,
                            "y": origin["y"] + (sites - row - 1) * y_pitch,
                        }
                        ctx.move_absolute(pos)
                        basename = "c%03u_r%03u.tif" % (col, row)
                        cap = ctx.image_captured(mode="raw")
                        record_capture_format(ds, cap)
                        cap.save(ds.capture_path(basename))
                        ds.manifest["captures"].append({
                            "fn": "images/%s" % basename,
                            "col": col,
                            "row": row,
                            "pos": pos,
                        })
                        i += 1
                        ctx.progress(i / total, "FF %u/%u" % (i, total))
                ds.save_manifest()
            finally:
                restore_exposure(ctx, exposure_was, ae_was)

    def _store_dark(self, ctx, ds):
        """Stored dark frame of this mode, if any: the gain map excludes it"""
        store = getattr(ctx.microscope, "cal_store", None)
        if store is None:
            return None
        # Objective: factory entries may still be scoped by it
        scope = dict(imager_scope(ds.manifest),
                     objective=ds.manifest["objective"].get("name"))
        return store.illumination_abspath(store.get("imager.dark", scope))

    def _store_response(self, ctx, ds):
        """Stored measured response of this pixel format, if any"""
        store = getattr(ctx.microscope, "cal_store", None)
        if store is None:
            return None
        pixel_format = (ds.manifest.get("imager") or {}).get("pixel_format")
        return store.illumination_abspath(
            store.get("imager.response", {"pixel_format": pixel_format}))

    def auto_expose(self, ctx, max_iter=8):
        return auto_expose_target(ctx, max_iter=max_iter)

    def analyze(self, ds, log=None):
        log = log or (lambda s: None)
        recs = ds.captures()
        if len(recs) < 2:
            return Result(self.name, ok=False, message="Need at least 2 frames")
        if (ds.manifest.get("imager") or {}).get("crop"):
            return Result(self.name,
                          ok=False,
                          message="Captured with a crop: re-run at full frame")
        fns = [ds.capture_abspath(r) for r in recs]
        full_scale = frame_full_scale(load_frame(fns[0]))
        flat = stack_median(fns)
        dark_tables = self._load_dark(ds, flat.shape, full_scale)
        dark = dark_tables.dark if dark_tables is not None else None
        response = self._load_response(ds, flat.shape, full_scale, log)
        linear = flat
        linear_dark = dark
        if response is not None:
            saturated = float(response.saturated(flat).mean())
            if saturated > 0.001:
                log("WARNING: %0.1f%% of the flat is saturated: its gain is "
                    "unknown there" % (saturated * 100, ))
            linear = response.linearize(flat)
            if dark is not None:
                linear_dark = response.linearize(dark)
        gain = gain_map(linear,
                        dark=linear_dark,
                        reference="percentile",
                        percentile=90)
        if dark is not None:
            residual = np.maximum(linear - linear_dark, 0)
        else:
            residual = linear
        mask = None
        if dark_tables is not None and dark_tables.mask is not None:
            mask = dark_tables.mask
        # Dead pixels can't be corrected: gain is 0
        # Unless it's the area outside the image circle
        dead = gain <= 0
        if dead.ndim == 3:
            dead = dead.any(axis=2)
        if dead.any() and dead.mean() <= MASK_MAX_FRAC:
            mask = dead if mask is None else mask | dead
        # Preview
        prev = residual
        if prev.ndim == 3:
            prev = prev.mean(axis=2)
        mx = prev.max() or 1
        Image.fromarray(
            np.clip(prev / mx * 255, 0, 255).astype(np.uint8)).save(
                os.path.join(ds.path, "ff_preview.png"))
        meta = table_meta(ds.manifest, full_scale=full_scale)
        if dark_tables is not None and dark_tables.meta.get("exposure"):
            meta["dark_exposure"] = dark_tables.meta["exposure"]
        if response is not None:
            meta["linear"] = True
            meta["response_measured_at"] = response.identity()
            meta["response_file"] = response.meta.get("file")
        tables = IlluminationTables(gain=gain,
                                    dark=dark,
                                    mask=mask,
                                    meta=meta,
                                    response=response)
        npz = os.path.join(ds.path, "ff.npz")
        tables.save(npz)
        ratio = float(np.percentile(prev, 90) / max(np.percentile(prev, 10), 1e-6))
        log("FF 90/10 ratio %0.2f" % ratio)
        scope = imager_scope(ds.manifest)
        obj = (ds.manifest.get("objective") or {}).get("name")
        if obj:
            scope["objective"] = obj
        entry = CalEntry(
            key="imager.illumination",
            value={"ratio_90_10": ratio},
            scope=scope,
            extra=dict(meta, dataset_file=npz),
        )
        ok = 1.0 <= ratio < 8.0
        return Result(self.name,
                      values={"ratio_90_10": ratio},
                      ok=ok,
                      message="90/10 illumination ratio %0.2f" % ratio,
                      entries=[entry],
                      extra={"tables": tables, "npz": npz})

    def _load_dark(self, ds, shape, full_scale):
        """
        Dark tables measured the same way as this flat, None if there are none
        From this session else the store at collect time
        """
        sibling = os.path.join(os.path.dirname(ds.path), "dark_frame", "dark.npz")
        for fn in (sibling, ds.manifest.get("dark_file")):
            if not fn or not os.path.exists(fn):
                continue
            t = IlluminationTables.load(fn)
            if t.dark is not None and t.dark.shape == shape and t.full_scale(
            ) == full_scale:
                return t
        return None

    def _load_response(self, ds, shape, full_scale, log):
        """
        Response to measure this flat with, None if there is none usable
        From this session if it passed, else the store at collect time
        """
        candidates = [ds.manifest.get("response_file")]
        sibling = os.path.join(os.path.dirname(ds.path), "exposure_linearity")
        if os.path.exists(os.path.join(sibling, "processed.json")):
            if (Dataset.load(sibling).read_processed() or {}).get("ok"):
                candidates.insert(0, os.path.join(sibling, "response.npz"))
        channels = shape[2] if len(shape) == 3 else 1
        for fn in candidates:
            if not fn or not os.path.exists(fn):
                continue
            response = CameraResponse.load(fn)
            if response is None or response.channels not in (1, channels):
                continue
            differ = response_controls_differ(
                response.meta.get("disp_properties"),
                ds.manifest.get("disp_properties"))
            if differ:
                log("WARNING: not linearizing: exposure response was measured "
                    "with different camera settings (%s): re-run Exposure "
                    "linearity" % ", ".join(differ))
                continue
            if response.full_scale != full_scale:
                response = response.scaled(full_scale)
            response.meta["file"] = fn
            return response
        return None

    def apply(self, result, store, source=None):
        if not result.entries:
            return []
        tables = result.extra.get("tables")
        if tables is None:
            return []
        # Merge store dark if we didn't have one
        if tables.dark is None:
            dark_e = store.get("imager.dark", result.entries[0].scope)
            if dark_e is not None:
                path = store.illumination_abspath(dark_e)
                if path and os.path.exists(path):
                    dt = IlluminationTables.load(path)
                    if dt.dark is not None and dt.dark.shape == tables.gain.shape:
                        mask = dt.mask
                        if tables.mask is not None and mask is not None:
                            mask = mask | tables.mask
                        tables = IlluminationTables(
                            gain=tables.gain,
                            dark=dt.dark,
                            mask=mask if mask is not None else tables.mask,
                            meta=dict(tables.meta,
                                      dark_exposure=dt.meta.get("exposure")),
                            response=tables.response)
        rel = self._store_name(result)
        dest = os.path.join(store.dir, rel)
        tables.save(dest)
        entry = result.entries[0]
        entry.file = rel
        entry.source = source
        store.set(entry)
        return [entry]

    def _store_name(self, result):
        return illumination_filename("ff", result.entries[0].scope or {})
