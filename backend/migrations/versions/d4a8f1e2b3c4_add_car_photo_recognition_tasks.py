"""Add car_photo_recognition_tasks table

Revision ID: d4a8f1e2b3c4
Revises: c33698d09d76
Create Date: 2026-11-27 23:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd4a8f1e2b3c4'
down_revision: Union[str, Sequence[str], None] = 'c33698d09d76'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'car_photo_recognition_tasks',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('task_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('chat_id', sa.BigInteger(), nullable=False),
        sa.Column('status_message_id', sa.BigInteger(), nullable=False),
        sa.Column('s3_bucket', sa.String(length=255), nullable=False),
        sa.Column('s3_key', sa.String(length=512), nullable=False),
        sa.Column(
            'status',
            sa.Enum('pending', 'completed', 'failed', 'timed_out', name='car_photo_recognition_status'),
            nullable=False,
        ),
        sa.Column('phash', sa.String(length=64), nullable=True),
        sa.Column('has_vehicle', sa.Boolean(), nullable=True),
        sa.Column('has_plate', sa.Boolean(), nullable=True),
        sa.Column('recognized_plate', sa.String(length=32), nullable=True),
        sa.Column('plate_confidence', sa.Float(), nullable=True),
        sa.Column('processing_time_ms', sa.Integer(), nullable=True),
        sa.Column('result_payload', sa.JSON(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ['user_id'],
            ['users.id'],
            name='fk_car_photo_recognition_tasks_user_id_users',
            ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_car_photo_recognition_tasks_created_at'), 'car_photo_recognition_tasks', ['created_at'], unique=False)
    op.create_index(op.f('ix_car_photo_recognition_tasks_id'), 'car_photo_recognition_tasks', ['id'], unique=False)
    op.create_index(op.f('ix_car_photo_recognition_tasks_phash'), 'car_photo_recognition_tasks', ['phash'], unique=False)
    op.create_index(op.f('ix_car_photo_recognition_tasks_recognized_plate'), 'car_photo_recognition_tasks', ['recognized_plate'], unique=False)
    op.create_index(op.f('ix_car_photo_recognition_tasks_status'), 'car_photo_recognition_tasks', ['status'], unique=False)
    op.create_index(op.f('ix_car_photo_recognition_tasks_task_id'), 'car_photo_recognition_tasks', ['task_id'], unique=True)
    op.create_index(op.f('ix_car_photo_recognition_tasks_user_id'), 'car_photo_recognition_tasks', ['user_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_car_photo_recognition_tasks_user_id'), table_name='car_photo_recognition_tasks')
    op.drop_index(op.f('ix_car_photo_recognition_tasks_task_id'), table_name='car_photo_recognition_tasks')
    op.drop_index(op.f('ix_car_photo_recognition_tasks_status'), table_name='car_photo_recognition_tasks')
    op.drop_index(op.f('ix_car_photo_recognition_tasks_recognized_plate'), table_name='car_photo_recognition_tasks')
    op.drop_index(op.f('ix_car_photo_recognition_tasks_phash'), table_name='car_photo_recognition_tasks')
    op.drop_index(op.f('ix_car_photo_recognition_tasks_id'), table_name='car_photo_recognition_tasks')
    op.drop_index(op.f('ix_car_photo_recognition_tasks_created_at'), table_name='car_photo_recognition_tasks')
    op.drop_table('car_photo_recognition_tasks')
    sa.Enum('pending', 'completed', 'failed', 'timed_out', name='car_photo_recognition_status').drop(
        op.get_bind(), checkfirst=True
    )
