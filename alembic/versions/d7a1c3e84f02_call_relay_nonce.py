"""Store the ConversationRelay setup nonce so a token cannot be replayed.

Revision ID: d7a1c3e84f02
Revises: c4e8b1a09d27
Create Date: 2026-12-14 03:45:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d7a1c3e84f02"
down_revision: Union[str, Sequence[str], None] = "c4e8b1a09d27"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("call_transactions", sa.Column("relay_nonce", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("call_transactions", "relay_nonce")
