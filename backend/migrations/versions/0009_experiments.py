"""strategy lifecycle: experiments registry

Revision ID: 0009
Revises: 0008
"""
import sqlalchemy as sa
from alembic import op

revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Additive only: a new table, nothing existing is changed.
    op.create_table(
        'experiments',
        sa.Column('id', sa.String(length=32), primary_key=True),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('strategy', sa.String(length=64), nullable=True),
        sa.Column('family', sa.String(length=32), nullable=True),
        sa.Column('hypothesis', sa.Text(), nullable=False),
        sa.Column('sources', sa.JSON(), nullable=False),
        sa.Column('spec', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('created_by', sa.String(length=320), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('review_due', sa.DateTime(timezone=True), nullable=True),
        sa.Column('history', sa.JSON(), nullable=False),
        sa.Column('notes', sa.Text(), nullable=False),
    )
    op.create_index('ix_experiments_strategy', 'experiments', ['strategy'])
    op.create_index('ix_experiments_status', 'experiments', ['status'])


def downgrade() -> None:
    op.drop_index('ix_experiments_status', table_name='experiments')
    op.drop_index('ix_experiments_strategy', table_name='experiments')
    op.drop_table('experiments')
