from __future__ import annotations

import calendar
from hashlib import sha256
from html import escape as html_escape
from html.parser import HTMLParser
from io import BytesIO
import json
import logging
import os
import re
import secrets
import shutil
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.middleware.httpsredirect import HTTPSRedirectMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import backups, booking_api, database
from .excel_export import create_database_export_workbook
from .security import (
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    create_session_token,
    generate_password,
    hash_password,
    read_session_token,
    verify_password,
)

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
TABLE_ASSET_VERSIONS = {
    name: sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:12]
    for name in ("table-controls.js", "compact-tables.js", "compact-tables.css")
}
logger = logging.getLogger(__name__)


def bool_env(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def list_env(name: str, default: str = "") -> list[str]:
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


ENABLE_SECURITY_HEADERS = bool_env("ENABLE_SECURITY_HEADERS", True)
FORCE_HTTPS = bool_env("FORCE_HTTPS", False)
SECURE_COOKIES = bool_env("SECURE_COOKIES", FORCE_HTTPS)
ALLOWED_HOSTS = list_env("ALLOWED_HOSTS", "*")
APP_ENV = os.environ.get("APP_ENV", "development").strip().lower()


def validate_runtime_security() -> None:
    if APP_ENV != "production":
        return
    weak_values = {
        "SESSION_SECRET": {"", "change-me-in-production", "change-me-before-production", "dev-change-this-session-secret"},
        "ADMIN_PASSWORD": {"", "admin", "admin123", "change-me-before-first-start"},
        "POSTGRES_PASSWORD": {"", "password"},
    }
    for name, weak in weak_values.items():
        value = os.environ.get(name, "")
        if value in weak:
            raise RuntimeError(f"{name} must be changed before production deployment.")
    if not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
        raise RuntimeError("ALLOWED_HOSTS must be set to concrete host names in production.")

PERMISSIONS = [
    ("companies.view", "Unternehmen ansehen", "Unternehmen und Vertragsübersichten ansehen."),
    ("companies.manage", "Unternehmen verwalten", "Unternehmen anlegen und bearbeiten."),
    ("contracts.view", "Verträge ansehen", "Verträge, Lizenzen, Dienstleistungen und Pauschalen ansehen."),
    ("contracts.manage", "Verträge verwalten", "Verträge, Lizenzen, Dienstleistungen und Pauschalen pflegen."),
    ("time.create", "Stunden erfassen", "Eigene Aufwände erfassen."),
    ("time.approve", "Stunden freigeben", "Aufwände für Controlling und Abrechnung freigeben."),
    ("billing.create", "Rechnungen erstellen", "Rechnungen erzeugen und finalisieren."),
    ("analytics.view", "Analytics ansehen", "Auswertungen und betriebliche Kennzahlen ansehen."),
    ("catalog.manage", "Katalog verwalten", "Lizenz-, Dienstleistungs- und Pauschalarten inklusive DATEV-Konten pflegen."),
    ("characteristics.manage", "Charakteristiken verwalten", "Dynamische Merkmale definieren und pflegen."),
    ("settings.manage", "Einstellungen verwalten", "Softwareweite Abrechnungs- und Anzeigeeinstellungen pflegen."),
    ("users.manage", "Benutzer verwalten", "Benutzer und Rollen pflegen."),
]

ROLE_DEFINITIONS = [
    ("admin", "Superadmin", "Voller Zugriff auf das System inklusive Löschrechten."),
    ("manager", "Manager", "Operativer Zugriff ohne Verwaltung."),
    ("consultant", "Consultant", "Ausschließlich Erfassung eigener Dienstleistungsstunden."),
]

ACTIVE_ROLE_NAMES = ("admin", "manager", "consultant")

ROLE_PERMISSIONS = {
    "admin": [key for key, _, _ in PERMISSIONS],
    "manager": [
        "companies.view",
        "companies.manage",
        "contracts.view",
        "contracts.manage",
        "time.create",
        "time.approve",
        "billing.create",
    ],
    "consultant": ["time.create"],
}

TARGET_TYPES = {
    "company": "Unternehmen",
    "contract": "Vertrag",
    "license": "Lizenz",
    "service": "Dienstleistung",
    "flat_fee": "Pauschale",
}

TARGET_TABLES = {
    "company": "companies",
    "contract": "contracts",
    "license": "licenses",
    "service": "services",
    "flat_fee": "flat_fees",
}

DATA_TYPES = {
    "text": "Text",
    "number": "Zahl",
    "date": "Datum",
    "boolean": "Ja/Nein",
}

BILLING_FREQUENCIES = {
    "once": {"label": "Einmalig", "months": 0, "periods_per_year": 1},
    "monthly": {"label": "Monatlich", "months": 1, "periods_per_year": 12},
    "quarterly": {"label": "Vierteljährlich", "months": 3, "periods_per_year": 4},
    "semiannual": {"label": "Halbjährlich", "months": 6, "periods_per_year": 2},
    "annual": {"label": "Jährlich", "months": 12, "periods_per_year": 1},
}

BILLING_STRATEGIES = {
    "standard": {"label": "Standard"},
    "first_year_then_renewal": {"label": "1. Lizenzjahr abweichend"},
}

VAT_TREATMENTS = {
    "standard": "Mit Umsatzsteuer",
    "no_vat": "Ohne Umsatzsteuer",
}

DISCOUNT_TYPES = {
    "none": "Kein Rabatt",
    "percent": "Prozentual",
    "absolute": "Absolut",
}

LINE_DISCOUNT_UNITS = {
    "absolute": "EUR",
    "percent": "%",
}

FLAT_FEE_KINDS = {
    "work_package": "Arbeitspaket / Festpreis",
    "success_bonus": "Erfolgsbonus",
    "travel_cost": "Reisekosten",
}

FLAT_FEE_APPROVAL_STATUSES = {
    "not_applicable": "Nicht erforderlich",
    "pending": "Offen",
    "approved": "Freigegeben",
    "rejected": "Verworfen",
}

STATUS_LABELS = {
    "active": "Aktiv",
    "draft": "Entwurf",
    "paused": "Pausiert",
    "ended": "Beendet",
    "submitted": "Eingereicht",
    "pending": "Offen",
    "approved": "Freigegeben",
    "rejected": "Verworfen",
    "billed": "Abgerechnet",
    "finalized": "Finalisiert",
    "inactive": "Inaktiv",
}

CONTRACT_ITEM_STATUSES = ("active", "paused", "ended", "inactive")
COMPANY_STATUSES = ("active", "paused", "inactive")
CONTRACT_STATUSES = ("active", "draft", "paused", "ended")
TIME_ENTRY_EDIT_STATUSES = ("submitted", "approved")

LOGO_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

DEFAULT_LICENSE_TYPES = [
    ("Cloud Suite Core", "4400", "Wiederkehrende SaaS-Kernlizenz"),
    ("Analytics Modul", "4401", "Lizenz für Reporting- und Analytics-Funktionen"),
    ("Compliance Reporting Seats", "4402", "Benutzerbasierte Compliance-Lizenz"),
    ("API Add-on", "4403", "Technisches Integrationsmodul"),
]

DEFAULT_SERVICE_TYPES = [
    ("Fachberatung", "8400", 15000, "Beratungsleistung nach Aufwand"),
    ("Integration", "8401", 17500, "Technische Integrationsleistung"),
    ("Regulatorischer Support", "8402", 16500, "Support für Audit, Compliance und Reporting"),
    ("Projektmanagement", "8403", 14000, "Projektsteuerung und Koordination"),
]

DEFAULT_LICENSE_TYPE_NAMES = {name for name, _, _ in DEFAULT_LICENSE_TYPES}
DEFAULT_SERVICE_TYPE_NAMES = {name for name, _, _, _ in DEFAULT_SERVICE_TYPES}

DEFAULT_SETTINGS = {
    "license_billable_lead_days": "30",
    "billing_rate_unit": "day",
    "workday_hours": "8",
    "contract_end_notification_days": "90",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_iso() -> str:
    return date.today().isoformat()


def parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    return date.fromisoformat(value)


def date_de(value: str | date | None) -> str:
    if value is None or value == "":
        return "-"
    parsed = parse_iso_date(value) if isinstance(value, str) else value
    return parsed.strftime("%d.%m.%Y")


def datetime_de(value: str | None) -> str:
    if not value:
        return "-"
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone().strftime("%d.%m.%Y %H:%M")


def parse_amount_to_cents(value: str) -> int:
    normalized = value.strip().replace(" ", "")
    if "," in normalized and "." in normalized:
        normalized = normalized.replace(".", "").replace(",", ".")
    elif "," in normalized:
        normalized = normalized.replace(",", ".")

    try:
        amount = Decimal(normalized).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("Bitte einen gültigen Betrag eingeben.") from exc

    if not amount.is_finite():
        raise ValueError("Bitte einen gültigen Betrag eingeben.")
    if amount < 0:
        raise ValueError("Der Betrag darf nicht negativ sein.")

    return int(amount * 100)


def parse_hours(value: str) -> Decimal:
    normalized = value.strip().replace(",", ".")
    try:
        hours = Decimal(normalized).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("Bitte einen gültigen Aufwand eingeben.") from exc
    if not hours.is_finite() or hours <= 0:
        raise ValueError("Aufwand muss größer als 0 sein.")
    return hours


def parse_optional_decimal(value: str | None) -> Decimal | None:
    if value is None or not value.strip():
        return None
    normalized = value.strip().replace(",", ".")
    try:
        amount = Decimal(normalized).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("Bitte eine gültige Zahl eingeben.") from exc
    if amount < 0:
        raise ValueError("Der Wert darf nicht negativ sein.")
    return amount


def parse_optional_positive_decimal(value: str | None, default: Decimal | None = None) -> Decimal | None:
    amount = parse_optional_decimal(value)
    if amount is None:
        return default
    if amount <= 0:
        raise ValueError("Der Wert muss größer als 0 sein.")
    return amount


def parse_license_quantity(value: str | None) -> Decimal:
    quantity = parse_optional_positive_decimal(value, Decimal("1"))
    if quantity is None:
        quantity = Decimal("1")
    return quantity


def parse_percent(value: str | None, default: Decimal = Decimal("0")) -> Decimal:
    amount = parse_optional_decimal(value)
    if amount is None:
        amount = default
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def required_text(value: str | None, label: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError(f"{label} ist verpflichtend.")
    return cleaned


RICH_TEXT_ALLOWED_TAGS = {"p", "br", "strong", "b", "em", "i", "u", "ul", "ol", "li", "a", "div"}
RICH_TEXT_VOID_TAGS = {"br"}
RICH_TEXT_ALLOWED_PROTOCOLS = ("http://", "https://", "mailto:")


class RichTextSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self.skip_depth += 1
            return
        if self.skip_depth or tag not in RICH_TEXT_ALLOWED_TAGS:
            return
        if tag == "a":
            href = ""
            for key, value in attrs:
                if key.lower() == "href" and value:
                    candidate = value.strip()
                    lower_candidate = candidate.lower()
                    if lower_candidate.startswith(RICH_TEXT_ALLOWED_PROTOCOLS) or candidate.startswith(("/", "#")):
                        href = candidate
                    break
            if href:
                self.parts.append(
                    f'<a href="{html_escape(href, quote=True)}" target="_blank" rel="noopener noreferrer">'
                )
            else:
                self.parts.append("<a>")
            return
        if tag in RICH_TEXT_VOID_TAGS:
            self.parts.append(f"<{tag}>")
            return
        self.parts.append(f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in RICH_TEXT_VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"} and self.skip_depth:
            self.skip_depth -= 1
            return
        if self.skip_depth or tag not in RICH_TEXT_ALLOWED_TAGS or tag in RICH_TEXT_VOID_TAGS:
            return
        self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.parts.append(html_escape(data))

    def sanitized(self) -> str:
        return "".join(self.parts)


def sanitize_rich_text(value: str | None) -> str:
    text = (value or "").strip()
    if not text:
        return ""

    lowered = text.lower()
    has_allowed_markup = any(f"<{tag}" in lowered or f"</{tag}" in lowered for tag in RICH_TEXT_ALLOWED_TAGS)
    if not has_allowed_markup:
        return html_escape(text).replace("\n", "<br>")

    sanitizer = RichTextSanitizer()
    sanitizer.feed(text)
    sanitizer.close()
    return sanitizer.sanitized().strip()


def rich_text(value: str | None) -> Markup:
    return Markup(sanitize_rich_text(value) or "-")


def normalize_characteristic_key(value: str | None) -> str:
    cleaned = required_text(value, "Schlüssel").lower().replace(" ", "_")
    if not all(character.isalnum() or character == "_" for character in cleaned):
        raise ValueError("Der Schlüssel darf nur Buchstaben, Zahlen und Unterstriche enthalten.")
    return cleaned


def money(value: int | None, currency: str = "EUR") -> str:
    cents = value or 0
    amount = cents / 100
    formatted = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{formatted} {currency}"


def adjustment_money(discount_cents: int | None, currency: str = "EUR") -> str:
    # Storage uses deductions; the UI shows the signed effect on the net amount.
    change = -(discount_cents or 0)
    return ("+" if change > 0 else "") + money(change, currency)


def amount_input(value: int | None) -> str:
    amount = Decimal(value or 0) / Decimal(100)
    return f"{amount:.2f}".replace(".", ",")


def hours_de(value: float | Decimal | None) -> str:
    amount = Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return str(amount).replace(".", ",")


def quantity_de(value: float | Decimal | None) -> str:
    amount = Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    text = f"{amount:.2f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def ensure_default_settings() -> None:
    timestamp = now_iso()
    with database.connect() as connection:
        for key, value in DEFAULT_SETTINGS.items():
            connection.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO NOTHING
                """,
                (key, value, timestamp),
            )


def app_settings() -> dict[str, Any]:
    with database.connect() as connection:
        rows = connection.execute("SELECT key, value FROM app_settings").fetchall()
    values = {**DEFAULT_SETTINGS, **{row["key"]: row["value"] for row in rows}}
    try:
        lead_days = max(0, int(values["license_billable_lead_days"]))
    except (TypeError, ValueError):
        lead_days = int(DEFAULT_SETTINGS["license_billable_lead_days"])
    try:
        contract_end_notification_days = max(0, int(values["contract_end_notification_days"]))
    except (TypeError, ValueError):
        contract_end_notification_days = int(DEFAULT_SETTINGS["contract_end_notification_days"])
    rate_unit = values["billing_rate_unit"] if values["billing_rate_unit"] in {"hour", "day"} else "day"
    try:
        workday_hours = Decimal(str(values["workday_hours"]).replace(",", ".")).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP,
        )
    except (InvalidOperation, TypeError):
        workday_hours = Decimal(DEFAULT_SETTINGS["workday_hours"])
    if workday_hours <= 0:
        workday_hours = Decimal(DEFAULT_SETTINGS["workday_hours"])
    return {
        "license_billable_lead_days": lead_days,
        "billing_rate_unit": rate_unit,
        "workday_hours": workday_hours,
        "contract_end_notification_days": contract_end_notification_days,
    }


def rate_unit_label() -> str:
    return "Tagessatz" if app_settings()["billing_rate_unit"] == "day" else "Stundensatz"


def rate_cents_for_display(hourly_rate_cents: int | None) -> int:
    settings = app_settings()
    cents = Decimal(hourly_rate_cents or 0)
    if settings["billing_rate_unit"] == "day":
        cents *= settings["workday_hours"]
    return cents_from_decimal(cents)


def rate_money(hourly_rate_cents: int | None, currency: str = "EUR") -> str:
    return money(rate_cents_for_display(hourly_rate_cents), currency)


def rate_input(hourly_rate_cents: int | None) -> str:
    return amount_input(rate_cents_for_display(hourly_rate_cents))


def work_quantity_text(hours: float | Decimal | None, settings: dict[str, Any] | None = None) -> str:
    settings = settings or app_settings()
    hour_value = Decimal(str(hours or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if settings["billing_rate_unit"] == "day":
        days = (hour_value / settings["workday_hours"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"{hours_de(days)} AT"
    return f"{hours_de(hour_value)} h"


def work_amount_input(hours: float | Decimal | None) -> str:
    settings = app_settings()
    hour_value = Decimal(str(hours or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if settings["billing_rate_unit"] == "day":
        return hours_de(hour_value / settings["workday_hours"])
    return hours_de(hour_value)


def parse_work_amount_to_hours(value: str) -> Decimal:
    amount = parse_hours(value)
    settings = app_settings()
    if settings["billing_rate_unit"] == "day":
        return (amount * settings["workday_hours"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return amount


def parse_optional_work_amount_to_hours(value: str | None) -> Decimal | None:
    amount = parse_optional_decimal(value)
    if amount is None:
        return None
    settings = app_settings()
    if settings["billing_rate_unit"] == "day":
        return (amount * settings["workday_hours"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return amount


def parse_rate_to_hourly_cents(value: str) -> int:
    cents = Decimal(parse_amount_to_cents(value))
    settings = app_settings()
    if settings["billing_rate_unit"] == "day":
        cents = cents / settings["workday_hours"]
    return cents_from_decimal(cents)


def validate_contract_item_status(value: str) -> str:
    if value not in CONTRACT_ITEM_STATUSES:
        raise ValueError("Bitte einen gültigen Status auswählen.")
    return value


def validate_flat_fee_kind(value: str | None) -> str:
    selected = (value or "work_package").strip()
    if selected not in FLAT_FEE_KINDS:
        raise ValueError("Bitte eine gültige Pauschalenart auswählen.")
    return selected


def validate_flat_fee_approval_status(value: str | None, fee_kind: str) -> str:
    if fee_kind != "success_bonus":
        return "not_applicable"
    selected = (value or "pending").strip()
    if selected == "not_applicable":
        return "pending"
    if selected not in {"pending", "approved", "rejected"}:
        raise ValueError("Bitte einen gültigen Freigabestatus auswählen.")
    return selected


def frequency_label(value: str | None) -> str:
    if not value:
        return "-"
    return BILLING_FREQUENCIES.get(value, {}).get("label", value)


def billing_strategy_label(value: str | None) -> str:
    if not value:
        return BILLING_STRATEGIES["standard"]["label"]
    return BILLING_STRATEGIES.get(value, {}).get("label", value)


def vat_treatment_label(value: str | None) -> str:
    return VAT_TREATMENTS.get(value or "standard", value or "-")


def discount_type_label(value: str | None) -> str:
    if value == "line_items":
        return "Positionsanpassungen"
    return DISCOUNT_TYPES.get(value or "none", value or "-")


def line_discount_unit_label(value: str | None) -> str:
    return LINE_DISCOUNT_UNITS.get(value or "absolute", value or "-")


def flat_fee_kind_label(value: str | None) -> str:
    return FLAT_FEE_KINDS.get(value or "work_package", value or "-")


def flat_fee_approval_label(value: str | None) -> str:
    return FLAT_FEE_APPROVAL_STATUSES.get(value or "not_applicable", value or "-")


def validate_vat_treatment(value: str | None) -> str:
    selected = (value or "standard").strip()
    if selected not in VAT_TREATMENTS:
        raise ValueError("Bitte eine gültige Umsatzsteuer-Option auswählen.")
    return selected


def validate_discount_type(value: str | None) -> str:
    selected = (value or "none").strip()
    if selected not in DISCOUNT_TYPES:
        raise ValueError("Bitte eine gültige Rabattart auswählen.")
    return selected


def validate_line_discount_unit(value: str | None) -> str:
    selected = (value or "absolute").strip()
    if selected not in LINE_DISCOUNT_UNITS:
        raise ValueError("Bitte eine gültige Rabatteinheit auswählen.")
    return selected


def calculate_discount_cents(subtotal_cents: int, discount_type: str | None, discount_value: str | None) -> int:
    subtotal = max(0, int(subtotal_cents or 0))
    selected_type = validate_discount_type(discount_type)
    value = (discount_value or "").strip()
    if selected_type == "none":
        return 0
    if not value:
        return 0
    if not re.fullmatch(r"-?(?:[0-9]+(?:[.,][0-9]+)?|[.,][0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]+)", value):
        raise ValueError("Bitte einen gültigen Rabatt oder Zuschlag eingeben.")
    magnitude = parse_amount_to_cents(value.removeprefix("-"))
    if magnitude > 2_147_483_647:
        raise ValueError("Der Rabatt oder Zuschlag ist zu hoch.")
    signed_value = -magnitude if value.startswith("-") else magnitude
    if selected_type == "percent":
        if signed_value > 10000:
            raise ValueError("Prozentuale Rabatte dürfen 100 % nicht übersteigen.")
        return cents_from_decimal(Decimal(subtotal) * signed_value / 10000)
    return min(subtotal, signed_value)


def normalize_line_discount(
    subtotal_cents: int, unit: str | None, value: str | None, kind: str | None = None,
) -> dict[str, Any]:
    cleaned_value = (value or "").strip()
    # Older forms and saved records use a signed value without a separate selector.
    if kind is not None:
        if kind not in {"discount", "surcharge"}:
            raise ValueError("Bitte Rabatt oder Zuschlag auswählen.")
        if cleaned_value.startswith(("-", "+")):
            raise ValueError("Bitte den Wert ohne Vorzeichen eingeben.")
        if kind == "surcharge" and cleaned_value:
            cleaned_value = "-" + cleaned_value
    if not cleaned_value:
        return {
            "discount_type": "none",
            "discount_value": "",
            "discount_cents": 0,
        }
    selected_unit = validate_line_discount_unit(unit)
    discount_cents = calculate_discount_cents(subtotal_cents, selected_unit, cleaned_value)
    return {
        "discount_type": selected_unit,
        "discount_value": cleaned_value if discount_cents else "",
        "discount_cents": discount_cents,
    }


def validate_billing_frequency(value: str, fallback: str | None = None) -> str:
    selected = (value or fallback or "").strip()
    if selected not in BILLING_FREQUENCIES:
        raise ValueError("Bitte eine gültige Abrechnungsmodalität auswählen.")
    return selected


def normalize_flat_fee_fields(
    fee_kind: str | None,
    billing_frequency: str | None,
    success_condition: str | None,
    expected_success_date: str | None,
    success_date: str | None,
    approval_status: str | None,
) -> dict[str, Any]:
    item_kind = validate_flat_fee_kind(fee_kind)
    item_billing_frequency = validate_billing_frequency(billing_frequency or "", "once")
    cleaned_success_condition = (success_condition or "").strip()
    try:
        parsed_expected_success_date = parse_iso_date(expected_success_date)
        parsed_success_date = parse_iso_date(success_date)
    except ValueError as exc:
        raise ValueError("Bitte gültige Erfolgsdaten eingeben.") from exc
    item_approval_status = validate_flat_fee_approval_status(approval_status, item_kind)

    if item_kind == "success_bonus":
        if not cleaned_success_condition:
            raise ValueError("Erfolgsbedingung ist für Erfolgsboni verpflichtend.")
        item_billing_frequency = "once"
        if item_approval_status == "approved" and parsed_success_date is None:
            parsed_success_date = date.today()
    else:
        cleaned_success_condition = ""
        parsed_expected_success_date = None
        parsed_success_date = None
        item_approval_status = "not_applicable"

    return {
        "fee_kind": item_kind,
        "billing_frequency": item_billing_frequency,
        "success_condition": cleaned_success_condition,
        "expected_success_date": parsed_expected_success_date,
        "success_date": parsed_success_date,
        "approval_status": item_approval_status,
    }


def validate_billing_strategy(value: str | None) -> str:
    selected = (value or "standard").strip()
    if selected not in BILLING_STRATEGIES:
        raise ValueError("Bitte eine gültige Abrechnungsstrategie auswählen.")
    return selected


def normalize_license_billing_config(
    billing_strategy: str | None,
    billing_frequency: str | None,
    first_year_billing_frequency: str | None,
    renewal_billing_frequency: str | None,
    fallback: str,
) -> tuple[str, str, str, str]:
    base_frequency = validate_billing_frequency(billing_frequency or "", fallback)
    strategy = validate_billing_strategy(billing_strategy)
    first_year_frequency = validate_billing_frequency(first_year_billing_frequency or "", base_frequency)
    renewal_frequency = validate_billing_frequency(renewal_billing_frequency or "", base_frequency)
    if strategy == "standard":
        first_year_frequency = base_frequency
        renewal_frequency = base_frequency
    return strategy, base_frequency, first_year_frequency, renewal_frequency


def license_billing_strategy_summary(item: dict[str, Any]) -> str:
    strategy = item.get("billing_strategy") or "standard"
    base_frequency = item.get("billing_frequency")
    if strategy == "first_year_then_renewal":
        first_year_frequency = item.get("first_year_billing_frequency") or base_frequency
        renewal_frequency = item.get("renewal_billing_frequency") or base_frequency
        return (
            f"1. Jahr: {frequency_label(first_year_frequency)} / "
            f"Folgejahre: {frequency_label(renewal_frequency)}"
        )
    return frequency_label(base_frequency)


def append_description_detail(description: str, detail: str | None) -> str:
    clean_description = (description or "").strip()
    clean_detail = (detail or "").strip()
    if not clean_detail or clean_detail in clean_description:
        return clean_description
    if not clean_description:
        return clean_detail
    return f"{clean_description} - {clean_detail}"


def billing_position_description(name: str, detail: str | None, *suffixes: str) -> str:
    parts = [append_description_detail(name, detail)]
    parts.extend(suffix for suffix in suffixes if suffix)
    return " - ".join(parts)


def status_label(value: str | None) -> str:
    if not value:
        return "-"
    return STATUS_LABELS.get(value, value)


ITEM_TYPE_LABELS = {
    "license": "Lizenz",
    "service": "Dienstleistung",
    "variable_cost": "Variabler Kostensatz",
    "flat_fee": "Pauschale",
}


def item_type_label(value: str | None) -> str:
    if not value:
        return "-"
    return ITEM_TYPE_LABELS.get(value, value)


def add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def cents_from_decimal(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def redirect_to(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=status.HTTP_303_SEE_OTHER)


CONTRACT_SECTION_TABS = {
    "licenses": "licenses",
    "services": "services",
    "variable-costs": "variable_costs",
    "flat-fees": "flat_fees",
}


def contract_section_path(contract_id: int | str, section: str | None = None) -> str:
    tab = CONTRACT_SECTION_TABS.get(section or "")
    return f"/contracts/{contract_id}?tab={tab}" if tab else f"/contracts/{contract_id}"


def upload_has_file(document: UploadFile | None) -> bool:
    return bool(document and document.filename)


def save_contract_pdf(document: UploadFile | None) -> tuple[str | None, str | None]:
    if not upload_has_file(document):
        return None, None

    original_filename = Path(document.filename or "").name
    extension = Path(original_filename).suffix.lower()
    if extension != ".pdf":
        raise ValueError("Bitte ein Vertragsdokument als PDF hochladen.")

    stored_filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(8)}.pdf"
    target = database.UPLOAD_DIR / stored_filename
    with target.open("wb") as buffer:
        shutil.copyfileobj(document.file, buffer)
    return original_filename, stored_filename


def save_company_logo(logo: UploadFile | None) -> tuple[str | None, str | None]:
    if not upload_has_file(logo):
        return None, None

    original_filename = Path(logo.filename or "").name
    extension = Path(original_filename).suffix.lower()
    if extension not in LOGO_EXTENSIONS:
        raise ValueError("Bitte ein gültiges Logo als PNG, JPG oder WebP hochladen.")

    stored_filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(8)}{extension}"
    target = database.LOGO_DIR / stored_filename
    with target.open("wb") as buffer:
        shutil.copyfileobj(logo.file, buffer)
    return original_filename, stored_filename


def save_invoice_document(document: UploadFile | None) -> tuple[str | None, str | None]:
    if not upload_has_file(document):
        return None, None

    original_filename = Path(document.filename or "").name
    extension = Path(original_filename).suffix.lower()
    if extension != ".pdf":
        raise ValueError("Bitte das Rechnungsdokument als PDF hochladen.")

    stored_filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(8)}.pdf"
    target = database.INVOICE_DOCUMENT_DIR / stored_filename
    with target.open("wb") as buffer:
        shutil.copyfileobj(document.file, buffer)
    return original_filename, stored_filename


def logo_media_type(filename: str) -> str:
    return LOGO_EXTENSIONS.get(Path(filename).suffix.lower(), "application/octet-stream")


def role_and_permission_ids(connection) -> tuple[dict[str, int], dict[str, int]]:
    roles = {
        row["name"]: row["id"]
        for row in connection.execute("SELECT id, name FROM roles").fetchall()
    }
    permissions = {
        row["key"]: row["id"]
        for row in connection.execute("SELECT id, key FROM permissions").fetchall()
    }
    return roles, permissions


def ensure_roles_permissions() -> None:
    with database.connect() as connection:
        for name, label, description in ROLE_DEFINITIONS:
            connection.execute(
                """
                INSERT INTO roles (name, label, description)
                VALUES (?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET label = excluded.label, description = excluded.description
                """,
                (name, label, description),
            )

        for key, label, description in PERMISSIONS:
            connection.execute(
                """
                INSERT INTO permissions (key, label, description)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET label = excluded.label, description = excluded.description
                """,
                (key, label, description),
            )

        roles, permissions = role_and_permission_ids(connection)
        if "viewer" in roles and "consultant" in roles:
            connection.execute(
                "UPDATE users SET role_id = ? WHERE role_id = ?",
                (roles["consultant"], roles["viewer"]),
            )
            connection.execute("DELETE FROM role_permissions WHERE role_id = ?", (roles["viewer"],))
            connection.execute("DELETE FROM roles WHERE id = ?", (roles["viewer"],))
            roles, permissions = role_and_permission_ids(connection)

        active_role_ids = [roles[name] for name in ACTIVE_ROLE_NAMES if name in roles]
        if active_role_ids:
            placeholders = ",".join("?" for _ in active_role_ids)
            connection.execute(
                f"DELETE FROM role_permissions WHERE role_id NOT IN ({placeholders})",
                tuple(active_role_ids),
            )

        for role_name, permission_keys in ROLE_PERMISSIONS.items():
            role_id = roles.get(role_name)
            if role_id is None:
                continue
            connection.execute("DELETE FROM role_permissions WHERE role_id = ?", (role_id,))
            for permission_key in permission_keys:
                permission_id = permissions.get(permission_key)
                if permission_id is None:
                    continue
                connection.execute(
                    """
                    INSERT OR IGNORE INTO role_permissions (role_id, permission_id)
                    VALUES (?, ?)
                    """,
                    (role_id, permission_id),
                )


def ensure_catalog_data() -> None:
    timestamp = now_iso()
    with database.connect() as connection:
        for name, datev_account, description in DEFAULT_LICENSE_TYPES:
            connection.execute(
                """
                INSERT INTO license_types (name, datev_account, description, active, created_at, updated_at)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    datev_account = excluded.datev_account,
                    description = excluded.description,
                    updated_at = excluded.updated_at
                """,
                (name, datev_account, description, timestamp, timestamp),
            )

        for name, datev_account, default_rate_cents, description in DEFAULT_SERVICE_TYPES:
            connection.execute(
                """
                INSERT INTO service_types (
                    name, datev_account, default_hourly_rate_cents,
                    description, active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    datev_account = excluded.datev_account,
                    default_hourly_rate_cents = excluded.default_hourly_rate_cents,
                    description = excluded.description,
                    updated_at = excluded.updated_at
                """,
                (name, datev_account, default_rate_cents, description, timestamp, timestamp),
            )

        connection.execute(
            """
            UPDATE licenses
            SET license_type_id = (
                SELECT license_types.id
                FROM license_types
                WHERE license_types.name = licenses.name
            )
            WHERE license_type_id IS NULL
              AND EXISTS (
                SELECT 1
                FROM license_types
                WHERE license_types.name = licenses.name
              )
            """
        )
        connection.execute(
            """
            UPDATE services
            SET service_type_id = (
                SELECT service_types.id
                FROM service_types
                WHERE service_types.name = services.name
            )
            WHERE service_type_id IS NULL
              AND EXISTS (
                SELECT 1
                FROM service_types
                WHERE service_types.name = services.name
              )
            """
        )
        connection.execute(
            """
            UPDATE invoice_line_items
            SET datev_account = COALESCE((
                SELECT license_types.datev_account
                FROM licenses
                JOIN license_types ON license_types.id = licenses.license_type_id
                WHERE invoice_line_items.item_type = 'license'
                  AND licenses.id = invoice_line_items.source_id
            ), datev_account)
            WHERE item_type = 'license'
              AND (datev_account IS NULL OR datev_account = '')
            """
        )
        connection.execute(
            """
            UPDATE invoice_line_items
            SET datev_account = COALESCE((
                SELECT service_types.datev_account
                FROM services
                JOIN service_types ON service_types.id = services.service_type_id
                WHERE invoice_line_items.item_type = 'service'
                  AND services.id = invoice_line_items.source_id
            ), datev_account)
            WHERE item_type = 'service'
              AND (datev_account IS NULL OR datev_account = '')
            """
        )


def license_type_id_by_name(connection, name: str) -> int:
    row = connection.execute(
        "SELECT id FROM license_types WHERE name = ?",
        (name,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Lizenzart fehlt im Katalog: {name}")
    return row["id"]


def service_type_id_by_name(connection, name: str) -> int:
    row = connection.execute(
        "SELECT id FROM service_types WHERE name = ?",
        (name,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Dienstleistungsart fehlt im Katalog: {name}")
    return row["id"]


def create_user_if_missing(
    connection,
    username: str,
    password: str,
    full_name: str,
    email: str,
    role_name: str,
) -> int:
    roles, _ = role_and_permission_ids(connection)
    existing = connection.execute(
        "SELECT id FROM users WHERE username = ?",
        (username,),
    ).fetchone()
    if existing:
        return existing["id"]

    cursor = connection.execute(
        """
        INSERT INTO users (username, password_hash, full_name, email, role_id, active, created_at)
        VALUES (?, ?, ?, ?, ?, 1, ?)
        """,
        (
            username,
            hash_password(password),
            full_name,
            email,
            roles[role_name],
            now_iso(),
        ),
    )
    return cursor.lastrowid


def write_demo_pdf(filename: str, title: str) -> str:
    database.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    stored_filename = filename
    target = database.UPLOAD_DIR / stored_filename
    if not target.exists():
        safe_title = title.replace("(", "").replace(")", "")
        target.write_bytes(
            (
                "%PDF-1.4\n"
                "1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
                "2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
                "3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
                "/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
                f"4 0 obj << /Length 86 >> stream\nBT /F1 18 Tf 72 760 Td ({safe_title}) Tj "
                "0 -32 Td (Demo-Vertragsdokument) Tj ET\nendstream endobj\n"
                "5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
                "xref\n0 6\n0000000000 65535 f \n"
                "0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n"
                "0000000250 00000 n \n0000000386 00000 n \n"
                "trailer << /Size 6 /Root 1 0 R >>\nstartxref\n456\n%%EOF\n"
            ).encode("ascii")
        )
    return stored_filename


def ensure_admin_user() -> None:
    with database.connect() as connection:
        create_user_if_missing(
            connection,
            os.environ.get("ADMIN_USERNAME", "admin"),
            os.environ.get("ADMIN_PASSWORD", "admin123"),
            "System Administrator",
            "admin@example.local",
            "admin",
        )


def ensure_sample_data() -> None:
    if os.environ.get("ENABLE_SAMPLE_DATA") != "1":
        return

    with database.connect() as connection:
        company_count = connection.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
        if company_count > 0:
            return

        timestamp = now_iso()
        admin_username = os.environ.get("ADMIN_USERNAME", "admin")
        admin_password = os.environ.get("ADMIN_PASSWORD", "admin123")

        admin_id = create_user_if_missing(
            connection,
            admin_username,
            admin_password,
            "System Administrator",
            "admin@example.local",
            "admin",
        )
        manager_id = create_user_if_missing(
            connection,
            "manager",
            "manager123",
            "Mara Manager",
            "manager@example.local",
            "manager",
        )
        consultant_id = create_user_if_missing(
            connection,
            "consultant",
            "consultant123",
            "Conrad Consultant",
            "consultant@example.local",
            "consultant",
        )

        def insert_company(name: str, legal_name: str, number: str, industry: str, notes: str) -> int:
            cursor = connection.execute(
                """
                INSERT INTO companies (
                    name, legal_name, customer_number, industry, status, notes, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (name, legal_name, number, industry, notes, timestamp, timestamp),
            )
            return cursor.lastrowid

        acme_id = insert_company(
            "Acme Manufacturing",
            "Acme Manufacturing GmbH",
            "K-10001",
            "Industrie",
            "Strategischer Kunde mit mehreren rollierenden Lizenz- und Beratungsverträgen.",
        )
        beta_id = insert_company(
            "Beta Health",
            "Beta Health AG",
            "K-10002",
            "Healthcare",
            "Regulierter Kunde mit hohem Bedarf an Dokumentation und SLA-Nachweisen.",
        )

        demo_pdf_one = write_demo_pdf("demo-acme-cloud-suite.pdf", "Acme Cloud Suite 2026")
        demo_pdf_two = write_demo_pdf("demo-beta-service-framework.pdf", "Beta Service Framework")

        def insert_contract(
            company_id: int,
            number: str,
            title: str,
            start_date: str,
            end_date: str,
            license_frequency: str,
            rate_cents: int,
            original_filename: str,
            stored_filename: str,
        ) -> int:
            cursor = connection.execute(
                """
                INSERT INTO contracts (
                    company_id, contract_number, title, status, start_date, end_date,
                    license_billing_frequency, service_billing_frequency, variable_billing_frequency,
                    service_hourly_rate_cents,
                    currency, original_filename, stored_filename, notes, created_at, updated_at
                )
                VALUES (?, ?, ?, 'active', ?, ?, ?, 'monthly', 'monthly', ?, 'EUR', ?, ?, ?, ?, ?)
                """,
                (
                    company_id,
                    number,
                    title,
                    start_date,
                    end_date,
                    license_frequency,
                    rate_cents,
                    original_filename,
                    stored_filename,
                    "Demo-Vertrag mit Lizenzen, Dienstleistungen und dynamischen Merkmalen.",
                    timestamp,
                    timestamp,
                ),
            )
            return cursor.lastrowid

        acme_contract_id = insert_contract(
            acme_id,
            "ACME-ERP-2026",
            "Cloud Suite und Beratungsrahmenvertrag",
            "2026-01-01",
            "2026-12-31",
            "quarterly",
            15000,
            "acme-cloud-suite.pdf",
            demo_pdf_one,
        )
        beta_contract_id = insert_contract(
            beta_id,
            "BETA-SLA-2026",
            "Service Framework und Reporting",
            "2026-04-01",
            "2027-03-31",
            "monthly",
            16500,
            "beta-service-framework.pdf",
            demo_pdf_two,
        )

        def insert_license(contract_id: int, name: str, annual_cents: int, quantity: int, start: str) -> int:
            license_type_id = license_type_id_by_name(connection, name)
            cursor = connection.execute(
                """
                INSERT INTO licenses (
                    contract_id, license_type_id, name, annual_amount_cents, quantity, start_date,
                    status, notes, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'active', '', ?, ?)
                """,
                (contract_id, license_type_id, name, annual_cents, quantity, start, timestamp, timestamp),
            )
            return cursor.lastrowid

        core_license_id = insert_license(acme_contract_id, "Cloud Suite Core", 1_000_000, 1, "2026-01-01")
        analytics_license_id = insert_license(acme_contract_id, "Analytics Modul", 480_000, 1, "2026-01-01")
        insert_license(beta_contract_id, "Compliance Reporting Seats", 2_400_000, 1, "2026-04-01")

        def insert_service(
            contract_id: int,
            name: str,
            rate_cents: int,
            contracted_hours: float | None = None,
        ) -> int:
            service_type_id = service_type_id_by_name(connection, name)
            cursor = connection.execute(
                """
                INSERT INTO services (
                    contract_id, service_type_id, name, hourly_rate_cents, contracted_hours,
                    status, notes, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'active', '', ?, ?)
                """,
                (contract_id, service_type_id, name, rate_cents, contracted_hours, timestamp, timestamp),
            )
            return cursor.lastrowid

        consulting_id = insert_service(acme_contract_id, "Fachberatung", 15000, 72)
        integration_id = insert_service(acme_contract_id, "Integration", 17500, 40)
        support_id = insert_service(beta_contract_id, "Regulatorischer Support", 16500, 96)

        time_entries = [
            (acme_contract_id, consulting_id, consultant_id, "2026-01-14", 6.5, "Workshop Lizenzmetriken", "billed"),
            (acme_contract_id, integration_id, consultant_id, "2026-02-03", 5.0, "DATEV-Export Voranalyse", "billed"),
            (acme_contract_id, consulting_id, consultant_id, "2026-04-10", 7.25, "Quartalsreview Fachbereich", "approved"),
            (acme_contract_id, integration_id, manager_id, "2026-04-22", 3.5, "Schnittstellenabstimmung", "approved"),
            (beta_contract_id, support_id, consultant_id, "2026-05-08", 4.0, "Audit-Fragenkatalog", "submitted"),
            (beta_contract_id, support_id, consultant_id, "2026-06-11", 6.0, "SLA-Reporting Review", "approved"),
        ]

        entry_ids: list[int] = []
        for contract_id, service_id, user_id, work_date, hours, description, entry_status in time_entries:
            cursor = connection.execute(
                """
                INSERT INTO service_time_entries (
                    contract_id, service_id, user_id, work_date, hours, description,
                    status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    contract_id,
                    service_id,
                    user_id,
                    work_date,
                    hours,
                    description,
                    entry_status,
                    timestamp,
                    timestamp,
                ),
            )
            entry_ids.append(cursor.lastrowid)

        invoice_cursor = connection.execute(
            """
            INSERT INTO invoices (
                invoice_number, company_id, contract_id, period_start, period_end,
                status, currency, subtotal_cents, discount_type, discount_value,
                discount_cents, total_cents, include_licenses, include_services,
                include_variable_costs, created_by, created_at, updated_at
            )
            VALUES ('ABR-2026-0001', ?, ?, '2026-01-01', '2026-03-31',
                    'finalized', 'EUR', ?, 'none', '', 0, ?, 1, 1, 0, ?, ?, ?)
            """,
            (acme_id, acme_contract_id, 542500, 542500, admin_id, timestamp, timestamp),
        )
        invoice_id = invoice_cursor.lastrowid
        line_items = [
            (
                invoice_id,
                "license",
                core_license_id,
                "4400",
                "Cloud Suite Core - Q1 2026",
                "Quartal",
                250000,
                "none",
                "",
                0,
                250000,
            ),
            (
                invoice_id,
                "license",
                analytics_license_id,
                "4401",
                "Analytics Modul - Q1 2026",
                "Quartal",
                120000,
                "none",
                "",
                0,
                120000,
            ),
            (
                invoice_id,
                "service",
                consulting_id,
                "8400",
                "Dienstleistungsstunden Q1 2026",
                "11,50 h",
                172500,
                "none",
                "",
                0,
                172500,
            ),
        ]
        connection.executemany(
            """
            INSERT INTO invoice_line_items (
                invoice_id, item_type, source_id, datev_account, description, quantity_text,
                subtotal_cents, discount_type, discount_value, discount_cents, amount_cents
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            line_items,
        )
        for entry_id in entry_ids[:2]:
            connection.execute(
                "INSERT INTO invoice_time_entries (invoice_id, time_entry_id) VALUES (?, ?)",
                (invoice_id, entry_id),
            )
            connection.execute(
                """
                UPDATE service_time_entries
                SET invoice_id = ?, status = 'billed', updated_at = ?
                WHERE id = ?
                """,
                (invoice_id, timestamp, entry_id),
            )

        characteristic_defs = [
            ("company", "account_tier", "Account Tier", "text"),
            ("company", "region", "Region", "text"),
            ("contract", "contract_type", "Vertragsart", "text"),
            ("contract", "sla_level", "SLA-Stufe", "text"),
            ("license", "metric", "Lizenzmetrik", "text"),
            ("service", "delivery_mode", "Erbringungsform", "text"),
        ]
        definition_ids: dict[tuple[str, str], int] = {}
        for target_type, key, name, data_type in characteristic_defs:
            cursor = connection.execute(
                """
                INSERT INTO characteristic_definitions (target_type, key, name, data_type, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (target_type, key, name, data_type, timestamp),
            )
            definition_ids[(target_type, key)] = cursor.lastrowid

        values = [
            (definition_ids[("company", "account_tier")], "company", acme_id, "Enterprise"),
            (definition_ids[("company", "region")], "company", acme_id, "DACH"),
            (definition_ids[("company", "account_tier")], "company", beta_id, "Strategic"),
            (definition_ids[("contract", "contract_type")], "contract", acme_contract_id, "SaaS + Services"),
            (definition_ids[("contract", "sla_level")], "contract", acme_contract_id, "Gold"),
            (definition_ids[("contract", "contract_type")], "contract", beta_contract_id, "Managed Service"),
            (definition_ids[("contract", "sla_level")], "contract", beta_contract_id, "Platinum"),
            (definition_ids[("license", "metric")], "license", core_license_id, "Tenant"),
            (definition_ids[("license", "metric")], "license", analytics_license_id, "Modul"),
            (definition_ids[("service", "delivery_mode")], "service", consulting_id, "Remote"),
        ]
        connection.executemany(
            """
            INSERT INTO characteristic_values (
                definition_id, target_type, target_id, value_text, updated_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            [(definition_id, target_type, target_id, value, timestamp) for definition_id, target_type, target_id, value in values],
        )


@asynccontextmanager
async def lifespan(_: FastAPI):
    validate_runtime_security()
    database.init_db()
    ensure_roles_permissions()
    ensure_default_settings()
    ensure_admin_user()
    yield


app = FastAPI(title="Vertragsverwaltung", lifespan=lifespan)
if ALLOWED_HOSTS and "*" not in ALLOWED_HOSTS:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)
if FORCE_HTTPS:
    app.add_middleware(HTTPSRedirectMiddleware)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in {"/create-booking", "/get-services"} or request.url.path.startswith("/api-keys"):
        response.headers["Cache-Control"] = "no-store"
    if ENABLE_SECURITY_HEADERS:
        embeddable_pdf = bool(
            re.fullmatch(r"/contracts/\d+/document", request.url.path)
            or re.fullmatch(r"/invoices/\d+/document", request.url.path)
        )
        frame_ancestors = "'self'" if embeddable_pdf else "'none'"
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN" if embeddable_pdf else "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "img-src 'self' data:; "
            "font-src 'self' data:; "
            "connect-src 'self'; "
            "object-src 'self'; "
            "frame-src 'self'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            f"frame-ancestors {frame_ancestors}",
        )
        if FORCE_HTTPS:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
templates.env.globals["table_asset_url"] = lambda name: f"/static/{name}?v={TABLE_ASSET_VERSIONS[name]}"
templates.env.filters["money"] = money
templates.env.filters["adjustment_money"] = adjustment_money
templates.env.filters["date_de"] = date_de
templates.env.filters["datetime_de"] = datetime_de
templates.env.filters["hours_de"] = hours_de
templates.env.filters["quantity_de"] = quantity_de
templates.env.filters["amount_input"] = amount_input
templates.env.filters["rate_money"] = rate_money
templates.env.filters["rate_input"] = rate_input
templates.env.filters["work_quantity"] = work_quantity_text
templates.env.filters["work_amount_input"] = work_amount_input
templates.env.filters["frequency_label"] = frequency_label
templates.env.filters["billing_strategy_label"] = billing_strategy_label
templates.env.filters["vat_treatment_label"] = vat_treatment_label
templates.env.filters["discount_type_label"] = discount_type_label
templates.env.filters["line_discount_unit_label"] = line_discount_unit_label
templates.env.filters["flat_fee_kind_label"] = flat_fee_kind_label
templates.env.filters["flat_fee_approval_label"] = flat_fee_approval_label
templates.env.filters["status_label"] = status_label
templates.env.filters["item_type_label"] = item_type_label
templates.env.filters["rich_text"] = rich_text


def permissions_for_user(user_id: int) -> list[str]:
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT permissions.key
            FROM permissions
            JOIN role_permissions ON role_permissions.permission_id = permissions.id
            JOIN users ON users.role_id = role_permissions.role_id
            WHERE users.id = ?
            ORDER BY permissions.key
            """,
            (user_id,),
        ).fetchall()
    return [row["key"] for row in rows]


def get_current_user(request: Request) -> dict[str, Any] | None:
    payload = read_session_token(request.cookies.get(SESSION_COOKIE_NAME))
    if not payload:
        return None

    with database.connect() as connection:
        row = connection.execute(
            """
            SELECT users.id, users.username, users.full_name, users.email, users.active, users.table_preferences,
                   roles.name AS role_name, roles.label AS role_label
            FROM users
            JOIN roles ON roles.id = users.role_id
            WHERE users.id = ?
            """,
            (payload.get("user_id"),),
        ).fetchone()

    if row is None or not row["active"]:
        return None

    user = dict(row)
    user["table_preferences"] = json.loads(user["table_preferences"] or "{}")
    user["permissions"] = permissions_for_user(user["id"])
    return user


def is_superadmin(user: dict[str, Any] | None) -> bool:
    return bool(user and user.get("role_name") == "admin")


def require_user(request: Request) -> dict[str, Any]:
    user = get_current_user(request)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/login"},
        )
    return user


@app.put("/preferences/tables/{view}")
def update_table_preferences(
    view: str, request: Request, hidden: list[int] | None = None,
    user: dict[str, Any] = Depends(require_user),
):
    if request.headers.get("x-table-view") != "1" or not re.fullmatch(r"[a-z0-9_-]{1,80}", view):
        raise HTTPException(status_code=400, detail="Ungültige Tabellenansicht.")
    if hidden is not None and (len(hidden) > 64 or any(index not in range(64) for index in hidden)):
        raise HTTPException(status_code=400, detail="Ungültige Spaltenauswahl.")
    with database.connect() as connection:
        row = connection.execute(
            "SELECT table_preferences FROM users WHERE id = ?" + (" FOR UPDATE" if database.IS_POSTGRES else ""),
            (user["id"],),
        ).fetchone()
        preferences = json.loads(row["table_preferences"] or "{}")
        if hidden is None:
            preferences.pop(view, None)
        else:
            preferences[view] = sorted(set(hidden))
        if len(preferences) > 100:
            raise HTTPException(status_code=400, detail="Zu viele Tabellenansichten.")
        connection.execute("UPDATE users SET table_preferences = ? WHERE id = ?", (json.dumps(preferences), user["id"]))
    return {"saved": True}


def has_permission(user: dict[str, Any] | None, permission: str) -> bool:
    return bool(user and (is_superadmin(user) or permission in user.get("permissions", [])))


def require_permission(permission: str):
    def dependency(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        if not has_permission(user, permission):
            raise HTTPException(status_code=403, detail="Keine Berechtigung für diese Aktion.")
        return user

    return dependency


def require_superadmin(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    if not is_superadmin(user):
        raise HTTPException(status_code=403, detail="Diese Aktion ist Superadmins vorbehalten.")
    return user


def breadcrumbs_for_path(path: str) -> list[dict[str, str]]:
    if path == "/":
        return []

    if path.startswith("/companies"):
        items = [{"label": "Stammdaten", "href": "/companies"}, {"label": "Unternehmen", "href": "/companies"}]
        if path == "/companies/new":
            items.append({"label": "Neu", "href": path})
        elif path.endswith("/edit"):
            company_path = path.rsplit("/", 1)[0]
            items.append({"label": "Detail", "href": company_path})
            items.append({"label": "Bearbeiten", "href": path})
        elif path != "/companies":
            items.append({"label": "Detail", "href": path})
        return items

    if path.startswith("/contracts"):
        items = [{"label": "Stammdaten", "href": "/companies"}, {"label": "Verträge", "href": "/contracts"}]
        if path == "/contracts/new":
            items.append({"label": "Neu", "href": path})
        elif path.endswith("/document"):
            contract_path = path.rsplit("/", 1)[0]
            items.append({"label": "Detail", "href": contract_path})
            items.append({"label": "Dokument", "href": path})
        elif path.endswith("/new"):
            parts = path.strip("/").split("/")
            contract_path = f"/contracts/{parts[1]}" if len(parts) > 1 else "/contracts"
            labels = {
                "licenses": "Lizenz hinzufügen",
                "services": "Dienstleistung hinzufügen",
                "variable-costs": "Kostensatz hinzufügen",
                "flat-fees": "Pauschale hinzufügen",
            }
            items.append({"label": "Detail", "href": contract_path})
            items.append({"label": labels.get(parts[2], "Neu") if len(parts) > 2 else "Neu", "href": path})
        elif path.endswith("/edit"):
            parts = path.strip("/").split("/")
            contract_path = f"/contracts/{parts[1]}" if len(parts) > 1 else "/contracts"
            items.append({"label": "Detail", "href": contract_path})
            items.append({"label": "Bearbeiten", "href": path})
        elif path != "/contracts":
            items.append({"label": "Detail", "href": path})
        return items

    if path.startswith("/licenses"):
        items = [{"label": "Stammdaten", "href": "/companies"}, {"label": "Lizenzen", "href": "/licenses"}]
        if path == "/licenses/new":
            items.append({"label": "Neu", "href": path})
        return items

    if path.startswith("/services"):
        items = [{"label": "Stammdaten", "href": "/companies"}, {"label": "Dienstleistungen", "href": "/services"}]
        if path == "/services/new":
            items.append({"label": "Neu", "href": path})
        return items

    if path.startswith("/flat-fees"):
        items = [{"label": "Stammdaten", "href": "/companies"}, {"label": "Pauschalen", "href": "/flat-fees"}]
        if path == "/flat-fees/new":
            items.append({"label": "Neu", "href": path})
        return items

    if path.startswith("/time-entries"):
        items = [{"label": "Stunden", "href": "/time-entries/new"}]
        if path == "/time-entries":
            items[0]["href"] = "/time-entries"
            items.append({"label": "Übersicht", "href": path})
        elif path == "/time-entries/new":
            items.append({"label": "Erfassen", "href": path})
        elif path.endswith("/edit"):
            items[0]["href"] = "/time-entries"
            items.append({"label": "Bearbeiten", "href": path})
        return items

    if path.startswith("/billing") or path.startswith("/invoices"):
        items = [{"label": "Abrechnung", "href": "/billing"}]
        if path.startswith("/invoices/") and path.endswith("/positions/edit"):
            invoice_path = path.rsplit("/", 2)[0]
            items.append({"label": "Rechnung", "href": invoice_path})
            items.append({"label": "Positionen bearbeiten", "href": path})
        elif path.startswith("/invoices/"):
            items.append({"label": "Rechnung", "href": path})
        return items

    if path.startswith("/analytics"):
        return [{"label": "Analytics", "href": "/analytics"}]

    if path.startswith("/catalog"):
        items = [{"label": "Verwaltung", "href": "/settings"}, {"label": "Katalog", "href": "/catalog"}]
        if "/types/" in path and path.endswith("/edit"):
            items.append({"label": "Katalogeintrag bearbeiten", "href": path})
        elif "/license-types/" in path and path.endswith("/edit"):
            items.append({"label": "Lizenzart bearbeiten", "href": path})
        elif "/service-types/" in path and path.endswith("/edit"):
            items.append({"label": "Dienstleistungsart bearbeiten", "href": path})
        elif "/flat-fee-types/" in path and path.endswith("/edit"):
            items.append({"label": "Pauschalart bearbeiten", "href": path})
        return items

    if path.startswith("/characteristics"):
        return [{"label": "Verwaltung", "href": "/settings"}, {"label": "Merkmale", "href": path}]

    if path.startswith("/users"):
        return [{"label": "Verwaltung", "href": "/settings"}, {"label": "Benutzer", "href": path}]

    if path.startswith("/api-keys"):
        items = [{"label": "Verwaltung", "href": "/settings"}, {"label": "API-Schlüssel", "href": "/api-keys"}]
        if path.endswith("/new"):
            items.append({"label": "Neu", "href": path})
        elif path.endswith(("/edit", "/update")):
            items.append({"label": "Bearbeiten", "href": path.replace("/update", "/edit")})
        return items

    if path.startswith("/settings"):
        return [{"label": "Verwaltung", "href": "/settings"}, {"label": "Einstellungen", "href": path}]

    if path == "/backups" or path.startswith("/backups/"):
        return [{"label": "Verwaltung", "href": "/settings"}, {"label": "Backups", "href": "/backups"}]

    if path.startswith("/notifications"):
        return [
            {"label": "Verwaltung", "href": "/settings"},
            {"label": "Benachrichtigungen", "href": path},
        ]

    return []


def back_url_for_path(path: str, user: dict[str, Any] | None) -> str:
    if path in {"/", "/login"}:
        return ""
    if path.startswith("/api-keys/"):
        return "/api-keys"
    if path == "/time-entries/new":
        return "/time-entries" if has_permission(user, "time.approve") else "/"
    if path.startswith("/time-entries/") and path.endswith("/edit"):
        return "/time-entries"
    if path.startswith("/invoices/") and path.endswith("/positions/edit"):
        return path.rsplit("/", 2)[0]
    if path.endswith("/document"):
        return path.rsplit("/", 1)[0]
    if path.startswith("/companies/") and path.endswith("/edit"):
        return path.rsplit("/", 1)[0]
    if path.startswith("/contracts/") and path.endswith("/edit"):
        parts = path.strip("/").split("/")
        section = parts[2] if len(parts) > 3 else None
        return contract_section_path(parts[1], section) if len(parts) > 1 else "/contracts"
    if path.startswith("/contracts/") and path.endswith("/new"):
        parts = path.strip("/").split("/")
        if len(parts) > 2:
            return contract_section_path(parts[1], parts[2])
    if path.startswith("/companies/") and path != "/companies/new":
        return "/companies"
    if path.startswith("/contracts/") and path != "/contracts/new":
        return "/contracts"
    if path.startswith("/catalog/license-types/"):
        return "/catalog"
    if path.startswith("/catalog/service-types/"):
        return "/catalog"
    if path.startswith("/catalog/flat-fee-types/"):
        return "/catalog"
    if path.startswith("/catalog/types/"):
        return "/catalog"
    parent_paths = {
        "/companies/new": "/companies",
        "/contracts/new": "/contracts",
        "/licenses": "/contracts",
        "/licenses/new": "/licenses",
        "/services": "/contracts",
        "/services/new": "/services",
        "/flat-fees": "/contracts",
        "/flat-fees/new": "/flat-fees",
        "/time-entries": "/",
        "/billing": "/",
        "/analytics": "/",
        "/catalog": "/",
        "/characteristics": "/",
        "/notifications": "/",
        "/settings": "/",
        "/backups": "/settings",
        "/users": "/",
    }
    return parent_paths.get(path, "/")


def billing_nav_group_count(user: dict[str, Any] | None) -> int:
    if not has_permission(user, "billing.create"):
        return 0
    try:
        groups = grouped_billing_lines(
            contract_options(),
            default_billing_start(),
            date.today(),
            True,
            True,
            True,
            True,
        )
    except Exception:
        logger.exception("Could not calculate billing navigation count.")
        return 0
    return len(groups)


def administration_navigation(user: dict[str, Any] | None, path: str) -> list[dict[str, Any]]:
    items = (
        ("Einstellungen", "/settings", "settings.manage"),
        ("Backups", "/backups", None),
        ("Katalog", "/catalog", "catalog.manage"),
        ("Merkmale", "/characteristics", "characteristics.manage"),
        ("Benutzer", "/users", "users.manage"),
        ("API-Schlüssel", "/api-keys", None),
        ("Benachrichtigungen", "/notifications", None),
    )
    return [
        {"label": label, "href": href, "active": path == href or path.startswith(href + "/")}
        for label, href, permission in items
        if (has_permission(user, permission) if permission else is_superadmin(user))
    ]


def render(
    request: Request,
    template_name: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
):
    user = get_current_user(request)
    path = request.url.path
    settings = app_settings()
    administration_items = administration_navigation(user, path)
    base_context = {
        "request": request,
        "user": user,
        "today": today_iso(),
        "settings": settings,
        "table_view": template_name.removesuffix(".html"),
        "rate_unit_label": "Tagessatz" if settings["billing_rate_unit"] == "day" else "Stundensatz",
        "work_unit_label": "Arbeitstage" if settings["billing_rate_unit"] == "day" else "Stunden",
        "hours_per_workday": hours_de(settings["workday_hours"]),
        "contract_item_statuses": CONTRACT_ITEM_STATUSES,
        "target_types": TARGET_TYPES,
        "data_types": DATA_TYPES,
        "billing_frequencies": BILLING_FREQUENCIES,
        "billing_strategies": BILLING_STRATEGIES,
        "vat_treatments": VAT_TREATMENTS,
        "discount_types": DISCOUNT_TYPES,
        "line_discount_units": LINE_DISCOUNT_UNITS,
        "flat_fee_kinds": FLAT_FEE_KINDS,
        "flat_fee_approval_statuses": FLAT_FEE_APPROVAL_STATUSES,
        "status_labels": STATUS_LABELS,
        "has_permission": lambda key: has_permission(user, key),
        "is_superadmin": is_superadmin(user),
        "billing_nav_count": (
            context["billing_nav_count"] if context and "billing_nav_count" in context else billing_nav_group_count(user)
        ),
        "breadcrumbs": breadcrumbs_for_path(path) if user else [],
        "back_url": back_url_for_path(path, user) if user else "",
        "administration_items": administration_items,
        "administration_active": any(item["active"] for item in administration_items),
    }
    if context:
        base_context.update(context)
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=base_context,
        status_code=status_code,
    )


def fetch_one(query: str, params: tuple[Any, ...], not_found: str):
    with database.connect() as connection:
        row = connection.execute(query, params).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=not_found)
    return row


def list_characteristics(target_type: str, target_id: int) -> list[dict[str, Any]]:
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT characteristic_definitions.id AS definition_id,
                   characteristic_definitions.name,
                   characteristic_definitions.key,
                   characteristic_definitions.data_type,
                   characteristic_definitions.is_standard,
                   COALESCE(characteristic_values.value_text, '') AS value_text
            FROM characteristic_definitions
            LEFT JOIN characteristic_values
                ON characteristic_values.definition_id = characteristic_definitions.id
               AND characteristic_values.target_type = characteristic_definitions.target_type
               AND characteristic_values.target_id = ?
            WHERE characteristic_definitions.target_type = ?
              AND (characteristic_values.id IS NOT NULL OR characteristic_definitions.is_standard = 1)
            ORDER BY characteristic_definitions.name
            """,
            (target_id, target_type),
        ).fetchall()
    return [dict(row) for row in rows]


def list_characteristics_for_targets(
    connection,
    target_type: str,
    target_ids: list[int],
) -> dict[int, list[dict[str, Any]]]:
    if not target_ids:
        return {}
    placeholders = ",".join("?" for _ in target_ids)
    rows = connection.execute(
        f"""
        SELECT characteristic_values.target_id,
               characteristic_definitions.id AS definition_id,
               characteristic_definitions.name,
               characteristic_definitions.key,
               characteristic_definitions.data_type,
               characteristic_values.value_text
        FROM characteristic_values
        JOIN characteristic_definitions
            ON characteristic_definitions.id = characteristic_values.definition_id
        WHERE characteristic_values.target_type = ?
          AND characteristic_values.target_id IN ({placeholders})
        ORDER BY characteristic_definitions.name
        """,
        (target_type, *target_ids),
    ).fetchall()
    grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["target_id"]].append(dict(row))
    return dict(grouped)


def list_characteristic_definitions(target_type: str) -> list[dict[str, Any]]:
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT *
            FROM characteristic_definitions
            WHERE target_type = ?
            ORDER BY name
            """,
            (target_type,),
        ).fetchall()
    return [dict(row) for row in rows]


def materialize_standard_characteristics(connection, target_type: str, target_id: int) -> None:
    timestamp = now_iso()
    definitions = connection.execute(
        """
        SELECT id
        FROM characteristic_definitions
        WHERE target_type = ? AND is_standard = 1
        """,
        (target_type,),
    ).fetchall()
    for definition in definitions:
        connection.execute(
            """
            INSERT OR IGNORE INTO characteristic_values (
                definition_id, target_type, target_id, value_text, updated_at
            )
            VALUES (?, ?, ?, '', ?)
            """,
            (definition["id"], target_type, target_id, timestamp),
        )


def materialize_standard_characteristic_for_existing(
    connection,
    definition_id: int,
    target_type: str,
) -> None:
    table_name = TARGET_TABLES[target_type]
    timestamp = now_iso()
    connection.execute(
        f"""
        INSERT OR IGNORE INTO characteristic_values (
            definition_id, target_type, target_id, value_text, updated_at
        )
        SELECT ?, ?, id, '', ?
        FROM {table_name}
        """,
        (definition_id, target_type, timestamp),
    )


def set_characteristic_value(
    target_type: str,
    target_id: int,
    definition_id: int,
    value_text: str,
) -> None:
    timestamp = now_iso()
    with database.connect() as connection:
        definition = connection.execute(
            """
            SELECT *
            FROM characteristic_definitions
            WHERE id = ? AND target_type = ?
            """,
            (definition_id, target_type),
        ).fetchone()
        if definition is None:
            raise HTTPException(status_code=400, detail="Charakteristik passt nicht zum Zielobjekt.")
        connection.execute(
            """
            INSERT INTO characteristic_values (
                definition_id, target_type, target_id, value_text, updated_at
            )
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(definition_id, target_type, target_id)
            DO UPDATE SET value_text = excluded.value_text, updated_at = excluded.updated_at
            """,
            (definition_id, target_type, target_id, value_text.strip(), timestamp),
        )


def company_options() -> list[dict[str, Any]]:
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT id, name, contact_name, contact_email, contact_phone,
                   billing_recipient_name, billing_recipient_email, billing_recipient_phone,
                   customer_supplier_number
            FROM companies
            ORDER BY name
            """
        ).fetchall()
    return [dict(row) for row in rows]


def company_contact_defaults(company_id: int | None) -> dict[str, Any] | None:
    if company_id is None:
        return None
    with database.connect() as connection:
        row = connection.execute(
            """
            SELECT id, name, contact_name, contact_email, contact_phone,
                   billing_recipient_name, billing_recipient_email, billing_recipient_phone
            FROM companies
            WHERE id = ?
            """,
            (company_id,),
        ).fetchone()
    return dict(row) if row else None


def apply_company_contact_defaults(values: dict[str, Any], company: dict[str, Any] | None) -> None:
    if not company:
        return
    for field in (
        "contact_name",
        "contact_email",
        "contact_phone",
        "billing_recipient_name",
        "billing_recipient_email",
        "billing_recipient_phone",
    ):
        if not str(values.get(field) or "").strip():
            values[field] = company.get(field) or ""


def contract_options() -> list[dict[str, Any]]:
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT contracts.id, contracts.contract_number, contracts.title, companies.name AS company_name,
                   contracts.start_date, contracts.service_billing_frequency, contracts.currency
            FROM contracts
            JOIN companies ON companies.id = contracts.company_id
            ORDER BY companies.name, contracts.title
            """
        ).fetchall()
    return [dict(row) for row in rows]


def notification_severity_for_due_date(due_date: date) -> str:
    days_remaining = (due_date - date.today()).days
    if days_remaining < 0:
        return "overdue"
    if days_remaining <= 30:
        return "reminder"
    return "open"


def notification_timing_text(due_date: date) -> str:
    days_remaining = (due_date - date.today()).days
    if days_remaining < 0:
        return f"seit {abs(days_remaining)} Tag(en) abgelaufen"
    if days_remaining == 0:
        return "endet heute"
    return f"in {days_remaining} Tag(en)"


def sync_contract_end_notifications() -> None:
    settings = app_settings()
    threshold = settings["contract_end_notification_days"]
    window_end = date.today() + timedelta(days=threshold)
    timestamp = now_iso()
    with database.connect() as connection:
        contracts = connection.execute(
            """
            SELECT contracts.id, contracts.contract_number, contracts.title, contracts.end_date,
                   companies.name AS company_name
            FROM contracts
            JOIN companies ON companies.id = contracts.company_id
            WHERE contracts.end_date IS NOT NULL
              AND contracts.end_date != ''
              AND contracts.end_date <= ?
              AND contracts.status != 'ended'
            ORDER BY contracts.end_date ASC, contracts.contract_number
            """,
            (window_end.isoformat(),),
        ).fetchall()
        for contract in contracts:
            due_date = parse_iso_date(contract["end_date"])
            if due_date is None:
                continue
            event_key = f"contract_end:{contract['id']}:{due_date.isoformat()}"
            title = f"Vertragsende: {contract['contract_number']}"
            timing = notification_timing_text(due_date)
            message = (
                f"{contract['company_name']} - {contract['title']} endet am {date_de(due_date)} "
                f"({timing})."
            )
            severity = notification_severity_for_due_date(due_date)
            connection.execute(
                """
                INSERT INTO notifications (
                    event_key, notification_type, target_type, target_id, severity,
                    title, message, due_date, created_at, updated_at
                )
                VALUES (?, 'contract_end', 'contract', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_key)
                DO UPDATE SET severity = excluded.severity,
                              title = excluded.title,
                              message = excluded.message,
                              due_date = excluded.due_date,
                              updated_at = excluded.updated_at
                """,
                (
                    event_key,
                    contract["id"],
                    severity,
                    title,
                    message,
                    due_date.isoformat(),
                    timestamp,
                    timestamp,
                ),
            )


def enrich_notification_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    enriched = []
    for row in rows:
        item = dict(row)
        due_date = parse_iso_date(item.get("due_date"))
        item["timing_text"] = notification_timing_text(due_date) if due_date else "-"
        item["severity_label"] = {
            "overdue": "Überfällig",
            "reminder": "Bald fällig",
            "open": "Hinweis",
        }.get(item.get("severity"), "Hinweis")
        enriched.append(item)
    return enriched


def notification_panel_data(user: dict[str, Any] | None) -> dict[str, Any]:
    if not has_permission(user, "contracts.view"):
        return {"open": [], "acknowledged": []}
    sync_contract_end_notifications()
    settings = app_settings()
    window_end = (date.today() + timedelta(days=settings["contract_end_notification_days"])).isoformat()
    with database.connect() as connection:
        open_rows = [
            dict(row)
            for row in connection.execute(
                """
                SELECT notifications.*, contracts.contract_number, contracts.title AS contract_title,
                       companies.name AS company_name,
                       users.full_name AS acknowledged_by_name
                FROM notifications
                JOIN contracts
                    ON notifications.target_type = 'contract'
                   AND notifications.target_id = contracts.id
                JOIN companies ON companies.id = contracts.company_id
                LEFT JOIN users ON users.id = notifications.acknowledged_by
                WHERE notifications.notification_type = 'contract_end'
                  AND notifications.acknowledged_at IS NULL
                  AND contracts.status != 'ended'
                  AND contracts.end_date = notifications.due_date
                  AND notifications.due_date <= ?
                ORDER BY notifications.due_date ASC, notifications.id ASC
                """,
                (window_end,),
            ).fetchall()
        ]
        acknowledged_rows = [
            dict(row)
            for row in connection.execute(
                """
                SELECT notifications.*, contracts.contract_number, contracts.title AS contract_title,
                       companies.name AS company_name,
                       users.full_name AS acknowledged_by_name
                FROM notifications
                JOIN contracts
                    ON notifications.target_type = 'contract'
                   AND notifications.target_id = contracts.id
                JOIN companies ON companies.id = contracts.company_id
                LEFT JOIN users ON users.id = notifications.acknowledged_by
                WHERE notifications.notification_type = 'contract_end'
                  AND notifications.acknowledged_at IS NOT NULL
                ORDER BY notifications.acknowledged_at DESC, notifications.id DESC
                LIMIT 8
                """
            ).fetchall()
        ]
    return {
        "open": enrich_notification_rows(open_rows),
        "acknowledged": enrich_notification_rows(acknowledged_rows),
    }


def notifications_table_data() -> dict[str, Any]:
    sync_contract_end_notifications()
    with database.connect() as connection:
        rows = [
            dict(row)
            for row in connection.execute(
                """
                SELECT notifications.*, contracts.contract_number, contracts.title AS contract_title,
                       companies.name AS company_name,
                       users.full_name AS acknowledged_by_name
                FROM notifications
                LEFT JOIN contracts
                    ON notifications.target_type = 'contract'
                   AND notifications.target_id = contracts.id
                LEFT JOIN companies ON companies.id = contracts.company_id
                LEFT JOIN users ON users.id = notifications.acknowledged_by
                ORDER BY CASE WHEN notifications.acknowledged_at IS NULL THEN 0 ELSE 1 END,
                         notifications.due_date ASC,
                         notifications.updated_at DESC,
                         notifications.id DESC
                """
            ).fetchall()
        ]
    enriched = enrich_notification_rows(rows)
    return {
        "notifications": enriched,
        "open_count": sum(1 for item in enriched if not item.get("acknowledged_at")),
        "acknowledged_count": sum(1 for item in enriched if item.get("acknowledged_at")),
    }


def service_options(include_service_id: int | None = None) -> list[dict[str, Any]]:
    with database.connect() as connection:
        params: tuple[Any, ...] = ()
        status_filter = "services.status = 'active'"
        if include_service_id is not None:
            status_filter = "(services.status = 'active' OR services.id = ?)"
            params = (include_service_id,)
        rows = connection.execute(
            f"""
            SELECT services.id, services.contract_id, services.name, services.notes,
                   contracts.contract_number, companies.name AS company_name
            FROM services
            JOIN contracts ON contracts.id = services.contract_id
            JOIN companies ON companies.id = contracts.company_id
            WHERE {status_filter}
            ORDER BY companies.name, contracts.contract_number, services.name
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def license_type_options() -> list[dict[str, Any]]:
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT *
            FROM license_types
            WHERE active = 1
            ORDER BY name
            """
        ).fetchall()
    return [dict(row) for row in rows]


def service_type_options() -> list[dict[str, Any]]:
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT *
            FROM service_types
            WHERE active = 1
            ORDER BY name
            """
        ).fetchall()
    return [dict(row) for row in rows]


def flat_fee_type_options() -> list[dict[str, Any]]:
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT *
            FROM flat_fee_types
            WHERE active = 1
            ORDER BY name
            """
        ).fetchall()
    return [dict(row) for row in rows]


def bookable_work_item_options(
    include_service_id: int | None = None,
    include_flat_fee_id: int | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for service in service_options(include_service_id):
        item = dict(service)
        item.update({"key": f"service:{item['id']}", "kind": "service", "label": "Dienstleistung"})
        items.append(item)

    status_filter = "flat_fees.status = 'active' AND flat_fees.fee_kind != 'travel_cost'"
    params: tuple[Any, ...] = ()
    if include_flat_fee_id is not None:
        status_filter = "(flat_fees.status = 'active' OR flat_fees.id = ?) AND flat_fees.fee_kind != 'travel_cost'"
        params = (include_flat_fee_id,)
    with database.connect() as connection:
        rows = connection.execute(
            f"""
            SELECT flat_fees.id, flat_fees.contract_id, flat_fees.name, flat_fees.notes,
                   contracts.contract_number, companies.name AS company_name
            FROM flat_fees
            JOIN contracts ON contracts.id = flat_fees.contract_id
            JOIN companies ON companies.id = contracts.company_id
            WHERE {status_filter}
            ORDER BY companies.name, contracts.contract_number, flat_fees.name
            """,
            params,
        ).fetchall()
    for flat_fee in rows:
        item = dict(flat_fee)
        item.update({"key": f"flat_fee:{item['id']}", "kind": "flat_fee", "label": "Pauschale"})
        items.append(item)
    return items


def parse_work_item_key(value: str) -> tuple[str, int]:
    kind, _, raw_id = (value or "").partition(":")
    if kind not in {"service", "flat_fee"} or not raw_id:
        raise ValueError("Bitte eine Dienstleistung oder Pauschale auswählen.")
    try:
        item_id = int(raw_id)
    except ValueError as exc:
        raise ValueError("Bitte eine gültige Leistung auswählen.") from exc
    return kind, item_id


def empty_service_volume_summary() -> dict[str, Any]:
    return {
        "approved_unbilled_hours": 0,
        "approved_unbilled_cents": 0,
        "submitted_unbilled_hours": 0,
        "submitted_unbilled_cents": 0,
        "total_unbilled_hours": 0,
        "total_unbilled_cents": 0,
    }


def service_volume_summaries(connection, contract_id: int | None = None) -> dict[int, dict[str, Any]]:
    contract_filter = ""
    params: tuple[Any, ...] = ()
    if contract_id is not None:
        contract_filter = "AND service_time_entries.contract_id = ?"
        params = (contract_id,)

    rows = connection.execute(
        f"""
        WITH grouped_entries AS (
            SELECT service_time_entries.contract_id,
                   service_time_entries.service_id,
                   service_time_entries.status,
                   SUM(service_time_entries.hours) AS hours,
                   services.hourly_rate_cents
            FROM service_time_entries
            JOIN services ON services.id = service_time_entries.service_id
            WHERE service_time_entries.invoice_id IS NULL
              AND service_time_entries.status IN ('approved', 'submitted')
              AND NOT EXISTS (
                  SELECT 1
                  FROM invoice_time_entries
                  WHERE invoice_time_entries.time_entry_id = service_time_entries.id
              )
              {contract_filter}
            GROUP BY service_time_entries.contract_id,
                     service_time_entries.service_id,
                     service_time_entries.status,
                     services.hourly_rate_cents
        )
        SELECT contract_id,
               COALESCE(SUM(CASE WHEN status = 'approved' THEN hours ELSE 0 END), 0)
                   AS approved_unbilled_hours,
               CAST(COALESCE(SUM(
                   CASE WHEN status = 'approved' THEN ROUND(hours * hourly_rate_cents) ELSE 0 END
               ), 0) AS INTEGER) AS approved_unbilled_cents,
               COALESCE(SUM(CASE WHEN status = 'submitted' THEN hours ELSE 0 END), 0)
                   AS submitted_unbilled_hours,
               CAST(COALESCE(SUM(
                   CASE WHEN status = 'submitted' THEN ROUND(hours * hourly_rate_cents) ELSE 0 END
               ), 0) AS INTEGER) AS submitted_unbilled_cents,
               COALESCE(SUM(hours), 0) AS total_unbilled_hours,
               CAST(COALESCE(SUM(ROUND(hours * hourly_rate_cents)), 0) AS INTEGER)
                   AS total_unbilled_cents
        FROM grouped_entries
        GROUP BY contract_id
        """,
        params,
    ).fetchall()
    return {row["contract_id"]: dict(row) for row in rows}


def contracted_service_summaries(connection) -> dict[int, dict[str, Any]]:
    rows = connection.execute(
        """
        WITH service_usage AS (
            SELECT services.id,
                   services.contract_id,
                   COALESCE(services.contracted_hours, 0) AS contracted_hours,
                   services.hourly_rate_cents,
                   COALESCE(SUM(service_time_entries.hours), 0) AS booked_hours
            FROM services
            LEFT JOIN service_time_entries ON service_time_entries.service_id = services.id
            WHERE services.status = 'active'
            GROUP BY services.id
        )
        SELECT contract_id,
               COALESCE(SUM(contracted_hours), 0) AS contracted_service_hours,
               CAST(COALESCE(SUM(
                   ROUND(contracted_hours * hourly_rate_cents)
               ), 0) AS INTEGER) AS contracted_service_cents,
               COALESCE(SUM(
                   CASE
                       WHEN contracted_hours > booked_hours THEN contracted_hours - booked_hours
                       ELSE 0
                   END
               ), 0) AS free_service_hours,
               CAST(COALESCE(SUM(
                   CASE
                       WHEN contracted_hours > booked_hours THEN ROUND((contracted_hours - booked_hours) * hourly_rate_cents)
                       ELSE 0
                   END
               ), 0) AS INTEGER) AS free_service_cents
        FROM service_usage
        GROUP BY contract_id
        """
    ).fetchall()
    return {row["contract_id"]: dict(row) for row in rows}


def default_billing_start() -> date:
    with database.connect() as connection:
        row = connection.execute(
            """
            SELECT MIN(start_value) AS start_value
            FROM (
                SELECT MIN(start_date) AS start_value
                FROM contracts
                UNION ALL
                SELECT MIN(COALESCE(service_time_entries.start_date, service_time_entries.work_date)) AS start_value
                FROM service_time_entries
                WHERE service_time_entries.status = 'approved'
                  AND service_time_entries.invoice_id IS NULL
                  AND NOT EXISTS (
                      SELECT 1
                      FROM invoice_time_entries
                      WHERE invoice_time_entries.time_entry_id = service_time_entries.id
                  )
                UNION ALL
                SELECT MIN(start_date) AS start_value
                FROM variable_costs
                WHERE status = 'active'
                UNION ALL
                SELECT MIN(start_date) AS start_value
                FROM flat_fees
                WHERE status = 'active'
            )
            WHERE start_value IS NOT NULL
            """
        ).fetchone()
    parsed = parse_iso_date(row["start_value"]) if row and row["start_value"] else None
    fallback = date(date.today().year, 1, 1)
    if parsed is None or parsed > date.today():
        return fallback
    return parsed


def fetch_contract_bundle(contract_id: int) -> dict[str, Any]:
    with database.connect() as connection:
        contract = connection.execute(
            """
            SELECT contracts.*, companies.name AS company_name, companies.id AS company_id
            FROM contracts
            JOIN companies ON companies.id = contracts.company_id
            WHERE contracts.id = ?
            """,
            (contract_id,),
        ).fetchone()
        if contract is None:
            raise HTTPException(status_code=404, detail="Vertrag nicht gefunden.")
        contract_values = dict(contract)

        licenses = connection.execute(
            """
            SELECT licenses.*, license_types.datev_account, license_types.description AS type_description
            FROM licenses
            LEFT JOIN license_types ON license_types.id = licenses.license_type_id
            WHERE licenses.contract_id = ?
            ORDER BY licenses.name
            """,
            (contract_id,),
        ).fetchall()
        license_items = [dict(row) for row in licenses]
        license_characteristics = list_characteristics_for_targets(
            connection,
            "license",
            [item["id"] for item in license_items],
        )
        for item in license_items:
            item["characteristics"] = license_characteristics.get(item["id"], [])
            enrich_license_price_fields(item, contract_values)
            item["billing_summary"] = license_billing_strategy_summary(item)

        services = connection.execute(
            """
            SELECT services.*, service_types.datev_account, service_types.description AS type_description
            FROM services
            LEFT JOIN service_types ON service_types.id = services.service_type_id
            WHERE services.contract_id = ?
            ORDER BY services.name
            """,
            (contract_id,),
        ).fetchall()
        service_items = [dict(row) for row in services]
        settings = app_settings()
        service_characteristics = list_characteristics_for_targets(
            connection,
            "service",
            [item["id"] for item in service_items],
        )
        for item in service_items:
            item["characteristics"] = service_characteristics.get(item["id"], [])
            item["contracted_days"] = None
            if item.get("contracted_hours") is not None:
                item["contracted_days"] = (
                    Decimal(str(item["contracted_hours"])) / settings["workday_hours"]
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        variable_costs = connection.execute(
            """
            SELECT *
            FROM variable_costs
            WHERE contract_id = ?
            ORDER BY name
            """,
            (contract_id,),
        ).fetchall()

        flat_fees = connection.execute(
            """
            SELECT flat_fees.*, flat_fee_types.datev_account,
                   flat_fee_types.description AS type_description
            FROM flat_fees
            LEFT JOIN flat_fee_types ON flat_fee_types.id = flat_fees.flat_fee_type_id
            WHERE flat_fees.contract_id = ?
            ORDER BY flat_fees.name
            """,
            (contract_id,),
        ).fetchall()
        flat_fee_items = [dict(row) for row in flat_fees]
        flat_fee_characteristics = list_characteristics_for_targets(
            connection,
            "flat_fee",
            [item["id"] for item in flat_fee_items],
        )
        for item in flat_fee_items:
            item["characteristics"] = flat_fee_characteristics.get(item["id"], [])

        time_entries = connection.execute(
            """
            SELECT service_time_entries.*,
                   COALESCE(services.name, flat_fees.name) AS service_name,
                   CASE
                       WHEN service_time_entries.flat_fee_id IS NULL THEN 'Dienstleistung'
                       ELSE 'Pauschale'
                   END AS work_item_type,
                   COALESCE(NULLIF(service_time_entries.booking_name, ''), users.full_name, '-') AS user_name
            FROM service_time_entries
            LEFT JOIN services ON services.id = service_time_entries.service_id
            LEFT JOIN flat_fees ON flat_fees.id = service_time_entries.flat_fee_id
            LEFT JOIN users ON users.id = service_time_entries.user_id
            WHERE service_time_entries.contract_id = ?
            ORDER BY COALESCE(service_time_entries.start_date, service_time_entries.work_date) DESC,
                     service_time_entries.id DESC
            LIMIT 10
            """,
            (contract_id,),
        ).fetchall()
        invoices = connection.execute(
            """
            SELECT *
            FROM invoices
            WHERE contract_id = ?
              AND status = 'finalized'
            ORDER BY period_start DESC, id DESC
            """,
            (contract_id,),
        ).fetchall()
        contract_dependency_count = connection.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM licenses WHERE contract_id = ?)
                + (SELECT COUNT(*) FROM services WHERE contract_id = ?)
                + (SELECT COUNT(*) FROM variable_costs WHERE contract_id = ?)
                + (SELECT COUNT(*) FROM flat_fees WHERE contract_id = ?)
                + (SELECT COUNT(*) FROM service_time_entries WHERE contract_id = ?)
                + (SELECT COUNT(*) FROM invoices WHERE contract_id = ?)
            """,
            (contract_id, contract_id, contract_id, contract_id, contract_id, contract_id),
        ).fetchone()[0]
        service_volume = service_volume_summaries(connection, contract_id).get(
            contract_id,
            empty_service_volume_summary(),
        )

    contract_dict = dict(contract)
    apply_company_contact_defaults(contract_dict, company_contact_defaults(contract_dict.get("company_id")))
    contract_dict["document_url"] = f"/contracts/{contract_id}/document" if contract["stored_filename"] else None
    return {
        "contract": contract_dict,
        "licenses": license_items,
        "services": service_items,
        "variable_costs": [dict(row) for row in variable_costs],
        "flat_fees": flat_fee_items,
        "time_entries": [dict(row) for row in time_entries],
        "invoices": [dict(row) for row in invoices],
        "contract_can_delete": contract_dependency_count == 0,
        "service_volume": service_volume,
        "characteristics": list_characteristics("contract", contract_id),
        "characteristic_definitions": list_characteristic_definitions("contract"),
        "license_types": license_type_options(),
        "service_types": service_type_options(),
        "flat_fee_types": flat_fee_type_options(),
    }


def parse_license_end(value: str | None, start: date) -> date | None:
    if not value:
        return None
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
        month = date.fromisoformat(value + "-01")
        end = month.replace(day=calendar.monthrange(month.year, month.month)[1])
    else:
        end = date.fromisoformat(value)
        if end.day != calendar.monthrange(end.year, end.month)[1]:
            raise ValueError("Das Lizenzende muss der letzte Tag eines Monats sein.")
    if end < start:
        raise ValueError("Enddatum darf nicht vor dem Startdatum liegen.")
    return end


def months_inclusive(start: date, end: date) -> int:
    return (end.year - start.year) * 12 + end.month - start.month + 1


def license_month_amount(annual_cents: int, quantity: float, months: int, offset: int = 0) -> int:
    # Round cumulative instalments so twelve monthly charges add up to the annual price.
    total = Decimal(annual_cents) * Decimal(str(quantity))
    return cents_from_decimal(total * (offset + months) / 12) - cents_from_decimal(total * offset / 12)


def license_billing_lines(contract: dict[str, Any], period_start: date, period_end: date) -> list[dict[str, Any]]:
    contract_start = parse_iso_date(contract["start_date"]) or period_start
    contract_end = parse_iso_date(contract["end_date"]) or date(9999, 12, 31)
    lead_days = app_settings()["license_billable_lead_days"]
    billable_window_end = period_end + timedelta(days=lead_days)
    if contract_end < period_start or contract_start > billable_window_end:
        return []

    with database.connect() as connection:
        licenses = connection.execute(
            """
            SELECT licenses.*, license_types.datev_account
            FROM licenses
            JOIN license_types ON license_types.id = licenses.license_type_id
            WHERE licenses.contract_id = ? AND licenses.status = 'active'
            ORDER BY licenses.name
            """,
            (contract["id"],),
        ).fetchall()
        reserved_keys = {
            row["billing_key"]
            for row in connection.execute(
                """
                SELECT billing_key
                FROM invoice_line_items
                WHERE item_type = 'license'
                  AND billing_key IS NOT NULL
                  AND billing_key != ''
                """
            ).fetchall()
        }

    lines: list[dict[str, Any]] = []

    def append_license_period_lines(
        license_row,
        frequency_key: str,
        anchor_start: date,
        segment_start: date,
        segment_end: date,
        once_key_suffix: str,
    ) -> None:
        if segment_start > segment_end:
            return

        if frequency_key not in BILLING_FREQUENCIES:
            frequency_key = contract["license_billing_frequency"]
        frequency = BILLING_FREQUENCIES[frequency_key]

        if frequency_key == "once":
            billable_from = segment_start - timedelta(days=lead_days)
            if segment_end < period_start or billable_from > period_end:
                return
            billing_key = f"license:{license_row['id']}:{once_key_suffix}"
            if billing_key in reserved_keys:
                return
            current_annual_amount_cents = license_current_annual_amount_cents(
                license_row,
                contract,
                min(segment_end, max(anchor_start, segment_start)),
            )
            amount_cents = license_month_amount(
                current_annual_amount_cents, license_row["quantity"], min(12, months_inclusive(segment_start, segment_end))
            )
            if amount_cents <= 0:
                return
            line_end = segment_end if segment_end.year < 9999 else segment_start
            lines.append(
                {
                    "item_type": "license",
                    "source_id": license_row["id"],
                    "datev_account": license_row["datev_account"],
                    "billing_key": billing_key,
                    "selection_key": billing_key,
                    "description": billing_position_description(
                        license_row["name"],
                        license_row["notes"],
                        f"{frequency['label']} ab {date_de(segment_start)}",
                    ),
                    "quantity_text": f"{quantity_de(license_row['quantity'])} Lizenz(en)",
                    "amount_cents": amount_cents,
                    "period_start": segment_start,
                    "period_end": line_end,
                    "time_entry_ids": [],
                }
            )
            return

        months_per_period = frequency["months"]
        # Keep the original reservation keys, including legacy day-of-month anchors.
        key_start = anchor_start
        month_start = anchor_start.replace(day=1)
        while month_start <= min(billable_window_end, segment_end):
            next_month = add_months(month_start, months_per_period)
            next_key_start = add_months(key_start, months_per_period)
            key_end = next_key_start - timedelta(days=1)
            billing_key = f"license:{license_row['id']}:{key_start.isoformat()}:{key_end.isoformat()}"
            overlap_start = max(month_start, segment_start)
            overlap_end = min(next_month - timedelta(days=1), segment_end)
            if (overlap_start <= overlap_end and overlap_end >= period_start
                    and overlap_start <= billable_window_end and billing_key not in reserved_keys):
                # Apply the anniversary price for the licence year containing this instalment.
                license_start = parse_iso_date(license_row["start_date"]) or anchor_start
                offset = months_inclusive(license_start, overlap_start) - 1
                anniversary = add_months(license_start, (offset // 12) * 12)
                annual_cents = license_current_annual_amount_cents(
                    license_row, contract, min(anniversary, overlap_end)
                )
                months = months_inclusive(overlap_start, overlap_end)
                amount_cents = license_month_amount(
                    annual_cents, license_row["quantity"], months, offset % 12
                )
                if amount_cents > 0:
                    lines.append(
                        {
                            "item_type": "license",
                            "source_id": license_row["id"],
                            "datev_account": license_row["datev_account"],
                            "billing_key": billing_key,
                            "selection_key": billing_key,
                            "description": billing_position_description(
                                license_row["name"],
                                license_row["notes"],
                                f"{frequency['label']} {date_de(overlap_start)} bis {date_de(overlap_end)}",
                            ),
                            "quantity_text": f"{quantity_de(license_row['quantity'])} Lizenz(en)",
                            "amount_cents": amount_cents,
                            "period_start": overlap_start,
                            "period_end": overlap_end,
                            "time_entry_ids": [],
                        }
                    )
            month_start = next_month
            key_start = next_key_start

    for license_row in licenses:
        license_start = parse_iso_date(license_row["start_date"]) or contract_start
        license_end = parse_iso_date(license_row["end_date"]) or contract_end
        effective_start = max(license_start, contract_start)
        effective_end = min(license_end, contract_end)
        if effective_start > effective_end:
            continue

        strategy, base_frequency, first_year_frequency, renewal_frequency = normalize_license_billing_config(
            license_row["billing_strategy"],
            license_row["billing_frequency"],
            license_row["first_year_billing_frequency"],
            license_row["renewal_billing_frequency"],
            contract["license_billing_frequency"],
        )
        if strategy == "first_year_then_renewal":
            renewal_start = add_months(license_start, 12)
            first_year_end = renewal_start.replace(day=1) - timedelta(days=1)
            key_end = renewal_start - timedelta(days=1)
            append_license_period_lines(
                license_row,
                first_year_frequency,
                license_start,
                effective_start,
                min(first_year_end, effective_end),
                f"first-year-once:{license_start.isoformat()}:{key_end.isoformat()}",
            )
            append_license_period_lines(
                license_row,
                renewal_frequency,
                renewal_start,
                max(renewal_start.replace(day=1), effective_start),
                effective_end,
                f"renewal-once:{renewal_start.isoformat()}:{effective_end.isoformat()}",
            )
        else:
            append_license_period_lines(
                license_row,
                base_frequency,
                license_start,
                effective_start,
                effective_end,
                "once",
            )

    return lines


def variable_cost_billing_lines(contract: dict[str, Any], period_start: date, period_end: date) -> list[dict[str, Any]]:
    contract_start = parse_iso_date(contract["start_date"]) or period_start
    contract_end = parse_iso_date(contract["end_date"]) or date(9999, 12, 31)
    if contract_end < period_start or contract_start > period_end:
        return []

    with database.connect() as connection:
        variable_costs = connection.execute(
            """
            SELECT *
            FROM variable_costs
            WHERE contract_id = ? AND status = 'active'
            ORDER BY name
            """,
            (contract["id"],),
        ).fetchall()
        reserved_keys = {
            row["billing_key"]
            for row in connection.execute(
                """
                SELECT billing_key
                FROM invoice_line_items
                WHERE item_type = 'variable_cost'
                  AND billing_key IS NOT NULL
                  AND billing_key != ''
                """
            ).fetchall()
        }

    lines: list[dict[str, Any]] = []
    for row in variable_costs:
        frequency_key = row["billing_frequency"] or contract["variable_billing_frequency"]
        if frequency_key not in BILLING_FREQUENCIES:
            frequency_key = contract["variable_billing_frequency"]
        frequency = BILLING_FREQUENCIES[frequency_key]
        cost_start = parse_iso_date(row["start_date"]) or contract_start
        cost_end = parse_iso_date(row["end_date"]) or contract_end

        if frequency_key == "once":
            if cost_end < period_start or cost_start > period_end:
                continue
            billing_key = f"variable:{row['id']}:once"
            if billing_key in reserved_keys:
                continue
            amount_cents = cents_from_decimal(Decimal(row["rate_cents"]) * Decimal(str(row["quantity"])))
            if amount_cents <= 0:
                continue
            line_start = max(cost_start, contract_start)
            line_end = min(cost_end, contract_end)
            if line_end.year >= 9999:
                line_end = line_start
            lines.append(
                {
                    "item_type": "variable_cost",
                    "source_id": row["id"],
                    "datev_account": row["datev_account"],
                    "billing_key": billing_key,
                    "selection_key": billing_key,
                    "description": billing_position_description(
                        row["name"],
                        row["description"],
                        f"{frequency['label']} ab {date_de(line_start)}",
                    ),
                    "quantity_text": f"{hours_de(row['quantity'])} {row['unit']}",
                    "amount_cents": amount_cents,
                    "period_start": line_start,
                    "period_end": line_end,
                    "time_entry_ids": [],
                }
            )
            continue

        months_per_period = frequency["months"]
        interval_start = contract_start
        while interval_start <= period_end:
            interval_end = add_months(interval_start, months_per_period) - timedelta(days=1)
            if interval_end >= period_start and interval_start <= period_end:
                overlap_start = max(interval_start, cost_start, contract_start, period_start)
                overlap_end = min(interval_end, cost_end, contract_end, period_end)
                if overlap_start <= overlap_end:
                    billing_key = f"variable:{row['id']}:{interval_start.isoformat()}:{interval_end.isoformat()}"
                    if billing_key not in reserved_keys:
                        interval_days = Decimal((interval_end - interval_start).days + 1)
                        overlap_days = Decimal((overlap_end - overlap_start).days + 1)
                        amount_cents = cents_from_decimal(
                            Decimal(row["rate_cents"]) * Decimal(str(row["quantity"])) * overlap_days / interval_days
                        )
                        if amount_cents > 0:
                            lines.append(
                                {
                                    "item_type": "variable_cost",
                                    "source_id": row["id"],
                                    "datev_account": row["datev_account"],
                                    "billing_key": billing_key,
                                    "selection_key": billing_key,
                                    "description": billing_position_description(
                                        row["name"],
                                        row["description"],
                                        f"{frequency['label']} {date_de(overlap_start)} bis {date_de(overlap_end)}",
                                    ),
                                    "quantity_text": f"{hours_de(row['quantity'])} {row['unit']}",
                                    "amount_cents": amount_cents,
                                    "period_start": overlap_start,
                                    "period_end": overlap_end,
                                    "time_entry_ids": [],
                                }
                            )
            interval_start = add_months(interval_start, months_per_period)

    return lines


def flat_fee_billing_lines(contract: dict[str, Any], period_start: date, period_end: date) -> list[dict[str, Any]]:
    contract_start = parse_iso_date(contract["start_date"]) or period_start
    contract_end = parse_iso_date(contract["end_date"]) or date(9999, 12, 31)
    if contract_end < period_start or contract_start > period_end:
        return []

    with database.connect() as connection:
        flat_fees = connection.execute(
            """
            SELECT flat_fees.*, flat_fee_types.datev_account
            FROM flat_fees
            JOIN flat_fee_types ON flat_fee_types.id = flat_fees.flat_fee_type_id
            WHERE flat_fees.contract_id = ? AND flat_fees.status = 'active'
            ORDER BY flat_fees.name
            """,
            (contract["id"],),
        ).fetchall()
        reserved_keys = {
            row["billing_key"]
            for row in connection.execute(
                """
                SELECT billing_key
                FROM invoice_line_items
                WHERE item_type = 'flat_fee'
                  AND billing_key IS NOT NULL
                  AND billing_key != ''
                """
            ).fetchall()
        }

    lines: list[dict[str, Any]] = []
    for row in flat_fees:
        if (row["fee_kind"] or "work_package") == "travel_cost":
            continue
        is_success_bonus = (row["fee_kind"] or "work_package") == "success_bonus"
        if is_success_bonus and row["approval_status"] != "approved":
            continue
        frequency_key = row["billing_frequency"] or "once"
        if is_success_bonus:
            frequency_key = "once"
        if frequency_key not in BILLING_FREQUENCIES:
            frequency_key = "once"
        frequency = BILLING_FREQUENCIES[frequency_key]
        fee_start = (
            parse_iso_date(row["success_date"])
            or parse_iso_date(row["expected_success_date"])
            or parse_iso_date(row["start_date"])
            or contract_start
        )
        fee_end = parse_iso_date(row["end_date"]) or contract_end
        if is_success_bonus:
            fee_end = fee_start
        description_prefix = "Erfolgsbonus" if is_success_bonus else "Pauschale"
        success_suffix = ""
        if is_success_bonus and row["success_condition"]:
            success_suffix = f"Erfolgsbedingung: {row['success_condition']}"

        if frequency_key == "once":
            if fee_end < period_start or fee_start > period_end:
                continue
            billing_key = f"flat_fee:{row['id']}:once"
            if billing_key in reserved_keys:
                continue
            amount_cents = int(row["amount_cents"] or 0)
            if amount_cents <= 0:
                continue
            line_start = max(fee_start, contract_start)
            line_end = min(fee_end, contract_end)
            if line_end.year >= 9999:
                line_end = line_start
            lines.append(
                {
                    "item_type": "flat_fee",
                    "source_id": row["id"],
                    "datev_account": row["datev_account"],
                    "billing_key": billing_key,
                    "selection_key": billing_key,
                    "description": billing_position_description(
                        f"{description_prefix}: {row['name']}",
                        row["notes"],
                        success_suffix,
                        f"{frequency['label']} ab {date_de(line_start)}",
                    ),
                    "quantity_text": "1 Pauschale",
                    "amount_cents": amount_cents,
                    "period_start": line_start,
                    "period_end": line_end,
                    "time_entry_ids": [],
                }
            )
            continue

        months_per_period = frequency["months"]
        interval_start = contract_start
        while interval_start <= period_end:
            interval_end = add_months(interval_start, months_per_period) - timedelta(days=1)
            if interval_end >= period_start and interval_start <= period_end:
                overlap_start = max(interval_start, fee_start, contract_start, period_start)
                overlap_end = min(interval_end, fee_end, contract_end, period_end)
                if overlap_start <= overlap_end:
                    billing_key = f"flat_fee:{row['id']}:{interval_start.isoformat()}:{interval_end.isoformat()}"
                    if billing_key not in reserved_keys:
                        interval_days = Decimal((interval_end - interval_start).days + 1)
                        overlap_days = Decimal((overlap_end - overlap_start).days + 1)
                        amount_cents = cents_from_decimal(
                            Decimal(row["amount_cents"]) * overlap_days / interval_days
                        )
                        if amount_cents > 0:
                            lines.append(
                                {
                                    "item_type": "flat_fee",
                                    "source_id": row["id"],
                                    "datev_account": row["datev_account"],
                                    "billing_key": billing_key,
                                    "selection_key": billing_key,
                                    "description": billing_position_description(
                                        f"Pauschale: {row['name']}",
                                        row["notes"],
                                        f"{frequency['label']} {date_de(overlap_start)} bis {date_de(overlap_end)}",
                                    ),
                                    "quantity_text": "1 Pauschale",
                                    "amount_cents": amount_cents,
                                    "period_start": overlap_start,
                                    "period_end": overlap_end,
                                    "time_entry_ids": [],
                                }
                            )
            interval_start = add_months(interval_start, months_per_period)

    return lines


def service_billing_lines(
    contract: dict[str, Any],
    period_start: date,
    period_end: date,
    include_travel_costs: bool = True,
    *,
    preview_submitted: bool = False,
) -> list[dict[str, Any]]:
    contract_id = contract["id"]
    contract_start = parse_iso_date(contract["start_date"]) or period_start
    effective_start = min(period_start, contract_start)
    with database.connect() as connection:
        entries = connection.execute(
            """
            SELECT service_time_entries.*, services.name AS service_name,
                   services.hourly_rate_cents, services.billing_frequency,
                   services.notes AS service_description,
                   service_types.datev_account
            FROM service_time_entries
            JOIN services ON services.id = service_time_entries.service_id
            JOIN service_types ON service_types.id = services.service_type_id
            WHERE service_time_entries.contract_id = ?
              AND service_time_entries.status IN ('approved', ?)
              AND service_time_entries.invoice_id IS NULL
              AND NOT EXISTS (
                  SELECT 1
                  FROM invoice_time_entries
                  WHERE invoice_time_entries.time_entry_id = service_time_entries.id
              )
              AND COALESCE(service_time_entries.end_date, service_time_entries.work_date) >= ?
              AND COALESCE(service_time_entries.start_date, service_time_entries.work_date) <= ?
            ORDER BY services.name, COALESCE(service_time_entries.start_date, service_time_entries.work_date)
            """,
            (contract_id, "submitted" if preview_submitted else "approved",
             effective_start.isoformat(), period_end.isoformat()),
        ).fetchall()
        if include_travel_costs:
            travel_fees = connection.execute(
                """
                SELECT flat_fees.*, flat_fee_types.datev_account
                FROM flat_fees
                JOIN flat_fee_types ON flat_fee_types.id = flat_fees.flat_fee_type_id
                WHERE flat_fees.contract_id = ?
                  AND flat_fees.status = 'active'
                  AND flat_fees.fee_kind = 'travel_cost'
                ORDER BY flat_fees.name
                """,
                (contract_id,),
            ).fetchall()
            reserved_flat_fee_keys = {
                row["billing_key"]
                for row in connection.execute(
                    """
                    SELECT billing_key
                    FROM invoice_line_items
                    WHERE item_type = 'flat_fee'
                      AND billing_key IS NOT NULL
                      AND billing_key != ''
                    """
                ).fetchall()
            }
        else:
            travel_fees = []
            reserved_flat_fee_keys = set()

    grouped: dict[int, dict[str, Any]] = {}
    for entry in entries:
        entry_start = parse_iso_date(entry["start_date"] or entry["work_date"]) or period_start
        entry_end = parse_iso_date(entry["end_date"] or entry["work_date"]) or entry_start
        frequency_key = entry["billing_frequency"] or contract["service_billing_frequency"]
        if frequency_key not in BILLING_FREQUENCIES:
            frequency_key = contract["service_billing_frequency"]
        if frequency_key != "once" and entry_end < period_start:
            continue
        service_id = entry["service_id"]
        if service_id not in grouped:
            frequency = BILLING_FREQUENCIES[frequency_key]
            grouped[service_id] = {
                "item_type": "service",
                "source_id": service_id,
                "description": billing_position_description(
                    f"Dienstleistung: {entry['service_name']}",
                    entry["service_description"],
                    frequency["label"],
                ),
                "hours": Decimal("0"),
                "hourly_rate_cents": entry["hourly_rate_cents"],
                "datev_account": entry["datev_account"],
                "time_entry_ids": [],
                "period_start": entry_start,
                "period_end": entry_end,
            }
        grouped[service_id]["hours"] += Decimal(str(entry["hours"]))
        grouped[service_id]["time_entry_ids"].append(entry["id"])
        grouped[service_id]["period_start"] = min(grouped[service_id]["period_start"], entry_start)
        grouped[service_id]["period_end"] = max(grouped[service_id]["period_end"], entry_end)

    lines = []
    settings = app_settings()
    for item in grouped.values():
        amount_cents = cents_from_decimal(item["hours"] * Decimal(item["hourly_rate_cents"]))
        selection_key = f"service:{item['source_id']}:{period_start.isoformat()}:{period_end.isoformat()}"
        service_line = {
            "item_type": "service",
            "source_id": item["source_id"],
            "datev_account": item["datev_account"],
            "selection_key": selection_key,
            "description": item["description"],
            "quantity_text": work_quantity_text(item["hours"], settings),
            "amount_cents": amount_cents,
            "period_start": item["period_start"],
            "period_end": item["period_end"],
            "time_entry_ids": item["time_entry_ids"],
        }
        lines.append(service_line)

        travel_days = (item["hours"] / settings["workday_hours"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if travel_days <= 0:
            continue
        for travel_fee in travel_fees:
            fee_start = parse_iso_date(travel_fee["start_date"]) or contract_start
            fee_end = parse_iso_date(travel_fee["end_date"]) or date(9999, 12, 31)
            if fee_end < item["period_start"] or fee_start > item["period_end"]:
                continue
            billing_key = (
                f"flat_fee:{travel_fee['id']}:travel:{item['source_id']}:"
                f"{item['period_start'].isoformat()}:{item['period_end'].isoformat()}"
            )
            if billing_key in reserved_flat_fee_keys:
                continue
            travel_amount_cents = cents_from_decimal(Decimal(travel_fee["amount_cents"] or 0) * travel_days)
            if travel_amount_cents <= 0:
                continue
            lines.append(
                {
                    "item_type": "flat_fee",
                    "source_id": travel_fee["id"],
                    "datev_account": travel_fee["datev_account"],
                    "billing_key": billing_key,
                    "selection_key": billing_key,
                    "depends_on_selection_key": selection_key,
                    "description": billing_position_description(
                        f"Reisekosten: {travel_fee['name']}",
                        travel_fee["notes"],
                        f"Automatisch zu {item['description']}",
                    ),
                    "quantity_text": f"{hours_de(travel_days)} AT",
                    "amount_cents": travel_amount_cents,
                    "period_start": item["period_start"],
                    "period_end": item["period_end"],
                    "time_entry_ids": [],
                }
            )
    return lines


def billing_lines_for_contract(
    contract_id: int,
    period_start: date,
    period_end: date,
    include_licenses: bool,
    include_services: bool,
    include_variable_costs: bool = True,
    include_flat_fees: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    bundle = fetch_contract_bundle(contract_id)
    contract = bundle["contract"]
    lines: list[dict[str, Any]] = []
    if include_licenses:
        lines.extend(license_billing_lines(contract, period_start, period_end))
    if include_services:
        lines.extend(service_billing_lines(contract, period_start, period_end, include_flat_fees))
    if include_variable_costs:
        lines.extend(variable_cost_billing_lines(contract, period_start, period_end))
    if include_flat_fees:
        lines.extend(flat_fee_billing_lines(contract, period_start, period_end))
    return contract, lines


def grouped_billing_lines(
    contracts: list[dict[str, Any]],
    period_start: date,
    period_end: date,
    include_licenses: bool,
    include_services: bool,
    include_variable_costs: bool = True,
    include_flat_fees: bool = True,
) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for contract_option in contracts:
        contract, lines = billing_lines_for_contract(
            contract_option["id"],
            period_start,
            period_end,
            include_licenses,
            include_services,
            include_variable_costs,
            include_flat_fees,
        )
        if not lines:
            continue
        groups.append(
            {
                "contract": contract,
                "lines": lines,
                "total_cents": sum(line["amount_cents"] for line in lines),
            }
        )
    return groups


def grouped_potential_success_bonuses(period_start: date, period_end: date) -> list[dict[str, Any]]:
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT flat_fees.*, flat_fee_types.datev_account,
                   contracts.id AS contract_id,
                   contracts.contract_number,
                   contracts.title AS contract_title,
                   contracts.currency,
                   companies.name AS company_name
            FROM flat_fees
            JOIN contracts ON contracts.id = flat_fees.contract_id
            JOIN companies ON companies.id = contracts.company_id
            LEFT JOIN flat_fee_types ON flat_fee_types.id = flat_fees.flat_fee_type_id
            WHERE flat_fees.status = 'active'
              AND flat_fees.fee_kind = 'success_bonus'
              AND flat_fees.approval_status = 'pending'
              AND NOT EXISTS (
                  SELECT 1
                  FROM invoice_line_items
                  WHERE invoice_line_items.item_type = 'flat_fee'
                    AND invoice_line_items.billing_key = (
                        :flat_fee_prefix || CAST(flat_fees.id AS TEXT) || :flat_fee_suffix
                    )
              )
            ORDER BY companies.name, contracts.contract_number, flat_fees.name
            """,
            {"flat_fee_prefix": "flat_fee:", "flat_fee_suffix": ":once"},
        ).fetchall()

    grouped: dict[int, dict[str, Any]] = {}
    for row in rows:
        reference_date = (
            parse_iso_date(row["expected_success_date"])
            or parse_iso_date(row["success_date"])
            or parse_iso_date(row["start_date"])
        )
        if reference_date and (reference_date < period_start or reference_date > period_end):
            continue
        contract_id = row["contract_id"]
        group = grouped.setdefault(
            contract_id,
            {
                "contract": {
                    "id": contract_id,
                    "contract_number": row["contract_number"],
                    "title": row["contract_title"],
                    "company_name": row["company_name"],
                    "currency": row["currency"],
                },
                "lines": [],
                "total_cents": 0,
            },
        )
        item = dict(row)
        item["reference_date"] = reference_date
        group["lines"].append(item)
        group["total_cents"] += int(row["amount_cents"] or 0)
    return list(grouped.values())


def next_invoice_number(connection) -> str:
    current_year = date.today().year
    prefix = f"ABR-{current_year}-"
    rows = connection.execute(
        """
        SELECT invoice_number
        FROM invoices
        WHERE invoice_number LIKE ?
        """,
        (f"{prefix}%",),
    ).fetchall()
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    max_sequence = 0
    for row in rows:
        match = pattern.fullmatch(str(row["invoice_number"] or ""))
        if match:
            max_sequence = max(max_sequence, int(match.group(1)))
    return f"{prefix}{max_sequence + 1:04d}"


def completed_license_years(license_start: date, effective_date: date) -> int:
    if effective_date < license_start:
        return 0

    completed_years = 0
    next_year_start = add_months(license_start, 12)
    while effective_date >= next_year_start:
        completed_years += 1
        next_year_start = add_months(license_start, 12 * (completed_years + 1))
    return completed_years


def license_runtime_label(completed_years: int) -> str:
    if completed_years == 1:
        return "1 abgeschlossenes Lizenzjahr"
    return f"{completed_years} abgeschlossene Lizenzjahre"


def license_price_multiplier(contract: dict[str, Any], license_start: date, effective_date: date) -> Decimal:
    increase_percent = parse_percent(
        str(contract.get("license_price_increase_percent") or "8"),
        Decimal("8"),
    )
    if increase_percent == 0:
        return Decimal("1")

    completed_years = completed_license_years(license_start, effective_date)
    if completed_years == 0:
        return Decimal("1")
    annual_factor = Decimal("1") + (increase_percent / Decimal("100"))
    return annual_factor ** completed_years


def license_current_annual_amount_cents(
    license_row: dict[str, Any],
    contract: dict[str, Any],
    effective_date: date,
) -> int:
    license_start = parse_iso_date(license_row["start_date"]) or effective_date
    multiplier = license_price_multiplier(contract, license_start, effective_date)
    return cents_from_decimal(Decimal(license_row["annual_amount_cents"] or 0) * multiplier)


def enrich_license_price_fields(
    item: dict[str, Any],
    contract: dict[str, Any],
    as_of: date | None = None,
) -> None:
    effective_date = as_of or date.today()
    license_start = parse_iso_date(item.get("start_date")) or effective_date
    license_end = parse_iso_date(item.get("end_date"))
    if license_end and effective_date > license_end:
        effective_date = license_end

    completed_years = completed_license_years(license_start, effective_date)
    quantity = Decimal(str(item.get("quantity") or 0))
    initial_amount_cents = int(item.get("annual_amount_cents") or 0)
    current_amount_cents = license_current_annual_amount_cents(item, contract, effective_date)
    increase_percent = parse_percent(
        str(contract.get("license_price_increase_percent") or "8"),
        Decimal("8"),
    )

    item["initial_annual_amount_cents"] = initial_amount_cents
    item["current_annual_amount_cents"] = current_amount_cents
    item["initial_annual_total_cents"] = cents_from_decimal(Decimal(initial_amount_cents) * quantity)
    item["current_annual_total_cents"] = cents_from_decimal(Decimal(current_amount_cents) * quantity)
    item["annual_total_cents"] = item["current_annual_total_cents"]
    item["completed_license_years"] = completed_years
    item["license_runtime_label"] = license_runtime_label(completed_years)
    item["price_increase_label"] = hours_de(increase_percent)


def invoice_vat_amounts(contract: dict[str, Any], net_total_cents: int) -> dict[str, Any]:
    vat_treatment = validate_vat_treatment(contract.get("vat_treatment"))
    vat_rate = Decimal("19") if vat_treatment == "standard" else Decimal("0")
    vat_cents = cents_from_decimal(Decimal(net_total_cents) * vat_rate / Decimal("100"))
    return {
        "vat_treatment": vat_treatment,
        "vat_rate_percent": str(vat_rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "vat_cents": vat_cents,
        "gross_total_cents": net_total_cents + vat_cents,
    }


def invoice_amounts(
    contract: dict[str, Any],
    subtotal_cents: int,
    discount_type: str | None = "none",
    discount_value: str | None = "",
) -> dict[str, Any]:
    selected_discount_type = validate_discount_type(discount_type)
    discount_cents = calculate_discount_cents(subtotal_cents, selected_discount_type, discount_value)
    total_cents = max(0, int(subtotal_cents or 0) - discount_cents)
    return {
        "subtotal_cents": int(subtotal_cents or 0),
        "discount_type": selected_discount_type,
        "discount_value": (discount_value or "").strip() if selected_discount_type != "none" else "",
        "discount_cents": discount_cents,
        "total_cents": total_cents,
        **invoice_vat_amounts(contract, total_cents),
    }


def invoice_amounts_from_line_discounts(
    contract: dict[str, Any],
    subtotal_cents: int,
    discount_cents: int,
) -> dict[str, Any]:
    subtotal = max(0, int(subtotal_cents or 0))
    discount = min(subtotal, int(discount_cents or 0))
    total_cents = subtotal - discount
    return {
        "subtotal_cents": subtotal,
        "discount_type": "line_items" if discount else "none",
        "discount_value": "",
        "discount_cents": discount,
        "total_cents": total_cents,
        **invoice_vat_amounts(contract, total_cents),
    }


def create_billing_invoice(
    contract_id: int,
    period_start: date,
    period_end: date,
    include_licenses: bool,
    include_services: bool,
    include_variable_costs: bool,
    include_flat_fees: bool,
    user_id: int,
    selected_line_keys: set[str] | None = None,
) -> int | None:
    contract, lines = billing_lines_for_contract(
        contract_id,
        period_start,
        period_end,
        include_licenses,
        include_services,
        include_variable_costs,
        include_flat_fees,
    )
    if selected_line_keys is not None:
        lines = [
            line
            for line in lines
            if line.get("selection_key") in selected_line_keys
            and (
                not line.get("depends_on_selection_key")
                or line.get("depends_on_selection_key") in selected_line_keys
            )
        ]
    if not lines:
        return None

    prepared_lines: list[dict[str, Any]] = []
    for line in lines:
        prepared = dict(line)
        line_subtotal_cents = int(prepared["amount_cents"] or 0)
        prepared["subtotal_cents"] = line_subtotal_cents
        prepared["discount_type"] = "none"
        prepared["discount_value"] = ""
        prepared["discount_cents"] = 0
        prepared["amount_cents"] = line_subtotal_cents
        prepared_lines.append(prepared)
    lines = prepared_lines

    subtotal_cents = sum(line["subtotal_cents"] for line in lines)
    discount_cents = sum(line["discount_cents"] for line in lines)
    amounts = invoice_amounts_from_line_discounts(contract, subtotal_cents, discount_cents)
    line_period_starts = [line["period_start"] for line in lines if line.get("period_start")]
    line_period_ends = [line["period_end"] for line in lines if line.get("period_end")]
    invoice_period_start = min(line_period_starts) if line_period_starts else period_start
    invoice_period_end = max(line_period_ends) if line_period_ends else period_end
    timestamp = now_iso()
    with database.connect() as connection:
        invoice_number = next_invoice_number(connection)
        cursor = connection.execute(
            """
            INSERT INTO invoices (
                invoice_number, company_id, contract_id, period_start, period_end,
                status, currency, subtotal_cents, discount_type, discount_value,
                discount_cents, total_cents, vat_treatment, vat_rate_percent,
                vat_cents, gross_total_cents, include_licenses, include_services,
                include_variable_costs, include_flat_fees, datev_invoice_number,
                created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                invoice_number,
                contract["company_id"],
                contract_id,
                invoice_period_start.isoformat(),
                invoice_period_end.isoformat(),
                contract["currency"],
                amounts["subtotal_cents"],
                amounts["discount_type"],
                amounts["discount_value"],
                amounts["discount_cents"],
                amounts["total_cents"],
                amounts["vat_treatment"],
                amounts["vat_rate_percent"],
                amounts["vat_cents"],
                amounts["gross_total_cents"],
                1 if include_licenses else 0,
                1 if include_services else 0,
                1 if include_variable_costs else 0,
                1 if include_flat_fees else 0,
                "",
                user_id,
                timestamp,
                timestamp,
            ),
        )
        invoice_id = cursor.lastrowid
        for line in lines:
            connection.execute(
                """
                INSERT INTO invoice_line_items (
                    invoice_id, item_type, source_id, datev_account, billing_key,
                    description, quantity_text, subtotal_cents, discount_type,
                    discount_value, discount_cents, amount_cents
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    invoice_id,
                    line["item_type"],
                    line["source_id"],
                    line.get("datev_account", ""),
                    line.get("billing_key", ""),
                    line["description"],
                    line["quantity_text"],
                    line["subtotal_cents"],
                    line["discount_type"],
                    line["discount_value"],
                    line["discount_cents"],
                    line["amount_cents"],
                ),
            )
            for entry_id in line.get("time_entry_ids", []):
                connection.execute(
                    """
                    INSERT INTO invoice_time_entries (invoice_id, time_entry_id)
                    VALUES (?, ?)
                    ON CONFLICT DO NOTHING
                    """,
                    (invoice_id, entry_id),
                )
                connection.execute(
                    """
                    UPDATE service_time_entries
                    SET invoice_id = ?,
                        updated_at = ?
                    WHERE id = ?
                      AND invoice_id IS NULL
                    """,
                    (invoice_id, timestamp, entry_id),
                )
    return invoice_id


def release_draft_invoice_links(connection, invoice_id: int, timestamp: str) -> None:
    connection.execute(
        """
        UPDATE service_time_entries
        SET invoice_id = NULL,
            status = CASE WHEN status = 'billed' THEN 'approved' ELSE status END,
            updated_at = ?
        WHERE invoice_id = ?
           OR id IN (
               SELECT time_entry_id
               FROM invoice_time_entries
               WHERE invoice_id = ?
           )
        """,
        (timestamp, invoice_id, invoice_id),
    )
    connection.execute("DELETE FROM invoice_time_entries WHERE invoice_id = ?", (invoice_id,))
    connection.execute("DELETE FROM invoice_line_items WHERE invoice_id = ?", (invoice_id,))


def expiring_window(days: int) -> tuple[str, str]:
    today = date.today()
    return today.isoformat(), (today + timedelta(days=days)).isoformat()


def time_entry_rows(status: str = "") -> list[dict[str, Any]]:
    conditions = ""
    params = ()
    if status:
        conditions = """
            WHERE service_time_entries.status = ?
              AND service_time_entries.invoice_id IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM invoice_time_entries WHERE time_entry_id = service_time_entries.id
              )
        """
        if status == "approved":
            conditions += " AND service_time_entries.service_id IS NOT NULL"
        params = (status,)
    with database.connect() as connection:
        entries = connection.execute(
            f"""
            SELECT service_time_entries.*,
                   COALESCE(services.name, flat_fees.name) AS service_name,
                   CASE
                       WHEN service_time_entries.flat_fee_id IS NULL THEN 'Dienstleistung'
                       ELSE 'Pauschale'
                   END AS work_item_type,
                   contracts.contract_number, contracts.title AS contract_title,
                   companies.name AS company_name,
                   COALESCE(NULLIF(service_time_entries.booking_name, ''), users.full_name, '-') AS user_name,
                   EXISTS (
                       SELECT 1
                       FROM invoice_time_entries
                       WHERE invoice_time_entries.time_entry_id = service_time_entries.id
                   ) AS has_invoice_link
            FROM service_time_entries
            LEFT JOIN services ON services.id = service_time_entries.service_id
            LEFT JOIN flat_fees ON flat_fees.id = service_time_entries.flat_fee_id
            JOIN contracts ON contracts.id = service_time_entries.contract_id
            JOIN companies ON companies.id = contracts.company_id
            LEFT JOIN users ON users.id = service_time_entries.user_id
            {conditions}
            ORDER BY COALESCE(service_time_entries.start_date, service_time_entries.work_date) DESC,
                     service_time_entries.id DESC
            """,
            params,
        ).fetchall()
    return [dict(row) for row in entries]


def approval_preview(
    contract: dict[str, Any], entries: list[dict[str, Any]], current_lines: list[dict[str, Any]],
    start: date, today: date,
) -> int:
    # Reprice whole services, not individual hours: travel days and rounding depend on the group.
    starts = [parse_iso_date(row["start_date"] or row["work_date"]) for row in entries if row["service_id"]]
    if not starts:
        return 0
    preview = service_billing_lines(contract, min(start, *starts), today, preview_submitted=True)
    eligible = {entry_id for line in preview for entry_id in line["time_entry_ids"]}
    for entry in entries:
        entry["billable_on_approval"] = entry["id"] in eligible
    current = sum(line["amount_cents"] for line in current_lines
                  if line["item_type"] == "service" or line.get("depends_on_selection_key"))
    return sum(line["amount_cents"] for line in preview) - current


def dashboard_data(
    user: dict[str, Any] | None = None, contract_id: int = 0, step: str = "",
) -> dict[str, Any]:
    can_review = has_permission(user, "time.approve")
    can_bill = has_permission(user, "billing.create")
    days = app_settings()["contract_end_notification_days"]
    metrics = {"expiration_days": days}
    with database.connect() as connection:
        metrics["expiring_count"] = connection.execute(
            "SELECT COUNT(*) FROM contracts WHERE status = 'active' AND end_date BETWEEN ? AND ?",
            expiring_window(days),
        ).fetchone()[0]
        drafts = []
        if can_bill:
            drafts = [dict(row) for row in connection.execute(
                """
                SELECT invoices.*, companies.name AS company_name, contracts.contract_number
                FROM invoices
                JOIN companies ON companies.id = invoices.company_id
                JOIN contracts ON contracts.id = invoices.contract_id
                WHERE invoices.status = 'draft'
                ORDER BY invoices.created_at, invoices.id
                """
            ).fetchall() if not contract_id or row["contract_id"] == contract_id]
    options = contract_options() if can_bill or can_review else []
    pending = defaultdict(list)
    if can_review:
        for entry in time_entry_rows("submitted"):
            if not contract_id or entry["contract_id"] == contract_id:
                pending[entry["contract_id"]].append(entry)

    today = date.today()
    groups = []
    billing_start = default_billing_start() if can_bill else today
    if can_bill:
        groups = grouped_billing_lines(options, billing_start, today, True, True)
    nav_count = len(groups)
    if contract_id:
        groups = [g for g in groups if g["contract"]["id"] == contract_id]

    # Never add different contract currencies together.
    ready = defaultdict(int)
    potential = defaultdict(int)
    draft_totals = defaultdict(int)
    ready_by_contract = {}
    for group in groups:
        contract = group["contract"]
        ready_by_contract[contract["id"]] = group
        ready[contract["currency"]] += group["total_cents"]
        group["by_type"] = defaultdict(int)
        for line in group["lines"]:
            group["by_type"][line["item_type"]] += line["amount_cents"]

    reviews = []
    for contract in options:
        entries = pending.get(contract["id"])
        if not entries:
            continue
        extra = 0
        if can_bill:
            group = ready_by_contract.get(contract["id"])
            extra = approval_preview(contract, entries, group["lines"] if group else [], billing_start, today)
            if extra:
                potential[contract["currency"]] += extra
                if group:
                    group["extra_cents"] = extra
        reviews.append({
            "contract": contract,
            "entries": entries,
            "extra_cents": extra,
            "hours": sum(Decimal(str(row["hours"])) for row in entries),
        })
    for draft in drafts:
        draft["can_finalize"] = is_superadmin(user) or not (draft["datev_invoice_number"] or draft["datev_invoice_date"])
        if draft["can_finalize"]:
            draft_totals[draft["currency"]] += draft["total_cents"]

    metrics.update(
        pending_count=sum(len(group["entries"]) for group in reviews),
        pending_hours=sum(group["hours"] for group in reviews),
        potential=potential,
        ready=ready,
        billable_line_count=sum(len(group["lines"]) for group in groups),
        draft_invoice_count=sum(draft["can_finalize"] for draft in drafts),
        draft_totals=draft_totals,
    )
    stages = {}
    if can_review:
        stages["freigaben"] = len(reviews)
    if can_bill:
        stages["abrechnung"] = len(groups)
        stages["entwuerfe"] = metrics["draft_invoice_count"]
    if step not in stages:
        step = next((name for name, items in stages.items() if items), next(iter(stages), ""))

    return {
        "metrics": metrics,
        "billing_nav_count": nav_count,
        "step": step,
        "scope": contract_id,
        "options": options,
        "reviews": reviews,
        "billable_groups": groups,
        "period_start": billing_start.isoformat(),
        "period_end": today.isoformat(),
        "invoices": drafts,
        "notification_panel": notification_panel_data(user),
    }


def percent(value: int | float | Decimal, maximum: int | float | Decimal) -> int:
    if not maximum:
        return 0
    return max(0, min(100, round(float(value) / float(maximum) * 100)))


def growth_metric(current: int | float | Decimal, previous: int | float | Decimal) -> dict[str, Any]:
    previous_value = Decimal(str(previous or 0))
    if previous_value == 0:
        return {"label": "-", "value": None, "class": ""}
    current_value = Decimal(str(current or 0))
    value = ((current_value - previous_value) * Decimal(100) / previous_value).quantize(
        Decimal("0.1"),
        rounding=ROUND_HALF_UP,
    )
    prefix = "+" if value > 0 else ""
    return {
        "label": f"{prefix}{value}%".replace(".", ","),
        "value": value,
        "class": "success" if value >= 0 else "warning",
    }


def analytics_data(year: int) -> dict[str, Any]:
    today = date.today()
    current_month_start = today.replace(day=1)
    next_month_start = add_months(current_month_start, 1)
    previous_month_start = add_months(current_month_start, -1)
    previous_month_end = current_month_start - timedelta(days=1)
    previous_year_month_start = date(current_month_start.year - 1, current_month_start.month, 1)
    previous_year_month_end = add_months(previous_year_month_start, 1) - timedelta(days=1)
    months_in_scope = today.month if year == today.year else 12
    invoice_date_sql = (
        "COALESCE(NULLIF(invoices.datev_invoice_date, ''), substr(invoices.updated_at, 1, 10), "
        "substr(invoices.created_at, 1, 10), invoices.period_start)"
    )

    with database.connect() as connection:
        active_license_arr = connection.execute(
            """
            SELECT COALESCE(SUM(annual_amount_cents * quantity), 0)
            FROM licenses
            WHERE status = 'active'
            """
        ).fetchone()[0]
        finalized_revenue = connection.execute(
            """
            SELECT COALESCE(SUM(total_cents), 0)
            FROM invoices
            WHERE status = 'finalized'
            """
        ).fetchone()[0]
        selected_year_revenue = connection.execute(
            f"""
            SELECT COALESCE(SUM(total_cents), 0)
            FROM invoices
            WHERE status = 'finalized'
              AND substr({invoice_date_sql}, 1, 4) = ?
            """,
            (str(year),),
        ).fetchone()[0]
        current_month_revenue = connection.execute(
            f"""
            SELECT COALESCE(SUM(total_cents), 0)
            FROM invoices
            WHERE status = 'finalized'
              AND {invoice_date_sql} >= ?
              AND {invoice_date_sql} < ?
            """,
            (current_month_start.isoformat(), next_month_start.isoformat()),
        ).fetchone()[0]
        previous_month_revenue = connection.execute(
            f"""
            SELECT COALESCE(SUM(total_cents), 0)
            FROM invoices
            WHERE status = 'finalized'
              AND {invoice_date_sql} >= ?
              AND {invoice_date_sql} <= ?
            """,
            (previous_month_start.isoformat(), previous_month_end.isoformat()),
        ).fetchone()[0]
        previous_year_month_revenue = connection.execute(
            f"""
            SELECT COALESCE(SUM(total_cents), 0)
            FROM invoices
            WHERE status = 'finalized'
              AND {invoice_date_sql} >= ?
              AND {invoice_date_sql} <= ?
            """,
            (previous_year_month_start.isoformat(), previous_year_month_end.isoformat()),
        ).fetchone()[0]
        draft_pipeline = connection.execute(
            """
            SELECT COALESCE(SUM(total_cents), 0)
            FROM invoices
            WHERE status = 'draft'
            """
        ).fetchone()[0]
        unbilled = connection.execute(
            """
            SELECT COALESCE(SUM(service_time_entries.hours), 0) AS hours,
                   COALESCE(SUM(service_time_entries.hours * services.hourly_rate_cents), 0) AS amount
            FROM service_time_entries
            JOIN services ON services.id = service_time_entries.service_id
            WHERE service_time_entries.status = 'approved'
              AND service_time_entries.invoice_id IS NULL
            """
        ).fetchone()
        contract_count = connection.execute(
            "SELECT COUNT(*) FROM contracts WHERE status = 'active'"
        ).fetchone()[0]
        active_license_totals = connection.execute(
            """
            SELECT COUNT(*) AS license_count,
                   COALESCE(SUM(quantity), 0) AS license_quantity
            FROM licenses
            WHERE status = 'active'
            """
        ).fetchone()
        new_license_totals = connection.execute(
            """
            SELECT COUNT(*) AS license_count,
                   COALESCE(SUM(quantity), 0) AS license_quantity
            FROM licenses
            WHERE start_date >= ?
              AND start_date < ?
            """,
            (current_month_start.isoformat(), next_month_start.isoformat()),
        ).fetchone()
        revenue_by_type_rows = connection.execute(
            """
            SELECT invoice_line_items.item_type,
                   COALESCE(SUM(invoice_line_items.amount_cents), 0) AS amount_cents
            FROM invoice_line_items
            JOIN invoices ON invoices.id = invoice_line_items.invoice_id
            WHERE invoices.status = 'finalized'
            GROUP BY invoice_line_items.item_type
            """
        ).fetchall()
        line_rows = connection.execute(
            f"""
            SELECT billed_lines.*
            FROM (
                SELECT invoice_line_items.*, invoices.status, invoices.period_start,
                       {invoice_date_sql} AS invoice_date,
                       invoices.currency, companies.name AS company_name
                FROM invoice_line_items
                JOIN invoices ON invoices.id = invoice_line_items.invoice_id
                JOIN companies ON companies.id = invoices.company_id
            ) AS billed_lines
            WHERE substr(billed_lines.invoice_date, 1, 4) = ?
            """,
            (str(year),),
        ).fetchall()
        company_rows = connection.execute(
            f"""
            SELECT companies.name AS company_name,
                   SUM(CASE WHEN invoices.status = 'finalized' THEN invoices.total_cents ELSE 0 END) AS finalized_cents,
                   0 AS draft_cents
            FROM invoices
            JOIN companies ON companies.id = invoices.company_id
            WHERE invoices.status = 'finalized'
              AND substr({invoice_date_sql}, 1, 4) = ?
            GROUP BY companies.id
            ORDER BY finalized_cents DESC
            LIMIT 10
            """,
            (str(year),),
        ).fetchall()
        invoice_month_rows = connection.execute(
            f"""
            SELECT CAST(substr({invoice_date_sql}, 6, 2) AS INTEGER) AS month,
                   COUNT(*) AS invoice_count,
                   COALESCE(SUM(total_cents), 0) AS invoice_amount_cents
            FROM invoices
            WHERE status = 'finalized'
              AND substr({invoice_date_sql}, 1, 4) = ?
            GROUP BY CAST(substr({invoice_date_sql}, 6, 2) AS INTEGER)
            """,
            (str(year),),
        ).fetchall()
        # Fall back to the invoice total once for historical invoices without adjusted lines.
        discount_month_rows = connection.execute(
            f"""
            SELECT month,
                   SUM(CASE WHEN change_cents < 0 THEN change_cents ELSE 0 END) AS discounts,
                   SUM(CASE WHEN change_cents > 0 THEN change_cents ELSE 0 END) AS surcharges
            FROM (
                SELECT CAST(substr({invoice_date_sql}, 6, 2) AS INTEGER) AS month,
                       -COALESCE(lines.discount_cents, invoices.discount_cents, 0) AS change_cents
                FROM invoices
                LEFT JOIN invoice_line_items AS lines
                       ON lines.invoice_id = invoices.id AND lines.discount_cents <> 0
                WHERE invoices.status = 'finalized' AND substr({invoice_date_sql}, 1, 4) = ?
            ) AS adjustments
            GROUP BY month
            """,
            (str(year),),
        ).fetchall()
        revenue_comparison_rows = connection.execute(
            f"""
            SELECT CAST(substr({invoice_date_sql}, 1, 4) AS INTEGER) AS revenue_year,
                   CAST(substr({invoice_date_sql}, 6, 2) AS INTEGER) AS month,
                   COALESCE(SUM(total_cents), 0) AS amount_cents
            FROM invoices
            WHERE status = 'finalized'
              AND substr({invoice_date_sql}, 1, 4) IN (?, ?)
            GROUP BY CAST(substr({invoice_date_sql}, 1, 4) AS INTEGER),
                     CAST(substr({invoice_date_sql}, 6, 2) AS INTEGER)
            """,
            (str(year), str(year - 1)),
        ).fetchall()
        booked_hours_rows = connection.execute(
            """
            SELECT CAST(substr(COALESCE(start_date, work_date), 6, 2) AS INTEGER) AS month,
                   COALESCE(SUM(hours), 0) AS hours
            FROM service_time_entries
            WHERE substr(COALESCE(start_date, work_date), 1, 4) = ?
            GROUP BY CAST(substr(COALESCE(start_date, work_date), 6, 2) AS INTEGER)
            """,
            (str(year),),
        ).fetchall()
        license_timeline_rows = connection.execute(
            """
            SELECT licenses.annual_amount_cents, licenses.quantity,
                   licenses.start_date, licenses.end_date,
                   COALESCE(license_types.name, licenses.name) AS type_name
            FROM licenses
            LEFT JOIN license_types ON license_types.id = licenses.license_type_id
            WHERE status = 'active'
            ORDER BY type_name, licenses.name
            """
        ).fetchall()
        service_rows = connection.execute(
            """
            SELECT service_types.name, service_types.datev_account,
                   COALESCE(SUM(service_time_entries.hours), 0) AS hours,
                   COALESCE(SUM(service_time_entries.hours * services.hourly_rate_cents), 0) AS amount_cents
            FROM service_time_entries
            JOIN services ON services.id = service_time_entries.service_id
            JOIN service_types ON service_types.id = services.service_type_id
            WHERE service_time_entries.status = 'approved'
              AND service_time_entries.invoice_id IS NULL
            GROUP BY service_types.id
            ORDER BY amount_cents DESC
            """
        ).fetchall()
        license_rows = connection.execute(
            """
            SELECT license_types.name, license_types.datev_account,
                   COALESCE(SUM(licenses.annual_amount_cents * licenses.quantity), 0) AS arr_cents,
                   COUNT(licenses.id) AS license_count,
                   COALESCE(SUM(licenses.quantity), 0) AS license_quantity
            FROM license_types
            LEFT JOIN licenses ON licenses.license_type_id = license_types.id
                              AND licenses.status = 'active'
            GROUP BY license_types.id
            ORDER BY arr_cents DESC, license_types.name
            """
        ).fetchall()
        years = connection.execute(
            f"""
            SELECT DISTINCT substr({invoice_date_sql}, 1, 4) AS year
            FROM invoices
            WHERE status = 'finalized'
            ORDER BY year DESC
            """
        ).fetchall()

    active_license_arr = cents_from_decimal(Decimal(str(active_license_arr or 0)))
    monthly = [
        {
            "month": month,
            "label": date(year, month, 1).strftime("%m/%Y"),
            "finalized_cents": 0,
            "draft_cents": 0,
            "license_cents": 0,
            "service_cents": 0,
            "variable_cost_cents": 0,
            "flat_fee_cents": 0,
            "invoice_count": 0,
            "invoice_amount_cents": 0,
            "avg_invoice_cents": 0,
            "discount_cents": 0,
            "surcharge_cents": 0,
        }
        for month in range(1, 13)
    ]
    for row in invoice_month_rows:
        if row["month"]:
            monthly[row["month"] - 1]["invoice_count"] = row["invoice_count"]
            monthly[row["month"] - 1]["invoice_amount_cents"] = int(row["invoice_amount_cents"] or 0)
            monthly[row["month"] - 1]["avg_invoice_cents"] = (
                round((row["invoice_amount_cents"] or 0) / row["invoice_count"])
                if row["invoice_count"]
                else 0
            )
    for row in discount_month_rows:
        if row["month"]:
            item = monthly[row["month"] - 1]
            item["discount_cents"] = int(row["discounts"])
            item["surcharge_cents"] = int(row["surcharges"])

    revenue_mix = {"license": 0, "service": 0, "variable_cost": 0, "flat_fee": 0}
    for row in line_rows:
        invoice_date = parse_iso_date(row["invoice_date"])
        if not invoice_date:
            continue
        item = monthly[invoice_date.month - 1]
        if row["status"] == "finalized":
            item["finalized_cents"] += row["amount_cents"]
            revenue_mix[row["item_type"]] = revenue_mix.get(row["item_type"], 0) + row["amount_cents"]
            if row["item_type"] == "license":
                item["license_cents"] += row["amount_cents"]
            elif row["item_type"] == "service":
                item["service_cents"] += row["amount_cents"]
            elif row["item_type"] == "variable_cost":
                item["variable_cost_cents"] += row["amount_cents"]
            elif row["item_type"] == "flat_fee":
                item["flat_fee_cents"] += row["amount_cents"]
        elif row["status"] == "draft":
            item["draft_cents"] += row["amount_cents"]

    revenue_mix_total = sum(revenue_mix.values())
    revenue_mix["total_cents"] = revenue_mix_total
    revenue_mix["license_percent"] = percent(revenue_mix.get("license", 0), revenue_mix_total)
    revenue_mix["service_percent"] = percent(revenue_mix.get("service", 0), revenue_mix_total)
    revenue_mix["variable_cost_percent"] = percent(revenue_mix.get("variable_cost", 0), revenue_mix_total)
    revenue_mix["flat_fee_percent"] = percent(revenue_mix.get("flat_fee", 0), revenue_mix_total)
    revenue_mix["service_end_percent"] = revenue_mix["license_percent"] + revenue_mix["service_percent"]
    revenue_mix["variable_end_percent"] = revenue_mix["service_end_percent"] + revenue_mix["variable_cost_percent"]

    max_monthly = max(
        [month["finalized_cents"] for month in monthly]
        + [month["draft_cents"] for month in monthly]
        + [1]
    )
    for item in monthly:
        item["finalized_percent"] = percent(item["finalized_cents"], max_monthly)
        item["draft_percent"] = percent(item["draft_cents"], max_monthly)
    max_invoice_count = max([month["invoice_count"] for month in monthly] + [1])
    for item in monthly:
        item["invoice_count_percent"] = percent(item["invoice_count"], max_invoice_count)

    month_labels = [date(year, month, 1).strftime("%m/%Y") for month in range(1, 13)]
    short_month_labels = [date(year, month, 1).strftime("%m") for month in range(1, 13)]
    current_year_revenue = [0 for _ in range(12)]
    previous_year_revenue = [0 for _ in range(12)]
    for row in revenue_comparison_rows:
        month = row["month"]
        if not month:
            continue
        amount_cents = int(row["amount_cents"] or 0)
        if row["revenue_year"] == year:
            current_year_revenue[month - 1] = amount_cents
        elif row["revenue_year"] == year - 1:
            previous_year_revenue[month - 1] = amount_cents
    revenue_difference = [
        current_year_revenue[index] - previous_year_revenue[index]
        for index in range(12)
    ]

    booked_hours_by_month = [0.0 for _ in range(12)]
    for row in booked_hours_rows:
        month = row["month"]
        if month:
            booked_hours_by_month[month - 1] = float(row["hours"] or 0)

    license_instance_count_by_month = [0 for _ in range(12)]
    license_count_by_month = [0 for _ in range(12)]
    license_arr_by_month = [0 for _ in range(12)]
    license_type_names = sorted(
        {
            (row["type_name"] or "Ohne Katalogart")
            for row in license_timeline_rows
        }
    )
    license_type_series = {name: [0 for _ in range(12)] for name in license_type_names}
    for month in range(1, 13):
        month_start = date(year, month, 1)
        month_end = add_months(month_start, 1) - timedelta(days=1)
        for row in license_timeline_rows:
            license_start = parse_iso_date(row["start_date"])
            license_end = parse_iso_date(row["end_date"])
            if not license_start or license_start > month_end:
                continue
            if license_end and license_end < month_start:
                continue
            quantity = Decimal(str(row["quantity"] or 0))
            type_name = row["type_name"] or "Ohne Katalogart"
            license_instance_count_by_month[month - 1] += 1
            license_count_by_month[month - 1] += float(quantity)
            license_type_series[type_name][month - 1] += float(quantity)
            license_arr_by_month[month - 1] += cents_from_decimal(
                Decimal(row["annual_amount_cents"] or 0) * quantity
            )
    license_mrr_by_month = [round(amount / 12) for amount in license_arr_by_month]
    avg_license_revenue_by_month = [
        round(monthly[index]["license_cents"] / license_count_by_month[index])
        if license_count_by_month[index]
        else 0
        for index in range(12)
    ]

    analytics_charts = {
        "labels": month_labels,
        "shortLabels": short_month_labels,
        "revenueTrend": {
            "label": f"Umsatz {year}",
            "values": current_year_revenue,
        },
        "revenueComponents": {
            "license": [int(item["license_cents"] or 0) for item in monthly],
            "service": [int(item["service_cents"] or 0) for item in monthly],
            "flatFee": [int(item["flat_fee_cents"] or 0) for item in monthly],
            "variableCost": [int(item["variable_cost_cents"] or 0) for item in monthly],
        },
        "yearComparison": {
            "currentYear": year,
            "previousYear": year - 1,
            "current": current_year_revenue,
            "previous": previous_year_revenue,
            "difference": revenue_difference,
        },
        "recurringRevenue": {
            "mrr": license_mrr_by_month,
            "arr": license_arr_by_month,
        },
        "activeLicenses": {
            "count": license_count_by_month,
            "instances": license_instance_count_by_month,
            "averageRevenue": avg_license_revenue_by_month,
        },
        "licenseTypes": {
            "series": [
                {"label": name, "values": values}
                for name, values in license_type_series.items()
            ],
        },
        "invoiceActivity": {
            "count": [int(item["invoice_count"] or 0) for item in monthly],
            "averageAmount": [int(item["avg_invoice_cents"] or 0) for item in monthly],
        },
        "adjustments": {
            "discounts": [item["discount_cents"] for item in monthly],
            "surcharges": [item["surcharge_cents"] for item in monthly],
            "balance": [item["discount_cents"] + item["surcharge_cents"] for item in monthly],
        },
        "bookedHours": {
            "hours": booked_hours_by_month,
        },
    }

    max_company = max(
        [row["finalized_cents"] or 0 for row in company_rows]
        + [row["draft_cents"] or 0 for row in company_rows]
        + [1]
    )
    top_companies = []
    for row in company_rows:
        item = dict(row)
        item["finalized_percent"] = percent(item["finalized_cents"] or 0, max_company)
        item["draft_percent"] = percent(item["draft_cents"] or 0, max_company)
        top_companies.append(item)

    max_license = max(
        [cents_from_decimal(Decimal(str(row["arr_cents"] or 0))) for row in license_rows]
        + [1]
    )
    license_by_type = []
    for row in license_rows:
        item = dict(row)
        item["arr_cents"] = cents_from_decimal(Decimal(str(item["arr_cents"] or 0)))
        item["percent"] = percent(item["arr_cents"] or 0, max_license)
        license_by_type.append(item)

    max_service = max([row["amount_cents"] or 0 for row in service_rows] + [1])
    unbilled_by_service = []
    for row in service_rows:
        item = dict(row)
        item["percent"] = percent(item["amount_cents"] or 0, max_service)
        unbilled_by_service.append(item)

    available_years = [int(row["year"]) for row in years if row["year"]]
    if year not in available_years:
        available_years.insert(0, year)

    revenue_by_type = {row["item_type"]: row["amount_cents"] for row in revenue_by_type_rows}
    active_license_count = active_license_totals["license_count"] or 0
    active_license_quantity = active_license_totals["license_quantity"] or 0
    new_license_count = new_license_totals["license_count"] or 0
    new_license_quantity = new_license_totals["license_quantity"] or 0
    avg_monthly_revenue = round(selected_year_revenue / months_in_scope) if months_in_scope else 0
    avg_revenue_per_license = (
        round(active_license_arr / active_license_quantity) if active_license_quantity else 0
    )
    mrr = round(active_license_arr / 12) if active_license_arr else 0

    return {
        "year": year,
        "available_years": available_years,
        "metrics": {
            "total_revenue": finalized_revenue,
            "active_license_arr": active_license_arr,
            "mrr": mrr,
            "finalized_revenue": finalized_revenue,
            "selected_year_revenue": selected_year_revenue,
            "current_month_revenue": current_month_revenue,
            "previous_month_revenue": previous_month_revenue,
            "previous_year_month_revenue": previous_year_month_revenue,
            "mom_growth": growth_metric(current_month_revenue, previous_month_revenue),
            "yoy_growth": growth_metric(current_month_revenue, previous_year_month_revenue),
            "avg_monthly_revenue": avg_monthly_revenue,
            "draft_pipeline": draft_pipeline,
            "license_revenue_total": revenue_by_type.get("license", 0),
            "service_revenue_total": revenue_by_type.get("service", 0),
            "variable_cost_revenue_total": revenue_by_type.get("variable_cost", 0),
            "flat_fee_revenue_total": revenue_by_type.get("flat_fee", 0),
            "active_license_count": active_license_count,
            "active_license_quantity": active_license_quantity,
            "new_license_count": new_license_count,
            "new_license_quantity": new_license_quantity,
            "avg_revenue_per_license": avg_revenue_per_license,
            "unbilled_hours": unbilled["hours"],
            "unbilled_amount": cents_from_decimal(Decimal(str(unbilled["amount"]))),
            "avg_arr_per_active_contract": round(active_license_arr / contract_count) if contract_count else 0,
        },
        "monthly": monthly,
        "revenue_mix": revenue_mix,
        "analytics_charts": analytics_charts,
        "top_companies": top_companies,
        "license_by_type": license_by_type,
        "unbilled_by_service": unbilled_by_service,
    }


@app.get("/login")
def login_form(request: Request):
    if get_current_user(request):
        return redirect_to("/")
    return render(request, "login.html")


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    with database.connect() as connection:
        row = connection.execute(
            """
            SELECT users.*, roles.name AS role_name
            FROM users
            JOIN roles ON roles.id = users.role_id
            WHERE users.username = ?
            """,
            (username.strip(),),
        ).fetchone()

    if row is None or not row["active"] or not verify_password(password, row["password_hash"]):
        return render(
            request,
            "login.html",
            {"error": "Benutzername oder Passwort ist falsch."},
            status_code=400,
        )

    response = redirect_to("/")
    response.set_cookie(
        SESSION_COOKIE_NAME,
        create_session_token({"user_id": row["id"]}),
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        secure=SECURE_COOKIES,
        samesite="lax",
    )
    return response


@app.get("/logout")
def logout():
    response = redirect_to("/login")
    response.delete_cookie(SESSION_COOKIE_NAME)
    return response


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def dashboard(
    request: Request, contract_id: int = 0, step: str = "",
    user: dict[str, Any] = Depends(require_user),
):
    if not any(has_permission(user, key) for key in ("contracts.view", "time.approve", "billing.create")):
        return render(request, "dashboard.html")
    return render(request, "dashboard.html", dashboard_data(user, contract_id, step))


@app.post("/notifications/{notification_id}/acknowledge")
def acknowledge_notification(
    notification_id: int,
    return_to: str = Form("/"),
    user: dict[str, Any] = Depends(require_permission("contracts.view")),
):
    target = return_to if return_to.startswith("/") and not return_to.startswith("//") else "/"
    timestamp = now_iso()
    with database.connect() as connection:
        result = connection.execute(
            """
            UPDATE notifications
            SET acknowledged_at = ?,
                acknowledged_by = ?,
                updated_at = ?
            WHERE id = ?
              AND acknowledged_at IS NULL
            """,
            (timestamp, user["id"], timestamp, notification_id),
        )
        if result.rowcount == 0:
            notification = connection.execute(
                "SELECT id FROM notifications WHERE id = ?",
                (notification_id,),
            ).fetchone()
            if notification is None:
                raise HTTPException(status_code=404, detail="Benachrichtigung nicht gefunden.")
    return redirect_to(target)


@app.get("/analytics")
def analytics(
    request: Request,
    year: int | None = Query(None),
    _: dict[str, Any] = Depends(require_permission("analytics.view")),
):
    selected_year = year or date.today().year
    return render(request, "analytics.html", analytics_data(selected_year))


@app.get("/notifications")
def notifications_index(
    request: Request,
    _: dict[str, Any] = Depends(require_superadmin),
):
    return render(request, "notifications.html", notifications_table_data())


@app.get("/companies")
def companies_index(request: Request, _: dict[str, Any] = Depends(require_permission("companies.view"))):
    with database.connect() as connection:
        companies = connection.execute(
            """
            SELECT companies.*,
                   COUNT(contracts.id) AS contract_count
            FROM companies
            LEFT JOIN contracts ON contracts.company_id = companies.id
            GROUP BY companies.id
            ORDER BY companies.name
            """
        ).fetchall()
    return render(request, "companies.html", {"companies": [dict(row) for row in companies]})


@app.get("/companies/new")
def company_form(request: Request, _: dict[str, Any] = Depends(require_permission("companies.manage"))):
    return render(
        request,
        "company_form.html",
        {
            "form_action": "/companies",
            "form": {"status": "active"},
        },
    )


@app.post("/companies")
def create_company(
    request: Request,
    name: str = Form(...),
    legal_name: str = Form(""),
    customer_number: str = Form(""),
    industry: str = Form(""),
    status_value: str = Form("active", alias="status"),
    contact_name: str = Form(""),
    contact_email: str = Form(""),
    contact_phone: str = Form(""),
    billing_recipient_name: str = Form(""),
    billing_recipient_email: str = Form(""),
    billing_recipient_phone: str = Form(""),
    customer_supplier_number: str = Form(""),
    notes: str = Form(""),
    logo: UploadFile | None = File(None),
    _: dict[str, Any] = Depends(require_permission("companies.manage")),
):
    form_values = {
        "name": name,
        "legal_name": legal_name,
        "customer_number": customer_number,
        "industry": industry,
        "status": status_value,
        "contact_name": contact_name,
        "contact_email": contact_email,
        "contact_phone": contact_phone,
        "billing_recipient_name": billing_recipient_name,
        "billing_recipient_email": billing_recipient_email,
        "billing_recipient_phone": billing_recipient_phone,
        "customer_supplier_number": customer_supplier_number,
        "notes": notes,
    }
    try:
        if status_value not in COMPANY_STATUSES:
            raise ValueError("Bitte einen gültigen Status auswählen.")
        cleaned_name = required_text(name, "Name")
        cleaned_contact_name = required_text(contact_name, "Ansprechpartner Name")
        cleaned_contact_email = required_text(contact_email, "Ansprechpartner E-Mail")
        cleaned_contact_phone = required_text(contact_phone, "Ansprechpartner Telefonnummer")
        cleaned_billing_name = required_text(billing_recipient_name, "Rechnungsempfänger Name")
        cleaned_billing_email = required_text(billing_recipient_email, "Rechnungsempfänger E-Mail")
        cleaned_billing_phone = required_text(billing_recipient_phone, "Rechnungsempfänger Telefonnummer")
        logo_original_filename, logo_stored_filename = save_company_logo(logo)
    except (ValueError, OSError) as exc:
        return render(
            request,
            "company_form.html",
            {
                "form_action": "/companies",
                "cancel_url": "/companies",
                "form": form_values,
                "error": str(exc),
            },
            status_code=400,
        )

    timestamp = now_iso()
    with database.connect() as connection:
        cursor = connection.execute(
            """
            INSERT INTO companies (
                name, legal_name, customer_number, industry, status,
                contact_name, contact_email, contact_phone,
                billing_recipient_name, billing_recipient_email, billing_recipient_phone,
                customer_supplier_number,
                logo_original_filename, logo_stored_filename,
                notes, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cleaned_name,
                legal_name.strip(),
                customer_number.strip(),
                industry.strip(),
                status_value,
                cleaned_contact_name,
                cleaned_contact_email,
                cleaned_contact_phone,
                cleaned_billing_name,
                cleaned_billing_email,
                cleaned_billing_phone,
                customer_supplier_number.strip(),
                logo_original_filename,
                logo_stored_filename,
                notes.strip(),
                timestamp,
                timestamp,
            ),
        )
        company_id = cursor.lastrowid
        materialize_standard_characteristics(connection, "company", company_id)
    return redirect_to(f"/companies/{company_id}")


@app.get("/companies/{company_id}/edit")
def edit_company_form(
    request: Request,
    company_id: int,
    _: dict[str, Any] = Depends(require_permission("companies.manage")),
):
    company = fetch_one(
        "SELECT * FROM companies WHERE id = ?",
        (company_id,),
        "Unternehmen nicht gefunden.",
    )
    return render(
        request,
        "company_form.html",
        {
            "form_title": "Unternehmen bearbeiten",
            "form_action": f"/companies/{company_id}/update",
            "cancel_url": f"/companies/{company_id}",
            "form": dict(company),
        },
    )


@app.post("/companies/{company_id}/update")
def update_company(
    request: Request,
    company_id: int,
    name: str = Form(...),
    legal_name: str = Form(""),
    customer_number: str = Form(""),
    industry: str = Form(""),
    status_value: str = Form("active", alias="status"),
    contact_name: str = Form(""),
    contact_email: str = Form(""),
    contact_phone: str = Form(""),
    billing_recipient_name: str = Form(""),
    billing_recipient_email: str = Form(""),
    billing_recipient_phone: str = Form(""),
    customer_supplier_number: str = Form(""),
    notes: str = Form(""),
    logo: UploadFile | None = File(None),
    _: dict[str, Any] = Depends(require_permission("companies.manage")),
):
    existing = fetch_one(
        "SELECT * FROM companies WHERE id = ?",
        (company_id,),
        "Unternehmen nicht gefunden.",
    )
    form_values = {
        "id": company_id,
        "name": name,
        "legal_name": legal_name,
        "customer_number": customer_number,
        "industry": industry,
        "status": status_value,
        "contact_name": contact_name,
        "contact_email": contact_email,
        "contact_phone": contact_phone,
        "billing_recipient_name": billing_recipient_name,
        "billing_recipient_email": billing_recipient_email,
        "billing_recipient_phone": billing_recipient_phone,
        "customer_supplier_number": customer_supplier_number,
        "notes": notes,
        "logo_original_filename": existing["logo_original_filename"],
        "logo_stored_filename": existing["logo_stored_filename"],
    }
    try:
        if status_value not in COMPANY_STATUSES:
            raise ValueError("Bitte einen gültigen Status auswählen.")
        cleaned_name = required_text(name, "Name")
        cleaned_contact_name = required_text(contact_name, "Ansprechpartner Name")
        cleaned_contact_email = required_text(contact_email, "Ansprechpartner E-Mail")
        cleaned_contact_phone = required_text(contact_phone, "Ansprechpartner Telefonnummer")
        cleaned_billing_name = required_text(billing_recipient_name, "Rechnungsempfänger Name")
        cleaned_billing_email = required_text(billing_recipient_email, "Rechnungsempfänger E-Mail")
        cleaned_billing_phone = required_text(billing_recipient_phone, "Rechnungsempfänger Telefonnummer")
        new_logo_original_filename, new_logo_stored_filename = save_company_logo(logo)
    except (ValueError, OSError) as exc:
        return render(
            request,
            "company_form.html",
            {
                "form_title": "Unternehmen bearbeiten",
                "form_action": f"/companies/{company_id}/update",
                "cancel_url": f"/companies/{company_id}",
                "form": form_values,
                "error": str(exc),
            },
            status_code=400,
        )

    logo_original_filename = new_logo_original_filename or existing["logo_original_filename"]
    logo_stored_filename = new_logo_stored_filename or existing["logo_stored_filename"]
    timestamp = now_iso()
    with database.connect() as connection:
        result = connection.execute(
            """
            UPDATE companies
            SET name = ?,
                legal_name = ?,
                customer_number = ?,
                industry = ?,
                status = ?,
                contact_name = ?,
                contact_email = ?,
                contact_phone = ?,
                billing_recipient_name = ?,
                billing_recipient_email = ?,
                billing_recipient_phone = ?,
                customer_supplier_number = ?,
                logo_original_filename = ?,
                logo_stored_filename = ?,
                notes = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                cleaned_name,
                legal_name.strip(),
                customer_number.strip(),
                industry.strip(),
                status_value,
                cleaned_contact_name,
                cleaned_contact_email,
                cleaned_contact_phone,
                cleaned_billing_name,
                cleaned_billing_email,
                cleaned_billing_phone,
                customer_supplier_number.strip(),
                logo_original_filename,
                logo_stored_filename,
                notes.strip(),
                timestamp,
                company_id,
            ),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Unternehmen nicht gefunden.")
    return redirect_to(f"/companies/{company_id}")


@app.get("/companies/{company_id}/logo")
def company_logo(company_id: int, _: dict[str, Any] = Depends(require_permission("companies.view"))):
    company = fetch_one(
        "SELECT logo_original_filename, logo_stored_filename FROM companies WHERE id = ?",
        (company_id,),
        "Unternehmen nicht gefunden.",
    )
    if not company["logo_stored_filename"]:
        raise HTTPException(status_code=404, detail="Kein Unternehmenslogo hinterlegt.")
    path = database.LOGO_DIR / company["logo_stored_filename"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Unternehmenslogo nicht gefunden.")
    return FileResponse(
        path,
        media_type=logo_media_type(company["logo_stored_filename"]),
        filename=company["logo_original_filename"] or company["logo_stored_filename"],
    )


@app.post("/companies/{company_id}/delete")
def delete_company(
    company_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    with database.connect() as connection:
        company = connection.execute("SELECT id FROM companies WHERE id = ?", (company_id,)).fetchone()
        if company is None:
            raise HTTPException(status_code=404, detail="Unternehmen nicht gefunden.")
        dependency_count = connection.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM contracts WHERE company_id = ?)
                + (SELECT COUNT(*) FROM invoices WHERE company_id = ?)
            """,
            (company_id, company_id),
        ).fetchone()[0]
        if dependency_count:
            raise HTTPException(
                status_code=400,
                detail="Unternehmen mit abhängigen Verträgen oder Rechnungen können nicht gelöscht werden.",
            )
        connection.execute(
            "DELETE FROM characteristic_values WHERE target_type = 'company' AND target_id = ?",
            (company_id,),
        )
        connection.execute("DELETE FROM companies WHERE id = ?", (company_id,))
    return redirect_to("/companies")


@app.get("/companies/{company_id}")
def company_detail(
    request: Request,
    company_id: int,
    tab: str = Query("overview"),
    user: dict[str, Any] = Depends(require_permission("companies.view")),
):
    with database.connect() as connection:
        company = connection.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if company is None:
            raise HTTPException(status_code=404, detail="Unternehmen nicht gefunden.")
        company_dependency_count = connection.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM contracts WHERE company_id = ?)
                + (SELECT COUNT(*) FROM invoices WHERE company_id = ?)
            """,
            (company_id, company_id),
        ).fetchone()[0]
        contracts = connection.execute(
            """
            SELECT *
            FROM contracts
            WHERE company_id = ?
            ORDER BY start_date DESC
            """,
            (company_id,),
        ).fetchall()
        active_licenses = connection.execute(
            """
            SELECT licenses.*, license_types.datev_account,
                   contracts.id AS contract_id, contracts.contract_number,
                   contracts.title AS contract_title, contracts.currency,
                   contracts.license_price_increase_percent
            FROM licenses
            JOIN contracts ON contracts.id = licenses.contract_id
            JOIN license_types ON license_types.id = licenses.license_type_id
            WHERE contracts.company_id = ?
              AND licenses.status = 'active'
            ORDER BY contracts.contract_number, licenses.name
            """,
            (company_id,),
        ).fetchall()
        invoice_summary = {
            "total_cents": 0,
            "license_cents": 0,
            "service_cents": 0,
            "variable_cost_cents": 0,
            "flat_fee_cents": 0,
        }
        finalized_invoices: list[dict[str, Any]] = []
        if has_permission(user, "billing.create") or has_permission(user, "analytics.view"):
            invoice_total = connection.execute(
                """
                SELECT COALESCE(SUM(total_cents), 0)
                FROM invoices
                WHERE company_id = ?
                  AND status = 'finalized'
                """,
                (company_id,),
            ).fetchone()[0]
            invoice_summary["total_cents"] = invoice_total
            invoice_split_rows = connection.execute(
                """
                SELECT invoice_line_items.item_type,
                       COALESCE(SUM(invoice_line_items.amount_cents), 0) AS amount_cents
                FROM invoice_line_items
                JOIN invoices ON invoices.id = invoice_line_items.invoice_id
                WHERE invoices.company_id = ?
                  AND invoices.status = 'finalized'
                GROUP BY invoice_line_items.item_type
                """,
                (company_id,),
            ).fetchall()
            for row in invoice_split_rows:
                if row["item_type"] == "license":
                    invoice_summary["license_cents"] = row["amount_cents"]
                elif row["item_type"] == "service":
                    invoice_summary["service_cents"] = row["amount_cents"]
                elif row["item_type"] == "variable_cost":
                    invoice_summary["variable_cost_cents"] = row["amount_cents"]
                elif row["item_type"] == "flat_fee":
                    invoice_summary["flat_fee_cents"] = row["amount_cents"]
            finalized_invoices = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT invoices.*, contracts.contract_number, contracts.title AS contract_title
                    FROM invoices
                    JOIN contracts ON contracts.id = invoices.contract_id
                    WHERE invoices.company_id = ?
                      AND invoices.status = 'finalized'
                    ORDER BY COALESCE(invoices.datev_invoice_date, invoices.period_end) DESC,
                             invoices.id DESC
                    """,
                    (company_id,),
                ).fetchall()
            ]

        booked_hours = 0
        time_aggregates: list[dict[str, Any]] = []
        if has_permission(user, "time.approve"):
            booked_hours = connection.execute(
                """
                SELECT COALESCE(SUM(service_time_entries.hours), 0)
                FROM service_time_entries
                JOIN contracts ON contracts.id = service_time_entries.contract_id
                WHERE contracts.company_id = ?
                """,
                (company_id,),
            ).fetchone()[0]
            time_aggregates = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT contracts.id AS contract_id, contracts.contract_number,
                           contracts.title AS contract_title,
                           COALESCE(services.name, flat_fees.name) AS service_name,
                           CASE
                               WHEN service_time_entries.flat_fee_id IS NULL THEN 'Dienstleistung'
                               ELSE 'Pauschale'
                           END AS work_item_type,
                           COALESCE(service_types.datev_account, flat_fee_types.datev_account) AS datev_account,
                           service_time_entries.status,
                           COUNT(service_time_entries.id) AS entry_count,
                           COALESCE(SUM(service_time_entries.hours), 0) AS hours,
                           CAST(COALESCE(SUM(
                               CASE
                                   WHEN services.id IS NULL THEN 0
                                   ELSE ROUND(service_time_entries.hours * services.hourly_rate_cents)
                               END
                           ), 0) AS INTEGER) AS amount_cents,
                           MIN(COALESCE(service_time_entries.start_date, service_time_entries.work_date)) AS first_work_date,
                           MAX(COALESCE(service_time_entries.end_date, service_time_entries.work_date)) AS last_work_date
                    FROM service_time_entries
                    JOIN contracts ON contracts.id = service_time_entries.contract_id
                    LEFT JOIN services ON services.id = service_time_entries.service_id
                    LEFT JOIN service_types ON service_types.id = services.service_type_id
                    LEFT JOIN flat_fees ON flat_fees.id = service_time_entries.flat_fee_id
                    LEFT JOIN flat_fee_types ON flat_fee_types.id = flat_fees.flat_fee_type_id
                    WHERE contracts.company_id = ?
                    GROUP BY contracts.id,
                             contracts.contract_number,
                             contracts.title,
                             service_time_entries.flat_fee_id,
                             services.id,
                             services.name,
                             flat_fees.id,
                             flat_fees.name,
                             service_types.datev_account,
                             flat_fee_types.datev_account,
                             service_time_entries.status
                    ORDER BY contracts.contract_number,
                             COALESCE(services.name, flat_fees.name),
                             service_time_entries.status
                    """,
                    (company_id,),
                ).fetchall()
            ]

    active_license_items = [dict(row) for row in active_licenses]
    license_quantity = sum(item["quantity"] or 0 for item in active_license_items)
    active_license_arr = 0
    for item in active_license_items:
        enrich_license_price_fields(item, item)
        item["billing_summary"] = license_billing_strategy_summary(item)
        active_license_arr += item["annual_total_cents"]

    company_metrics = {
        "active_license_count": len(active_license_items),
        "active_license_quantity": license_quantity,
        "active_license_arr_cents": active_license_arr,
        "booked_hours": booked_hours,
    }
    available_tabs = {"overview", "contracts", "licenses"}
    if has_permission(user, "billing.create") or has_permission(user, "analytics.view"):
        available_tabs.add("invoices")
    if has_permission(user, "time.approve"):
        available_tabs.add("time")
    active_company_tab = tab if tab in available_tabs else "overview"
    return render(
        request,
        "company_detail.html",
        {
            "company": dict(company),
            "company_can_delete": company_dependency_count == 0,
            "contracts": [dict(row) for row in contracts],
            "active_licenses": active_license_items,
            "invoice_summary": invoice_summary,
            "finalized_invoices": finalized_invoices,
            "time_aggregates": time_aggregates,
            "company_metrics": company_metrics,
            "active_company_tab": active_company_tab,
            "characteristics": list_characteristics("company", company_id),
            "characteristic_definitions": list_characteristic_definitions("company"),
        },
    )


@app.post("/companies/{company_id}/characteristics")
def set_company_characteristic(
    company_id: int,
    definition_id: int = Form(...),
    value_text: str = Form(...),
    _: dict[str, Any] = Depends(require_permission("characteristics.manage")),
):
    set_characteristic_value("company", company_id, definition_id, value_text)
    return redirect_to(f"/companies/{company_id}")


@app.get("/contracts")
def contracts_index(
    request: Request, expiring: bool = False, _: dict[str, Any] = Depends(require_permission("contracts.view"))
):
    settings = app_settings()
    with database.connect() as connection:
        contracts = connection.execute(
            """
            SELECT contracts.*, companies.id AS company_id, companies.name AS company_name,
                   companies.logo_stored_filename AS company_logo_stored_filename,
                   COUNT(licenses.id) AS license_count
            FROM contracts
            JOIN companies ON companies.id = contracts.company_id
            LEFT JOIN licenses ON licenses.contract_id = contracts.id
            GROUP BY contracts.id,
                     companies.id,
                     companies.name,
                     companies.logo_stored_filename
            ORDER BY companies.name, contracts.start_date DESC
            """
        ).fetchall()
        service_volumes = contracted_service_summaries(connection)
    contract_items = [dict(row) for row in contracts]
    if expiring:
        start, end = expiring_window(settings["contract_end_notification_days"])
        contract_items = sorted(
            (row for row in contract_items if row["status"] == "active" and start <= (row["end_date"] or "") <= end),
            key=lambda row: row["end_date"],
        )
    for contract in contract_items:
        contract.update(
            service_volumes.get(
                contract["id"],
                {
                    "contracted_service_hours": 0,
                    "contracted_service_cents": 0,
                    "free_service_hours": 0,
                    "free_service_cents": 0,
                },
            )
        )
        contract["contracted_service_days"] = (
            Decimal(str(contract["contracted_service_hours"])) / settings["workday_hours"]
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        contract["free_service_days"] = (
            Decimal(str(contract["free_service_hours"])) / settings["workday_hours"]
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        contract["free_service_percent"] = percent(
            contract["free_service_cents"],
            contract["contracted_service_cents"],
        )
    return render(request, "contracts.html", {"contracts": contract_items, "expiring": expiring})


@app.get("/licenses")
def licenses_index(request: Request, _: dict[str, Any] = Depends(require_permission("contracts.view"))):
    with database.connect() as connection:
        licenses = connection.execute(
            """
            SELECT licenses.*, license_types.datev_account,
                   contracts.id AS contract_id, contracts.contract_number, contracts.title AS contract_title,
                   contracts.currency, contracts.license_price_increase_percent,
                   companies.id AS company_id, companies.name AS company_name,
                   companies.logo_stored_filename AS company_logo_stored_filename
            FROM licenses
            JOIN contracts ON contracts.id = licenses.contract_id
            JOIN companies ON companies.id = contracts.company_id
            LEFT JOIN license_types ON license_types.id = licenses.license_type_id
            ORDER BY companies.name, contracts.contract_number, licenses.name
            """
        ).fetchall()
    license_items = [dict(row) for row in licenses]
    for item in license_items:
        enrich_license_price_fields(item, item)
        item["billing_summary"] = license_billing_strategy_summary(item)
    return render(request, "licenses.html", {"licenses": license_items})


@app.get("/services")
def services_index(request: Request, _: dict[str, Any] = Depends(require_permission("contracts.view"))):
    settings = app_settings()
    with database.connect() as connection:
        services = connection.execute(
            """
            SELECT services.*, service_types.datev_account,
                   contracts.id AS contract_id, contracts.contract_number, contracts.title AS contract_title,
                   contracts.currency,
                   companies.id AS company_id, companies.name AS company_name,
                   companies.logo_stored_filename AS company_logo_stored_filename
            FROM services
            JOIN contracts ON contracts.id = services.contract_id
            JOIN companies ON companies.id = contracts.company_id
            LEFT JOIN service_types ON service_types.id = services.service_type_id
            ORDER BY companies.name, contracts.contract_number, services.name
            """
        ).fetchall()
    service_items = [dict(row) for row in services]
    for item in service_items:
        contracted_hours = item.get("contracted_hours")
        item["contracted_days"] = None
        item["contracted_volume_cents"] = 0
        if contracted_hours is not None:
            hours = Decimal(str(contracted_hours))
            item["contracted_days"] = (hours / settings["workday_hours"]).quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP,
            )
            item["contracted_volume_cents"] = cents_from_decimal(hours * Decimal(item["hourly_rate_cents"]))
    return render(request, "services.html", {"services": service_items})


@app.get("/flat-fees")
def flat_fees_index(request: Request, _: dict[str, Any] = Depends(require_permission("contracts.view"))):
    with database.connect() as connection:
        flat_fees = connection.execute(
            """
            SELECT flat_fees.*, flat_fee_types.datev_account,
                   contracts.id AS contract_id, contracts.contract_number, contracts.title AS contract_title,
                   contracts.currency,
                   companies.id AS company_id, companies.name AS company_name,
                   companies.logo_stored_filename AS company_logo_stored_filename
            FROM flat_fees
            JOIN contracts ON contracts.id = flat_fees.contract_id
            JOIN companies ON companies.id = contracts.company_id
            LEFT JOIN flat_fee_types ON flat_fee_types.id = flat_fees.flat_fee_type_id
            ORDER BY companies.name, contracts.contract_number, flat_fees.name
            """
        ).fetchall()
    return render(request, "flat_fees.html", {"flat_fees": [dict(row) for row in flat_fees]})


def first_or_selected_contract(contract_id: int | None, contracts: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not contracts:
        return None
    available_ids = {item["id"] for item in contracts}
    selected_id = contract_id if contract_id in available_ids else contracts[0]["id"]
    return contract_item_form_base(selected_id)


@app.get("/licenses/new")
def new_global_license_form(
    request: Request,
    contract_id: int | None = Query(None),
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    contracts = contract_options()
    contract = first_or_selected_contract(contract_id, contracts)
    if contract is None:
        raise HTTPException(status_code=400, detail="Bitte zuerst einen Vertrag anlegen.")
    return render(
        request,
        "license_form.html",
        {
            "form_title": "Lizenz anlegen",
            "submit_label": "Lizenz speichern",
            "show_status": False,
            "contracts": contracts,
            "license": {
                "company_name": "Stammdaten",
                "contract_title": "Vertrag auswählen",
                "contract_id": contract["id"],
                "currency": contract["currency"],
                "license_type_id": None,
                "annual_amount_cents": 0,
                "quantity": 1,
                "start_date": contract["start_date"],
                "end_date": "",
                "billing_frequency": contract["license_billing_frequency"],
                "billing_strategy": "standard",
                "first_year_billing_frequency": contract["license_billing_frequency"],
                "renewal_billing_frequency": contract["license_billing_frequency"],
                "status": "active",
                "notes": "",
            },
            "license_types": license_type_options(),
            "form_action": "/licenses",
            "cancel_url": "/licenses",
        },
    )


@app.post("/licenses")
def create_global_license(
    contract_id: int = Form(...),
    license_type_id: int = Form(...),
    annual_amount: str = Form(...),
    quantity: str = Form("1"),
    start_date: str = Form(...),
    end_date: str = Form(""),
    billing_frequency: str = Form(""),
    billing_strategy: str = Form("standard"),
    first_year_billing_frequency: str = Form(""),
    renewal_billing_frequency: str = Form(""),
    notes: str = Form(""),
    user: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    create_license(
        contract_id,
        license_type_id,
        annual_amount,
        quantity,
        start_date,
        end_date,
        billing_frequency,
        billing_strategy,
        first_year_billing_frequency,
        renewal_billing_frequency,
        notes,
        user,
    )
    return redirect_to("/licenses")


@app.get("/services/new")
def new_global_service_form(
    request: Request,
    contract_id: int | None = Query(None),
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    contracts = contract_options()
    contract = first_or_selected_contract(contract_id, contracts)
    if contract is None:
        raise HTTPException(status_code=400, detail="Bitte zuerst einen Vertrag anlegen.")
    return render(
        request,
        "service_form.html",
        {
            "form_title": "Dienstleistung anlegen",
            "submit_label": "Dienstleistung speichern",
            "show_status": False,
            "contracts": contracts,
            "service": {
                "company_name": "Stammdaten",
                "contract_title": "Vertrag auswählen",
                "contract_id": contract["id"],
                "currency": contract["currency"],
                "service_type_id": None,
                "name": "",
                "hourly_rate_cents": contract["service_hourly_rate_cents"],
                "contracted_hours": None,
                "billing_frequency": contract["service_billing_frequency"],
                "status": "active",
                "notes": "",
            },
            "service_types": service_type_options(),
            "form_action": "/services",
            "cancel_url": "/services",
        },
    )


@app.post("/services")
def create_global_service(
    contract_id: int = Form(...),
    service_type_id: int = Form(...),
    name: str = Form(""),
    hourly_rate: str = Form(...),
    contracted_hours: str = Form(""),
    billing_frequency: str = Form(""),
    notes: str = Form(""),
    user: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    create_service(
        contract_id,
        service_type_id,
        name,
        hourly_rate,
        contracted_hours,
        billing_frequency,
        notes,
        user,
    )
    return redirect_to("/services")


@app.get("/flat-fees/new")
def new_global_flat_fee_form(
    request: Request,
    contract_id: int | None = Query(None),
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    contracts = contract_options()
    contract = first_or_selected_contract(contract_id, contracts)
    if contract is None:
        raise HTTPException(status_code=400, detail="Bitte zuerst einen Vertrag anlegen.")
    return render(
        request,
        "flat_fee_form.html",
        {
            "form_title": "Pauschale anlegen",
            "submit_label": "Pauschale speichern",
            "show_status": False,
            "contracts": contracts,
            "item": {
                "company_name": "Stammdaten",
                "contract_title": "Vertrag auswählen",
                "contract_id": contract["id"],
                "currency": contract["currency"],
                "flat_fee_type_id": None,
                "amount_cents": 0,
                "fee_kind": "work_package",
                "start_date": contract["start_date"],
                "end_date": "",
                "billing_frequency": "once",
                "success_condition": "",
                "expected_success_date": "",
                "success_date": "",
                "approval_status": "not_applicable",
                "status": "active",
                "notes": "",
            },
            "flat_fee_types": flat_fee_type_options(),
            "form_action": "/flat-fees",
            "cancel_url": "/flat-fees",
        },
    )


@app.post("/flat-fees")
def create_global_flat_fee(
    contract_id: int = Form(...),
    flat_fee_type_id: int = Form(...),
    amount: str = Form(...),
    fee_kind: str = Form("work_package"),
    start_date: str = Form(...),
    end_date: str = Form(""),
    billing_frequency: str = Form("once"),
    success_condition: str = Form(""),
    expected_success_date: str = Form(""),
    success_date: str = Form(""),
    approval_status: str = Form("not_applicable"),
    notes: str = Form(""),
    user: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    create_flat_fee(
        contract_id,
        flat_fee_type_id,
        amount,
        fee_kind,
        start_date,
        end_date,
        billing_frequency,
        success_condition,
        expected_success_date,
        success_date,
        approval_status,
        notes,
        user,
    )
    return redirect_to("/flat-fees")


@app.get("/contracts/new")
def contract_form(
    request: Request,
    company_id: int | None = Query(None),
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    companies = company_options()
    form_values = {
        "company_id": company_id,
        "status": "active",
        "start_date": today_iso(),
        "license_billing_frequency": "quarterly",
        "service_billing_frequency": "monthly",
        "variable_billing_frequency": "monthly",
        "license_price_increase_percent": "8",
        "vat_treatment": "standard",
        "currency": "EUR",
        "service_hourly_rate": "0,00",
    }
    apply_company_contact_defaults(form_values, company_contact_defaults(company_id))
    return render(
        request,
        "contract_form.html",
        {
            "companies": companies,
            "form_action": "/contracts",
            "form": form_values,
        },
    )


@app.post("/contracts")
def create_contract(
    request: Request,
    company_id: int = Form(...),
    contract_number: str = Form(...),
    title: str = Form(...),
    status_value: str = Form("active", alias="status"),
    start_date: str = Form(...),
    end_date: str = Form(""),
    license_billing_frequency: str = Form("quarterly"),
    service_billing_frequency: str = Form("monthly"),
    variable_billing_frequency: str = Form("monthly"),
    service_hourly_rate: str = Form(""),
    license_price_increase_percent: str = Form(""),
    vat_treatment: str = Form(""),
    contact_name: str = Form(""),
    contact_email: str = Form(""),
    contact_phone: str = Form(""),
    billing_recipient_name: str = Form(""),
    billing_recipient_email: str = Form(""),
    billing_recipient_phone: str = Form(""),
    customer_order_number: str = Form(""),
    erp_reference_number: str = Form(""),
    currency: str = Form("EUR"),
    notes: str = Form(""),
    document: UploadFile | None = File(None),
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    form_values = {
        "company_id": company_id,
        "contract_number": contract_number,
        "title": title,
        "status": status_value,
        "start_date": start_date,
        "end_date": end_date,
        "license_billing_frequency": license_billing_frequency,
        "service_billing_frequency": service_billing_frequency,
        "variable_billing_frequency": variable_billing_frequency,
        "service_hourly_rate": service_hourly_rate,
        "license_price_increase_percent": license_price_increase_percent,
        "vat_treatment": vat_treatment,
        "contact_name": contact_name,
        "contact_email": contact_email,
        "contact_phone": contact_phone,
        "billing_recipient_name": billing_recipient_name,
        "billing_recipient_email": billing_recipient_email,
        "billing_recipient_phone": billing_recipient_phone,
        "customer_order_number": customer_order_number,
        "erp_reference_number": erp_reference_number,
        "currency": currency,
        "notes": notes,
    }
    try:
        company = company_contact_defaults(company_id)
        if company is None:
            raise ValueError("Unternehmen nicht gefunden.")
        apply_company_contact_defaults(form_values, company)
        if status_value not in CONTRACT_STATUSES:
            raise ValueError("Bitte einen gültigen Status auswählen.")
        license_billing_frequency = validate_billing_frequency(license_billing_frequency, "quarterly")
        service_billing_frequency = validate_billing_frequency(service_billing_frequency, "monthly")
        variable_billing_frequency = validate_billing_frequency(variable_billing_frequency, "monthly")
        cleaned_service_rate = required_text(service_hourly_rate, f"Standard-{rate_unit_label()}")
        cleaned_price_increase = required_text(
            license_price_increase_percent,
            "Preissteigerung Lizenzkosten ab 2. Jahr",
        )
        selected_vat_treatment = validate_vat_treatment(required_text(vat_treatment, "Umsatzsteuer"))
        parsed_price_increase = parse_percent(cleaned_price_increase, Decimal("8"))
        cleaned_contact_name = required_text(form_values.get("contact_name"), "Ansprechpartner Name")
        cleaned_contact_email = required_text(form_values.get("contact_email"), "Ansprechpartner E-Mail")
        cleaned_contact_phone = required_text(form_values.get("contact_phone"), "Ansprechpartner Telefonnummer")
        cleaned_billing_name = required_text(form_values.get("billing_recipient_name"), "Rechnungsempfänger Name")
        cleaned_billing_email = required_text(form_values.get("billing_recipient_email"), "Rechnungsempfänger E-Mail")
        cleaned_billing_phone = required_text(form_values.get("billing_recipient_phone"), "Rechnungsempfänger Telefonnummer")
        service_hourly_rate_cents = parse_rate_to_hourly_cents(cleaned_service_rate)
        parsed_start = parse_iso_date(start_date)
        if parsed_start is None:
            raise ValueError("Bitte ein Startdatum angeben.")
        parsed_end = parse_iso_date(end_date)
        if parsed_end and parsed_end < parsed_start:
            raise ValueError("Enddatum darf nicht vor dem Startdatum liegen.")
        original_filename, stored_filename = save_contract_pdf(document)
    except (ValueError, OSError) as exc:
        return render(
            request,
            "contract_form.html",
            {
                "companies": company_options(),
                "form_action": "/contracts",
                "form": form_values,
                "error": str(exc),
            },
            status_code=400,
        )

    timestamp = now_iso()
    with database.connect() as connection:
        cursor = connection.execute(
            """
            INSERT INTO contracts (
                company_id, contract_number, title, status, start_date, end_date,
                license_billing_frequency, service_billing_frequency, variable_billing_frequency,
                service_hourly_rate_cents, license_price_increase_percent, vat_treatment,
                contact_name, contact_email, contact_phone,
                billing_recipient_name, billing_recipient_email, billing_recipient_phone,
                customer_order_number, erp_reference_number,
                currency, original_filename, stored_filename, notes, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                company_id,
                contract_number.strip(),
                title.strip(),
                status_value,
                parsed_start.isoformat(),
                parsed_end.isoformat() if parsed_end else None,
                license_billing_frequency,
                service_billing_frequency,
                variable_billing_frequency,
                service_hourly_rate_cents,
                str(parsed_price_increase),
                selected_vat_treatment,
                cleaned_contact_name,
                cleaned_contact_email,
                cleaned_contact_phone,
                cleaned_billing_name,
                cleaned_billing_email,
                cleaned_billing_phone,
                customer_order_number.strip(),
                erp_reference_number.strip(),
                currency.strip().upper()[:3] or "EUR",
                original_filename,
                stored_filename,
                notes.strip(),
                timestamp,
                timestamp,
            ),
        )
        contract_id = cursor.lastrowid
        materialize_standard_characteristics(connection, "contract", contract_id)
    return redirect_to(f"/contracts/{contract_id}")


@app.get("/contracts/{contract_id}/edit")
def edit_contract_form(
    request: Request,
    contract_id: int,
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    contract = fetch_one(
        "SELECT * FROM contracts WHERE id = ?",
        (contract_id,),
        "Vertrag nicht gefunden.",
    )
    form_values = dict(contract)
    form_values["service_hourly_rate"] = rate_input(form_values.get("service_hourly_rate_cents"))
    form_values["license_price_increase_percent"] = form_values.get("license_price_increase_percent") or "8"
    form_values["vat_treatment"] = form_values.get("vat_treatment") or "standard"
    apply_company_contact_defaults(form_values, company_contact_defaults(form_values.get("company_id")))
    return render(
        request,
        "contract_form.html",
        {
            "form_title": "Vertrag bearbeiten",
            "companies": company_options(),
            "form_action": f"/contracts/{contract_id}/update",
            "cancel_url": f"/contracts/{contract_id}",
            "form": form_values,
        },
    )


@app.post("/contracts/{contract_id}/update")
def update_contract(
    request: Request,
    contract_id: int,
    company_id: int = Form(...),
    contract_number: str = Form(...),
    title: str = Form(...),
    status_value: str = Form("active", alias="status"),
    start_date: str = Form(...),
    end_date: str = Form(""),
    license_billing_frequency: str = Form("quarterly"),
    service_billing_frequency: str = Form("monthly"),
    variable_billing_frequency: str = Form("monthly"),
    service_hourly_rate: str = Form(""),
    license_price_increase_percent: str = Form(""),
    vat_treatment: str = Form(""),
    contact_name: str = Form(""),
    contact_email: str = Form(""),
    contact_phone: str = Form(""),
    billing_recipient_name: str = Form(""),
    billing_recipient_email: str = Form(""),
    billing_recipient_phone: str = Form(""),
    customer_order_number: str = Form(""),
    erp_reference_number: str = Form(""),
    currency: str = Form("EUR"),
    notes: str = Form(""),
    document: UploadFile | None = File(None),
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    existing = fetch_one(
        "SELECT * FROM contracts WHERE id = ?",
        (contract_id,),
        "Vertrag nicht gefunden.",
    )
    form_values = {
        "id": contract_id,
        "company_id": company_id,
        "contract_number": contract_number,
        "title": title,
        "status": status_value,
        "start_date": start_date,
        "end_date": end_date,
        "license_billing_frequency": license_billing_frequency,
        "service_billing_frequency": service_billing_frequency,
        "variable_billing_frequency": variable_billing_frequency,
        "service_hourly_rate": service_hourly_rate,
        "license_price_increase_percent": license_price_increase_percent,
        "vat_treatment": vat_treatment,
        "contact_name": contact_name,
        "contact_email": contact_email,
        "contact_phone": contact_phone,
        "billing_recipient_name": billing_recipient_name,
        "billing_recipient_email": billing_recipient_email,
        "billing_recipient_phone": billing_recipient_phone,
        "customer_order_number": customer_order_number,
        "erp_reference_number": erp_reference_number,
        "currency": currency,
        "notes": notes,
        "original_filename": existing["original_filename"],
    }

    try:
        company = company_contact_defaults(company_id)
        if company is None:
            raise ValueError("Unternehmen nicht gefunden.")
        apply_company_contact_defaults(form_values, company)
        if status_value not in CONTRACT_STATUSES:
            raise ValueError("Bitte einen gültigen Status auswählen.")
        license_billing_frequency = validate_billing_frequency(license_billing_frequency, "quarterly")
        service_billing_frequency = validate_billing_frequency(service_billing_frequency, "monthly")
        variable_billing_frequency = validate_billing_frequency(variable_billing_frequency, "monthly")
        cleaned_service_rate = required_text(service_hourly_rate, f"Standard-{rate_unit_label()}")
        cleaned_price_increase = required_text(
            license_price_increase_percent,
            "Preissteigerung Lizenzkosten ab 2. Jahr",
        )
        selected_vat_treatment = validate_vat_treatment(required_text(vat_treatment, "Umsatzsteuer"))
        parsed_price_increase = parse_percent(cleaned_price_increase, Decimal("8"))
        cleaned_contact_name = required_text(form_values.get("contact_name"), "Ansprechpartner Name")
        cleaned_contact_email = required_text(form_values.get("contact_email"), "Ansprechpartner E-Mail")
        cleaned_contact_phone = required_text(form_values.get("contact_phone"), "Ansprechpartner Telefonnummer")
        cleaned_billing_name = required_text(form_values.get("billing_recipient_name"), "Rechnungsempfänger Name")
        cleaned_billing_email = required_text(form_values.get("billing_recipient_email"), "Rechnungsempfänger E-Mail")
        cleaned_billing_phone = required_text(form_values.get("billing_recipient_phone"), "Rechnungsempfänger Telefonnummer")
        service_hourly_rate_cents = parse_rate_to_hourly_cents(cleaned_service_rate)
        parsed_start = parse_iso_date(start_date)
        if parsed_start is None:
            raise ValueError("Bitte ein Startdatum angeben.")
        parsed_end = parse_iso_date(end_date)
        if parsed_end and parsed_end < parsed_start:
            raise ValueError("Enddatum darf nicht vor dem Startdatum liegen.")
        new_original_filename, new_stored_filename = save_contract_pdf(document)
    except (ValueError, OSError) as exc:
        return render(
            request,
            "contract_form.html",
            {
                "form_title": "Vertrag bearbeiten",
                "companies": company_options(),
                "form_action": f"/contracts/{contract_id}/update",
                "cancel_url": f"/contracts/{contract_id}",
                "form": form_values,
                "error": str(exc),
            },
            status_code=400,
        )

    original_filename = new_original_filename or existing["original_filename"]
    stored_filename = new_stored_filename or existing["stored_filename"]
    timestamp = now_iso()
    with database.connect() as connection:
        connection.execute(
            """
            UPDATE contracts
            SET company_id = ?,
                contract_number = ?,
                title = ?,
                status = ?,
                start_date = ?,
                end_date = ?,
                license_billing_frequency = ?,
                service_billing_frequency = ?,
                variable_billing_frequency = ?,
                service_hourly_rate_cents = ?,
                license_price_increase_percent = ?,
                vat_treatment = ?,
                contact_name = ?,
                contact_email = ?,
                contact_phone = ?,
                billing_recipient_name = ?,
                billing_recipient_email = ?,
                billing_recipient_phone = ?,
                customer_order_number = ?,
                erp_reference_number = ?,
                currency = ?,
                original_filename = ?,
                stored_filename = ?,
                notes = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                company_id,
                contract_number.strip(),
                title.strip(),
                status_value,
                parsed_start.isoformat(),
                parsed_end.isoformat() if parsed_end else None,
                license_billing_frequency,
                service_billing_frequency,
                variable_billing_frequency,
                service_hourly_rate_cents,
                str(parsed_price_increase),
                selected_vat_treatment,
                cleaned_contact_name,
                cleaned_contact_email,
                cleaned_contact_phone,
                cleaned_billing_name,
                cleaned_billing_email,
                cleaned_billing_phone,
                customer_order_number.strip(),
                erp_reference_number.strip(),
                currency.strip().upper()[:3] or "EUR",
                original_filename,
                stored_filename,
                notes.strip(),
                timestamp,
                contract_id,
            ),
        )
        connection.execute(
            """
            UPDATE invoices
            SET company_id = ?
            WHERE contract_id = ?
            """,
            (company_id, contract_id),
        )
    return redirect_to(f"/contracts/{contract_id}")


@app.post("/contracts/{contract_id}/delete")
def delete_contract(
    contract_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    with database.connect() as connection:
        contract = connection.execute("SELECT id FROM contracts WHERE id = ?", (contract_id,)).fetchone()
        if contract is None:
            raise HTTPException(status_code=404, detail="Vertrag nicht gefunden.")
        dependency_count = connection.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM licenses WHERE contract_id = ?)
                + (SELECT COUNT(*) FROM services WHERE contract_id = ?)
                + (SELECT COUNT(*) FROM variable_costs WHERE contract_id = ?)
                + (SELECT COUNT(*) FROM flat_fees WHERE contract_id = ?)
                + (SELECT COUNT(*) FROM service_time_entries WHERE contract_id = ?)
                + (SELECT COUNT(*) FROM invoices WHERE contract_id = ?)
            """,
            (contract_id, contract_id, contract_id, contract_id, contract_id, contract_id),
        ).fetchone()[0]
        if dependency_count:
            raise HTTPException(
                status_code=400,
                detail="Verträge mit abhängigen Positionen, Stunden oder Rechnungen können nicht gelöscht werden.",
            )
        connection.execute(
            "DELETE FROM characteristic_values WHERE target_type = 'contract' AND target_id = ?",
            (contract_id,),
        )
        connection.execute("DELETE FROM contracts WHERE id = ?", (contract_id,))
        connection.execute("DELETE FROM api_key_contracts WHERE contract_id = ?", (contract_id,))
    return redirect_to("/contracts")


def contract_timeline(bundle: dict[str, Any], today: date, include_billing: bool) -> dict[str, Any]:
    contract = bundle["contract"]
    start = parse_iso_date(contract["start_date"]) or today
    end = parse_iso_date(contract["end_date"])
    duration = (end - start).days if end else 0
    elapsed = (today - start).days
    progress = percent(elapsed, duration) if duration > 0 else (100 if end and today >= end else 0)
    events = []
    remaining = (end - today).days if end else None
    if contract["status"] == "active" and (end is None or end >= today):
        horizon = min(add_months(today, 12), end or date.max)
        if include_billing:
            lead = timedelta(days=app_settings()["license_billable_lead_days"])
            # Use the same reservations, lead time and bonus approvals as /billing.
            due = defaultdict(set)
            for builder in (license_billing_lines, variable_cost_billing_lines, flat_fee_billing_lines):
                for line in builder(contract, start, horizon):
                    when = line["period_start"]
                    if line["item_type"] == "license":
                        when -= lead
                    if when <= horizon:
                        due[max(today, when)].add(item_type_label(line["item_type"]))
            for line in service_billing_lines(contract, start, today):
                due[today].add(item_type_label(line["item_type"]))
            for when, types in due.items():
                events.append({
                    "date": when, "kind": "billing",
                    "title": "Jetzt abrechenbar" if when == today else "Abrechenbar ab",
                    "description": ", ".join(sorted(types)),
                })

        for item in bundle["licenses"]:
            if item["status"] != "active":
                continue
            anchor = parse_iso_date(item["start_date"]) or start
            anniversary = add_months(anchor, 12 * (completed_license_years(anchor, today) + 1))
            if anniversary > min(horizon, parse_iso_date(item["end_date"]) or date.max) or anniversary < start:
                continue
            if item["billing_strategy"] == "first_year_then_renewal":
                if item["renewal_billing_frequency"] == "once" and anniversary > add_months(anchor, 12):
                    continue
            elif (item["billing_frequency"] or contract["license_billing_frequency"]) == "once":
                continue
            current = license_current_annual_amount_cents(item, contract, today)
            increased = license_current_annual_amount_cents(item, contract, anniversary)
            if increased <= current:
                continue
            events.append({
                "date": anniversary, "kind": "price", "title": "Lizenzpreis steigt",
                "description": f"{item['name']} · {money(increased, contract['currency'])} pro Lizenz/Jahr",
            })
    return {
        "start": start, "end": end, "progress": progress, "remaining": remaining,
        "events": sorted(events, key=lambda event: event["date"]),
    }


@app.get("/contracts/{contract_id}")
def contract_detail(
    request: Request,
    contract_id: int,
    tab: str = Query("overview"),
    user: dict[str, Any] = Depends(require_permission("contracts.view")),
):
    active_contract_tab = (
        tab
        if tab in {"overview", "invoices", "licenses", "services", "flat_fees", "variable_costs", "time_entries"}
        else "overview"
    )
    bundle = fetch_contract_bundle(contract_id)
    bundle["active_contract_tab"] = active_contract_tab
    if active_contract_tab == "overview":
        bundle["timeline"] = contract_timeline(bundle, date.today(), has_permission(user, "billing.create"))
    return render(request, "contract_detail.html", bundle)


@app.get("/contracts/{contract_id}/document")
def contract_document(contract_id: int, _: dict[str, Any] = Depends(require_permission("contracts.view"))):
    contract = fetch_one(
        "SELECT * FROM contracts WHERE id = ?",
        (contract_id,),
        "Vertrag nicht gefunden.",
    )
    if not contract["stored_filename"]:
        raise HTTPException(status_code=404, detail="Kein Vertragsdokument hinterlegt.")
    path = database.UPLOAD_DIR / contract["stored_filename"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Vertragsdokument nicht gefunden.")
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=contract["original_filename"],
        headers={"Content-Disposition": f"inline; filename=\"{contract['original_filename']}\""},
    )


def contract_item_form_base(contract_id: int) -> dict[str, Any]:
    with database.connect() as connection:
        contract = connection.execute(
            """
            SELECT contracts.*, companies.name AS company_name
            FROM contracts
            JOIN companies ON companies.id = contracts.company_id
            WHERE contracts.id = ?
            """,
            (contract_id,),
        ).fetchone()
    if contract is None:
        raise HTTPException(status_code=404, detail="Vertrag nicht gefunden.")
    return dict(contract)


@app.get("/contracts/{contract_id}/licenses/new")
def new_license_form(
    request: Request,
    contract_id: int,
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    contract = contract_item_form_base(contract_id)
    return render(
        request,
        "license_form.html",
        {
            "form_title": "Lizenz hinzufügen",
            "submit_label": "Lizenz speichern",
            "show_status": False,
            "license": {
                "company_name": contract["company_name"],
                "contract_title": contract["title"],
                "contract_id": contract_id,
                "currency": contract["currency"],
                "license_type_id": None,
                "annual_amount_cents": 0,
                "quantity": 1,
                "start_date": contract["start_date"],
                "end_date": "",
                "billing_frequency": contract["license_billing_frequency"],
                "billing_strategy": "standard",
                "first_year_billing_frequency": contract["license_billing_frequency"],
                "renewal_billing_frequency": contract["license_billing_frequency"],
                "status": "active",
                "notes": "",
            },
            "license_types": license_type_options(),
            "form_action": f"/contracts/{contract_id}/licenses",
            "cancel_url": contract_section_path(contract_id, "licenses"),
        },
    )


@app.get("/contracts/{contract_id}/services/new")
def new_service_form(
    request: Request,
    contract_id: int,
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    contract = contract_item_form_base(contract_id)
    return render(
        request,
        "service_form.html",
        {
            "form_title": "Dienstleistung hinzufügen",
            "submit_label": "Dienstleistung speichern",
            "show_status": False,
            "service": {
                "company_name": contract["company_name"],
                "contract_title": contract["title"],
                "contract_id": contract_id,
                "currency": contract["currency"],
                "service_type_id": None,
                "name": "",
                "hourly_rate_cents": contract["service_hourly_rate_cents"],
                "contracted_hours": None,
                "billing_frequency": contract["service_billing_frequency"],
                "status": "active",
                "notes": "",
            },
            "service_types": service_type_options(),
            "form_action": f"/contracts/{contract_id}/services",
            "cancel_url": contract_section_path(contract_id, "services"),
        },
    )


@app.get("/contracts/{contract_id}/variable-costs/new")
def new_variable_cost_form(
    request: Request,
    contract_id: int,
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    contract = contract_item_form_base(contract_id)
    return render(
        request,
        "variable_cost_form.html",
        {
            "form_title": "Variablen Kostensatz hinzufügen",
            "submit_label": "Kostensatz speichern",
            "show_status": False,
            "item": {
                "company_name": contract["company_name"],
                "contract_title": contract["title"],
                "contract_id": contract_id,
                "currency": contract["currency"],
                "name": "",
                "description": "",
                "datev_account": "",
                "rate_cents": 0,
                "quantity": 1,
                "unit": "Einheit",
                "start_date": contract["start_date"],
                "end_date": "",
                "billing_frequency": contract["variable_billing_frequency"],
                "status": "active",
                "notes": "",
            },
            "form_action": f"/contracts/{contract_id}/variable-costs",
            "cancel_url": contract_section_path(contract_id, "variable-costs"),
        },
    )


@app.get("/contracts/{contract_id}/flat-fees/new")
def new_flat_fee_form(
    request: Request,
    contract_id: int,
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    contract = contract_item_form_base(contract_id)
    return render(
        request,
        "flat_fee_form.html",
        {
            "form_title": "Pauschale hinzufügen",
            "submit_label": "Pauschale speichern",
            "show_status": False,
            "item": {
                "company_name": contract["company_name"],
                "contract_title": contract["title"],
                "contract_id": contract_id,
                "currency": contract["currency"],
                "flat_fee_type_id": None,
                "amount_cents": 0,
                "fee_kind": "work_package",
                "start_date": contract["start_date"],
                "end_date": "",
                "billing_frequency": "once",
                "success_condition": "",
                "expected_success_date": "",
                "success_date": "",
                "approval_status": "not_applicable",
                "status": "active",
                "notes": "",
            },
            "flat_fee_types": flat_fee_type_options(),
            "form_action": f"/contracts/{contract_id}/flat-fees",
            "cancel_url": contract_section_path(contract_id, "flat-fees"),
        },
    )


@app.get("/contracts/{contract_id}/licenses/{license_id}/edit")
def edit_license_form(
    request: Request,
    contract_id: int,
    license_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    with database.connect() as connection:
        license_row = connection.execute(
            """
            SELECT licenses.*, contracts.title AS contract_title, contracts.currency,
                   companies.name AS company_name
            FROM licenses
            JOIN contracts ON contracts.id = licenses.contract_id
            JOIN companies ON companies.id = contracts.company_id
            WHERE licenses.id = ? AND licenses.contract_id = ?
            """,
            (license_id, contract_id),
        ).fetchone()
        if license_row is None:
            raise HTTPException(status_code=404, detail="Lizenz nicht gefunden.")
        license_types = connection.execute(
            """
            SELECT *
            FROM license_types
            WHERE active = 1 OR id = ?
            ORDER BY name
            """,
            (license_row["license_type_id"],),
        ).fetchall()
    previous_end = parse_iso_date(license_row["end_date"])
    return render(
        request,
        "license_form.html",
        {
            "license": dict(license_row),
            "legacy_end": previous_end and previous_end.day != calendar.monthrange(previous_end.year, previous_end.month)[1],
            "license_types": [dict(row) for row in license_types],
            "form_action": f"/contracts/{contract_id}/licenses/{license_id}/update",
            "cancel_url": contract_section_path(contract_id, "licenses"),
        },
    )


@app.get("/contracts/{contract_id}/services/{service_id}/edit")
def edit_service_form(
    request: Request,
    contract_id: int,
    service_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    with database.connect() as connection:
        service_row = connection.execute(
            """
            SELECT services.*, contracts.title AS contract_title, contracts.currency,
                   companies.name AS company_name
            FROM services
            JOIN contracts ON contracts.id = services.contract_id
            JOIN companies ON companies.id = contracts.company_id
            WHERE services.id = ? AND services.contract_id = ?
            """,
            (service_id, contract_id),
        ).fetchone()
        if service_row is None:
            raise HTTPException(status_code=404, detail="Dienstleistung nicht gefunden.")
        service_types = connection.execute(
            """
            SELECT *
            FROM service_types
            WHERE active = 1 OR id = ?
            ORDER BY name
            """,
            (service_row["service_type_id"],),
        ).fetchall()
    return render(
        request,
        "service_form.html",
        {
            "service": dict(service_row),
            "service_types": [dict(row) for row in service_types],
            "form_action": f"/contracts/{contract_id}/services/{service_id}/update",
            "cancel_url": contract_section_path(contract_id, "services"),
        },
    )


@app.get("/contracts/{contract_id}/variable-costs/{cost_id}/edit")
def edit_variable_cost_form(
    request: Request,
    contract_id: int,
    cost_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    with database.connect() as connection:
        variable_cost = connection.execute(
            """
            SELECT variable_costs.*, contracts.title AS contract_title, contracts.currency,
                   companies.name AS company_name
            FROM variable_costs
            JOIN contracts ON contracts.id = variable_costs.contract_id
            JOIN companies ON companies.id = contracts.company_id
            WHERE variable_costs.id = ? AND variable_costs.contract_id = ?
            """,
            (cost_id, contract_id),
        ).fetchone()
        if variable_cost is None:
            raise HTTPException(status_code=404, detail="Variabler Kostensatz nicht gefunden.")
    return render(
        request,
        "variable_cost_form.html",
        {
            "item": dict(variable_cost),
            "form_action": f"/contracts/{contract_id}/variable-costs/{cost_id}/update",
            "cancel_url": contract_section_path(contract_id, "variable-costs"),
        },
    )


@app.get("/contracts/{contract_id}/flat-fees/{flat_fee_id}/edit")
def edit_flat_fee_form(
    request: Request,
    contract_id: int,
    flat_fee_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    with database.connect() as connection:
        flat_fee = connection.execute(
            """
            SELECT flat_fees.*, contracts.title AS contract_title, contracts.currency,
                   companies.name AS company_name
            FROM flat_fees
            JOIN contracts ON contracts.id = flat_fees.contract_id
            JOIN companies ON companies.id = contracts.company_id
            WHERE flat_fees.id = ? AND flat_fees.contract_id = ?
            """,
            (flat_fee_id, contract_id),
        ).fetchone()
        if flat_fee is None:
            raise HTTPException(status_code=404, detail="Pauschale nicht gefunden.")
        flat_fee_types = connection.execute(
            """
            SELECT *
            FROM flat_fee_types
            WHERE active = 1 OR id = ?
            ORDER BY name
            """,
            (flat_fee["flat_fee_type_id"],),
        ).fetchall()
    return render(
        request,
        "flat_fee_form.html",
        {
            "item": dict(flat_fee),
            "flat_fee_types": [dict(row) for row in flat_fee_types],
            "form_action": f"/contracts/{contract_id}/flat-fees/{flat_fee_id}/update",
            "cancel_url": contract_section_path(contract_id, "flat-fees"),
        },
    )


@app.post("/contracts/{contract_id}/licenses")
def create_license(
    contract_id: int,
    license_type_id: int = Form(...),
    annual_amount: str = Form(...),
    quantity: str = Form("1"),
    start_date: str = Form(...),
    end_date: str = Form(""),
    billing_frequency: str = Form(""),
    billing_strategy: str = Form("standard"),
    first_year_billing_frequency: str = Form(""),
    renewal_billing_frequency: str = Form(""),
    notes: str = Form(""),
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    try:
        annual_amount_cents = parse_amount_to_cents(annual_amount)
        parsed_quantity = parse_license_quantity(quantity)
        parsed_start = parse_iso_date(start_date)
        if parsed_start is None:
            raise ValueError("Startdatum fehlt.")
        parsed_end = parse_license_end(end_date, parsed_start)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    timestamp = now_iso()
    with database.connect() as connection:
        contract = connection.execute(
            "SELECT id, license_billing_frequency FROM contracts WHERE id = ?",
            (contract_id,),
        ).fetchone()
        if contract is None:
            raise HTTPException(status_code=404, detail="Vertrag nicht gefunden.")
        try:
            (
                item_billing_strategy,
                item_billing_frequency,
                item_first_year_billing_frequency,
                item_renewal_billing_frequency,
            ) = normalize_license_billing_config(
                billing_strategy,
                billing_frequency,
                first_year_billing_frequency,
                renewal_billing_frequency,
                contract["license_billing_frequency"],
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        license_type = connection.execute(
            "SELECT * FROM license_types WHERE id = ? AND active = 1",
            (license_type_id,),
        ).fetchone()
        if license_type is None:
            raise HTTPException(status_code=400, detail="Lizenzart ist nicht im aktiven Katalog vorhanden.")
        cursor = connection.execute(
            """
            INSERT INTO licenses (
                contract_id, license_type_id, name, annual_amount_cents, quantity, start_date, end_date,
                billing_frequency, billing_strategy, first_year_billing_frequency, renewal_billing_frequency,
                status, notes, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
            """,
            (
                contract_id,
                license_type_id,
                license_type["name"],
                annual_amount_cents,
                float(parsed_quantity),
                parsed_start.isoformat(),
                parsed_end.isoformat() if parsed_end else None,
                item_billing_frequency,
                item_billing_strategy,
                item_first_year_billing_frequency,
                item_renewal_billing_frequency,
                notes.strip(),
                timestamp,
                timestamp,
            ),
        )
        materialize_standard_characteristics(connection, "license", cursor.lastrowid)
    return redirect_to(contract_section_path(contract_id, "licenses"))


@app.post("/contracts/{contract_id}/licenses/{license_id}/update")
def update_license(
    contract_id: int,
    license_id: int,
    license_type_id: int = Form(...),
    annual_amount: str = Form(...),
    quantity: str = Form("1"),
    start_date: str = Form(...),
    end_date: str = Form(""),
    billing_frequency: str = Form(...),
    billing_strategy: str = Form("standard"),
    first_year_billing_frequency: str = Form(""),
    renewal_billing_frequency: str = Form(""),
    status_value: str = Form("active", alias="status"),
    notes: str = Form(""),
    _: dict[str, Any] = Depends(require_superadmin),
):
    try:
        annual_amount_cents = parse_amount_to_cents(annual_amount)
        parsed_quantity = parse_license_quantity(quantity)
        parsed_start = parse_iso_date(start_date)
        if parsed_start is None:
            raise ValueError("Startdatum fehlt.")
        parsed_end = parse_license_end(end_date, parsed_start)
        (
            item_billing_strategy,
            item_billing_frequency,
            item_first_year_billing_frequency,
            item_renewal_billing_frequency,
        ) = normalize_license_billing_config(
            billing_strategy,
            billing_frequency,
            first_year_billing_frequency,
            renewal_billing_frequency,
            billing_frequency,
        )
        item_status = validate_contract_item_status(status_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id, license_type_id FROM licenses WHERE id = ? AND contract_id = ?",
            (license_id, contract_id),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Lizenz nicht gefunden.")
        license_type = connection.execute(
            "SELECT * FROM license_types WHERE id = ?",
            (license_type_id,),
        ).fetchone()
        if license_type is None or (not license_type["active"] and license_type_id != existing["license_type_id"]):
            raise HTTPException(status_code=400, detail="Lizenzart ist nicht im aktiven Katalog vorhanden.")
        connection.execute(
            """
            UPDATE licenses
            SET license_type_id = ?,
                name = ?,
                annual_amount_cents = ?,
                quantity = ?,
                start_date = ?,
                end_date = ?,
                billing_frequency = ?,
                billing_strategy = ?,
                first_year_billing_frequency = ?,
                renewal_billing_frequency = ?,
                status = ?,
                notes = ?,
                updated_at = ?
            WHERE id = ? AND contract_id = ?
            """,
            (
                license_type_id,
                license_type["name"],
                annual_amount_cents,
                float(parsed_quantity),
                parsed_start.isoformat(),
                parsed_end.isoformat() if parsed_end else None,
                item_billing_frequency,
                item_billing_strategy,
                item_first_year_billing_frequency,
                item_renewal_billing_frequency,
                item_status,
                notes.strip(),
                timestamp,
                license_id,
                contract_id,
            ),
        )
    return redirect_to(contract_section_path(contract_id, "licenses"))


@app.post("/contracts/{contract_id}/licenses/{license_id}/delete")
def delete_license(
    contract_id: int,
    license_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id FROM licenses WHERE id = ? AND contract_id = ?",
            (license_id, contract_id),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Lizenz nicht gefunden.")
        reference_count = connection.execute(
            """
            SELECT COUNT(*)
            FROM invoice_line_items
            WHERE item_type = 'license' AND source_id = ?
            """,
            (license_id,),
        ).fetchone()[0]
        if reference_count:
            connection.execute(
                "UPDATE licenses SET status = 'inactive', updated_at = ? WHERE id = ?",
                (timestamp, license_id),
            )
        else:
            connection.execute(
                "DELETE FROM characteristic_values WHERE target_type = 'license' AND target_id = ?",
                (license_id,),
            )
            connection.execute("DELETE FROM licenses WHERE id = ?", (license_id,))
    return redirect_to(contract_section_path(contract_id, "licenses"))


@app.post("/contracts/{contract_id}/services")
def create_service(
    contract_id: int,
    service_type_id: int = Form(...),
    name: str = Form(""),
    hourly_rate: str = Form(...),
    contracted_hours: str = Form(""),
    billing_frequency: str = Form(""),
    notes: str = Form(""),
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    try:
        hourly_rate_cents = parse_rate_to_hourly_cents(hourly_rate)
        parsed_contracted_hours = parse_optional_work_amount_to_hours(contracted_hours)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    timestamp = now_iso()
    with database.connect() as connection:
        contract = connection.execute(
            "SELECT id, service_billing_frequency FROM contracts WHERE id = ?",
            (contract_id,),
        ).fetchone()
        if contract is None:
            raise HTTPException(status_code=404, detail="Vertrag nicht gefunden.")
        try:
            item_billing_frequency = validate_billing_frequency(
                billing_frequency,
                contract["service_billing_frequency"],
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        service_type = connection.execute(
            "SELECT * FROM service_types WHERE id = ? AND active = 1",
            (service_type_id,),
        ).fetchone()
        if service_type is None:
            raise HTTPException(status_code=400, detail="Dienstleistungsart ist nicht im aktiven Katalog vorhanden.")
        display_name = (name or "").strip() or service_type["name"]
        cursor = connection.execute(
            """
            INSERT INTO services (
                contract_id, service_type_id, name, hourly_rate_cents, contracted_hours,
                billing_frequency, status, notes, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
            """,
            (
                contract_id,
                service_type_id,
                display_name,
                hourly_rate_cents,
                float(parsed_contracted_hours) if parsed_contracted_hours is not None else None,
                item_billing_frequency,
                notes.strip(),
                timestamp,
                timestamp,
            ),
        )
        materialize_standard_characteristics(connection, "service", cursor.lastrowid)
    return redirect_to(contract_section_path(contract_id, "services"))


@app.post("/contracts/{contract_id}/services/{service_id}/update")
def update_service(
    contract_id: int,
    service_id: int,
    service_type_id: int = Form(...),
    name: str = Form(""),
    hourly_rate: str = Form(...),
    contracted_hours: str = Form(""),
    billing_frequency: str = Form(...),
    status_value: str = Form("active", alias="status"),
    notes: str = Form(""),
    _: dict[str, Any] = Depends(require_superadmin),
):
    try:
        hourly_rate_cents = parse_rate_to_hourly_cents(hourly_rate)
        parsed_contracted_hours = parse_optional_work_amount_to_hours(contracted_hours)
        item_billing_frequency = validate_billing_frequency(billing_frequency)
        item_status = validate_contract_item_status(status_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id, service_type_id FROM services WHERE id = ? AND contract_id = ?",
            (service_id, contract_id),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Dienstleistung nicht gefunden.")
        service_type = connection.execute(
            "SELECT * FROM service_types WHERE id = ?",
            (service_type_id,),
        ).fetchone()
        if service_type is None or (not service_type["active"] and service_type_id != existing["service_type_id"]):
            raise HTTPException(status_code=400, detail="Dienstleistungsart ist nicht im aktiven Katalog vorhanden.")
        display_name = (name or "").strip() or service_type["name"]
        connection.execute(
            """
            UPDATE services
            SET service_type_id = ?,
                name = ?,
                hourly_rate_cents = ?,
                contracted_hours = ?,
                billing_frequency = ?,
                status = ?,
                notes = ?,
                updated_at = ?
            WHERE id = ? AND contract_id = ?
            """,
            (
                service_type_id,
                display_name,
                hourly_rate_cents,
                float(parsed_contracted_hours) if parsed_contracted_hours is not None else None,
                item_billing_frequency,
                item_status,
                notes.strip(),
                timestamp,
                service_id,
                contract_id,
            ),
        )
    return redirect_to(contract_section_path(contract_id, "services"))


@app.post("/contracts/{contract_id}/services/{service_id}/delete")
def delete_service(
    contract_id: int,
    service_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id FROM services WHERE id = ? AND contract_id = ?",
            (service_id, contract_id),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Dienstleistung nicht gefunden.")
        reference_count = connection.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM invoice_line_items WHERE item_type = 'service' AND source_id = ?)
                + (SELECT COUNT(*) FROM service_time_entries WHERE service_id = ?)
            """,
            (service_id, service_id),
        ).fetchone()[0]
        if reference_count:
            connection.execute(
                "UPDATE services SET status = 'inactive', updated_at = ? WHERE id = ?",
                (timestamp, service_id),
            )
        else:
            connection.execute(
                "DELETE FROM characteristic_values WHERE target_type = 'service' AND target_id = ?",
                (service_id,),
            )
            connection.execute("DELETE FROM services WHERE id = ?", (service_id,))
    return redirect_to(contract_section_path(contract_id, "services"))


@app.post("/contracts/{contract_id}/variable-costs")
def create_variable_cost(
    contract_id: int,
    name: str = Form(...),
    description: str = Form(""),
    datev_account: str = Form(""),
    rate: str = Form(...),
    quantity: str = Form("1"),
    unit: str = Form("Einheit"),
    start_date: str = Form(...),
    end_date: str = Form(""),
    billing_frequency: str = Form(""),
    notes: str = Form(""),
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    try:
        rate_cents = parse_amount_to_cents(rate)
        parsed_quantity = parse_optional_positive_decimal(quantity, Decimal("1"))
        parsed_start = parse_iso_date(start_date)
        if parsed_start is None:
            raise ValueError("Startdatum fehlt.")
        parsed_end = parse_iso_date(end_date)
        if parsed_end and parsed_end < parsed_start:
            raise ValueError("Enddatum darf nicht vor dem Startdatum liegen.")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    timestamp = now_iso()
    with database.connect() as connection:
        contract = connection.execute(
            "SELECT id, variable_billing_frequency FROM contracts WHERE id = ?",
            (contract_id,),
        ).fetchone()
        if contract is None:
            raise HTTPException(status_code=404, detail="Vertrag nicht gefunden.")
        try:
            item_billing_frequency = validate_billing_frequency(
                billing_frequency,
                contract["variable_billing_frequency"],
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        connection.execute(
            """
            INSERT INTO variable_costs (
                contract_id, name, description, datev_account, rate_cents, quantity, unit,
                start_date, end_date, billing_frequency, status, notes, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
            """,
            (
                contract_id,
                name.strip(),
                description.strip(),
                datev_account.strip(),
                rate_cents,
                float(parsed_quantity or Decimal("1")),
                unit.strip() or "Einheit",
                parsed_start.isoformat(),
                parsed_end.isoformat() if parsed_end else None,
                item_billing_frequency,
                notes.strip(),
                timestamp,
                timestamp,
            ),
        )
    return redirect_to(contract_section_path(contract_id, "variable-costs"))


@app.post("/contracts/{contract_id}/variable-costs/{cost_id}/update")
def update_variable_cost(
    contract_id: int,
    cost_id: int,
    name: str = Form(...),
    description: str = Form(""),
    datev_account: str = Form(""),
    rate: str = Form(...),
    quantity: str = Form("1"),
    unit: str = Form("Einheit"),
    start_date: str = Form(...),
    end_date: str = Form(""),
    billing_frequency: str = Form(...),
    status_value: str = Form("active", alias="status"),
    notes: str = Form(""),
    _: dict[str, Any] = Depends(require_superadmin),
):
    try:
        rate_cents = parse_amount_to_cents(rate)
        parsed_quantity = parse_optional_positive_decimal(quantity, Decimal("1"))
        parsed_start = parse_iso_date(start_date)
        if parsed_start is None:
            raise ValueError("Startdatum fehlt.")
        parsed_end = parse_iso_date(end_date)
        if parsed_end and parsed_end < parsed_start:
            raise ValueError("Enddatum darf nicht vor dem Startdatum liegen.")
        item_billing_frequency = validate_billing_frequency(billing_frequency)
        item_status = validate_contract_item_status(status_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id FROM variable_costs WHERE id = ? AND contract_id = ?",
            (cost_id, contract_id),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Variabler Kostensatz nicht gefunden.")
        connection.execute(
            """
            UPDATE variable_costs
            SET name = ?,
                description = ?,
                datev_account = ?,
                rate_cents = ?,
                quantity = ?,
                unit = ?,
                start_date = ?,
                end_date = ?,
                billing_frequency = ?,
                status = ?,
                notes = ?,
                updated_at = ?
            WHERE id = ? AND contract_id = ?
            """,
            (
                name.strip(),
                description.strip(),
                datev_account.strip(),
                rate_cents,
                float(parsed_quantity or Decimal("1")),
                unit.strip() or "Einheit",
                parsed_start.isoformat(),
                parsed_end.isoformat() if parsed_end else None,
                item_billing_frequency,
                item_status,
                notes.strip(),
                timestamp,
                cost_id,
                contract_id,
            ),
        )
    return redirect_to(contract_section_path(contract_id, "variable-costs"))


@app.post("/contracts/{contract_id}/variable-costs/{cost_id}/delete")
def delete_variable_cost(
    contract_id: int,
    cost_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id FROM variable_costs WHERE id = ? AND contract_id = ?",
            (cost_id, contract_id),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Variabler Kostensatz nicht gefunden.")
        reference_count = connection.execute(
            """
            SELECT COUNT(*)
            FROM invoice_line_items
            WHERE item_type = 'variable_cost' AND source_id = ?
            """,
            (cost_id,),
        ).fetchone()[0]
        if reference_count:
            connection.execute(
                "UPDATE variable_costs SET status = 'inactive', updated_at = ? WHERE id = ?",
                (timestamp, cost_id),
            )
        else:
            connection.execute("DELETE FROM variable_costs WHERE id = ?", (cost_id,))
    return redirect_to(contract_section_path(contract_id, "variable-costs"))


@app.post("/contracts/{contract_id}/flat-fees")
def create_flat_fee(
    contract_id: int,
    flat_fee_type_id: int = Form(...),
    amount: str = Form(...),
    fee_kind: str = Form("work_package"),
    start_date: str = Form(...),
    end_date: str = Form(""),
    billing_frequency: str = Form("once"),
    success_condition: str = Form(""),
    expected_success_date: str = Form(""),
    success_date: str = Form(""),
    approval_status: str = Form("not_applicable"),
    notes: str = Form(""),
    _: dict[str, Any] = Depends(require_permission("contracts.manage")),
):
    try:
        amount_cents = parse_amount_to_cents(amount)
        parsed_start = parse_iso_date(start_date)
        if parsed_start is None:
            raise ValueError("Startdatum fehlt.")
        parsed_end = parse_iso_date(end_date)
        if parsed_end and parsed_end < parsed_start:
            raise ValueError("Enddatum darf nicht vor dem Startdatum liegen.")
        flat_fee_fields = normalize_flat_fee_fields(
            fee_kind,
            billing_frequency,
            success_condition,
            expected_success_date,
            success_date,
            approval_status,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    timestamp = now_iso()
    with database.connect() as connection:
        contract = connection.execute("SELECT id FROM contracts WHERE id = ?", (contract_id,)).fetchone()
        if contract is None:
            raise HTTPException(status_code=404, detail="Vertrag nicht gefunden.")
        flat_fee_type = connection.execute(
            "SELECT * FROM flat_fee_types WHERE id = ? AND active = 1",
            (flat_fee_type_id,),
        ).fetchone()
        if flat_fee_type is None:
            raise HTTPException(status_code=400, detail="Pauschalart ist nicht im aktiven Katalog vorhanden.")
        cursor = connection.execute(
            """
            INSERT INTO flat_fees (
                contract_id, flat_fee_type_id, name, amount_cents, fee_kind, start_date, end_date,
                billing_frequency, success_condition, expected_success_date, success_date,
                approval_status, status, notes, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
            """,
            (
                contract_id,
                flat_fee_type_id,
                flat_fee_type["name"],
                amount_cents,
                flat_fee_fields["fee_kind"],
                parsed_start.isoformat(),
                parsed_end.isoformat() if parsed_end else None,
                flat_fee_fields["billing_frequency"],
                flat_fee_fields["success_condition"],
                flat_fee_fields["expected_success_date"].isoformat()
                if flat_fee_fields["expected_success_date"]
                else None,
                flat_fee_fields["success_date"].isoformat() if flat_fee_fields["success_date"] else None,
                flat_fee_fields["approval_status"],
                notes.strip(),
                timestamp,
                timestamp,
            ),
        )
        materialize_standard_characteristics(connection, "flat_fee", cursor.lastrowid)
    return redirect_to(contract_section_path(contract_id, "flat-fees"))


@app.post("/contracts/{contract_id}/flat-fees/{flat_fee_id}/update")
def update_flat_fee(
    contract_id: int,
    flat_fee_id: int,
    flat_fee_type_id: int = Form(...),
    amount: str = Form(...),
    fee_kind: str = Form("work_package"),
    start_date: str = Form(...),
    end_date: str = Form(""),
    billing_frequency: str = Form("once"),
    success_condition: str = Form(""),
    expected_success_date: str = Form(""),
    success_date: str = Form(""),
    approval_status: str = Form("not_applicable"),
    status_value: str = Form("active", alias="status"),
    notes: str = Form(""),
    user: dict[str, Any] = Depends(require_superadmin),
):
    try:
        amount_cents = parse_amount_to_cents(amount)
        parsed_start = parse_iso_date(start_date)
        if parsed_start is None:
            raise ValueError("Startdatum fehlt.")
        parsed_end = parse_iso_date(end_date)
        if parsed_end and parsed_end < parsed_start:
            raise ValueError("Enddatum darf nicht vor dem Startdatum liegen.")
        flat_fee_fields = normalize_flat_fee_fields(
            fee_kind,
            billing_frequency,
            success_condition,
            expected_success_date,
            success_date,
            approval_status,
        )
        item_status = validate_contract_item_status(status_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id, flat_fee_type_id, approval_status, approved_by, approved_at FROM flat_fees WHERE id = ? AND contract_id = ?",
            (flat_fee_id, contract_id),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Pauschale nicht gefunden.")
        flat_fee_type = connection.execute(
            "SELECT * FROM flat_fee_types WHERE id = ?",
            (flat_fee_type_id,),
        ).fetchone()
        if flat_fee_type is None or (
            not flat_fee_type["active"] and flat_fee_type_id != existing["flat_fee_type_id"]
        ):
            raise HTTPException(status_code=400, detail="Pauschalart ist nicht im aktiven Katalog vorhanden.")
        approved_by = existing["approved_by"]
        approved_at = existing["approved_at"]
        if flat_fee_fields["approval_status"] == "approved":
            if existing["approval_status"] != "approved" or not approved_by or not approved_at:
                approved_by = user["id"]
                approved_at = timestamp
        else:
            approved_by = None
            approved_at = None
        connection.execute(
            """
            UPDATE flat_fees
            SET flat_fee_type_id = ?,
                name = ?,
                amount_cents = ?,
                fee_kind = ?,
                start_date = ?,
                end_date = ?,
                billing_frequency = ?,
                success_condition = ?,
                expected_success_date = ?,
                success_date = ?,
                approval_status = ?,
                approved_by = ?,
                approved_at = ?,
                status = ?,
                notes = ?,
                updated_at = ?
            WHERE id = ? AND contract_id = ?
            """,
            (
                flat_fee_type_id,
                flat_fee_type["name"],
                amount_cents,
                flat_fee_fields["fee_kind"],
                parsed_start.isoformat(),
                parsed_end.isoformat() if parsed_end else None,
                flat_fee_fields["billing_frequency"],
                flat_fee_fields["success_condition"],
                flat_fee_fields["expected_success_date"].isoformat()
                if flat_fee_fields["expected_success_date"]
                else None,
                flat_fee_fields["success_date"].isoformat() if flat_fee_fields["success_date"] else None,
                flat_fee_fields["approval_status"],
                approved_by,
                approved_at,
                item_status,
                notes.strip(),
                timestamp,
                flat_fee_id,
                contract_id,
            ),
        )
    return redirect_to(contract_section_path(contract_id, "flat-fees"))


@app.post("/contracts/{contract_id}/flat-fees/{flat_fee_id}/approval")
def update_flat_fee_approval(
    contract_id: int,
    flat_fee_id: int,
    approval_status: str = Form(...),
    user: dict[str, Any] = Depends(require_superadmin),
):
    try:
        selected_status = validate_flat_fee_approval_status(approval_status, "success_bonus")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            """
            SELECT id, fee_kind, success_date
            FROM flat_fees
            WHERE id = ? AND contract_id = ?
            """,
            (flat_fee_id, contract_id),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Pauschale nicht gefunden.")
        if existing["fee_kind"] != "success_bonus":
            raise HTTPException(status_code=400, detail="Nur Erfolgsboni können freigegeben werden.")

        if selected_status == "approved":
            success_date_value = existing["success_date"] or today_iso()
            connection.execute(
                """
                UPDATE flat_fees
                SET approval_status = 'approved',
                    success_date = ?,
                    approved_by = ?,
                    approved_at = ?,
                    updated_at = ?
                WHERE id = ? AND contract_id = ?
                """,
                (success_date_value, user["id"], timestamp, timestamp, flat_fee_id, contract_id),
            )
        else:
            connection.execute(
                """
                UPDATE flat_fees
                SET approval_status = ?,
                    approved_by = NULL,
                    approved_at = NULL,
                    updated_at = ?
                WHERE id = ? AND contract_id = ?
                """,
                (selected_status, timestamp, flat_fee_id, contract_id),
            )
    return redirect_to(contract_section_path(contract_id, "flat-fees"))


@app.post("/contracts/{contract_id}/flat-fees/{flat_fee_id}/delete")
def delete_flat_fee(
    contract_id: int,
    flat_fee_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id FROM flat_fees WHERE id = ? AND contract_id = ?",
            (flat_fee_id, contract_id),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Pauschale nicht gefunden.")
        reference_count = connection.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM invoice_line_items WHERE item_type = 'flat_fee' AND source_id = ?)
                + (SELECT COUNT(*) FROM service_time_entries WHERE flat_fee_id = ?)
            """,
            (flat_fee_id, flat_fee_id),
        ).fetchone()[0]
        if reference_count:
            connection.execute(
                "UPDATE flat_fees SET status = 'inactive', updated_at = ? WHERE id = ?",
                (timestamp, flat_fee_id),
            )
        else:
            connection.execute(
                "DELETE FROM characteristic_values WHERE target_type = 'flat_fee' AND target_id = ?",
                (flat_fee_id,),
            )
            connection.execute("DELETE FROM flat_fees WHERE id = ?", (flat_fee_id,))
    return redirect_to(contract_section_path(contract_id, "flat-fees"))


@app.post("/contracts/{contract_id}/characteristics")
def set_contract_characteristic(
    contract_id: int,
    definition_id: int = Form(...),
    value_text: str = Form(...),
    _: dict[str, Any] = Depends(require_permission("characteristics.manage")),
):
    set_characteristic_value("contract", contract_id, definition_id, value_text)
    return redirect_to(f"/contracts/{contract_id}")


@app.get("/time-entries")
def time_entries_index(
    request: Request,
    entry_status: str = "",
    _: dict[str, Any] = Depends(require_permission("time.approve")),
):
    if entry_status not in {"submitted", "approved"}:
        entry_status = ""
    entries = time_entry_rows(entry_status)
    return render(
        request,
        "time_entries.html",
        {
            "entry_status": entry_status,
            "entries": entries,
            "contracts": contract_options(),
            "work_items": bookable_work_item_options(),
            "return_to": "/time-entries",
        },
    )


@app.get("/time-entries/new")
def time_entry_form(
    request: Request,
    saved: bool = Query(False),
    _: dict[str, Any] = Depends(require_permission("time.create")),
):
    return render(
        request,
        "time_entry_form.html",
        {
            "contracts": contract_options(),
            "work_items": bookable_work_item_options(),
            "return_to": "/time-entries/new",
            "saved": saved,
        },
    )


@app.get("/time-entries/{entry_id}/edit")
def edit_time_entry_form(
    request: Request,
    entry_id: int,
    _: dict[str, Any] = Depends(require_permission("time.approve")),
):
    with database.connect() as connection:
        entry = connection.execute(
            """
            SELECT service_time_entries.*,
                   COALESCE(services.name, flat_fees.name) AS service_name,
                   CASE
                       WHEN service_time_entries.flat_fee_id IS NULL THEN 'Dienstleistung'
                       ELSE 'Pauschale'
                   END AS work_item_type,
                   contracts.contract_number, contracts.title AS contract_title,
                   companies.name AS company_name,
                   COALESCE(NULLIF(service_time_entries.booking_name, ''), users.full_name, '-') AS user_name,
                   EXISTS (
                       SELECT 1
                       FROM invoice_time_entries
                       WHERE invoice_time_entries.time_entry_id = service_time_entries.id
                   ) AS has_invoice_link
            FROM service_time_entries
            LEFT JOIN services ON services.id = service_time_entries.service_id
            LEFT JOIN flat_fees ON flat_fees.id = service_time_entries.flat_fee_id
            JOIN contracts ON contracts.id = service_time_entries.contract_id
            JOIN companies ON companies.id = contracts.company_id
            LEFT JOIN users ON users.id = service_time_entries.user_id
            WHERE service_time_entries.id = ?
            """,
            (entry_id,),
        ).fetchone()
        if entry is None:
            raise HTTPException(status_code=404, detail="Stundenbuchung nicht gefunden.")
    entry_dict = dict(entry)
    entry_dict["work_item_key"] = (
        f"flat_fee:{entry_dict['flat_fee_id']}"
        if entry_dict.get("flat_fee_id")
        else f"service:{entry_dict.get('service_id')}"
    )
    locked = bool(entry_dict.get("invoice_id") or entry_dict.get("has_invoice_link"))
    return render(
        request,
        "time_entry_edit_form.html",
        {
            "entry": entry_dict,
            "contracts": contract_options(),
            "work_items": bookable_work_item_options(entry_dict.get("service_id"), entry_dict.get("flat_fee_id")),
            "form_action": f"/time-entries/{entry_id}/update",
            "cancel_url": "/time-entries",
            "locked": locked,
            "time_entry_statuses": TIME_ENTRY_EDIT_STATUSES,
        },
    )


@app.post("/time-entries")
def create_time_entry(
    request: Request,
    contract_id: int = Form(...),
    work_item_key: str = Form(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    hours: str = Form(...),
    description: str = Form(""),
    return_to: str = Form("/time-entries/new"),
    user: dict[str, Any] = Depends(require_permission("time.create")),
):
    try:
        parsed_start = parse_iso_date(start_date)
        parsed_end = parse_iso_date(end_date)
        if parsed_start is None or parsed_end is None:
            raise ValueError("Start- und Enddatum fehlen.")
        if parsed_end < parsed_start:
            raise ValueError("Enddatum darf nicht vor dem Startdatum liegen.")
        parsed_hours = parse_work_amount_to_hours(hours)
        work_item_kind, work_item_id = parse_work_item_key(work_item_key)
        allowed_items = bookable_work_item_options()
        if not any(item["key"] == work_item_key and item["contract_id"] == contract_id for item in allowed_items):
            raise ValueError("Bitte eine aktive Leistung des ausgewählten Vertrags auswählen.")
    except ValueError as exc:
        return render(
            request,
            "time_entry_form.html",
            {
                "error": str(exc), "saved": False,
                "entry": {"contract_id": contract_id, "work_item_key": work_item_key,
                          "start_date": start_date, "end_date": end_date,
                          "hours_input": hours, "description": description},
                "contracts": contract_options(), "work_items": bookable_work_item_options(),
                "return_to": "/time-entries/new",
            },
            status_code=400,
        )
    timestamp = now_iso()
    with database.connect() as connection:
        service_id = None
        flat_fee_id = None
        if work_item_kind == "service":
            service = connection.execute(
                "SELECT id FROM services WHERE id = ? AND contract_id = ?",
                (work_item_id, contract_id),
            ).fetchone()
            if service is None:
                raise HTTPException(status_code=400, detail="Dienstleistung passt nicht zum Vertrag.")
            service_id = work_item_id
        else:
            flat_fee = connection.execute(
                "SELECT id, fee_kind FROM flat_fees WHERE id = ? AND contract_id = ?",
                (work_item_id, contract_id),
            ).fetchone()
            if flat_fee is None:
                raise HTTPException(status_code=400, detail="Pauschale passt nicht zum Vertrag.")
            if flat_fee["fee_kind"] == "travel_cost":
                raise HTTPException(
                    status_code=400,
                    detail="Reisekostenpauschalen können nicht manuell als Aufwand gebucht werden.",
                )
            flat_fee_id = work_item_id
        connection.execute(
            """
            INSERT INTO service_time_entries (
                contract_id, service_id, flat_fee_id, user_id, work_date, start_date, end_date, hours, description,
                status, booking_source, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'submitted', 'web', ?, ?)
            """,
            (
                contract_id,
                service_id,
                flat_fee_id,
                user["id"],
                parsed_start.isoformat(),
                parsed_start.isoformat(),
                parsed_end.isoformat(),
                float(parsed_hours),
                description.strip(),
                timestamp,
                timestamp,
            ),
        )
    if return_to == "/time-entries" and has_permission(user, "time.approve"):
        return redirect_to("/time-entries")
    return redirect_to("/time-entries/new?saved=true")


@app.post("/time-entries/{entry_id}/update")
def update_time_entry(
    request: Request,
    entry_id: int,
    contract_id: int = Form(...),
    work_item_key: str = Form(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    hours: str = Form(...),
    status_value: str = Form("submitted", alias="status"),
    description: str = Form(""),
    _: dict[str, Any] = Depends(require_permission("time.approve")),
):
    with database.connect() as connection:
        existing = connection.execute(
            """
            SELECT service_time_entries.*,
                   COALESCE(NULLIF(service_time_entries.booking_name, ''), users.full_name, '-') AS user_name,
                   EXISTS (
                       SELECT 1
                       FROM invoice_time_entries
                       WHERE invoice_time_entries.time_entry_id = service_time_entries.id
                   ) AS has_invoice_link
            FROM service_time_entries
            LEFT JOIN users ON users.id = service_time_entries.user_id
            WHERE service_time_entries.id = ?
            """,
            (entry_id,),
        ).fetchone()
    if existing is None:
        raise HTTPException(status_code=404, detail="Stundenbuchung nicht gefunden.")

    entry_values = dict(existing)
    entry_values.update(
        {
            "contract_id": contract_id,
            "work_item_key": work_item_key,
            "work_date": start_date,
            "start_date": start_date,
            "end_date": end_date,
            "hours": hours,
            "hours_input": hours,
            "status": status_value,
            "description": description,
        }
    )
    locked = bool(existing["invoice_id"] or existing["has_invoice_link"])

    try:
        if locked:
            raise ValueError("Bereits Rechnungen zugeordnete Stundenbuchungen können nicht bearbeitet werden.")
        if status_value not in TIME_ENTRY_EDIT_STATUSES:
            raise ValueError("Bitte einen gültigen Status auswählen.")
        parsed_start = parse_iso_date(start_date)
        parsed_end = parse_iso_date(end_date)
        if parsed_start is None or parsed_end is None:
            raise ValueError("Start- und Enddatum fehlen.")
        if parsed_end < parsed_start:
            raise ValueError("Enddatum darf nicht vor dem Startdatum liegen.")
        parsed_hours = parse_work_amount_to_hours(hours)
        work_item_kind, work_item_id = parse_work_item_key(work_item_key)
        with database.connect() as connection:
            if work_item_kind == "service":
                service = connection.execute(
                    "SELECT id FROM services WHERE id = ? AND contract_id = ?",
                    (work_item_id, contract_id),
                ).fetchone()
                if service is None:
                    raise ValueError("Dienstleistung passt nicht zum Vertrag.")
                service_id = work_item_id
                flat_fee_id = None
            else:
                flat_fee = connection.execute(
                    "SELECT id, fee_kind FROM flat_fees WHERE id = ? AND contract_id = ?",
                    (work_item_id, contract_id),
                ).fetchone()
                if flat_fee is None:
                    raise ValueError("Pauschale passt nicht zum Vertrag.")
                if flat_fee["fee_kind"] == "travel_cost":
                    raise ValueError("Reisekostenpauschalen können nicht manuell als Aufwand gebucht werden.")
                service_id = None
                flat_fee_id = work_item_id
    except ValueError as exc:
        return render(
            request,
            "time_entry_edit_form.html",
            {
                "entry": entry_values,
                "contracts": contract_options(),
                "work_items": bookable_work_item_options(
                    entry_values.get("service_id"),
                    entry_values.get("flat_fee_id"),
                ),
                "form_action": f"/time-entries/{entry_id}/update",
                "cancel_url": "/time-entries",
                "locked": locked,
                "time_entry_statuses": TIME_ENTRY_EDIT_STATUSES,
                "error": str(exc),
            },
            status_code=400,
        )

    timestamp = now_iso()
    with database.connect() as connection:
        connection.execute(
            """
            UPDATE service_time_entries
            SET contract_id = ?,
                service_id = ?,
                flat_fee_id = ?,
                work_date = ?,
                start_date = ?,
                end_date = ?,
                hours = ?,
                description = ?,
                status = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                contract_id,
                service_id,
                flat_fee_id,
                parsed_start.isoformat(),
                parsed_start.isoformat(),
                parsed_end.isoformat(),
                float(parsed_hours),
                description.strip(),
                status_value,
                timestamp,
                entry_id,
            ),
        )
    return redirect_to("/time-entries")


@app.post("/time-entries/{entry_id}/delete")
def delete_time_entry(
    entry_id: int,
    _: dict[str, Any] = Depends(require_permission("time.approve")),
):
    with database.connect() as connection:
        entry = connection.execute(
            """
            SELECT service_time_entries.id, service_time_entries.invoice_id,
                   EXISTS (
                       SELECT 1
                       FROM invoice_time_entries
                       WHERE invoice_time_entries.time_entry_id = service_time_entries.id
                   ) AS has_invoice_link
            FROM service_time_entries
            WHERE service_time_entries.id = ?
            """,
            (entry_id,),
        ).fetchone()
        if entry is None:
            raise HTTPException(status_code=404, detail="Stundenbuchung nicht gefunden.")
        if entry["invoice_id"] or entry["has_invoice_link"]:
            raise HTTPException(
                status_code=400,
                detail="Bereits Rechnungen zugeordnete Stundenbuchungen können nicht gelöscht werden.",
            )
        connection.execute("DELETE FROM service_time_entries WHERE id = ?", (entry_id,))
    return redirect_to("/time-entries")


def approve_submitted_entries(entry_ids: list[int], contract_id: int) -> None:
    ids = sorted(set(entry_ids))
    if not ids:
        raise HTTPException(status_code=400, detail="Bitte mindestens eine Buchung auswählen.")
    placeholders = ", ".join("?" for _ in ids)
    with database.connect() as connection:
        connection.execute(
            f"""
            UPDATE service_time_entries
            SET status = 'approved', updated_at = ?
            WHERE id IN ({placeholders}) AND status = 'submitted' AND invoice_id IS NULL
              AND (? = 0 OR contract_id = ?)
              AND NOT EXISTS (SELECT 1 FROM invoice_time_entries WHERE time_entry_id = service_time_entries.id)
            """,
            (now_iso(), *ids, contract_id, contract_id),
        )


@app.post("/time-entries/approve-selected")
def approve_selected_time_entries(
    entry_ids: list[int] = Form(...),
    contract_id: int = Form(0),
    _: dict[str, Any] = Depends(require_permission("time.approve")),
):
    approve_submitted_entries(entry_ids, contract_id)
    return redirect_to(f"/?contract_id={contract_id}" if contract_id else "/")


@app.post("/time-entries/{entry_id}/approve")
def approve_time_entry(
    entry_id: int,
    from_dashboard: bool = Form(False),
    contract_id: int = Form(0),
    _: dict[str, Any] = Depends(require_permission("time.approve")),
):
    approve_submitted_entries([entry_id], contract_id)
    if from_dashboard:
        return redirect_to(f"/?contract_id={contract_id}" if contract_id else "/")
    return redirect_to("/time-entries")


@app.get("/billing")
def billing_index(
    request: Request,
    contract_id: int | None = Query(None),
    period_start: str | None = Query(None),
    period_end: str | None = Query(None),
    include_licenses: bool = Query(True),
    include_services: bool = Query(True),
    include_variable_costs: bool = Query(True),
    include_flat_fees: bool = Query(True),
    _: dict[str, Any] = Depends(require_permission("billing.create")),
):
    contracts = contract_options()
    if contract_id is not None:
        contracts = [item for item in contracts if item["id"] == contract_id]
    start = parse_iso_date(period_start) if period_start else default_billing_start()
    end = parse_iso_date(period_end) if period_end else date.today()
    billing_groups: list[dict[str, Any]] = []
    potential_bonus_groups: list[dict[str, Any]] = []
    if start and end and start <= end:
        billing_groups = grouped_billing_lines(
            contracts,
            start,
            end,
            include_licenses,
            include_services,
            include_variable_costs,
            include_flat_fees,
        )
        if include_flat_fees:
            potential_bonus_groups = grouped_potential_success_bonuses(start, end)
            if contract_id is not None:
                potential_bonus_groups = [group for group in potential_bonus_groups if group["contract"]["id"] == contract_id]

    with database.connect() as connection:
        invoices = connection.execute(
            """
            SELECT invoices.*, companies.name AS company_name, contracts.contract_number
            FROM invoices
            JOIN companies ON companies.id = invoices.company_id
            JOIN contracts ON contracts.id = invoices.contract_id
            ORDER BY invoices.created_at DESC
            """
        ).fetchall()

    return render(
        request,
        "billing.html",
        {
            "contracts": contracts,
            "selected_contract_id": contract_id,
            "period_start": start.isoformat() if start else "",
            "period_end": end.isoformat() if end else "",
            "include_licenses": include_licenses,
            "include_services": include_services,
            "include_variable_costs": include_variable_costs,
            "include_flat_fees": include_flat_fees,
            "billing_groups": billing_groups,
            "potential_bonus_groups": potential_bonus_groups,
            "preview_total": sum(group["total_cents"] for group in billing_groups),
            "invoices": [dict(row) for row in invoices],
        },
    )


@app.post("/billing/create")
def create_billing(
    request: Request,
    contract_id: int = Form(...),
    period_start: str = Form(...),
    period_end: str = Form(...),
    include_licenses: bool = Form(False),
    include_services: bool = Form(False),
    include_variable_costs: bool = Form(False),
    include_flat_fees: bool = Form(False),
    selected_line_keys: list[str] | None = Form(None),
    user: dict[str, Any] = Depends(require_permission("billing.create")),
):
    start = parse_iso_date(period_start)
    end = parse_iso_date(period_end)
    if start is None or end is None or start > end:
        raise HTTPException(status_code=400, detail="Bitte einen gültigen Zeitraum angeben.")
    try:
        invoice_id = create_billing_invoice(
            contract_id,
            start,
            end,
            include_licenses,
            include_services,
            include_variable_costs,
            include_flat_fees,
            user["id"],
            set(selected_line_keys or []),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if invoice_id is None:
        query = (
            f"/billing?contract_id={contract_id}&period_start={start.isoformat()}"
            f"&period_end={end.isoformat()}&include_licenses={str(include_licenses).lower()}"
            f"&include_services={str(include_services).lower()}"
            f"&include_variable_costs={str(include_variable_costs).lower()}"
            f"&include_flat_fees={str(include_flat_fees).lower()}"
        )
        return render(
            request,
            "billing_empty.html",
            {"back_url": query},
            status_code=400,
        )
    return redirect_to(f"/invoices/{invoice_id}")


@app.get("/invoices")
def invoices_index(request: Request, _: dict[str, Any] = Depends(require_permission("billing.create"))):
    return redirect_to("/billing")


def invoice_detail_context(invoice_id: int) -> dict[str, Any]:
    with database.connect() as connection:
        invoice = connection.execute(
            """
            SELECT invoices.*, companies.name AS company_name,
                   contracts.contract_number, contracts.title AS contract_title
            FROM invoices
            JOIN companies ON companies.id = invoices.company_id
            JOIN contracts ON contracts.id = invoices.contract_id
            WHERE invoices.id = ?
            """,
            (invoice_id,),
        ).fetchone()
        if invoice is None:
            raise HTTPException(status_code=404, detail="Rechnung nicht gefunden.")
        lines = connection.execute(
            """
            SELECT invoice_line_items.*,
                   CASE invoice_line_items.item_type
                       WHEN 'license' THEN COALESCE((SELECT notes FROM licenses WHERE licenses.id = invoice_line_items.source_id), '')
                       WHEN 'service' THEN COALESCE((SELECT notes FROM services WHERE services.id = invoice_line_items.source_id), '')
                       WHEN 'variable_cost' THEN COALESCE((SELECT description FROM variable_costs WHERE variable_costs.id = invoice_line_items.source_id), '')
                       WHEN 'flat_fee' THEN COALESCE((SELECT notes FROM flat_fees WHERE flat_fees.id = invoice_line_items.source_id), '')
                       ELSE ''
                   END AS source_description
            FROM invoice_line_items
            WHERE invoice_id = ?
            ORDER BY id
            """,
            (invoice_id,),
        ).fetchall()
        linked_entries = connection.execute(
            """
            SELECT service_time_entries.*,
                   COALESCE(services.name, flat_fees.name) AS service_name,
                   CASE
                       WHEN service_time_entries.flat_fee_id IS NULL THEN 'Dienstleistung'
                       ELSE 'Pauschale'
                   END AS work_item_type,
                   COALESCE(NULLIF(service_time_entries.booking_name, ''), users.full_name, '-') AS user_name
            FROM invoice_time_entries
            JOIN service_time_entries ON service_time_entries.id = invoice_time_entries.time_entry_id
            LEFT JOIN services ON services.id = service_time_entries.service_id
            LEFT JOIN flat_fees ON flat_fees.id = service_time_entries.flat_fee_id
            LEFT JOIN users ON users.id = service_time_entries.user_id
            WHERE invoice_time_entries.invoice_id = ?
            ORDER BY COALESCE(service_time_entries.start_date, service_time_entries.work_date)
            """,
            (invoice_id,),
        ).fetchall()
    line_items = [dict(row) for row in lines]
    counted_license_sources: set[int] = set()
    for line in line_items:
        line_subtotal = int(line.get("subtotal_cents") or 0)
        if not line_subtotal:
            line_subtotal = int(line.get("amount_cents") or 0) + int(line.get("discount_cents") or 0)
        line["subtotal_cents"] = line_subtotal
        value = (line.get("discount_value") or "").strip()
        line["adjustment_kind"] = "surcharge" if value.startswith("-") or (line.get("discount_cents") or 0) < 0 else "discount"
        line["adjustment_value"] = value.removeprefix("-")
        line["stored_description"] = line.get("description", "")
        line["description"] = append_description_detail(line.get("description", ""), line.get("source_description"))
        quantity_text = line.get("quantity_text") or ""
        quantity_parts = quantity_text.split(" ", 1)
        try:
            quantity_value = parse_optional_decimal(quantity_parts[0]) if quantity_parts else None
        except ValueError:
            quantity_value = None
        quantity_suffix = quantity_parts[1] if len(quantity_parts) > 1 else ""
        aggregate_quantity = quantity_value
        if line["item_type"] == "license" and line.get("source_id") is not None:
            if line["source_id"] in counted_license_sources:
                aggregate_quantity = Decimal("0")
            else:
                counted_license_sources.add(line["source_id"])
        line["aggregate_quantity_value"] = hours_de(aggregate_quantity) if aggregate_quantity is not None else ""
        line["aggregate_quantity_suffix"] = quantity_suffix

    invoice_dict = dict(invoice)
    invoice_dict["document_url"] = (
        f"/invoices/{invoice_id}/document" if invoice_dict.get("invoice_document_stored_filename") else None
    )
    line_subtotal_cents = sum(int(line.get("subtotal_cents") or 0) for line in line_items)
    if not invoice_dict.get("subtotal_cents") and line_subtotal_cents:
        invoice_dict["subtotal_cents"] = line_subtotal_cents
    return {
        "invoice": invoice_dict,
        "lines": line_items,
        "linked_entries": [dict(row) for row in linked_entries],
        "form": {},
    }


@app.get("/invoices/{invoice_id}")
def invoice_detail(
    request: Request,
    invoice_id: int,
    _: dict[str, Any] = Depends(require_permission("billing.create")),
):
    return render(request, "invoice_detail.html", invoice_detail_context(invoice_id))


@app.get("/invoices/{invoice_id}/positions/edit")
def edit_invoice_positions(
    request: Request,
    invoice_id: int,
    user: dict[str, Any] = Depends(require_permission("billing.create")),
):
    context = invoice_detail_context(invoice_id)
    invoice = context["invoice"]
    requires_superadmin = (
        invoice["status"] != "draft"
        or bool(invoice.get("datev_invoice_number") or invoice.get("datev_invoice_date"))
    )
    if requires_superadmin and not is_superadmin(user):
        raise HTTPException(
            status_code=403,
            detail="Finalisierte Rechnungspositionen können nur von SuperAdmins angepasst werden.",
        )
    return render(request, "invoice_positions_form.html", context)


@app.post("/invoices/{invoice_id}/positions")
def update_invoice_positions(
    request: Request,
    invoice_id: int,
    line_item_ids: list[int] | None = Form(None),
    line_datev_accounts: list[str] | None = Form(None),
    line_descriptions: list[str] | None = Form(None),
    line_quantity_texts: list[str] | None = Form(None),
    line_subtotal_amounts: list[str] | None = Form(None),
    line_discount_kinds: list[str] | None = Form(None),
    line_discount_units: list[str] | None = Form(None),
    line_discount_values: list[str] | None = Form(None),
    line_comments: list[str] | None = Form(None),
    user: dict[str, Any] = Depends(require_permission("billing.create")),
):
    return save_invoice_lines(
        request, invoice_id, user, line_item_ids, line_discount_units, line_discount_values, line_comments,
        kinds=line_discount_kinds,
        edit_positions=True, accounts=line_datev_accounts, descriptions=line_descriptions,
        quantities=line_quantity_texts, subtotals=line_subtotal_amounts,
    )


@app.post("/invoices/{invoice_id}/line-discounts")
def update_invoice_line_discounts(
    request: Request,
    invoice_id: int,
    line_item_ids: list[int] | None = Form(None),
    line_discount_kinds: list[str] | None = Form(None),
    line_discount_units: list[str] | None = Form(None),
    line_discount_values: list[str] | None = Form(None),
    line_comments: list[str] | None = Form(None),
    user: dict[str, Any] = Depends(require_permission("billing.create")),
):
    return save_invoice_lines(
        request, invoice_id, user, line_item_ids, line_discount_units, line_discount_values, line_comments,
        kinds=line_discount_kinds,
    )


def save_invoice_lines(
    request: Request,
    invoice_id: int,
    user: dict[str, Any],
    line_item_ids: list[int] | None,
    units: list[str] | None,
    values: list[str] | None,
    comments: list[str] | None,
    *,
    kinds: list[str] | None = None,
    edit_positions: bool = False,
    finalize_form: dict[str, str] | None = None,
    accounts: list[str] | None = None,
    descriptions: list[str] | None = None,
    quantities: list[str] | None = None,
    subtotals: list[str] | None = None,
):
    line_ids = line_item_ids or []
    try:
        with database.connect() as connection:
            invoice = connection.execute(
                """
                SELECT invoices.status AS invoice_status, invoices.datev_invoice_number,
                       invoices.datev_invoice_date, contracts.vat_treatment AS contract_vat_treatment
                FROM invoices
                JOIN contracts ON contracts.id = invoices.contract_id
                WHERE invoices.id = ?
                """ + (" FOR UPDATE OF invoices" if database.IS_POSTGRES else ""),
                (invoice_id,),
            ).fetchone()
            if invoice is None:
                raise HTTPException(status_code=404, detail="Rechnung nicht gefunden.")
            if finalize_form is not None and invoice["invoice_status"] != "draft":
                return redirect_to(f"/invoices/{invoice_id}")
            if (invoice["invoice_status"] != "draft" or invoice["datev_invoice_number"]
                    or invoice["datev_invoice_date"]) and not is_superadmin(user):
                raise HTTPException(status_code=403, detail="Nur SuperAdmins können diese Rechnung bearbeiten.")

            # Keep supporting clients that finalize an already saved draft without posting lines.
            if finalize_form is not None and not line_ids:
                finalize_draft(connection, invoice_id, finalize_form)
                return redirect_to(f"/invoices/{invoice_id}")

            rows = connection.execute(
                "SELECT * FROM invoice_line_items WHERE invoice_id = ?", (invoice_id,)
            ).fetchall()
            by_id = {row["id"]: row for row in rows}
            if not rows or len(line_ids) != len(rows) or set(line_ids) != set(by_id):
                raise HTTPException(status_code=400, detail="Positionen passen nicht zu dieser Rechnung.")
            fields = (kinds, units, values, comments, accounts, descriptions, quantities, subtotals)
            if any(field is not None and len(field) != len(rows) for field in fields):
                raise ValueError("Unvollständige Positionsdaten. Bitte alle Positionen prüfen.")

            if kinds is not None and (values is None or units is None):
                raise ValueError("Bitte Wert und Einheit für die Anpassung übermitteln.")

            updates = []
            subtotal = discount_sum = 0
            for index, line_id in enumerate(line_ids):
                row = by_id[line_id]
                amount = row["subtotal_cents"] or row["amount_cents"] + (row["discount_cents"] or 0)
                if edit_positions:
                    amount = parse_amount_to_cents(subtotals[index] if subtotals else "")
                    if amount > 2_147_483_647:
                        raise ValueError("Die Zwischensumme ist zu hoch.")
                    if amount <= 0:
                        raise ValueError("Die Zwischensumme einer Position muss größer als 0 sein.")
                comment = comments[index].strip() if comments is not None else row["comment"]
                if comment and (len(comment) > 4000 or "\x00" in comment):
                    raise ValueError("Bitte einen gültigen Kommentar mit maximal 4000 Zeichen eingeben.")
                discount = normalize_line_discount(
                    amount, units[index] if units else ("percent" if row["discount_type"] == "percent" else "absolute"),
                    values[index] if values else row["discount_value"],
                    kinds[index] if kinds is not None else None,
                )
                subtotal += amount
                discount_sum += discount["discount_cents"]
                updates.append((
                    accounts[index].strip() if accounts else row["datev_account"],
                    sanitize_rich_text(descriptions[index]) if descriptions else row["description"],
                    required_text(quantities[index], "Menge") if quantities else row["quantity_text"],
                    comment or None, amount, discount["discount_type"], discount["discount_value"],
                    discount["discount_cents"], amount - discount["discount_cents"], line_id, invoice_id,
                ))

            amounts = invoice_amounts_from_line_discounts(
                {"vat_treatment": invoice["contract_vat_treatment"]}, subtotal, discount_sum
            )
            if max(subtotal, amounts["gross_total_cents"]) > 2_147_483_647:
                raise ValueError("Der Rechnungsbetrag ist zu hoch.")
            connection.executemany(
                """
                UPDATE invoice_line_items
                SET datev_account = ?, description = ?, quantity_text = ?, comment = ?,
                    subtotal_cents = ?, discount_type = ?, discount_value = ?, discount_cents = ?, amount_cents = ?
                WHERE id = ? AND invoice_id = ?
                """,
                updates,
            )
            connection.execute(
                """
                UPDATE invoices
                SET subtotal_cents = ?,
                    discount_type = ?,
                    discount_value = ?,
                    discount_cents = ?,
                    total_cents = ?,
                    vat_treatment = ?,
                    vat_rate_percent = ?,
                    vat_cents = ?,
                    gross_total_cents = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    amounts["subtotal_cents"],
                    amounts["discount_type"],
                    amounts["discount_value"],
                    amounts["discount_cents"],
                    amounts["total_cents"],
                    amounts["vat_treatment"],
                    amounts["vat_rate_percent"],
                    amounts["vat_cents"],
                    amounts["gross_total_cents"],
                    now_iso(),
                    invoice_id,
                ),
            )
            if finalize_form is not None:
                finalize_draft(connection, invoice_id, finalize_form)
    except ValueError as exc:
        context = invoice_detail_context(invoice_id)
        error_key = "position_error" if edit_positions else "discount_error"
        if finalize_form is not None:
            context["form"] = finalize_form
            error_key = "finalize_error"
        context[error_key] = str(exc)
        indices = {line_id: i for i, line_id in enumerate(line_ids)}
        for line in context["lines"]:
            if line["id"] not in indices:
                continue
            index = indices[line["id"]]
            if values is not None and index < len(values):
                entered = values[index].strip()
                if kinds is None:
                    line["adjustment_kind"] = "surcharge" if entered.startswith("-") else "discount"
                    entered = entered.removeprefix("-")
                line["adjustment_value"] = entered
            for key, field in (("comment", comments), ("adjustment_kind", kinds), ("discount_type", units),
                               ("stored_description", descriptions), ("quantity_text", quantities),
                               ("datev_account", accounts), ("submitted_subtotal", subtotals)):
                if field and index < len(field):
                    line[key] = sanitize_rich_text(field[index]) if key == "stored_description" else field[index]
        template = "invoice_positions_form.html" if edit_positions else "invoice_detail.html"
        return render(request, template, context, status_code=400)
    return redirect_to(f"/invoices/{invoice_id}")


@app.post("/invoices/{invoice_id}/update")
def update_invoice(
    request: Request,
    invoice_id: int,
    invoice_number: str = Form(""),
    period_start: str = Form(""),
    period_end: str = Form(""),
    datev_invoice_number: str = Form(""),
    datev_invoice_date: str = Form(""),
    _: dict[str, Any] = Depends(require_superadmin),
):
    form_values = {
        "invoice_number": invoice_number,
        "period_start": period_start,
        "period_end": period_end,
        "datev_invoice_number": datev_invoice_number,
        "datev_invoice_date": datev_invoice_date,
    }
    try:
        cleaned_invoice_number = required_text(invoice_number, "Interne Rechnungsnummer")
        parsed_period_start = parse_iso_date(period_start)
        parsed_period_end = parse_iso_date(period_end)
        if parsed_period_start is None or parsed_period_end is None:
            raise ValueError("Bitte einen gültigen Abrechnungszeitraum eingeben.")
        if parsed_period_end < parsed_period_start:
            raise ValueError("Das Ende des Abrechnungszeitraums darf nicht vor dem Start liegen.")
        cleaned_datev_invoice_number = datev_invoice_number.strip()
        parsed_datev_invoice_date = parse_iso_date(datev_invoice_date) if datev_invoice_date.strip() else None
        if datev_invoice_date.strip() and parsed_datev_invoice_date is None:
            raise ValueError("Bitte ein gültiges DATEV-Rechnungsdatum eingeben.")
    except ValueError as exc:
        context = invoice_detail_context(invoice_id)
        context.update({"edit_error": str(exc), "form": form_values})
        return render(request, "invoice_detail.html", context, status_code=400)

    timestamp = now_iso()
    with database.connect() as connection:
        invoice = connection.execute(
            """
            SELECT invoices.status AS invoice_status,
                   contracts.vat_treatment AS contract_vat_treatment
            FROM invoices
            JOIN contracts ON contracts.id = invoices.contract_id
            WHERE invoices.id = ?
            """,
            (invoice_id,),
        ).fetchone()
        if invoice is None:
            raise HTTPException(status_code=404, detail="Rechnung nicht gefunden.")
        duplicate = connection.execute(
            """
            SELECT id
            FROM invoices
            WHERE invoice_number = ? AND id != ?
            """,
            (cleaned_invoice_number, invoice_id),
        ).fetchone()
        if duplicate is not None:
            context = invoice_detail_context(invoice_id)
            context.update({
                "edit_error": "Diese interne Rechnungsnummer wird bereits verwendet.",
                "form": form_values,
            })
            return render(request, "invoice_detail.html", context, status_code=400)
        if invoice["invoice_status"] == "finalized":
            if not cleaned_datev_invoice_number:
                context = invoice_detail_context(invoice_id)
                context.update({"edit_error": "Bitte die DATEV-Rechnungsnummer eingeben.", "form": form_values})
                return render(request, "invoice_detail.html", context, status_code=400)
            if parsed_datev_invoice_date is None:
                context = invoice_detail_context(invoice_id)
                context.update({"edit_error": "Bitte das DATEV-Rechnungsdatum eingeben.", "form": form_values})
                return render(request, "invoice_detail.html", context, status_code=400)
        totals = connection.execute(
            """
            SELECT COALESCE(SUM(
                       CASE
                           WHEN subtotal_cents IS NULL OR subtotal_cents = 0
                           THEN amount_cents + COALESCE(discount_cents, 0)
                           ELSE subtotal_cents
                       END
                   ), 0) AS subtotal_cents,
                   COALESCE(SUM(discount_cents), 0) AS discount_cents
            FROM invoice_line_items
            WHERE invoice_id = ?
            """,
            (invoice_id,),
        ).fetchone()
        amounts = invoice_amounts_from_line_discounts(
            {"vat_treatment": invoice["contract_vat_treatment"]},
            totals["subtotal_cents"],
            totals["discount_cents"],
        )
        connection.execute(
            """
            UPDATE invoices
            SET invoice_number = ?,
                period_start = ?,
                period_end = ?,
                datev_invoice_number = ?,
                datev_invoice_date = ?,
                subtotal_cents = ?,
                discount_type = ?,
                discount_value = ?,
                discount_cents = ?,
                total_cents = ?,
                vat_treatment = ?,
                vat_rate_percent = ?,
                vat_cents = ?,
                gross_total_cents = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                cleaned_invoice_number,
                parsed_period_start.isoformat(),
                parsed_period_end.isoformat(),
                cleaned_datev_invoice_number,
                parsed_datev_invoice_date.isoformat() if parsed_datev_invoice_date else None,
                amounts["subtotal_cents"],
                amounts["discount_type"],
                amounts["discount_value"],
                amounts["discount_cents"],
                amounts["total_cents"],
                amounts["vat_treatment"],
                amounts["vat_rate_percent"],
                amounts["vat_cents"],
                amounts["gross_total_cents"],
                timestamp,
                invoice_id,
            ),
        )
    return redirect_to(f"/invoices/{invoice_id}")


@app.get("/invoices/{invoice_id}/document")
def invoice_document(invoice_id: int, _: dict[str, Any] = Depends(require_permission("billing.create"))):
    invoice = fetch_one(
        "SELECT invoice_document_original_filename, invoice_document_stored_filename FROM invoices WHERE id = ?",
        (invoice_id,),
        "Rechnung nicht gefunden.",
    )
    if not invoice["invoice_document_stored_filename"]:
        raise HTTPException(status_code=404, detail="Kein Rechnungsdokument hinterlegt.")
    path = database.INVOICE_DOCUMENT_DIR / invoice["invoice_document_stored_filename"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Rechnungsdokument nicht gefunden.")
    filename = invoice["invoice_document_original_filename"] or invoice["invoice_document_stored_filename"]
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=filename,
        headers={"Content-Disposition": f"inline; filename=\"{filename}\""},
    )


@app.post("/invoices/{invoice_id}/document")
def upload_invoice_document(
    request: Request,
    invoice_id: int,
    document: UploadFile | None = File(None),
    _: dict[str, Any] = Depends(require_permission("billing.create")),
):
    try:
        original_filename, stored_filename = save_invoice_document(document)
        if not stored_filename:
            raise ValueError("Bitte ein Rechnungsdokument auswählen.")
    except (ValueError, OSError) as exc:
        context = invoice_detail_context(invoice_id)
        context.update({"document_error": str(exc)})
        return render(request, "invoice_detail.html", context, status_code=400)

    timestamp = now_iso()
    with database.connect() as connection:
        result = connection.execute(
            """
            UPDATE invoices
            SET invoice_document_original_filename = ?,
                invoice_document_stored_filename = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (original_filename, stored_filename, timestamp, invoice_id),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Rechnung nicht gefunden.")
    return redirect_to(f"/invoices/{invoice_id}")


@app.post("/invoices/{invoice_id}/delete")
def delete_invoice(
    invoice_id: int,
    user: dict[str, Any] = Depends(require_permission("billing.create")),
):
    timestamp = now_iso()
    with database.connect() as connection:
        invoice = connection.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if invoice is None:
            raise HTTPException(status_code=404, detail="Rechnung nicht gefunden.")
        if invoice["status"] != "draft":
            raise HTTPException(status_code=400, detail="Nur Rechnungsentwürfe können gelöscht werden.")
        if (invoice["datev_invoice_number"] or invoice["datev_invoice_date"]) and not is_superadmin(user):
            raise HTTPException(
                status_code=403,
                detail="Wieder geöffnete DATEV-Rechnungen können nur von SuperAdmins gelöscht werden.",
            )
        release_draft_invoice_links(connection, invoice_id, timestamp)
        connection.execute("DELETE FROM invoices WHERE id = ?", (invoice_id,))
    return redirect_to("/billing")


@app.post("/invoices/{invoice_id}/reopen")
def reopen_invoice(
    invoice_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        invoice = connection.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        if invoice is None:
            raise HTTPException(status_code=404, detail="Rechnung nicht gefunden.")
        if invoice["status"] != "finalized":
            return redirect_to(f"/invoices/{invoice_id}")
        connection.execute(
            """
            UPDATE invoices
            SET status = 'draft',
                updated_at = ?
            WHERE id = ?
            """,
            (timestamp, invoice_id),
        )
        connection.execute(
            """
            UPDATE service_time_entries
            SET invoice_id = NULL,
                status = CASE WHEN status = 'billed' THEN 'approved' ELSE status END,
                updated_at = ?
            WHERE invoice_id = ?
               OR id IN (
                   SELECT time_entry_id
                   FROM invoice_time_entries
                   WHERE invoice_id = ?
               )
            """,
            (timestamp, invoice_id, invoice_id),
        )
    return redirect_to(f"/invoices/{invoice_id}")


@app.get("/settings")
def settings_form(
    request: Request,
    _: dict[str, Any] = Depends(require_permission("settings.manage")),
):
    settings = app_settings()
    return render(
        request,
        "settings.html",
        {
            "form": {
                "license_billable_lead_days": settings["license_billable_lead_days"],
                "contract_end_notification_days": settings["contract_end_notification_days"],
                "billing_rate_unit": settings["billing_rate_unit"],
                "workday_hours": hours_de(settings["workday_hours"]),
            }
        },
    )


@app.post("/settings")
def update_settings(
    request: Request,
    license_billable_lead_days: int = Form(30),
    contract_end_notification_days: int = Form(90),
    billing_rate_unit: str = Form("day"),
    workday_hours: str = Form("8"),
    _: dict[str, Any] = Depends(require_permission("settings.manage")),
):
    form_values = {
        "license_billable_lead_days": license_billable_lead_days,
        "contract_end_notification_days": contract_end_notification_days,
        "billing_rate_unit": billing_rate_unit,
        "workday_hours": workday_hours,
    }
    try:
        lead_days = max(0, int(license_billable_lead_days))
        contract_end_days = max(0, int(contract_end_notification_days))
        if billing_rate_unit not in {"hour", "day"}:
            raise ValueError("Bitte Stunden- oder Tagesansicht auswählen.")
        parsed_workday_hours = parse_optional_positive_decimal(workday_hours, Decimal("8"))
        if parsed_workday_hours is None:
            parsed_workday_hours = Decimal("8")
    except (TypeError, ValueError) as exc:
        return render(
            request,
            "settings.html",
            {"form": form_values, "error": str(exc)},
            status_code=400,
        )

    timestamp = now_iso()
    values = {
        "license_billable_lead_days": str(lead_days),
        "contract_end_notification_days": str(contract_end_days),
        "billing_rate_unit": billing_rate_unit,
        "workday_hours": str(parsed_workday_hours),
    }
    with database.connect() as connection:
        for key, value in values.items():
            connection.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key)
                DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, timestamp),
            )
    return redirect_to("/settings")


@app.get("/settings/export.xlsx")
def export_all_data(
    user: dict[str, Any] = Depends(require_superadmin),
):
    workbook, filename = create_database_export_workbook(user["username"])
    return StreamingResponse(
        BytesIO(workbook),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


CATALOG_KIND_OPTIONS = {
    "license": "Lizenzart",
    "service": "Dienstleistungsart",
    "flat_fee": "Pauschalart",
}

CATALOG_TYPE_META = {
    "license": {
        "table": "license_types",
        "usage_table": "licenses",
        "usage_column": "license_type_id",
        "label": "Lizenzart",
        "not_found": "Lizenzart nicht gefunden.",
    },
    "service": {
        "table": "service_types",
        "usage_table": "services",
        "usage_column": "service_type_id",
        "label": "Dienstleistungsart",
        "not_found": "Dienstleistungsart nicht gefunden.",
    },
    "flat_fee": {
        "table": "flat_fee_types",
        "usage_table": "flat_fees",
        "usage_column": "flat_fee_type_id",
        "label": "Pauschalart",
        "not_found": "Pauschalart nicht gefunden.",
    },
}


def validate_catalog_kind(value: str | None) -> str:
    kind = (value or "").strip()
    if kind not in CATALOG_TYPE_META:
        raise ValueError("Bitte eine gültige Katalogart auswählen.")
    return kind


def catalog_type_usage_count(connection, kind: str, type_id: int) -> int:
    meta = CATALOG_TYPE_META[kind]
    return connection.execute(
        f"SELECT COUNT(*) FROM {meta['usage_table']} WHERE {meta['usage_column']} = ?",
        (type_id,),
    ).fetchone()[0]


def fetch_catalog_type(connection, kind: str, type_id: int):
    table = CATALOG_TYPE_META[kind]["table"]
    return connection.execute(f"SELECT * FROM {table} WHERE id = ?", (type_id,)).fetchone()


def catalog_type_duplicate(connection, kind: str, name: str, type_id: int | None = None) -> bool:
    table = CATALOG_TYPE_META[kind]["table"]
    if type_id is None:
        return connection.execute(f"SELECT id FROM {table} WHERE name = ?", (name,)).fetchone() is not None
    return (
        connection.execute(
            f"SELECT id FROM {table} WHERE name = ? AND id != ?",
            (name, type_id),
        ).fetchone()
        is not None
    )


def insert_catalog_type(connection, kind: str, name: str, datev_account: str, description: str, active: int, timestamp: str) -> int:
    if kind == "service":
        cursor = connection.execute(
            """
            INSERT INTO service_types (
                name, datev_account, default_hourly_rate_cents,
                description, active, created_at, updated_at
            )
            VALUES (?, ?, 0, ?, ?, ?, ?)
            """,
            (name, datev_account, description, active, timestamp, timestamp),
        )
    else:
        table = CATALOG_TYPE_META[kind]["table"]
        cursor = connection.execute(
            f"""
            INSERT INTO {table} (name, datev_account, description, active, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (name, datev_account, description, active, timestamp, timestamp),
        )
    return cursor.lastrowid


def update_catalog_type_record(
    connection,
    kind: str,
    type_id: int,
    name: str,
    datev_account: str,
    description: str,
    active: int,
    timestamp: str,
) -> None:
    table = CATALOG_TYPE_META[kind]["table"]
    connection.execute(
        f"""
        UPDATE {table}
        SET name = ?,
            datev_account = ?,
            description = ?,
            active = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (name, datev_account, description, active, timestamp, type_id),
    )


def render_catalog_type_form(
    request: Request,
    source_kind: str,
    type_id: int,
    form: dict[str, Any],
    usage_count: int,
    error: str | None = None,
    status_code: int = 200,
):
    return render(
        request,
        "catalog_type_form.html",
        {
            "catalog_kind": source_kind,
            "catalog_kind_options": CATALOG_KIND_OPTIONS,
            "form_title": "Katalogeintrag bearbeiten",
            "form_action": f"/catalog/types/{source_kind}/{type_id}/update",
            "cancel_url": "/catalog",
            "usage_count": usage_count,
            "can_change_kind": usage_count == 0,
            "form": form,
            "error": error,
        },
        status_code=status_code,
    )


@app.get("/catalog")
def catalog_index(
    request: Request,
    tab: str = Query("licenses"),
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    with database.connect() as connection:
        license_types = connection.execute(
            """
            SELECT license_types.*,
                   COUNT(licenses.id) AS usage_count
            FROM license_types
            LEFT JOIN licenses ON licenses.license_type_id = license_types.id
            GROUP BY license_types.id
            ORDER BY license_types.name
            """
        ).fetchall()
        service_types = connection.execute(
            """
            SELECT service_types.*,
                   COUNT(services.id) AS usage_count
            FROM service_types
            LEFT JOIN services ON services.service_type_id = service_types.id
            GROUP BY service_types.id
            ORDER BY service_types.name
            """
        ).fetchall()
        flat_fee_types = connection.execute(
            """
            SELECT flat_fee_types.*,
                   COUNT(flat_fees.id) AS usage_count
            FROM flat_fee_types
            LEFT JOIN flat_fees ON flat_fees.flat_fee_type_id = flat_fee_types.id
            GROUP BY flat_fee_types.id
            ORDER BY flat_fee_types.name
            """
        ).fetchall()

    catalog_items: list[dict[str, Any]] = []
    for row in license_types:
        item = dict(row)
        item.update(
            {
                "kind": "license",
                "kind_label": "Lizenzart",
                "default_hourly_rate_cents": None,
                "edit_url": f"/catalog/types/license/{item['id']}/edit",
                "activate_url": f"/catalog/types/license/{item['id']}/activate",
                "delete_url": f"/catalog/types/license/{item['id']}/delete",
                "is_seeded": item["name"] in DEFAULT_LICENSE_TYPE_NAMES,
            }
        )
        catalog_items.append(item)
    for row in service_types:
        item = dict(row)
        item.update(
            {
                "kind": "service",
                "kind_label": "Dienstleistungsart",
                "edit_url": f"/catalog/types/service/{item['id']}/edit",
                "activate_url": f"/catalog/types/service/{item['id']}/activate",
                "delete_url": f"/catalog/types/service/{item['id']}/delete",
                "is_seeded": item["name"] in DEFAULT_SERVICE_TYPE_NAMES,
            }
        )
        catalog_items.append(item)
    for row in flat_fee_types:
        item = dict(row)
        item.update(
            {
                "kind": "flat_fee",
                "kind_label": "Pauschalart",
                "default_hourly_rate_cents": None,
                "edit_url": f"/catalog/types/flat_fee/{item['id']}/edit",
                "activate_url": f"/catalog/types/flat_fee/{item['id']}/activate",
                "delete_url": f"/catalog/types/flat_fee/{item['id']}/delete",
                "is_seeded": False,
            }
        )
        catalog_items.append(item)
    catalog_items.sort(key=lambda item: (item["kind_label"], (item["name"] or "").lower()))

    return render(
        request,
        "catalog.html",
        {
            "catalog_items": catalog_items,
            "catalog_kind_options": CATALOG_KIND_OPTIONS,
            "form": {"catalog_kind": tab if tab in {"license", "service", "flat_fee"} else "license"},
        },
    )


@app.post("/catalog/types")
def create_catalog_type(
    request: Request,
    catalog_kind: str = Form(...),
    name: str = Form(...),
    datev_account: str = Form(...),
    description: str = Form(""),
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    form_values = {
        "catalog_kind": catalog_kind,
        "name": name,
        "datev_account": datev_account,
        "description": description,
    }
    try:
        cleaned_kind = catalog_kind.strip()
        if cleaned_kind not in {"license", "service", "flat_fee"}:
            raise ValueError("Bitte eine gültige Katalogart auswählen.")
        cleaned_name = required_text(name, "Name")
        cleaned_datev_account = required_text(datev_account, "DATEV-Konto")
        default_rate_cents = 0
    except ValueError as exc:
        response = catalog_index(request)
        response.context.update({"form": form_values, "error": str(exc)})
        response.status_code = 400
        return response

    timestamp = now_iso()
    with database.connect() as connection:
        if cleaned_kind == "license":
            connection.execute(
                """
                INSERT INTO license_types (name, datev_account, description, active, created_at, updated_at)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    datev_account = excluded.datev_account,
                    description = excluded.description,
                    active = 1,
                    updated_at = excluded.updated_at
                """,
                (cleaned_name, cleaned_datev_account, description.strip(), timestamp, timestamp),
            )
        elif cleaned_kind == "service":
            connection.execute(
                """
                INSERT INTO service_types (
                    name, datev_account, default_hourly_rate_cents,
                    description, active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    datev_account = excluded.datev_account,
                    default_hourly_rate_cents = excluded.default_hourly_rate_cents,
                    description = excluded.description,
                    active = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    cleaned_name,
                    cleaned_datev_account,
                    default_rate_cents,
                    description.strip(),
                    timestamp,
                    timestamp,
                ),
            )
        else:
            connection.execute(
                """
                INSERT INTO flat_fee_types (name, datev_account, description, active, created_at, updated_at)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    datev_account = excluded.datev_account,
                    description = excluded.description,
                    active = 1,
                    updated_at = excluded.updated_at
                """,
                (cleaned_name, cleaned_datev_account, description.strip(), timestamp, timestamp),
            )
    return redirect_to("/catalog")


@app.get("/catalog/types/{source_kind}/{type_id}/edit")
def edit_catalog_type_form(
    request: Request,
    source_kind: str,
    type_id: int,
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    try:
        catalog_kind = validate_catalog_kind(source_kind)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    with database.connect() as connection:
        item = fetch_catalog_type(connection, catalog_kind, type_id)
        if item is None:
            raise HTTPException(status_code=404, detail=CATALOG_TYPE_META[catalog_kind]["not_found"])
        usage_count = catalog_type_usage_count(connection, catalog_kind, type_id)
    form = dict(item)
    form["catalog_kind"] = catalog_kind
    return render_catalog_type_form(request, catalog_kind, type_id, form, usage_count)


@app.post("/catalog/types/{source_kind}/{type_id}/update")
def update_catalog_type(
    request: Request,
    source_kind: str,
    type_id: int,
    catalog_kind: str = Form(...),
    name: str = Form(...),
    datev_account: str = Form(...),
    description: str = Form(""),
    active: str = Form("1"),
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    try:
        current_kind = validate_catalog_kind(source_kind)
        target_kind = validate_catalog_kind(catalog_kind)
        cleaned_name = required_text(name, "Name")
        cleaned_datev_account = required_text(datev_account, "DATEV-Konto")
        if active not in {"0", "1"}:
            raise ValueError("Bitte einen gültigen Status auswählen.")
    except ValueError as exc:
        form_values = {
            "id": type_id,
            "catalog_kind": catalog_kind,
            "name": name,
            "datev_account": datev_account,
            "description": description,
            "active": 1 if active == "1" else 0,
        }
        return render_catalog_type_form(
            request,
            source_kind,
            type_id,
            form_values,
            0,
            str(exc),
            status_code=400,
        )

    timestamp = now_iso()
    active_value = 1 if active == "1" else 0
    cleaned_description = description.strip()
    with database.connect() as connection:
        existing = fetch_catalog_type(connection, current_kind, type_id)
        if existing is None:
            raise HTTPException(status_code=404, detail=CATALOG_TYPE_META[current_kind]["not_found"])
        usage_count = catalog_type_usage_count(connection, current_kind, type_id)
        form_values = {
            "id": type_id,
            "catalog_kind": target_kind,
            "name": cleaned_name,
            "datev_account": cleaned_datev_account,
            "description": cleaned_description,
            "active": active_value,
        }
        if target_kind != current_kind and usage_count:
            return render_catalog_type_form(
                request,
                current_kind,
                type_id,
                form_values,
                usage_count,
                "Die Art kann nur geändert werden, solange der Katalogeintrag nicht genutzt wird.",
                status_code=400,
            )
        duplicate_id = type_id if target_kind == current_kind else None
        if catalog_type_duplicate(connection, target_kind, cleaned_name, duplicate_id):
            return render_catalog_type_form(
                request,
                current_kind,
                type_id,
                form_values,
                usage_count,
                f"Eine {CATALOG_TYPE_META[target_kind]['label']} mit diesem Namen existiert bereits.",
                status_code=400,
            )
        if target_kind == current_kind:
            update_catalog_type_record(
                connection,
                current_kind,
                type_id,
                cleaned_name,
                cleaned_datev_account,
                cleaned_description,
                active_value,
                timestamp,
            )
        else:
            insert_catalog_type(
                connection,
                target_kind,
                cleaned_name,
                cleaned_datev_account,
                cleaned_description,
                active_value,
                timestamp,
            )
            connection.execute(
                f"DELETE FROM {CATALOG_TYPE_META[current_kind]['table']} WHERE id = ?",
                (type_id,),
            )
    return redirect_to("/catalog")


@app.post("/catalog/types/{catalog_kind}/{type_id}/activate")
def activate_catalog_type(
    catalog_kind: str,
    type_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    try:
        kind = validate_catalog_kind(catalog_kind)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    timestamp = now_iso()
    table = CATALOG_TYPE_META[kind]["table"]
    with database.connect() as connection:
        result = connection.execute(
            f"""
            UPDATE {table}
            SET active = 1, updated_at = ?
            WHERE id = ?
            """,
            (timestamp, type_id),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail=CATALOG_TYPE_META[kind]["not_found"])
    return redirect_to("/catalog")


@app.post("/catalog/types/{catalog_kind}/{type_id}/delete")
def delete_catalog_type(
    catalog_kind: str,
    type_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    try:
        kind = validate_catalog_kind(catalog_kind)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    timestamp = now_iso()
    table = CATALOG_TYPE_META[kind]["table"]
    with database.connect() as connection:
        item = fetch_catalog_type(connection, kind, type_id)
        if item is None:
            raise HTTPException(status_code=404, detail=CATALOG_TYPE_META[kind]["not_found"])
        usage_count = catalog_type_usage_count(connection, kind, type_id)
        if usage_count == 0:
            connection.execute(f"DELETE FROM {table} WHERE id = ?", (type_id,))
        else:
            connection.execute(
                f"""
                UPDATE {table}
                SET active = 0, updated_at = ?
                WHERE id = ?
                """,
                (timestamp, type_id),
            )
    return redirect_to("/catalog")


@app.post("/catalog/license-types")
def create_license_type(
    name: str = Form(...),
    datev_account: str = Form(...),
    description: str = Form(""),
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    timestamp = now_iso()
    with database.connect() as connection:
        connection.execute(
            """
            INSERT INTO license_types (name, datev_account, description, active, created_at, updated_at)
            VALUES (?, ?, ?, 1, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                datev_account = excluded.datev_account,
                description = excluded.description,
                active = 1,
                updated_at = excluded.updated_at
            """,
            (name.strip(), datev_account.strip(), description.strip(), timestamp, timestamp),
        )
    return redirect_to("/catalog")


@app.get("/catalog/license-types/{type_id}/edit")
def edit_license_type_form(
    request: Request,
    type_id: int,
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    return redirect_to(f"/catalog/types/license/{type_id}/edit")


@app.post("/catalog/license-types/{type_id}/update")
def update_license_type(
    request: Request,
    type_id: int,
    name: str = Form(...),
    datev_account: str = Form(...),
    description: str = Form(""),
    active: str = Form("1"),
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    form_values = {
        "id": type_id,
        "name": name,
        "datev_account": datev_account,
        "description": description,
        "active": 1 if active == "1" else 0,
    }
    try:
        cleaned_name = required_text(name, "Name")
        cleaned_datev_account = required_text(datev_account, "DATEV-Konto")
        if active not in {"0", "1"}:
            raise ValueError("Bitte einen gültigen Status auswählen.")
    except ValueError as exc:
        return render(
            request,
            "catalog_type_form.html",
            {
                "catalog_kind": "license",
                "form_title": "Lizenzart bearbeiten",
                "form_action": f"/catalog/license-types/{type_id}/update",
                "cancel_url": "/catalog",
                "form": form_values,
                "error": str(exc),
            },
            status_code=400,
        )

    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id FROM license_types WHERE id = ?",
            (type_id,),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Lizenzart nicht gefunden.")
        duplicate = connection.execute(
            "SELECT id FROM license_types WHERE name = ? AND id != ?",
            (cleaned_name, type_id),
        ).fetchone()
        if duplicate is not None:
            return render(
                request,
                "catalog_type_form.html",
                {
                    "catalog_kind": "license",
                    "form_title": "Lizenzart bearbeiten",
                    "form_action": f"/catalog/license-types/{type_id}/update",
                    "cancel_url": "/catalog",
                    "form": form_values,
                    "error": "Eine Lizenzart mit diesem Namen existiert bereits.",
                },
                status_code=400,
            )
        connection.execute(
            """
            UPDATE license_types
            SET name = ?,
                datev_account = ?,
                description = ?,
                active = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                cleaned_name,
                cleaned_datev_account,
                description.strip(),
                form_values["active"],
                timestamp,
                type_id,
            ),
        )
    return redirect_to("/catalog")


@app.post("/catalog/license-types/{type_id}/activate")
def activate_license_type(
    type_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        result = connection.execute(
            """
            UPDATE license_types
            SET active = 1, updated_at = ?
            WHERE id = ?
            """,
            (timestamp, type_id),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Lizenzart nicht gefunden.")
    return redirect_to("/catalog")


@app.post("/catalog/license-types/{type_id}/delete")
def delete_license_type(
    type_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        license_type = connection.execute(
            "SELECT * FROM license_types WHERE id = ?",
            (type_id,),
        ).fetchone()
        if license_type is None:
            raise HTTPException(status_code=404, detail="Lizenzart nicht gefunden.")
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM licenses WHERE license_type_id = ?",
            (type_id,),
        ).fetchone()[0]
        if usage_count == 0:
            connection.execute("DELETE FROM license_types WHERE id = ?", (type_id,))
        else:
            connection.execute(
                """
                UPDATE license_types
                SET active = 0, updated_at = ?
                WHERE id = ?
                """,
                (timestamp, type_id),
            )
    return redirect_to("/catalog")


@app.post("/catalog/service-types")
def create_service_type(
    name: str = Form(...),
    datev_account: str = Form(...),
    default_hourly_rate: str = Form("0"),
    description: str = Form(""),
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    default_rate_cents = parse_rate_to_hourly_cents(default_hourly_rate)
    timestamp = now_iso()
    with database.connect() as connection:
        connection.execute(
            """
            INSERT INTO service_types (
                name, datev_account, default_hourly_rate_cents,
                description, active, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                datev_account = excluded.datev_account,
                default_hourly_rate_cents = excluded.default_hourly_rate_cents,
                description = excluded.description,
                active = 1,
                updated_at = excluded.updated_at
            """,
            (
                name.strip(),
                datev_account.strip(),
                default_rate_cents,
                description.strip(),
                timestamp,
                timestamp,
            ),
        )
    return redirect_to("/catalog")


@app.get("/catalog/service-types/{type_id}/edit")
def edit_service_type_form(
    request: Request,
    type_id: int,
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    return redirect_to(f"/catalog/types/service/{type_id}/edit")


@app.post("/catalog/service-types/{type_id}/update")
def update_service_type(
    request: Request,
    type_id: int,
    name: str = Form(...),
    datev_account: str = Form(...),
    default_hourly_rate: str = Form("0"),
    description: str = Form(""),
    active: str = Form("1"),
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    form_values = {
        "id": type_id,
        "name": name,
        "datev_account": datev_account,
        "default_hourly_rate": default_hourly_rate,
        "description": description,
        "active": 1 if active == "1" else 0,
    }
    try:
        cleaned_name = required_text(name, "Name")
        cleaned_datev_account = required_text(datev_account, "DATEV-Konto")
        default_rate_cents = parse_rate_to_hourly_cents(default_hourly_rate or "0")
        if active not in {"0", "1"}:
            raise ValueError("Bitte einen gültigen Status auswählen.")
    except ValueError as exc:
        return render(
            request,
            "catalog_type_form.html",
            {
                "catalog_kind": "service",
                "form_title": "Dienstleistungsart bearbeiten",
                "form_action": f"/catalog/service-types/{type_id}/update",
                "cancel_url": "/catalog",
                "form": form_values,
                "error": str(exc),
            },
            status_code=400,
        )

    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id FROM service_types WHERE id = ?",
            (type_id,),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Dienstleistungsart nicht gefunden.")
        duplicate = connection.execute(
            "SELECT id FROM service_types WHERE name = ? AND id != ?",
            (cleaned_name, type_id),
        ).fetchone()
        if duplicate is not None:
            return render(
                request,
                "catalog_type_form.html",
                {
                    "catalog_kind": "service",
                    "form_title": "Dienstleistungsart bearbeiten",
                    "form_action": f"/catalog/service-types/{type_id}/update",
                    "cancel_url": "/catalog",
                    "form": form_values,
                    "error": "Eine Dienstleistungsart mit diesem Namen existiert bereits.",
                },
                status_code=400,
            )
        connection.execute(
            """
            UPDATE service_types
            SET name = ?,
                datev_account = ?,
                default_hourly_rate_cents = ?,
                description = ?,
                active = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                cleaned_name,
                cleaned_datev_account,
                default_rate_cents,
                description.strip(),
                form_values["active"],
                timestamp,
                type_id,
            ),
        )
    return redirect_to("/catalog")


@app.post("/catalog/service-types/{type_id}/activate")
def activate_service_type(
    type_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        result = connection.execute(
            """
            UPDATE service_types
            SET active = 1, updated_at = ?
            WHERE id = ?
            """,
            (timestamp, type_id),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Dienstleistungsart nicht gefunden.")
    return redirect_to("/catalog")


@app.post("/catalog/service-types/{type_id}/delete")
def delete_service_type(
    type_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        service_type = connection.execute(
            "SELECT * FROM service_types WHERE id = ?",
            (type_id,),
        ).fetchone()
        if service_type is None:
            raise HTTPException(status_code=404, detail="Dienstleistungsart nicht gefunden.")
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM services WHERE service_type_id = ?",
            (type_id,),
        ).fetchone()[0]
        if usage_count == 0:
            connection.execute("DELETE FROM service_types WHERE id = ?", (type_id,))
        else:
            connection.execute(
                """
                UPDATE service_types
                SET active = 0, updated_at = ?
                WHERE id = ?
                """,
                (timestamp, type_id),
            )
    return redirect_to("/catalog")


@app.post("/catalog/flat-fee-types")
def create_flat_fee_type(
    name: str = Form(...),
    datev_account: str = Form(...),
    description: str = Form(""),
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    timestamp = now_iso()
    with database.connect() as connection:
        connection.execute(
            """
            INSERT INTO flat_fee_types (name, datev_account, description, active, created_at, updated_at)
            VALUES (?, ?, ?, 1, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                datev_account = excluded.datev_account,
                description = excluded.description,
                active = 1,
                updated_at = excluded.updated_at
            """,
            (name.strip(), datev_account.strip(), description.strip(), timestamp, timestamp),
        )
    return redirect_to("/catalog")


@app.get("/catalog/flat-fee-types/{type_id}/edit")
def edit_flat_fee_type_form(
    request: Request,
    type_id: int,
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    return redirect_to(f"/catalog/types/flat_fee/{type_id}/edit")


@app.post("/catalog/flat-fee-types/{type_id}/update")
def update_flat_fee_type(
    request: Request,
    type_id: int,
    name: str = Form(...),
    datev_account: str = Form(...),
    description: str = Form(""),
    active: str = Form("1"),
    _: dict[str, Any] = Depends(require_permission("catalog.manage")),
):
    form_values = {
        "id": type_id,
        "name": name,
        "datev_account": datev_account,
        "description": description,
        "active": 1 if active == "1" else 0,
    }
    try:
        cleaned_name = required_text(name, "Name")
        cleaned_datev_account = required_text(datev_account, "DATEV-Konto")
        if active not in {"0", "1"}:
            raise ValueError("Bitte einen gültigen Status auswählen.")
    except ValueError as exc:
        return render(
            request,
            "catalog_type_form.html",
            {
                "catalog_kind": "flat_fee",
                "form_title": "Pauschalart bearbeiten",
                "form_action": f"/catalog/flat-fee-types/{type_id}/update",
                "cancel_url": "/catalog",
                "form": form_values,
                "error": str(exc),
            },
            status_code=400,
        )

    timestamp = now_iso()
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id FROM flat_fee_types WHERE id = ?",
            (type_id,),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Pauschalart nicht gefunden.")
        duplicate = connection.execute(
            "SELECT id FROM flat_fee_types WHERE name = ? AND id != ?",
            (cleaned_name, type_id),
        ).fetchone()
        if duplicate is not None:
            return render(
                request,
                "catalog_type_form.html",
                {
                    "catalog_kind": "flat_fee",
                    "form_title": "Pauschalart bearbeiten",
                    "form_action": f"/catalog/flat-fee-types/{type_id}/update",
                    "cancel_url": "/catalog",
                    "form": form_values,
                    "error": "Eine Pauschalart mit diesem Namen existiert bereits.",
                },
                status_code=400,
            )
        connection.execute(
            """
            UPDATE flat_fee_types
            SET name = ?,
                datev_account = ?,
                description = ?,
                active = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                cleaned_name,
                cleaned_datev_account,
                description.strip(),
                form_values["active"],
                timestamp,
                type_id,
            ),
        )
    return redirect_to("/catalog")


@app.post("/catalog/flat-fee-types/{type_id}/activate")
def activate_flat_fee_type(
    type_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        result = connection.execute(
            """
            UPDATE flat_fee_types
            SET active = 1, updated_at = ?
            WHERE id = ?
            """,
            (timestamp, type_id),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Pauschalart nicht gefunden.")
    return redirect_to("/catalog")


@app.post("/catalog/flat-fee-types/{type_id}/delete")
def delete_flat_fee_type(
    type_id: int,
    _: dict[str, Any] = Depends(require_superadmin),
):
    timestamp = now_iso()
    with database.connect() as connection:
        flat_fee_type = connection.execute(
            "SELECT * FROM flat_fee_types WHERE id = ?",
            (type_id,),
        ).fetchone()
        if flat_fee_type is None:
            raise HTTPException(status_code=404, detail="Pauschalart nicht gefunden.")
        usage_count = connection.execute(
            "SELECT COUNT(*) FROM flat_fees WHERE flat_fee_type_id = ?",
            (type_id,),
        ).fetchone()[0]
        if usage_count == 0:
            connection.execute("DELETE FROM flat_fee_types WHERE id = ?", (type_id,))
        else:
            connection.execute(
                """
                UPDATE flat_fee_types
                SET active = 0, updated_at = ?
                WHERE id = ?
                """,
                (timestamp, type_id),
            )
    return redirect_to("/catalog")


@app.post("/invoices/{invoice_id}/finalize")
def finalize_invoice(
    request: Request,
    invoice_id: int,
    datev_invoice_number: str = Form(""),
    datev_invoice_date: str = Form(""),
    line_item_ids: list[int] | None = Form(None),
    line_discount_kinds: list[str] | None = Form(None),
    line_discount_units: list[str] | None = Form(None),
    line_discount_values: list[str] | None = Form(None),
    line_comments: list[str] | None = Form(None),
    user: dict[str, Any] = Depends(require_permission("billing.create")),
):
    form_values = {
        "datev_invoice_number": datev_invoice_number,
        "datev_invoice_date": datev_invoice_date,
    }
    return save_invoice_lines(
        request, invoice_id, user, line_item_ids, line_discount_units, line_discount_values, line_comments,
        kinds=line_discount_kinds,
        finalize_form=form_values,
    )


def finalize_draft(connection, invoice_id: int, form: dict[str, str]) -> None:
    cleaned_datev_invoice_number = form["datev_invoice_number"].strip()
    if not cleaned_datev_invoice_number:
        raise ValueError("Bitte die DATEV-Rechnungsnummer eingeben.")
    parsed_datev_invoice_date = parse_iso_date(form["datev_invoice_date"])
    if parsed_datev_invoice_date is None:
        raise ValueError("Bitte das DATEV-Rechnungsdatum eingeben.")
    timestamp = now_iso()
    connection.execute(
        """
        UPDATE invoices
        SET status = 'finalized',
            datev_invoice_number = ?,
            datev_invoice_date = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (
            cleaned_datev_invoice_number,
            parsed_datev_invoice_date.isoformat(),
            timestamp,
            invoice_id,
        ),
    )
    connection.execute(
        """
        UPDATE service_time_entries
        SET status = 'billed', invoice_id = ?, updated_at = ?
        WHERE id IN (
            SELECT time_entry_id
            FROM invoice_time_entries
            WHERE invoice_id = ?
        )
        """,
        (invoice_id, timestamp, invoice_id),
    )


@app.get("/characteristics")
def characteristics_index(
    request: Request,
    _: dict[str, Any] = Depends(require_permission("characteristics.manage")),
):
    with database.connect() as connection:
        definitions = connection.execute(
            """
            SELECT characteristic_definitions.*,
                   (
                       SELECT COUNT(*)
                       FROM characteristic_values
                       WHERE characteristic_values.definition_id = characteristic_definitions.id
                   ) AS usage_count
            FROM characteristic_definitions
            ORDER BY target_type, name
            """
        ).fetchall()
    return render(
        request,
        "characteristics.html",
        {"definitions": [dict(row) for row in definitions]},
    )


@app.post("/characteristics")
def create_characteristic_definition(
    target_type: str = Form(...),
    key: str = Form(...),
    name: str = Form(...),
    data_type: str = Form("text"),
    is_standard: bool = Form(False),
    _: dict[str, Any] = Depends(require_permission("characteristics.manage")),
):
    if target_type not in TARGET_TYPES or data_type not in DATA_TYPES:
        raise HTTPException(status_code=400, detail="Ungültige Charakteristik.")
    try:
        cleaned_key = normalize_characteristic_key(key)
        cleaned_name = required_text(name, "Anzeigename")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    timestamp = now_iso()
    with database.connect() as connection:
        connection.execute(
            """
            INSERT INTO characteristic_definitions (
                target_type, key, name, data_type, is_standard, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(target_type, key)
            DO UPDATE SET
                name = excluded.name,
                data_type = excluded.data_type,
                is_standard = excluded.is_standard
            """,
            (
                target_type,
                cleaned_key,
                cleaned_name,
                data_type,
                1 if is_standard else 0,
                timestamp,
            ),
        )
        definition = connection.execute(
            """
            SELECT id
            FROM characteristic_definitions
            WHERE target_type = ? AND key = ?
            """,
            (target_type, cleaned_key),
        ).fetchone()
        if is_standard and definition is not None:
            materialize_standard_characteristic_for_existing(connection, definition["id"], target_type)
    return redirect_to("/characteristics")


@app.get("/characteristics/{definition_id}/edit")
def edit_characteristic_definition_form(
    request: Request,
    definition_id: int,
    _: dict[str, Any] = Depends(require_permission("characteristics.manage")),
):
    with database.connect() as connection:
        definition = connection.execute(
            """
            SELECT characteristic_definitions.*,
                   (
                       SELECT COUNT(*)
                       FROM characteristic_values
                       WHERE characteristic_values.definition_id = characteristic_definitions.id
                   ) AS usage_count
            FROM characteristic_definitions
            WHERE id = ?
            """,
            (definition_id,),
        ).fetchone()
    if definition is None:
        raise HTTPException(status_code=404, detail="Merkmal nicht gefunden.")
    return render(
        request,
        "characteristic_form.html",
        {
            "form_title": "Merkmal bearbeiten",
            "form_action": f"/characteristics/{definition_id}/update",
            "cancel_url": "/characteristics",
            "form": dict(definition),
            "target_locked": definition["usage_count"] > 0,
        },
    )


@app.post("/characteristics/{definition_id}/update")
def update_characteristic_definition(
    request: Request,
    definition_id: int,
    target_type: str = Form(...),
    key: str = Form(...),
    name: str = Form(...),
    data_type: str = Form("text"),
    is_standard: bool = Form(False),
    _: dict[str, Any] = Depends(require_permission("characteristics.manage")),
):
    form_values = {
        "id": definition_id,
        "target_type": target_type,
        "key": key,
        "name": name,
        "data_type": data_type,
        "is_standard": 1 if is_standard else 0,
        "usage_count": 0,
    }
    try:
        cleaned_key = normalize_characteristic_key(key)
        cleaned_name = required_text(name, "Anzeigename")
        if target_type not in TARGET_TYPES:
            raise ValueError("Bitte ein gültiges Zielobjekt auswählen.")
        if data_type not in DATA_TYPES:
            raise ValueError("Bitte einen gültigen Datentyp auswählen.")
    except ValueError as exc:
        return render(
            request,
            "characteristic_form.html",
            {
                "form_title": "Merkmal bearbeiten",
                "form_action": f"/characteristics/{definition_id}/update",
                "cancel_url": "/characteristics",
                "form": form_values,
                "target_locked": False,
                "error": str(exc),
            },
            status_code=400,
        )

    with database.connect() as connection:
        existing = connection.execute(
            """
            SELECT characteristic_definitions.*,
                   (
                       SELECT COUNT(*)
                       FROM characteristic_values
                       WHERE characteristic_values.definition_id = characteristic_definitions.id
                   ) AS usage_count
            FROM characteristic_definitions
            WHERE id = ?
            """,
            (definition_id,),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Merkmal nicht gefunden.")

        target_locked = existing["usage_count"] > 0
        if target_locked:
            target_type = existing["target_type"]
            form_values["target_type"] = target_type
        form_values["usage_count"] = existing["usage_count"]

        duplicate = connection.execute(
            """
            SELECT id
            FROM characteristic_definitions
            WHERE target_type = ? AND key = ? AND id != ?
            """,
            (target_type, cleaned_key, definition_id),
        ).fetchone()
        if duplicate is not None:
            return render(
                request,
                "characteristic_form.html",
                {
                    "form_title": "Merkmal bearbeiten",
                    "form_action": f"/characteristics/{definition_id}/update",
                    "cancel_url": "/characteristics",
                    "form": form_values,
                    "target_locked": target_locked,
                    "error": "Ein Merkmal mit diesem Schlüssel existiert für dieses Zielobjekt bereits.",
                },
                status_code=400,
            )

        connection.execute(
            """
            UPDATE characteristic_definitions
            SET target_type = ?,
                key = ?,
                name = ?,
                data_type = ?,
                is_standard = ?
            WHERE id = ?
            """,
            (
                target_type,
                cleaned_key,
                cleaned_name,
                data_type,
                1 if is_standard else 0,
                definition_id,
            ),
        )
        if is_standard:
            materialize_standard_characteristic_for_existing(connection, definition_id, target_type)
    return redirect_to("/characteristics")


@app.post("/characteristics/{definition_id}/delete")
def delete_characteristic_definition(
    definition_id: int,
    _: dict[str, Any] = Depends(require_permission("characteristics.manage")),
):
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id FROM characteristic_definitions WHERE id = ?",
            (definition_id,),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Merkmal nicht gefunden.")
        connection.execute(
            "DELETE FROM characteristic_values WHERE definition_id = ?",
            (definition_id,),
        )
        connection.execute(
            "DELETE FROM characteristic_definitions WHERE id = ?",
            (definition_id,),
        )
    return redirect_to("/characteristics")


def api_key_csrf_token(user: dict[str, Any]) -> str:
    return create_session_token({"purpose": "api-key-management", "user_id": user["id"]})


def validate_api_key_csrf(token: str, user: dict[str, Any]) -> None:
    payload = read_session_token(token)
    if not payload or payload.get("purpose") != "api-key-management" or payload.get("user_id") != user["id"]:
        raise HTTPException(status_code=403, detail="Formular abgelaufen. Bitte Seite neu laden.")


def api_key_form_context(user: dict[str, Any]) -> dict[str, Any]:
    with database.connect() as connection:
        users = connection.execute(
            """SELECT users.id, users.full_name, users.username FROM users
               JOIN roles ON roles.id = users.role_id
               WHERE users.active = 1 AND (roles.name = 'admin' OR EXISTS (
                   SELECT 1 FROM role_permissions
                   JOIN permissions ON permissions.id = role_permissions.permission_id
                   WHERE role_permissions.role_id = users.role_id AND permissions.key = 'time.create'
               )) ORDER BY users.full_name"""
        ).fetchall()
        contracts = connection.execute(
            "SELECT id, contract_number, title, status FROM contracts ORDER BY contract_number, id"
        ).fetchall()
    return {
        "booking_users": users, "contracts": contracts, "csrf_token": api_key_csrf_token(user),
        "values": {"name": "", "user_id": "", "owner_type": "account" if users else "external",
                   "booking_name": "", "expires_on": "", "contract_ids": []},
    }


def api_key_expiry_date(expires_at: str | None) -> str:
    if not expires_at:
        return ""
    return (datetime.fromisoformat(expires_at).astimezone(timezone.utc).date() - timedelta(days=1)).isoformat()


def parse_api_key_expiry(expires_on: str) -> str | None:
    if not expires_on:
        return None
    expires_date = date.fromisoformat(expires_on)
    if expires_date < datetime.now(timezone.utc).date():
        raise ValueError("Das Ablaufdatum darf nicht in der Vergangenheit liegen.")
    return datetime.combine(expires_date + timedelta(days=1), datetime.min.time(), timezone.utc).isoformat()


def api_key_edit_context(user: dict[str, Any], key_id: int) -> dict[str, Any]:
    context = api_key_form_context(user)
    with database.connect() as connection:
        key = connection.execute(
            """SELECT api_keys.id, api_keys.name, api_keys.key_prefix, api_keys.user_id,
                      api_keys.booking_name, api_keys.expires_at, api_keys.revoked_at,
                      COALESCE(users.full_name, api_keys.booking_name) AS full_name
               FROM api_keys LEFT JOIN users ON users.id = api_keys.user_id
               WHERE api_keys.id = ?""", (key_id,),
        ).fetchone()
        if key is None:
            raise HTTPException(status_code=404, detail="API-Schlüssel nicht gefunden.")
        if key["revoked_at"]:
            raise HTTPException(status_code=409, detail="Widerrufene API-Schlüssel können nicht bearbeitet werden.")
        contract_ids = [row["contract_id"] for row in connection.execute(
            "SELECT contract_id FROM api_key_contracts WHERE api_key_id = ?", (key_id,),
        ).fetchall()]
    context.update({
        "key": dict(key), "form_action": f"/api-keys/{key_id}/update",
        "values": {"name": key["name"], "expires_on": api_key_expiry_date(key["expires_at"]),
                   "contract_ids": contract_ids},
    })
    return context


def api_key_list_context(user: dict[str, Any]) -> dict[str, Any]:
    with database.connect() as connection:
        keys = connection.execute(
            """SELECT api_keys.id, api_keys.name, api_keys.key_prefix, api_keys.created_at,
                      api_keys.expires_at, api_keys.last_used_at, api_keys.revoked_at,
                      api_keys.user_id, COALESCE(users.full_name, api_keys.booking_name) AS full_name,
                      users.active AS user_active
               FROM api_keys LEFT JOIN users ON users.id = api_keys.user_id
               ORDER BY api_keys.created_at DESC, api_keys.id DESC"""
        ).fetchall()
        contracts = connection.execute(
            """SELECT api_key_contracts.api_key_id, contracts.contract_number
               FROM api_key_contracts JOIN contracts ON contracts.id = api_key_contracts.contract_id
               ORDER BY contracts.contract_number"""
        ).fetchall()
    scopes = defaultdict(list)
    for contract in contracts:
        scopes[contract["api_key_id"]].append(contract["contract_number"])
    items = []
    for key in keys:
        item = dict(key)
        item["contracts"] = scopes[key["id"]]
        item["status"] = "active"
        item["status_label"] = "Aktiv"
        if key["revoked_at"]:
            item.update(status="inactive", status_label="Widerrufen")
        elif key["expires_at"] and datetime.fromisoformat(key["expires_at"]) <= datetime.now(timezone.utc):
            item.update(status="inactive", status_label="Abgelaufen")
        elif key["user_id"] is not None and not key["user_active"]:
            item.update(status="inactive", status_label="Benutzer inaktiv")
        elif not item["contracts"]:
            item.update(status="inactive", status_label="Keine Verträge")
        items.append(item)
    return {"keys": items, "csrf_token": api_key_csrf_token(user)}


@app.get("/api-keys")
def api_keys_index(request: Request, saved: bool = Query(False), user: dict[str, Any] = Depends(require_superadmin)):
    return render(request, "api_keys.html", {**api_key_list_context(user), "saved": saved})


@app.get("/api-keys/new")
def api_key_new(request: Request, user: dict[str, Any] = Depends(require_superadmin)):
    return render(request, "api_key_form.html", api_key_form_context(user))


@app.get("/api-keys/{key_id}/edit")
def edit_api_key(request: Request, key_id: int, user: dict[str, Any] = Depends(require_superadmin)):
    return render(request, "api_key_form.html", api_key_edit_context(user, key_id))


@app.post("/api-keys/{key_id}/update")
def update_api_key(
    request: Request,
    key_id: int,
    name: str = Form(...),
    contract_ids: list[int] = Form([]),
    expires_on: str = Form(""),
    csrf_token: str = Form(...),
    user: dict[str, Any] = Depends(require_superadmin),
):
    validate_api_key_csrf(csrf_token, user)
    context = api_key_edit_context(user, key_id)
    context["values"] = {"name": name, "expires_on": expires_on, "contract_ids": contract_ids}
    try:
        name = required_text(name, "Bezeichnung")
        if len(name) > 120:
            raise ValueError("Bezeichnung darf maximal 120 Zeichen enthalten.")
        contract_ids = sorted(set(contract_ids))
        with database.connect() as connection:
            # Use the same lock as API requests: a request sees either the old or the new grants.
            lock = " FOR UPDATE" if database.IS_POSTGRES else ""
            key = connection.execute(
                "SELECT expires_at, revoked_at FROM api_keys WHERE id = ?" + lock, (key_id,),
            ).fetchone()
            if key is None:
                raise HTTPException(status_code=404, detail="API-Schlüssel nicht gefunden.")
            if key["revoked_at"]:
                raise HTTPException(status_code=409, detail="Widerrufene API-Schlüssel können nicht bearbeitet werden.")
            valid_ids = {row["id"] for row in connection.execute("SELECT id FROM contracts").fetchall()}
            if not set(contract_ids).issubset(valid_ids):
                raise ValueError("Bitte nur gültige Verträge freigeben.")
            expires_at = (key["expires_at"] if expires_on == api_key_expiry_date(key["expires_at"])
                          else parse_api_key_expiry(expires_on))
            connection.execute("UPDATE api_keys SET name = ?, expires_at = ? WHERE id = ?", (name, expires_at, key_id))
            connection.execute("DELETE FROM api_key_contracts WHERE api_key_id = ?", (key_id,))
            if contract_ids:
                connection.executemany(
                    "INSERT INTO api_key_contracts (api_key_id, contract_id) VALUES (?, ?)",
                    [(key_id, contract_id) for contract_id in contract_ids],
                )
    except (ValueError, OverflowError) as exc:
        return render(request, "api_key_form.html", {**context, "error": str(exc)}, status_code=400)
    return redirect_to("/api-keys?saved=true")


@app.post("/api-keys")
def create_api_key(
    request: Request,
    name: str = Form(...),
    user_id: int | None = Form(None),
    owner_type: str = Form("account"),
    booking_name: str = Form(""),
    contract_ids: list[int] = Form([]),
    expires_on: str = Form(""),
    csrf_token: str = Form(...),
    user: dict[str, Any] = Depends(require_superadmin),
):
    validate_api_key_csrf(csrf_token, user)
    context = api_key_form_context(user)
    context["values"] = {"name": name, "user_id": user_id, "owner_type": owner_type,
                         "booking_name": booking_name, "expires_on": expires_on, "contract_ids": contract_ids}
    try:
        name = required_text(name, "Bezeichnung")
        if len(name) > 120:
            raise ValueError("Bezeichnung darf maximal 120 Zeichen enthalten.")
        if owner_type == "account":
            if user_id not in {item["id"] for item in context["booking_users"]}:
                raise ValueError("Bitte einen aktiven Benutzer mit Buchungsberechtigung auswählen.")
            booking_name = None
        elif owner_type == "external":
            booking_name = required_text(booking_name, "Name des buchenden Benutzers")
            if len(booking_name) > 250:
                raise ValueError("Der Name darf maximal 250 Zeichen enthalten.")
            user_id = None
        else:
            raise ValueError("Bitte eine gültige Benutzerzuordnung auswählen.")
        contract_ids = sorted(set(contract_ids))
        if not contract_ids or not set(contract_ids).issubset({item["id"] for item in context["contracts"]}):
            raise ValueError("Bitte mindestens einen gültigen Vertrag freigeben.")
        expires_at = parse_api_key_expiry(expires_on)
    except (ValueError, OverflowError) as exc:
        return render(request, "api_key_form.html", {**context, "error": str(exc)}, status_code=400)
    raw_key = booking_api.generate_api_key()
    with database.connect() as connection:
        result = connection.execute(
            """INSERT INTO api_keys (name, key_hash, key_prefix, user_id, booking_name, created_by, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (name, booking_api.hash_api_key(raw_key), raw_key[:12], user_id, booking_name, user["id"], now_iso(), expires_at),
        )
        connection.executemany(
            "INSERT INTO api_key_contracts (api_key_id, contract_id) VALUES (?, ?)",
            [(result.lastrowid, contract_id) for contract_id in contract_ids],
        )
    return render(request, "api_keys.html", {**api_key_list_context(user), "new_key": raw_key})


@app.post("/api-keys/{key_id}/revoke")
def revoke_api_key(
    key_id: int,
    csrf_token: str = Form(...),
    user: dict[str, Any] = Depends(require_superadmin),
):
    validate_api_key_csrf(csrf_token, user)
    with database.connect() as connection:
        if not connection.execute("SELECT id FROM api_keys WHERE id = ?", (key_id,)).fetchone():
            raise HTTPException(status_code=404, detail="API-Schlüssel nicht gefunden.")
        connection.execute(
            "UPDATE api_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now_iso(), key_id),
        )
    return redirect_to("/api-keys")


app.include_router(booking_api.create_router(app_settings))
app.include_router(backups.create_router(render, require_superadmin))


@app.get("/users")
def users_index(request: Request, _: dict[str, Any] = Depends(require_permission("users.manage"))):
    return render(request, "users.html", user_management_context())


def user_management_context(generated_password: dict[str, str] | None = None) -> dict[str, Any]:
    with database.connect() as connection:
        users = connection.execute(
            """
            SELECT users.id, users.username, users.full_name, users.email, users.active,
                   roles.label AS role_label, roles.name AS role_name
            FROM users
            JOIN roles ON roles.id = users.role_id
            ORDER BY users.username
            """
        ).fetchall()
        roles = connection.execute(
            """
            SELECT *
            FROM roles
            WHERE name IN ('admin', 'manager', 'consultant')
            ORDER BY CASE name
                WHEN 'admin' THEN 1
                WHEN 'manager' THEN 2
                WHEN 'consultant' THEN 3
                ELSE 4
            END
            """
        ).fetchall()
        all_permissions = connection.execute("SELECT * FROM permissions ORDER BY key").fetchall()
        permissions = connection.execute(
            """
            SELECT role_permissions.role_id, role_permissions.permission_id
            FROM role_permissions
            ORDER BY role_permissions.role_id, role_permissions.permission_id
            """
        ).fetchall()

    permission_matrix: dict[int, set[int]] = defaultdict(set)
    for row in permissions:
        permission_matrix[row["role_id"]].add(row["permission_id"])

    return {
        "users": [dict(row) for row in users],
        "roles": [dict(row) for row in roles],
        "permissions": [dict(row) for row in all_permissions],
        "permission_matrix": dict(permission_matrix),
        "generated_password": generated_password,
    }


@app.post("/users")
def create_user(
    request: Request,
    username: str = Form(...),
    full_name: str = Form(...),
    email: str = Form(""),
    role_id: int = Form(...),
    _: dict[str, Any] = Depends(require_permission("users.manage")),
):
    try:
        cleaned_username = required_text(username, "Benutzername")
        cleaned_full_name = required_text(full_name, "Name")
    except ValueError as exc:
        return render(
            request,
            "users.html",
            {**user_management_context(), "error": str(exc)},
            status_code=400,
        )

    timestamp = now_iso()
    generated = generate_password()
    with database.connect() as connection:
        role = connection.execute(
            "SELECT id FROM roles WHERE id = ? AND name IN ('admin', 'manager', 'consultant')",
            (role_id,),
        ).fetchone()
        if role is None:
            return render(
                request,
                "users.html",
                {**user_management_context(), "error": "Ungültige Rolle."},
                status_code=400,
            )
        duplicate = connection.execute(
            "SELECT id FROM users WHERE username = ?",
            (cleaned_username,),
        ).fetchone()
        if duplicate is not None:
            return render(
                request,
                "users.html",
                {**user_management_context(), "error": "Dieser Benutzername ist bereits vergeben."},
                status_code=400,
            )
        connection.execute(
            """
            INSERT INTO users (username, password_hash, full_name, email, role_id, active, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (
                cleaned_username,
                hash_password(generated),
                cleaned_full_name,
                email.strip(),
                role_id,
                timestamp,
            ),
        )
    return render(
        request,
        "users.html",
        user_management_context(
            {
                "username": cleaned_username,
                "password": generated,
                "message": "Initiales Passwort wurde generiert. Es ist nur jetzt sichtbar.",
            }
        ),
    )


@app.get("/users/{user_id}/edit")
def edit_user_form(
    request: Request,
    user_id: int,
    _: dict[str, Any] = Depends(require_permission("users.manage")),
):
    with database.connect() as connection:
        user_row = connection.execute(
            """
            SELECT users.id, users.username, users.full_name, users.email,
                   users.role_id, users.active
            FROM users
            WHERE users.id = ?
            """,
            (user_id,),
        ).fetchone()
        roles = connection.execute(
            """
            SELECT *
            FROM roles
            WHERE name IN ('admin', 'manager', 'consultant')
            ORDER BY CASE name
                WHEN 'admin' THEN 1
                WHEN 'manager' THEN 2
                WHEN 'consultant' THEN 3
                ELSE 4
            END
            """
        ).fetchall()
    if user_row is None:
        raise HTTPException(status_code=404, detail="Benutzer nicht gefunden.")
    return render(
        request,
        "user_form.html",
        {
            "form_title": "Benutzer bearbeiten",
            "form_action": f"/users/{user_id}/update",
            "cancel_url": "/users",
            "form": dict(user_row),
            "roles": [dict(row) for row in roles],
        },
    )


@app.post("/users/{user_id}/update")
def update_user(
    request: Request,
    user_id: int,
    username: str = Form(...),
    full_name: str = Form(...),
    email: str = Form(""),
    role_id: int = Form(...),
    active: str = Form("1"),
    generate_new_password: str = Form("0"),
    current_user: dict[str, Any] = Depends(require_permission("users.manage")),
):
    form_values = {
        "id": user_id,
        "username": username,
        "full_name": full_name,
        "email": email,
        "role_id": role_id,
        "active": 1 if active == "1" else 0,
    }
    try:
        cleaned_username = required_text(username, "Benutzername")
        cleaned_full_name = required_text(full_name, "Name")
        if active not in {"0", "1"}:
            raise ValueError("Bitte einen gültigen Status auswählen.")
    except ValueError as exc:
        with database.connect() as connection:
            roles = connection.execute(
                """
                SELECT *
                FROM roles
                WHERE name IN ('admin', 'manager', 'consultant')
                ORDER BY CASE name
                    WHEN 'admin' THEN 1
                    WHEN 'manager' THEN 2
                    WHEN 'consultant' THEN 3
                    ELSE 4
                END
                """
            ).fetchall()
        return render(
            request,
            "user_form.html",
            {
                "form_title": "Benutzer bearbeiten",
                "form_action": f"/users/{user_id}/update",
                "cancel_url": "/users",
                "form": form_values,
                "roles": [dict(row) for row in roles],
                "error": str(exc),
            },
            status_code=400,
        )

    with database.connect() as connection:
        roles = connection.execute(
            """
            SELECT *
            FROM roles
            WHERE name IN ('admin', 'manager', 'consultant')
            ORDER BY CASE name
                WHEN 'admin' THEN 1
                WHEN 'manager' THEN 2
                WHEN 'consultant' THEN 3
                ELSE 4
            END
            """
        ).fetchall()
        existing = connection.execute(
            "SELECT id FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Benutzer nicht gefunden.")
        role = connection.execute(
            "SELECT id FROM roles WHERE id = ? AND name IN ('admin', 'manager', 'consultant')",
            (role_id,),
        ).fetchone()
        if role is None:
            return render(
                request,
                "user_form.html",
                {
                    "form_title": "Benutzer bearbeiten",
                    "form_action": f"/users/{user_id}/update",
                    "cancel_url": "/users",
                    "form": form_values,
                    "roles": [dict(row) for row in roles],
                    "error": "Bitte eine gültige Rolle auswählen.",
                },
                status_code=400,
            )
        duplicate = connection.execute(
            "SELECT id FROM users WHERE username = ? AND id != ?",
            (cleaned_username, user_id),
        ).fetchone()
        if duplicate is not None:
            return render(
                request,
                "user_form.html",
                {
                    "form_title": "Benutzer bearbeiten",
                    "form_action": f"/users/{user_id}/update",
                    "cancel_url": "/users",
                    "form": form_values,
                    "roles": [dict(row) for row in roles],
                    "error": "Dieser Benutzername ist bereits vergeben.",
                },
                status_code=400,
            )
        if user_id == current_user["id"] and active != "1":
            return render(
                request,
                "user_form.html",
                {
                    "form_title": "Benutzer bearbeiten",
                    "form_action": f"/users/{user_id}/update",
                    "cancel_url": "/users",
                    "form": form_values,
                    "roles": [dict(row) for row in roles],
                    "error": "Der eigene Benutzer kann nicht deaktiviert werden.",
                },
                status_code=400,
            )

        generated = generate_password() if generate_new_password == "1" else None
        if generated:
            connection.execute(
                """
                UPDATE users
                SET username = ?,
                    password_hash = ?,
                    full_name = ?,
                    email = ?,
                    role_id = ?,
                    active = ?
                WHERE id = ?
                """,
                (
                    cleaned_username,
                    hash_password(generated),
                    cleaned_full_name,
                    email.strip(),
                    role_id,
                    1 if active == "1" else 0,
                    user_id,
                ),
            )
        else:
            connection.execute(
                """
                UPDATE users
                SET username = ?,
                    full_name = ?,
                    email = ?,
                    role_id = ?,
                    active = ?
                WHERE id = ?
                """,
                (
                    cleaned_username,
                    cleaned_full_name,
                    email.strip(),
                    role_id,
                    1 if active == "1" else 0,
                    user_id,
                ),
            )
    if generated:
        return render(
            request,
            "users.html",
            user_management_context(
                {
                    "username": cleaned_username,
                    "password": generated,
                    "message": "Neues Passwort wurde generiert. Es ist nur jetzt sichtbar.",
                }
            ),
        )
    return redirect_to("/users")


@app.post("/users/{user_id}/delete")
def delete_user(
    user_id: int,
    current_user: dict[str, Any] = Depends(require_permission("users.manage")),
):
    if user_id == current_user["id"]:
        raise HTTPException(status_code=400, detail="Der eigene Benutzer kann nicht entfernt werden.")
    with database.connect() as connection:
        existing = connection.execute(
            "SELECT id FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="Benutzer nicht gefunden.")
        reference_count = connection.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM service_time_entries WHERE user_id = ?)
                + (SELECT COUNT(*) FROM invoices WHERE created_by = ?)
                + (SELECT COUNT(*) FROM flat_fees WHERE approved_by = ?)
                + (SELECT COUNT(*) FROM api_keys WHERE user_id = ? OR created_by = ?)
            """,
            (user_id, user_id, user_id, user_id, user_id),
        ).fetchone()[0]
        if reference_count:
            connection.execute(
                "UPDATE users SET active = 0 WHERE id = ?",
                (user_id,),
            )
        else:
            connection.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return redirect_to("/users")


@app.post("/users/permissions")
def update_role_permissions(
    _: dict[str, Any] = Depends(require_superadmin),
):
    ensure_roles_permissions()
    return redirect_to("/users")
