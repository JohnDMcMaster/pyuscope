"""Snapshot decisions shared by capture and the read-only Argus inspector.

No Qt, planner construction, image buffers or calls into camera hardware.
"""
from dataclasses import dataclass
from typing import Optional

from uscope.cal.analysis.color import effective_gains

# CompositeImageGrabber currently runs the planner with JPEG intermediates,
# even when the user requests TIFF output.
COMPOSITE_EXTENSION = ".jpg"


@dataclass(frozen=True)
class CaptureModifiers:
    hdr: Optional[dict]
    stacker: Optional[dict]
    stabilization: Optional[dict]

    @classmethod
    def from_session(cls, session):
        get = session.capture_modifier_pconfig
        return cls(get("hdr"), get("stacker"), get("stabilization"))

    @property
    def composite(self):
        return any(x is not None
                   for x in (self.hdr, self.stacker, self.stabilization))


def color_gains(imager):
    return effective_gains(imager.white_balance_gains(),
                           imager.software_gain())


@dataclass(frozen=True)
class FramePlan:
    """In execution order, with geometry between flat field and corrections.

    Request plugins on a composite run separately after merging all frames.
    Only actual successes belong in CapturedImage.meta["corrections"].
    """
    flat_field: bool
    corrections: tuple
    auto_gains: Optional[list]
    request: tuple


def frame_plan(usc, options, gains):
    # Do not mutate snapshot_correction(), which returns a live config list.
    corrections = tuple(p["plugin"] for p in usc.ipp.snapshot_correction())
    request = tuple(p for p in options.get("plugins", ())
                    if p not in corrections)
    return FramePlan(usc.imager.has_ff_cal(), corrections,
                     None if "correct-wb" in corrections else gains, request)


def scalebar_height(height):
    return int(height * 0.12)
