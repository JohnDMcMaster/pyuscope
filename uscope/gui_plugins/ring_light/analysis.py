"""
Post processing of a lighting angle sweep (Qt free)

Frames are added one at a time (streaming: memory doesn't grow with the
number of positions), linearized assuming gamma 2.2. Each frame carries the
image angle its light comes from (degrees counterclockwise from image right)

Maps written by RotationAnalysis.write():
    max.jpg          Brightest over all angles: every edge / scratch at once
    min.jpg          Darkest over all angles: glints removed, mostly surface color
    mean.jpg         Average: about the whole ring lit at once
    range.jpg        (max - min) / mean: how strongly a spot reacts to the
                     lighting direction (texture, edges, defects)
    slope_dir.jpg    1st harmonic over angle. Hue: the image direction the
                     spot is lit best from (its tilt), brightness: how strongly
    linear_feat.jpg  2nd harmonic over angle: lit from two opposite sides
                     (grooves, scratches). Hue: the axis of the light that
                     catches it (perpendicular to a groove), repeating every
                     180 degrees; brightness: strength
slope_dir / linear_feat have a color wheel legend in the bottom right corner
"""

import math
import os

import cv2
import numpy as np

GAMMA = 2.2
MAPS = ("max", "min", "mean", "range", "slope_dir", "linear_feat")


def _to8(x):
    return (255 * np.clip(x, 0, 1)**(1 / GAMMA) + 0.5).astype(np.uint8)


def _norm(x, pct):
    scale = np.percentile(x, pct)
    return x / scale if scale > 0 else x


class RotationAnalysis:
    def __init__(self):
        self.n = 0
        self.max = None
        self.min = None
        self.sum = None
        self.f1 = None
        self.f2 = None

    def add(self, bgr, angle_deg):
        """bgr: 8 bit BGR frame, angle_deg: image angle of the light"""
        lin = (bgr.astype(np.float32) / 255)**GAMMA
        gray = lin.mean(axis=2)
        a = math.radians(angle_deg)
        if self.n == 0:
            self.max = lin.copy()
            self.min = lin.copy()
            self.sum = lin.copy()
            self.f1 = np.zeros(gray.shape, np.complex64)
            self.f2 = np.zeros(gray.shape, np.complex64)
        else:
            np.maximum(self.max, lin, out=self.max)
            np.minimum(self.min, lin, out=self.min)
            self.sum += lin
        self.f1 += gray * np.complex64(complex(math.cos(a), math.sin(a)))
        self.f2 += gray * np.complex64(
            complex(math.cos(2 * a), math.sin(2 * a)))
        self.n += 1

    def _hue_map(self, f, k, dc):
        """
        Hue: angle of the k-th harmonic / k (image direction, 0 = right,
        counterclockwise), value: amplitude relative to the mean
        """
        amp = np.abs(f) / self.n / dc
        ang = np.angle(f) % (2 * math.pi)
        hsv = np.empty(f.shape + (3, ), np.uint8)
        # OpenCV hue: 0..180
        hsv[..., 0] = (ang / (2 * math.pi) * 180).astype(np.uint8) % 180
        hsv[..., 1] = 255
        hsv[..., 2] = (255 * np.clip(_norm(amp, 99), 0, 1)).astype(np.uint8)
        img = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
        self._legend(img, k)
        return img

    @staticmethod
    def _legend(img, k):
        """Color wheel: hue at image angle t is the color of direction t"""
        h, w = img.shape[:2]
        r = max(24, min(h, w) // 14)
        cx, cy = w - r - r // 3, h - r - r // 3
        yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
        # Image y grows down: counterclockwise angle uses -yy
        t = (np.arctan2(-yy, xx) * k) % (2 * math.pi)
        inside = xx**2 + yy**2 <= r * r
        hsv = np.zeros(xx.shape + (3, ), np.uint8)
        hsv[..., 0] = (t / (2 * math.pi) * 180).astype(np.uint8) % 180
        hsv[..., 1] = 255
        hsv[..., 2] = 255
        wheel = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
        roi = img[cy - r:cy + r + 1, cx - r:cx + r + 1]
        roi[inside] = wheel[inside]
        cv2.circle(img, (cx, cy), r, (0, 0, 0), max(1, r // 12), cv2.LINE_AA)

    def write(self, out_dir):
        """Write the maps (see module doc). Returns the files written"""
        assert self.n, "no frames"
        os.makedirs(out_dir, exist_ok=True)
        mean = self.sum / self.n
        dc = mean.mean(axis=2) + 1e-4
        maps = {
            "max": _to8(_norm(self.max, 99.5)),
            "min": _to8(_norm(self.min, 99.5)),
            "mean": _to8(_norm(mean, 99.5)),
            "range": _to8(
                _norm((self.max - self.min).mean(axis=2) / dc, 99)),
            # Harmonic k of the angle: phase / k is the direction, so the
            # 2nd harmonic hue repeats every 180 degrees (an orientation)
            "slope_dir": self._hue_map(self.f1, 1, dc),
            "linear_feat": self._hue_map(self.f2, 2, dc),
        }
        ret = []
        for name in MAPS:
            fn = os.path.join(out_dir, name + ".jpg")
            cv2.imwrite(fn, maps[name], [cv2.IMWRITE_JPEG_QUALITY, 92])
            ret.append(fn)
        return ret
