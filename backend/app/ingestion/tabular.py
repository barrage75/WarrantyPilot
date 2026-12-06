"""CSV and Excel (.xlsx) importer for company fleet (equipment) and people.

Supports 3-step import workflow:
1. Parse file headers and sample rows + auto-suggest column mapping.
2. Preview with row-by-row validation, serial/email deduplication, and warnings.
3. Commit valid rows into DB, create inventory facts, and evaluate warranties.
"""

from __future__ import annotations

import csv
import re
import unicodedata
import zipfile
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import openpyxl
from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from app.contracts.enums import FactField, FactSource
from app.contracts.interfaces import RulesEngine
from app.contracts.models import Equipment, Fact, Person, Provenance, Rule
from app.core import tables
from app.core.warranty import inventory_verdict, stored_inventory
from app.ingestion.controls.duplicates import normalize
from app.rules.catalogue import Manufacturer, contains, label, load_catalogue

MAX_TABULAR_BYTES = 10 * 1024 * 1024
MAX_TABULAR_ROWS = 5000
MAX_XLSX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_XLSX_COMPRESSION_RATIO = 100
MAX_XLSX_ENTRIES = 10_000

ImportKind = Literal["equipment", "people"]

EQUIPMENT_FIELDS: tuple[str, ...] = (
    "brand",
    "model",
    "serial",
    "category",
    "purchase_date",
    "purchase_price",
    "currency",
    "supplier",
    "supplier_email",
    "assigned_to",
    "site",
    "invoice_number",
    "delivery_date",
    "ship_date",
    "in_loan_stock",
)
EQUIPMENT_REQUIRED: frozenset[str] = frozenset({"brand", "model", "serial"})

PEOPLE_FIELDS: tuple[str, ...] = ("name", "email", "role", "site")
PEOPLE_REQUIRED: frozenset[str] = frozenset({"name"})

_EQUIPMENT_ALIASES: dict[str, tuple[str, ...]] = {
    "brand": ("brand", "marque", "fabricant", "manufacturer", "constructeur", "make"),
    "model": ("model", "modele", "produit", "product", "designation", "reference", "materiel"),
    "serial": (
        "serial",
        "serialnumber",
        "numerodeserie",
        "ndeserie",
        "nserie",
        "sn",
        "servicetag",
        "serie",
    ),
    "category": ("category", "categorie", "type", "famille", "kind"),
    "purchase_date": (
        "purchasedate",
        "datedachat",
        "dateachat",
        "achat",
        "bought",
        "invoicedate",
        "datedefacture",
        "datefacture",
    ),
    "purchase_price": (
        "purchaseprice",
        "prixdachat",
        "prixachat",
        "prix",
        "price",
        "montant",
        "amount",
        "cout",
        "cost",
        "prixht",
        "prixttc",
    ),
    "currency": ("currency", "devise", "monnaie"),
    "supplier": ("supplier", "fournisseur", "revendeur", "vendor", "reseller", "vendeur"),
    "supplier_email": (
        "supplieremail",
        "emailfournisseur",
        "fournisseuremail",
        "mailfournisseur",
        "courrielfournisseur",
        "vendoremail",
    ),
    "assigned_to": (
        "assignedto",
        "utilisateur",
        "attribuea",
        "affectea",
        "user",
        "owner",
        "personne",
        "employe",
        "collaborateur",
        "emailutilisateur",
    ),
    "site": ("site", "lieu", "location", "bureau", "office", "agence", "etablissement"),
    "invoice_number": (
        "invoicenumber",
        "numerodefacture",
        "nfacture",
        "facture",
        "invoice",
        "refcommande",
    ),
    "delivery_date": ("deliverydate", "datedelivraison", "datelivraison", "livraison"),
    "ship_date": ("shipdate", "datedexpedition", "dateexpedition", "expedition"),
    "in_loan_stock": ("inloanstock", "stockpret", "pret", "loan", "stock"),
}

_PEOPLE_ALIASES: dict[str, tuple[str, ...]] = {
    "name": (
        "name",
        "nom",
        "nomcomplet",
        "fullname",
        "prenomnom",
        "utilisateur",
        "personne",
        "collaborateur",
        "employe",
    ),
    "email": ("email", "mail", "courriel", "adressemail", "adresseelectronique", "emailpro"),
    "role": (
        "role",
        "service",
        "departement",
        "department",
        "equipe",
        "team",
        "fonction",
        "poste",
        "jobtitle",
        "title",
    ),
    "site": ("site", "lieu", "location", "bureau", "office", "agence"),
}

_CATEGORY_MAP: dict[str, str] = {
    "laptop": "laptop",
    "portable": "laptop",
    "pcportable": "laptop",
    "ordinateurportable": "laptop",
    "notebook": "laptop",
    "macbook": "laptop",
    "desktop": "desktop",
    "fixe": "desktop",
    "pcfixe": "desktop",
    "monitor": "monitor",
    "ecran": "monitor",
    "display": "monitor",
    "headset": "headset",
    "casque": "headset",
    "audio": "headset",
    "phone": "smartphone",
    "smartphone": "smartphone",
    "telephone": "smartphone",
    "mobile": "smartphone",
    "tablet": "tablet",
    "tablette": "tablet",
    "printer": "printer",
    "imprimante": "printer",
    "keyboard": "keyboard",
    "clavier": "keyboard",
    "mouse": "mouse",
    "souris": "mouse",
    "dock": "other",
    "server": "other",
    "serveur": "other",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

EQUIPMENT_CSV_TEMPLATE = (
    "marque;modele;numero_de_serie;categorie;date_achat;prix_achat;devise;fournisseur;"
    "email_fournisseur;utilisateur;site;numero_facture\n"
    "Dell;Latitude 5440;DL5440-001;laptop;2026-03-15;1290.00;EUR;LDLC Pro;"
    "contact@ldlc-pro.example;"
    "alice.martin@entreprise.fr;Paris;FAC-2026-001\n"
    "Jabra;Evolve2 65;JB65-002;headset;2026-04-10;219.00;EUR;Inmac Wstore;"
    "contact@inmac-wstore.example;"
    "bob.durand@entreprise.fr;Lyon;FAC-2026-002\n"
)

PEOPLE_CSV_TEMPLATE = (
    "nom;email;service;site\n"
    "Alice Martin;alice.martin@entreprise.fr;Informatique;Paris\n"
    "Bob Durand;bob.durand@entreprise.fr;Commercial;Lyon\n"
)


def render_csv_template(kind: ImportKind, *, email_domain: str = "entreprise.fr") -> str:
    template = EQUIPMENT_CSV_TEMPLATE if kind == "equipment" else PEOPLE_CSV_TEMPLATE
    domain = email_domain.strip().casefold() or "entreprise.fr"
    return template.replace("entreprise.fr", domain)


@lru_cache(maxsize=1)
def _default_catalogue() -> tuple[Manufacturer, ...]:
    return tuple(load_catalogue())


def canonicalize_manufacturer_brand(
    brand: str,
    catalogue: Sequence[Manufacturer] | None = None,
) -> tuple[str, str | None]:
    """Resolve a brand or manufacturer alias from the catalogue to its canonical brand."""
    cleaned = brand.strip()
    if not cleaned:
        return "", None
    target = label(cleaned)
    entries = _default_catalogue() if catalogue is None else catalogue
    for entry in entries:
        if target == label(entry.brand) or any(target == label(alias) for alias in entry.aliases):
            return entry.brand, entry.id
    token_matches = [
        entry
        for entry in entries
        if len(label(entry.brand)) >= 3 and contains(cleaned, entry.brand)
    ]
    if len(token_matches) == 1:
        return token_matches[0].brand, token_matches[0].id
    return cleaned, None


class TabularImportError(ValueError):
    def __init__(self, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.status_code = status_code


@dataclass(frozen=True)
class ParsedTable:
    headers: list[str]
    rows: list[list[str]]
    total_rows: int


@dataclass(frozen=True)
class PreviewRow:
    row_number: int
    status: Literal["valid", "duplicate", "error"]
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ImportPreview:
    kind: ImportKind
    total_rows: int
    valid_count: int
    duplicate_count: int
    error_count: int
    rows: list[PreviewRow]


@dataclass(frozen=True)
class ImportReport:
    kind: ImportKind
    total_rows: int
    created: int
    duplicates: int
    errors: int
    created_ids: list[str]
    rows: list[PreviewRow]
    warranty_summary: dict[str, int] = field(default_factory=dict)


def _header_key(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.strip().casefold())
    return "".join(ch for ch in decomposed if ch.isalnum())


def _cell_str(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def parse_tabular_file(filename: str, content: bytes) -> ParsedTable:
    if not content:
        raise TabularImportError("Le fichier est vide.", 400)
    if len(content) > MAX_TABULAR_BYTES:
        raise TabularImportError("Le fichier dépasse la limite de 10 Mo.", 413)
    suffix = Path(filename).suffix.lower()
    if suffix == ".csv":
        return _parse_csv(content)
    if suffix == ".xlsx":
        return _parse_xlsx(content)
    raise TabularImportError("Seuls les fichiers .csv et .xlsx sont acceptés.", 415)


def _parse_csv(content: bytes) -> ParsedTable:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1")
    sample = text[:4096]
    delimiter = ";"
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        first_line = sample.splitlines()[0] if sample.splitlines() else ""
        delimiter = ";" if first_line.count(";") >= first_line.count(",") else ","

    reader = csv.reader(StringIO(text), delimiter=delimiter)
    try:
        raw_rows = [[cell.strip() for cell in row] for row in reader]
    except csv.Error as exc:
        raise TabularImportError("Fichier CSV invalide.", 400) from exc
    return _build_parsed_table(raw_rows)


def _parse_xlsx(content: bytes) -> ParsedTable:
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_XLSX_ENTRIES:
                raise TabularImportError("Le fichier Excel contient trop d’éléments.", 413)
            if sum(entry.file_size for entry in entries) > MAX_XLSX_UNCOMPRESSED_BYTES:
                raise TabularImportError("Le fichier Excel décompressé dépasse 50 Mo.", 413)
            if any(
                entry.file_size > 0
                and (
                    entry.compress_size == 0
                    or entry.file_size > MAX_XLSX_COMPRESSION_RATIO * entry.compress_size
                )
                for entry in entries
            ):
                raise TabularImportError(
                    "Le taux de compression du fichier Excel est excessif.", 413
                )
        with closing(
            openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=True)
        ) as workbook:
            sheet = workbook.active
            if sheet is None:
                raise TabularImportError("Aucune feuille trouvée dans le fichier Excel.", 400)
            raw_rows: list[list[str]] = []
            for idx, row in enumerate(sheet.iter_rows(values_only=True)):
                if idx > MAX_TABULAR_ROWS + 1:
                    raise TabularImportError(
                        f"Le fichier dépasse la limite de {MAX_TABULAR_ROWS} lignes.", 413
                    )
                raw_rows.append([_cell_str(cell) for cell in row])
    except TabularImportError:
        raise
    except Exception as exc:
        raise TabularImportError("Fichier Excel (.xlsx) invalide ou corrompu.", 400) from exc
    return _build_parsed_table(raw_rows)


def _build_parsed_table(raw_rows: list[list[str]]) -> ParsedTable:
    non_empty = [row for row in raw_rows if any(cell.strip() for cell in row)]
    if not non_empty:
        raise TabularImportError("Le fichier ne contient aucune ligne exploitable.", 400)
    raw_headers = non_empty[0]
    headers: list[str] = []
    seen: set[str] = set()
    next_number: dict[str, int] = {}
    for idx, header in enumerate(raw_headers):
        label = header.strip() or f"Colonne {idx + 1}"
        unique_label = label
        number = next_number.get(label, 2)
        while unique_label in seen:
            unique_label = f"{label} ({number})"
            number += 1
        next_number[label] = number
        seen.add(unique_label)
        headers.append(unique_label)
    data_rows = non_empty[1:]
    if len(data_rows) > MAX_TABULAR_ROWS:
        raise TabularImportError(f"Le fichier dépasse la limite de {MAX_TABULAR_ROWS} lignes.", 413)
    width = len(headers)
    padded = [
        (row[:width] + [""] * max(0, width - len(row)))
        for row in data_rows
        if any(cell.strip() for cell in row)
    ]
    return ParsedTable(headers=headers, rows=padded, total_rows=len(padded))


def suggest_mapping(kind: ImportKind, headers: list[str]) -> dict[str, str]:
    aliases = _EQUIPMENT_ALIASES if kind == "equipment" else _PEOPLE_ALIASES
    normalized_headers = [(header, _header_key(header)) for header in headers]
    mapping: dict[str, str] = {}
    used_headers: set[str] = set()
    for target, candidates in aliases.items():
        matched: str | None = None
        for header, key in normalized_headers:
            if header in used_headers:
                continue
            if key in candidates:
                matched = header
                break
        if matched is None:
            for header, key in normalized_headers:
                if header in used_headers or len(key) < 3:
                    continue
                if any(cand in key or key in cand for cand in candidates if len(cand) >= 4):
                    matched = header
                    break
        if matched is not None:
            mapping[target] = matched
            used_headers.add(matched)
    return mapping


def _parse_date_cell(raw: str) -> date | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    normalized_sep = cleaned.replace(".", "/").replace("-", "/")
    for fmt in ("%Y/%m/%d", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(normalized_sep, fmt).date()
        except ValueError:
            continue
    return None


def _parse_price_cell(raw: str) -> Decimal | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    cleaned = re.sub(r"[€$£\s\u00a0]", "", cleaned)
    cleaned = re.sub(r"(?:EUR|USD|GBP)$", "", cleaned, flags=re.I)
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        value = Decimal(cleaned)
        if not value.is_finite() or value < 0:
            return None
        return value.quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _parse_bool_cell(raw: str) -> bool:
    return _header_key(raw) in {"1", "true", "oui", "yes", "vrai", "x"}


def _normalize_category(raw: str) -> str:
    if not raw.strip():
        return "other"
    return _CATEGORY_MAP.get(_header_key(raw), raw.strip().casefold()[:32])


def _row_lookup(headers: list[str], row: list[str], mapping: dict[str, str]) -> dict[str, str]:
    by_header = dict(zip(headers, row, strict=False))
    return {
        target: by_header.get(source, "").strip()
        for target, source in mapping.items()
        if source and source in by_header
    }


def preview_equipment_import(
    session: Session, table: ParsedTable, mapping: dict[str, str]
) -> ImportPreview:
    existing_serials = {
        normalize(str(row.serial))
        for row in session.execute(select(tables.equipment.c.serial))
        if row.serial
    }
    people_by_email: dict[str, tuple[str, str]] = {}
    people_by_name: dict[str, tuple[str, str]] = {}
    for person_row in session.execute(
        select(tables.people.c.id, tables.people.c.name, tables.people.c.email)
    ):
        if person_row.email:
            people_by_email[person_row.email.strip().casefold()] = (
                str(person_row.id),
                str(person_row.name),
            )
        if person_row.name:
            people_by_name[normalize(str(person_row.name))] = (
                str(person_row.id),
                str(person_row.name),
            )

    seen_serials: set[str] = set()
    preview_rows: list[PreviewRow] = []
    valid_count = duplicate_count = error_count = 0

    for idx, raw_row in enumerate(table.rows, start=1):
        values = _row_lookup(table.headers, raw_row, mapping)
        errors: list[str] = []
        warnings: list[str] = []

        brand = values.get("brand", "")
        model = values.get("model", "")
        serial = values.get("serial", "")
        manufacturer_id: str | None = None
        if not brand:
            errors.append("Marque manquante")
        else:
            brand, manufacturer_id = canonicalize_manufacturer_brand(brand)
        if not model:
            errors.append("Modèle manquant")
        if not serial:
            errors.append("Numéro de série manquant")

        purchase_date: date | None = None
        if values.get("purchase_date"):
            purchase_date = _parse_date_cell(values["purchase_date"])
            if purchase_date is None:
                errors.append(f"Date d'achat invalide : {values['purchase_date']}")

        delivery_date: date | None = None
        if values.get("delivery_date"):
            delivery_date = _parse_date_cell(values["delivery_date"])
            if delivery_date is None:
                errors.append(f"Date de livraison invalide : {values['delivery_date']}")

        ship_date: date | None = None
        if values.get("ship_date"):
            ship_date = _parse_date_cell(values["ship_date"])
            if ship_date is None:
                errors.append(f"Date d'expédition invalide : {values['ship_date']}")

        purchase_price: Decimal | None = None
        if values.get("purchase_price"):
            purchase_price = _parse_price_cell(values["purchase_price"])
            if purchase_price is None:
                errors.append(f"Prix invalide : {values['purchase_price']}")

        currency = (values.get("currency") or "EUR").strip().upper()
        if len(currency) != 3 or not currency.isalpha():
            errors.append(f"Devise invalide : {currency}")

        supplier_email = values.get("supplier_email", "")
        if supplier_email and not _EMAIL_RE.match(supplier_email):
            errors.append(f"E-mail fournisseur invalide : {supplier_email}")

        assigned_to_id: str | None = None
        assigned_label = values.get("assigned_to", "")
        if assigned_label:
            matched_person = people_by_email.get(assigned_label.casefold()) or people_by_name.get(
                normalize(assigned_label)
            )
            if matched_person is not None:
                assigned_to_id = matched_person[0]
            else:
                warnings.append(f"Utilisateur introuvable ({assigned_label}) : non attribué")

        norm_serial = normalize(serial) if serial else ""
        parsed_data: dict[str, Any] = {
            "brand": brand,
            "manufacturer_id": manufacturer_id,
            "model": model,
            "serial": serial,
            "category": _normalize_category(values.get("category", "")),
            "purchase_date": purchase_date.isoformat() if purchase_date else None,
            "delivery_date": delivery_date.isoformat() if delivery_date else None,
            "ship_date": ship_date.isoformat() if ship_date else None,
            "purchase_price": str(purchase_price) if purchase_price is not None else None,
            "currency": currency,
            "supplier": values.get("supplier") or None,
            "supplier_email": supplier_email or None,
            "assigned_to": assigned_to_id,
            "assigned_to_label": assigned_label or None,
            "site": values.get("site") or None,
            "invoice_number": values.get("invoice_number") or None,
            "in_loan_stock": _parse_bool_cell(values.get("in_loan_stock", "")),
        }

        if errors:
            status: Literal["valid", "duplicate", "error"] = "error"
            error_count += 1
        elif norm_serial in existing_serials:
            status = "duplicate"
            warnings.append("Numéro de série déjà présent dans le parc")
            duplicate_count += 1
        elif norm_serial in seen_serials:
            status = "duplicate"
            warnings.append("Numéro de série en double dans le fichier")
            duplicate_count += 1
        else:
            status = "valid"
            seen_serials.add(norm_serial)
            valid_count += 1

        preview_rows.append(
            PreviewRow(
                row_number=idx,
                status=status,
                errors=errors,
                warnings=warnings,
                data=parsed_data,
            )
        )

    return ImportPreview(
        kind="equipment",
        total_rows=table.total_rows,
        valid_count=valid_count,
        duplicate_count=duplicate_count,
        error_count=error_count,
        rows=preview_rows,
    )


def preview_people_import(
    session: Session, table: ParsedTable, mapping: dict[str, str]
) -> ImportPreview:
    existing_emails = {
        str(row.email).strip().casefold()
        for row in session.execute(select(tables.people.c.email))
        if row.email
    }
    existing_names = {
        normalize(str(row.name))
        for row in session.execute(select(tables.people.c.name))
        if row.name
    }

    seen_emails: set[str] = set()
    seen_names: set[str] = set()
    preview_rows: list[PreviewRow] = []
    valid_count = duplicate_count = error_count = 0

    for idx, raw_row in enumerate(table.rows, start=1):
        values = _row_lookup(table.headers, raw_row, mapping)
        errors: list[str] = []
        warnings: list[str] = []

        name = values.get("name", "")
        email = values.get("email", "")
        role = values.get("role", "")
        site = values.get("site", "")

        if not name:
            errors.append("Nom manquant")
        if email and not _EMAIL_RE.match(email):
            errors.append(f"E-mail invalide : {email}")

        combined_role = f"{role} — {site}" if role and site else (role or site or None)
        parsed_data: dict[str, Any] = {
            "name": name,
            "email": email or None,
            "role": combined_role,
            "site": site or None,
        }

        norm_email = email.casefold() if email else ""
        norm_name = normalize(name) if name else ""

        if errors:
            status: Literal["valid", "duplicate", "error"] = "error"
            error_count += 1
        elif norm_email and (norm_email in existing_emails or norm_email in seen_emails):
            status = "duplicate"
            warnings.append("Adresse e-mail déjà présente")
            duplicate_count += 1
        elif not norm_email and (norm_name in existing_names or norm_name in seen_names):
            status = "duplicate"
            warnings.append("Personne déjà présente")
            duplicate_count += 1
        else:
            status = "valid"
            if norm_email:
                seen_emails.add(norm_email)
            if norm_name:
                seen_names.add(norm_name)
            valid_count += 1

        preview_rows.append(
            PreviewRow(
                row_number=idx,
                status=status,
                errors=errors,
                warnings=warnings,
                data=parsed_data,
            )
        )

    return ImportPreview(
        kind="people",
        total_rows=table.total_rows,
        valid_count=valid_count,
        duplicate_count=duplicate_count,
        error_count=error_count,
        rows=preview_rows,
    )


def _get_or_create_supplier(
    session: Session, supplier_name: str, supplier_email: str | None = None
) -> str:
    target = normalize(supplier_name)
    for row in session.execute(
        select(tables.suppliers.c.id, tables.suppliers.c.name, tables.suppliers.c.email)
    ):
        if normalize(str(row.name)) == target:
            if supplier_email and not str(row.email).strip():
                session.execute(
                    update(tables.suppliers)
                    .where(tables.suppliers.c.id == row.id)
                    .values(email=supplier_email)
                )
            return str(row.id)
    supplier_id = f"imp-{uuid4().hex[:12]}"
    session.execute(
        insert(tables.suppliers).values(
            id=supplier_id,
            name=supplier_name.strip(),
            address="",
            postal_code="00000",
            city="",
            country="France",
            siret="00000000000000",
            email=supplier_email or "",
        )
    )
    return supplier_id


def commit_equipment_import(
    session: Session,
    filename: str,
    table: ParsedTable,
    mapping: dict[str, str],
    *,
    rules_engine: RulesEngine | None = None,
    rules: list[Rule] | None = None,
) -> ImportReport:
    preview = preview_equipment_import(session, table, mapping)
    created_ids: list[str] = []

    for row in preview.rows:
        if row.status != "valid":
            continue
        data = row.data
        eq = Equipment(
            brand=data["brand"],
            model=data["model"],
            serial=data["serial"],
            category=data["category"],
            assigned_to=UUID(data["assigned_to"]) if data["assigned_to"] else None,
            purchase_price=Decimal(data["purchase_price"]) if data["purchase_price"] else None,
            currency=data["currency"],
            in_loan_stock=bool(data["in_loan_stock"]),
            purchase_date=date.fromisoformat(data["purchase_date"])
            if data["purchase_date"]
            else None,
            invoice_number=data["invoice_number"],
            delivery_date=date.fromisoformat(data["delivery_date"])
            if data["delivery_date"]
            else None,
            ship_date=date.fromisoformat(data["ship_date"]) if data["ship_date"] else None,
        )
        session.execute(
            insert(tables.equipment).values(
                id=str(eq.id),
                brand=eq.brand,
                model=eq.model,
                serial=eq.serial,
                category=eq.category,
                assigned_to=str(eq.assigned_to) if eq.assigned_to else None,
                purchase_price=eq.purchase_price,
                currency=eq.currency,
                in_loan_stock=eq.in_loan_stock,
                purchase_date=eq.purchase_date,
                invoice_number=eq.invoice_number,
                delivery_date=eq.delivery_date,
                ship_date=eq.ship_date,
            )
        )
        if data["supplier"]:
            supplier_id = _get_or_create_supplier(
                session,
                str(data["supplier"]),
                str(data["supplier_email"]) if data["supplier_email"] else None,
            )
            session.execute(
                insert(tables.equipment_suppliers).values(
                    equipment_id=str(eq.id), supplier_id=supplier_id
                )
            )
        excerpt_base = f"Import inventaire ({filename}, ligne {row.row_number})"
        for field_name, value in (
            (FactField.PURCHASE_DATE.value, data["purchase_date"]),
            (FactField.DELIVERY_DATE.value, data["delivery_date"]),
            (FactField.SHIP_DATE.value, data["ship_date"]),
            (FactField.RESELLER_NAME.value, data["supplier"]),
            ("site", data["site"]),
        ):
            if not value:
                continue
            fact = Fact(
                equipment_id=eq.id,
                field=field_name,
                value=value,
                source=FactSource.INVENTORY,
                confidence=0.9,
                provenance=Provenance(excerpt=f"{excerpt_base} : {value}"),
            )
            session.execute(insert(tables.facts).values(**fact.model_dump(mode="json")))
        created_ids.append(str(eq.id))

    warranty_summary: dict[str, int] = {}
    if created_ids and rules_engine is not None and rules is not None:
        all_equipment, facts_by_eq, rights = stored_inventory(session)
        created_set = set(created_ids)
        for item in all_equipment:
            if str(item.id) not in created_set:
                continue
            verdict, _dates = inventory_verdict(
                rules_engine, item, facts_by_eq.get(item.id, []), rules, rights
            )
            key = verdict.value.value
            warranty_summary[key] = warranty_summary.get(key, 0) + 1

    return ImportReport(
        kind="equipment",
        total_rows=preview.total_rows,
        created=len(created_ids),
        duplicates=preview.duplicate_count,
        errors=preview.error_count,
        created_ids=created_ids,
        rows=preview.rows,
        warranty_summary=warranty_summary,
    )


def commit_people_import(
    session: Session,
    table: ParsedTable,
    mapping: dict[str, str],
) -> ImportReport:
    preview = preview_people_import(session, table, mapping)
    created_ids: list[str] = []

    for row in preview.rows:
        if row.status != "valid":
            continue
        data = row.data
        person = Person(
            name=data["name"],
            email=data["email"],
            role=data["role"],
        )
        session.execute(
            insert(tables.people).values(
                id=str(person.id),
                name=person.name,
                email=person.email,
                role=person.role,
                access_role=None,
            )
        )
        created_ids.append(str(person.id))

    return ImportReport(
        kind="people",
        total_rows=preview.total_rows,
        created=len(created_ids),
        duplicates=preview.duplicate_count,
        errors=preview.error_count,
        created_ids=created_ids,
        rows=preview.rows,
    )
