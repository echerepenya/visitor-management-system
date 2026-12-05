import hmac
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.database import get_db, get_redis
from src.schemas.car_photo_recognition import CarPhotoRecognitionCallbackPayload
from src.services.car_photo_recognition.orchestrator import process_recognition_callback

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Car Photo Recognition"])


async def verify_recognition_callback_token(
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
) -> None:
    expected = settings.CAR_RECOGNITION_CALLBACK_TOKEN
    if not expected:
        logger.error("CAR_RECOGNITION_CALLBACK_TOKEN is not configured")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Car photo recognition callback token is not configured",
        )

    if not x_internal_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing internal token",
        )

    if not hmac.compare_digest(x_internal_token, expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid internal token",
        )


@router.post(
    settings.CAR_RECOGNITION_CALLBACK_PATH,
    dependencies=[Depends(verify_recognition_callback_token)],
)
async def car_photo_recognition_callback(
    payload: CarPhotoRecognitionCallbackPayload,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    return await process_recognition_callback(db=db, redis=redis, payload=payload)
