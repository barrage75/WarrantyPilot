"""Tests for CSV/XLSX fleet and people import engine."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path
from uuid import uuid4

import openpyxl
import pytest

from app.ingestion import tabular as tabular_module
from app.core.db import create_schema, make_engine, make_session_factory
from app.core.tables import equipment, people, suppliers
from app.ingestion.tabular import (
    EQUIPMENT_CSV_TEMPLATE,
    PEOPLE_CSV_TEMPLATE,
    TabularImportError,
    commit_equipment_import,
    commit_people_import,
    parse_tabular_file,
    preview_equipment_import,
    preview_people_import,
    suggest_mapping,
)
from app.rules.engine import DeterministicRulesEngine
from app.rules.loader import load_rules


def _make_xlsx(headers: list[str], rows: list[list[object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_csv_semicolon_and_suggest_mapping_fr() -> None:
    content = (
        "Marque;Modèle;N° de série;Date d'achat;Prix HT;Fournisseur;Utilisateur;Site\n"
        "Dell;Latitude 5540;SN-FR-001;15/01/2025;1299,50;LDLC Pro;Alice Martin;Paris\n"
    ).encode("utf-8-sig")
    table = parse_tabular_file("parc.csv", content)
    assert table.headers == [
        "Marque",
        "Modèle",
        "N° de série",
        "Date d'achat",
        "Prix HT",
        "Fournisseur",
        "Utilisateur",
        "Site",
    ]
    assert len(table.rows) == 1
    mapping = suggest_mapping("equipment", table.headers)
    assert mapping["brand"] == "Marque"
    assert mapping["model"] == "Modèle"
    assert mapping["serial"] == "N° de série"
    assert mapping["purchase_date"] == "Date d'achat"
    assert mapping["purchase_price"] == "Prix HT"
    assert mapping["supplier"] == "Fournisseur"
    assert mapping["assigned_to"] == "Utilisateur"
    assert mapping["site"] == "Site"


def test_supplier_email_alias_and_template_column() -> None:
    table = parse_tabular_file(
        "parc.csv",
        (
            "Marque;Modèle;N° de série;Fournisseur;E-mail fournisseur\n"
            "Dell;Latitude;SN-EMAIL-1;LDLC Pro;support@example.fr\n"
        ).encode(),
    )
    mapping = suggest_mapping("equipment", table.headers)
    assert mapping["supplier_email"] == "E-mail fournisseur"
    assert "email_fournisseur" in EQUIPMENT_CSV_TEMPLATE.splitlines()[0]


@pytest.mark.parametrize(
    ("supplier_email", "expected_status"),
    [("support@example.fr", "valid"), ("not-an-email", "error")],
)
def test_equipment_supplier_email_validation(
    tmp_path: Path, supplier_email: str, expected_status: str
) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'supplier-email.db'}")
    create_schema(engine)
    table = parse_tabular_file(
        "fleet.csv",
        (
            "brand,model,serial,supplier,supplier_email\n"
            f"Dell,Latitude,SN-{expected_status},Acme,{supplier_email}\n"
        ).encode(),
    )
    mapping = {
        "brand": "brand",
        "model": "model",
        "serial": "serial",
        "supplier": "supplier",
        "supplier_email": "supplier_email",
    }
    with make_session_factory(engine)() as session:
        preview = preview_equipment_import(session, table, mapping)

    row = preview.rows[0]
    assert row.status == expected_status
    if expected_status == "valid":
        assert row.data["supplier_email"] == supplier_email
    else:
        assert any(supplier_email in error for error in row.errors)


def test_import_creates_and_fills_supplier_email_without_overwriting(
    tmp_path: Path,
) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'supplier-email-commit.db'}")
    create_schema(engine)
    with engine.begin() as conn:
        for supplier_id, name, email in (
            ("blank-supplier", "Blank Supplier", ""),
            ("saved-supplier", "Saved Supplier", "keep@example.fr"),
        ):
            conn.execute(
                suppliers.insert().values(
                    id=supplier_id,
                    name=name,
                    address="",
                    postal_code="00000",
                    city="",
                    country="France",
                    siret="00000000000000",
                    email=email,
                )
            )
    table = parse_tabular_file(
        "fleet.csv",
        (
            "brand,model,serial,supplier,supplier_email\n"
            "Dell,Latitude,SN-EMAIL-NEW,New Supplier,new@example.fr\n"
            "Dell,Latitude,SN-EMAIL-FILL,Blank Supplier,fill@example.fr\n"
            "Dell,Latitude,SN-EMAIL-KEEP,Saved Supplier,overwrite@example.fr\n"
        ).encode(),
    )
    mapping = suggest_mapping("equipment", table.headers)
    with make_session_factory(engine)() as session:
        report = commit_equipment_import(session, "fleet.csv", table, mapping)
        session.commit()

    assert report.created == 3
    with engine.connect() as conn:
        emails = {row.name: row.email for row in conn.execute(suppliers.select())}
    assert emails["New Supplier"] == "new@example.fr"
    assert emails["Blank Supplier"] == "fill@example.fr"
    assert emails["Saved Supplier"] == "keep@example.fr"


def test_parse_xlsx_equipment() -> None:
    raw = _make_xlsx(
        ["Brand", "Model", "Serial", "Purchase Date", "Price", "Currency"],
        [
            ["Lenovo", "ThinkPad X1", "SN-XLSX-1", date(2025, 3, 10), 1850.0, "EUR"],
        ],
    )
    table = parse_tabular_file("fleet.xlsx", raw)
    assert len(table.rows) == 1
    mapping = suggest_mapping("equipment", table.headers)
    assert mapping["brand"] == "Brand"
    assert mapping["serial"] == "Serial"
    assert table.rows[0][3] == "2025-03-10"


@pytest.mark.parametrize("guard", ["uncompressed_size", "compression_ratio", "entry_count"])
def test_xlsx_rejects_unsafe_zip_archives(
    monkeypatch: pytest.MonkeyPatch, guard: str
) -> None:
    content = _make_xlsx(["Name"], [["Élodie"]])
    if guard == "uncompressed_size":
        monkeypatch.setattr(
            tabular_module, "MAX_XLSX_UNCOMPRESSED_BYTES", 1, raising=False
        )
    elif guard == "compression_ratio":
        archive = io.BytesIO(content)
        with zipfile.ZipFile(archive, "a", compression=zipfile.ZIP_DEFLATED) as workbook:
            workbook.writestr("xl/large.txt", b"a" * 1_000_000)
        content = archive.getvalue()
    else:
        monkeypatch.setattr(tabular_module, "MAX_XLSX_ENTRIES", 1, raising=False)

    with pytest.raises(TabularImportError) as error:
        parse_tabular_file("unsafe.xlsx", content)
    assert error.value.status_code == 413


def test_parse_rejects_unsupported_extension() -> None:
    with pytest.raises(TabularImportError):
        parse_tabular_file("fleet.txt", b"a,b\n1,2\n")


def test_csv_headers_are_unique_even_with_literal_numbered_labels() -> None:
    table = parse_tabular_file(
        "people.csv", "Nom;Nom;Nom (2)\nÉlodie;Léa;André\n".encode("utf-8-sig")
    )
    assert table.rows == [["Élodie", "Léa", "André"]]
    assert len(set(table.headers)) == len(table.headers)


def test_csv_oversized_field_is_reported_as_a_parse_error() -> None:
    content = b"Nom;Service\n" + b"x" * (256 * 1024) + b";IT\n"
    with pytest.raises(TabularImportError) as error:
        parse_tabular_file("people.csv", content)
    assert error.value.status_code == 400


def test_xlsx_corrupt_worksheet_rows_are_reported_as_a_parse_error() -> None:
    original = _make_xlsx(["Nom"], [["Élodie"]])
    corrupt = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as source, zipfile.ZipFile(corrupt, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                data = data.removesuffix(b"</worksheet>")
            target.writestr(name, data)

    with pytest.raises(TabularImportError) as error:
        parse_tabular_file("people.xlsx", corrupt.getvalue())
    assert error.value.status_code == 400


@pytest.mark.parametrize("price", ["NaN", "Infinity", "1E+100"])
def test_invalid_equipment_price_is_reported_on_its_row(tmp_path: Path, price: str) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'fleet.db'}")
    create_schema(engine)
    table = parse_tabular_file(
        "fleet.csv", f"brand,model,serial,purchase_price\nDell,Latitude,ABC,{price}\n".encode()
    )
    with make_session_factory(engine)() as session:
        preview = preview_equipment_import(
            session, table, suggest_mapping("equipment", table.headers)
        )
    assert preview.rows[0].status == "error"
    assert preview.rows[0].errors == [f"Prix invalide : {price}"]


def test_preview_and_commit_equipment_with_dedup_and_warranty(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'import.db'}")
    create_schema(engine)
    existing_supplier = str(uuid4())
    with engine.begin() as conn:
        conn.execute(
            suppliers.insert().values(
                id=existing_supplier,
                name="Dell Direct",
                address="1 rue de Paris",
                postal_code="75001",
                city="Paris",
                country="FR",
                siret="12345678901234",
                email="sav@dell.fr",
            )
        )
        conn.execute(
            equipment.insert().values(
                id=str(uuid4()),
                brand="Dell",
                model="Latitude 5440",
                serial="SN-EXISTING",
                category="laptop",
                purchase_date=date(2024, 6, 1),
                currency="EUR",
                in_loan_stock=False,
            )
        )

    csv_data = (
        b"brand,model,serial,category,purchase_date,purchase_price,currency,supplier,"
        b"assigned_user,site\n"
        b"Dell,Latitude 5540,SN-NEW-001,laptop,2026-01-15,1299.00,EUR,Dell Direct,"
        b"Jean Dupont,Lyon\n"
        b"Dell,Latitude 5540,SN-NEW-001,laptop,2026-01-15,1299.00,EUR,Dell Direct,"
        b"Jean Dupont,Lyon\n"
        b"Dell,Latitude 5440,SN-EXISTING,laptop,2024-06-01,1100.00,EUR,Dell Direct,"
        b"Marie,Paris\n"
        b",MissingBrand,SN-BAD-001,laptop,bad-date,not-a-price,EURO,Acme,,\n"
    )

    table = parse_tabular_file("fleet.csv", csv_data)
    mapping = suggest_mapping("equipment", table.headers)

    with engine.connect() as conn:
        preview = preview_equipment_import(conn, table, mapping)

    assert preview.total_rows == 4
    assert preview.valid_count == 1
    assert preview.duplicate_count == 2
    assert preview.error_count == 1
    assert preview.rows[0].status == "valid"
    assert preview.rows[1].status == "duplicate"
    assert preview.rows[2].status == "duplicate"
    assert preview.rows[3].status == "error"
    assert len(preview.rows[3].errors) >= 3

    rules_dir = Path(__file__).resolve().parents[1] / "app" / "rules" / "packs"
    rules = load_rules(rules_dir)
    rules_engine = DeterministicRulesEngine(today=date(2026, 6, 1))

    session_factory = make_session_factory(engine)
    with session_factory() as session:
        report = commit_equipment_import(
            session,
            "fleet.csv",
            table,
            mapping,
            rules_engine=rules_engine,
            rules=rules,
        )
        session.commit()

    assert report.created == 1
    assert report.duplicates == 2
    assert report.errors == 1
    assert len(report.created_ids) == 1
    assert sum(report.warranty_summary.values()) == 1


def test_preview_and_commit_people_with_dedup(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'people.db'}")
    create_schema(engine)
    with engine.begin() as conn:
        conn.execute(
            people.insert().values(
                id=str(uuid4()),
                name="Alice Existing",
                email="alice@company.fr",
                role="IT",
            )
        )

    csv_data = (
        b"Nom;Email;Service;Site\n"
        b"Bob Martin;bob@company.fr;Finance;Lyon\n"
        b"Alice Duplicate;alice@company.fr;IT;Paris\n"
        b"Bob Duplicate;bob@company.fr;Finance;Lyon\n"
        b"Bad Email;not-an-email;RH;Lille\n"
    )

    table = parse_tabular_file("people.csv", csv_data)
    mapping = suggest_mapping("people", table.headers)

    with engine.connect() as conn:
        preview = preview_people_import(conn, table, mapping)

    assert preview.valid_count == 1
    assert preview.duplicate_count == 2
    assert preview.error_count == 1

    with engine.begin() as conn:
        report = commit_people_import(conn, table, mapping)

    assert report.created == 1
    assert report.duplicates == 2
    assert report.errors == 1


def test_csv_templates_are_parseable() -> None:
    eq = parse_tabular_file("modele_parc.csv", EQUIPMENT_CSV_TEMPLATE.encode("utf-8"))
    ppl = parse_tabular_file("modele_personnes.csv", PEOPLE_CSV_TEMPLATE.encode("utf-8"))
    assert len(eq.rows) >= 1
    assert len(ppl.rows) >= 1


def test_manufacturer_aliases_canonicalized_on_import(tmp_path: Path) -> None:
    from app.ingestion.tabular import canonicalize_manufacturer_brand

    brand_hp, mfg_hp = canonicalize_manufacturer_brand("Hewlett-Packard")
    assert brand_hp == "HP"
    assert mfg_hp == "hp"

    brand_poly, mfg_poly = canonicalize_manufacturer_brand("Plantronics")
    assert brand_poly == "Poly"
    assert mfg_poly == "poly"

    brand_dell, mfg_dell = canonicalize_manufacturer_brand("Dell Technologies")
    assert brand_dell == "Dell"
    assert mfg_dell == "dell"

    engine = make_engine(f"sqlite:///{tmp_path / 'mfg.db'}")
    create_schema(engine)
    csv_data = (
        b"marque;modele;numero_de_serie;date_achat\n"
        b"Hewlett-Packard;EliteBook 840 G10;HP-ALIAS-1;2026-01-15\n"
        b"Plantronics;Voyager Focus 2;POLY-ALIAS-1;2026-01-15\n"
    )
    table = parse_tabular_file("mfg.csv", csv_data)
    mapping = suggest_mapping("equipment", table.headers)
    session_factory = make_session_factory(engine)
    with session_factory() as session:
        preview = preview_equipment_import(session, table, mapping)
    assert preview.valid_count == 2
    assert preview.rows[0].data["brand"] == "HP"
    assert preview.rows[0].data["manufacturer_id"] == "hp"
    assert preview.rows[1].data["brand"] == "Poly"
    assert preview.rows[1].data["manufacturer_id"] == "poly"
