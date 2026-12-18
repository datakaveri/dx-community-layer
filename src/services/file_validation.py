"""
Server-side validation for uploaded files (CWE-434).

Clients never write to object storage directly. Uploading takes three steps:

1. A client asks for an upload URL. The extension is checked against an
   allowlist, the object is given a random name, and the URL returned points
   back at this service and can be used once.
2. The client sends the file to that URL. Its declared MIME type, size and
   whole content are checked (see content_validation); only a file that passes
   is stored, with a MIME type chosen here.
3. When the stored object is attached to an entity, its ownership, type and
   size are checked against that entity's policy before it is copied to its
   permanent key.
"""

import asyncio
import hashlib
import json
import re
import secrets
import tempfile
import uuid
from dataclasses import dataclass
from typing import AsyncIterator, BinaryIO, Optional
from urllib.parse import quote

from fastapi import status

from ..configs.env_config import env_config
from ..configs.redis_config import redis_client
from ..configs.s3_config import s3_client
from ..middlewares.logging import logger
from ..schemas.custom_responses import CustomJSONResponse
from .content_validation import InvalidContent, validate_content

ORIGINAL_NAME_TTL_SECONDS = 24 * 60 * 60
UPLOAD_URL_TTL_SECONDS = 300
MAX_FILE_NAME_LENGTH = 255
# Uploads larger than this are buffered on disk instead of in memory.
_MEMORY_BUFFER_BYTES = 8 * 1024 * 1024
# Parsing and re-encoding can be memory hungry, so only a few run at once.
_validation_slots = asyncio.Semaphore(2)


class FileValidationError(Exception):
    """Raised when a file name or an uploaded object fails validation."""

    status_code = status.HTTP_400_BAD_REQUEST
    code = "INVALID_FILE"
    message = "Bad Request"


class FileTooLarge(FileValidationError):
    status_code = status.HTTP_413_CONTENT_TOO_LARGE
    code = "FILE_TOO_LARGE"
    message = "Content Too Large"


class UnsupportedMediaType(FileValidationError):
    status_code = status.HTTP_415_UNSUPPORTED_MEDIA_TYPE
    code = "UNSUPPORTED_MEDIA_TYPE"
    message = "Unsupported Media Type"


class UploadUrlRejected(FileValidationError):
    status_code = status.HTTP_403_FORBIDDEN
    code = "FORBIDDEN"
    message = "Forbidden access"


MIME_TYPES = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "svg": "image/svg+xml",
    "zip": "application/zip",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "csv": "text/csv",
    "json": "application/json",
}

IMAGE_EXTENSIONS = frozenset({"png", "jpg", "jpeg"})
COVER_IMAGE_EXTENSIONS = IMAGE_EXTENSIONS | {"gif", "webp", "svg"}
# SVG is left out: opened directly, it is a document rather than a picture.
INLINE_EXTENSIONS = IMAGE_EXTENSIONS | {"gif", "webp"}


@dataclass(frozen=True)
class UploadPolicy:
    extensions: frozenset[str]
    source_prefix: str
    max_bytes: Optional[int] = None


_MB = 1024 * 1024

DISCUSSION_ATTACHMENT = UploadPolicy(
    frozenset({"pdf"}) | IMAGE_EXTENSIONS, "private", 5 * _MB
)
CHALLENGE_ATTACHMENT = UploadPolicy(
    frozenset({"pdf", "doc", "docx", "csv", "json", "zip"}) | IMAGE_EXTENSIONS,
    "temp",
)
CHALLENGE_IMAGE = UploadPolicy(COVER_IMAGE_EXTENSIONS, "temp", 5 * _MB)
CHALLENGE_RULES = UploadPolicy(frozenset({"pdf", "doc", "docx"}), "temp", 10 * _MB)
# Images embedded in markdown. They are public as soon as they are uploaded.
INLINE_IMAGE = UploadPolicy(IMAGE_EXTENSIONS, "public", 5 * _MB)


def upload_limit(extension: str, *policies: UploadPolicy) -> int:
    """
    The largest upload to accept for extension, when the file may later be
    attached under any of policies.
    """
    default = env_config.UPLOAD_MAX_MB * _MB
    return max(p.max_bytes or default for p in policies if extension in p.extensions)


def get_allowed_extension(file_name: str, allowed: frozenset[str]) -> str:
    """Returns the lower-cased extension of file_name if it is allowlisted."""
    if len(file_name) > MAX_FILE_NAME_LENGTH or not file_name.isprintable():
        raise FileValidationError("Invalid file name.")

    stem, dot, extension = file_name.rpartition(".")
    extension = extension.lower()

    if not stem or not dot or extension not in allowed:
        raise FileValidationError(
            f"File type not allowed. Allowed types: {', '.join(sorted(allowed))}."
        )

    return extension


def random_file_name(extension: str) -> str:
    return f"{uuid.uuid4().hex}.{extension}"


def _name_cache_key(bucket: str, object_key: str) -> str:
    return f"upload-name:{bucket}:{object_key}"


async def remember_original_name(bucket: str, object_key: str, file_name: str) -> None:
    """Keeps the client's file name for display; it never becomes part of a key."""
    base_name = re.split(r"[/\\]", file_name)[-1]
    try:
        await redis_client.set(
            _name_cache_key(bucket, object_key),
            base_name,
            ex=ORIGINAL_NAME_TTL_SECONDS,
        )
    except Exception as exc:
        logger.warning(f"Could not cache original file name: {exc}")


def _ticket_key(token: str) -> str:
    return "upload-ticket:" + hashlib.sha256(token.encode()).hexdigest()


async def create_upload_url(
    *, bucket: str, object_key: str, extension: str, file_name: str, max_bytes: int
) -> str:
    """Returns a short-lived, single-use URL that accepts one PUT of the file."""
    token = secrets.token_urlsafe(32)
    ticket = {
        "bucket": bucket,
        "key": object_key,
        "extension": extension,
        "max_bytes": max_bytes,
    }
    await redis_client.set(
        _ticket_key(token), json.dumps(ticket), ex=UPLOAD_URL_TTL_SECONDS
    )
    await remember_original_name(bucket, object_key, file_name)

    base_url = (env_config.UPLOAD_BASE_URL or env_config.BASE_URL).rstrip("/")
    return f"{base_url}/file-upload/{token}"


async def receive_upload(
    *,
    token: str,
    content_type: str,
    content_length: Optional[str],
    chunks: AsyncIterator[bytes],
) -> None:
    """Validates the body sent to an upload URL and stores it if it passes."""
    stored = await redis_client.getdel(_ticket_key(token))
    if not stored:
        raise UploadUrlRejected("The upload URL is invalid, expired or already used.")
    ticket = json.loads(stored)

    extension, max_bytes = ticket["extension"], ticket["max_bytes"]
    mime_type = MIME_TYPES[extension]

    declared = content_type.split(";")[0].strip().lower()
    if declared not in ("application/octet-stream", mime_type):
        raise UnsupportedMediaType(
            f"Content-Type must be application/octet-stream or {mime_type}."
        )

    too_large = FileTooLarge(f"File exceeds the {max_bytes // _MB} MB limit.")
    if content_length and content_length.isdigit() and int(content_length) > max_bytes:
        raise too_large

    with tempfile.SpooledTemporaryFile(max_size=_MEMORY_BUFFER_BYTES) as received:
        size = 0
        async for chunk in chunks:
            size += len(chunk)
            if size > max_bytes:
                raise too_large
            received.write(chunk)

        async with _validation_slots:
            await asyncio.to_thread(_validate_and_store, received, size, ticket)


def _validate_and_store(received: BinaryIO, size: int, ticket: dict) -> None:
    extension = ticket["extension"]
    try:
        content = validate_content(received, extension)
    except InvalidContent as exc:
        raise FileValidationError(str(exc)) from exc

    s3_client.put_object(
        Bucket=ticket["bucket"],
        Key=ticket["key"],
        Body=content,
        ContentType=MIME_TYPES[extension],
        ContentDisposition="inline" if extension in INLINE_EXTENSIONS else "attachment",
        # Only this service can write objects, so this marks one as checked.
        Metadata={"validated": "1", "upload-size": str(size)},
    )


async def _recall_original_name(bucket: str, object_key: str) -> str:
    fallback = object_key.rsplit("/", 1)[-1]
    try:
        return await redis_client.get(_name_cache_key(bucket, object_key)) or fallback
    except Exception as exc:
        logger.warning(f"Could not read original file name: {exc}")
        return fallback


async def promote_upload(
    *,
    bucket: str,
    source_key: str,
    destination_key: str,
    user_id: uuid.UUID,
    policy: UploadPolicy,
    metadata: Optional[dict] = None,
) -> str:
    """
    Validates an uploaded object and copies it to its permanent key.

    Returns the file name to display. Updates metadata, when given, with the
    verified MIME type. Raises FileValidationError if the object is rejected;
    a rejected object that belongs to the caller is also deleted.
    """
    # Only objects this service named, uploaded by this user, may be attached.
    key_pattern = (
        rf"{re.escape(policy.source_prefix)}/{re.escape(str(user_id))}"
        r"/[0-9a-f-]{36}/[0-9a-f]{32}\.([a-z]+)"
    )
    match = re.fullmatch(key_pattern, source_key)
    if not match:
        raise FileValidationError("Invalid attachment key.")

    head_response = s3_client.head_object(Bucket=bucket, Key=source_key)
    etag = head_response["ETag"]
    stored = head_response.get("Metadata") or {}
    extension = match.group(1)

    reason = None
    if extension not in policy.extensions:
        reason = "File type not allowed here."
    elif stored.get("validated") != "1":
        reason = "File has not been validated. Please upload it again."
    elif policy.max_bytes and int(stored["upload-size"]) > policy.max_bytes:
        reason = f"File exceeds the {policy.max_bytes // _MB} MB limit."

    if reason:
        s3_client.delete_object(Bucket=bucket, Key=source_key)
        raise FileValidationError(reason)

    file_name = await _recall_original_name(bucket, source_key)
    mime_type = MIME_TYPES[extension]
    disposition = "inline" if extension in INLINE_EXTENSIONS else "attachment"

    # CopySourceIfMatch: fail if the object changed since it was checked.
    s3_client.copy_object(
        Bucket=bucket,
        CopySource={"Bucket": bucket, "Key": source_key},
        CopySourceIfMatch=etag,
        Key=destination_key,
        MetadataDirective="REPLACE",
        ContentType=mime_type,
        ContentDisposition=f"{disposition}; filename*=UTF-8''{quote(file_name, safe='')}",
    )

    if metadata is not None:
        metadata["content_type"] = mime_type
        if "file_name" in metadata:
            metadata["file_name"] = file_name

    return file_name


def invalid_file_response(error: FileValidationError) -> CustomJSONResponse:
    return CustomJSONResponse(
        success=False,
        status_code=error.status_code,
        message=error.message,
        error={"code": error.code, "details": str(error)},
    )
