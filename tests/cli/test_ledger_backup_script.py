"""The ledger backup script resolves the shared ledger and never overwrites one."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from scripts import ledger_backup


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE intents (intent_id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO intents VALUES ('one')")
        db.commit()
    monkeypatch.setattr(ledger_backup, "get_profile_ledger", lambda config: path)
    return path


def test_save_writes_a_backup_of_the_profile_ledger(ledger, tmp_path, capsys):
    backup = tmp_path / "out" / "ledger.bak"

    assert ledger_backup.main(["save", str(backup)]) == 0

    assert json.loads(capsys.readouterr().out) == {"backup": str(backup), "rows": {"intents": 1}}
    assert backup.is_file()


def test_save_refuses_to_overwrite_a_backup(ledger, tmp_path, capsys):
    backup = tmp_path / "ledger.bak"
    backup.write_bytes(b"keep")

    assert ledger_backup.main(["save", str(backup)]) == 1

    assert "never overwritten" in capsys.readouterr().err
    assert backup.read_bytes() == b"keep"


def test_create_defaults_to_the_profile_ledger_and_warns(ledger, tmp_path, capsys):
    backup = tmp_path / "ledger.bak"
    assert ledger_backup.main(["save", str(backup)]) == 0
    capsys.readouterr()
    ledger.unlink()

    assert ledger_backup.main(["create", str(backup)]) == 0

    captured = capsys.readouterr()
    assert ledger.is_file()
    assert json.loads(captured.out)["rows"] == {"intents": 1}
    assert "compare open orders and positions on every venue" in captured.err


def test_create_never_replaces_the_profile_ledger(ledger, tmp_path, capsys):
    backup = tmp_path / "ledger.bak"
    assert ledger_backup.main(["save", str(backup)]) == 0
    capsys.readouterr()
    before = ledger.read_bytes()

    assert ledger_backup.main(["create", str(backup)]) == 1

    assert "never replaced" in capsys.readouterr().err
    assert ledger.read_bytes() == before


def test_check_reports_problems_with_a_failing_exit_code(tmp_path, capsys):
    damaged = tmp_path / "damaged.bak"
    damaged.write_bytes(b"not a database" * 50)

    assert ledger_backup.main(["check", str(damaged)]) == 1

    assert json.loads(capsys.readouterr().out)["problems"]


def test_save_reports_a_source_that_is_not_a_database(tmp_path, monkeypatch, capsys):
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database" * 50)
    monkeypatch.setattr(ledger_backup, "get_profile_ledger", lambda config: broken)

    assert ledger_backup.main(["save", str(tmp_path / "ledger.bak")]) == 1

    assert capsys.readouterr().err.startswith("Error:")
