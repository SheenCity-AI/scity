"""人：最近一次登录时间、从哪个飞书企业登录。

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-02

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0008'
down_revision: Union[str, Sequence[str], None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('user', sa.Column('tenant', sa.String(length=64), nullable=False, server_default=''))
    op.add_column('user', sa.Column('last_login_at', sa.DateTime(), nullable=True))
    # 已有的人都是登录过才进的库（名单要用登录后才有的飞书编号），按建档时间补上
    op.execute('UPDATE "user" SET last_login_at = created_at')


def downgrade() -> None:
    op.drop_column('user', 'last_login_at')
    op.drop_column('user', 'tenant')
