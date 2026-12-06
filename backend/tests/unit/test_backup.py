import io
import json
import sqlite3
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.contracts.enums import EventType
from app.core.backup import (
    BackupError,
    create_backup,
    list_backups,
    main,
    restore_backup,
    verify_backup,
)
from app.core.db import create_schema, make_engine, make_session_factory
from app.core.journal import anchor, append_event, configure_journal_key, verify_with_engine
from app.core.settings import AppSettings
from app.core.tables import events


def _make_file_settings(root: Path, key: str = "backup-test-secret-key-0123456789") -> AppSettings:
    return AppSettings(
        _env_file=None,
        environment="dev",
        database_url=f"sqlite:///{root / 'warrantypilot.db'}",
        journal_anchor_key=SecretStr(key),
        anchor_file=root / "anchors" / "anchors.jsonl",
        journal_archive_dir=root / "journal-archive",
        email_sent_ledger_path=root / "email_sent.jsonl",
        followup_outbox_path=root / "followup.sqlite3",
        maildir_path=root / "mail",
    )


def _seed_sample_data(settings: AppSettings, browser_dir: Path) -> None:
    configure_journal_key(settings.journal_anchor_key)
    engine = make_engine(settings.database_url)
    try:
        create_schema(engine)
        session_factory = make_session_factory(engine)
        with session_factory.begin() as session:
            append_event(session, EventType.CASE_CREATED, payload={"case": "C-1"})
            append_event(session, EventType.STATUS_CHANGED, payload={"to": "sent"})
            anchor(session, settings)
            append_event(session, EventType.STATUS_CHANGED, payload={"to": "resolved"})
    finally:
        engine.dispose()

    settings.journal_archive_dir.mkdir(parents=True, exist_ok=True)
    (settings.journal_archive_dir / "snapshot.jsonl").write_text('{"seq":1}\n', encoding="utf-8")
    settings.email_sent_ledger_path.write_text('{"id":"msg-1"}\n', encoding="utf-8")

    with sqlite3.connect(str(settings.followup_outbox_path)) as conn:
        conn.execute("CREATE TABLE outbox (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO outbox (body) VALUES ('hello')")
        conn.commit()

    (browser_dir / "screenshots").mkdir(parents=True, exist_ok=True)
    (browser_dir / "screenshots" / "step1.png").write_bytes(b"PNG-DATA")


def test_backup_and_restore_preserves_journal_chain(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    src_browser = src_root / "browser"
    src_settings = _make_file_settings(src_root)
    _seed_sample_data(src_settings, src_browser)

    backup_dir = tmp_path / "backups"
    created = create_backup(src_settings, backup_dir, retention=5, browser_runtime_dir=src_browser)
    assert created.archive_path.is_file()
    assert created.file_count >= 5

    verify_report = verify_backup(created.archive_path, src_settings)
    assert verify_report["ok"] is True
    assert verify_report["anchors_ok"] is True
    assert verify_report["checked"] == 4

    dst_root = tmp_path / "dst"
    dst_browser = dst_root / "browser"
    dst_settings = _make_file_settings(dst_root)

    restored = restore_backup(
        created.archive_path,
        dst_settings,
        browser_runtime_dir=dst_browser,
        verify_journal=True,
    )
    assert restored.journal_ok is True
    assert restored.journal_checked == 4
    assert (dst_root / "journal-archive" / "snapshot.jsonl").read_text(encoding="utf-8") == (
        '{"seq":1}\n'
    )
    assert (dst_root / "email_sent.jsonl").read_text(encoding="utf-8") == '{"id":"msg-1"}\n'
    assert (dst_browser / "screenshots" / "step1.png").read_bytes() == b"PNG-DATA"

    configure_journal_key(dst_settings.journal_anchor_key)
    dst_engine = make_engine(dst_settings.database_url)
    try:
        assert verify_with_engine(dst_engine, dst_settings)["ok"] is True
        with make_session_factory(dst_engine)() as session:
            count = len(session.execute(select(events.c.seq)).all())
            assert count == 4
    finally:
        dst_engine.dispose()


def test_backup_rotation_keeps_newest_archives(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    src_settings = _make_file_settings(src_root)
    _seed_sample_data(src_settings, src_root / "browser")
    backup_dir = tmp_path / "backups"

    create_backup(src_settings, backup_dir, retention=2)
    create_backup(src_settings, backup_dir, retention=2)
    third = create_backup(src_settings, backup_dir, retention=2)

    remaining = list_backups(backup_dir)
    assert len(remaining) == 2
    assert len(third.removed_old_archives) == 1


def test_backup_rotation_and_listing_order_same_second_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FrozenClock:
        @staticmethod
        def now(tz: object) -> datetime:
            return datetime(2026, 1, 1, tzinfo=UTC)

    monkeypatch.setattr("app.core.backup.datetime", FrozenClock)
    settings = _make_file_settings(tmp_path)
    _seed_sample_data(settings, tmp_path / "browser")
    backup_dir = tmp_path / "backups"
    archives = [create_backup(settings, backup_dir).archive_path for _ in range(11)]
    latest = create_backup(settings, backup_dir, retention=2)

    assert list_backups(backup_dir) == [latest.archive_path, archives[-1]]
    after_rotation = create_backup(settings, backup_dir, retention=2)

    assert list_backups(backup_dir) == [after_rotation.archive_path, latest.archive_path]


def test_restore_clears_files_not_present_in_snapshot(tmp_path: Path) -> None:
    src = _make_file_settings(tmp_path / "src")
    (tmp_path / "src").mkdir()
    engine = make_engine(src.database_url)
    try:
        create_schema(engine)
    finally:
        engine.dispose()
    created = create_backup(src, tmp_path / "backups")
    dest = _make_file_settings(tmp_path / "dst")
    browser = tmp_path / "dst/browser"
    _seed_sample_data(dest, browser)

    restore_backup(created.archive_path, dest, browser_runtime_dir=browser)

    assert not list(dest.journal_archive_dir.glob("*"))
    assert not dest.email_sent_ledger_path.exists()
    assert not dest.followup_outbox_path.exists()


def test_restore_rejects_wrong_anchor_key_without_overwriting_db(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    src_settings = _make_file_settings(src_root, key="correct-anchor-key-0123456789")
    _seed_sample_data(src_settings, src_root / "browser")
    created = create_backup(src_settings, tmp_path / "backups")

    dst_root = tmp_path / "dst"
    dst_root.mkdir()
    existing_db = dst_root / "warrantypilot.db"
    existing_db.write_bytes(b"original-live-db")
    wrong_settings = _make_file_settings(dst_root, key="wrong-anchor-key-0000000000")

    with pytest.raises(BackupError, match="journal verification failed"):
        restore_backup(created.archive_path, wrong_settings)

    assert existing_db.read_bytes() == b"original-live-db"


def test_restore_rejects_tampered_checksum(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    src_settings = _make_file_settings(src_root)
    _seed_sample_data(src_settings, src_root / "browser")
    created = create_backup(src_settings, tmp_path / "backups")

    tampered = tmp_path / "tampered.tar.gz"
    with (
        tarfile.open(created.archive_path, "r:gz") as src_tar,
        tarfile.open(tampered, "w:gz") as dst_tar,
    ):
        for member in src_tar.getmembers():
            extracted = src_tar.extractfile(member)
            assert extracted is not None
            data = extracted.read()
            if member.name == "email_sent.jsonl":
                data = b'{"id":"tampered"}\n'
            info = tarfile.TarInfo(name=member.name)
            info.size = len(data)
            dst_tar.addfile(info, io.BytesIO(data))

    with pytest.raises(BackupError, match="Checksum mismatch"):
        restore_backup(tampered, _make_file_settings(tmp_path / "dst"))


def test_restore_rejects_path_traversal_archive(tmp_path: Path) -> None:
    malicious = tmp_path / "malicious.tar.gz"
    with tarfile.open(malicious, "w:gz") as tar:
        info = tarfile.TarInfo(name="../escape.txt")
        payload = b"evil"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    with pytest.raises(BackupError, match="Unsafe path"):
        restore_backup(malicious, _make_file_settings(tmp_path / "dst"))


def test_backup_cli_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    settings = _make_file_settings(root)
    _seed_sample_data(settings, root / "browser")

    monkeypatch.setattr("app.core.backup.get_settings", lambda: settings)
    backup_dir = tmp_path / "cli-backups"

    assert main(["create", "--output-dir", str(backup_dir), "--retention", "3"]) == 0
    created_payload = json.loads(capsys.readouterr().out)
    archive = Path(created_payload["archive"])
    assert archive.is_file()

    assert main(["list", "--output-dir", str(backup_dir)]) == 0
    assert str(archive) in capsys.readouterr().out

    assert main(["verify", str(archive)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert main(["restore", str(archive)]) == 0
    assert json.loads(capsys.readouterr().out)["journal_ok"] is True
