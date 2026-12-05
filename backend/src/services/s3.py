import asyncio
import inspect
import logging
from datetime import datetime, timezone
from functools import lru_cache

import boto3
from botocore.config import Config

from src.config import settings

logger = logging.getLogger(__name__)


def build_car_photo_s3_key(task_id: str, now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    return f"car-recognition/{dt:%Y}/{dt:%m}/{task_id}.jpg"


def _build_botocore_config(use_path_style: bool) -> Config:
    kwargs: dict = {
        "signature_version": "s3v4",
        "s3": {"addressing_style": "path" if use_path_style else "auto"},
    }
    # Oracle Cloud Object Storage S3-compatible endpoint rejects default crc32 checksum headers
    # introduced in newer botocore versions unless restricted to "when_required".
    supported_params = inspect.signature(Config.__init__).parameters
    if "request_checksum_calculation" in supported_params:
        kwargs["request_checksum_calculation"] = "when_required"
    if "response_checksum_validation" in supported_params:
        kwargs["response_checksum_validation"] = "when_required"
    return Config(**kwargs)


class S3StorageClient:
    def __init__(
        self,
        *,
        endpoint_url: str,
        region: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        use_path_style: bool = True,
    ) -> None:
        self.endpoint_url = endpoint_url
        self.region = region
        self.bucket = bucket
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.use_path_style = use_path_style
        self._client = None

    def _get_client(self):
        if self._client is None:
            if not self.bucket or not self.access_key_id or not self.secret_access_key:
                raise RuntimeError("S3 storage is not configured")

            client_kwargs: dict = {
                "region_name": self.region or "eu-frankfurt-1",
                "aws_access_key_id": self.access_key_id,
                "aws_secret_access_key": self.secret_access_key,
                "config": _build_botocore_config(self.use_path_style),
            }
            if self.endpoint_url:
                client_kwargs["endpoint_url"] = self.endpoint_url

            self._client = boto3.client("s3", **client_kwargs)
        return self._client

    def _put_object_sync(self, key: str, data: bytes, content_type: str) -> None:
        client = self._get_client()
        client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )

    async def upload_bytes(
        self,
        key: str,
        data: bytes,
        content_type: str = "image/jpeg",
    ) -> str:
        await asyncio.to_thread(self._put_object_sync, key, data, content_type)
        logger.info("Uploaded %d bytes to s3://%s/%s", len(data), self.bucket, key)
        return key


@lru_cache(maxsize=1)
def get_s3_client() -> S3StorageClient:
    return S3StorageClient(
        endpoint_url=settings.S3_ENDPOINT_URL,
        region=settings.S3_REGION,
        bucket=settings.S3_BUCKET,
        access_key_id=settings.S3_ACCESS_KEY_ID,
        secret_access_key=settings.S3_SECRET_ACCESS_KEY,
        use_path_style=settings.S3_USE_PATH_STYLE,
    )
