"""Services für Automationen und Skripte."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .manager import PrepError, PrepManager
from .schemas import DAYS, ITEM_FIELDS, NAME, PACKS, PERSONS, QUANTITY, barcode, iso_date

SERVICE_ADD_ITEM = "add_item"
SERVICE_CONSUME_ITEM = "consume_item"
SERVICE_APPLY_TEMPLATE = "apply_template"
SERVICE_CHECK_EXPIRY = "check_expiry"
SERVICE_RELOAD_TEMPLATES = "reload_templates"
SERVICE_ADD_BARCODE = "add_barcode"
SERVICE_SYNC_SHOPPING_LIST = "sync_shopping_list"

# Marker vergleichen nur den Schlüssel, daher "name" vorher entfernen statt überschreiben
ADD_ITEM_SCHEMA = vol.Schema(
    {
        vol.Required("name"): NAME,
        vol.Optional("list"): str,
        **{k: v for k, v in ITEM_FIELDS.items() if str(k) != "name"},
    }
)
CONSUME_ITEM_SCHEMA = vol.Schema(
    {
        vol.Exclusive("item_id", "item"): str,
        vol.Exclusive("name", "item"): NAME,
        vol.Exclusive("barcode", "item"): barcode,
        vol.Optional("list"): str,
        vol.Optional("amount", default=1): QUANTITY,
    }
)
ADD_BARCODE_SCHEMA = vol.Schema(
    {
        vol.Required("barcode"): barcode,
        vol.Optional("amount", default=1): PACKS,
        vol.Optional("list"): str,
        vol.Optional("expiry_date"): iso_date,
    }
)
APPLY_TEMPLATE_SCHEMA = vol.Schema(
    {
        vol.Required("template"): str,
        vol.Required("persons"): PERSONS,
        vol.Required("days"): DAYS,
        vol.Optional("list"): str,
    }
)
SYNC_SHOPPING_LIST_SCHEMA = vol.Schema({vol.Optional("entity_id"): cv.entity_id})


def _manager(hass: HomeAssistant) -> PrepManager:
    manager: PrepManager | None = hass.data.get(DOMAIN)
    if manager is None:
        raise ServiceValidationError("PrepAssistent is not set up")
    return manager


def _error(manager: PrepManager, key: str, **params: Any) -> ServiceValidationError:
    """Fehlermeldung in der Systemsprache von Home Assistant."""
    return ServiceValidationError(manager.error_text(PrepError(key, **params)))


def _resolve_list(manager: PrepManager, ref: str | None) -> dict[str, Any]:
    if ref is None:
        if (default := manager.default_list()) is None:
            raise _error(manager, "no_list")
        return default
    if (lst := manager.find_list(ref)) is None:
        raise _error(manager, "list_ref_not_found", list=ref)
    return lst


async def _require_admin_if_user(
    hass: HomeAssistant, manager: PrepManager, call: ServiceCall
) -> None:
    """Erlaubt System-/Automationsaufrufe (user_id is None) sowie Admins; sperrt normale Benutzer."""
    if call.context.user_id is None:
        return
    user = await hass.auth.async_get_user(call.context.user_id)
    if user is None or not user.is_admin:
        raise _error(manager, "admin_required")


@callback
def async_register(hass: HomeAssistant) -> None:
    async def add_item(call: ServiceCall) -> ServiceResponse:
        manager = _manager(hass)
        data = dict(call.data)
        lst = _resolve_list(manager, data.pop("list", None))
        try:
            item = manager.create_item(lst["id"], data)
        except PrepError as err:
            raise ServiceValidationError(manager.error_text(err)) from err
        return {"item_id": item["id"], "list_id": lst["id"]}

    async def consume_item(call: ServiceCall) -> ServiceResponse:
        manager = _manager(hass)
        item_id = call.data.get("item_id")
        if item_id is None:
            name, code = call.data.get("name"), call.data.get("barcode")
            if name is None and code is None:
                raise _error(manager, "item_or_name")
            list_id = _resolve_list(manager, call.data["list"])["id"] if "list" in call.data else None

            def wanted(item: dict[str, Any]) -> bool:
                if code is not None:
                    return manager.item_has_barcode(item, code)
                return item["name"].lower() == name.lower()

            # Bei mehreren Chargen zuerst die, die am frühesten abläuft (inkl. geöffnet)
            candidates = sorted(
                (
                    i
                    for i in manager.items.values()
                    if wanted(i) and i["quantity"] > 0 and (list_id is None or i["list_id"] == list_id)
                ),
                key=lambda i: manager.effective_expiry(i)[0] or "9999-12-31",
            )
            if not candidates:
                raise _error(manager, "no_stock", name=name or code)
            item_id = candidates[0]["id"]
        try:
            item = manager.adjust_item(item_id, -call.data["amount"])
        except PrepError as err:
            raise ServiceValidationError(manager.error_text(err)) from err
        return {"item_id": item["id"], "quantity": item["quantity"]}

    async def apply_template(call: ServiceCall) -> ServiceResponse:
        manager = _manager(hass)
        list_ref = call.data.get("list")
        existing = manager.find_list(list_ref) if list_ref else None
        try:
            return manager.apply_template(
                call.data["template"],
                call.data["persons"],
                call.data["days"],
                list_id=existing["id"] if existing else None,
                list_name=None if existing else list_ref,
            )
        except PrepError as err:
            raise ServiceValidationError(manager.error_text(err)) from err

    async def add_barcode(call: ServiceCall) -> ServiceResponse:
        manager = _manager(hass)
        list_ref = call.data.get("list")
        list_id = _resolve_list(manager, list_ref)["id"] if list_ref else None
        try:
            result = await manager.async_add_barcode(
                call.data["barcode"], call.data["amount"], list_id, call.data.get("expiry_date")
            )
        except PrepError as err:
            raise ServiceValidationError(manager.error_text(err)) from err
        item = result["item"]
        return {
            "item_id": item["id"],
            "name": item["name"],
            "quantity": item["quantity"],
            "added": result["amount"],
            "unit": item["unit"],
            "created": result["created"],
            "known": result["known"],
            "new_batch": result["new_batch"],
        }

    async def sync_shopping_list(call: ServiceCall) -> ServiceResponse:
        manager = _manager(hass)
        override = call.data.get("entity_id")
        if override and override.strip().lower() != (manager.external_todo_entity or "").lower():
            await _require_admin_if_user(hass, manager, call)
        try:
            return await manager.async_sync_shopping_list(override, context=call.context)
        except PrepError as err:
            raise ServiceValidationError(manager.error_text(err)) from err

    async def check_expiry(call: ServiceCall) -> ServiceResponse:
        return await _manager(hass).async_check_expiry()

    async def reload_templates(call: ServiceCall) -> None:
        manager = _manager(hass)
        await _require_admin_if_user(hass, manager, call)
        await manager.async_reload_templates()

    hass.services.async_register(
        DOMAIN, SERVICE_ADD_ITEM, add_item, ADD_ITEM_SCHEMA, SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CONSUME_ITEM, consume_item, CONSUME_ITEM_SCHEMA, SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_APPLY_TEMPLATE,
        apply_template,
        APPLY_TEMPLATE_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_ADD_BARCODE, add_barcode, ADD_BARCODE_SCHEMA, SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SYNC_SHOPPING_LIST,
        sync_shopping_list,
        SYNC_SHOPPING_LIST_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CHECK_EXPIRY, check_expiry, vol.Schema({}), SupportsResponse.OPTIONAL
    )
    hass.services.async_register(DOMAIN, SERVICE_RELOAD_TEMPLATES, reload_templates, vol.Schema({}))
