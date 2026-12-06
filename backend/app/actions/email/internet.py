import base64
import imaplib
import re
import smtplib
import ssl
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from email.message import EmailMessage
from typing import cast
from urllib.parse import quote, urlencode
from urllib.request import Request

from pydantic import BaseModel

from app.actions.email.config import (
    MailConfigError,
    MailUpdate,
    MicrosoftOAuth,
    validate_credentials,
)
from app.actions.email.transports import http_json, parse_message
from app.contracts.enums import RealityBadge

TIMEOUT = 15
PROCESSED = "WarrantyPilotProcessed"
MAX_MESSAGE_BYTES = 16 * 1024 * 1024


def microsoft_token(config: MicrosoftOAuth) -> str:
    payload = {
        "client_id": config.client_id,
        "grant_type": "refresh_token",
        "refresh_token": config.refresh_token.get_secret_value(),
        "scope": (
            "https://outlook.office.com/SMTP.Send https://outlook.office.com/IMAP.AccessAsUser.All"
        ),
    }
    if config.client_secret is not None:
        payload["client_secret"] = config.client_secret.get_secret_value()
    result = http_json(
        Request(
            f"https://login.microsoftonline.com/{quote(config.tenant, safe='')}/oauth2/v2.0/token",
            data=urlencode(payload).encode(),
        )
    )
    token = result.get("access_token")
    if not isinstance(token, str) or not token:
        raise MailConfigError("missing_access_token")
    return token


def _xoauth2(username: str, token: str) -> str:
    return f"user={username}\x01auth=Bearer {token}\x01\x01"


def _folder_arg(folder: str) -> str:
    def shifted(fragment: str) -> str:
        data = base64.b64encode(fragment.encode("utf-16-be")).decode().rstrip("=")
        return "&" + data.replace("/", ",") + "-"

    encoded = re.sub(r"[^ -~]+|&", lambda m: "&-" if m[0] == "&" else shifted(m[0]), folder)
    return '"' + encoded.replace("\\", "\\\\").replace('"', '\\"') + '"'


class ConnectionResult(BaseModel):
    ok: bool
    stage: str
    detail: str


class MailServerError(RuntimeError):
    pass


@dataclass(frozen=True)
class Delivery:
    uid: str
    message: EmailMessage


def _ok(result: tuple[str, Sequence[bytes | tuple[bytes, bytes] | None]]) -> None:
    status, data = result
    if status != "OK":
        raise MailServerError(f"{status} {data}")


class InternetMail:
    badge = RealityBadge.REAL
    name = "smtp-imap"

    def __init__(
        self,
        config: MailUpdate,
        oauth: MicrosoftOAuth | None = None,
        *,
        tls_context: ssl.SSLContext | None = None,
    ) -> None:
        if oauth is None:
            validate_credentials(config)
        self.config, self.oauth = config, oauth
        self.context = tls_context or ssl.create_default_context()

    def _smtp_client(self) -> smtplib.SMTP:
        cfg = self.config.smtp
        if cfg.security == "ssl":
            return smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=TIMEOUT, context=self.context)
        return smtplib.SMTP(cfg.host, cfg.port, timeout=TIMEOUT)

    def _smtp_login(self, client: smtplib.SMTP) -> tuple[int, bytes]:
        cfg = self.config.smtp
        if cfg.security == "starttls":
            client.starttls(context=self.context)
        client.ehlo_or_helo_if_needed()
        if self.oauth is not None:
            auth = _xoauth2(cfg.username, microsoft_token(self.oauth))
            return client.auth("XOAUTH2", lambda challenge=None: auth if challenge is None else "")
        password = self.config.smtp_password
        assert password is not None
        return client.login(cfg.username, password.get_secret_value())

    @contextmanager
    def _imap_client(self) -> Iterator[imaplib.IMAP4]:
        cfg = self.config.imap
        client = (
            imaplib.IMAP4_SSL(cfg.host, cfg.port, ssl_context=self.context, timeout=TIMEOUT)
            if cfg.security == "ssl"
            else imaplib.IMAP4(cfg.host, cfg.port, timeout=TIMEOUT)
        )
        with client:
            yield client

    def _imap_login(self, client: imaplib.IMAP4) -> list[bytes]:
        cfg = self.config.imap
        if cfg.security == "starttls":
            client.starttls(ssl_context=self.context)
        if self.oauth is not None:
            auth = _xoauth2(cfg.username, microsoft_token(self.oauth)).encode()
            _, data = client.authenticate(
                "XOAUTH2", lambda challenge: auth if not challenge else b""
            )
            return cast("list[bytes]", data)
        password = self.config.imap_password
        assert password is not None
        _, login_data = client.login(cfg.username, password.get_secret_value())
        return login_data

    def _select(self, client: imaplib.IMAP4) -> str:
        _ok(client.select(_folder_arg(self.config.folder)))
        _, flags = client.response("PERMANENTFLAGS")
        tokens = {
            token.strip(b"()").lower()
            for token in b" ".join(flag for flag in flags if isinstance(flag, bytes)).split()
        }
        if tokens.intersection({b"\\*", PROCESSED.lower().encode()}):
            return PROCESSED
        if b"\\seen" in tokens:
            return "\\Seen"
        raise MailServerError("IMAP folder does not allow messages to be marked")

    def _redact(self, value: str, secret: str) -> str:
        encoded = secret.encode()
        for representation in {repr(encoded)[2:-1], secret, base64.b64encode(encoded).decode()}:
            value = value.replace(representation, "[redacted]")
        return value

    def _safe_response(self, value: str) -> str:
        smtp_password = self.config.smtp_password
        if smtp_password is not None and (secret := smtp_password.get_secret_value()):
            value = self._redact(value, f"\x00{self.config.smtp.username}\x00{secret}")
        credentials = [smtp_password, self.config.imap_password]
        if self.oauth is not None:
            credentials.extend([self.oauth.refresh_token, self.oauth.client_secret])
        for credential in credentials:
            if credential is not None and (secret := credential.get_secret_value()):
                value = self._redact(value, secret)
        return "".join(char for char in value if char.isprintable())[:500]

    def _failure(self, stage: str, error: Exception) -> ConnectionResult:
        return ConnectionResult(
            ok=False, stage=stage, detail=self._safe_response(f"{type(error).__name__}: {error}")
        )

    def test_smtp(self) -> ConnectionResult:
        stage = "connect"
        try:
            with self._smtp_client() as client:
                stage = "login"
                code, detail = self._smtp_login(client)
                return ConnectionResult(
                    ok=True,
                    stage=stage,
                    detail=self._safe_response(f"{code} {detail.decode(errors='replace')}"),
                )
        except Exception as error:
            return self._failure(stage, error)

    def test_imap(self) -> ConnectionResult:
        stage = "connect"
        try:
            with self._imap_client() as client:
                stage = "login"
                result = self._imap_login(client)
                stage = "folder"
                self._select(client)
                detail = b" ".join(result).decode(errors="replace")
                return ConnectionResult(
                    ok=True, stage=stage, detail=self._safe_response(f"OK {detail}")
                )
        except Exception as error:
            return self._failure(stage, error)

    def send(self, msg: EmailMessage) -> None:
        with self._smtp_client() as client:
            self._smtp_login(client)
            client.send_message(msg)

    def find_sent(self, message_id: str) -> bool:
        # SMTP does not offer a sent-mail lookup. The ledger fails closed on uncertain sends.
        return False

    def fetch_replies(self) -> list[EmailMessage]:
        with self.deliveries() as (batch, _):
            return [item.message for item in batch]

    @contextmanager
    def deliveries(self) -> Iterator[tuple[list[Delivery], Callable[[], None]]]:
        with self._imap_client() as client:
            self._imap_login(client)
            flag = self._select(client)
            criterion = ("UNSEEN",) if flag == "\\Seen" else ("UNKEYWORD", flag)
            search = client.uid("SEARCH", *criterion, "SMALLER", str(MAX_MESSAGE_BYTES))
            _ok(search)
            uids = search[1][0]
            batch: list[Delivery] = []
            if isinstance(uids, bytes):
                for uid in uids.decode("ascii").split()[:25]:
                    if not uid.isdigit():
                        raise MailServerError("Invalid IMAP UID")
                    fetched = client.uid("FETCH", uid, "(BODY.PEEK[])")
                    _ok(fetched)
                    for entry in fetched[1]:
                        if isinstance(entry, tuple):
                            batch.append(Delivery(uid, parse_message(entry[1])))
                            break

            def acknowledge() -> None:
                if batch:
                    uid_set = ",".join(item.uid for item in batch)
                    _ok(client.uid("STORE", uid_set, "+FLAGS.SILENT", f"({flag})"))

            yield batch, acknowledge
