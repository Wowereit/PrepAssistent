"""Tests for multi-barcode support, cross-batch aggregation, and external todo sync."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.components.todo import TodoListEntityFeature
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from custom_components.prep_assistent.const import (
    CONF_EXTERNAL_TODO_AUTO_SYNC,
    CONF_EXTERNAL_TODO_ENTITY,
    DEFAULT_EXTERNAL_TODO_AUTO_SYNC,
    DOMAIN,
    SAVE_DELAY,
)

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

    _, add_calls = _register_mock_todo(hass, {EXTERNAL_TODO: []})

    await _add(hass, name="Rice", unit="kg", quantity=0, target_quantity=2)
    await hass.async_block_till_done()
    assert [c["item"] for c in add_calls] == ["Rice (2 kg)"]

    # Adding a second missing item syncs only the new item (no duplicate Rice)
    await _add(hass, name="Flour", unit="kg", quantity=0, target_quantity=1)
    await hass.async_block_till_done()
    assert [c["item"] for c in add_calls] == ["Rice (2 kg)", "Flour (1 kg)"]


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

