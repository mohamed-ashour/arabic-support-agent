"""Customer screenshots: the actual file type is checked and metadata stripped before the model sees one.

Only JPEG, PNG and WebP, at most three per message and 10 MB each. The
file's own bytes decide its type; Chatwoot's declared content type and the file name are ignored.
Stripping is structural, standard library only: the image data is copied untouched and every
container-level metadata block (EXIF with GPS and device, XMP, comments, text chunks, ICC
profiles, trailers after the end of the image) is dropped. Pixels are never decoded here, so
whether an image is *readable* is the model's call, not this module's.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

MAX_IMAGES = 3
MAX_IMAGE_BYTES = 10 * 1024 * 1024


class ImageRejected(ValueError):
    """``reason`` is a short code for logs and the staff note: never customer content."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class PreparedImage:
    mime_type: str
    data: bytes


def prepare_image(data: bytes) -> PreparedImage:
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageRejected("too_large")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return PreparedImage("image/png", _png(data))
    if data.startswith(b"\xff\xd8\xff"):
        return PreparedImage("image/jpeg", _jpeg(data))
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return PreparedImage("image/webp", _webp(data))
    raise ImageRejected("unsupported_type")


# PNG: critical chunks plus the ancillary chunks that change how pixels render. Text, eXIf, tIME,
# iCCP, pHYs and animation chunks are dropped; an unknown critical chunk makes the file unusable.
_PNG_KEEP = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"sBIT"}


def _png(data: bytes) -> bytes:
    out = [data[:8]]
    pos, first = 8, True
    while True:
        if pos + 12 > len(data):
            raise ImageRejected("truncated")
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > len(data):
            raise ImageRejected("truncated")
        body = data[pos + 4:end - 4]
        if zlib.crc32(body) != struct.unpack(">I", data[end - 4:end])[0]:
            raise ImageRejected("corrupt")
        if first and kind != b"IHDR":
            raise ImageRejected("corrupt")
        first = False
        if kind in _PNG_KEEP:
            out.append(data[pos:end])
        elif kind[:1].isupper():
            raise ImageRejected("corrupt")
        pos = end
        if kind == b"IEND":  # anything after the end of the image is dropped with the metadata
            break
    if not any(chunk[4:8] == b"IDAT" for chunk in out[1:]):
        raise ImageRejected("corrupt")
    return b"".join(out)


# JPEG: keep JFIF (APP0) and Adobe (APP14, needed to decode colour correctly); drop every other
# APPn — EXIF/XMP (APP1), ICC and MPF (APP2), IPTC (APP13) — and comments. Everything from the
# first scan to the FIRST end-of-image marker is image data and is copied untouched; entropy-coded
# data stuffs every 0xFF, so that marker cannot occur inside it. Whatever follows is dropped:
# multi-picture phone photos append further JPEGs there, each with its own EXIF.
_SOF = set(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}


def _jpeg(data: bytes) -> bytes:
    out = [b"\xff\xd8"]
    pos, frame = 2, False
    while True:
        if pos + 4 > len(data) or data[pos] != 0xFF:
            raise ImageRejected("corrupt")
        while pos < len(data) and data[pos] == 0xFF:  # fill bytes
            pos += 1
        if pos + 3 > len(data):
            raise ImageRejected("truncated")
        marker = data[pos]
        pos += 1
        if marker == 0xD9 or marker == 0xD8 or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            raise ImageRejected("corrupt")  # end, restart or a second start before any scan
        length = struct.unpack(">H", data[pos:pos + 2])[0]
        end = pos + length
        if length < 2 or end > len(data):
            raise ImageRejected("truncated")
        segment = bytes([0xFF, marker]) + data[pos:end]
        if marker == 0xDA:
            if not frame:
                raise ImageRejected("corrupt")
            eoi = data.find(b"\xff\xd9", end)
            if eoi < 0:
                raise ImageRejected("truncated")
            out.append(segment + data[end:eoi + 2])
            return b"".join(out)
        if marker in _SOF:
            frame = True
        keep = (marker == 0xE0 and data[pos + 2:pos + 7] == b"JFIF\x00") or \
               (marker == 0xEE and data[pos + 2:pos + 7] == b"Adobe") or \
               not (0xE0 <= marker <= 0xEF or marker == 0xFE)
        if keep:
            out.append(segment)
        pos = end


# WebP: keep the image chunks, drop ICCP/EXIF/XMP and anything unknown, and clear the VP8X flags
# that announced them. Animated WebP is refused: the model would see one frame of a sequence.
_WEBP_IMAGE = {b"VP8 ", b"VP8L"}
_WEBP_KEEP = {b"VP8X", b"ALPH", *_WEBP_IMAGE}
_VP8X_ICC, _VP8X_EXIF, _VP8X_XMP, _VP8X_ANIMATION = 0x20, 0x08, 0x04, 0x02


def _webp(data: bytes) -> bytes:
    size = struct.unpack("<I", data[4:8])[0]
    if size < 4 or 8 + size > len(data):
        raise ImageRejected("truncated")
    pos, end, chunks = 12, 8 + size, []
    while pos < end:
        if pos + 8 > end:
            raise ImageRejected("truncated")
        kind = data[pos:pos + 4]
        length = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        stop = pos + 8 + length + (length & 1)
        if pos + 8 + length > end:
            raise ImageRejected("truncated")
        if kind in (b"ANIM", b"ANMF"):
            raise ImageRejected("animated")
        if kind in _WEBP_KEEP:
            chunk = bytearray(data[pos:min(stop, end)])
            if kind == b"VP8X":
                if length < 10:
                    raise ImageRejected("corrupt")
                if chunk[8] & _VP8X_ANIMATION:
                    raise ImageRejected("animated")
                chunk[8] &= ~(_VP8X_ICC | _VP8X_EXIF | _VP8X_XMP) & 0xFF
            if len(chunk) % 2:
                chunk += b"\x00"
            chunks.append(bytes(chunk))
        pos = stop
    if not any(c[:4] in _WEBP_IMAGE for c in chunks):
        raise ImageRejected("corrupt")
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body
