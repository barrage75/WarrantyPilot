from pathlib import Path

from app.actions.email.local_smtp_server import LocalSmtpServer
from app.actions.email.transports import LocalSmtpTransport


def test_local_smtp_transport_creates_nested_maildir(tmp_path: Path) -> None:
    maildir_path = tmp_path / "a" / "b" / "mail"
    LocalSmtpTransport(2525, maildir_path)
    assert maildir_path.is_dir()
    assert (maildir_path / "tmp").is_dir()


def test_local_smtp_server_creates_nested_maildir(tmp_path: Path) -> None:
    maildir_path = tmp_path / "a" / "b" / "mail"
    LocalSmtpServer(str(maildir_path))
    assert maildir_path.is_dir()
    assert (maildir_path / "tmp").is_dir()
