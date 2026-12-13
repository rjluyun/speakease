"""Allow a null scenario until inbound intake identifies one.

Revision ID: c4e8b1a09d27
Revises: b565d65e6890
Create Date: 2026-12-13 12:45:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c4e8b1a09d27"
down_revision: Union[str, Sequence[str], None] = "b565d65e6890"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SCENARIO_SQL = (
    "scenario_type IS NULL OR scenario_type IN ('FOOD_ORDER', 'SUPPORT_INQUIRY', "
    "'APPOINTMENT_BOOKING', 'RESTAURANT_RESERVATION', 'ITEM_AVAILABILITY')"
)
_SCENARIO_SQL_NOT_NULL = (
    "scenario_type IN ('FOOD_ORDER', 'SUPPORT_INQUIRY', 'APPOINTMENT_BOOKING', "
    "'RESTAURANT_RESERVATION', 'ITEM_AVAILABILITY')"
)
_AUTHORIZED_SQL = "request_status IN ('IN_PROGRESS', 'INCOMPLETE') OR scenario_type IS NOT NULL"


def upgrade() -> None:
    with op.batch_alter_table("requests") as batch:
        batch.drop_constraint("ck_requests_scenario_type", type_="check")
        batch.alter_column("scenario_type", existing_type=sa.String(length=32), nullable=True)
        batch.create_check_constraint("ck_requests_scenario_type", _SCENARIO_SQL)
        batch.create_check_constraint("ck_requests_scenario_when_authorized", _AUTHORIZED_SQL)


def downgrade() -> None:
    with op.batch_alter_table("requests") as batch:
        batch.drop_constraint("ck_requests_scenario_when_authorized", type_="check")
        batch.drop_constraint("ck_requests_scenario_type", type_="check")
        batch.alter_column("scenario_type", existing_type=sa.String(length=32), nullable=False)
        batch.create_check_constraint("ck_requests_scenario_type", _SCENARIO_SQL_NOT_NULL)
