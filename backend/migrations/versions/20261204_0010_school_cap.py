"""学校的 AI 费用上限。

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-04

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0010'
down_revision: Union[str, Sequence[str], None] = '0009'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('space', sa.Column('spend_cap_yuan', sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column('space', 'spend_cap_yuan')
