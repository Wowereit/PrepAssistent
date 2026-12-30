# Changelog

All notable changes to this personal fork of [`anderlin/PrepAssistent`](https://github.com/anderlin/PrepAssistent) are documented in this file.

## [0.4.3] - 2026-12-30

### Security
- **Admin gating & HA context forwarding**: Restricted `reload_templates` (WebSocket and service) and non-default `entity_id` overrides on `sync_shopping_list` to Home Assistant admins and system automations (`user_id is None`), while forwarding Home Assistant `Context` to all external `todo.*` service calls. Hidden the Templates **Reload** button for non-admin users in the panel.
- **Product catalog & URL hardening**: Percent-encoded barcode path segments before querying Open Facts APIs, restricted `image_url` values to `https://`, bounded response sizes (`1 MiB`) and concurrent outbound lookups (`4`), validated JSON object payloads, and prevented caching lower-priority database stubs when a higher-priority database fails.
- **Input, template & i18n validation**: Rejected non-finite floats (`NaN`/`Infinity`), bounded shelf life (`<= 36500` days), barcode list length (`<= 50`), description length (`<= 500`), and template `default_persons`/`default_days`; normalized `datetime` values in `iso_date`; guarded `plural_category` against non-finite numbers; and switched placeholder formatting to single-pass regex substitution.
- **Options flow server-side validation**: Rejected self-sync (`todo.prepassistent_shopping_list`) and non-`todo.*` entities in both config and options flows, and added `"websocket_api"` to `manifest.json` dependencies.

### Fixed
- **External `todo.*` sync reliability**: Validated target existence, availability, and `CREATE_TODO_ITEM` capability upfront; disambiguated duplicate item names across lists/units (`Name – List (missing unit)`); formatted quantities without scientific notation and handled parenthesized units; re-checked live missing status and availability before each `add_item`; wrapped calls in a `15s` timeout; returned partial `failed`/`error` details only on mid-loop failures (preserving the clean 4-key response contract); and debounced auto-sync by `2.0s`.
- **Storage durability & migration integrity**: Enabled `atomic_writes=True` on the primary inventory store, aborted setup with `ConfigEntryError` when `.storage/prep_assistent.corrupt.*` exists on an empty load, sanitized/quarantined malformed stored records safely, prioritized changed legacy `barcode` values ahead of stale `barcodes[0]` on rollback, and allowed legacy non-standard barcodes during internal batch splits without leaving dirty state on error.
- **`ProductCatalog` cache & learned data**: Enforced a global LRU cap (`2000` entries) protecting active item barcodes, refreshed cached entries on explicit language switches while reusing cache when language is omitted, cleared learned entries only on explicit barcode removal in `update_item` (when unused by other items, preserving `delete_item` retention), and added `async_add_barcode` TOCTOU re-check and learned `pack_amount` conversion.
- **Frontend concurrency & scanner teardown**: Added WebSocket reconnect and re-attach refreshes (panel and card), preserved Stock filter bar focus/DOM across live updates, sent field-diffs with optional `expected_updated_at` conflict detection (`item_conflict`), added double-submit guards and full HTML escaping on IDs, fixed `prep-barcode.js` zero-module guard, and hardened `BarcodeScanner` abort/Companion-App restore/post-await/photo bitmap cleanup.

### Changed
- Added revision- and settings-keyed `summary()` caching with shallow-copy isolation in `PrepManager`, plus `toast.synced_partial`, `error.item_conflict`, and `error.admin_required` translations in EN/DA.
- Added automated test and JS syntax check jobs to `.github/workflows/validate.yml` with read-only permissions, updated the debounced auto-sync test, and added comprehensive hardening tests in `tests/test_enhancements.py`.

## [0.4.2] - 2026-12-28

### Added
- **Unknown-barcode linking workflow**: When scanning an unlinked barcode, the scan dialog now shows 1-click quick-add buttons for matched suggestions (e.g. `Add to “Knækbrød”`) plus a compact, searchable **Link to existing item** picker deduplicated by logical item group—so different brands (e.g. *Wasa Husman* → *Knækbrød*) can be linked in seconds with quantity and expiry date controls preserved before confirming.
- **Smart cross-group expiry batch handling**: Linking or scanning a barcode onto an existing item now propagates the barcode (deduplicated) to all sibling batches in the same logical group `(list_id, normalized_name, normalized_unit)`. Empty placeholder rows are populated in place, matching expiry dates increment the existing unopened batch without creating duplicates, and new expiry dates create a split batch with `target_quantity = None` and the group's shared `barcodes` list.
- **Automated tests**: Added tests in `tests/test_enhancements.py` covering unknown-barcode linking to empty placeholders, matching-expiry batch increments, new-expiry batch splits with `target_quantity = None` and shared `barcodes`, deduplicated suggestions, and subsequent scan/service resolution.

### Changed
- Deduplicated barcode suggestions in lookup responses so each logical item group appears once and groups already carrying the scanned barcode are excluded.
- Preserved manually entered expiry dates in the scan dialog when selecting a link target, with clearer group batching hints and EN/DA translations.

## [0.4.1] - 2026-12-27

### Added
- **Multiple barcodes per item**: Items now store a deduplicated `barcodes` list with lossless automatic migration from legacy single `barcode` entries on load. Any barcode resolves the item across the scanner, services (`add_barcode`, `consume_item`), and search, and the item edit dialog lets you view, add (manually or via camera scan), and remove multiple barcodes.
- **Cross-batch target & shopping list aggregation**: Batches of the same logical item (same list, normalized name, and unit) now aggregate usable stock across all non-expired batches when calculating shortfalls and shopping list entries—preventing double-counting across sensors, `todo.prepassistent_shopping_list`, and the UI while preserving individual batch expiry dates and FEFO (earliest expiry first) consumption.
- **External `todo.*` shopping list sync**: Added an optional external `todo.*` entity selector (excluding PrepAssistent's own shopping list) and auto-sync toggle in the integration options, the `prep_assistent.sync_shopping_list` service (with optional `entity_id` override, case-insensitive duplicate prevention, and capability-aware `description` handling), and a **Sync to external list** button in the panel's shopping list view.
- **Danish 3-day emergency supply template (`dk_3_doegn.yaml`)**: Added as a bundled template cross-checked against official `kriseinformation.dk` guidance (including manual can opener, DR P4 FM radio guidance, pet-water reminder, localized currency unit, and EN/DA translations).
- **Collapsible preparedness tips**: Added an unobtrusive **Preparedness Tips** / **Beredskabstips** section at the bottom of the Overview tab (collapsed by default, open/closed state persisted in `localStorage`, EN/DA translations) with a link to `https://kriseinformation.dk/`.
- **Automated tests**: Added `tests/test_enhancements.py` and updated `tests/test_calc.py` and `tests/test_i18n.py` to cover legacy barcode migration, multi-barcode workflows, cross-batch aggregation, external `todo.*` sync, the `dk_3_doegn` template, and EN/DA translation checks.

### Changed
- Updated fork metadata (`version: 0.4.1`, `name: "PrepAssistent (Fork)"`, and fork documentation/issue URLs) while keeping `"domain": "prep_assistent"` and upstream `codeowners` untouched.
- Updated `README.md` with upstream attribution crediting `anderlin/PrepAssistent`, a **Fork Enhancements** overview, and an **External Shopping List Sync** guide.
