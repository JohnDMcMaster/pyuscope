from uscope.util import add_bool_arg
from uscope.scan_util import index_scan_images, is_tif_scan
import os
from PIL import Image
import struct
from uscope.util import readj
import math
import uuid

Image.MAX_IMAGE_PIXELS = None

# Default canvas bound for previews (ex: web). ~100 MB as RGB
PREVIEW_MAX_PIXELS = 32 * 1000 * 1000
# libjpeg's JPEG_MAX_DIMENSION is slightly less than the 16-bit limit.
JPEG_MAX_DIM = 65500
# Processed outputs are nested below the scan (ex: hdr/stack/ff1)
# These subdirectories are something else
NOT_IMAGE_DIRS = ("summary", "fiji", "tmp_intermediate")


class HugeImage(Exception):
    pass


class HugeJPEG(HugeImage):
    pass


class HugeTIF(HugeImage):
    pass


class QuickPanoInputError(ValueError):
    """
    The images can't be quick panoed as they are
    Ex: several images per tile, incomplete scan, missing metadata
    """
    pass


# FIXME: for some reason this doesn't work on .tif images
def write_html_viewer(iindex, output_filename=None):
    if output_filename is None:
        output_filename = os.path.join(iindex["dir"], "index.html")

    assert iindex[
        "flat"], "HTML viewer only supported on final level image set"

    out = """\
<!DOCTYPE html>
<html lang="en">

<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Labsmore Capture Grid View</title>
    <style>
        body {
            font-family: Arial, Helvetica, sans-serif;
            color: gray;
            background-color: #000000;
        }
        table {
            border-collapse: collapse;
        }

        table,
        th,
        td {
            border: 5px solid #000000;
        }

        th,
        td {
            padding: 0px;
            text-align: center;
        }

        img {
            width: 110px;
        }
    </style>
</head>

<body>
    <h2><center>Labsmore Grid Viewer</center></h2>
"""
    if is_tif_scan(iindex["dir"]):
        out += "WARNING: HTML viewer only works reliably with .jpg (have .tif)<br>\n"
    out += """
    <table>
        <tbody>
        """

    for row in range(iindex["rows"]):
        out += """\
            <tr>
"""
        for col in range(iindex["cols"]):
            if (col, row) not in iindex["crs"]:
                out += "<td></td>\n"
                continue
            fn_rel = iindex["crs"][(col, row)]["basename"]
            out += f"""\
            <td><img src="{fn_rel}"></td>
"""
        out += """\
            </tr>
"""
    out += """\
        </tbody>
    </table>
</body>

</html>
"""
    with open(output_filename, "w") as f:
        f.write(out)


def write_snapshot_grid(iindex, output_filename=None):
    if output_filename is None:
        d = os.path.join(iindex["dir"], "summary")
        if not os.path.exists(d):
            os.mkdir(d)
        output_filename = os.path.join(iindex["dir"], "summary", "tiles.jpg")

    assert iindex[
        "flat"], "Single image only supported on final level image set"

    print('Calculating dimensions...')

    #with Image.open(fns_in[0]) as im0:
    this0 = next(iter(iindex["crs"].values()))
    im0 = Image.open(os.path.join(iindex["dir"], this0["basename"]))
    spacing = int(im0.height * 0.05)
    w = im0.size[0] * iindex["cols"] + spacing * (iindex["cols"] - 1)
    h = im0.size[1] * iindex["rows"] + spacing * (iindex["rows"] - 1)
    dst = Image.new(im0.mode, (w, h))

    if output_filename.find('.jpg') >= 0:
        if w >= 2**16 or h >= 2**16:
            raise HugeJPEG('Image exceeds maximum JPEG w/h')
        # think this was tiff, not jpg...?
        if w * h >= 2**32:
            raise HugeJPEG('Image exceeds maximum JPEG size')

    for this in iindex["images"].values():
        x = im0.width * this["col"] + spacing * this["col"]
        # lower left vs uppper left coordinate systems
        row0 = iindex["rows"] - this["row"] - 1
        y = im0.height * row0 + spacing * row0
        im = Image.open(os.path.join(iindex["dir"], this["basename"]))
        dst.paste(im, (x, y))

    print(('Saving %s...' % (output_filename, )))
    try:
        dst.save(output_filename, quality=95)
    # File "/usr/lib/python2.7/dist-packages/PIL/TiffImagePlugin.py", line 550, in _pack
    #   return struct.pack(self._endian + fmt, *values)
    # struct.error: 'L' format requires 0 <= number <= 4294967295
    except struct.error:
        try:
            os.remove(output_filename)
        except OSError:
            pass
        raise HugeTIF("Failed to save image of size %uw x %uh" % (w, h))
    print('Done!')


def rotated_size(width, height, rotation_ccw):
    """
    Upper bound of the image size after Image.rotate(expand=True)
    """
    theta = math.radians(rotation_ccw)
    c = abs(math.cos(theta))
    s = abs(math.sin(theta))
    # Pillow rounds each edge outwards about the image center.
    def expanded(size, span):
        return math.ceil((size + span) / 2) - math.floor((size - span) / 2)
    return (expanded(width, width * c + height * s),
            expanded(height, width * s + height * c))


class QuickPano:
    def __init__(self, iindex, output_filename=None, max_pixels=None):
        """
        max_pixels: shrink the mosaic so the canvas has at most this many pixels
        (and fits in a JPEG). None: full resolution
        """
        self.iindex = iindex
        self.verbose = False
        if max_pixels is not None and max_pixels < 1:
            raise ValueError(f"Invalid max_pixels {max_pixels}")
        self.max_pixels = max_pixels
        self.scale = 1.0

        if output_filename is None:
            d = os.path.join(iindex["dir"], "summary")
            os.makedirs(d, exist_ok=True)
            output_filename = os.path.join(iindex["dir"], "summary",
                                           "quick_pano.jpg")
        self.output_filename = output_filename

    def load_scan_json(self):
        """
        Look for scan JSON in parent directory
        This might be processed data
        """
        d = self.iindex["dir"]
        while True:
            scan_fn = os.path.join(d, "uscan.json")
            if os.path.exists(scan_fn):
                break
            parent = os.path.dirname(d)
            if parent == d:
                raise QuickPanoInputError("Failed to find uscan.json")
            d = parent
        self.uscan = readj(scan_fn)

        # Processed (stacked, HDR) tiles came from several captures
        # at (nearly) the same position => average them
        positions = {}
        for info in self.uscan.get("files", {}).values():
            if "col" not in info or "position" not in info:
                continue
            positions.setdefault((info["col"], info["row"]),
                                 []).append(info["position"])
        missing = sorted(set(positions) - set(self.iindex["crs"]))
        if missing:
            raise QuickPanoInputError(
                f"Incomplete image set in {self.iindex['dir']}: missing tiles (col, row) {missing[:8]}"
            )

        self.cr2info = {}
        for (col, row), this in self.iindex["crs"].items():
            if (col, row) not in positions:
                raise QuickPanoInputError(
                    f"uscan.json has no position for {this['basename']}")
            xys = positions[(col, row)]
            self.cr2info[(col, row)] = {
                "col": col,
                "row": row,
                "position": {
                    "x": sum(xy["x"] for xy in xys) / len(xys),
                    "y": sum(xy["y"] for xy in xys) / len(xys),
                },
                "filename": os.path.join(self.iindex["dir"],
                                         this["basename"]),
            }

    def get_pixel_per_mm(self):
        um_per_pixel = self.uscan.get("pconfig", {}).get("app", {}).get(
            "objective", {}).get("um_per_pixel")
        if um_per_pixel:
            return 1000 / um_per_pixel
        for k in ("points-xy3p", "points-xy2p"):
            pixels_per_mm = (self.uscan.get(k) or {}).get("axes", {}).get(
                "x", {}).get("pixels_per_mm")
            if pixels_per_mm:
                return pixels_per_mm
        raise QuickPanoInputError(
            "uscan.json has no image scale (pconfig.app.objective.um_per_pixel)"
        )

    def is_jpeg(self):
        return os.path.splitext(
            self.output_filename)[1].lower() in (".jpg", ".jpeg")

    def calc_dimensions(self):
        """
        Return full resolution canvas (width, height) and set the canvas scale
        Only reads a tile header: nothing canvas sized is allocated
        """
        self.verbose and print('Calculating dimensions...')

        # All tiles are the same size
        this0 = self.cr2info[min(self.cr2info)]
        with Image.open(this0["filename"]) as im0:
            self.tile_size = im0.size
            self.mode = im0.mode
        tile_width, tile_height = self.tile_size

        # Calculate max width, height
        # Note: there are some coordinate flips here, but since relative doesn't matter
        self.x0 = float("+inf")
        self.x1 = float("-inf")
        self.y0 = float("+inf")
        self.y1 = float("-inf")
        self.pixel_per_mm = self.get_pixel_per_mm()
        width_mm = tile_width / self.pixel_per_mm
        self.height_mm = tile_height / self.pixel_per_mm
        for info in self.cr2info.values():
            self.verbose and print(info)
            self.x0 = min(info["position"]["x"], self.x0)
            self.x1 = max(info["position"]["x"] + width_mm, self.x1)
            self.y0 = min(info["position"]["y"], self.y0)
            self.y1 = max(info["position"]["y"] + self.height_mm, self.y1)
        self.verbose and print(self.x0, self.x1, self.y0, self.y1)
        dx = abs(self.x1 - self.x0)
        dy = abs(self.y1 - self.y0)
        self.verbose and print(self.pixel_per_mm, dx, dy)
        global_width = int(math.ceil(dx * self.pixel_per_mm))
        global_height = int(math.ceil(dy * self.pixel_per_mm))
        # Rotated tiles are pasted expanded from their upper left
        # (see fill_dst_rotate) => room for the last ones
        rotation_ccw = self.get_rotation_ccw()
        if rotation_ccw:
            rotated_width, rotated_height = rotated_size(
                tile_width, tile_height, rotation_ccw)
            global_width += max(0, rotated_width - tile_width)
            global_height += max(0, rotated_height - tile_height)
        self.verbose and print(
            f"Calculate image size: {global_width}w x {global_height}h")
        if global_width <= 0 or global_height <= 0:
            raise QuickPanoInputError("Invalid mosaic dimensions")

        self.scale = 1.0
        if self.max_pixels is not None:
            # A very thin mosaic still has at least one row/column.
            self.scale = min(
                1.0, self.max_pixels / max(global_width, global_height),
                math.sqrt(self.max_pixels / (global_width * global_height)))
            if self.is_jpeg():
                self.scale = min(self.scale, JPEG_MAX_DIM / global_width,
                                 JPEG_MAX_DIM / global_height)
        return global_width, global_height

    def new_dst(self):
        global_width, global_height = self.calc_dimensions()
        width = max(1, int(global_width * self.scale))
        height = max(1, int(global_height * self.scale))
        if self.scale < 1.0:
            print(
                f'"Quick pano": {global_width}w x {global_height}h => preview {width}w x {height}h'
            )

        if self.is_jpeg():
            if width > JPEG_MAX_DIM or height > JPEG_MAX_DIM:
                raise HugeJPEG('Image exceeds maximum JPEG w/h')
            # think this was tiff, not jpg...?
            if width * height >= 2**32:
                raise HugeJPEG('Image exceeds maximum JPEG size')

        self.dst = Image.new(self.mode, (width, height))

    def image_coordinate(self, col, row):
        """
        Return image upper left "paste" coordinate
        Note image coordinate system upper left but CNC coordinate lower left
        """
        info = self.cr2info[(col, row)]
        pixel_per_mm = self.pixel_per_mm * self.scale
        x = int((info["position"]["x"] - self.x0) * pixel_per_mm)
        # y coordinate flip for differing origin
        y = int((self.y1 - info["position"]["y"] - self.height_mm) *
                pixel_per_mm)
        return (x, y)

    def load_tile(self, info):
        """
        Return the tile reduced to the canvas scale
        Shrinking first keeps rotation and paste work proportional to the canvas
        """
        im = Image.open(info["filename"])
        if self.scale >= 1.0:
            # Also closes the file
            im.load()
            return im
        size = (max(1, int(round(im.width * self.scale))),
                max(1, int(round(im.height * self.scale))))
        # JPEG: decode at a reduced size (no-op for other formats)
        im.draft(im.mode, size)
        return im.resize(size, Image.BILINEAR, reducing_gap=3.0)

    def get_overlaps(self):
        # We could also calculate this from points by regression
        point_gen = self.uscan.get("points-xy3p")
        if point_gen is None:
            point_gen = self.uscan.get("points-xy2p")
        if point_gen is None:
            print("WARNING: quick pano failed to calculate expected overlap")
            return {}
        ret = {}
        for axis in "xy":
            ret[axis] = {
                # floor better to guarantee overlap
                "overlap_pixels":
                int(point_gen["axes"][axis]["overlap_fraction"] *
                    point_gen["axes"][axis]["view_pixels"])
            }
        return ret

    def get_rotation_ccw(self):
        """
        Get the amount the image needs to be rotated CCW in order to give a square image

        Example
        If the camera is rotated -3 degrees CCW (3 degrees CW), a +3 degree correction CCW is needed
        This value will be +3 degrees
        See Image.rotate()
        """
        return self.uscan.get("pconfig", {}).get("calibration",
                                         {}).get("optics",
                                                 {}).get("rotation_ccw")

    def fill_dst_simple(self):
        """
        Paste images in simplified manner
        Directly at coordinates, no rotation / alpha required
        """
        print('"Quick pano": fast w/o rotation')
        # Fill from bottom up such that upper left is on top
        for row in range(self.iindex["rows"]):
            row = self.iindex["rows"] - row - 1
            for col in range(self.iindex["cols"]):
                col = self.iindex["cols"] - col - 1
                #for this in self.iindex["images"].values():
                # col, row = this["col"], this["row"]
                if (col, row) not in self.cr2info:
                    continue
                info = self.cr2info[(col, row)]
                x, y = self.image_coordinate(col, row)
                self.verbose and print(f"{row}r {col}c => {x} x {y} y")
                self.dst.paste(self.load_tile(info), (x, y))

    def fill_dst_rotate(self):
        overlaps = self.get_overlaps()
        rotation_ccw = self.get_rotation_ccw()
        # print("overlaps", overlaps)
        # Half each side of image
        # Need a few percent of overlap to ensure no gaps
        # TODO: calculate this based on rotation
        trim_x = int(
            overlaps.get("x", {}).get("overlap_pixels", 0) * 0.48 * self.scale)
        trim_y = int(
            overlaps.get("y", {}).get("overlap_pixels", 0) * 0.48 * self.scale)
        # print("x y", trim_x, trim_y)
        # print("rotation_ccw", rotation_ccw)
        print('"Quick pano": slower w/ rotation')

        # assert 0

        # Fill from bottom up such that upper left is on top
        for row in range(self.iindex["rows"]):
            print("  Row %u / %u" % (row + 1, self.iindex["rows"]))
            row = self.iindex["rows"] - row - 1
            for col in range(self.iindex["cols"]):
                col = self.iindex["cols"] - col - 1
                # print("col", col, row)
                #for this in self.iindex["images"].values():
                # col, row = this["col"], this["row"]
                if (col, row) not in self.cr2info:
                    continue
                info = self.cr2info[(col, row)]
                x, y = self.image_coordinate(col, row)
                self.verbose and print(f"{row}r {col}c => {x} x {y} y")
                im = self.load_tile(info)

                # Rotate an opaque mask along with the tile so the new corners
                # stay transparent. No canvas sized RGBA copy
                mask = Image.new("L", im.size, 255).rotate(rotation_ccw,
                                                           Image.BICUBIC,
                                                           expand=True)
                im = im.rotate(rotation_ccw, Image.BICUBIC, expand=True)
                offset_x = 0
                offset_y = 0
                """
                if rotation_ccw > 0:
                    offset_x = -int(math.sin(rotation_ccw * 3.14 / 180) * im_orig.height)
                else:
                    offset_y = -int(math.sin(-rotation_ccw * 3.14 / 180) * im_orig.width)
                print("offsets", offset_x, offset_y)
                """

                crop_x0 = 0
                crop_x1 = im.width
                crop_y0 = 0
                crop_y1 = im.height
                if col > 0:
                    crop_x0 = trim_x
                    offset_x += crop_x0
                if row > 0:
                    crop_y0 = trim_y
                    offset_y += crop_y0
                if col < self.iindex["cols"] - 1:
                    crop_x1 -= trim_x
                if row < self.iindex["rows"] - 1:
                    crop_y1 -= trim_y
                # print("crop", crop_x0, crop_y0, crop_x1, crop_y1)
                box = (crop_x0, crop_y0, crop_x1, crop_y1)
                # print("paste", (x, y), (x + offset_x, y + offset_y))

                self.dst.paste(im.crop(box), (x + offset_x, y + offset_y),
                               mask.crop(box))

    def fill_dst(self):
        if self.get_rotation_ccw():
            self.fill_dst_rotate()
        else:
            self.fill_dst_simple()

    def save(self):
        """
        Write then rename: readers never see a partial file
        """
        self.verbose and print(('Saving %s...' % (self.output_filename, )))
        d = os.path.dirname(os.path.abspath(self.output_filename))
        os.makedirs(d, exist_ok=True)
        # Same directory (atomic rename). Hidden but keeps the extension
        # so Pillow picks the right format
        fn_tmp = os.path.join(
            d, ".tmp_%s_%s" %
            (uuid.uuid4().hex, os.path.basename(self.output_filename)))
        try:
            self.dst.save(fn_tmp, quality=95)
            os.replace(fn_tmp, self.output_filename)
        # File "/usr/lib/python2.7/dist-packages/PIL/TiffImagePlugin.py", line 550, in _pack
        #   return struct.pack(self._endian + fmt, *values)
        # struct.error: 'L' format requires 0 <= number <= 4294967295
        except struct.error:
            raise HugeTIF("Failed to save image of size %uw x %uh" %
                          (self.dst.width, self.dst.height))
        finally:
            if os.path.exists(fn_tmp):
                os.remove(fn_tmp)

    def run(self):
        if not self.iindex["flat"]:
            raise QuickPanoInputError(
                f"Quick pano needs one image per tile but {self.iindex['dir']} has stacks / HDR / stabilization: composite them first"
            )
        self.load_scan_json()
        wafer = self.uscan.get("pconfig", {}).get("points-xy3p", {}).get("wafer")
        if not wafer and len(self.cr2info) != self.iindex["rows"] * self.iindex["cols"]:
            raise QuickPanoInputError("Incomplete tile grid")
        self.new_dst()
        self.fill_dst()
        self.save()
        self.verbose and print('Done!')


def write_quick_pano(*args, **kwargs):
    QuickPano(*args, **kwargs).run()


def _index_or_none(d):
    try:
        return index_scan_images(d)
    # Unrelated images (ex: fiji/stitched.tif)
    except (AssertionError, ValueError):
        return None


def _is_below(d, parent):
    return d.startswith(parent + os.sep)


def find_quick_pano_input(scan_dir):
    """
    Return the index of the flat (one image per tile) image set of a scan

    Flat scans use the captured tiles. Stacked / HDR / stabilized scans need a
    completed processed output (ex: stack/ or hdr/stack/ff1/). Rather than
    picking one slice or guessing between outputs, raise QuickPanoInputError
    """
    scan_dir = os.path.realpath(scan_dir)
    uscan_fn = os.path.join(scan_dir, "uscan.json")
    if not os.path.exists(uscan_fn):
        raise QuickPanoInputError(
            f"{os.path.basename(scan_dir)} is not a scan (no uscan.json)")
    uscan = readj(uscan_fn)
    # Older scans don't record a status
    status = uscan.get("status", "complete")
    if status != "complete":
        raise QuickPanoInputError(
            f"Scan is incomplete (status: {status}): quick pano needs a complete scan"
        )
    root = _index_or_none(scan_dir)
    if not root or not root["images"]:
        raise QuickPanoInputError("Scan has no tile images")
    tiles = set((info["col"], info["row"])
                for info in uscan.get("files", {}).values() if "col" in info)
    if not tiles:
        tiles = set(root["crs"])

    def missing_tiles(iindex):
        return sorted(tiles - set(iindex["crs"]))

    if root["flat"]:
        missing = missing_tiles(root)
        if missing:
            raise QuickPanoInputError(
                f"Scan is incomplete: missing tiles (col, row) {missing[:8]}")
        return root

    kinds = ", ".join(k for k in ("stacks", "hdrs", "stabilization")
                      if root[k])
    complete = []
    partial = []
    for d, dirs, _files in os.walk(scan_dir):
        dirs[:] = sorted(x for x in dirs
                         if not x.startswith(".") and x not in NOT_IMAGE_DIRS)
        if d == scan_dir:
            continue
        iindex = _index_or_none(d)
        if not iindex or not iindex["images"] or not iindex["flat"]:
            continue
        # Also catches c000_r000.jpg + c000_r000.tif
        if missing_tiles(iindex) or len(iindex["images"]) != len(
                iindex["crs"]):
            partial.append(d)
        else:
            complete.append(iindex)

    def rel(d):
        return os.path.relpath(d, scan_dir)

    if not complete:
        msg = f"Scan has several images per tile ({kinds}): process (composite) it before making a quick pano"
        if partial:
            msg += "; incomplete processed output: " + ", ".join(
                rel(d) for d in partial)
        raise QuickPanoInputError(msg)
    found = ", ".join(rel(iindex["dir"]) for iindex in complete)
    # Written by the pipeline once every step is done
    if not os.path.exists(os.path.join(scan_dir, "processing.json")):
        raise QuickPanoInputError(
            f"Scan processing has not finished (no processing.json); found {found}"
        )
    # Each step nests its output below the previous one
    # => one chain whose deepest directory is the final output
    complete.sort(key=lambda iindex: iindex["dir"].count(os.sep))
    final = complete[-1]["dir"]
    for iindex in complete[:-1]:
        if not _is_below(final, iindex["dir"]):
            raise QuickPanoInputError(
                f"Ambiguous processed outputs: {found}")
    # Ex: stack/ incomplete but fixed in stack/fix/ is fine
    others = [d for d in partial if not _is_below(final, d)]
    if others:
        raise QuickPanoInputError(
            f"Ambiguous processed outputs: {found}; incomplete: " +
            ", ".join(rel(d) for d in others))
    return complete[-1]


def write_scan_quick_pano(scan_dir,
                          output_filename=None,
                          max_pixels=PREVIEW_MAX_PIXELS):
    """
    Write a bounded size quick pano of a scan directory (default: summary/quick_pano.jpg)
    The scan may have been processed (stacked, HDR): see find_quick_pano_input()
    Return the image directory used
    """
    iindex = find_quick_pano_input(scan_dir)
    if output_filename is None:
        output_filename = os.path.join(scan_dir, "summary", "quick_pano.jpg")
    QuickPano(iindex, output_filename=output_filename,
              max_pixels=max_pixels).run()
    return iindex["dir"]


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Test")
    add_bool_arg(parser, "--html", default=True)
    add_bool_arg(parser, "--snapshot-grid", default=True)
    add_bool_arg(parser, "--quick-pano", default=True)
    parser.add_argument("dir_in")
    args = parser.parse_args()

    iindex = index_scan_images(args.dir_in)

    if args.html:
        write_html_viewer(iindex)

    if args.snapshot_grid:
        write_snapshot_grid(iindex)

    if args.tile_image:
        write_quick_pano(iindex)


if __name__ == "__main__":
    main()
