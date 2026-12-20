"""
v4l2 camera stream encoding: uncompressed (YUYV) or MJPEG

Some cameras only offer MJPEG (ex: some HY-800B units) while others offer both
MJPEG frames are decoded to YUY2 so the rest of the pipeline sees the same
frames either way

Priority:
-User choice (Argus Video => Camera stream), persisted per microscope S/N
-microscope.j5 imager.v4l2_encoding
-Uncompressed if the camera offers it at the selected resolution, else MJPEG

A choice the camera doesn't offer at the selected resolution falls back to the other
The requested encoding is kept in the imager config ("v4l2_encoding") so that
GstImagerPipeline.reconfigure_geometry() restores it if a switch fails
"""

from uscope.imager.plugins.gst_toupcamsrc.resolution import load_cachej_sn

from collections import OrderedDict

AUTO = "auto"
# Preferred first
ENCODINGS = OrderedDict([
    ("raw", "Uncompressed (YUYV)"),
    ("mjpeg", "MJPEG (compressed)"),
])
CAPS_ENCODINGS = {
    "video/x-raw": "raw",
    "image/jpeg": "mjpeg",
}


def validate(encoding):
    if encoding != AUTO and encoding not in ENCODINGS:
        raise ValueError(
            f"Invalid v4l2 encoding {encoding!r}. Expected one of {', '.join([AUTO] + list(ENCODINGS))}"
        )
    return encoding


def label(encoding):
    return ENCODINGS[encoding]


def resolve(requested, available):
    """
    Encoding to open the camera with
    available: encodings offered at the resolution, empty if unknown
    """
    if not available:
        # Camera wasn't probed: uncompressed unless configured otherwise
        return "raw" if requested == AUTO else requested
    if requested in available:
        return requested
    for encoding in ENCODINGS:
        if encoding in available:
            return encoding
    raise ValueError(f"No supported encoding in {available}")


def saved_encoding(cachej_sn):
    return cachej_sn.get("imager", {}).get("v4l2_encoding")


def save_encoding(cachej_sn, encoding):
    """
    encoding None: clear the user selection
    """
    imagerj = cachej_sn.setdefault("imager", {})
    if encoding is None:
        imagerj.pop("v4l2_encoding", None)
    else:
        imagerj["v4l2_encoding"] = encoding


class EncodingSelector:
    def __init__(self, usc_imager, cache_fn, model_serial_string, log=None):
        self.usc_imager = usc_imager
        self.cache_fn = cache_fn
        self.model_serial_string = model_serial_string
        self.log = log or print
        # (w, h) => encodings offered, preferred first. Empty if not probed
        self.wh_encodings = {}
        # microscope.j5 imager.v4l2_encoding
        self.config = AUTO
        # User selection, None if not set
        self.override = None
        self.probed = False

    def configure(self, resolutions):
        """
        resolutions: probed modes, each with an "encodings" list (may be empty)
        """
        imagerj = self.usc_imager.j
        self.config = validate(imagerj.get("v4l2_encoding", AUTO))
        self.wh_encodings = {}
        for r in resolutions:
            wh = (r["width"], r["height"])
            self.wh_encodings[wh] = [
                e for e in ENCODINGS if e in r.get("encodings", ())
            ]
        self.probed = bool(self.wh_encodings)
        user = saved_encoding(
            load_cachej_sn(self.cache_fn, self.model_serial_string))
        if user is not None:
            try:
                validate(user)
                if user == AUTO:
                    raise ValueError("not a user selection")
                self.override = user
            except ValueError as e:
                self.log(f"WARNING: ignoring saved camera encoding: {e}")
        imagerj["v4l2_encoding"] = self.override or self.config

    def requested(self):
        return validate(self.usc_imager.j.get("v4l2_encoding", self.config))

    def available(self, wh=None):
        """
        Encodings offered at wh (default: current resolution), preferred first
        """
        if wh is None:
            wh = self.usc_imager.raw_wh()
        return list(self.wh_encodings.get(tuple(wh), []))

    def active(self, wh=None):
        """
        Encoding the camera is (to be) opened with
        """
        return resolve(self.requested(), self.available(wh))

    def how(self):
        """
        Why active() was picked: "user", "config", "auto" or "fallback"
        """
        requested = self.requested()
        if requested != AUTO and requested != self.active():
            return "fallback"
        if self.override:
            return "user"
        if requested != AUTO:
            return "config"
        return AUTO

    def can_select(self):
        """
        True if some resolution offers more than one encoding
        """
        return any(len(e) > 1 for e in self.wh_encodings.values())

    def unavailable_reason(self):
        if not self.probed:
            return "Couldn't query the camera's stream formats"
        if not self.can_select():
            encodings = sorted(
                set(e for es in self.wh_encodings.values() for e in es))
            return "The camera only offers %s" % (" and ".join(
                label(e) for e in encodings), )
        return None

    def set_override(self, encoding, apply=None):
        """
        encoding: "raw", "mjpeg" or None to restore the default (microscope.j5 / auto)
        apply(requested): restart the camera with the requested encoding
            (ex: GstImagerPipeline.reconfigure_geometry). Raises on failure
            Only called if the encoding in use changes
        Persisted by cache_sn_save()
        """
        if encoding is not None:
            if encoding not in ENCODINGS:
                raise ValueError(f"Invalid camera encoding {encoding!r}")
            if self.probed and not any(encoding in es
                                       for es in self.wh_encodings.values()):
                raise ValueError("Camera doesn't offer %s" %
                                 (label(encoding), ))
        requested = encoding or self.config
        new_active = resolve(requested, self.available())
        if apply is not None and new_active != self.active():
            apply(requested)
        else:
            self.usc_imager.j["v4l2_encoding"] = requested
        self.override = encoding

    def cache_sn_save(self, cachej_sn):
        # Camera wasn't queried: keep whatever was saved before
        if not self.probed:
            return
        save_encoding(cachej_sn, self.override)
