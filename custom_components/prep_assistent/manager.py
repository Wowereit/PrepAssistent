"""Datenhaltung, Ablaufprüfung und Vorlagen für PrepAssistent."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
import logging
from pathlib import Path
from typing import Any
import uuid

from homeassistant.components import persistent_notification
from homeassistant.components.todo import TodoListEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .calc import (
    INT_FIELDS,
    NUTRITION_FIELDS,
    batch_group_key,
    build_item_list,
    calculate_quantity,
    load_templates,
    localize_item,
    normalize_text,
    shopping_description,
    shopping_summary,
    slug,
    supply_range,
    todo_match_keys,
)
from .const import (
    CONF_EXTERNAL_TODO_AUTO_SYNC,
    CONF_EXTERNAL_TODO_ENTITY,
    CONF_HOUSEHOLD_PERSONS,
    CONF_KCAL_PER_DAY,
    CONF_NOTIFY_SERVICE,
    CONF_NOTIFY_TIME,
    CONF_PERSISTENT_NOTIFICATION,
    CONF_WARNING_DAYS,
    CONF_WATER_PER_DAY,
    DEFAULT_CATEGORIES,
    DEFAULT_CATEGORY,
    DEFAULT_EXTERNAL_TODO_AUTO_SYNC,
    DEFAULT_HOUSEHOLD_PERSONS,
    DEFAULT_KCAL_PER_DAY,
    DEFAULT_NOTIFY_TIME,
    DEFAULT_PERSISTENT_NOTIFICATION,
    DEFAULT_WARNING_DAYS,
    DEFAULT_WATER_PER_DAY,
    EVENT_EXPIRY,
    NOTIFICATION_ID,
    PRODUCTS_STORAGE_KEY,
    SAVE_DELAY,
    SIGNAL_UPDATED,
    STATUS_EXPIRED,
    STATUS_EXPIRING,
    STATUS_NONE,
    STATUS_OK,
    STORAGE_KEY,
    STORAGE_VERSION,
    USER_AGENT,
    USER_TEMPLATE_DIR,
)
from .i18n import Translator, localize, variants
from .products import (
    ProductCatalog,
    display_name,
    kcal_for_unit,
    matches,
    normalize_barcode,
    pack_amount,
    water_for_unit,
)

_LOGGER = logging.getLogger(__name__)

ITEM_DEFAULTS: dict[str, Any] = {
    "category": DEFAULT_CATEGORY,
    "quantity": 0.0,
    "target_quantity": None,
    "unit": "Stk",
    "purchase_date": None,
    "expiry_date": None,
    "location": "",
    "notes": "",
    "shelf_life_days": None,
    "opened_date": None,
    "opened_shelf_life_days": None,
    "kcal_per_unit": None,
    "water_per_unit": None,
    "barcode": None,
    "barcodes": (),
}
# Einheiten, in die Packungsgrößen umgerechnet werden (sonst zählt eine Packung als 1)
SIZE_UNITS = ("kg", "g", "l", "ml")
MAX_SUGGESTIONS = 5
# Felder, die beim Öffnen auf die abgetrennte Charge übergehen
SPLIT_SKIP = ("id", "quantity", "target_quantity", "created_at", "updated_at")


class PrepError(ValueError):
    """Fachlicher Fehler, der dem Benutzer angezeigt wird.

    ``key`` verweist auf ``error.<key>`` in den Sprachdateien, ``params`` sind die Platzhalter.
    """

    def __init__(self, key: str, **params: Any) -> None:
        super().__init__(key)
        self.key = key
        self.params = params


def _now_iso() -> str:
    return dt_util.utcnow().isoformat()


def _clean_optional_number(value: Any) -> Any:
    return None if value == "" else value


def _normalize_barcodes(
    raw_barcodes: Any, legacy_barcode: Any = None, *, strict: bool = False
) -> list[str]:
    """Normalisiert Barcodes aus Liste und Legacy-Feld, ohne Duplikate und mit stabiler Reihenfolge."""
    candidates: list[Any] = []
    if isinstance(raw_barcodes, (list, tuple, set)):
        candidates.extend(raw_barcodes)
    if isinstance(legacy_barcode, str):
        candidates.append(legacy_barcode)
    result: list[str] = []
    seen: set[str] = set()
    for entry in candidates:
        if entry is None:
            continue
        raw = entry if isinstance(entry, str) else str(entry)
        if not raw.strip():
            continue
        try:
            code = normalize_barcode(raw)
        except ValueError:
            if strict:
                raise
            code = raw.strip()
        if code and code not in seen:
            seen.add(code)
            result.append(code)
    return result


def _migrate_item(raw_item: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Ergänzt Standardfelder und migriert Legacy-Barcodes verlustfrei."""
    item = {**ITEM_DEFAULTS, **raw_item}
    raw_barcodes = raw_item.get("barcodes")
    raw_barcode = raw_item.get("barcode")
    barcodes = _normalize_barcodes(raw_barcodes, raw_barcode, strict=False)
    primary = barcodes[0] if barcodes else None
    changed = (
        "barcodes" not in raw_item
        or not isinstance(raw_barcodes, list)
        or raw_barcodes != barcodes
        or raw_barcode != primary
    )
    item["barcodes"] = barcodes
    item["barcode"] = primary
    return item, changed


class PrepManager:
    """Verwaltet Listen, Artikel, Kategorien und Vorlagen."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.lists: dict[str, dict[str, Any]] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.categories: list[dict[str, Any]] = []
        self.locations: list[str] = []
        self.templates: dict[str, dict[str, Any]] = {}
        self.template_errors: list[str] = []
        self.translator = Translator()
        self.products = ProductCatalog(
            hass, Store(hass, STORAGE_VERSION, PRODUCTS_STORAGE_KEY), USER_AGENT
        )
        self._unsubs: list[CALLBACK_TYPE] = []
        self._sync_lock = asyncio.Lock()
        self._auto_sync_pending = False
        self._auto_sync_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ setup

    @property
    def warning_days(self) -> int:
        return int(self.entry.options.get(CONF_WARNING_DAYS, DEFAULT_WARNING_DAYS))

    @property
    def household_persons(self) -> int:
        return int(self.entry.options.get(CONF_HOUSEHOLD_PERSONS, DEFAULT_HOUSEHOLD_PERSONS))

    @property
    def kcal_per_day(self) -> float:
        return float(self.entry.options.get(CONF_KCAL_PER_DAY, DEFAULT_KCAL_PER_DAY))

    @property
    def water_per_day(self) -> float:
        return float(self.entry.options.get(CONF_WATER_PER_DAY, DEFAULT_WATER_PER_DAY))

    @property
    def external_todo_entity(self) -> str | None:
        return (self.entry.options.get(CONF_EXTERNAL_TODO_ENTITY) or "").strip() or None

    @property
    def external_todo_auto_sync(self) -> bool:
        return bool(
            self.entry.options.get(CONF_EXTERNAL_TODO_AUTO_SYNC, DEFAULT_EXTERNAL_TODO_AUTO_SYNC)
        )

    @property
    def user_template_dir(self) -> Path:
        return Path(self.hass.config.path(USER_TEMPLATE_DIR))

    def tr(self, key: str, language: str | None = None, **params: Any) -> str:
        """Übersetzt in die angegebene Sprache, sonst in die Systemsprache von HA."""
        return self.translator.translate(language or self.hass.config.language, key, **params)

    def error_text(self, err: PrepError, language: str | None = None) -> str:
        return self.tr(f"error.{err.key}", language, **err.params)

    async def async_setup(self) -> None:
        self.translator = await self.hass.async_add_executor_job(Translator.load)
        data = await self._store.async_load()
        if data:
            self.lists = {lst["id"]: lst for lst in data.get("lists", [])}
            # Neue Felder älterer Datenstände ergänzen und Legacy-Barcodes verlustfrei migrieren
            migrated_any = False
            self.items = {}
            for raw_item in data.get("items", []):
                item, migrated = _migrate_item(raw_item)
                self.items[item["id"]] = item
                migrated_any = migrated_any or migrated
            self.categories = data.get("categories") or [dict(c) for c in DEFAULT_CATEGORIES]
            self.locations = data.get("locations", [])
            if migrated_any:
                self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        else:
            self.categories = [dict(c) for c in DEFAULT_CATEGORIES]
            self._add_list(self.tr("default_list"), "")
            self._store.async_delay_save(self._data_to_save, SAVE_DELAY)

        await self.products.async_load()
        await self.async_reload_templates()

        notify_time = time.fromisoformat(
            self.entry.options.get(CONF_NOTIFY_TIME, DEFAULT_NOTIFY_TIME)
        )
        self._unsubs.append(
            async_track_time_change(
                self.hass,
                self._async_daily_check,
                hour=notify_time.hour,
                minute=notify_time.minute,
                second=0,
            )
        )
        # Nach Mitternacht ändern sich Resttage -> Sensoren & Panel aktualisieren
        self._unsubs.append(
            async_track_time_change(self.hass, self._midnight, hour=0, minute=0, second=5)
        )

    async def async_shutdown(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._auto_sync_pending = False
        if self._auto_sync_task is not None and not self._auto_sync_task.done():
            self._auto_sync_task.cancel()
            try:
                await self._auto_sync_task
            except asyncio.CancelledError:
                pass
        self._auto_sync_task = None
        await self._store.async_save(self._data_to_save())
        await self.products.async_save()

    @callback
    def _data_to_save(self) -> dict[str, Any]:
        return {
            "lists": list(self.lists.values()),
            "items": list(self.items.values()),
            "categories": self.categories,
            "locations": self.locations,
        }

    @callback
    def _changed(self) -> None:
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)
        async_dispatcher_send(self.hass, SIGNAL_UPDATED)
        if self.external_todo_auto_sync and self.external_todo_entity:
            self._schedule_auto_sync()

    @callback
    def _midnight(self, _now: datetime) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATED)

    # -------------------------------------------------------------- abfragen

    @staticmethod
    def today() -> date:
        return dt_util.now().date()

    @staticmethod
    def effective_expiry(item: dict[str, Any]) -> tuple[str | None, str | None]:
        """Maßgebliches Ablaufdatum und seine Quelle (``expiry`` oder ``opened``).

        Nach dem Öffnen gilt das frühere Datum aus Ablaufdatum und
        Öffnungsdatum + Haltbarkeit nach dem Öffnen.
        """
        expiry = item.get("expiry_date")
        opened, days = item.get("opened_date"), item.get("opened_shelf_life_days")
        if opened and days is not None:
            opened_expiry = (date.fromisoformat(opened) + timedelta(days=days)).isoformat()
            if not expiry or opened_expiry < expiry:
                return opened_expiry, "opened"
        return (expiry, "expiry") if expiry else (None, None)

    def _batch_status(
        self, item: dict[str, Any], today: date
    ) -> tuple[str | None, str | None, int | None, str]:
        """Berechnet maßgebliches Ablaufdatum, Quelle, Resttage und Status einer Charge."""
        days_left: int | None = None
        status = STATUS_NONE
        expiry, source = self.effective_expiry(item)
        if expiry and item.get("quantity", 0) > 0:
            days_left = (date.fromisoformat(expiry) - today).days
            if days_left < 0:
                status = STATUS_EXPIRED
            elif days_left <= self.warning_days:
                status = STATUS_EXPIRING
            else:
                status = STATUS_OK
        return expiry, source, days_left, status

    def _group_aggregates(self, today: date) -> dict[tuple[str, str, str], dict[str, Any]]:
        """Aggregiert nicht-abgelaufenen Bestand, Soll-Menge und Fehlmenge je Artikelgruppe."""
        grouped: dict[tuple[str, str, str], list[tuple[dict[str, Any], str]]] = {}
        for item in self.items.values():
            key = batch_group_key(item)
            _, _, _, status = self._batch_status(item, today)
            grouped.setdefault(key, []).append((item, status))

        aggregates: dict[tuple[str, str, str], dict[str, Any]] = {}
        for key, members in grouped.items():
            group_quantity = round(
                sum(
                    i["quantity"]
                    for i, st in members
                    if i.get("quantity", 0) > 0 and st != STATUS_EXPIRED
                ),
                3,
            )
            targets = [i["target_quantity"] for i, _ in members if i.get("target_quantity")]
            group_target = max(targets) if targets else None
            group_missing = round(max(group_target - group_quantity, 0), 3) if group_target else 0
            primary_item, _ = min(
                members,
                key=lambda pair: (
                    0 if (pair[0].get("target_quantity") or 0) > 0 else 1,
                    -float(pair[0].get("target_quantity") or 0),
                    pair[0].get("created_at") or "",
                    pair[0]["id"],
                ),
            )
            aggregates[key] = {
                "group_quantity": group_quantity,
                "group_target_quantity": group_target,
                "group_missing": group_missing,
                "batch_count": len(members),
                "primary_id": primary_item["id"],
            }
        return aggregates

    def decorate_item(
        self,
        item: dict[str, Any],
        today: date,
        groups: dict[tuple[str, str, str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Ergänzt Status, Resttage, maßgebliches Ablaufdatum, Gruppenwerte und Fehlmenge."""
        out = dict(item)
        barcodes = self.item_barcodes(item)
        out["barcodes"] = barcodes
        out["barcode"] = barcodes[0] if barcodes else None
        expiry, source, days_left, status = self._batch_status(item, today)
        if groups is None:
            groups = self._group_aggregates(today)
        group = groups.get(batch_group_key(item))
        if group is None:
            qty = item["quantity"] if item.get("quantity", 0) > 0 and status != STATUS_EXPIRED else 0
            target = item.get("target_quantity") or None
            group = {
                "group_quantity": round(qty, 3),
                "group_target_quantity": target,
                "group_missing": round(max(target - qty, 0), 3) if target else 0,
                "batch_count": 1,
                "primary_id": item["id"],
            }
        is_primary = item["id"] == group["primary_id"]
        out["effective_expiry"] = expiry
        out["expiry_source"] = source
        out["days_left"] = days_left
        out["status"] = status
        out["group_quantity"] = group["group_quantity"]
        out["group_target_quantity"] = group["group_target_quantity"]
        out["group_missing"] = group["group_missing"]
        out["batch_count"] = group["batch_count"]
        out["is_primary_batch"] = is_primary
        out["missing"] = group["group_missing"] if is_primary else 0
        out["list_name"] = self.lists.get(item["list_id"], {}).get("name", "")
        return out

    def decorated_items(self) -> list[dict[str, Any]]:
        today = self.today()
        groups = self._group_aggregates(today)
        return [self.decorate_item(item, today, groups) for item in self.items.values()]

    def supply_range(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        return supply_range(items, self.household_persons, self.kcal_per_day, self.water_per_day)

    def all_locations(self) -> list[str]:
        """Verwaltete Lagerorte plus alle, die bei Artikeln eingetragen sind."""
        names = {loc.lower(): loc for loc in self.locations}
        for item in self.items.values():
            if loc := (item.get("location") or "").strip():
                names.setdefault(loc.lower(), loc)
        return sorted(names.values(), key=str.lower)

    def as_dict(self) -> dict[str, Any]:
        items = self.decorated_items()
        return {
            "lists": sorted(self.lists.values(), key=lambda lst: lst["created_at"]),
            "items": items,
            "categories": self.categories,
            "locations": self.all_locations(),
            "range": self.supply_range(items),
            "list_ranges": {
                list_id: self.supply_range([i for i in items if i["list_id"] == list_id])
                for list_id in self.lists
            },
            "settings": {
                "warning_days": self.warning_days,
                "household_persons": self.household_persons,
                "kcal_per_day": self.kcal_per_day,
                "water_per_day": self.water_per_day,
                "user_template_dir": str(self.user_template_dir),
                CONF_EXTERNAL_TODO_ENTITY: self.external_todo_entity,
                CONF_EXTERNAL_TODO_AUTO_SYNC: self.external_todo_auto_sync,
            },
            "today": self.today().isoformat(),
        }

    def summary(self) -> dict[str, Any]:
        items = self.decorated_items()

        def by_expiry(i: dict[str, Any]) -> Any:
            return i["days_left"]

        return {
            "stock": [i for i in items if i["quantity"] > 0],
            "expired": sorted((i for i in items if i["status"] == STATUS_EXPIRED), key=by_expiry),
            "expiring": sorted((i for i in items if i["status"] == STATUS_EXPIRING), key=by_expiry),
            "missing": [i for i in items if i["missing"] > 0],
            "dated": sorted((i for i in items if i["days_left"] is not None), key=by_expiry),
            "range": self.supply_range(items),
        }

    def default_list(self) -> dict[str, Any] | None:
        """Die zuerst angelegte Liste (Ziel für Artikel ohne Listenangabe)."""
        return min(self.lists.values(), key=lambda lst: lst["created_at"], default=None)

    def find_list(self, ref: str) -> dict[str, Any] | None:
        """Sucht eine Liste per ID oder Name (ohne Groß-/Kleinschreibung)."""
        if ref in self.lists:
            return self.lists[ref]
        ref_lower = ref.strip().lower()
        return next((lst for lst in self.lists.values() if lst["name"].lower() == ref_lower), None)

    # ---------------------------------------------------------------- listen

    def _add_list(self, name: str, description: str) -> dict[str, Any]:
        lst = {
            "id": uuid.uuid4().hex,
            "name": name,
            "description": description,
            "created_at": _now_iso(),
        }
        self.lists[lst["id"]] = lst
        return lst

    @callback
    def create_list(self, name: str, description: str = "") -> dict[str, Any]:
        lst = self._add_list(name, description)
        self._changed()
        return lst

    @callback
    def update_list(self, list_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        lst = self._get_list(list_id)
        lst.update(changes)
        self._changed()
        return lst

    @callback
    def delete_list(self, list_id: str) -> None:
        self._get_list(list_id)
        del self.lists[list_id]
        self.items = {k: v for k, v in self.items.items() if v["list_id"] != list_id}
        self._changed()

    def _get_list(self, list_id: str) -> dict[str, Any]:
        if list_id not in self.lists:
            raise PrepError("list_not_found")
        return self.lists[list_id]

    # --------------------------------------------------------------- artikel

    def _validate_item_fields(self, fields: dict[str, Any]) -> dict[str, Any]:
        fields = {k: _clean_optional_number(v) for k, v in fields.items()}
        if "category" in fields and not any(c["id"] == fields["category"] for c in self.categories):
            raise PrepError("unknown_category", category=fields["category"])
        if "list_id" in fields:
            self._get_list(fields["list_id"])
        return fields

    @staticmethod
    def _check_dates(item: dict[str, Any]) -> None:
        purchase, expiry = item.get("purchase_date"), item.get("expiry_date")
        if purchase and expiry and expiry < purchase:
            raise PrepError("expiry_before_purchase")

    def _add_item(self, list_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        now = _now_iso()
        barcodes = _normalize_barcodes(fields.get("barcodes"), fields.get("barcode"), strict=True)
        item = {
            **ITEM_DEFAULTS,
            **fields,
            "barcodes": barcodes,
            "barcode": barcodes[0] if barcodes else None,
            "id": uuid.uuid4().hex,
            "list_id": list_id,
            "created_at": now,
            "updated_at": now,
        }
        self.items[item["id"]] = item
        return item

    @callback
    def create_item(self, list_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        if "name" not in fields:
            raise PrepError("name_missing")
        fields = self._validate_item_fields({**fields, "list_id": list_id})
        self._check_dates(fields)
        item = self._add_item(fields.pop("list_id"), fields)
        self._learn(item)
        self._changed()
        return item

    @callback
    def update_item(self, item_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        item = self._get_item(item_id)
        changes = dict(self._validate_item_fields(changes))
        if "barcodes" in changes:
            barcodes = _normalize_barcodes(changes["barcodes"], strict=True)
            changes["barcodes"] = barcodes
            changes["barcode"] = barcodes[0] if barcodes else None
        elif "barcode" in changes:
            barcodes = _normalize_barcodes(None, changes["barcode"], strict=True)
            changes["barcodes"] = barcodes
            changes["barcode"] = barcodes[0] if barcodes else None
        self._check_dates({**item, **changes})
        item.update(changes)
        item["updated_at"] = _now_iso()
        self._learn(item)
        self._changed()
        return item

    @callback
    def adjust_item(self, item_id: str, delta: float) -> dict[str, Any]:
        item = self._get_item(item_id)
        return self.update_item(item_id, {"quantity": max(round(item["quantity"] + delta, 3), 0.0)})

    @callback
    def delete_item(self, item_id: str) -> None:
        self._get_item(item_id)
        del self.items[item_id]
        self._changed()

    def _get_item(self, item_id: str) -> dict[str, Any]:
        if item_id not in self.items:
            raise PrepError("item_not_found")
        return self.items[item_id]

    def _buy(self, item: dict[str, Any]) -> None:
        """Erfasst einen Artikel als gekauft: Soll-Menge, Kaufdatum, Ablaufdatum.

        Ohne Haltbarkeit ist das neue Ablaufdatum unbekannt; das alte gehört zum
        vorherigen Bestand und wird daher entfernt.
        """
        today = self.today()
        _, _, _, status = self._batch_status(item, today)
        key = batch_group_key(item)
        members = [i for i in self.items.values() if batch_group_key(i) == key]
        targets = [i["target_quantity"] for i in members if i.get("target_quantity")]
        group_target = max(targets) if targets else None
        other_valid_qty = sum(
            i["quantity"]
            for i in members
            if i["id"] != item["id"]
            and i.get("quantity", 0) > 0
            and self._batch_status(i, today)[3] != STATUS_EXPIRED
        )
        if group_target:
            needed = round(max(group_target - other_valid_qty, 0), 3)
            if status == STATUS_EXPIRED:
                item["quantity"] = needed
            else:
                item["quantity"] = max(item["quantity"], needed)
        item["purchase_date"] = today.isoformat()
        item["opened_date"] = None
        if item.get("shelf_life_days"):
            item["expiry_date"] = (today + timedelta(days=item["shelf_life_days"])).isoformat()
        else:
            item["expiry_date"] = None
        item["updated_at"] = _now_iso()

    @callback
    def mark_bought(self, item_ids: list[str]) -> list[dict[str, Any]]:
        items = [self._get_item(item_id) for item_id in item_ids]
        for item in items:
            self._buy(item)
        self._changed()
        return items

    @callback
    def add_need(self, name: str, amount: float = 1) -> dict[str, Any]:
        """Setzt einen Artikel auf die Einkaufsliste (z. B. per Sprachbefehl).

        Gibt es den Artikel schon, steigt seine Soll-Menge um ``amount`` über den
        Bestand; sonst wird er in der ersten Liste mit Menge 0 angelegt.
        """
        name = name.strip()
        if not name:
            raise PrepError("name_missing")
        norm_name = normalize_text(name)
        today = self.today()
        groups = self._group_aggregates(today)
        match = min(
            (i for i in self.items.values() if normalize_text(i["name"]) == norm_name),
            key=lambda i: (
                0 if (i.get("target_quantity") or 0) > 0 else 1,
                i["created_at"],
                i["id"],
            ),
            default=None,
        )
        if match:
            group = groups[batch_group_key(match)]
            primary = self.items[group["primary_id"]]
            group_target = group["group_target_quantity"] or 0
            group_quantity = group["group_quantity"]
            primary["target_quantity"] = round(max(group_target, group_quantity) + amount, 3)
            primary["updated_at"] = _now_iso()
            self._changed()
            return primary
        if (lst := self.default_list()) is None:
            raise PrepError("no_list")
        item = self._add_item(
            lst["id"],
            {"name": name, "quantity": 0.0, "target_quantity": amount, "unit": self.tr("unit.pcs")},
        )
        self._changed()
        return item

    @callback
    def clear_need(self, item_ids: list[str]) -> None:
        """Nimmt Artikel von der Einkaufsliste, ohne sie zu löschen (Soll = Bestand)."""
        items = [self._get_item(item_id) for item_id in item_ids]
        today = self.today()
        groups = self._group_aggregates(today)
        now = _now_iso()
        handled_groups: set[tuple[str, str, str]] = set()
        for item in items:
            key = batch_group_key(item)
            if key in handled_groups:
                continue
            handled_groups.add(key)
            group = groups[key]
            primary_id = group["primary_id"]
            group_quantity = group["group_quantity"]
            for member in self.items.values():
                if batch_group_key(member) != key:
                    continue
                if member["id"] == primary_id:
                    member["target_quantity"] = group_quantity or None
                else:
                    member["target_quantity"] = None
                member["updated_at"] = now
        self._changed()

    @callback
    def open_item(self, item_id: str) -> dict[str, Any]:
        """Markiert eine Einheit als geöffnet.

        Bei mehr als einer Einheit wird die geöffnete als eigene Charge abgetrennt,
        damit die übrigen ihr ursprüngliches Ablaufdatum behalten.
        """
        item = self._get_item(item_id)
        if item["quantity"] <= 0:
            raise PrepError("not_in_stock")
        today = self.today().isoformat()
        if item["quantity"] <= 1:
            item["opened_date"] = today
            item["updated_at"] = _now_iso()
            self._changed()
            return item
        item["quantity"] = round(item["quantity"] - 1, 3)
        item["updated_at"] = _now_iso()
        fields = {k: v for k, v in item.items() if k not in SPLIT_SKIP and k != "list_id"}
        fields["barcodes"] = list(self.item_barcodes(item))
        opened = self._add_item(item["list_id"], {**fields, "quantity": 1.0, "opened_date": today})
        self._changed()
        return opened

    @callback
    def bulk_update(self, item_ids: list[str], changes: dict[str, Any]) -> int:
        """Ändert Liste, Kategorie oder Lagerort mehrerer Artikel auf einmal."""
        items = [self._get_item(item_id) for item_id in item_ids]
        changes = self._validate_item_fields(changes)
        now = _now_iso()
        for item in items:
            item.update(changes)
            item["updated_at"] = now
        self._changed()
        return len(items)

    @callback
    def bulk_delete(self, item_ids: list[str]) -> int:
        for item_id in item_ids:
            self._get_item(item_id)
        for item_id in item_ids:
            self.items.pop(item_id, None)
        self._changed()
        return len(item_ids)

    # --------------------------------------------------------------- barcodes

    @staticmethod
    def item_barcodes(item: dict[str, Any]) -> list[str]:
        """Gibt die normalisierten Barcodes eines Artikels als frische Liste zurück."""
        return _normalize_barcodes(item.get("barcodes"), item.get("barcode"), strict=False)

    @staticmethod
    def item_has_barcode(item: dict[str, Any], code: str) -> bool:
        """Prüft, ob ein Barcode dem Artikel zugeordnet ist."""
        try:
            norm = normalize_barcode(code)
        except ValueError:
            norm = str(code or "").strip()
        return bool(norm) and norm in PrepManager.item_barcodes(item)

    def _learn(self, item: dict[str, Any]) -> None:
        for code in self.item_barcodes(item):
            self.products.learn(code, item)

    def unit_kind(self, unit: str | None) -> str | None:
        """Erkennt kg, g, l und ml in allen Sprachvarianten (z. B. „л“)."""
        lower = (unit or "").strip().lower()
        return next((code for code in SIZE_UNITS if lower in self.translator.unit_variants(code)), None)

    def items_with_barcode(self, barcode: str) -> list[dict[str, Any]]:
        return sorted(
            (i for i in self.items.values() if self.item_has_barcode(i, barcode)),
            key=lambda i: i["created_at"],
        )

    def new_item_defaults(
        self, barcode: str, product: dict[str, Any] | None, language: str | None = None
    ) -> dict[str, Any]:
        """Vorbelegung für einen neuen Artikel aus Produktdaten bzw. gelernten Angaben."""
        lang = language or self.hass.config.language
        known = {c["id"] for c in self.categories}
        defaults: dict[str, Any] = {"barcode": barcode, "unit": self.tr("unit.pcs", lang)}
        if product and product.get("name"):
            # Eine Packung als Einheit; Nährwerte und Wasser gelten je Packung
            defaults.update(
                name=display_name(product),
                category=product.get("category"),
                unit=self.tr("unit.pack", lang),
                kcal_per_unit=kcal_for_unit(product, None),
                water_per_unit=water_for_unit(product, None),
                notes=product.get("quantity_text") or "",
            )
        learned = (product or {}).get("learned") or {}
        defaults.update(learned)
        if defaults.get("category") not in known:
            defaults["category"] = DEFAULT_CATEGORY
        return {k: v for k, v in defaults.items() if v is not None}

    def _suggestions(
        self, product: dict[str, Any] | None, barcode: str | None = None
    ) -> list[dict[str, Any]]:
        """Passende logische Artikelgruppen – Einkaufsliste und Gruppen ohne Barcode zuerst."""
        if not product or not product.get("keywords"):
            return []
        today = self.today()
        groups = self._group_aggregates(today)
        by_group: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for item in self.items.values():
            by_group.setdefault(batch_group_key(item), []).append(item)

        found: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        for key, members in by_group.items():
            if barcode:
                if any(self.item_has_barcode(m, barcode) for m in members):
                    continue
            elif any(self.item_barcodes(m) for m in members):
                continue
            primary = self.items[groups[key]["primary_id"]]
            if not matches(primary["name"], product["keywords"]):
                continue
            decorated = self.decorate_item(primary, today, groups)
            has_any_barcode = any(self.item_barcodes(m) for m in members)
            sort_key = (not decorated["missing"] > 0, has_any_barcode, decorated["name"].lower())
            found.append((sort_key, decorated))

        found.sort(key=lambda entry: entry[0])
        return [entry[1] for entry in found[:MAX_SUGGESTIONS]]

    async def async_lookup_barcode(
        self, barcode: str, language: str | None = None, online: bool = True
    ) -> dict[str, Any]:
        """Alles, was das Panel nach einem Scan braucht.

        Online gesucht wird nur, wenn der Cache keinen aktuellen Eintrag hat –
        auch für bekannte Artikel, damit die Packungsgröße zum Umrechnen bekannt ist.
        """
        lang = language or self.hass.config.language
        today = self.today()
        groups = self._group_aggregates(today)
        items = [self.decorate_item(i, today, groups) for i in self.items_with_barcode(barcode)]
        lookup = await self.products.async_lookup(barcode, lang, dt_util.utcnow(), online)
        product = lookup["product"]
        if product and product.get("learned"):
            source = "learned"
        else:
            source = product.get("source") if product else None
        return {
            "barcode": barcode,
            "found": bool(items or (product and (product.get("name") or product.get("learned")))),
            "source": "stock" if items else source,
            "offline": lookup["offline"],
            "product": {k: v for k, v in product.items() if k != "keywords"} if product else None,
            "items": items,
            "suggestions": [] if items else self._suggestions(product, barcode),
            "defaults": self.new_item_defaults(barcode, product, lang),
        }

    @callback
    def scan_add(
        self,
        barcode: str,
        item_id: str,
        packs: float = 1,
        expiry_date: str | None = None,
    ) -> dict[str, Any]:
        """Bucht gescannte Packungen auf einen Artikel und verknüpft den Barcode gruppenweit.

        Packungsgrößen werden in kg/g/l/ml des Artikels umgerechnet. Der Barcode wird
        dedupliziert auf alle Chargen derselben logischen Gruppe übertragen.
        - Leere Platzhalter-Zeile (Menge 0): direkt befüllen.
        - Gleiches Ablaufdatum in einer offenen, unangebrochenen Charge der Gruppe: Menge erhöhen.
        - Abweichendes Ablaufdatum: neue Charge mit ``target_quantity = None`` und Gruppen-Barcodes.
        """
        try:
            barcode = normalize_barcode(barcode)
        except ValueError:
            barcode = str(barcode or "").strip()
        item = self._get_item(item_id)
        product = self.products.product(barcode)
        kind = self.unit_kind(item.get("unit"))
        amount = pack_amount(product, kind, packs)
        today = self.today()
        now = _now_iso()

        if not expiry_date and item.get("shelf_life_days"):
            expiry_date = (today + timedelta(days=item["shelf_life_days"])).isoformat()
        # Gekauft wird heute, ein früheres Ablaufdatum wäre ein Tippfehler
        if expiry_date and expiry_date < today.isoformat():
            raise PrepError("expiry_before_purchase")

        def _backfill_nutrition(entry: dict[str, Any]) -> None:
            if not product:
                return
            for key, value in (
                ("kcal_per_unit", kcal_for_unit(product, kind)),
                ("water_per_unit", water_for_unit(product, kind)),
            ):
                if entry.get(key) is None and value is not None:
                    entry[key] = value

        _backfill_nutrition(item)

        group_key = batch_group_key(item)
        siblings = sorted(
            (i for i in self.items.values() if batch_group_key(i) == group_key),
            key=lambda i: (i["created_at"], i["id"]),
        )
        for sib in siblings:
            sib_codes = self.item_barcodes(sib)
            if barcode and barcode not in sib_codes:
                sib_codes.append(barcode)
                sib["barcodes"] = sib_codes
                sib["barcode"] = sib_codes[0] if sib_codes else None
                sib["updated_at"] = now

        group_barcodes: list[str] = []
        seen_codes: set[str] = set()
        for source in [item, *(s for s in siblings if s["id"] != item["id"])]:
            for code in self.item_barcodes(source):
                if code not in seen_codes:
                    seen_codes.add(code)
                    group_barcodes.append(code)
        if barcode and barcode not in seen_codes:
            group_barcodes.append(barcode)

        candidates = [item, *(s for s in siblings if s["id"] != item["id"])]
        if item["quantity"] <= 0:
            item["opened_date"] = None
            item["expiry_date"] = expiry_date
            item["quantity"] = round(amount, 3)
            item["purchase_date"] = today.isoformat()
            item["updated_at"] = now
            target = item
            new_batch = False
        elif expiry_date is not None:
            exact = next(
                (
                    s
                    for s in candidates
                    if s["quantity"] > 0 and not s.get("opened_date") and s.get("expiry_date") == expiry_date
                ),
                None,
            )
            if exact is not None:
                _backfill_nutrition(exact)
                exact["quantity"] = round(exact["quantity"] + amount, 3)
                exact["purchase_date"] = today.isoformat()
                exact["updated_at"] = now
                target = exact
                new_batch = False
            elif not item.get("opened_date") and not item.get("expiry_date"):
                item["expiry_date"] = expiry_date
                item["quantity"] = round(item["quantity"] + amount, 3)
                item["purchase_date"] = today.isoformat()
                item["updated_at"] = now
                target = item
                new_batch = False
            else:
                fields = {k: v for k, v in item.items() if k not in SPLIT_SKIP and k != "list_id"}
                fields["barcodes"] = list(group_barcodes)
                target = self._add_item(
                    item["list_id"],
                    {
                        **fields,
                        "quantity": round(amount, 3),
                        "purchase_date": today.isoformat(),
                        "expiry_date": expiry_date,
                        "opened_date": None,
                    },
                )
                item["updated_at"] = now
                new_batch = True
        else:
            undated = next(
                (
                    s
                    for s in candidates
                    if s["quantity"] > 0 and not s.get("opened_date") and not s.get("expiry_date")
                ),
                None,
            )
            target = undated or item
            _backfill_nutrition(target)
            target["quantity"] = round(target["quantity"] + amount, 3)
            target["purchase_date"] = today.isoformat()
            target["updated_at"] = now
            new_batch = False

        self._learn(target)
        self._changed()
        return {"item": target, "amount": amount, "unit": target["unit"], "new_batch": new_batch}

    @callback
    def scan_consume(self, barcode: str, item_id: str, packs: float = 1) -> dict[str, Any]:
        """Entnimmt gescannte Packungen – umgerechnet in die Einheit des Artikels."""
        item = self._get_item(item_id)
        amount = pack_amount(self.products.product(barcode), self.unit_kind(item.get("unit")), packs)
        if item["quantity"] <= 0:
            raise PrepError("not_in_stock")
        item = self.adjust_item(item_id, -amount)
        return {"item": item, "amount": amount, "unit": item["unit"], "new_batch": False}

    async def async_add_barcode(
        self,
        barcode: str,
        packs: float = 1,
        list_id: str | None = None,
        expiry_date: str | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Scan ohne Rückfrage (Service, Hardware-Scanner).

        Bekannte Barcodes landen beim ältesten Artikel (in der Liste), sonst wird
        ein neuer Artikel aus den Produktdaten angelegt – notfalls mit Platzhalternamen.
        """
        existing = [
            i for i in self.items_with_barcode(barcode) if list_id is None or i["list_id"] == list_id
        ]
        if existing:
            result = self.scan_add(barcode, existing[0]["id"], packs, expiry_date)
            return {**result, "created": False, "known": True}
        lookup = await self.async_lookup_barcode(barcode, language)
        if list_id is None:
            if (lst := self.default_list()) is None:
                raise PrepError("no_list")
            list_id = lst["id"]
        fields = dict(lookup["defaults"])
        fields.setdefault("name", self.tr("scan.unknown_name", language, code=barcode))
        if expiry_date is None and fields.get("shelf_life_days"):
            expiry_date = (self.today() + timedelta(days=fields["shelf_life_days"])).isoformat()
        item = self.create_item(
            list_id,
            {
                **fields,
                "quantity": float(packs),
                "purchase_date": self.today().isoformat(),
                "expiry_date": expiry_date,
            },
        )
        return {
            "item": item,
            "amount": float(packs),
            "unit": item["unit"],
            "new_batch": False,
            "created": True,
            "known": lookup["found"],
        }

    # ------------------------------------------------------------ kategorien

    def _get_category(self, category_id: str) -> dict[str, Any]:
        category = next((c for c in self.categories if c["id"] == category_id), None)
        if category is None:
            raise PrepError("unknown_category", category=category_id)
        return category

    @callback
    def create_category(self, name: str, icon: str = "") -> dict[str, Any]:
        known = {c["id"] for c in self.categories}
        base = slug(name, "kategorie")
        category_id, n = base, 2
        while category_id in known:
            category_id, n = f"{base}_{n}", n + 1
        category = {"id": category_id, "name": name, "icon": icon or "mdi:tag"}
        self.categories.append(category)
        self._changed()
        return category

    @callback
    def update_category(self, category_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        category = self._get_category(category_id)
        if "name" in changes and changes["name"] != category["name"]:
            category["name"] = changes["name"]
            # Standardkategorien zeigt das Panel übersetzt an – außer sie wurden umbenannt
            category["renamed"] = True
        if changes.get("icon"):
            category["icon"] = changes["icon"]
        self._changed()
        return category

    @callback
    def delete_category(self, category_id: str) -> int:
        """Löscht eine Kategorie; ihre Artikel wandern nach „Sonstiges“."""
        if category_id == DEFAULT_CATEGORY:
            raise PrepError("category_protected")
        self._get_category(category_id)
        self.categories = [c for c in self.categories if c["id"] != category_id]
        moved = 0
        for item in self.items.values():
            if item["category"] == category_id:
                item["category"] = DEFAULT_CATEGORY
                moved += 1
        self._changed()
        return moved

    @callback
    def reorder_categories(self, category_ids: list[str]) -> None:
        order = {cid: index for index, cid in enumerate(category_ids)}
        self.categories.sort(key=lambda c: order.get(c["id"], len(order)))
        self._changed()

    # ------------------------------------------------------------- lagerorte

    @callback
    def create_location(self, name: str) -> None:
        if name.lower() in {loc.lower() for loc in self.all_locations()}:
            raise PrepError("location_exists", location=name)
        self.locations.append(name)
        self._changed()

    @callback
    def rename_location(self, old: str, new: str) -> int:
        """Benennt einen Lagerort um – in der Verwaltung und bei allen Artikeln."""
        old_lower = old.lower()
        if new.lower() != old_lower and new.lower() in {loc.lower() for loc in self.all_locations()}:
            raise PrepError("location_exists", location=new)
        self.locations = [new if loc.lower() == old_lower else loc for loc in self.locations]
        if new not in self.locations:
            self.locations.append(new)
        changed = 0
        for item in self.items.values():
            if (item.get("location") or "").strip().lower() == old_lower:
                item["location"] = new
                changed += 1
        self._changed()
        return changed

    @callback
    def delete_location(self, name: str) -> int:
        """Entfernt einen Lagerort; betroffene Artikel verlieren den Eintrag."""
        lower = name.lower()
        self.locations = [loc for loc in self.locations if loc.lower() != lower]
        cleared = 0
        for item in self.items.values():
            if (item.get("location") or "").strip().lower() == lower:
                item["location"] = ""
                cleared += 1
        self._changed()
        return cleared

    # -------------------------------------------------------------- vorlagen

    async def async_reload_templates(self) -> None:
        builtin_dir = Path(__file__).parent / "templates"
        user_dir = self.user_template_dir

        def _load() -> tuple[dict[str, dict[str, Any]], list[str]]:
            user_dir.mkdir(parents=True, exist_ok=True)
            return load_templates([("builtin", builtin_dir), ("user", user_dir)])

        self.templates, self.template_errors = await self.hass.async_add_executor_job(_load)
        for error in self.template_errors:
            _LOGGER.warning("Vorlage konnte nicht geladen werden: %s", error)
        async_dispatcher_send(self.hass, SIGNAL_UPDATED)

    def templates_overview(self, language: str | None = None) -> dict[str, Any]:
        lang = language or self.hass.config.language
        overview = [
            {
                "id": tpl["id"],
                "name": localize(tpl["name"], lang),
                "description": localize(tpl["description"], lang),
                "source": tpl["source"],
                "default_persons": tpl["default_persons"],
                "default_days": tpl["default_days"],
                "item_count": len(tpl["items"]),
            }
            for tpl in self.templates.values()
        ]
        return {
            "templates": sorted(overview, key=lambda t: t["name"].lower()),
            "errors": self.template_errors,
            "user_template_dir": str(self.user_template_dir),
        }

    def _get_template(self, template_id: str) -> dict[str, Any]:
        if template_id not in self.templates:
            raise PrepError("template_not_found", template=template_id)
        return self.templates[template_id]

    def preview_template(
        self, template_id: str, persons: int, days: int, language: str | None = None
    ) -> list[dict[str, Any]]:
        lang = language or self.hass.config.language
        return build_item_list(
            self._get_template(template_id), persons, days, lang, self.translator.units(lang)
        )

    def _unit_variants(self, unit: Any) -> set[str]:
        if isinstance(unit, str):
            return self.translator.unit_variants(unit)
        return variants(unit)

    @callback
    def apply_template(
        self,
        template_id: str,
        persons: int,
        days: int,
        list_id: str | None = None,
        list_name: str | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Übernimmt eine Vorlage als Soll-Mengen in eine (neue) Liste.

        Vorhandene Artikel gleichen Namens und gleicher Einheit erhalten die neue
        Soll-Menge, fehlende werden mit Menge 0 angelegt (= Einkaufsliste).
        Namen und Einheiten werden in allen Sprachvarianten verglichen, damit ein
        erneutes Übernehmen nach einem Sprachwechsel keine Duplikate erzeugt.
        """
        lang = language or self.hass.config.language
        template = self._get_template(template_id)
        units = self.translator.units(lang)

        known = {c["id"] for c in self.categories}
        for category in template["categories"]:
            if category["id"] not in known:
                self.categories.append(
                    {
                        "id": category["id"],
                        "name": category.get("name", category["id"]),
                        "icon": category.get("icon", "mdi:tag"),
                    }
                )
                known.add(category["id"])

        if list_id:
            lst = self._get_list(list_id)
        else:
            params = {
                "name": localize(template["name"], lang),
                "persons": self.tr("common.persons", lang, count=persons),
                "days": self.tr("common.days", lang, count=days),
            }
            lst = self._add_list(
                list_name or self.tr("templates.list_name", lang, **params),
                self.tr("templates.list_description", lang, **params),
            )

        existing = sorted(
            (item for item in self.items.values() if item["list_id"] == lst["id"]),
            key=lambda i: (0 if (i.get("target_quantity") or 0) > 0 else 1, i["created_at"], i["id"]),
        )
        created = updated = 0
        for spec in template["items"]:
            quantity = calculate_quantity(spec, persons, days)
            if quantity <= 0:
                continue
            names, unit_names = variants(spec["name"]), self._unit_variants(spec["unit"])
            match = next(
                (
                    item
                    for item in existing
                    if item["name"].lower() in names and item["unit"].lower() in unit_names
                ),
                None,
            )
            if match:
                match["target_quantity"] = quantity
                # Fehlende Zusatzangaben aus der Vorlage ergänzen, eigene Werte behalten
                for key in (*INT_FIELDS, *NUTRITION_FIELDS):
                    if match.get(key) is None and spec.get(key) is not None:
                        match[key] = spec[key]
                match["updated_at"] = _now_iso()
                updated += 1
                continue
            entry = localize_item(spec, quantity, lang, units)
            self._add_item(
                lst["id"],
                {
                    "name": entry["name"],
                    "category": entry["category"] if entry["category"] in known else DEFAULT_CATEGORY,
                    "unit": entry["unit"],
                    "quantity": 0.0,
                    "target_quantity": quantity,
                    "notes": entry["notes"],
                    **{key: entry[key] for key in (*INT_FIELDS, *NUTRITION_FIELDS)},
                },
            )
            created += 1

        self._changed()
        return {"list_id": lst["id"], "list_name": lst["name"], "created": created, "updated": updated}

    # --------------------------------------------------------- ablaufprüfung

    async def _async_daily_check(self, _now: datetime) -> None:
        await self.async_check_expiry()

    async def async_check_expiry(self) -> dict[str, Any]:
        """Prüft Ablaufdaten und benachrichtigt."""
        summary = self.summary()
        expired, expiring = summary["expired"], summary["expiring"]
        options = self.entry.options

        if not expired and not expiring:
            if options.get(CONF_PERSISTENT_NOTIFICATION, DEFAULT_PERSISTENT_NOTIFICATION):
                persistent_notification.async_dismiss(self.hass, NOTIFICATION_ID)
            return {"expired": 0, "expiring": 0}

        def brief(item: dict[str, Any]) -> dict[str, Any]:
            return {
                **{
                    key: item[key]
                    for key in ("id", "name", "list_name", "category", "quantity", "unit", "days_left")
                },
                "expiry_date": item["effective_expiry"],
                "opened": item["expiry_source"] == "opened",
            }

        self.hass.bus.async_fire(
            EVENT_EXPIRY,
            {
                "expired": [brief(i) for i in expired],
                "expiring": [brief(i) for i in expiring],
                "warning_days": self.warning_days,
            },
        )

        title, message = self._build_message(expired, expiring)
        if options.get(CONF_PERSISTENT_NOTIFICATION, DEFAULT_PERSISTENT_NOTIFICATION):
            persistent_notification.async_create(
                self.hass, message, title=title, notification_id=NOTIFICATION_ID
            )

        if notify_service := (options.get(CONF_NOTIFY_SERVICE) or "").strip():
            service = notify_service.removeprefix("notify.")
            if self.hass.services.has_service("notify", service):
                await self.hass.services.async_call(
                    "notify",
                    service,
                    {"title": title, "message": message, "data": {"tag": NOTIFICATION_ID}},
                    blocking=False,
                )
            else:
                _LOGGER.warning("Benachrichtigungsdienst notify.%s existiert nicht", service)

        return {"expired": len(expired), "expiring": len(expiring)}

    def _build_message(
        self, expired: list[dict[str, Any]], expiring: list[dict[str, Any]]
    ) -> tuple[str, str]:
        tr = self.tr
        parts = []
        if expired:
            parts.append(tr("notify.expired", count=len(expired)))
        if expiring:
            parts.append(tr("notify.expiring", count=len(expiring)))
        title = tr("notify.title", summary=", ".join(parts))

        def line(item: dict[str, Any]) -> str:
            days = item["days_left"]
            if days < 0:
                when = tr("expiry.expired_days_ago", count=-days)
            elif days == 0:
                when = tr("expiry.today")
            else:
                when = tr("expiry.days_left", count=days)
            qty = f"{item['quantity']:g} {item['unit']}".strip()
            return f"- **{item['name']}** ({qty}, {item['list_name']}): {when}"

        lines: list[str] = []
        if expired:
            lines += [f"**{tr('notify.heading_expired')}**", *(line(i) for i in expired[:20]), ""]
        if expiring:
            lines += [
                f"**{tr('notify.heading_expiring', count=self.warning_days)}**",
                *(line(i) for i in expiring[:20]),
            ]
        hidden = max(len(expired) - 20, 0) + max(len(expiring) - 20, 0)
        if hidden:
            lines.append(tr("notify.more", count=hidden))
        return title, "\n".join(lines).strip()

    # ------------------------------------------------------ externer todo-sync

    def own_todo_entity_ids(self) -> set[str]:
        """Eigene To-do-Entitäten dieser Integration (dürfen kein Sync-Ziel sein)."""
        ids = {"todo.prepassistent_shopping_list"}
        registry = er.async_get(self.hass)
        for reg_entry in er.async_entries_for_config_entry(registry, self.entry.entry_id):
            if reg_entry.domain == "todo" or reg_entry.entity_id.startswith("todo."):
                ids.add(reg_entry.entity_id)
        return ids

    async def async_sync_shopping_list(self, entity_id: str | None = None) -> dict[str, Any]:
        """Überträgt fehlende Artikel als offene Einträge in eine externe To-do-Liste."""
        target = (entity_id or self.external_todo_entity or "").strip()
        if not target:
            raise PrepError("no_external_todo")
        if not target.startswith("todo."):
            raise PrepError("invalid_external_todo", entity_id=target)
        if target in self.own_todo_entity_ids():
            raise PrepError("external_todo_self")

        async with self._sync_lock:
            missing = sorted(
                self.summary()["missing"],
                key=lambda i: (i["list_name"].lower(), i["name"].lower()),
            )
            if not missing:
                return {"entity_id": target, "added": 0, "skipped": 0, "items": []}

            resp = await self.hass.services.async_call(
                "todo",
                "get_items",
                {"status": ["needs_action"]},
                target={"entity_id": target},
                blocking=True,
                return_response=True,
            )
            raw_items = (resp or {}).get(target, {}).get("items", [])
            existing_keys: set[str] = set()
            for entry in raw_items:
                if entry.get("status", "needs_action") != "needs_action":
                    continue
                existing_keys |= todo_match_keys(entry.get("summary") or "")

            state = self.hass.states.get(target)
            supports_desc = bool(
                state
                and (
                    int(state.attributes.get("supported_features") or 0)
                    & TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
                )
            )

            added_items: list[str] = []
            skipped = 0
            for item in missing:
                summary = shopping_summary(item)
                keys = todo_match_keys(summary) | {normalize_text(item["name"])}
                if keys & existing_keys:
                    skipped += 1
                    continue
                data: dict[str, Any] = {"item": summary}
                if supports_desc and (desc := shopping_description(item)):
                    data["description"] = desc
                await self.hass.services.async_call(
                    "todo",
                    "add_item",
                    data,
                    target={"entity_id": target},
                    blocking=True,
                )
                existing_keys |= keys
                added_items.append(summary)

            return {
                "entity_id": target,
                "added": len(added_items),
                "skipped": skipped,
                "items": added_items,
            }

    def _schedule_auto_sync(self) -> None:
        self._auto_sync_pending = True
        if self._auto_sync_task is None or self._auto_sync_task.done():
            self._auto_sync_task = self.hass.async_create_task(self._async_run_auto_sync())

    async def _async_run_auto_sync(self) -> None:
        while self._auto_sync_pending:
            self._auto_sync_pending = False
            if not (self.external_todo_auto_sync and self.external_todo_entity):
                continue
            try:
                await self.async_sync_shopping_list()
            except Exception as err:  # noqa: BLE001 - lokale Änderungen dürfen nicht scheitern
                _LOGGER.warning(
                    "Automatische Einkaufslisten-Synchronisierung fehlgeschlagen: %s", err
                )

