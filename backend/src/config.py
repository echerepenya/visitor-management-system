import os

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    TZ: str

    DB_USER: str
    DB_PASSWORD: str
    DB_NAME: str
    DB_HOST: str
    DB_PORT: int = 5432

    REDIS_URL: str = "redis://vms-redis:6379/0"

    SUPERUSER_PASSWORD: str
    BOT_TOKEN: str

    SECRET_KEY: str = os.getenv("SECRET_KEY", "your_super_secret_key_change_me")
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24
    BACKEND_CORS_ORIGINS: list[str] = []

    # Car photo recognition (vms-ml-worker integration)
    CAR_RECOGNITION_REDIS_STREAM: str = "car_photo_recognition:tasks"
    CAR_RECOGNITION_CALLBACK_PATH: str = "/api/internal/car-photo-recognition-callback"
    CAR_RECOGNITION_CALLBACK_TOKEN: str = ""
    CAR_RECOGNITION_MIN_CONFIDENCE: float = 0.75
    CAR_RECOGNITION_TASK_TIMEOUT_SECONDS: int = 90
    CAR_RECOGNITION_RATE_LIMIT_MAX_REQUESTS: int = 5
    CAR_RECOGNITION_RATE_LIMIT_WINDOW_SECONDS: int = 60
    CAR_RECOGNITION_COMPLAINT_MAX_PLATE_WIDTH_RATIO: float = 0.35
    CAR_RECOGNITION_COMPLAINT_MAX_PLATE_AREA_RATIO: float = 0.04
    CAR_RECOGNITION_COMPLAINT_MAX_VEHICLE_AREA_RATIO: float = 0.75

    # Unregistered car complaints
    CAR_COMPLAINT_TASK_MAX_AGE_MINUTES: int = 15
    CAR_COMPLAINT_PLATE_COOLDOWN_MINUTES: int = 2880
    CAR_COMPLAINT_RATE_LIMIT_MAX_PER_HOUR: int = 5
    CAR_COMPLAINT_RATE_LIMIT_MAX_PER_DAY: int = 10
    CAR_COMPLAINT_PRESIGNED_URL_EXPIRES_SECONDS: int = 900

    # S3 / Oracle Cloud Object Storage (S3-compatible)
    S3_ENDPOINT_URL: str = ""
    S3_REGION: str = "eu-frankfurt-1"
    S3_BUCKET: str = ""
    S3_ACCESS_KEY_ID: str = ""
    S3_SECRET_ACCESS_KEY: str = ""
    S3_USE_PATH_STYLE: bool = True

    @property
    def DATABASE_URL(self):
        return f"postgresql+asyncpg://{self.DB_USER}:{self.DB_PASSWORD}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"

    @property
    def cors_origins(self):
        return self.BACKEND_CORS_ORIGINS

    class Config:
        case_sensitive = True
        env_file = ".env"


settings = Settings()
