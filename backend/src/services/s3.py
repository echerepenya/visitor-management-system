import asyncio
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


def build_car_complaint_s3_key(complaint_id: int, now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    return f"claims/{dt:%Y}/{dt:%m}/{complaint_id}.jpg"


def _build_botocore_config(use_path_style: bool) -> Config:
    kwargs: dict = {
        "signature_version": "s3v4",
        "s3": {"addressing_style": "path" if use_path_style else "auto"},
    }
    # Oracle Cloud Object Storage S3-compatible endpoint rejects default crc32 checksum headers
    # introduced in newer botocore versions unless restricted to "when_required".
    option_defaults = getattr(Config, "OPTION_DEFAULTS", {})
    if "request_checksum_calculation" in option_defaults:
        kwargs["request_checksum_calculation"] = "when_required"
    if "response_checksum_validation" in option_defaults:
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

    def _copy_object_sync(
        self,
        source_key: str,
        dest_key: str,
        source_bucket: str | None = None,
    ) -> None:
        client = self._get_client()
        client.copy_object(
            Bucket=self.bucket,
            Key=dest_key,
            CopySource={
                "Bucket": source_bucket or self.bucket,
                "Key": source_key,
            },
        )

    async def copy_object(
        self,
        source_key: str,
        dest_key: str,
        *,
        source_bucket: str | None = None,
    ) -> str:
        src_bucket = source_bucket or self.bucket
        await asyncio.to_thread(self._copy_object_sync, source_key, dest_key, src_bucket)
        logger.info("Copied s3://%s/%s -> s3://%s/%s", src_bucket, source_key, self.bucket, dest_key)
        return dest_key

    def generate_presigned_url(
        self,
        key: str,
        *,
        expires_in: int = 900,
        bucket: str | None = None,
    ) -> str:
        client = self._get_client()
        return client.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket or self.bucket, "Key": key},
            ExpiresIn=expires_in,
        )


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
