"""Tests for the migration handler in db_module."""

import hashlib
import os
import sqlite3
import tempfile
import textwrap

import pytest

from python_utils.db_module import DbManager


@pytest.fixture
def db_env(tmp_path):
    """Create a DbManager with a temp database and a migrations directory."""
    db_path = str(tmp_path / "test.db")
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    manager = DbManager(db_path)
    yield manager, migrations_dir, db_path
    manager.shutdown()


def _write_migration(migrations_dir, name, sql):
    """Helper to write a migration file."""
    path = migrations_dir / name
    path.write_text(textwrap.dedent(sql), encoding="utf-8")
    return path


def _checksum(sql):
    return hashlib.sha256(textwrap.dedent(sql).encode("utf-8")).hexdigest()


def _get_applied(db_path):
    """Read system_migrations directly (bypass the manager)."""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT filename, checksum FROM system_migrations ORDER BY filename"
        ).fetchall()
        return {r[0]: r[1] for r in rows}
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def _table_exists(db_path, table_name):
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchall()
        return len(rows) > 0
    finally:
        conn.close()


class TestHappyPath:
    def test_apply_single_migration(self, db_env):
        manager, mig_dir, db_path = db_env
        sql = """\
            CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT);
        """
        _write_migration(mig_dir, "001_users.sql", sql)

        manager.run_migrations(str(mig_dir))

        assert _table_exists(db_path, "users")
        applied = _get_applied(db_path)
        assert "001_users.sql" in applied
        assert applied["001_users.sql"] == _checksum(sql)

    def test_apply_multiple_migrations_in_order(self, db_env):
        manager, mig_dir, db_path = db_env
        _write_migration(mig_dir, "001_users.sql",
                         "CREATE TABLE users (id INTEGER PRIMARY KEY);")
        _write_migration(mig_dir, "002_posts.sql",
                         "CREATE TABLE posts (id INTEGER PRIMARY KEY, user_id INTEGER);")
        _write_migration(mig_dir, "003_comments.sql",
                         "CREATE TABLE comments (id INTEGER PRIMARY KEY);")

        manager.run_migrations(str(mig_dir))

        assert _table_exists(db_path, "users")
        assert _table_exists(db_path, "posts")
        assert _table_exists(db_path, "comments")
        applied = _get_applied(db_path)
        assert len(applied) == 3

    def test_prefix_namespacing(self, db_env):
        manager, mig_dir, db_path = db_env
        _write_migration(mig_dir, "001_core.sql",
                         "CREATE TABLE core (id INTEGER PRIMARY KEY);")

        manager.run_migrations(str(mig_dir), prefix="_lib/")

        applied = _get_applied(db_path)
        assert "_lib/001_core.sql" in applied
        assert "001_core.sql" not in applied


class TestComments:
    def test_statement_preceded_by_comment_runs(self, db_env):
        """A CREATE preceded by a full-line comment must still execute (the runner
        splits on ';', so the comment shares the chunk with the statement)."""
        manager, mig_dir, db_path = db_env
        _write_migration(mig_dir, "001_commented.sql", """\
            -- core tables for the app
            CREATE TABLE logs (id INTEGER PRIMARY KEY, message TEXT);

            -- a second table
            CREATE TABLE push (id INTEGER PRIMARY KEY);
        """)

        manager.run_migrations(str(mig_dir))

        assert _table_exists(db_path, "logs")
        assert _table_exists(db_path, "push")


class TestIdempotent:
    def test_rerun_is_noop(self, db_env):
        manager, mig_dir, db_path = db_env
        _write_migration(mig_dir, "001_users.sql",
                         "CREATE TABLE users (id INTEGER PRIMARY KEY);")

        manager.run_migrations(str(mig_dir))
        manager.run_migrations(str(mig_dir))  # Should be a no-op

        applied = _get_applied(db_path)
        assert len(applied) == 1

    def test_new_migration_added_after_first_run(self, db_env):
        manager, mig_dir, db_path = db_env
        _write_migration(mig_dir, "001_users.sql",
                         "CREATE TABLE users (id INTEGER PRIMARY KEY);")

        manager.run_migrations(str(mig_dir))

        _write_migration(mig_dir, "002_posts.sql",
                         "CREATE TABLE posts (id INTEGER PRIMARY KEY);")

        manager.run_migrations(str(mig_dir))

        assert _table_exists(db_path, "posts")
        applied = _get_applied(db_path)
        assert len(applied) == 2


class TestChecksumIntegrity:
    def test_checksum_mismatch_aborts(self, db_env):
        manager, mig_dir, db_path = db_env
        path = _write_migration(mig_dir, "001_users.sql",
                                "CREATE TABLE users (id INTEGER PRIMARY KEY);")

        manager.run_migrations(str(mig_dir))

        # Tamper with the file
        path.write_text("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT);",
                        encoding="utf-8")

        with pytest.raises(RuntimeError, match="checksum mismatch"):
            manager.run_migrations(str(mig_dir))


class TestRollback:
    def test_failed_migration_rolls_back_entire_batch(self, db_env):
        manager, mig_dir, db_path = db_env
        _write_migration(mig_dir, "001_users.sql",
                         "CREATE TABLE users (id INTEGER PRIMARY KEY);")
        _write_migration(mig_dir, "002_bad.sql",
                         "THIS IS NOT VALID SQL;")
        _write_migration(mig_dir, "003_posts.sql",
                         "CREATE TABLE posts (id INTEGER PRIMARY KEY);")

        with pytest.raises(RuntimeError, match="002_bad.sql"):
            manager.run_migrations(str(mig_dir))

        # Nothing should have been applied — full rollback
        assert not _table_exists(db_path, "users")
        assert not _table_exists(db_path, "posts")
        applied = _get_applied(db_path)
        assert len(applied) == 0

    def test_db_usable_after_failed_migration(self, db_env):
        """After a rollback, the database should still be functional."""
        manager, mig_dir, db_path = db_env
        _write_migration(mig_dir, "001_bad.sql", "INVALID SQL;")

        with pytest.raises(RuntimeError):
            manager.run_migrations(str(mig_dir))

        # DB should still work — create a table manually
        def _create(conn):
            conn.execute("CREATE TABLE recovery (id INTEGER PRIMARY KEY)")
            conn.commit()

        manager.submit_task(_create)
        assert _table_exists(db_path, "recovery")


class TestBootstrap:
    def test_bootstrap_existing_db(self, db_env):
        """Existing DB with tables but no system_migrations should bootstrap."""
        manager, mig_dir, db_path = db_env

        # Pre-create tables outside the migration system
        def _setup(conn):
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE posts (id INTEGER PRIMARY KEY)")
            conn.commit()

        manager.submit_task(_setup)

        # Write a baseline migration that matches existing schema
        sql = """\
            CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS posts (id INTEGER PRIMARY KEY);
        """
        _write_migration(mig_dir, "001_baseline.sql", sql)
        _write_migration(mig_dir, "002_comments.sql",
                         "CREATE TABLE comments (id INTEGER PRIMARY KEY);")

        manager.run_migrations(str(mig_dir))

        # Baseline should be recorded but NOT re-executed (tables already exist)
        # 002 should be executed normally
        applied = _get_applied(db_path)
        assert "001_baseline.sql" in applied
        assert "002_comments.sql" in applied
        assert _table_exists(db_path, "comments")

    def test_bootstrap_only_applies_to_first_file(self, db_env):
        """Only the first migration gets bootstrap treatment."""
        manager, mig_dir, db_path = db_env

        # Pre-create one table
        def _setup(conn):
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            conn.commit()

        manager.submit_task(_setup)

        _write_migration(mig_dir, "001_baseline.sql",
                         "CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY);")
        _write_migration(mig_dir, "002_posts.sql",
                         "CREATE TABLE posts (id INTEGER PRIMARY KEY);")

        manager.run_migrations(str(mig_dir))

        # Both should be applied, but 002 actually runs (creates posts table)
        assert _table_exists(db_path, "posts")
        applied = _get_applied(db_path)
        assert len(applied) == 2


class TestEdgeCases:
    def test_empty_migrations_dir(self, db_env):
        """Empty directory should be a no-op."""
        manager, mig_dir, db_path = db_env
        manager.run_migrations(str(mig_dir))
        assert not _table_exists(db_path, "system_migrations")

    def test_nonexistent_migrations_dir(self, db_env):
        """Nonexistent directory should be a no-op."""
        manager, mig_dir, db_path = db_env
        manager.run_migrations("/nonexistent/path")

    def test_non_sql_files_ignored(self, db_env):
        """Only .sql files should be picked up."""
        manager, mig_dir, db_path = db_env
        (mig_dir / "README.md").write_text("ignore me")
        (mig_dir / "001_users.txt").write_text("CREATE TABLE users (id INTEGER);")
        _write_migration(mig_dir, "001_users.sql",
                         "CREATE TABLE users (id INTEGER PRIMARY KEY);")

        manager.run_migrations(str(mig_dir))

        applied = _get_applied(db_path)
        assert len(applied) == 1

    def test_two_tier_migrations(self, db_env):
        """Library and app migrations coexist in the same tracking table."""
        manager, mig_dir, db_path = db_env

        lib_dir = mig_dir / "lib"
        app_dir = mig_dir / "app"
        lib_dir.mkdir()
        app_dir.mkdir()

        _write_migration(lib_dir, "001_core.sql",
                         "CREATE TABLE logs (id INTEGER PRIMARY KEY);")
        _write_migration(app_dir, "001_app.sql",
                         "CREATE TABLE torrents (id INTEGER PRIMARY KEY);")

        manager.run_migrations(str(lib_dir), prefix="_lib/")
        manager.run_migrations(str(app_dir))

        applied = _get_applied(db_path)
        assert "_lib/001_core.sql" in applied
        assert "001_app.sql" in applied
        assert _table_exists(db_path, "logs")
        assert _table_exists(db_path, "torrents")
