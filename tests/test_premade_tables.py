"""`flask db upgrade` removes empty tables that Replit's publish made before their migration ran."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from app.cli import drop_premade_tables, tables_created_by


def test_tables_created_by_reads_the_frozen_sql():
    assert tables_created_by(["0015"]) == ["vendor_applications", "vendor_application_documents"]
    assert tables_created_by(["9999"]) == []


@pytest.fixture()
def conn(database_url):
    engine = create_engine(database_url.replace("postgresql://", "postgresql+psycopg://", 1))
    with engine.connect() as c:
        tx = c.begin()
        c.execute(text("CREATE TABLE zz_parent (id int PRIMARY KEY)"))
        c.execute(text("CREATE TABLE zz_child (id int PRIMARY KEY, parent_id int REFERENCES zz_parent)"))
        yield c
        tx.rollback()
    engine.dispose()


def _exists(conn, name):
    return conn.execute(text("SELECT to_regclass(:t)"), {"t": f"public.{name}"}).scalar() is not None


def test_empty_copies_are_dropped_children_first(conn):
    dropped, why = drop_premade_tables(conn, ["zz_parent", "zz_child", "zz_not_there"])
    assert (dropped, why) == (["zz_parent", "zz_child"], None)
    assert not _exists(conn, "zz_parent") and not _exists(conn, "zz_child")


def test_copies_with_rows_are_left_alone(conn):
    conn.execute(text("INSERT INTO zz_parent VALUES (1)"))
    dropped, why = drop_premade_tables(conn, ["zz_parent", "zz_child"])
    assert dropped == [] and "zz_parent already has rows" in why
    assert _exists(conn, "zz_parent") and _exists(conn, "zz_child")


def test_copies_other_tables_point_at_are_left_alone(conn):
    dropped, why = drop_premade_tables(conn, ["zz_parent"])     # zz_child isn't in the migration
    assert dropped == [] and "zz_child -> zz_parent" in why
    assert _exists(conn, "zz_parent")


def test_nothing_to_do_when_none_exist(conn):
    assert drop_premade_tables(conn, ["zz_nope"]) == ([], None)
