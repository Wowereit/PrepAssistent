"""Tests for multi-barcode support, cross-batch aggregation, and external todo sync."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockUser,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
import voluptuous as vol

from homeassistant.components.todo import TodoListEntityFeature
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    Context,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import selector
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from custom_components.prep_assistent import products as products_mod, schemas
from custom_components.prep_assistent.calc import (
    TemplateError,
    parse_template,
    shopping_summary,
    todo_match_keys,
)
from custom_components.prep_assistent.config_flow import PrepOptionsFlow
from custom_components.prep_assistent.const import (
    CONF_EXTERNAL_TODO_AUTO_SYNC,
    CONF_EXTERNAL_TODO_ENTITY,
    DEFAULT_EXTERNAL_TODO_AUTO_SYNC,
    DOMAIN,
    SAVE_DELAY,
    STORAGE_KEY,
)
from custom_components.prep_assistent.i18n import _format, plural_category
from custom_components.prep_assistent.manager import AUTO_SYNC_DELAY, PrepError

TODAY = date(2026, 10, 20)
TODO = "todo.prepassistent_shopping_list"
MISSING_SENSOR = "sensor.prepassistent_missing_items"
EXTERNAL_TODO = "todo.listonic"
SECOND_EXTERNAL_TODO = "todo.other_list"

RICE = "4006040002017"
RICE_ALT = "4008501011002"
UPC_A = "012345678905"
UPC_A_EAN13 = "0012345678905"

OFF = "https://world.openfoodfacts.org/api/v2/product/{}.json"
OTHERS = (
    "https://world.openbeautyfacts.org/api/v2/product/{}.json",
    "https://world.openpetfoodfacts.org/api/v2/product/{}.json",
    "https://world.openproductsfacts.org/api/v2/product/{}.json",
)
RICE_PRODUCT = {
    "product_name": "Long grain rice",
    "brands": "Reishunger",
    "quantity": "1 kg",
    "product_quantity": "1000",
    "product_quantity_unit": "g",
    "nutriments": {"energy-kcal_100g": 350},
    "categories_tags": ["en:plant-based-foods", "en:cereals-and-their-products", "en:rices"],
}


@pytest.fixture
async def frozen_berlin(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> FrozenDateTimeFactory:
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to(dt_util.as_utc(dt_util.parse_datetime("2026-10-20 07:00:00+02:00")))
    return freezer


@pytest.fixture
async def entry(hass: HomeAssistant, frozen_berlin: FrozenDateTimeFactory) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={"warning_days": 30, "notify_time": "08:00:00"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _iso(days: int) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


async def _ws(client: Any, msg: dict[str, Any]) -> Any:
    await client.send_json_auto_id(msg)
    resp = await client.receive_json()
    assert resp["success"], resp
    return resp["result"]


async def _ws_error(client: Any, msg: dict[str, Any]) -> dict[str, Any]:
    await client.send_json_auto_id(msg)
    resp = await client.receive_json()
    assert not resp["success"], resp
    return resp["error"]


async def _add(hass: HomeAssistant, **fields: Any) -> str:
    res = await hass.services.async_call(
        DOMAIN, "add_item", fields, blocking=True, return_response=True
    )
    return res["item_id"]


async def _todo_items(hass: HomeAssistant, entity_id: str = TODO) -> list[dict[str, Any]]:
    res = await hass.services.async_call(
        "todo",
        "get_items",
        {},
        target={"entity_id": entity_id},
        blocking=True,
        return_response=True,
    )
    return res[entity_id]["items"]


def _mock_off(
    aioclient_mock: AiohttpClientMocker, code: str, product: dict[str, Any] | None
) -> None:
    for url in (OFF, *OTHERS):
        if url == OFF and product is not None:
            aioclient_mock.get(url.format(code), json={"status": 1, "product": product})
        else:
            aioclient_mock.get(url.format(code), status=404, json={"status": 0})


def _register_mock_todo(
    hass: HomeAssistant,
    lists: dict[str, list[dict[str, Any]]] | None = None,
    *,
    features: dict[str, int] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Register mock todo.get_items and todo.add_item services for external list tests."""
    store: dict[str, list[dict[str, Any]]] = {
        k: [dict(item) for item in v] for k, v in (lists or {EXTERNAL_TODO: []}).items()
    }
    default_features = int(
        TodoListEntityFeature.CREATE_TODO_ITEM | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
    )
    feat_map = features or {}
    for entity_id, items in store.items():
        hass.states.async_set(
            entity_id,
            str(len(items)),
            {
                "friendly_name": entity_id.split(".", 1)[1].replace("_", " ").title(),
                "supported_features": int(feat_map.get(entity_id, default_features)),
            },
        )

    get_calls: list[dict[str, Any]] = []
    add_calls: list[dict[str, Any]] = []

    def _targets(call: ServiceCall) -> list[str]:
        raw = call.data.get("entity_id")
        if isinstance(raw, str):
            return [raw]
        if isinstance(raw, list):
            return list(raw)
        return []

    async def handle_get_items(call: ServiceCall) -> ServiceResponse:
        get_calls.append(dict(call.data))
        statuses = call.data.get("status")
        if isinstance(statuses, str):
            statuses = [statuses]
        result: dict[str, Any] = {}
        for target in _targets(call):
            items = store.get(target, [])
            if statuses is not None:
                items = [i for i in items if i.get("status", "needs_action") in statuses]
            result[target] = {"items": [dict(i) for i in items]}
        return result

    async def handle_add_item(call: ServiceCall) -> None:
        add_calls.append(dict(call.data))
        for target in _targets(call):
            bucket = store.setdefault(target, [])
            entry: dict[str, Any] = {
                "uid": f"{target}_{len(bucket) + 1}",
                "summary": call.data["item"],
                "status": "needs_action",
            }
            if "description" in call.data:
                entry["description"] = call.data["description"]
            bucket.append(entry)
            attrs = dict(hass.states.get(target).attributes) if hass.states.get(target) else {}
            hass.states.async_set(target, str(len(bucket)), attrs)

    hass.services.async_register(
        "todo", "get_items", handle_get_items, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register("todo", "add_item", handle_add_item)
    return get_calls, add_calls


def _base_storage_item(item_id: str, name: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": item_id,
        "list_id": "l1",
        "name": name,
        "category": "lebensmittel",
        "quantity": 1.0,
        "target_quantity": None,
        "unit": "kg",
        "purchase_date": None,
        "expiry_date": "2027-06-01",
        "location": "",
        "notes": "",
        "shelf_life_days": None,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        **extra,
    }


# ------------------------------------------------------- legacy migration


async def test_legacy_single_barcode_migration(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    frozen_berlin: FrozenDateTimeFactory,
    hass_ws_client: Any,
) -> None:
    freezer = frozen_berlin
    hass_storage[DOMAIN] = {
        "version": 1,
        "key": DOMAIN,
        "data": {
            "lists": [
                {
                    "id": "l1",
                    "name": "Pantry",
                    "description": "",
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            ],
            "items": [
                _base_storage_item("i_legacy", "Rice", barcode=RICE),
                _base_storage_item("i_upca", "Oats", barcode=UPC_A),
                _base_storage_item("i_none", "Salt", barcode=None),
                _base_storage_item("i_missing", "Flour"),
                _base_storage_item(
                    "i_dupes",
                    "Pasta",
                    barcode=RICE,
                    barcodes=[f" {RICE[:4]} {RICE[4:]} ", RICE_ALT, RICE_ALT, UPC_A],
                ),
                _base_storage_item("i_nonstd", "Legacy", barcode="ALT-BÄR 1"),
            ],
            "categories": [],
        },
    }
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    items = hass.data[DOMAIN].items
    assert (items["i_legacy"]["barcodes"], items["i_legacy"]["barcode"]) == ([RICE], RICE)
    assert (items["i_upca"]["barcodes"], items["i_upca"]["barcode"]) == (
        [UPC_A_EAN13],
        UPC_A_EAN13,
    )
    assert (items["i_none"]["barcodes"], items["i_none"]["barcode"]) == ([], None)
    assert (items["i_missing"]["barcodes"], items["i_missing"]["barcode"]) == ([], None)
    assert (items["i_dupes"]["barcodes"], items["i_dupes"]["barcode"]) == (
        [RICE, RICE_ALT, UPC_A_EAN13],
        RICE,
    )
    # Non-standard legacy values are preserved losslessly on migration
    assert (items["i_nonstd"]["barcodes"], items["i_nonstd"]["barcode"]) == (
        ["ALT-BÄR 1"],
        "ALT-BÄR 1",
    )

    # Barcode lookup works immediately after migration without online calls
    client = await hass_ws_client(hass)
    for code, expected_ids in (
        (RICE, {"i_legacy", "i_dupes"}),
        (RICE_ALT, {"i_dupes"}),
        (UPC_A, {"i_upca", "i_dupes"}),
    ):
        res = await _ws(
            client, {"type": "prep_assistent/barcode/lookup", "barcode": code, "online": False}
        )
        assert res["source"] == "stock"
        assert {i["id"] for i in res["items"]} == expected_ids

    # Flush delayed save and verify persistence across unload/reload
    freezer.tick(timedelta(seconds=SAVE_DELAY + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = {i["id"]: i for i in hass_storage[DOMAIN]["data"]["items"]}
    assert stored["i_legacy"]["barcodes"] == [RICE]
    assert stored["i_upca"]["barcodes"] == [UPC_A_EAN13]
    assert stored["i_none"]["barcodes"] == []
    assert stored["i_missing"]["barcodes"] == []
    assert stored["i_dupes"]["barcodes"] == [RICE, RICE_ALT, UPC_A_EAN13]
    assert stored["i_nonstd"]["barcodes"] == ["ALT-BÄR 1"]

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    reloaded = hass.data[DOMAIN].items
    assert (reloaded["i_dupes"]["barcodes"], reloaded["i_dupes"]["barcode"]) == (
        [RICE, RICE_ALT, UPC_A_EAN13],
        RICE,
    )
    assert (reloaded["i_upca"]["barcodes"], reloaded["i_upca"]["barcode"]) == (
        [UPC_A_EAN13],
        UPC_A_EAN13,
    )


# ------------------------------------------------- multi-barcode & CRUD


async def test_multi_barcode_crud_lookup_and_services(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_ws_client: Any,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    _mock_off(aioclient_mock, RICE, RICE_PRODUCT)
    _mock_off(aioclient_mock, RICE_ALT, RICE_PRODUCT)
    manager = hass.data[DOMAIN]
    client = await hass_ws_client(hass)
    list_id = (await _ws(client, {"type": "prep_assistent/data"}))["lists"][0]["id"]

    # Create with duplicates, spaces, and UPC-A variant -> deduplicated & order-preserving
    created = await _ws(
        client,
        {
            "type": "prep_assistent/item/create",
            "list_id": list_id,
            "name": "Rice",
            "unit": "kg",
            "quantity": 2,
            "expiry_date": _iso(120),
            "barcodes": [f" {RICE[:4]} {RICE[4:]} ", UPC_A, RICE, f" {UPC_A_EAN13} "],
        },
    )
    rice_id = created["id"]
    assert created["barcodes"] == [RICE, UPC_A_EAN13]
    assert created["barcode"] == RICE

    # Lookup resolves every barcode in barcodes
    for code in (RICE, UPC_A, UPC_A_EAN13):
        res = await _ws(
            client, {"type": "prep_assistent/barcode/lookup", "barcode": code, "online": False}
        )
        assert res["source"] == "stock"
        assert [i["id"] for i in res["items"]] == [rice_id]

    # Update with barcodes replaces list and syncs legacy barcode field
    updated = await _ws(
        client,
        {
            "type": "prep_assistent/item/update",
            "item_id": rice_id,
            "barcodes": [RICE],
        },
    )
    assert (updated["barcodes"], updated["barcode"]) == ([RICE], RICE)

    # barcode/add appends 2nd barcode without losing 1st
    added = await _ws(
        client,
        {
            "type": "prep_assistent/barcode/add",
            "barcode": RICE_ALT,
            "item_id": rice_id,
            "packs": 1,
        },
    )
    assert added["new_batch"] is False
    assert manager.items[rice_id]["barcodes"] == [RICE, RICE_ALT]
    assert manager.items[rice_id]["barcode"] == RICE

    # barcode/add with different expiry creates a new batch with an independent barcodes list copy
    batch_res = await _ws(
        client,
        {
            "type": "prep_assistent/barcode/add",
            "barcode": RICE_ALT,
            "item_id": rice_id,
            "packs": 2,
            "expiry_date": _iso(30),
        },
    )
    assert batch_res["new_batch"] is True
    batch_id = batch_res["item"]["id"]
    assert manager.items[batch_id]["barcodes"] == [RICE, RICE_ALT]
    assert manager.items[batch_id]["barcodes"] is not manager.items[rice_id]["barcodes"]

    # Mutating one batch's barcodes does not affect the sibling batch
    await _ws(
        client,
        {
            "type": "prep_assistent/item/update",
            "item_id": batch_id,
            "barcodes": [RICE_ALT],
        },
    )
    assert manager.items[rice_id]["barcodes"] == [RICE, RICE_ALT]
    assert manager.items[batch_id]["barcodes"] == [RICE_ALT]

    # add_barcode service resolves 2nd barcode to existing item without creating a duplicate
    svc_add = await hass.services.async_call(
        DOMAIN,
        "add_barcode",
        {"barcode": RICE_ALT, "amount": 1},
        blocking=True,
        return_response=True,
    )
    assert svc_add["created"] is False
    assert svc_add["item_id"] in {rice_id, batch_id}

    # consume_item service resolves ANY barcode and respects FEFO (batch_id expires at +30d vs +120d)
    qty_before_batch = manager.items[batch_id]["quantity"]
    qty_before_rice = manager.items[rice_id]["quantity"]
    consumed = await hass.services.async_call(
        DOMAIN,
        "consume_item",
        {"barcode": RICE_ALT, "amount": 1},
        blocking=True,
        return_response=True,
    )
    assert consumed["item_id"] == batch_id
    assert consumed["quantity"] == qty_before_batch - 1
    assert manager.items[rice_id]["quantity"] == qty_before_rice

    # Also test consuming by the primary barcode when both batches share it
    await _ws(
        client,
        {"type": "prep_assistent/item/update", "item_id": batch_id, "barcodes": [RICE, RICE_ALT]},
    )
    consumed_primary = await hass.services.async_call(
        DOMAIN,
        "consume_item",
        {"barcode": RICE, "amount": 1},
        blocking=True,
        return_response=True,
    )
    assert consumed_primary["item_id"] == batch_id

    # Clearing barcodes via empty list clears both fields
    cleared = await _ws(
        client,
        {"type": "prep_assistent/item/update", "item_id": batch_id, "barcodes": []},
    )
    assert (cleared["barcodes"], cleared["barcode"]) == ([], None)

    # Creating via add_item service with barcodes works
    svc_item_id = await _add(
        hass, name="Beans", unit="cans", quantity=1, barcodes=[UPC_A, f" {RICE_ALT} "]
    )
    assert manager.items[svc_item_id]["barcodes"] == [UPC_A_EAN13, RICE_ALT]
    assert manager.items[svc_item_id]["barcode"] == UPC_A_EAN13


# ------------------------------------ cross-batch target & shopping list


async def test_cross_batch_aggregation_single_and_duplicate_targets(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_ws_client: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    client = await hass_ws_client(hass)
    b1 = await _add(
        hass, name="Rice", unit="kg", quantity=2, target_quantity=5, expiry_date=_iso(120)
    )
    freezer.tick(timedelta(seconds=1))
    b2 = await _add(
        hass, name="  rice  ", unit="kg", quantity=1, expiry_date=_iso(60)
    )
    await hass.async_block_till_done()

    items = {i["id"]: i for i in (await _ws(client, {"type": "prep_assistent/data"}))["items"]}
    assert (
        items[b1]["group_quantity"],
        items[b1]["group_target_quantity"],
        items[b1]["group_missing"],
        items[b1]["batch_count"],
        items[b1]["is_primary_batch"],
        items[b1]["missing"],
    ) == (3, 5, 2, 2, True, 2)
    assert (
        items[b2]["group_quantity"],
        items[b2]["group_target_quantity"],
        items[b2]["group_missing"],
        items[b2]["batch_count"],
        items[b2]["is_primary_batch"],
        items[b2]["missing"],
    ) == (3, 5, 2, 2, False, 0)

    missing_sensor = hass.states.get(MISSING_SENSOR)
    assert missing_sensor.state == "1"
    assert missing_sensor.attributes["items"][0]["missing"] == 2
    assert [i["summary"] for i in await _todo_items(hass)] == ["Rice (2 kg)"]

    # Duplicate target on batch 2 must still aggregate without double-counting
    await _ws(client, {"type": "prep_assistent/item/update", "item_id": b2, "target_quantity": 5})
    await hass.async_block_till_done()
    items = {i["id"]: i for i in (await _ws(client, {"type": "prep_assistent/data"}))["items"]}
    assert sum(1 for i in items.values() if i["is_primary_batch"]) == 1
    assert sum(i["missing"] for i in items.values()) == 2
    assert hass.states.get(MISSING_SENSOR).state == "1"
    assert [i["summary"] for i in await _todo_items(hass)] == ["Rice (2 kg)"]

    # consume_item still consumes earliest-expiring batch first (FEFO: b2 expires at +60d)
    consumed = await hass.services.async_call(
        DOMAIN, "consume_item", {"name": "rice", "amount": 1}, blocking=True, return_response=True
    )
    assert (consumed["item_id"], consumed["quantity"]) == (b2, 0)
    assert hass.data[DOMAIN].items[b1]["quantity"] == 2


async def test_cross_batch_expired_excluded_and_isolation(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client: Any
) -> None:
    client = await hass_ws_client(hass)
    other_list = await _ws(client, {"type": "prep_assistent/list/create", "name": "Cellar"})

    # Batch 1 expired (excluded from usable stock), batch 2 OK -> missing = 5 - 3 = 2
    b1 = await _add(
        hass,
        name="Rice",
        unit="kg",
        quantity=2,
        target_quantity=5,
        expiry_date=_iso(-5),
        shelf_life_days=365,
    )
    b2 = await _add(
        hass, name="Rice", unit="kg", quantity=3, expiry_date=_iso(100)
    )
    # Different list must NOT aggregate
    other_batch = await _add(
        hass, list=other_list["id"], name="Rice", unit="kg", quantity=1
    )
    # Different unit must NOT aggregate
    grams_batch = await _add(
        hass, name="Rice", unit="g", quantity=500, target_quantity=1000
    )
    await hass.async_block_till_done()

    items = {i["id"]: i for i in (await _ws(client, {"type": "prep_assistent/data"}))["items"]}
    assert (items[b1]["group_quantity"], items[b1]["group_missing"], items[b1]["missing"]) == (
        3,
        2,
        2,
    )
    assert (items[b2]["group_quantity"], items[b2]["missing"]) == (3, 0)
    assert (items[other_batch]["batch_count"], items[other_batch]["group_quantity"]) == (1, 1)
    assert (items[grams_batch]["batch_count"], items[grams_batch]["missing"]) == (1, 500)

    # Buying the expired primary batch replaces its qty with only the needed 2 (total = 5)
    await hass.services.async_call(
        "todo",
        "update_item",
        {"item": b1, "status": "completed"},
        target={"entity_id": TODO},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.data[DOMAIN].items[b1]["quantity"] == 2
    assert hass.data[DOMAIN].items[b2]["quantity"] == 3
    assert hass.data[DOMAIN].items[b1]["expiry_date"] == _iso(365)


async def test_opened_batch_does_not_trigger_missing_until_expired(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_ws_client: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    client = await hass_ws_client(hass)
    milk = await _add(
        hass,
        name="UHT milk",
        unit="l",
        quantity=6,
        target_quantity=6,
        expiry_date=_iso(90),
        opened_shelf_life_days=3,
    )
    opened = await _ws(client, {"type": "prep_assistent/item/open", "item_id": milk})
    await hass.async_block_till_done()

    items = {i["id"]: i for i in (await _ws(client, {"type": "prep_assistent/data"}))["items"]}
    assert items[milk]["group_quantity"] == 6
    assert items[milk]["group_missing"] == 0
    assert items[opened["id"]]["status"] == "expiring"
    assert hass.states.get(MISSING_SENSOR).state == "0"
    assert await _todo_items(hass) == []

    # Advance past opened_shelf_life_days (3 days) so the opened batch expires
    freezer.move_to(dt_util.as_utc(dt_util.parse_datetime("2026-10-25 07:00:00+01:00")))
    await hass.services.async_call(DOMAIN, "check_expiry", {}, blocking=True)
    await hass.async_block_till_done()

    items = {i["id"]: i for i in (await _ws(client, {"type": "prep_assistent/data"}))["items"]}
    assert items[opened["id"]]["status"] == "expired"
    assert items[milk]["group_quantity"] == 5
    assert items[milk]["missing"] == 1
    assert hass.states.get(MISSING_SENSOR).state == "1"
    assert [i["summary"] for i in await _todo_items(hass)] == ["UHT milk (1 l)"]


async def test_todo_mark_bought_and_clear_need_across_batches(
    hass: HomeAssistant, entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    manager = hass.data[DOMAIN]
    b1 = await _add(
        hass, name="Rice", unit="kg", quantity=2, target_quantity=5, expiry_date=_iso(120)
    )
    freezer.tick(timedelta(seconds=1))
    b2 = await _add(
        hass, name="rice", unit="kg", quantity=1, target_quantity=5, expiry_date=_iso(180)
    )
    await hass.async_block_till_done()

    todo_items = await _todo_items(hass)
    assert [(i["uid"], i["summary"]) for i in todo_items] == [(b1, "Rice (2 kg)")]

    # Checking off tops up primary batch from 2 -> 4 so total is 5 (no overbuying)
    await hass.services.async_call(
        "todo",
        "update_item",
        {"item": b1, "status": "completed"},
        target={"entity_id": TODO},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert manager.items[b1]["quantity"] == 4
    assert manager.items[b2]["quantity"] == 1
    assert await _todo_items(hass) == []

    # Lower both batches' stock so a shortfall returns, then remove from todo to clear need
    await hass.services.async_call(
        DOMAIN, "consume_item", {"item_id": b1, "amount": 2}, blocking=True
    )
    await hass.async_block_till_done()
    assert [i["summary"] for i in await _todo_items(hass)] == ["Rice (2 kg)"]

    await hass.services.async_call(
        "todo",
        "remove_item",
        {"item": b1},
        target={"entity_id": TODO},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert manager.items[b1]["target_quantity"] == 3
    assert manager.items[b2]["target_quantity"] is None
    assert await _todo_items(hass) == []


# ------------------------------------------- external todo sync & options


async def test_options_flow_external_todo_fields(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client: Any
) -> None:
    _register_mock_todo(hass, {EXTERNAL_TODO: []})
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["type"] == "form"
    schema = flow["data_schema"].schema

    entity_selector = next(
        val for key, val in schema.items() if str(key) == CONF_EXTERNAL_TODO_ENTITY
    )
    assert isinstance(entity_selector, selector.EntitySelector)
    assert entity_selector.config["domain"] == ["todo"]
    assert TODO in entity_selector.config["exclude_entities"]

    auto_sync_selector = next(
        val for key, val in schema.items() if str(key) == CONF_EXTERNAL_TODO_AUTO_SYNC
    )
    assert isinstance(auto_sync_selector, selector.BooleanSelector)

    saved = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {
            "warning_days": 30,
            "notify_time": "08:00:00",
            "persistent_notification": True,
            "household_persons": 2,
            "kcal_per_day": 2200,
            "water_per_day": 2.0,
            CONF_EXTERNAL_TODO_ENTITY: EXTERNAL_TODO,
            CONF_EXTERNAL_TODO_AUTO_SYNC: True,
        },
    )
    assert saved["type"] == "create_entry"
    assert saved["data"][CONF_EXTERNAL_TODO_ENTITY] == EXTERNAL_TODO
    assert saved["data"][CONF_EXTERNAL_TODO_AUTO_SYNC] is True
    await hass.async_block_till_done()

    client = await hass_ws_client(hass)
    settings = (await _ws(client, {"type": "prep_assistent/data"}))["settings"]
    assert settings[CONF_EXTERNAL_TODO_ENTITY] == EXTERNAL_TODO
    assert settings[CONF_EXTERNAL_TODO_AUTO_SYNC] is True

    # Clearing optional entity normalizes to None
    flow2 = await hass.config_entries.options.async_init(entry.entry_id)
    saved2 = await hass.config_entries.options.async_configure(
        flow2["flow_id"],
        {
            "warning_days": 30,
            "notify_time": "08:00:00",
            "persistent_notification": True,
            "household_persons": 2,
            "kcal_per_day": 2200,
            "water_per_day": 2.0,
            CONF_EXTERNAL_TODO_AUTO_SYNC: DEFAULT_EXTERNAL_TODO_AUTO_SYNC,
        },
    )
    assert saved2["data"][CONF_EXTERNAL_TODO_ENTITY] is None
    assert saved2["data"][CONF_EXTERNAL_TODO_AUTO_SYNC] is False


async def test_sync_shopping_list_dedup_and_description_feature(
    hass: HomeAssistant, frozen_berlin: FrozenDateTimeFactory, hass_ws_client: Any
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            "warning_days": 30,
            "notify_time": "08:00:00",
            CONF_EXTERNAL_TODO_ENTITY: EXTERNAL_TODO,
            CONF_EXTERNAL_TODO_AUTO_SYNC: False,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    get_calls, add_calls = _register_mock_todo(
        hass,
        {
            EXTERNAL_TODO: [
                {"uid": "e1", "summary": "pasta (2 kg)", "status": "needs_action"},
                {"uid": "e2", "summary": "BEANS", "status": "needs_action"},
                {"uid": "e3", "summary": "Rice (1 kg)", "status": "needs_action"},
            ],
            SECOND_EXTERNAL_TODO: [],
        },
        features={
            EXTERNAL_TODO: int(
                TodoListEntityFeature.CREATE_TODO_ITEM
                | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
            ),
            SECOND_EXTERNAL_TODO: int(TodoListEntityFeature.CREATE_TODO_ITEM),
        },
    )

    await _add(hass, name="Pasta", unit="kg", quantity=0, target_quantity=2)
    await _add(hass, name="Beans", unit="cans", quantity=0, target_quantity=3)
    await _add(hass, name="Rice", unit="kg", quantity=0, target_quantity=2)
    await _add(
        hass, name="Water", unit="l", quantity=0, target_quantity=6, location="Cellar"
    )
    await hass.async_block_till_done()

    # Auto-sync is off, so nothing has been pushed yet
    assert add_calls == []

    # Service sync skips exact, plain, and different-qty case-insensitive duplicates
    res = await hass.services.async_call(
        DOMAIN, "sync_shopping_list", {}, blocking=True, return_response=True
    )
    assert res == {
        "entity_id": EXTERNAL_TODO,
        "added": 1,
        "skipped": 3,
        "items": ["Water (6 l)"],
    }
    assert len(get_calls) == 1
    assert len(add_calls) == 1
    assert add_calls[0]["item"] == "Water (6 l)"
    assert add_calls[0]["description"] == "Pantry · Cellar"

    # Second WS sync finds all 4 already present
    client = await hass_ws_client(hass)
    ws_res = await _ws(client, {"type": "prep_assistent/shopping_list/sync"})
    assert ws_res == {
        "entity_id": EXTERNAL_TODO,
        "added": 0,
        "skipped": 4,
        "items": [],
    }

    # Target without SET_DESCRIPTION_ON_ITEM must not receive description kwarg
    add_calls.clear()
    ws_second = await _ws(
        client,
        {"type": "prep_assistent/shopping_list/sync", "entity_id": SECOND_EXTERNAL_TODO},
    )
    assert ws_second["entity_id"] == SECOND_EXTERNAL_TODO
    assert ws_second["added"] == 4
    assert ws_second["skipped"] == 0
    assert all("description" not in call for call in add_calls)


async def test_sync_shopping_list_errors(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client: Any
) -> None:
    client = await hass_ws_client(hass)

    # No external todo configured
    err = await _ws_error(client, {"type": "prep_assistent/shopping_list/sync"})
    assert err["translation_key"] == "no_external_todo"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "sync_shopping_list", {}, blocking=True)

    # Invalid entity domain
    err = await _ws_error(
        client, {"type": "prep_assistent/shopping_list/sync", "entity_id": "sensor.not_a_todo"}
    )
    assert err["translation_key"] == "invalid_external_todo"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "sync_shopping_list", {"entity_id": "sensor.not_a_todo"}, blocking=True
        )

    # Self-sync to PrepAssistent's own shopping list
    err = await _ws_error(
        client, {"type": "prep_assistent/shopping_list/sync", "entity_id": TODO}
    )
    assert err["translation_key"] == "external_todo_self"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "sync_shopping_list", {"entity_id": TODO}, blocking=True
        )


async def test_auto_sync_triggers_on_stock_changes_without_duplicates(
    hass: HomeAssistant, frozen_berlin: FrozenDateTimeFactory
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            "warning_days": 30,
            "notify_time": "08:00:00",
            CONF_EXTERNAL_TODO_ENTITY: EXTERNAL_TODO,
            CONF_EXTERNAL_TODO_AUTO_SYNC: True,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    get_calls, add_calls = _register_mock_todo(hass, {EXTERNAL_TODO: []})

    await _add(hass, name="Rice", unit="kg", quantity=0, target_quantity=2)
    await hass.async_block_till_done()
    # Debounced: nothing pushed before AUTO_SYNC_DELAY elapses
    assert add_calls == []

    frozen_berlin.tick(timedelta(seconds=AUTO_SYNC_DELAY + 0.5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [c["item"] for c in add_calls] == ["Rice (2 kg)"]
    assert len(get_calls) == 1

    # Two rapid stock changes coalesce into a single sync (and don't duplicate Rice)
    await _add(hass, name="Flour", unit="kg", quantity=0, target_quantity=1)
    await _add(hass, name="Salt", unit="kg", quantity=0, target_quantity=1)
    await hass.async_block_till_done()
    assert [c["item"] for c in add_calls] == ["Rice (2 kg)"]

    frozen_berlin.tick(timedelta(seconds=AUTO_SYNC_DELAY + 0.5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(get_calls) == 2
    assert [c["item"] for c in add_calls] == ["Rice (2 kg)", "Flour (1 kg)", "Salt (1 kg)"]


# ------------------------------------------- unknown-barcode linking & batches


async def test_unknown_barcode_linking_and_smart_expiry_batches(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_ws_client: Any,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Link an unknown barcode (e.g. Wasa Husman) to an existing item group with smart batching."""
    wasa_code = "7300400481588"
    other_brand_code = "5701234567892"
    wasa_product = {
        "product_name": "Husman",
        "brands": "Wasa",
        "quantity": "260 g",
        "categories_tags": ["en:crispbreads"],
    }
    _mock_off(aioclient_mock, wasa_code, wasa_product)
    _mock_off(aioclient_mock, other_brand_code, None)

    manager = hass.data[DOMAIN]
    client = await hass_ws_client(hass)

    # 1. Start with an empty template placeholder (qty=0, target=8)
    placeholder_id = await _add(
        hass, name="Knækbrød", unit="pack", quantity=0, target_quantity=8
    )

    # Unknown lookup doesn't match "Husman" -> empty suggestions, still linkable via picker
    lookup1 = await _ws(
        client, {"type": "prep_assistent/barcode/lookup", "barcode": wasa_code, "language": "da"}
    )
    assert lookup1["items"] == []

    # Link unknown barcode to empty placeholder -> populates in place, keeps target_quantity
    res1 = await _ws(
        client,
        {
            "type": "prep_assistent/barcode/add",
            "barcode": wasa_code,
            "item_id": placeholder_id,
            "packs": 2,
            "expiry_date": _iso(180),
        },
    )
    assert res1["new_batch"] is False
    assert res1["item"]["id"] == placeholder_id
    p = manager.items[placeholder_id]
    assert (p["quantity"], p["target_quantity"], p["expiry_date"]) == (2, 8, _iso(180))
    assert (p["barcodes"], p["barcode"]) == ([wasa_code], wasa_code)

    # 2. Link a SECOND unknown brand barcode with a DIFFERENT expiry date -> creates split batch
    res2 = await _ws(
        client,
        {
            "type": "prep_assistent/barcode/add",
            "barcode": other_brand_code,
            "item_id": placeholder_id,
            "packs": 3,
            "expiry_date": _iso(240),
        },
    )
    assert res2["new_batch"] is True
    split_id = res2["item"]["id"]
    assert split_id != placeholder_id
    s = manager.items[split_id]
    # Split batch must keep target_quantity=None and share the group's barcodes (independent list)
    assert (s["quantity"], s["target_quantity"], s["expiry_date"]) == (3, None, _iso(240))
    assert s["barcodes"] == [wasa_code, other_brand_code]
    assert manager.items[placeholder_id]["barcodes"] == [wasa_code, other_brand_code]
    assert s["barcodes"] is not manager.items[placeholder_id]["barcodes"]

    # Cross-batch target aggregation: 2 + 3 = 5 in stock, target 8 -> missing 3 (no double-count)
    data = {i["id"]: i for i in (await _ws(client, {"type": "prep_assistent/data"}))["items"]}
    assert data[placeholder_id]["group_quantity"] == 5
    assert data[placeholder_id]["group_target_quantity"] == 8
    assert data[placeholder_id]["missing"] == 3
    assert data[split_id]["missing"] == 0

    # 3. Link with MATCHING expiry date of sibling batch (even when targeting placeholder_id!)
    third_code = "5709876543211"
    _mock_off(aioclient_mock, third_code, None)
    res3 = await _ws(
        client,
        {
            "type": "prep_assistent/barcode/add",
            "barcode": third_code,
            "item_id": placeholder_id,
            "packs": 1,
            "expiry_date": _iso(240),  # matches split_id, NOT placeholder_id
        },
    )
    assert res3["new_batch"] is False
    assert res3["item"]["id"] == split_id
    assert manager.items[split_id]["quantity"] == 4
    assert manager.items[placeholder_id]["quantity"] == 2
    assert len(manager.items) == 2  # no duplicate batch created
    # New barcode propagated to ALL sibling batches in the group
    expected_codes = [wasa_code, other_brand_code, third_code]
    assert manager.items[placeholder_id]["barcodes"] == expected_codes
    assert manager.items[split_id]["barcodes"] == expected_codes

    # 4. Subsequent scan/lookup & services immediately resolve the newly linked barcodes
    lookup_after = await _ws(
        client, {"type": "prep_assistent/barcode/lookup", "barcode": other_brand_code, "online": False}
    )
    assert lookup_after["source"] == "stock"
    assert {i["id"] for i in lookup_after["items"]} == {placeholder_id, split_id}

    consumed = await hass.services.async_call(
        DOMAIN,
        "consume_item",
        {"barcode": third_code, "amount": 1},
        blocking=True,
        return_response=True,
    )
    # FEFO: placeholder_id (+180d) consumed before split_id (+240d)
    assert consumed["item_id"] == placeholder_id
    assert consumed["quantity"] == 1


async def test_suggestions_deduplicate_logical_groups_and_exclude_linked_siblings(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_ws_client: Any,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Suggestions return at most one entry per logical group and skip groups with the barcode."""
    _mock_off(aioclient_mock, RICE, RICE_PRODUCT)
    _mock_off(aioclient_mock, RICE_ALT, RICE_PRODUCT)
    manager = hass.data[DOMAIN]
    client = await hass_ws_client(hass)

    b1 = await _add(
        hass,
        name="Long grain rice",
        unit="kg",
        quantity=1,
        target_quantity=5,
        expiry_date=_iso(90),
    )
    b2 = await _add(
        hass,
        name="long  grain rice",
        unit="KG",
        quantity=2,
        expiry_date=_iso(180),
        barcodes=[RICE_ALT],
    )
    assert b1 != b2

    # Different barcode -> only ONE suggestion (primary batch b1) for the two-batch group
    res = await _ws(
        client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE, "language": "en"}
    )
    assert [i["id"] for i in res["suggestions"]] == [b1]

    # Once RICE is linked on b1, it propagates to b2; lookup hits stock (no suggestions)
    await _ws(
        client,
        {"type": "prep_assistent/barcode/add", "barcode": RICE, "item_id": b1, "packs": 1, "expiry_date": _iso(90)},
    )
    assert manager.items[b2]["barcodes"] == [RICE_ALT, RICE]

    res_linked = await _ws(
        client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE, "online": False}
    )
    assert res_linked["source"] == "stock"
    assert res_linked["suggestions"] == []

    # Direct _suggestions check when only a sibling carries the barcode skips the entire group
    product = manager.products.product(RICE_ALT)
    assert manager._suggestions(product, RICE_ALT) == []


# ----------------------------------------- security, sync & storage hardening


async def test_product_catalog_security_and_caching(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hass_ws_client: Any,
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """URL encoding, HTTPS image filter, body/JSON limits, language refresh, priority errors, LRU & unlearn."""
    manager = hass.data[DOMAIN]

    # 1. Special characters in barcode are percent-encoded (no traversal/query/fragment injection)
    evil = "../../cgi/search.pl?foo=1#frag"
    encoded = "..%2F..%2Fcgi%2Fsearch.pl%3Ffoo%3D1%23frag"
    for url in (OFF, *OTHERS):
        aioclient_mock.get(url.format(encoded), status=404, json={"status": 0})
    assert await manager.products._async_fetch(evil, "en") is None
    assert len(aioclient_mock.mock_calls) == 4
    for call in aioclient_mock.mock_calls:
        req_url = call[1]
        assert "%2F" in req_url.raw_path
        assert "%3F" in req_url.raw_path
        assert "%23" in req_url.raw_path
        assert "/cgi/" not in req_url.raw_path
        assert dict(req_url.query) == {"lc": "en"}
        assert req_url.fragment == ""

    # 2. Non-HTTPS image URLs stripped; HTTPS preserved
    for bad_img in ("javascript:alert(1)", "http://example.com/a.jpg", "data:image/png;base64,xx"):
        parsed = products_mod.parse_product(
            {"product_name": "X", "image_front_small_url": bad_img}, "openfoodfacts", "lebensmittel", "en"
        )
        assert parsed["image_url"] is None
    good = products_mod.parse_product(
        {"product_name": "X", "image_front_small_url": "https://images.openfoodfacts.org/x.jpg"},
        "openfoodfacts",
        "lebensmittel",
        "en",
    )
    assert good["image_url"] == "https://images.openfoodfacts.org/x.jpg"

    # 3. Malformed JSON, non-dict JSON, oversized Content-Length & oversized body fail without caching
    aioclient_mock.clear_requests()
    bad_codes = [
        ("5000000000018", {"text": "{not json"}),
        ("5000000000025", {"json": ["not", "a", "dict"]}),
        ("5000000000032", {"text": "{}", "headers": {"Content-Length": str(products_mod.MAX_RESPONSE_BYTES + 1)}}),
        ("5000000000049", {"text": "x" * (products_mod.MAX_RESPONSE_BYTES + 10)}),
    ]
    for code, kwargs in bad_codes:
        aioclient_mock.get(OFF.format(code), status=200, **kwargs)
        for url in OTHERS:
            aioclient_mock.get(url.format(code), status=404, json={"status": 0})
        res = await manager.products.async_lookup(code, "en", dt_util.utcnow())
        assert res["offline"] is True
        assert code not in manager.products.entries

    # 4. Higher-priority DB error prevents caching lower-priority DB stub
    prio_code = "5000000000056"
    aioclient_mock.get(OFF.format(prio_code), status=500, text="error")
    aioclient_mock.get(OTHERS[0].format(prio_code), status=404, json={"status": 0})
    aioclient_mock.get(OTHERS[1].format(prio_code), status=404, json={"status": 0})
    aioclient_mock.get(
        OTHERS[2].format(prio_code),
        json={"status": 1, "product": {"product_name": "Lower Priority Stub"}},
    )
    prio_res = await manager.products.async_lookup(prio_code, "en", dt_util.utcnow())
    assert prio_res["offline"] is True
    assert prio_code not in manager.products.entries

    # 5. Explicit language switch refreshes cached product; omitted language reuses cache
    aioclient_mock.clear_requests()
    _mock_off(aioclient_mock, RICE, RICE_PRODUCT)
    client = await hass_ws_client(hass)
    await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE, "language": "de"})
    assert aioclient_mock.call_count == 4
    await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE})
    assert aioclient_mock.call_count == 4
    await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE, "language": "da"})
    assert aioclient_mock.call_count == 8

    # 6. Global LRU cap bounds total catalog size including learned entries, protecting active codes
    monkeypatch.setattr(products_mod, "MAX_CATALOG_ENTRIES", 3)
    manager.products.entries.clear()
    base_ts = dt_util.utcnow()
    manager.products.entries["unlearned_old"] = {
        "product": dict(products_mod.EMPTY_PRODUCT, name="Old"),
        "fetched_at": (base_ts - timedelta(days=5)).isoformat(),
        "last_used_at": (base_ts - timedelta(days=5)).isoformat(),
    }
    manager.products.entries["learned_protected"] = {
        "learned": {"name": "Keep Me"},
        "last_used_at": (base_ts - timedelta(days=4)).isoformat(),
    }
    manager.products.entries["learned_old"] = {
        "learned": {"name": "Evict Me"},
        "last_used_at": (base_ts - timedelta(days=3)).isoformat(),
    }
    manager.products.learn(
        "learned_new",
        {"name": "New Item"},
        protected_codes={"learned_protected"},
    )
    assert len(manager.products.entries) == 3
    assert "unlearned_old" not in manager.products.entries
    assert "learned_protected" in manager.products.entries
    assert "learned_new" in manager.products.entries

    # 7. Explicit barcode removal unlearns when unused, keeps when sibling uses it, delete retains learned
    list_id = next(iter(manager.lists))
    i1 = manager.create_item(
        list_id, {"name": "Pasta", "unit": "kg", "quantity": 1, "barcodes": [RICE, RICE_ALT]}
    )
    i2 = manager.create_item(
        list_id, {"name": "Pasta", "unit": "kg", "quantity": 1, "barcodes": [RICE]}
    )
    assert manager.products.entries[RICE]["learned"]["name"] == "Pasta"
    assert manager.products.entries[RICE_ALT]["learned"]["name"] == "Pasta"

    # Removing RICE_ALT (not on i2) clears learned; removing RICE (still on i2) retains learned
    manager.update_item(i1["id"], {"barcodes": []})
    assert "learned" not in manager.products.entries.get(RICE_ALT, {})
    assert manager.products.entries[RICE]["learned"]["name"] == "Pasta"

    # Deleting i2 retains learned data for future scans
    manager.delete_item(i2["id"])
    assert manager.products.entries[RICE]["learned"]["name"] == "Pasta"


async def test_auth_gating_and_context_forwarding(
    hass: HomeAssistant,
    frozen_berlin: FrozenDateTimeFactory,
    hass_ws_client: Any,
    hass_admin_user: MockUser,
    hass_read_only_user: MockUser,
    hass_read_only_access_token: str,
) -> None:
    """Admin-only gates block non-admin users on reload/override while allowing defaults & automations."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            "warning_days": 30,
            "notify_time": "08:00:00",
            CONF_EXTERNAL_TODO_ENTITY: EXTERNAL_TODO,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Register mock todo services that capture call.context.user_id
    contexts: list[str | None] = []
    for ent in (EXTERNAL_TODO, SECOND_EXTERNAL_TODO):
        hass.states.async_set(
            ent,
            "0",
            {"supported_features": int(TodoListEntityFeature.CREATE_TODO_ITEM)},
        )

    async def handle_get(call: ServiceCall) -> ServiceResponse:
        contexts.append(call.context.user_id)
        target = call.data["entity_id"]
        target_id = target[0] if isinstance(target, list) else target
        return {target_id: {"items": []}}

    async def handle_add(call: ServiceCall) -> None:
        contexts.append(call.context.user_id)

    hass.services.async_register(
        "todo", "get_items", handle_get, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register("todo", "add_item", handle_add)

    await _add(hass, name="Rice", unit="kg", quantity=0, target_quantity=2)

    ro_client = await hass_ws_client(hass, hass_read_only_access_token)
    admin_client = await hass_ws_client(hass)

    # Non-admin WS blocked from templates/reload and non-default sync override
    err_reload = await _ws_error(ro_client, {"type": "prep_assistent/templates/reload"})
    assert err_reload["code"] == "unauthorized"

    err_override = await _ws_error(
        ro_client,
        {"type": "prep_assistent/shopping_list/sync", "entity_id": SECOND_EXTERNAL_TODO},
    )
    assert err_override["code"] == "unauthorized"
    assert err_override["translation_key"] == "admin_required"

    # Non-admin WS allowed to sync default configured entity (and forwards user_id)
    contexts.clear()
    res_default = await _ws(ro_client, {"type": "prep_assistent/shopping_list/sync"})
    assert res_default["entity_id"] == EXTERNAL_TODO
    assert res_default["added"] == 1
    assert contexts == [hass_read_only_user.id, hass_read_only_user.id]

    # Non-admin WS allowed when explicitly passing the already-configured entity
    res_same = await _ws(
        ro_client, {"type": "prep_assistent/shopping_list/sync", "entity_id": EXTERNAL_TODO}
    )
    assert res_same["entity_id"] == EXTERNAL_TODO

    # Non-admin service calls blocked on reload_templates and non-default sync override
    ro_ctx = Context(user_id=hass_read_only_user.id)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "reload_templates", {}, blocking=True, context=ro_ctx
        )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "sync_shopping_list",
            {"entity_id": SECOND_EXTERNAL_TODO},
            blocking=True,
            context=ro_ctx,
        )

    # Admin user and automation (user_id=None) succeed on both
    for ctx in (Context(user_id=hass_admin_user.id), Context()):
        await hass.services.async_call(DOMAIN, "reload_templates", {}, blocking=True, context=ctx)
        await hass.services.async_call(
            DOMAIN,
            "sync_shopping_list",
            {"entity_id": SECOND_EXTERNAL_TODO},
            blocking=True,
            context=ctx,
        )
    await _ws(admin_client, {"type": "prep_assistent/templates/reload"})


async def test_input_validation_i18n_and_yaml_safety(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client: Any
) -> None:
    """Finite float guards, bounded ints/lengths, datetime iso_date, i18n safety."""
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(vol.Invalid):
            schemas.QUANTITY(bad)
        with pytest.raises(vol.Invalid):
            schemas.DELTA(bad)
        with pytest.raises(vol.Invalid):
            schemas.PACKS(bad)

    # Bounded shelf life & barcodes list
    with pytest.raises(vol.Invalid):
        schemas.OPTIONAL_DAYS(36501)
    assert schemas.OPTIONAL_DAYS(36500) == 36500
    assert schemas.iso_date(datetime(2026, 10, 20, 12, 0)) == "2026-10-20"
    too_many = [f"400000000{i:04d}" for i in range(51)]
    with pytest.raises(vol.Invalid):
        schemas.barcode_list(too_many)

    # Template parser rejects non-finite numbers and out-of-range defaults
    with pytest.raises(TemplateError):
        parse_template(
            {"name": "Bad", "items": [{"name": "Water", "fixed": float("inf")}]}, "user", "bad"
        )
    with pytest.raises(TemplateError):
        parse_template(
            {"name": "Bad", "items": [{"name": "Water", "per_person": float("nan")}]}, "user", "bad"
        )
    with pytest.raises(TemplateError):
        parse_template({"name": "Bad", "default_persons": 101, "items": []}, "user", "bad")
    with pytest.raises(TemplateError):
        parse_template({"name": "Bad", "default_days": 0, "items": []}, "user", "bad")

    # WS list description > 500 chars rejected
    client = await hass_ws_client(hass)
    err = await _ws_error(
        client,
        {"type": "prep_assistent/list/create", "name": "Too long", "description": "x" * 501},
    )
    assert err["code"] == "invalid_format"

    # i18n guards: non-finite plural count and single-pass placeholder substitution
    assert plural_category("ru", float("nan")) == "other"
    assert plural_category("en", float("inf")) == "other"
    assert _format("{a} {b}", {"a": "{b}", "b": "VAL"}) == "{b} VAL"


async def test_external_sync_edge_cases_and_options_validation(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Disambiguation, large/paren units, upfront/mid-sync failures, race guard & options flow."""
    manager = hass.data[DOMAIN]
    pantry_id = manager.default_list()["id"]
    car_id = manager.create_list("Car", "")["id"]

    # Cross-list duplicate names ("Water" in Pantry & Car) and same-list different units
    await _add(hass, name="Water", list=pantry_id, unit="l", quantity=0, target_quantity=10)
    await _add(hass, name="Water", list=car_id, unit="l", quantity=0, target_quantity=3)
    await _add(hass, name="Water", list=pantry_id, unit="pcs", quantity=0, target_quantity=2)
    # Parenthetical unit and large quantity
    await _add(hass, name="Beans", list=pantry_id, unit="can (400g)", quantity=0, target_quantity=4)
    await _add(hass, name="Matches", list=pantry_id, unit="pcs", quantity=0, target_quantity=1_000_000)

    assert shopping_summary({"name": "Matches", "missing": 1_000_000, "unit": "pcs"}) == "Matches (1000000 pcs)"
    assert "beans" in todo_match_keys("Beans (4 can (400g))")

    _, add_calls = _register_mock_todo(hass, {EXTERNAL_TODO: []})

    res = await manager.async_sync_shopping_list(EXTERNAL_TODO)
    # Clean sync preserves exact 4-key response contract
    assert set(res.keys()) == {"entity_id", "added", "skipped", "items"}
    assert res["added"] == 5
    assert res["skipped"] == 0
    assert "Water – Pantry (10 l)" in res["items"]
    assert "Water – Car (3 l)" in res["items"]
    assert "Water – Pantry (2 pcs)" in res["items"]
    assert "Beans (4 can (400g))" in res["items"]
    assert "Matches (1000000 pcs)" in res["items"]

    # Second sync skips all 5 cleanly
    res2 = await manager.async_sync_shopping_list(EXTERNAL_TODO)
    assert res2 == {"entity_id": EXTERNAL_TODO, "added": 0, "skipped": 5, "items": []}

    # Upfront target validation: missing, unavailable, unknown, read-only
    for bad_target in ("todo.does_not_exist", "todo.unavail", "todo.unknown", "todo.readonly"):
        if bad_target == "todo.unavail":
            hass.states.async_set(bad_target, "unavailable", {"supported_features": 1})
        elif bad_target == "todo.unknown":
            hass.states.async_set(bad_target, "unknown", {"supported_features": 1})
        elif bad_target == "todo.readonly":
            hass.states.async_set(bad_target, "0", {"supported_features": 0})
        with pytest.raises(PrepError) as exc:
            await manager.async_sync_shopping_list(bad_target)
        assert exc.value.key == "invalid_external_todo"

    # Mid-sync failure (HomeAssistantError) and mid-sync unavailable drop return partial result
    hass.states.async_set(
        SECOND_EXTERNAL_TODO,
        "0",
        {"supported_features": int(TodoListEntityFeature.CREATE_TODO_ITEM)},
    )
    add_attempts = 0

    async def flaky_get(call: ServiceCall) -> ServiceResponse:
        return {SECOND_EXTERNAL_TODO: {"items": []}}

    async def flaky_add(call: ServiceCall) -> None:
        nonlocal add_attempts
        add_attempts += 1
        if add_attempts == 2:
            raise HomeAssistantError("boom")
        if add_attempts == 3:
            hass.states.async_set(SECOND_EXTERNAL_TODO, "unavailable", {"supported_features": 1})

    hass.services.async_register(
        "todo", "get_items", flaky_get, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register("todo", "add_item", flaky_add)
    partial = await manager.async_sync_shopping_list(SECOND_EXTERNAL_TODO)
    assert partial["added"] == 2
    assert len(partial["failed"]) >= 2
    assert "error" in partial

    # Race condition: item bought while todo.get_items awaits is skipped
    rice_id = await _add(hass, name="Oats", list=pantry_id, unit="kg", quantity=0, target_quantity=2)
    pushed: list[str] = []

    async def racing_get(call: ServiceCall) -> ServiceResponse:
        manager.mark_bought([rice_id])
        return {EXTERNAL_TODO: {"items": []}}

    async def racing_add(call: ServiceCall) -> None:
        pushed.append(call.data["item"])

    hass.states.async_set(
        EXTERNAL_TODO, "0", {"supported_features": int(TodoListEntityFeature.CREATE_TODO_ITEM)}
    )
    # Remove the other 5 items so only Oats is missing before the race
    for iid in [i for i in list(manager.items) if i != rice_id]:
        manager.delete_item(iid)
    hass.services.async_register(
        "todo", "get_items", racing_get, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register("todo", "add_item", racing_add)
    race_res = await manager.async_sync_shopping_list(EXTERNAL_TODO)
    assert race_res["added"] == 0
    assert pushed == []

    # Options flow server-side validation rejects self and non-todo entities
    flow = PrepOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    base_opts = {
        "warning_days": 30,
        "notify_time": "08:00:00",
        "persistent_notification": True,
        "household_persons": 2,
        "kcal_per_day": 2200,
        "water_per_day": 2.0,
        CONF_EXTERNAL_TODO_AUTO_SYNC: False,
    }
    res_self = await flow.async_step_init({**base_opts, CONF_EXTERNAL_TODO_ENTITY: TODO})
    assert res_self["type"] == "form"
    assert res_self["errors"][CONF_EXTERNAL_TODO_ENTITY] == "external_todo_self"

    res_bad = await flow.async_step_init(
        {**base_opts, CONF_EXTERNAL_TODO_ENTITY: "sensor.not_a_todo"}
    )
    assert res_bad["type"] == "form"
    assert res_bad["errors"][CONF_EXTERNAL_TODO_ENTITY] == "invalid_external_todo"


async def test_storage_durability_corruption_guard_migration_and_splits(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    frozen_berlin: FrozenDateTimeFactory,
) -> None:
    """Atomic writes, .corrupt.* guard, malformed record sanitization, rollback precedence & legacy splits."""
    # 1. Corrupt backup present + Store.async_load() returning None aborts setup
    storage_dir = Path(hass.config.path(".storage"))
    storage_dir.mkdir(parents=True, exist_ok=True)
    corrupt_file = storage_dir / f"{STORAGE_KEY}.corrupt.2026-10-20T00-00-00"
    corrupt_file.write_text("{broken", encoding="utf-8")
    try:
        corrupt_entry = MockConfigEntry(domain=DOMAIN, options={})
        corrupt_entry.add_to_hass(hass)
        with patch.object(Store, "async_load", return_value=None):
            assert not await hass.config_entries.async_setup(corrupt_entry.entry_id)
            await hass.async_block_till_done()
        assert corrupt_entry.state is ConfigEntryState.SETUP_ERROR
        await hass.config_entries.async_unload(corrupt_entry.entry_id)
        await hass.config_entries.async_remove(corrupt_entry.entry_id)
    finally:
        corrupt_file.unlink(missing_ok=True)

    # 2. Malformed records sanitize/quarantine safely + fork<->upstream rollback precedence
    hass_storage[DOMAIN] = {
        "version": 1,
        "key": DOMAIN,
        "data": {
            "lists": [
                {"id": "l1", "name": "Pantry", "description": "", "created_at": "2026-01-01T00:00:00+00:00"},
                {"bad": "list"},
            ],
            "items": [
                "not_a_dict",
                {"name": "Missing ID", "list_id": "l1"},
                _base_storage_item(
                    "i_malformed",
                    "Sanitized",
                    quantity=None,
                    target_quantity=-5,
                    expiry_date="not-a-date",
                    shelf_life_days=99999,
                    barcode="ALT-BÄR 1",
                ),
                _base_storage_item(
                    "i_rollback",
                    "Rollback",
                    barcode=RICE_ALT,
                    barcodes=[RICE, RICE_ALT],
                ),
            ],
            "categories": [],
        },
    }
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    manager = hass.data[DOMAIN]
    assert manager._store._atomic_writes is True
    assert set(manager.items.keys()) == {"i_malformed", "i_rollback"}

    sanitized = manager.items["i_malformed"]
    assert sanitized["quantity"] == 0.0
    assert sanitized["target_quantity"] is None
    assert sanitized["expiry_date"] is None
    assert sanitized["shelf_life_days"] is None
    assert sanitized["barcodes"] == ["ALT-BÄR 1"]

    rollback = manager.items["i_rollback"]
    assert rollback["barcode"] == RICE_ALT
    assert rollback["barcodes"][0] == RICE_ALT
    assert RICE in rollback["barcodes"]

    # Summary does not crash on sanitized items
    assert "stock" in manager.summary()

    # 3. Splitting legacy non-standard barcode in open_item and scan_add succeeds
    manager.update_item("i_malformed", {"quantity": 3.0, "expiry_date": _iso(60)})
    opened = manager.open_item("i_malformed")
    assert opened["opened_date"] == TODAY.isoformat()
    assert opened["barcodes"] == ["ALT-BÄR 1"]

    split_scan = manager.scan_add("ALT-BÄR 1", "i_malformed", packs=1, expiry_date=_iso(90))
    assert split_scan["new_batch"] is True
    assert split_scan["item"]["barcodes"] == ["ALT-BÄR 1"]

    # 4. scan_add without expiry on an opened batch creates a new unopened batch
    unopened = manager.scan_add("ALT-BÄR 1", opened["id"], packs=1, expiry_date=None)
    assert unopened["new_batch"] is True
    assert unopened["item"]["opened_date"] is None


async def test_toctou_optimistic_concurrency_and_summary_cache(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    frozen_berlin: FrozenDateTimeFactory,
    hass_ws_client: Any,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """TOCTOU re-check in async_add_barcode, expected_updated_at conflict, and summary() caching."""
    manager = hass.data[DOMAIN]
    list_id = next(iter(manager.lists))
    client = await hass_ws_client(hass)

    # 1. TOCTOU re-check: item created during awaited lookup is incremented instead of duplicated
    manager.products.entries[RICE] = {
        "learned": {"name": "Rice", "unit": "kg", "category": "lebensmittel"},
        "last_used_at": dt_util.utcnow().isoformat(),
    }

    async def slow_lookup(*args: Any, **kwargs: Any) -> dict[str, Any]:
        manager.create_item(
            list_id, {"name": "Rice", "unit": "kg", "quantity": 1, "barcodes": [RICE]}
        )
        return {
            "product": {"name": "Rice", "size": 2000, "size_unit": "g"},
            "offline": False,
        }

    with patch.object(manager.products, "async_lookup", side_effect=slow_lookup):
        res = await manager.async_add_barcode(RICE, packs=2)
    assert res["created"] is False
    assert res["known"] is True
    assert len(manager.items) == 1
    assert res["item"]["quantity"] == 3.0

    # Learned product pack_amount conversion when creating new item via async_add_barcode
    manager.delete_item(res["item"]["id"])
    manager.products.entries[RICE_ALT] = {
        "product": {**products_mod.EMPTY_PRODUCT, "name": "Rice 2kg", "size": 2000, "size_unit": "g"},
        "learned": {"name": "Rice", "unit": "kg", "category": "lebensmittel"},
        "fetched_at": dt_util.utcnow().isoformat(),
    }
    created_res = await manager.async_add_barcode(RICE_ALT, packs=2)
    assert created_res["created"] is True
    assert created_res["amount"] == 4.0
    assert created_res["item"]["quantity"] == 4.0

    # 2. Optimistic concurrency: stale expected_updated_at fails with item_conflict
    item_id = created_res["item"]["id"]
    current_ts = manager.items[item_id]["updated_at"]
    conflict = await _ws_error(
        client,
        {
            "type": "prep_assistent/item/update",
            "item_id": item_id,
            "quantity": 9,
            "expected_updated_at": "2020-01-01T00:00:00+00:00",
        },
    )
    assert conflict["translation_key"] == "item_conflict"

    ok = await _ws(
        client,
        {
            "type": "prep_assistent/item/update",
            "item_id": item_id,
            "quantity": 9,
            "expected_updated_at": current_ts,
        },
    )
    assert ok["quantity"] == 9.0

    # 3. summary() caches across calls, returns shallow copies, invalidates on mutation/options/date
    manager.update_item(item_id, {"expiry_date": _iso(31)})
    s1 = manager.summary()
    cache_ref = manager._summary_cache
    assert cache_ref is not None
    # Mutating returned list does not corrupt internal cache
    s1["stock"].clear()
    s2 = manager.summary()
    assert manager._summary_cache is cache_ref
    assert len(s2["stock"]) == 1
    assert s2["expiring"] == []

    # Invalidates on mutation (HA sensors synchronously repopulate cache at the new revision)
    manager.update_item(item_id, {"quantity": 5})
    assert manager._summary_cache is not cache_ref
    assert manager._summary_cache is None or manager._summary_cache[0] != cache_ref[0]
    s3 = manager.summary()
    assert s3["stock"][0]["quantity"] == 5

    # Invalidates on option change (warning_days 30 -> 40 makes +31d item expiring)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "warning_days": 40}
    )
    s4 = manager.summary()
    assert [i["id"] for i in s4["expiring"]] == [item_id]

    # Invalidates on date change (ticking +1 day moves +31d item inside 30d window if reset)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "warning_days": 30}
    )
    assert manager.summary()["expiring"] == []
    frozen_berlin.tick(timedelta(days=1))
    s5 = manager.summary()
    assert [i["id"] for i in s5["expiring"]] == [item_id]


