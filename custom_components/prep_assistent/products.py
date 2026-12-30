"""Produkte per Barcode: Open-Facts-Datenbanken, lokaler Cache und gelernte Angaben.

Abgefragt werden die freien Datenbanken von Open Food Facts (Lebensmittel),
Open Beauty Facts (Drogerie), Open Pet Food Facts (Tierfutter) und Open Products
Facts (Haushalt). Ergebnisse – auch „nicht gefunden“ – werden lokal gespeichert,
damit erneute Scans ohne Internet funktionieren und die Dienste geschont werden.

Speichert der Benutzer einen Artikel mit Barcode, merkt sich der Katalog dessen
Angaben (Name, Kategorie, Einheit …). Sie haben Vorrang vor den Online-Daten,
so wird auch ein Medikament ohne Datenbankeintrag beim nächsten Scan erkannt.

Die Auswertung der Antworten (``parse_product`` usw.) ist reine Logik ohne Zustand.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import logging
import math
import re
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .i18n import resolve_language

_LOGGER = logging.getLogger(__name__)

# Reihenfolge = Priorität, falls ein Barcode in mehreren Datenbanken steht
DATABASES: tuple[tuple[str, str, str], ...] = (
    ("openfoodfacts", "https://world.openfoodfacts.org", "lebensmittel"),
    ("openbeautyfacts", "https://world.openbeautyfacts.org", "drogerie"),
    ("openpetfoodfacts", "https://world.openpetfoodfacts.org", "tiere"),
    ("openproductsfacts", "https://world.openproductsfacts.org", "haushalt"),
)
REQUEST_TIMEOUT = 8
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_CATALOG_ENTRIES = 2000
MAX_IMAGE_URL_LEN = 2048
MAX_CONCURRENT_LOOKUPS = 4
# Nicht gefundene Barcodes erst nach einer Woche erneut online suchen
NOT_FOUND_TTL = timedelta(days=7)
# Gefundene Produkte nach einem Jahr auffrischen (Name/Nährwerte können sich ändern)
FOUND_TTL = timedelta(days=365)

# Angaben eines Artikels, die sich der Katalog pro Barcode merkt
LEARNED_FIELDS = (
    "name",
    "category",
    "unit",
    "kcal_per_unit",
    "water_per_unit",
    "shelf_life_days",
    "opened_shelf_life_days",
)

EMPTY_PRODUCT: dict[str, Any] = {
    "name": "",
    "brand": "",
    "quantity_text": "",
    "size": None,
    "size_unit": None,
    "kcal_100": None,
    "water": False,
    "category": None,
    "image_url": None,
    "source": None,
    "keywords": "",
}

_SIZE_FACTORS = {"g": ("g", 1), "kg": ("g", 1000), "mg": ("g", 0.001), "ml": ("ml", 1), "cl": ("ml", 10), "dl": ("ml", 100), "l": ("ml", 1000)}
_SIZE_TEXT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kg|mg|g|ml|cl|dl|l)\b", re.IGNORECASE)
BARCODE_PATTERN = re.compile(r"^[\x21-\x7e]{1,64}$")


def normalize_barcode(value: Any) -> str:
    """Vereinheitlicht einen Barcode (Leerzeichen weg, UPC-A als EAN-13).

    Wirft ``ValueError`` bei unzulässigen Zeichen oder Längen.
    """
    code = re.sub(r"\s+", "", str(value or ""))
    if not BARCODE_PATTERN.match(code):
        raise ValueError("invalid barcode")
    if code.isdigit() and len(code) == 12:
        code = f"0{code}"
    return code


def _float(value: Any) -> float | None:
    try:
        number = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _safe_image_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > MAX_IMAGE_URL_LEN:
        return None
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    return value


def _text(product: dict[str, Any], key: str, lang: str) -> str:
    for candidate in (f"{key}_{lang}", key, f"{key}_en"):
        if value := str(product.get(candidate) or "").strip():
            return value
    return ""


def _size(product: dict[str, Any]) -> tuple[float | None, str | None]:
    """Packungsgröße normiert auf g bzw. ml."""
    amount = _float(product.get("product_quantity"))
    unit = str(product.get("product_quantity_unit") or "").strip().lower()
    if amount is None or unit not in _SIZE_FACTORS:
        # Fallback: Freitext wie "500 g" oder "6 x 1,5 l"
        match = _SIZE_TEXT.search(str(product.get("quantity") or ""))
        if not match:
            return None, None
        amount, unit = _float(match.group(1)), match.group(2).lower()
        if amount is None:
            return None, None
        multi = re.search(r"(\d+)\s*[x×]\s*$", str(product.get("quantity"))[: match.start()])
        if multi:
            amount *= int(multi.group(1))
    base, factor = _SIZE_FACTORS[unit]
    scaled = amount * factor
    if not math.isfinite(scaled):
        return None, None
    return round(scaled, 3), base


def parse_product(raw: dict[str, Any], source: str, default_category: str, language: str) -> dict[str, Any] | None:
    """Wertet ein Produkt aus der Open-Facts-API v2 aus (``None`` = ohne Namen unbrauchbar)."""
    lang = resolve_language(language)
    name = _text(raw, "product_name", lang) or _text(raw, "generic_name", lang)
    if not name:
        return None
    brand = str(raw.get("brands") or "").split(",")[0].strip()
    raw_tags = raw.get("categories_tags")
    tags = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else []
    size, size_unit = _size(raw)
    raw_nutr = raw.get("nutriments")
    nutriments = raw_nutr if isinstance(raw_nutr, dict) else {}
    kcal_100 = _float(nutriments.get("energy-kcal_100g"))
    if kcal_100 is None and (kj := _float(nutriments.get("energy_100g"))) is not None:
        kcal_100 = round(kj / 4.184, 1)

    category = default_category
    water = False
    if source == "openfoodfacts":
        water = any(tag.endswith("waters") for tag in tags)
        if water or any(tag.endswith("beverages") for tag in tags):
            category = "getraenke"

    return {
        "name": name,
        "brand": brand,
        "quantity_text": str(raw.get("quantity") or "").strip(),
        "size": size,
        "size_unit": size_unit,
        "kcal_100": kcal_100,
        "water": water,
        "category": category,
        "image_url": _safe_image_url(raw.get("image_front_small_url") or raw.get("image_small_url")),
        "source": source,
        # Für Vorschläge passender Artikel ohne Barcode
        "keywords": " ".join(
            [name, _text(raw, "generic_name", lang), *(tag.split(":", 1)[-1].replace("-", " ") for tag in tags)]
        ).lower(),
    }


def display_name(product: dict[str, Any]) -> str:
    """Produktname, ergänzt um die Marke, falls sie nicht schon enthalten ist."""
    name, brand = product["name"], product.get("brand") or ""
    if brand and brand.lower() not in name.lower():
        return f"{brand} {name}"
    return name


def kcal_for_unit(product: dict[str, Any], unit_kind: str | None) -> float | None:
    """kcal je Einheit eines Artikels: je kg/l, g/ml oder je Packung."""
    kcal_100 = product.get("kcal_100")
    if kcal_100 is None:
        return None
    if unit_kind in ("kg", "l"):
        return round(kcal_100 * 10, 1)
    if unit_kind in ("g", "ml"):
        return round(kcal_100 / 100, 3)
    if product.get("size"):
        return round(kcal_100 * product["size"] / 100, 1)
    return None


def water_for_unit(product: dict[str, Any], unit_kind: str | None) -> float | None:
    """Liter Trinkwasser je Einheit (nur für Wasser)."""
    if not product.get("water"):
        return None
    if unit_kind == "l":
        return 1.0
    if unit_kind == "ml":
        return 0.001
    if product.get("size_unit") == "ml" and product.get("size"):
        return round(product["size"] / 1000, 3)
    return None


def pack_amount(product: dict[str, Any] | None, unit_kind: str | None, packs: float) -> float:
    """Menge von ``packs`` Packungen in der Einheit des Artikels (kg, g, l, ml oder Stück)."""
    size, size_unit = (product or {}).get("size"), (product or {}).get("size_unit")
    if size and unit_kind:
        if size_unit == "g" and unit_kind in ("g", "kg"):
            return round(packs * size / (1000 if unit_kind == "kg" else 1), 3)
        if size_unit == "ml" and unit_kind in ("ml", "l"):
            return round(packs * size / (1000 if unit_kind == "l" else 1), 3)
    return packs


def matches(item_name: str, keywords: str) -> bool:
    """Passt ein vorhandener Artikel (z. B. „Reis“ aus einer Vorlage) zum Produkt?"""
    words = [w for w in re.split(r"[^\w]+", item_name.lower()) if len(w) >= 4]
    return bool(words) and any(word in keywords for word in words)


class ProductCatalog:
    """Cache der Online-Abfragen plus gelernte Angaben, gespeichert in ``.storage``."""

    def __init__(self, hass: HomeAssistant, store: Store[dict[str, Any]], user_agent: str) -> None:
        self.hass = hass
        self._store = store
        self._user_agent = user_agent
        self.entries: dict[str, dict[str, Any]] = {}
        self._fetch_semaphore = asyncio.Semaphore(MAX_CONCURRENT_LOOKUPS)

    async def async_load(self) -> None:
        data = await self._store.async_load()
        products = data.get("products") if isinstance(data, dict) else None
        if isinstance(products, dict):
            self.entries = {
                str(k): v for k, v in products.items() if isinstance(k, str) and isinstance(v, dict)
            }
        else:
            self.entries = {}

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"products": self.entries}, 1)

    async def async_save(self) -> None:
        await self._store.async_save({"products": self.entries})

    @staticmethod
    def _parse_ts(raw: Any) -> datetime | None:
        if not isinstance(raw, str):
            return None
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=dt_util.UTC)
        return parsed

    def _touch(self, entry: dict[str, Any], now: datetime | None = None) -> None:
        entry["last_used_at"] = (now or dt_util.utcnow()).isoformat()

    def _prune(
        self, now: datetime | None = None, protected_codes: set[str] | None = None
    ) -> None:
        current = now or dt_util.utcnow()
        # 1. Abgelaufene "nicht gefunden"-Einträge ohne gelernte Daten entfernen
        for code in list(self.entries):
            entry = self.entries[code]
            if entry.get("learned") or entry.get("product"):
                continue
            fetched = self._parse_ts(entry.get("fetched_at"))
            if fetched is None or current - fetched >= NOT_FOUND_TTL:
                self.entries.pop(code, None)

        if len(self.entries) <= MAX_CATALOG_ENTRIES:
            return

        protected = protected_codes or set()

        def sort_key(item: tuple[str, dict[str, Any]]) -> str:
            entry = item[1]
            return str(entry.get("last_used_at") or entry.get("fetched_at") or "")

        # 2. Älteste Einträge verdrängen: unlearned zuerst, dann ungeschützte learned, notfalls alle
        excess = len(self.entries) - MAX_CATALOG_ENTRIES
        candidates = sorted(
            self.entries.items(),
            key=lambda kv: (
                1 if kv[1].get("learned") else 0,
                1 if kv[0] in protected else 0,
                sort_key(kv),
            ),
        )
        for code, _ in candidates[:excess]:
            self.entries.pop(code, None)

    def product(self, barcode: str) -> dict[str, Any] | None:
        """Online-Produkt aus dem Cache, überlagert von gelernten Angaben."""
        entry = self.entries.get(barcode)
        if not entry:
            return None
        product, learned = entry.get("product"), entry.get("learned")
        if not product and not learned:
            return None
        self._touch(entry)
        merged = dict(product or EMPTY_PRODUCT)
        merged["learned"] = learned or None
        return merged

    def learn(
        self,
        barcode: str,
        item: dict[str, Any],
        *,
        protected_codes: set[str] | None = None,
    ) -> None:
        """Merkt sich die Angaben eines gespeicherten Artikels für diesen Barcode."""
        learned = {key: item.get(key) for key in LEARNED_FIELDS if item.get(key) not in (None, "")}
        entry = self.entries.setdefault(barcode, {})
        now = dt_util.utcnow()
        changed = entry.get("learned") != learned
        if changed:
            entry["learned"] = learned
        self._touch(entry, now)
        if changed or len(self.entries) > MAX_CATALOG_ENTRIES:
            self._prune(now, protected_codes)
            self._save()

    def unlearn(self, barcode: str) -> None:
        """Entfernt gelernte Angaben für einen Barcode (z. B. nach explizitem Entfernen)."""
        entry = self.entries.get(barcode)
        if not entry or "learned" not in entry:
            return
        entry.pop("learned", None)
        if not entry.get("product") and "fetched_at" not in entry:
            self.entries.pop(barcode, None)
        self._save()

    def _fresh(
        self,
        entry: dict[str, Any] | None,
        now: datetime,
        expected_language: str | None = None,
    ) -> bool:
        if not entry or "fetched_at" not in entry:
            return False
        fetched = self._parse_ts(entry.get("fetched_at"))
        if fetched is None:
            return False
        compare_now = now.replace(tzinfo=dt_util.UTC) if now.tzinfo is None else now
        if compare_now - fetched >= (FOUND_TTL if entry.get("product") else NOT_FOUND_TTL):
            return False
        return not (
            expected_language
            and entry.get("product")
            and entry.get("lang")
            and entry["lang"] != resolve_language(expected_language)
        )

    async def async_lookup(
        self,
        barcode: str,
        language: str,
        now: datetime,
        online: bool = True,
        *,
        expected_language: str | None = None,
        protected_codes: set[str] | None = None,
    ) -> dict[str, Any]:
        """Liefert ``{"product", "offline"}``; fragt online nur bei veraltetem Cache."""
        entry = self.entries.get(barcode)
        offline = False
        if online and not self._fresh(entry, now, expected_language):
            try:
                product = await self._async_fetch(barcode, language)
            except (TimeoutError, aiohttp.ClientError, ValueError) as err:
                # Ohne Internet bleibt der (evtl. veraltete) Cache gültig
                _LOGGER.debug("Produktabfrage für %s fehlgeschlagen: %s", barcode, err)
                offline = True
            else:
                entry = self.entries.setdefault(barcode, {})
                entry["product"] = product
                entry["fetched_at"] = now.isoformat()
                entry["lang"] = resolve_language(language)
                self._touch(entry, now)
                self._prune(now, protected_codes)
                self._save()
        elif entry is not None:
            self._touch(entry, now)
        return {"product": self.product(barcode), "offline": offline}

    async def _async_fetch(self, barcode: str, language: str) -> dict[str, Any] | None:
        session = async_get_clientsession(self.hass)
        lang = resolve_language(language)
        params = {"lc": lang}
        headers = {"User-Agent": self._user_agent}
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
        encoded_barcode = quote(barcode, safe="")

        async def fetch(source: str, base: str, category: str) -> dict[str, Any] | None:
            url = f"{base}/api/v2/product/{encoded_barcode}.json"
            async with session.get(url, params=params, headers=headers, timeout=timeout) as resp:
                if resp.status == 404:
                    return None
                if resp.status != 200:
                    raise ValueError(f"{source}: HTTP {resp.status}")
                content_len = resp.headers.get("Content-Length")
                if content_len:
                    try:
                        if int(content_len) > MAX_RESPONSE_BYTES:
                            raise ValueError(f"{source}: response too large")
                    except ValueError as err:
                        if "response too large" in str(err):
                            raise
                stream = resp.content
                raw_bytes = await stream.read(MAX_RESPONSE_BYTES + 1)
                if len(raw_bytes) > MAX_RESPONSE_BYTES:
                    raise ValueError(f"{source}: response too large")
                try:
                    data = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as err:
                    raise ValueError(f"{source}: invalid JSON") from err
            if not isinstance(data, dict):
                raise ValueError(f"{source}: invalid response format")
            if data.get("status") != 1 or not isinstance(data.get("product"), dict):
                return None
            return parse_product(data["product"], source, category, lang)

        async with self._fetch_semaphore:
            results = await asyncio.gather(*(fetch(*db) for db in DATABASES), return_exceptions=True)

        first_error: BaseException | None = None
        for result in results:
            if isinstance(result, BaseException):
                if first_error is None:
                    first_error = result
                continue
            if isinstance(result, dict):
                # Höher priorisierte DB schlug fehl -> niedrigeres Ergebnis nicht dauerhaft cachen
                if first_error is not None:
                    raise ValueError(str(first_error))
                return result
        # „Nicht gefunden“ nur speichern, wenn alle Datenbanken geantwortet haben
        if first_error is not None:
            raise ValueError(str(first_error))
        return None
