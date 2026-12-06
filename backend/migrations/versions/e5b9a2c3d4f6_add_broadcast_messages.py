"""Add broadcast_messages table

Revision ID: e5b9a2c3d4f6
Revises: d4a8f1e2b3c4
Create Date: 2026-12-06 21:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e5b9a2c3d4f6'
down_revision: Union[str, Sequence[str], None] = 'd4a8f1e2b3c4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'broadcast_messages',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('sender_id', sa.Integer(), nullable=True),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column(
            'status',
            sa.Enum('pending', 'in_progress', 'completed', 'failed', name='broadcast_status'),
            nullable=False,
        ),
        sa.Column('total_recipients', sa.Integer(), server_default='0', nullable=False),
        sa.Column('sent_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('failed_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ['sender_id'],
            ['users.id'],
            name='fk_broadcast_messages_sender_id_users',
            ondelete='SET NULL',
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_broadcast_messages_created_at'), 'broadcast_messages', ['created_at'], unique=False)
    op.create_index(op.f('ix_broadcast_messages_id'), 'broadcast_messages', ['id'], unique=False)
    op.create_index(op.f('ix_broadcast_messages_sender_id'), 'broadcast_messages', ['sender_id'], unique=False)
    op.create_index(op.f('ix_broadcast_messages_status'), 'broadcast_messages', ['status'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_broadcast_messages_status'), table_name='broadcast_messages')
    op.drop_index(op.f('ix_broadcast_messages_sender_id'), table_name='broadcast_messages')
    op.drop_index(op.f('ix_broadcast_messages_id'), table_name='broadcast_messages')
    op.drop_index(op.f('ix_broadcast_messages_created_at'), table_name='broadcast_messages')
    op.drop_table('broadcast_messages')
    sa.Enum('pending', 'in_progress', 'completed', 'failed', name='broadcast_status').drop(
        op.get_bind(), checkfirst=True
    )
