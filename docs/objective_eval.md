# Objective evaluation

Argus tab (Expert view => "Objective eval", GUI plugin
`uscope/gui_plugins/objective_eval/`) that captures a standardized set of
images of a stage micrometer slide through **one** objective so objectives
can be compared later on optical quality:

| Quality                             | Evidence captured                                              |
|-------------------------------------|----------------------------------------------------------------|
| Flatness of field (plan)            | Target moved to a grid of field positions, imaged at the center focus and swept through Z: best focus Z and sharpness per field position |
| Axial chromatic (apo)               | Per channel (R, G, B) best focus Z from the same Z sweeps       |
| Lateral chromatic (apo)             | R / B vs G sub pixel offset of the target at each field position (fixed Z) |
| Resolution / MTF                    | Slanted edge MTF50 on chrome edges of the centered target        |
| Depth of field                      | Width of the focus curve at the center                         |
| Light gathering / vignetting        | Clear glass frames at a fixed exposure: center brightness and radial falloff |
| Distortion                          | Target pixel position vs commanded stage offset over the grid, ruler tick pitch vs position |

One run = one objective. Run the tab once per objective (same slide, same
camera settings, same exposure), then compare the run directories with
`utils/objective_eval_compare.py`.

## User flow

1. File => Expert view, open the Advanced => Objective eval tab.
2. Select the objective in Argus as usual (the run records the pyuscope
   objective config). Fill in the identity box: label (free text, ex
   "Mitutoyo M Plan Apo 5x"), optional serial, NA, magnification, notes.
   NA / magnification default from the pyuscope objective when it has them.
3. Camera: turn auto exposure off and pick an exposure that doesn't clip on
   chrome / glass. **Use the same exposure for every objective you want to
   compare on brightness.** The tab shows the current exposure; the job also
   holds the camera's own auto exposure off while it runs.
4. Slide: the MR400 style slide features are the calibration target
   positions already used by the Calibrate tab (`uscope/cal/target.py`,
   stored per unit in the calibration store). Jog to each feature, click
   "Set to current". Only the primary target is required. Rotate the slide
   a few degrees (3 to 8°) on the stage: slanted edge MTF needs edges that
   aren't axis aligned.
5. Pick the primary target (default: DIV 0.01 mm, the small scale in the
   circle: dense edges over a small area, so it fits in the field at every
   grid position). Go to it, focus (Autofocus button or jog Z).
6. Configure the sequence if needed (grid, Z sweep range / step, steps to
   run) and Start. The job runs in the background (ScriptJob); the main STOP
   button or the tab's Stop button aborts it. Progress, the job log and live
   metrics show in the tab, summaries also go to the main log.
7. Change objective, re-select it in Argus, repeat from step 2. Parfocal
   offsets don't matter: the job autofocuses at the start.

The job refuses to start while a panorama scan runs or Argus is busy
(snapshot / minimap explore), like Calibrate.

## Capture sequence

Steps are individually selectable. All stage moves go through
`ScriptJob.move_absolute()` (motion checks, soft limits) and images through
`ScriptJob.image_captured()` (settling via kinematics). Order:

1. **setup**: go to the primary target (saved XY, current Z if the target
   has no Z), autofocus with the existing autofocus, record the reference
   focus `z0` and the origin. Captures: none.
2. **center**: `center_n` frames (default 3) at the center, z0. Full frame,
   lossless. Used for MTF, lateral color at the center, repeatability.
3. **targets**: for every other feature with a saved XY: move there,
   autofocus, one full frame. Gives the ruler (distortion along a line, scale
   check), fiducials (dot size / shape), each at its own best focus.
   Returns to the primary target afterwards.
4. **grid** (field flatness, curvature, lateral / axial color, distortion):
   an `grid_n x grid_n` grid (default 3) of field positions spanning
   `grid_extent` (default 0.8) of the half field, i.e. the target feature is
   moved by the stage to the center, the four edges and the four corners
   of the frame. Keep `grid_n` odd so the grid has a center position: the
   center vs corner and depth of field summaries need it. Field position (fx, fy) in [-1, 1] maps to a stage offset of
   (fx * grid_extent * x_view / 2, fy * grid_extent * y_view / 2) mm using
   the objective's field of view. Per position:
   * one full frame at z0 (fixed focus: field flatness, lateral color,
     distortion). The feature's pixel location is found (highest local
     contrast block) and recorded; the first grid move also establishes the
     stage to image direction sign, recorded in the manifest.
   * **z sweep**: z0 ± `z_range_um` in `z_step_um` steps (default ±60 µm,
     6 µm: ~21 frames, sized for a 5x / 0.14 NA objective whose depth of
     field is ~30 µm). Moves always run from low to high Z after a
     pre-move below the range so backlash is taken up in one direction.
     Frames are cropped to `sweep_crop` of the frame (default 0.4) around
     the located feature to keep the disk usage sane; the crop rectangle is
     in the manifest. `sweep_crop = 1` keeps full frames.
   A live focus score per frame and the fitted best Z / curve width per
   position show in the tab.
5. **clear** (brightness / vignetting): move to clear glass: a taught
   "clear" position (tab, cached per microscope serial) or the primary
   target plus `clear_offset_mm` (default 0, +3 mm: off the row of
   features). `clear_n` full frames (default 3) at z0 and the fixed
   exposure. The job warns if the frame doesn't look featureless.
6. Return to the origin, restore the camera's auto exposure state.

Disk: at 20 MP, step 4 with the defaults is 9 full frames plus 9 × 21 crops
of 0.4² ≈ 16% of a frame, i.e. ≈ 40 full frame equivalents, plus ~10 frames
from the other steps. PNG, lossless, 8 bit RGB unless the capture format
is 16 bit / raw, in which case `CapturedImage.save()` writes the native
depth.

## Output

`<data dir>/objective_eval/<microscope model_sn>/<timestamp>_<label slug>/`

```
manifest.json      everything below, written after every capture
log.txt            job log
images/            center_00.png, target_div_0p1mm.png,
                   grid_x0y2_fixed.png, grid_x0y2_z07.png, clear_00.png
analysis.json      written by the compare script (cached per run analysis)
```

`manifest.json` (schema_version 1):

```
kind: "objective_eval", run_id, status: ok | aborted | failed, started_at,
finished_at, seconds (UTC ISO times)
pyuscope: version.get_meta() (tag, githash, dirty, description)
microscope: {model, serial}
objective:
  label, serial, na, magnification, notes          user entered
  pyuscope: {name, vendor, model, series, magnification, na, um_per_pixel,
             x_view, y_view}                        active Argus objective
imager: width, height, native_width, native_height, crop, pixel_format,
  videoflip_method, frames_flip_method, capture_format, bit_depth,
  bayer_pattern, exposure (camera units, usually µs), auto_exposure,
  camera_auto_exposure (held off), properties (all display properties),
  white_balance_gains, software_gain
motion: backlash, backlash_compensation, epsilon
slide: {target, label, points: {point: {label, pitch_mm, diameter_mm}},
        positions: {point: {x, y, z}}}             taught positions
config: the sequence configuration (sequence.DEFAULT_CONFIG plus
  autofocus: bool)
origin: stage position at start
z0: reference focus (mm)
field: {image_dx_per_stage_dx, image_dy_per_stage_dy}  ±1, from the grid
captures: [ {fn, step, when, pos: {x, y, z}, dz, exposure,
             target, field: [fx, fy], grid: [ix, iy], sweep_i,
             roi: [x, y, w, h] | null, feature_px: [x, y] | null,
             focus_score, focus_score_norm} ]
results: live metrics: per grid position {best_z, best_dz, peak, width_um},
  center_vs_corners_um, ...
```

Everything a post processing script needs is in the manifest: no file name
parsing. Positions are stage mm, dz is relative to z0 (µm are only used
in the UI).

## Live (tab) vs post processing

The tab computes only what's cheap on the capture thread:
focus score (normalized Laplacian variance) per frame, best Z / curve width
per grid position by quadratic peak fit, center vs corner Δz. Everything
else (MTF, lateral color, vignetting, distortion, per channel focus, run to
run comparison) is `utils/objective_eval_compare.py run1 run2 ...`, which
uses the same Qt free modules in `uscope/objective_eval/`:

* `analysis.py`: focus score, focus curve fit (peak, width), feature
  location, channel offsets (phase correlation), vignetting profile,
  slanted edge MTF50, distortion fit
* `run.py`: run directory / manifest reader and writer
* `sequence.py`: capture plan from a config (grid positions, Z list)
* `job.py`: the ScriptJob
* `compare.py`: per run analysis and the N run comparison tables

## Lensfun considerations

lensfun models a lens with a distortion model (ptlens / poly3), TCA (per
channel linear scale) and vignetting (pa: 1 + k1 r² + k2 r⁴ + k3 r⁶)
against the image half diagonal. Everything needed to fit those is in a
run: clear glass frames (vignetting), the grid with located feature
positions vs commanded stage offsets and the ruler frame (distortion), and
the per field position channel offsets (TCA). `compare.py` fits the three
models per run and writes them to `analysis.json` under `lensfun` in
lensfun's parameterization (poly3 k1, tca kr / kb, vignetting k1..k3) with
the sensor geometry (pixel size from um_per_pixel / magnification, image
size), so a lensfun XML `<lens>` entry can be generated. No correction is
applied anywhere in pyuscope by this work: the imagep pipeline would be the
place for that later (a flat field from the clear frames is already covered
by the flat field calibration).
