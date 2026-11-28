
"""
Cattle detection API.

Receives temporary camera frames and runs
the server-side ONNX cattle presence detector.

Preview frames are NOT saved to the database or Google Drive.
"""

import logging

from fastapi import APIRouter, Depends, UploadFile, File, HTTPException
from starlette.concurrency import run_in_threadpool

from services.auth import require_login
from services.cattle_detector import detect_cow


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/detection",
    tags=["detection"]
)

# Maximum size allowed for one detection frame: 8 MB.
MAX_IMAGE_SIZE = 8 * 1024 * 1024


@router.post("/cow")
async def detect_cow_endpoint(
    image: UploadFile = File(...),
    user=Depends(require_login)
):
    """
    Detect whether a cow is present in an uploaded image.

    Request:
        POST /api/detection/cow
        multipart/form-data
        image = camera frame

    Authentication:
        Existing session_token cookie

    Response:
        detected, confidence, bounding box and inference time
    """

    # 1. Validate uploaded file type.
    if image.content_type and not image.content_type.startswith("image/"):
        raise HTTPException(
            status_code=415,
            detail="Uploaded file must be an image"
        )

    try:
        # 2. Read image into memory.
        image_bytes = await image.read(MAX_IMAGE_SIZE + 1)

        if not image_bytes:
            raise HTTPException(
                status_code=400,
                detail="No image received"
            )

        # 3. Enforce upload size limit.
        if len(image_bytes) > MAX_IMAGE_SIZE:
            raise HTTPException(
                status_code=413,
                detail="Image is too large. Maximum size is 8 MB."
            )

        # 4. Run CPU inference in a worker thread.
        # This prevents model inference from blocking FastAPI's event loop.
        result = await run_in_threadpool(
            detect_cow,
            image_bytes
        )

        # 5. Return detection result.
        return {
            "ok": True,
            **result
        }

    except HTTPException:
        raise

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc)
        )

    except Exception:
        logger.exception("Server-side cattle detection failed")

        raise HTTPException(
            status_code=503,
            detail="Cattle detection is temporarily unavailable"
        )

    finally:
        await image.close()
