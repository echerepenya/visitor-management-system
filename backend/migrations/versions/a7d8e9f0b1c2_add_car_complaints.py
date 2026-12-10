"""Add car_complaints and car_complaint_reports tables

Revision ID: a7d8e9f0b1c2
Revises: f6c0b3d4e5a7
Create Date: 2026-12-07 13:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7d8e9f0b1c2'
down_revision: Union[str, Sequence[str], None] = 'f6c0b3d4e5a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'car_complaints',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('recognition_task_id', sa.Integer(), nullable=True),
        sa.Column('reporter_id', sa.Integer(), nullable=True),
        sa.Column('plate_number', sa.String(length=32), nullable=False),
        sa.Column('phash', sa.String(length=64), nullable=True),
        sa.Column('s3_bucket', sa.String(length=255), nullable=False),
        sa.Column('s3_key', sa.String(length=512), nullable=False),
        sa.Column('admin_note', sa.Text(), nullable=True),
        sa.Column('reports_count', sa.Integer(), server_default='1', nullable=False),
        sa.Column('last_reported_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ['recognition_task_id'],
            ['car_photo_recognition_tasks.id'],
            name='fk_car_complaints_recognition_task_id',
            ondelete='SET NULL',
        ),
        sa.ForeignKeyConstraint(
            ['reporter_id'],
            ['users.id'],
            name='fk_car_complaints_reporter_id_users',
            ondelete='SET NULL',
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_car_complaints_created_at'), 'car_complaints', ['created_at'], unique=False)
    op.create_index(op.f('ix_car_complaints_id'), 'car_complaints', ['id'], unique=False)
    op.create_index(op.f('ix_car_complaints_phash'), 'car_complaints', ['phash'], unique=False)
    op.create_index(op.f('ix_car_complaints_plate_number'), 'car_complaints', ['plate_number'], unique=False)
    op.create_index(op.f('ix_car_complaints_recognition_task_id'), 'car_complaints', ['recognition_task_id'], unique=True)
    op.create_index(op.f('ix_car_complaints_reporter_id'), 'car_complaints', ['reporter_id'], unique=False)
    op.create_index(
        'ix_car_complaints_plate_created',
        'car_complaints',
        ['plate_number', 'created_at'],
        unique=False,
    )
    op.create_index(
        'ix_car_complaints_reporter_created',
        'car_complaints',
        ['reporter_id', 'created_at'],
        unique=False,
    )

    op.create_table(
        'car_complaint_reports',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('complaint_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('recognition_task_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(
            ['complaint_id'],
            ['car_complaints.id'],
            name='fk_car_complaint_reports_complaint_id',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['recognition_task_id'],
            ['car_photo_recognition_tasks.id'],
            name='fk_car_complaint_reports_recognition_task_id',
            ondelete='SET NULL',
        ),
        sa.ForeignKeyConstraint(
            ['user_id'],
            ['users.id'],
            name='fk_car_complaint_reports_user_id_users',
            ondelete='SET NULL',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'complaint_id',
            'user_id',
            name='uq_car_complaint_reports_complaint_user',
        ),
    )
    op.create_index(op.f('ix_car_complaint_reports_complaint_id'), 'car_complaint_reports', ['complaint_id'], unique=False)
    op.create_index(op.f('ix_car_complaint_reports_id'), 'car_complaint_reports', ['id'], unique=False)
    op.create_index(
        op.f('ix_car_complaint_reports_recognition_task_id'),
        'car_complaint_reports',
        ['recognition_task_id'],
        unique=True,
    )
    op.create_index(op.f('ix_car_complaint_reports_user_id'), 'car_complaint_reports', ['user_id'], unique=False)

    op.add_column(
        'system_settings',
        sa.Column(
            'complaint_recipient_ids',
            sa.JSON(),
            server_default=sa.text("'[]'::json"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('system_settings', 'complaint_recipient_ids')

    op.drop_index(op.f('ix_car_complaint_reports_user_id'), table_name='car_complaint_reports')
    op.drop_index(op.f('ix_car_complaint_reports_recognition_task_id'), table_name='car_complaint_reports')
    op.drop_index(op.f('ix_car_complaint_reports_id'), table_name='car_complaint_reports')
    op.drop_index(op.f('ix_car_complaint_reports_complaint_id'), table_name='car_complaint_reports')
    op.drop_table('car_complaint_reports')

    op.drop_index('ix_car_complaints_reporter_created', table_name='car_complaints')
    op.drop_index('ix_car_complaints_plate_created', table_name='car_complaints')
    op.drop_index(op.f('ix_car_complaints_reporter_id'), table_name='car_complaints')
    op.drop_index(op.f('ix_car_complaints_recognition_task_id'), table_name='car_complaints')
    op.drop_index(op.f('ix_car_complaints_plate_number'), table_name='car_complaints')
    op.drop_index(op.f('ix_car_complaints_phash'), table_name='car_complaints')
    op.drop_index(op.f('ix_car_complaints_id'), table_name='car_complaints')
    op.drop_index(op.f('ix_car_complaints_created_at'), table_name='car_complaints')
    op.drop_table('car_complaints')
