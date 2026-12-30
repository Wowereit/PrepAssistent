"""Gemeinsame Validierungsschemas für WebSocket-API und Services."""

from __future__ import annotations

from datetime import date, datetime
import math
from typing import Any

import voluptuous as vol

from .products import normalize_barcode

MAX_BARCODES_PER_ITEM = 50
MAX_SHELF_LIFE_DAYS = 36500


def finite_float(value: Any) -> float:
    """Akzeptiert endliche Zahlen und weist NaN sowie Infinity ab."""
    try:
        num = float(value)
    except (TypeError, ValueError) as err:
        raise vol.Invalid("expected a number") from err
    if not math.isfinite(num):
        raise vol.Invalid("value must be finite")
    return num


def iso_date(value: Any) -> str | None:
    """Akzeptiert date/datetime/ISO-String, leere Werte werden zu None."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError as err:
        raise vol.Invalid("invalid date, expected YYYY-MM-DD") from err


def barcode(value: Any) -> str:
    try:
        return normalize_barcode(value)
    except ValueError as err:
        raise vol.Invalid("invalid barcode") from err


def barcode_list(value: Any) -> list[str]:
    """Validiert eine Liste von Barcodes und entfernt Duplikate unter Beibehaltung der Reihenfolge."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise vol.Invalid("expected a list of barcodes")
    result: list[str] = []
    seen: set[str] = set()
    for entry in value:
        if entry in (None, ""):
            continue
        code = barcode(entry)
        if code not in seen:
            seen.add(code)
            result.append(code)
            if len(result) > MAX_BARCODES_PER_ITEM:
                raise vol.Invalid(f"too many barcodes (max {MAX_BARCODES_PER_ITEM})")
    return result


QUANTITY = vol.All(finite_float, vol.Range(min=0))
DELTA = finite_float
OPTIONAL_QUANTITY = vol.Any(None, "", QUANTITY)
OPTIONAL_DAYS = vol.Any(None, "", vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_SHELF_LIFE_DAYS)))
NAME = vol.All(str, vol.Strip, vol.Length(min=1, max=200))
DESCRIPTION = vol.All(str, vol.Length(max=500))
LOCATION = vol.All(str, vol.Strip, vol.Length(min=1, max=100))
ICON = vol.All(str, vol.Strip, vol.Length(max=100))
ITEM_IDS = vol.All([str], vol.Length(min=1))
OPTIONAL_BARCODE = vol.Any(None, "", barcode)
PACKS = vol.All(finite_float, vol.Range(min=0.001, max=10000))

# Gemeinsam änderbare Felder bei Mehrfachauswahl
BULK_FIELDS: dict[vol.Marker, Any] = {
    vol.Optional("list_id"): str,
    vol.Optional("category"): str,
    vol.Optional("location"): vol.All(str, vol.Strip, vol.Length(max=100)),
}

ITEM_FIELDS: dict[vol.Marker, Any] = {
    vol.Optional("name"): NAME,
    vol.Optional("category"): str,
    vol.Optional("quantity"): QUANTITY,
    vol.Optional("target_quantity"): OPTIONAL_QUANTITY,
    vol.Optional("unit"): vol.All(str, vol.Length(max=30)),
    vol.Optional("purchase_date"): iso_date,
    vol.Optional("expiry_date"): iso_date,
    vol.Optional("location"): vol.All(str, vol.Length(max=100)),
    vol.Optional("notes"): vol.All(str, vol.Length(max=1000)),
    vol.Optional("shelf_life_days"): OPTIONAL_DAYS,
    vol.Optional("opened_date"): iso_date,
    vol.Optional("opened_shelf_life_days"): OPTIONAL_DAYS,
    vol.Optional("kcal_per_unit"): OPTIONAL_QUANTITY,
    vol.Optional("water_per_unit"): OPTIONAL_QUANTITY,
    vol.Optional("barcode"): OPTIONAL_BARCODE,
    vol.Optional("barcodes"): barcode_list,
}

LIST_FIELDS: dict[vol.Marker, Any] = {
    vol.Optional("name"): NAME,
    vol.Optional("description"): DESCRIPTION,
}

PERSONS = vol.All(vol.Coerce(int), vol.Range(min=1, max=100))
DAYS = vol.All(vol.Coerce(int), vol.Range(min=1, max=3650))
