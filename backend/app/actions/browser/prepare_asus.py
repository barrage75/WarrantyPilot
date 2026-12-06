"""Prepare the public ASUS RMA serial-number form without submitting it."""

from __future__ import annotations

import argparse
import asyncio
import sys
from urllib.parse import urlsplit
from uuid import uuid4

from app.actions.browser.allowlist import UrlAllowlist
from app.actions.browser.drivers.base import BrowserSessionJob, StepReporter
from app.actions.browser.drivers.hcompany import HCompanyDriver
from app.actions.browser.errors import PortalError, PortalErrorCode
from app.actions.browser.settings import BrowserSettings
from app.rules.catalogue import load_catalogue

ASUS_HOST = "rma.asus.com"


class AsusPrepareAllowlist(UrlAllowlist):
    def allows(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        return parts.scheme == "https" and parts.netloc in {ASUS_HOST, f"{ASUS_HOST}:443"}


async def prepare_asus(serial: str, settings: BrowserSettings, *, reporter: StepReporter) -> str:
    portal = next((item.portal for item in load_catalogue() if item.id == "asus"), None)
    if portal is None:
        raise PortalError(PortalErrorCode.PORTAL_ERROR, "ASUS RMA portal missing from catalogue")
    job = BrowserSessionJob(
        screenshot_dir=settings.screenshot_dir / "asus" / str(uuid4()),
        allowlist=AsusPrepareAllowlist(),
        settings=settings,
        reporter=reporter,
    )
    await asyncio.wait_for(
        HCompanyDriver().prepare(job, url=portal.value, host=ASUS_HOST, serial=serial),
        timeout=settings.action_timeout_seconds,
    )
    return portal.value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lang", choices=("fr", "en"), default="fr")
    args = parser.parse_args()
    french = args.lang == "fr"
    settings = BrowserSettings.from_env()
    if (
        settings.hcompany_api_key is None
        or not settings.hcompany_api_key.get_secret_value().strip()
    ):
        print(
            "Configurez HCOMPANY_API_KEY pour activer Holo."
            if french
            else "Set HCOMPANY_API_KEY to enable Holo.",
            file=sys.stderr,
        )
        return 1
    if sys.stdin.isatty():
        print(
            "Numéro de série ASUS (Entrée pour valider) :"
            if french
            else "ASUS serial number (press Enter to continue):",
            file=sys.stderr,
        )
    serial = sys.stdin.readline(101).strip()
    if (
        not serial
        or len(serial) > 80
        or not all(c.isascii() and (c.isalnum() or c in "-_") for c in serial)
    ):
        print("Numéro de série invalide." if french else "Invalid serial number.", file=sys.stderr)
        return 1

    def show_step(_text: str, path: str | None) -> None:
        if path:
            print(path)

    try:
        url = asyncio.run(
            prepare_asus(serial, settings, reporter=StepReporter(show_step, "hcompany"))
        )
    except (PortalError, TimeoutError) as exc:
        code = (
            exc.code.value if isinstance(exc, PortalError) else PortalErrorCode.PORTAL_TIMEOUT.value
        )
        text = (
            "Préparation interrompue. Aucun envoi. Reprenez le dossier sur le portail ASUS."
            if french
            else "Preparation interrupted. Nothing submitted. Continue on the ASUS portal."
        )
        print(f"{text} ({code})", file=sys.stderr)
        return 1
    print(
        f"Numéro de série prérempli dans la capture, sans envoi. Reprenez sur {url}."
        if french
        else f"Serial number prefilled in the screenshot, not submitted. Continue at {url}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
