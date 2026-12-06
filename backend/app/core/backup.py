"""Backup, rotation, and verified restoration of WarrantyPilot persistent data."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.db import make_engine
from app.core.journal import configure_journal_key, verify_with_engine
from app.core.settings import AppSettings, get_settings

BACKUP_PREFIX = "warranty-backup-"
BACKUP_SUFFIX = ".tar.gz"
MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1


class BackupError(RuntimeError):
    """Raised when creating, validating, or restoring a backup fails."""


@dataclass(frozen=True)
class BackupResult:
    archive_path: Path
    created_at: str
    file_count: int
    removed_old_archives: tuple[Path, ...]


@dataclass(frozen=True)
class RestoreResult:
    archive_path: Path
    restored_files: tuple[str, ...]
    journal_ok: bool
    journal_checked: int


def sqlite_path_from_url(database_url: str) -> Path:
    if not database_url.startswith("sqlite:///"):
        raise BackupError(f"Unsupported database URL for file backup: {database_url}")
    raw_path = database_url.removeprefix("sqlite:///")
    if not raw_path or raw_path == ":memory:":
        raise BackupError("Cannot back up an in-memory SQLite database")
    return Path(raw_path).expanduser()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sqlite_online_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(source)) as src_conn, sqlite3.connect(str(destination)) as dst_conn:
        src_conn.backup(dst_conn)


def _copy_tree(source: Path, destination: Path) -> None:
    if not source.is_dir():
        return
    for item in sorted(source.rglob("*")):
        if item.is_file() and not item.is_symlink():
            rel = item.relative_to(source)
            target = destination / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def _collect_checksums(root: Path) -> dict[str, str]:
    checksums: dict[str, str] = {}
    for item in sorted(root.rglob("*")):
        if item.is_file():
            rel = item.relative_to(root).as_posix()
            checksums[rel] = _sha256_file(item)
    return checksums


def rotate_backups(backup_dir: Path, keep: int = 14) -> list[Path]:
    if keep < 1:
        raise BackupError("Retention count must be at least 1")
    removed: list[Path] = []
    for stale in list_backups(backup_dir)[keep:]:
        stale.unlink(missing_ok=True)
        removed.append(stale)
    return removed


def create_backup(
    settings: AppSettings,
    backup_dir: Path,
    *,
    retention: int = 14,
    browser_runtime_dir: Path | None = None,
) -> BackupResult:
    db_path = sqlite_path_from_url(settings.database_url)
    if not db_path.is_file():
        raise BackupError(f"Database file does not exist: {db_path}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    counters = (
        count
        for existing, count, _ in map(_backup_order, list_backups(backup_dir))
        if existing == stamp
    )
    counter = max(counters, default=-1) + 1
    suffix = f"-{counter}" if counter else ""
    archive_path = backup_dir / f"{BACKUP_PREFIX}{stamp}{suffix}{BACKUP_SUFFIX}"

    with tempfile.TemporaryDirectory(prefix="wp-backup-") as tmp:
        stage = Path(tmp)
        _sqlite_online_copy(db_path, stage / "database.sqlite3")

        anchor_file = settings.anchor_file.expanduser()
        if anchor_file.is_file():
            target = stage / "anchors" / "anchors.jsonl"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(anchor_file, target)

        archive_dir = settings.journal_archive_dir.expanduser()
        if archive_dir.is_dir():
            _copy_tree(archive_dir, stage / "journal-archive")

        sent_ledger = settings.email_sent_ledger_path.expanduser()
        if sent_ledger.is_file():
            shutil.copy2(sent_ledger, stage / "email_sent.jsonl")

        outbox_path = settings.followup_outbox_path.expanduser()
        if outbox_path.is_file():
            _sqlite_online_copy(outbox_path, stage / "followup.sqlite3")

        if browser_runtime_dir is not None and browser_runtime_dir.expanduser().is_dir():
            _copy_tree(browser_runtime_dir.expanduser(), stage / "browser")

        files_map = _collect_checksums(stage)
        manifest: dict[str, Any] = {
            "version": MANIFEST_VERSION,
            "created_at": now.isoformat(),
            "files": files_map,
        }
        (stage / MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        tmp_archive = backup_dir / f".{archive_path.name}.tmp"
        try:
            with tarfile.open(tmp_archive, "w:gz") as tar:
                for item in sorted(stage.rglob("*")):
                    if item.is_file():
                        tar.add(item, arcname=item.relative_to(stage).as_posix())
            tmp_archive.replace(archive_path)
        finally:
            tmp_archive.unlink(missing_ok=True)

    removed = tuple(rotate_backups(backup_dir, keep=retention))
    return BackupResult(
        archive_path=archive_path,
        created_at=now.isoformat(),
        file_count=len(files_map),
        removed_old_archives=removed,
    )


def _safe_extract_tar(archive_path: Path, target_dir: Path) -> None:
    resolved_target = target_dir.resolve()
    try:
        with tarfile.open(archive_path, "r:gz") as tar:
            members = tar.getmembers()
            for member in members:
                if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                    raise BackupError(f"Unsupported entry in backup archive: {member.name}")
                member_path = Path(member.name)
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise BackupError(f"Unsafe path in backup archive: {member.name}")
                dest = (resolved_target / member_path).resolve()
                if not dest.is_relative_to(resolved_target):
                    raise BackupError(f"Path escapes extraction directory: {member.name}")
            for member in members:
                if member.isdir():
                    (resolved_target / member.name).mkdir(parents=True, exist_ok=True)
                else:
                    dest = resolved_target / member.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    extracted = tar.extractfile(member)
                    if extracted is None:
                        raise BackupError(f"Could not read entry from archive: {member.name}")
                    with extracted, dest.open("wb") as out:
                        shutil.copyfileobj(extracted, out)
    except tarfile.TarError as error:
        raise BackupError(f"Invalid backup archive: {error}") from error


def _validate_stage(stage: Path) -> dict[str, str]:
    manifest_file = stage / MANIFEST_NAME
    if not manifest_file.is_file():
        raise BackupError("Backup archive is missing manifest.json")
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BackupError(f"Invalid manifest.json: {error}") from error
    if not isinstance(manifest, dict) or manifest.get("version") != MANIFEST_VERSION:
        raise BackupError("Unsupported backup manifest version")
    files_map = manifest.get("files")
    if not isinstance(files_map, dict) or "database.sqlite3" not in files_map:
        raise BackupError("Backup manifest is missing database.sqlite3")
    validated: dict[str, str] = {}
    for rel_path, expected_sha in files_map.items():
        if not isinstance(rel_path, str) or not isinstance(expected_sha, str):
            raise BackupError("Invalid file entry in manifest.json")
        candidate = (stage / rel_path).resolve()
        if not candidate.is_relative_to(stage.resolve()) or not candidate.is_file():
            raise BackupError(f"Missing file listed in manifest: {rel_path}")
        actual_sha = _sha256_file(candidate)
        if actual_sha != expected_sha:
            raise BackupError(f"Checksum mismatch for {rel_path}")
        validated[rel_path] = expected_sha
    return validated


def _verify_staged_journal(stage: Path, settings: AppSettings) -> dict[str, Any]:
    staged_db = stage / "database.sqlite3"
    staged_anchor = stage / "anchors" / "anchors.jsonl"
    staged_settings = settings.model_copy(
        update={
            "database_url": f"sqlite:///{staged_db.resolve()}",
            "anchor_file": staged_anchor,
        }
    )
    configure_journal_key(staged_settings.journal_anchor_key)
    staged_engine = make_engine(staged_settings.database_url)
    try:
        return verify_with_engine(staged_engine, staged_settings)
    finally:
        staged_engine.dispose()


def verify_backup(archive_path: Path, settings: AppSettings) -> dict[str, Any]:
    if not archive_path.is_file():
        raise BackupError(f"Backup archive not found: {archive_path}")
    with tempfile.TemporaryDirectory(prefix="wp-verify-") as tmp:
        stage = Path(tmp)
        _safe_extract_tar(archive_path, stage)
        _validate_stage(stage)
        return _verify_staged_journal(stage, settings)


def _atomic_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = destination.parent / f".{destination.name}.restore-tmp"
    try:
        shutil.copy2(source, tmp_file)
        tmp_file.replace(destination)
    finally:
        tmp_file.unlink(missing_ok=True)


def restore_backup(
    archive_path: Path,
    settings: AppSettings,
    *,
    browser_runtime_dir: Path | None = None,
    verify_journal: bool = True,
) -> RestoreResult:
    if not archive_path.is_file():
        raise BackupError(f"Backup archive not found: {archive_path}")
    db_path = sqlite_path_from_url(settings.database_url)

    with tempfile.TemporaryDirectory(prefix="wp-restore-") as tmp:
        stage = Path(tmp)
        _safe_extract_tar(archive_path, stage)
        files_map = _validate_stage(stage)

        if verify_journal:
            staged_report = _verify_staged_journal(stage, settings)
            if not staged_report["ok"]:
                raise BackupError(
                    "Backup journal verification failed before restore "
                    f"(first_bad_seq={staged_report['first_bad_seq']}, "
                    f"anchors_ok={staged_report['anchors_ok']})"
                )

        _atomic_copy(stage / "database.sqlite3", db_path)
        for sidecar in (f"{db_path}-wal", f"{db_path}-shm"):
            Path(sidecar).unlink(missing_ok=True)

        staged_anchor = stage / "anchors" / "anchors.jsonl"
        anchor_dest = settings.anchor_file.expanduser()
        if staged_anchor.is_file():
            _atomic_copy(staged_anchor, anchor_dest)
        elif anchor_dest.exists():
            anchor_dest.unlink()

        staged_archives = stage / "journal-archive"
        archive_dest = settings.journal_archive_dir.expanduser()
        if archive_dest.exists():
            shutil.rmtree(archive_dest)
        if staged_archives.is_dir():
            _copy_tree(staged_archives, archive_dest)

        staged_ledger = stage / "email_sent.jsonl"
        ledger_dest = settings.email_sent_ledger_path.expanduser()
        if staged_ledger.is_file():
            _atomic_copy(staged_ledger, ledger_dest)
        else:
            ledger_dest.unlink(missing_ok=True)

        staged_outbox = stage / "followup.sqlite3"
        outbox_dest = settings.followup_outbox_path.expanduser()
        if staged_outbox.is_file():
            _atomic_copy(staged_outbox, outbox_dest)
        else:
            outbox_dest.unlink(missing_ok=True)

        staged_browser = stage / "browser"
        if browser_runtime_dir is not None and staged_browser.is_dir():
            browser_dest = browser_runtime_dir.expanduser()
            if browser_dest.exists():
                shutil.rmtree(browser_dest)
            _copy_tree(staged_browser, browser_dest)

    journal_ok = True
    journal_checked = 0
    if verify_journal:
        configure_journal_key(settings.journal_anchor_key)
        restored_engine = make_engine(settings.database_url)
        try:
            report = verify_with_engine(restored_engine, settings)
        finally:
            restored_engine.dispose()
        journal_ok = bool(report["ok"])
        journal_checked = int(report["checked"])
        if not journal_ok:
            raise BackupError(
                "Journal verification failed after restore "
                f"(first_bad_seq={report['first_bad_seq']}, anchors_ok={report['anchors_ok']})"
            )

    return RestoreResult(
        archive_path=archive_path,
        restored_files=tuple(sorted(files_map)),
        journal_ok=journal_ok,
        journal_checked=journal_checked,
    )


def _backup_order(path: Path) -> tuple[str, int, str]:
    name = path.name.removeprefix(BACKUP_PREFIX).removesuffix(BACKUP_SUFFIX)
    stamp = name[:15]
    counter = name[15:].removeprefix("-")
    return stamp, int(counter) if counter.isascii() and counter.isdecimal() else 0, name


def list_backups(backup_dir: Path) -> list[Path]:
    if not backup_dir.is_dir():
        return []
    return sorted(
        (
            path
            for path in backup_dir.iterdir()
            if path.is_file()
            and path.name.startswith(BACKUP_PREFIX)
            and path.name.endswith(BACKUP_SUFFIX)
        ),
        key=_backup_order,
        reverse=True,
    )


def _default_backup_dir(settings: AppSettings) -> Path:
    db_path = sqlite_path_from_url(settings.database_url)
    return db_path.parent / "backups"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.core.backup",
        description="Backup, rotate, verify, and restore WarrantyPilot data.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create", help="Create a compressed backup archive.")
    create_parser.add_argument("--output-dir", type=Path, default=None)
    create_parser.add_argument("--retention", type=int, default=14)
    create_parser.add_argument("--browser-dir", type=Path, default=None)

    restore_parser = subparsers.add_parser("restore", help="Restore data from a backup archive.")
    restore_parser.add_argument("archive", type=Path)
    restore_parser.add_argument("--browser-dir", type=Path, default=None)
    restore_parser.add_argument("--no-verify", action="store_true")

    verify_parser = subparsers.add_parser("verify", help="Verify checksums and journal chain.")
    verify_parser.add_argument("archive", type=Path)

    list_parser = subparsers.add_parser("list", help="List available backup archives.")
    list_parser.add_argument("--output-dir", type=Path, default=None)

    args = parser.parse_args(argv)
    settings = get_settings()

    try:
        if args.command == "create":
            target_dir = args.output_dir or _default_backup_dir(settings)
            result = create_backup(
                settings,
                target_dir,
                retention=args.retention,
                browser_runtime_dir=args.browser_dir,
            )
            print(
                json.dumps(
                    {
                        "archive": str(result.archive_path),
                        "created_at": result.created_at,
                        "files": result.file_count,
                        "removed": [str(p) for p in result.removed_old_archives],
                    },
                    ensure_ascii=False,
                )
            )
            return 0

        if args.command == "restore":
            restore_res = restore_backup(
                args.archive,
                settings,
                browser_runtime_dir=args.browser_dir,
                verify_journal=not args.no_verify,
            )
            print(
                json.dumps(
                    {
                        "archive": str(restore_res.archive_path),
                        "restored_files": list(restore_res.restored_files),
                        "journal_ok": restore_res.journal_ok,
                        "journal_checked": restore_res.journal_checked,
                    },
                    ensure_ascii=False,
                )
            )
            return 0

        if args.command == "verify":
            report = verify_backup(args.archive, settings)
            print(json.dumps(report, ensure_ascii=False))
            return 0 if report["ok"] else 1

        if args.command == "list":
            target_dir = args.output_dir or _default_backup_dir(settings)
            for item in list_backups(target_dir):
                print(item)
            return 0
    except BackupError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
