from sqlalchemy import Column, ForeignKey, Integer, JSON
from sqlalchemy.orm import relationship

from src.database import Base


class SystemSettings(Base):
    __tablename__ = "system_settings"

    id = Column(Integer, primary_key=True)
    guest_parking_spots = Column(Integer, default=11, nullable=False)
    guest_parking_spots_offset = Column(Integer, default=0, nullable=False)
    guest_parking_post_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    complaint_recipient_ids = Column(
        JSON,
        default=list,
        server_default="[]",
        nullable=False,
    )

    guest_parking_post = relationship("User")
