"""
EXIF for files written outside of PIL (ex: OpenCV 16 bit .tif / .png)

exif_bytes are piexif.dump() style: b"Exif\\0\\0" + TIFF structure
Only the descriptive tags are carried: the Exif and GPS IFDs plus a few
0th IFD text tags. Structural tags (size, strips etc) belong to the file
"""

import os
import struct
import zlib

import piexif
from PIL import Image, TiffImagePlugin

EXIF_HEADER = b"Exif\x00\x00"
EXIF_IFD_POINTER = 34665
GPS_IFD_POINTER = 34853
# Descriptive 0th IFD tags safe to copy between files
ZEROTH_TAGS = (
    270,  # ImageDescription
    271,  # Make
    272,  # Model
    305,  # Software
    306,  # DateTime
    315,  # Artist
    33432,  # Copyright
)

# TIFF type: (struct format of one value, values per element)
TYPE_FORMATS = {
    1: ("B", 1),  # BYTE
    2: ("B", 1),  # ASCII
    3: ("H", 1),  # SHORT
    4: ("L", 1),  # LONG
    5: ("L", 2),  # RATIONAL
    6: ("b", 1),  # SBYTE
    7: ("B", 1),  # UNDEFINED
    8: ("h", 1),  # SSHORT
    9: ("l", 1),  # SLONG
    10: ("l", 2),  # SRATIONAL
    11: ("f", 1),  # FLOAT
    12: ("d", 1),  # DOUBLE
}


def _exif_dict(exif_bytes):
    """Descriptive tags only: {"0th": {}, "Exif": {}, "GPS": {}}"""
    loaded = piexif.load(exif_bytes)
    return {
        "0th": {
            tag: value
            for tag, value in loaded.get("0th", {}).items()
            if tag in ZEROTH_TAGS
        },
        "Exif": dict(loaded.get("Exif", {})),
        "GPS": dict(loaded.get("GPS", {})),
    }


def _flatten(value, tiff_type):
    """piexif value => (count, [numbers]) or (count, bytes)"""
    if tiff_type == 2:
        if isinstance(value, str):
            value = value.encode("utf-8")
        value = bytes(value)
        if not value.endswith(b"\x00"):
            value += b"\x00"
        return len(value), value
    if tiff_type in (1, 6, 7) and isinstance(value, (bytes, bytearray)):
        return len(value), bytes(value)
    if tiff_type in (5, 10):
        # (n, d) or ((n, d), ...)
        if isinstance(value[0], int):
            value = (value, )
        return len(value), [x for pair in value for x in pair]
    if isinstance(value, (int, float)):
        value = (value, )
    return len(value), list(value)


def _encode_value(endian, tiff_type, value):
    """(count, packed bytes) for an IFD entry"""
    count, flat = _flatten(value, tiff_type)
    if isinstance(flat, bytes):
        return count, flat
    fmt, _per = TYPE_FORMATS[tiff_type]
    return count, struct.pack(endian + fmt * len(flat), *flat)


class _IFDWriter:
    """Appends IFDs and their out of line values to a TIFF file image"""

    def __init__(self, buf, endian):
        self.buf = buf
        self.endian = endian

    def align(self):
        if len(self.buf) % 2:
            self.buf += b"\x00"

    def append(self, data):
        self.align()
        offset = len(self.buf)
        self.buf += data
        return offset

    def entry(self, tag, tiff_type, count, data):
        """12 byte IFD entry, appending data that doesn't fit inline"""
        if len(data) <= 4:
            value = data.ljust(4, b"\x00")
        else:
            value = struct.pack(self.endian + "L", self.append(data))
        return struct.pack(self.endian + "HHL", tag, tiff_type,
                           count) + value

    def write_ifd(self, entries, next_ifd=0):
        """entries: [(tag, raw 12 byte entry)]. Returns the IFD offset"""
        entries = sorted(entries)
        data = struct.pack(self.endian + "H", len(entries))
        data += b"".join(raw for _tag, raw in entries)
        data += struct.pack(self.endian + "L", next_ifd)
        return self.append(data)

    def tag_entries(self, tags, ifd_name):
        ret = []
        for tag, value in tags.items():
            info = piexif.TAGS[ifd_name].get(tag)
            if info is None:
                continue
            tiff_type = info["type"]
            count, data = _encode_value(self.endian, tiff_type, value)
            ret.append((tag, self.entry(tag, tiff_type, count, data)))
        return ret


def embed_exif_tiff(fn, exif_bytes):
    """
    Add EXIF to a classic (not Big) TIFF written by another library
    IFD0 is rewritten at the end of the file with the extra tags
    """
    exif = _exif_dict(exif_bytes)
    with open(fn, "rb") as f:
        buf = bytearray(f.read())
    endian = {b"II": "<", b"MM": ">"}.get(bytes(buf[0:2]))
    if endian is None or struct.unpack(endian + "H", buf[2:4])[0] != 42:
        raise ValueError(f"{fn}: not a classic TIFF")
    ifd0 = struct.unpack(endian + "L", buf[4:8])[0]
    n = struct.unpack(endian + "H", buf[ifd0:ifd0 + 2])[0]
    entries = {}
    for i in range(n):
        start = ifd0 + 2 + i * 12
        tag = struct.unpack(endian + "H", buf[start:start + 2])[0]
        entries[tag] = bytes(buf[start:start + 12])
    next_ifd = struct.unpack(endian + "L",
                             buf[ifd0 + 2 + n * 12:ifd0 + 6 + n * 12])[0]
    # Old EXIF pointers would be stale
    entries.pop(EXIF_IFD_POINTER, None)
    entries.pop(GPS_IFD_POINTER, None)

    writer = _IFDWriter(buf, endian)
    for tag, raw in writer.tag_entries(exif["0th"], "0th"):
        entries.setdefault(tag, raw)
    for name, pointer in (("Exif", EXIF_IFD_POINTER), ("GPS",
                                                       GPS_IFD_POINTER)):
        if not exif[name]:
            continue
        offset = writer.write_ifd(writer.tag_entries(exif[name], name))
        entries[pointer] = writer.entry(pointer, 4, 1,
                                        struct.pack(endian + "L", offset))
    new_ifd0 = writer.write_ifd(list(entries.items()), next_ifd=next_ifd)
    buf[4:8] = struct.pack(endian + "L", new_ifd0)
    _replace(fn, bytes(writer.buf))


def embed_exif_png(fn, exif_bytes):
    """Add an eXIf chunk before the image data"""
    payload = exif_bytes
    if payload.startswith(EXIF_HEADER):
        payload = payload[len(EXIF_HEADER):]
    with open(fn, "rb") as f:
        buf = f.read()
    if buf[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{fn}: not a PNG")
    pos = 8
    out = [buf[:8]]
    inserted = False
    while pos < len(buf):
        length = struct.unpack(">L", buf[pos:pos + 4])[0]
        ctype = buf[pos + 4:pos + 8]
        end = pos + 12 + length
        if ctype == b"eXIf":
            pos = end
            continue
        if ctype == b"IDAT" and not inserted:
            out.append(
                struct.pack(">L", len(payload)) + b"eXIf" + payload +
                struct.pack(">L", zlib.crc32(b"eXIf" + payload)))
            inserted = True
        out.append(buf[pos:end])
        pos = end
    _replace(fn, b"".join(out))


def embed_exif(fn, exif_bytes):
    """Add EXIF to an already written .tif / .png / .jpg. No-op if None"""
    if not exif_bytes:
        return
    ext = os.path.splitext(fn)[1].lower()
    if ext in (".tif", ".tiff"):
        embed_exif_tiff(fn, exif_bytes)
    elif ext == ".png":
        embed_exif_png(fn, exif_bytes)
    elif ext in (".jpg", ".jpeg"):
        piexif.insert(exif_bytes, fn)
    else:
        raise ValueError(f"{fn}: can't embed EXIF in {ext}")


def _replace(fn, data):
    tmp = fn + ".exif.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, fn)


def _plain(value):
    if isinstance(value, TiffImagePlugin.IFDRational):
        return (value.numerator, value.denominator)
    if isinstance(value, tuple):
        return tuple(_plain(v) for v in value)
    return value


def read_exif_bytes(fn):
    """
    piexif style EXIF of an image file (any depth), None if it has none
    Only descriptive tags: see _exif_dict()
    """
    with Image.open(fn) as im:
        raw = im.info.get("exif")
        if raw is None and im.format == "TIFF":
            exif = im.getexif()
            tags = {
                "0th": {
                    tag: _plain(exif[tag])
                    for tag in ZEROTH_TAGS if tag in exif
                },
                "Exif": {
                    tag: _plain(value)
                    for tag, value in exif.get_ifd(EXIF_IFD_POINTER).items()
                    if tag in piexif.TAGS["Exif"]
                },
                "GPS": {
                    tag: _plain(value)
                    for tag, value in exif.get_ifd(GPS_IFD_POINTER).items()
                    if tag in piexif.TAGS["GPS"]
                },
            }
            if not any(tags.values()):
                return None
            return piexif.dump(tags)
    if raw is None:
        return None
    if not raw.startswith(EXIF_HEADER):
        raw = EXIF_HEADER + raw
    exif = _exif_dict(raw)
    if not any(exif.values()):
        return None
    return piexif.dump(exif)
