import enum

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import relationship

from src.database import Base


class BroadcastStatus(str, enum.Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


class BroadcastMessage(Base):
    __tablename__ = "broadcast_messages"

    id = Column(Integer, primary_key=True, index=True)

    sender_id = Column(
        Integer,
        ForeignKey(
            "users.id",
            name="fk_broadcast_messages_sender_id_users",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )
    sender = relationship("User", foreign_keys=[sender_id], lazy="selectin")

    text = Column(Text, nullable=False)
    status = Column(
        Enum(
            BroadcastStatus,
            name="broadcast_status",
            values_callable=lambda enum_cls: [member.value for member in enum_cls],
        ),
        default=BroadcastStatus.PENDING,
        nullable=False,
        index=True,
    )

    total_recipients = Column(Integer, default=0, server_default="0", nullable=False)
    sent_count = Column(Integer, default=0, server_default="0", nullable=False)
    failed_count = Column(Integer, default=0, server_default="0", nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    delete_requested_at = Column(DateTime(timezone=True), nullable=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    deleted_by = Column(
        Integer,
        ForeignKey(
            "users.id",
            name="fk_broadcast_messages_deleted_by_users",
            ondelete="SET NULL",
        ),
        nullable=True,
    )
    deleted_by_user = relationship("User", foreign_keys=[deleted_by], lazy="selectin")
    deleted_count = Column(Integer, default=0, server_default="0", nullable=False)
    delete_failed_count = Column(Integer, default=0, server_default="0", nullable=False)

    deliveries = relationship(
        "BroadcastDelivery",
        back_populates="broadcast",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def __repr__(self) -> str:
        return f"BroadcastMessage(id={self.id}, status={self.status})"


class BroadcastDelivery(Base):
    __tablename__ = "broadcast_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "broadcast_id",
            "recipient_telegram_id",
            name="uq_broadcast_deliveries_broadcast_recipient",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    broadcast_id = Column(
        Integer,
        ForeignKey(
            "broadcast_messages.id",
            name="fk_broadcast_deliveries_broadcast_id",
            ondelete="CASCADE",
        ),
        nullable=False,
        index=True,
    )
    broadcast = relationship("BroadcastMessage", back_populates="deliveries")

    recipient_telegram_id = Column(BigInteger, nullable=False)
    message_id = Column(BigInteger, nullable=False)
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    def __repr__(self) -> str:
        return (
            f"BroadcastDelivery(broadcast_id={self.broadcast_id}, "
            f"recipient_telegram_id={self.recipient_telegram_id}, message_id={self.message_id})"
        )
