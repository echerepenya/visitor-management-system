import enum

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    func,
)
from sqlalchemy.orm import relationship

from src.database import Base


class CarPhotoRecognitionStatus(str, enum.Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


class CarPhotoRecognitionTask(Base):
    __tablename__ = "car_photo_recognition_tasks"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(String(64), unique=True, index=True, nullable=False)

    user_id = Column(
        Integer,
        ForeignKey(
            "users.id",
            name="fk_car_photo_recognition_tasks_user_id_users",
            ondelete="CASCADE",
        ),
        nullable=False,
        index=True,
    )
    user = relationship("User", foreign_keys=[user_id])

    chat_id = Column(BigInteger, nullable=False)
    status_message_id = Column(BigInteger, nullable=False)

    s3_bucket = Column(String(255), nullable=False)
    s3_key = Column(String(512), nullable=False)

    status = Column(
        Enum(
            CarPhotoRecognitionStatus,
            name="car_photo_recognition_status",
            values_callable=lambda enum_cls: [member.value for member in enum_cls],
        ),
        default=CarPhotoRecognitionStatus.PENDING,
        nullable=False,
        index=True,
    )

    phash = Column(String(64), nullable=True, index=True)
    has_vehicle = Column(Boolean, nullable=True)
    has_plate = Column(Boolean, nullable=True)
    recognized_plate = Column(String(32), nullable=True, index=True)
    plate_confidence = Column(Float, nullable=True)
    processing_time_ms = Column(Integer, nullable=True)
    result_payload = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"CarPhotoRecognitionTask(task_id={self.task_id}, status={self.status})"
