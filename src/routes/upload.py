from fastapi import APIRouter, Path, Request, status

from ..middlewares.logging import logger
from ..schemas.custom_responses import CustomJSONResponse
from ..services.file_validation import (
    FileValidationError,
    invalid_file_response,
    receive_upload,
)

router = APIRouter(tags=["Upload APIs"])


@router.put(
    path="/file-upload/{token}",
    description=(
        "Receives a file for an upload URL issued by one of the attachment APIs. "
        "Send the file as the raw request body. The URL authorizes the request "
        "and can be used once."
    ),
)
async def upload_file(
    request: Request,
    token: str = Path(..., pattern=r"^[A-Za-z0-9_-]{43}$"),
) -> CustomJSONResponse:
    try:
        await receive_upload(
            token=token,
            content_type=request.headers.get("content-type", ""),
            content_length=request.headers.get("content-length"),
            chunks=request.stream(),
        )
    except FileValidationError as exc:
        logger.warning(f"Upload rejected: {exc}")
        return invalid_file_response(exc)

    return CustomJSONResponse(
        success=True,
        status_code=status.HTTP_200_OK,
        message="File uploaded successfully",
    )
