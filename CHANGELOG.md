# Changelog

All notable changes to this personal fork of [`anderlin/PrepAssistent`](https://github.com/anderlin/PrepAssistent) are documented in this file.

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
