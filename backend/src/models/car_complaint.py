from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import relationship

from src.database import Base


class CarComplaint(Base):
    __tablename__ = "car_complaints"
    __table_args__ = (
        Index("ix_car_complaints_plate_created", "plate_number", "created_at"),
        Index("ix_car_complaints_reporter_created", "reporter_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)

    recognition_task_id = Column(
        Integer,
        ForeignKey(
            "car_photo_recognition_tasks.id",
            name="fk_car_complaints_recognition_task_id",
            ondelete="SET NULL",
        ),
        nullable=True,
        unique=True,
        index=True,
    )
    recognition_task = relationship("CarPhotoRecognitionTask", foreign_keys=[recognition_task_id])

    reporter_id = Column(
        Integer,
        ForeignKey(
            "users.id",
            name="fk_car_complaints_reporter_id_users",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )
    reporter = relationship("User", foreign_keys=[reporter_id])

    plate_number = Column(String(32), nullable=False, index=True)
    phash = Column(String(64), nullable=True, index=True)

    s3_bucket = Column(String(255), nullable=False)
    s3_key = Column(String(512), nullable=False)

    admin_note = Column(Text, nullable=True)

    reports_count = Column(Integer, default=1, server_default="1", nullable=False)
    last_reported_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), nullable=True)

    reports = relationship(
        "CarComplaintReport",
        back_populates="complaint",
        cascade="all, delete-orphan",
        order_by="CarComplaintReport.created_at.asc()",
    )

    def __repr__(self) -> str:
        return f"CarComplaint(id={self.id}, plate={self.plate_number}, reports={self.reports_count})"


class CarComplaintReport(Base):
    __tablename__ = "car_complaint_reports"
    __table_args__ = (
        UniqueConstraint(
            "complaint_id",
            "user_id",
            name="uq_car_complaint_reports_complaint_user",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)

    complaint_id = Column(
        Integer,
        ForeignKey(
            "car_complaints.id",
            name="fk_car_complaint_reports_complaint_id",
            ondelete="CASCADE",
        ),
        nullable=False,
        index=True,
    )
    complaint = relationship("CarComplaint", back_populates="reports")

    user_id = Column(
        Integer,
        ForeignKey(
            "users.id",
            name="fk_car_complaint_reports_user_id_users",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )
    user = relationship("User", foreign_keys=[user_id])

    recognition_task_id = Column(
        Integer,
        ForeignKey(
            "car_photo_recognition_tasks.id",
            name="fk_car_complaint_reports_recognition_task_id",
            ondelete="SET NULL",
        ),
        nullable=True,
        unique=True,
        index=True,
    )
    recognition_task = relationship("CarPhotoRecognitionTask", foreign_keys=[recognition_task_id])

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    def __repr__(self) -> str:
        return f"CarComplaintReport(id={self.id}, complaint_id={self.complaint_id}, user_id={self.user_id})"
