"""
Whole-file validation of uploaded content.

A leading signature is not enough: anything can follow it. Each type is parsed
in full here, and images are re-encoded from their pixels, so that bytes which
are not part of the picture (appended payloads, metadata, comments) are never
stored.
"""

import codecs
import io
import json
import re
import zipfile
from typing import BinaryIO

import olefile
from PIL import Image, ImageOps
from pypdf import PdfReader

from .svg_validation import is_safe_svg

MAX_IMAGE_PIXELS = 40_000_000
MAX_ANIMATION_PIXELS = 100_000_000
MAX_JSON_BYTES = 20 * 1024 * 1024
_CHUNK = 1024 * 1024

_PDF_HEADER = re.compile(rb"%PDF-[12]\.\d(?=[\s%])")
_SCRIPT_MARKERS = re.compile(r"<\?php|<script|<html|<!doctype\s+html", re.IGNORECASE)

# Pillow format names accepted for each extension. MPO is the multi-picture
# JPEG that many cameras write.
_IMAGE_FORMATS = {
    "png": ("PNG",),
    "jpg": ("JPEG", "MPO"),
    "jpeg": ("JPEG", "MPO"),
    "gif": ("GIF",),
    "webp": ("WEBP",),
}


class InvalidContent(ValueError):
    pass


def _size(file: BinaryIO) -> int:
    return file.seek(0, io.SEEK_END)


def _read_at(file: BinaryIO, offset: int, length: int = -1) -> bytes:
    file.seek(offset)
    return file.read(length)


def _reencode_image(file: BinaryIO, extension: str) -> BinaryIO:
    file.seek(0)
    image = Image.open(file, formats=_IMAGE_FORMATS[extension])
    width, height = image.size
    if width * height > MAX_IMAGE_PIXELS:
        raise InvalidContent("Image dimensions are too large.")

    frames = getattr(image, "n_frames", 1) if image.format != "MPO" else 1
    if width * height * frames > MAX_ANIMATION_PIXELS:
        raise InvalidContent("Animated image is too large.")

    image.load()
    target = "JPEG" if image.format == "MPO" else image.format
    animated = frames > 1
    options: dict = {}

    if animated:
        options["save_all"] = True
    else:
        # Rotation is stored in the metadata that is about to be dropped.
        image = ImageOps.exif_transpose(image)

    if target == "JPEG":
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        options["quality"] = 92
    elif target == "WEBP":
        options["quality"] = 90

    # Keep only what affects how the picture is drawn.
    image.info = {
        key: value
        for key, value in image.info.items()
        if key in ("transparency", "duration", "loop", "background")
    }

    output = io.BytesIO()
    image.save(output, format=target, **options)
    output.seek(0)
    return output


def _check_pdf(file: BinaryIO) -> None:
    size = _size(file)
    if not _PDF_HEADER.match(_read_at(file, 0, 16)):
        raise InvalidContent("Not a PDF document.")

    tail = _read_at(file, max(0, size - 2048)).rstrip(b" \t\r\n\x00")
    if not tail.endswith(b"%%EOF") or b"startxref" not in tail:
        raise InvalidContent("The PDF is incomplete or has data after its end.")

    file.seek(0)
    reader = PdfReader(file, strict=False)
    # The pages of an encrypted document cannot be read without its password.
    if not reader.is_encrypted and len(reader.pages) < 1:
        raise InvalidContent("The PDF has no pages.")


def _open_zip(file: BinaryIO) -> zipfile.ZipFile:
    size = _size(file)
    if _read_at(file, 0, 4) not in (b"PK\x03\x04", b"PK\x05\x06"):
        raise InvalidContent("Not a ZIP archive.")

    # The end-of-archive record, with its comment, must be the last thing.
    start = max(0, size - 65_557)
    tail = _read_at(file, start)
    end = tail.rfind(b"PK\x05\x06")
    if end < 0 or len(tail) < end + 22:
        raise InvalidContent("The ZIP archive is incomplete.")
    comment_length = int.from_bytes(tail[end + 20 : end + 22], "little")
    if end + 22 + comment_length != len(tail):
        raise InvalidContent("The ZIP archive has data after its end.")

    file.seek(0)
    return zipfile.ZipFile(file)


def _check_zip(file: BinaryIO) -> None:
    _open_zip(file)


def _check_docx(file: BinaryIO) -> None:
    names = set(_open_zip(file).namelist())
    if not {"[Content_Types].xml", "word/document.xml"} <= names:
        raise InvalidContent("Not a Word document.")
    if any(name.lower().endswith("vbaproject.bin") for name in names):
        raise InvalidContent("Documents with macros are not allowed.")


def _check_doc(file: BinaryIO) -> None:
    if _read_at(file, 0, 8) != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise InvalidContent("Not a Word document.")
    file.seek(0)
    document = olefile.OleFileIO(file)
    if not document.exists("WordDocument"):
        raise InvalidContent("Not a Word document.")
    if document.exists("Macros"):
        raise InvalidContent("Documents with macros are not allowed.")


def _check_csv(file: BinaryIO) -> None:
    file.seek(0)
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    carry = ""
    first = True
    while True:
        chunk = file.read(_CHUNK)
        if b"\x00" in chunk:
            raise InvalidContent("Not a text file.")
        text = decoder.decode(chunk, final=not chunk)
        if first and text.strip():
            if text.lstrip().startswith("<"):
                raise InvalidContent("Markup is not allowed in a CSV file.")
            first = False
        if _SCRIPT_MARKERS.search(carry + text):
            raise InvalidContent("Scripts are not allowed in a CSV file.")
        if not chunk:
            return
        carry = text[-32:]


def _check_json(file: BinaryIO) -> None:
    if _size(file) > MAX_JSON_BYTES:
        raise InvalidContent("The JSON file is too large.")
    document = json.loads(_read_at(file, 0).decode("utf-8-sig"))
    if not isinstance(document, (dict, list)):
        raise InvalidContent("Expected a JSON object or array.")


def _check_svg(file: BinaryIO) -> None:
    if not is_safe_svg(_read_at(file, 0)):
        raise InvalidContent("The SVG image contains content that is not allowed.")


_CHECKS = {
    "pdf": _check_pdf,
    "zip": _check_zip,
    "docx": _check_docx,
    "doc": _check_doc,
    "csv": _check_csv,
    "json": _check_json,
    "svg": _check_svg,
}


def validate_content(file: BinaryIO, extension: str) -> BinaryIO:
    """
    Returns the file to store, positioned at its start: the input itself, or a
    re-encoded copy for raster images. Raises InvalidContent if the content is
    not a well-formed file of the type named by extension.
    """
    try:
        if _size(file) == 0:
            raise InvalidContent("File is empty.")
        if extension in _IMAGE_FORMATS:
            return _reencode_image(file, extension)
        _CHECKS[extension](file)
    except InvalidContent:
        raise
    except Exception as exc:
        # Parsers raise many different errors on malformed input.
        raise InvalidContent("File content does not match its extension.") from exc

    file.seek(0)
    return file
