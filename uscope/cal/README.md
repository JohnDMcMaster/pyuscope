Fiducial target
===============

Used by Imager scale, XY backlash and XY repeatability

Black background with white dot
I used a piece of anodized aluminum w/ paint marker dot
Should fill about 1/3 to 1/6 of image width
A 20x objective is generally recommended

Turn off auto brightness before starting test
Make sure the white dot is saturated clearly vs background

Fiducial check
--------------

Run Calibrate => Fiducial check before the fiducial calibrations.
It captures a few frames the same way they do and reports:
  * Dot and background levels vs the centroid threshold (127 of 255).
    Want the dot saturated (>= ~245) and the background dark (<= ~70)
  * Contrast, stray bright objects / specks, background glare
  * Dot size (as a fraction of the image width)
  * Centering: the dot must stay fully in frame during the scale
    calibration's +/- 15% field of view moves. Warns if the dot is more
    than 3% of the image width from the center
  * Edge sharpness (focus) and centroid jitter between frames
Each problem comes with a suggested fix. The preview shows the detected dot
(green = ready, red = not ready) and the region it must stay inside (blue)

Evaluate checks the current setup without changing anything
Evaluate + tune first runs the selected tuning steps:
  * Exposure: turns off camera auto exposure (it targets average
    brightness, which blows out a small bright dot) and adjusts exposure
    until the dot just saturates while the background stays dark
  * Center: moves the stage so the dot is in the center of the image.
    Backlash compensation is turned on and every move is absolute, so each
    axis finishes approaching from the same side the calibrations use (a
    warning is logged if no XY compensation is configured). Two small probe
    moves measure how the stage moves the image (any camera rotation /
    flip, no scale calibration needed), then up to 4 corrections. A fresh
    image verifies the dot is within 3% of the width from the center,
    otherwise the check fails. The centered position is kept; on failure the
    stage returns to where it started
  * Focus: autofocuses on the dot (needs Z). The new focus is kept
The dot must be fully in view to start centering

Re-run it after changing objective, illumination or target
Scripting: fiducial_check(auto_exposure=True, center=True, autofocus=True)

Calibration target positions
----------------------------

The Fiducial check page selects the calibration slide on the stage
(MR400 by default, or None) and records the stage X / Y / Z of its
features. MR400:
  * DIV (0.1 mm)
  * DIV (0.01 mm)
  * Fiducial (0.15 mm)
  * Fiducial (0.07 mm)
Set to current records the current stage position; cells can also be typed
(blank clears). Saved immediately to the per-unit calibration.j5 (key
cal.target, shown under Settings => Calibration => Other). Positions of every
target are kept when switching targets

Stage features
--------------

Target selects what Fiducial check, Imager scale, XY backlash and XY
repeatability track (shared by all four pages):
  * Fiducial dot (default): the white dot above
  * Stage features: the texture in view (stage surface, sample). Use it when
    no fiducial is available or to check against the raw stage. Image shifts
    are measured by phase correlation instead of the dot centroid
Want fine, irregular detail across the whole field of view, in focus and not
clipped. The Fiducial check reports in this mode:
  * Texture (detail level) and coverage (fraction of the frame with detail)
  * Exposure: saturated area, too dark. Exposure tuning puts the bright end
    of the image just below clipping instead of saturating it
  * Repeating patterns (grid, IC cells): they can match at the wrong offset
  * Frame to frame match and jitter: static noise / out of focus detail
    doesn't match between frames
Imager scale also captures a frame at the start position: each side of the
+/- 15% move is measured against it
Scripting: fiducial_check(track="features")

Imager scale
------------

Applies to selects what gets calibrated:
  * Global (default): measures the active objective and stores the 1x scale
    (optics.um_per_pixel_raw_1x). Every objective's um/pixel and field of
    view are derived from it, its magnification and the global
    magnification scalar
  * An objective: stores um/pixel for that objective only
    (optics.objective_um_per_pixel). If it isn't the active objective it is
    selected and you are asked to install it when the run starts. It replaces
    the derived value, the global magnification scalar and any um_per_pixel
    in microscope.j5. Factory reset removes it and goes back to the global
    scale

"MR400 all" (on by default) measures at each target fiducial with a saved
position (Fiducial check) and combines the sites. Without saved positions or
when tracking stage features it measures where the stage is

A dot sized for one magnification may be too small or large at another:
run the Fiducial check with each objective
