"""Track which incoming messages the owner has handled."""
from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("outreach_replies", sa.Column("handled", sa.Boolean(), nullable=False,
                                                server_default=sa.false()))


def downgrade():
    with op.batch_alter_table("outreach_replies") as batch:
        batch.drop_column("handled")
