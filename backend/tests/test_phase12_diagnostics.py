"""Phase 12 diagnostics: SDK tool discovery and pre-migration databases."""

import sqlite3

from backend import maintenance
from backend.builds import environment


def test_sdk_tools_are_found_in_the_sdk_when_not_on_path(tmp_path, monkeypatch):
    sdk = tmp_path / "Sdk"
    tool = sdk / "platform-tools" / "adb.exe"
    tool.parent.mkdir(parents=True)
    tool.write_bytes(b"")
    monkeypatch.setattr(environment.shutil, "which", lambda name: None)
    monkeypatch.setattr(environment, "_sdk_path", lambda: sdk)
    assert environment.sdk_tool("adb", "platform-tools") == str(tool)
    assert environment.sdk_tool("emulator", "emulator") is None
    monkeypatch.setattr(environment, "_sdk_path", lambda: None)
    assert environment.sdk_tool("adb", "platform-tools") is None


def test_path_tools_take_precedence(monkeypatch):
    monkeypatch.setattr(environment.shutil, "which", lambda name: "/usr/bin/adb")
    assert environment.sdk_tool("adb", "platform-tools") == "/usr/bin/adb"


def test_integrity_reports_a_pre_migration_database_instead_of_failing(tmp_path):
    database = tmp_path / "phase1.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE applications (id TEXT PRIMARY KEY)")
    report = maintenance.integrity(f"sqlite:///{database.as_posix()}")
    assert report["migration_current"] is None and report["migration_up_to_date"] is False
    assert report["integrity_check"] == "ok"
