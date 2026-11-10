"""Tests für v0.4.0: Barcode-Scan, Produktdatenbanken, Cache und gelernte Angaben."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.prep_assistent.const import DOMAIN
from custom_components.prep_assistent.products import (
    matches,
    normalize_barcode,
    pack_amount,
    parse_product,
)

TODAY = date(2026, 10, 20)
RICE = "4006040002017"
WATER = "4008501011002"
OFF = "https://world.openfoodfacts.org/api/v2/product/{}.json"
OTHERS = (
    "https://world.openbeautyfacts.org/api/v2/product/{}.json",
    "https://world.openpetfoodfacts.org/api/v2/product/{}.json",
    "https://world.openproductsfacts.org/api/v2/product/{}.json",
)

RICE_PRODUCT = {
    "product_name": "Langkornreis",
    "product_name_de": "Langkornreis parboiled",
    "brands": "Reishunger,Bio",
    "quantity": "1 kg",
    "product_quantity": "1000",
    "product_quantity_unit": "g",
    "nutriments": {"energy-kcal_100g": 350},
    "categories_tags": ["en:plant-based-foods", "en:cereals-and-their-products", "en:rices"],
    "image_front_small_url": "https://images.openfoodfacts.org/rice.jpg",
}
WATER_PRODUCT = {
    "product_name": "Mineralwasser",
    "brands": "Quelle",
    "quantity": "6 x 1,5 l",
    "nutriments": {},
    "categories_tags": ["en:beverages", "en:waters", "en:mineral-waters"],
}


@pytest.fixture
async def entry(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> MockConfigEntry:
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to(dt_util.as_utc(dt_util.parse_datetime("2026-10-20 07:00:00+02:00")))
    entry = MockConfigEntry(domain=DOMAIN, options={"warning_days": 30, "notify_time": "08:00:00"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _mock(aioclient_mock: AiohttpClientMocker, code: str, product: dict[str, Any] | None, db: str = OFF) -> None:
    """Produkt in einer Datenbank, in den übrigen „nicht gefunden“."""
    for url in (OFF, *OTHERS):
        if url == db and product is not None:
            aioclient_mock.get(url.format(code), json={"status": 1, "product": product})
        else:
            aioclient_mock.get(url.format(code), status=404, json={"status": 0})


async def _ws(client: Any, msg: dict[str, Any]) -> Any:
    await client.send_json_auto_id(msg)
    resp = await client.receive_json()
    assert resp["success"], resp
    return resp["result"]


def _iso(days: int) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


# -------------------------------------------------------------------- logik


def test_normalize_barcode() -> None:
    assert normalize_barcode(" 4006 0400 02017 ") == RICE
    assert normalize_barcode("012345678905") == "0012345678905"  # UPC-A → EAN-13
    assert normalize_barcode("PZN-1234567") == "PZN-1234567"
    for bad in ("", "a bä", "x" * 65):
        with pytest.raises(ValueError):
            normalize_barcode(bad)


def test_parse_product() -> None:
    rice = parse_product(RICE_PRODUCT, "openfoodfacts", "lebensmittel", "de")
    assert rice is not None
    assert (rice["name"], rice["brand"], rice["size"], rice["size_unit"], rice["kcal_100"]) == (
        "Langkornreis parboiled", "Reishunger", 1000, "g", 350
    )
    assert (rice["category"], rice["water"]) == ("lebensmittel", False)
    assert matches("Reis", rice["keywords"]) and not matches("Nudeln", rice["keywords"])

    water = parse_product(WATER_PRODUCT, "openfoodfacts", "lebensmittel", "en")
    assert water is not None
    assert (water["size"], water["size_unit"], water["category"], water["water"]) == (9000, "ml", "getraenke", True)

    # Energie nur in kJ, Packungsgröße nur im Freitext
    soap = parse_product({"product_name": "Seife", "quantity": "100g", "nutriments": {"energy_100g": 418.4}}, "openbeautyfacts", "drogerie", "de")
    assert soap is not None
    assert (soap["size"], soap["kcal_100"], soap["category"]) == (100, 100, "drogerie")
    assert parse_product({"brands": "Ohne Namen"}, "openfoodfacts", "lebensmittel", "de") is None


def test_pack_amount() -> None:
    rice = parse_product(RICE_PRODUCT, "openfoodfacts", "lebensmittel", "de")
    assert pack_amount(rice, "kg", 2) == 2
    assert pack_amount(rice, "g", 1) == 1000
    assert pack_amount(rice, "l", 1) == 1  # Gewicht ≠ Volumen → Packungen
    assert pack_amount(rice, None, 3) == 3
    assert pack_amount(None, "kg", 1) == 1


# ------------------------------------------------------------------ ws-api


async def test_lookup_new_product_and_create(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    _mock(aioclient_mock, RICE, RICE_PRODUCT)
    client = await hass_ws_client(hass)
    res = await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE, "language": "de"})
    assert (res["found"], res["source"], res["offline"], res["items"]) == (True, "openfoodfacts", False, [])
    assert res["defaults"] == {
        "barcode": RICE,
        "name": "Reishunger Langkornreis parboiled",
        "category": "lebensmittel",
        "unit": "Pkg",
        "kcal_per_unit": 3500,
        "notes": "1 kg",
    }
    assert res["product"]["image_url"].endswith("rice.jpg")
    assert aioclient_mock.call_count == 4
    # User-Agent nach den Vorgaben von Open Food Facts, ohne persönliche Daten
    assert aioclient_mock.mock_calls[0][3]["User-Agent"].startswith("PrepAssistent/")

    # Zweiter Scan kommt aus dem Cache
    await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE})
    assert aioclient_mock.call_count == 4

    data = await _ws(client, {"type": "prep_assistent/data"})
    item = await _ws(client, {"type": "prep_assistent/item/create", "list_id": data["lists"][0]["id"], **res["defaults"], "quantity": 1})
    assert item["barcode"] == RICE
    res = await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE})
    assert (res["source"], [i["id"] for i in res["items"]]) == ("stock", [item["id"]])


async def test_scan_adds_to_template_item(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    """Aus einer Vorlage stammt „Reis 0/5 kg“ – der Scan einer 1-kg-Packung bucht 1 kg darauf."""
    _mock(aioclient_mock, RICE, RICE_PRODUCT)
    manager = hass.data[DOMAIN]
    list_id = next(iter(manager.lists))
    reis = manager.create_item(list_id, {"name": "Reis", "unit": "kg", "quantity": 0, "target_quantity": 5, "shelf_life_days": 365})["id"]
    manager.create_item(list_id, {"name": "Nudeln", "unit": "kg", "quantity": 1})
    client = await hass_ws_client(hass)

    res = await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE})
    assert [i["id"] for i in res["suggestions"]] == [reis]

    added = await _ws(client, {"type": "prep_assistent/barcode/add", "barcode": RICE, "item_id": reis, "packs": 2})
    assert (added["amount"], added["unit"], added["new_batch"]) == (2, "kg", False)
    item = manager.items[reis]
    assert (item["quantity"], item["barcode"], item["purchase_date"], item["expiry_date"]) == (2, RICE, _iso(0), _iso(365))
    assert item["kcal_per_unit"] == 3500  # aus 350 kcal/100 g für die Einheit kg ergänzt

    # Anderes Ablaufdatum → eigene Charge, das bisherige Datum bleibt erhalten
    added = await _ws(client, {"type": "prep_assistent/barcode/add", "barcode": RICE, "item_id": reis, "expiry_date": _iso(500)})
    assert added["new_batch"] is True
    batch = manager.items[added["item"]["id"]]
    assert (batch["quantity"], batch["expiry_date"], batch["target_quantity"], batch["barcode"]) == (1, _iso(500), None, RICE)
    assert (item["quantity"], item["expiry_date"]) == (2, _iso(365))

    # Ablaufdatum in der Vergangenheit ist ein Tippfehler
    await client.send_json_auto_id({"type": "prep_assistent/barcode/add", "barcode": RICE, "item_id": reis, "expiry_date": _iso(-1)})
    resp = await client.receive_json()
    assert resp["error"]["translation_key"] == "expiry_before_purchase"


async def test_learned_product_without_database(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    """Medikamente stehen in keiner Datenbank: einmal benennen, danach wird der Barcode erkannt."""
    code = "4150123456782"
    _mock(aioclient_mock, code, None)
    manager = hass.data[DOMAIN]
    client = await hass_ws_client(hass)
    res = await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": code})
    assert (res["found"], res["source"], res["product"]) == (False, None, None)
    assert res["defaults"] == {"barcode": code, "unit": "pcs", "category": "sonstiges"}

    item = manager.create_item(next(iter(manager.lists)), {"name": "Ibuprofen 400", "category": "hausapotheke", "unit": "Pkg", "quantity": 1, "barcode": code, "shelf_life_days": 1000})
    manager.delete_item(item["id"])

    res = await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": code})
    assert (res["found"], res["source"]) == (True, "learned")
    assert res["defaults"]["name"] == "Ibuprofen 400"
    assert (res["defaults"]["category"], res["defaults"]["shelf_life_days"]) == ("hausapotheke", 1000)
    # „Nicht gefunden“ wird eine Woche gecacht
    assert aioclient_mock.call_count == 4


async def test_lookup_offline(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    for url in (OFF, *OTHERS):
        aioclient_mock.get(url.format(RICE), exc=TimeoutError())
    client = await hass_ws_client(hass)
    res = await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE})
    assert (res["found"], res["offline"]) == (False, True)
    # Fehlschläge werden nicht als „nicht gefunden“ gespeichert
    assert RICE not in hass.data[DOMAIN].products.entries


# ----------------------------------------------------------------- services


async def test_add_barcode_service(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """Für Hardware-Scanner und Automationen: ohne Rückfrage anlegen bzw. hinzubuchen."""
    _mock(aioclient_mock, WATER, WATER_PRODUCT)
    unknown = "2000000000008"
    _mock(aioclient_mock, unknown, None)
    manager = hass.data[DOMAIN]

    async def call(service: str, **data: Any) -> Any:
        return await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=True)

    res = await call("add_barcode", barcode=WATER)
    assert (res["created"], res["known"], res["name"], res["unit"], res["quantity"]) == (True, True, "Quelle Mineralwasser", "packs", 1)
    water = manager.items[res["item_id"]]
    assert (water["category"], water["water_per_unit"]) == ("getraenke", 9)

    res = await call("add_barcode", barcode=WATER, amount=2)
    assert (res["created"], res["item_id"], res["quantity"]) == (False, water["id"], 3)

    res = await call("add_barcode", barcode=unknown)
    assert (res["created"], res["known"], res["name"]) == (True, False, f"Unknown product {unknown}")

    # Verbrauchen per Barcode
    res = await call("consume_item", barcode=WATER, amount=1)
    assert (res["item_id"], res["quantity"]) == (water["id"], 2)


async def test_scan_consume_converts_packs(
    hass: HomeAssistant, entry: MockConfigEntry, hass_ws_client: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    _mock(aioclient_mock, RICE, RICE_PRODUCT)
    manager = hass.data[DOMAIN]
    reis = manager.create_item(next(iter(manager.lists)), {"name": "Reis", "unit": "g", "quantity": 2500, "barcode": RICE})["id"]
    client = await hass_ws_client(hass)
    await _ws(client, {"type": "prep_assistent/barcode/lookup", "barcode": RICE})  # Produktdaten in den Cache
    res = await _ws(client, {"type": "prep_assistent/barcode/consume", "barcode": RICE, "item_id": reis})
    assert (res["amount"], res["item"]["quantity"]) == (1000, 1500)
