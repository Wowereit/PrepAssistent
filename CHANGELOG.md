# Changelog

All notable changes to this personal fork of [`anderlin/PrepAssistent`](https://github.com/anderlin/PrepAssistent) are documented in this file.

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
