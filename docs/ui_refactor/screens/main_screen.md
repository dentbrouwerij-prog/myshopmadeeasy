# Screen Dossier: Main Screen

## Scope

- Hoofdbestanden:
  - `src/myshopmadeeasy/ui/main_window.py`
  - `src/myshopmadeeasy/ui/dashboard_widget.py`
- Openingspunt:
  - `MainWindow.__init__()` in `src/myshopmadeeasy/ui/main_window.py`
- Verwante files:
  - `src/myshopmadeeasy/ui/settings_dialog.py`
  - `src/myshopmadeeasy/ui/db_explorer_dialog.py`
  - `src/myshopmadeeasy/ui/metaobjects_dialog.py`
  - `src/myshopmadeeasy/ui/product_editor.py`
  - `src/myshopmadeeasy/ui/collections_dialog.py`

## Huidige functie

Het hoofdscherm combineert:
- de applicatie-shell met menubalk en database-context
- een dashboard met samenvattingen en entry points naar producten, collecties, instellingen, DB Explorer en sync-overzichten

`MainWindow` is de shell.
`DashboardWidget` is de inhoud van het hoofdscherm.

## Functionele invarianten

Deze moeten bij een UI-only refactor gelijk blijven:

- Menubalk-acties in `MainWindow._build_menus()` blijven dezelfde functies aanroepen.
- `DashboardWidget` blijft callbacks gebruiken uit `callbacks={...}` die in `MainWindow` worden doorgegeven.
- `DashboardWidget.refresh()` blijft context, tellingen en health verversen.
- Dashboard-cards blijven klikbaar naar dezelfde functionele bestemming.
- `open_product_editor`, `open_collections_dialog`, `open_metaobjects_dialog`, `open_settings_dialog`, `open_database_explorer`, sync-acties en taxonomy reload blijven semantisch ongewijzigd.
- De shell blijft `DashboardWidget` als central widget gebruiken.
- Het openen/sluiten van databases en het opbouwen van `AppContext` blijft buiten de dashboardpresentatie.

## Belangrijke callbacks

Vanuit `MainWindow` naar `DashboardWidget`:
- `open_products`
- `open_collections`
- `open_metaobjects`
- `open_settings`
- `open_db_explorer`
- `incremental_sync`
- `force_bulk_sync`

Binnen `DashboardWidget` zijn dit de hoofd-entry points:
- `_open_data_overview()`
- `_open_sync_overview()`
- `_open_db_table()`
- `_open_db_folder()`

## UI-zones

### Shell

In `src/myshopmadeeasy/ui/main_window.py`:
- window title
- menubar: `Bestand`, `Data`, `Instellingen`, `Help`

### Dashboard topbar

In `src/myshopmadeeasy/ui/dashboard_widget.py`:
- titel `Dashboard`
- knop `Refresh`

### Context box

- databasepad
- knop `Open folder`
- shop label
- health label

### Dashboard cards

Huidige hoofdkaarten:
- `Products`
- `Collections`
- `Data overview`
- `Sync status`
- `Settings`
- `DB Explorer`

### Detail dialogs vanaf dashboard

Deze worden inhoudelijk al gebouwd in `DashboardWidget`:
- `Data overview`
- `Sync status`

## Vrij aanpasbaar

Voor dit scherm mag zonder functionele wijziging:

- layout van de dashboard topbar
- stijl en compositie van de context box
- grid/rij/kolom-opbouw van de cards
- card-opmaak, typografie, iconen, hints en hiërarchie
- groepering van menupunten in de shell
- labels zoals `Data overview` vs `Data`
- visuele presentatie van de health-status
- presentatie van de detaildialogs `Data overview` en `Sync status`

## Niet zonder expliciete opdracht wijzigen

- welke callbacks door de cards worden aangeroepen
- welke menuactie welke methode opent
- de onderliggende tellogica in `_refresh_counts()`
- health-beslissingen in `_refresh_health()`
- database open/close/save-as flow in `MainWindow`
- taxonomy reload flow in `MainWindow.reload_shopify_taxonomy`

## Minimale checks na wijziging

- `python3 -m py_compile src/myshopmadeeasy/ui/main_window.py`
- `python3 -m py_compile src/myshopmadeeasy/ui/dashboard_widget.py`
- Visueel controleren:
  - dashboard laadt
  - cards blijven klikbaar
  - menubalk-acties openen nog hetzelfde scherm
  - refresh werkt nog
  - context box toont nog database en shop

## Aanpak voor volgende UI-refactor van dit scherm

Als een volgende stap gevraagd wordt voor het hoofdscherm:
- pas eerst alleen `DashboardWidget` aan tenzij de shell echt mee moet veranderen
- laat `MainWindow` zoveel mogelijk als controller/shell intact
- houd de dashboard-cards gekoppeld aan dezelfde `key -> action` mapping
- beschouw stijl, layout en informatiehiërarchie als vrij; beschouw callback-routing als vast

