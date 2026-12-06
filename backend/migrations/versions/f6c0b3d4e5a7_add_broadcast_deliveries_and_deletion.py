"""Add broadcast_deliveries table and deletion columns on broadcast_messages

Revision ID: f6c0b3d4e5a7
Revises: e5b9a2c3d4f6
Create Date: 2026-12-06 21:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f6c0b3d4e5a7'
down_revision: Union[str, Sequence[str], None] = 'e5b9a2c3d4f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('broadcast_messages', sa.Column('delete_requested_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('broadcast_messages', sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('broadcast_messages', sa.Column('deleted_by', sa.Integer(), nullable=True))
    op.add_column(
        'broadcast_messages',
        sa.Column('deleted_count', sa.Integer(), server_default='0', nullable=False),
    )
    op.add_column(
        'broadcast_messages',
        sa.Column('delete_failed_count', sa.Integer(), server_default='0', nullable=False),
    )
    op.create_foreign_key(
        'fk_broadcast_messages_deleted_by_users',
        'broadcast_messages',
        'users',
        ['deleted_by'],
        ['id'],
        ondelete='SET NULL',
    )

    op.create_table(
        'broadcast_deliveries',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('broadcast_id', sa.Integer(), nullable=False),
        sa.Column('recipient_telegram_id', sa.BigInteger(), nullable=False),
        sa.Column('message_id', sa.BigInteger(), nullable=False),
        sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(
            ['broadcast_id'],
            ['broadcast_messages.id'],
            name='fk_broadcast_deliveries_broadcast_id',
            ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'broadcast_id',
            'recipient_telegram_id',
            name='uq_broadcast_deliveries_broadcast_recipient',
        ),
    )
    op.create_index(
        op.f('ix_broadcast_deliveries_broadcast_id'),
        'broadcast_deliveries',
        ['broadcast_id'],
        unique=False,
    )
    op.create_index(op.f('ix_broadcast_deliveries_id'), 'broadcast_deliveries', ['id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_broadcast_deliveries_id'), table_name='broadcast_deliveries')
    op.drop_index(op.f('ix_broadcast_deliveries_broadcast_id'), table_name='broadcast_deliveries')
    op.drop_table('broadcast_deliveries')

    op.drop_constraint('fk_broadcast_messages_deleted_by_users', 'broadcast_messages', type_='foreignkey')
    op.drop_column('broadcast_messages', 'delete_failed_count')
    op.drop_column('broadcast_messages', 'deleted_count')
    op.drop_column('broadcast_messages', 'deleted_by')
    op.drop_column('broadcast_messages', 'deleted_at')
    op.drop_column('broadcast_messages', 'delete_requested_at')
