"""Every reference to a table whose rows get deleted in bulk has an index.

Deleting a referenced row makes PostgreSQL look for referencing rows; without an
index that is a scan of the whole referencing table per deleted row. The rebuild
deletes every product and offer: measurement.offer_id without an index made it run
for days (0.1.12)."""

from pos_coordinator.derive.stage import DERIVED_TABLES
from pos_coordinator.models import Base


def _indexed_first_columns(table) -> set[str]:
    first = {idx.columns.values()[0].name for idx in table.indexes if idx.columns}
    pk = list(table.primary_key.columns)
    if pk:
        first.add(pk[0].name)
    first |= {c.name for c in table.columns if c.unique}
    return first


def test_references_to_bulk_deleted_tables_are_indexed():
    deleted = {model.__table__.name for model in DERIVED_TABLES}
    missing = []
    for table in Base.metadata.sorted_tables:
        indexed = _indexed_first_columns(table)
        for fk in table.foreign_keys:
            if fk.column.table.name in deleted and fk.parent.name not in indexed:
                missing.append(f"{table.name}.{fk.parent.name} -> {fk.column.table.name}")
    assert missing == []
