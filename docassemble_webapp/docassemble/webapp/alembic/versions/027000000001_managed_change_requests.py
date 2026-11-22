"""Add durable user change requests without changing retained publication history."""
from alembic import op
from sqlalchemy.schema import CreateTable
from docassemble.base.managed_records import preparation_tables, request_guard_sql
from docassemble.webapp.database import dbtableprefix

revision = '027000000001'
down_revision = '05b500000001'
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    connection.execute(CreateTable(preparation_tables(dbtableprefix)['change_request']))
    for statement in request_guard_sql(dbtableprefix):
        connection.exec_driver_sql(statement)


def downgrade():
    # Like sibling managed migrations, retained audit history refuses destructive downgrade.
    raise RuntimeError('request history downgrade requires explicit archival migration')
