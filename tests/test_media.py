import struct
import unittest
import zlib

from agent.media import MAX_IMAGE_BYTES, ImageRejected, prepare_image


def png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(*extra: tuple[bytes, bytes]) -> bytes:
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    idat = zlib.compress(b"\x00\x7f")
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", ihdr)
            + b"".join(png_chunk(k, d) for k, d in extra)
            + png_chunk(b"IDAT", idat) + png_chunk(b"IEND", b""))


def png_chunk_types(data: bytes) -> list[bytes]:
    pos, kinds = 8, []
    while pos < len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kinds.append(data[pos + 4:pos + 8])
        pos += 12 + length
    return kinds


def jpeg_segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def jpeg(*segments: bytes) -> bytes:
    body = b"".join(segments)
    return (b"\xff\xd8" + jpeg_segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00") + body
            + jpeg_segment(0xDB, b"\x00" + bytes(64))
            + jpeg_segment(0xC0, b"\x08\x00\x01\x00\x01\x01\x01\x11\x00")
            + jpeg_segment(0xDA, b"\x01\x01\x00\x00\x3f\x00") + b"\x12\x34\xff\x00\x56" + b"\xff\xd9")


def riff_chunk(kind: bytes, data: bytes) -> bytes:
    pad = b"\x00" if len(data) % 2 else b""
    return kind + struct.pack("<I", len(data)) + data + pad


def webp(*chunks: bytes) -> bytes:
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


VP8L = riff_chunk(b"VP8L", b"\x2f\x00\x00\x00\x00\x07\x00")
EXIF = b"Exif\x00\x00MM\x00*GPS 24.7136N 46.6753E iPhone"


class PngTest(unittest.TestCase):
    def test_text_exif_and_time_chunks_are_removed(self):
        prepared = prepare_image(png((b"tEXt", b"Author\x00Student Name"), (b"eXIf", EXIF), (b"tIME", bytes(7))))
        self.assertEqual(prepared.mime_type, "image/png")
        self.assertEqual(png_chunk_types(prepared.data), [b"IHDR", b"IDAT", b"IEND"])
        self.assertNotIn(b"Student Name", prepared.data)

    def test_a_corrupted_chunk_is_rejected(self):
        data = bytearray(png())
        data[-20] ^= 0xFF  # inside IDAT
        with self.assertRaises(ImageRejected):
            prepare_image(bytes(data))

    def test_a_truncated_file_is_rejected(self):
        with self.assertRaises(ImageRejected):
            prepare_image(png()[:-12])


class JpegTest(unittest.TestCase):
    def test_exif_xmp_and_comments_are_removed_and_the_image_data_kept(self):
        original = jpeg(jpeg_segment(0xE1, EXIF), jpeg_segment(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<x/>"),
                        jpeg_segment(0xFE, b"taken by Student Name"))
        prepared = prepare_image(original)
        self.assertEqual(prepared.mime_type, "image/jpeg")
        self.assertNotIn(b"GPS", prepared.data)
        self.assertNotIn(b"Student Name", prepared.data)
        self.assertNotIn(b"adobe.com/xap", prepared.data)
        self.assertTrue(prepared.data.startswith(b"\xff\xd8\xff\xe0"))
        self.assertTrue(prepared.data.endswith(b"\x12\x34\xff\x00\x56\xff\xd9"))

    def test_a_second_picture_appended_after_the_first_image_is_dropped(self):
        # Multi-picture (MPF) phone photos carry further JPEGs, each with its own EXIF, after the
        # first end-of-image marker.
        original = jpeg() + jpeg(jpeg_segment(0xE1, EXIF))
        prepared = prepare_image(original)
        self.assertEqual(prepared.data, prepare_image(jpeg()).data)
        self.assertNotIn(b"GPS", prepared.data)

    def test_a_jpeg_without_image_data_is_rejected(self):
        with self.assertRaises(ImageRejected):
            prepare_image(b"\xff\xd8" + jpeg_segment(0xE1, EXIF) + b"\xff\xd9")


class WebpTest(unittest.TestCase):
    def test_exif_and_xmp_chunks_and_their_flags_are_removed(self):
        vp8x = riff_chunk(b"VP8X", bytes([0x08 | 0x04]) + bytes(3) + bytes(6))
        original = webp(vp8x, VP8L, riff_chunk(b"EXIF", EXIF), riff_chunk(b"XMP ", b"<x:xmpmeta>Student Name</x:xmpmeta>"))
        prepared = prepare_image(original)
        self.assertEqual(prepared.mime_type, "image/webp")
        self.assertNotIn(b"GPS", prepared.data)
        self.assertNotIn(b"Student Name", prepared.data)
        self.assertEqual(prepared.data[20], 0)  # VP8X flags cleared
        self.assertEqual(struct.unpack("<I", prepared.data[4:8])[0], len(prepared.data) - 8)

    def test_animation_is_rejected(self):
        vp8x = riff_chunk(b"VP8X", bytes([0x02]) + bytes(3) + bytes(6))
        with self.assertRaises(ImageRejected):
            prepare_image(webp(vp8x, riff_chunk(b"ANIM", bytes(6)), VP8L))


class TypeAndSizeTest(unittest.TestCase):
    def test_the_actual_bytes_decide_the_type_not_the_name(self):
        for data in (b"%PDF-1.7\n...", b"GIF89a\x01\x00\x01\x00", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b""):
            with self.assertRaises(ImageRejected) as caught:
                prepare_image(data)
            self.assertEqual(caught.exception.reason, "unsupported_type")

    def test_over_ten_megabytes_is_rejected(self):
        big = png((b"tEXt", b"pad\x00" + bytes(MAX_IMAGE_BYTES)))
        with self.assertRaises(ImageRejected) as caught:
            prepare_image(big)
        self.assertEqual(caught.exception.reason, "too_large")


if __name__ == "__main__":
    unittest.main()
