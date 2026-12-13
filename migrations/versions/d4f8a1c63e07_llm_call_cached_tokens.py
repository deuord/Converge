"""llm_call add cached_tokens

Revision ID: d4f8a1c63e07
Revises: b5639a6ef741
Create Date: 2026-12-13 15:45:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd4f8a1c63e07'
down_revision: str | Sequence[str] | None = 'b5639a6ef741'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # provider 侧缓存命中 token:成本核算需要按命中价打折,后补数据无法重建
    op.add_column(
        "llm_call",
        sa.Column(
            "cached_tokens",
            sa.Integer(),
            server_default="0",
            nullable=False,
            comment="prompt 里命中 prefix cache 的部分",
        ),
    )
    # 存量行已由 server_default 回填,之后靠客户端 default=0 维护,不保留 DB 默认值
    op.alter_column("llm_call", "cached_tokens", server_default=None)


def downgrade() -> None:
    op.drop_column("llm_call", "cached_tokens")
