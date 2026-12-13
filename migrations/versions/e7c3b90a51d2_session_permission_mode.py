"""session add permission_mode

Revision ID: e7c3b90a51d2
Revises: d4f8a1c63e07
Create Date: 2026-12-13 18:05:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e7c3b90a51d2'
down_revision: str | Sequence[str] | None = 'd4f8a1c63e07'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 权限模式:readonly / workspace / auto / full(见 common/permission.py)。
    # server_default 让存量会话直接落在 workspace(非只读、命令仍需确认),
    # 既有会话的行为与加这一列之前保持一致,不用逐个回填
    op.add_column(
        "session",
        sa.Column(
            "permission_mode",
            sa.String(length=16),
            server_default="workspace",
            nullable=False,
            comment="权限模式:readonly/workspace/auto/full",
        ),
    )


def downgrade() -> None:
    op.drop_column("session", "permission_mode")
