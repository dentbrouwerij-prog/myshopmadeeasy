# UI-Only Refactor Workflow

Dit project ondersteunt een vaste werkwijze om schermen en dialogs visueel te refactoren zonder de functionele logica mee te veranderen.

## Doel

Gebruik deze workflow wanneer de vraag is:
- layout verbeteren
- widgets herschikken
- labels, secties, iconen of visuele hiërarchie aanpassen
- informatie duidelijker presenteren

Gebruik deze workflow niet wanneer de vraag is:
- nieuwe businesslogica toevoegen
- andere DB- of Shopify-calls doen
- andere validatie, sync- of save-logica introduceren
- andere functionele betekenis aan knoppen of acties geven

## Basisregels

Bij een UI-only refactor:
- behoud bestaande callbacks, slots en methoden waar mogelijk
- behoud bestaande DB-first write paths
- behoud bestaande selectie-, save-, upload- en sync-semantiek
- verander geen querylogica tenzij dat strikt nodig is om bestaande data anders te tonen
- voeg alleen nieuwe code toe als die puur presenterend of adapter-achtig is

## Per scherm vastleggen

Voor elk scherm of dialog komt er een apart schermdossier in `docs/ui_refactor/screens/`.

Zo'n dossier legt vast:
- welke file(s) het scherm vormen
- welke callbacks of entry points het scherm openen
- welke functionele invarianten behouden moeten blijven
- welke UI-zones vrij herschikt mogen worden
- welke validaties en write paths niet aangeraakt mogen worden
- welke minimale checks nodig zijn na een UI-refactor

## Verwachte werkwijze met Codex

Bij een verzoek voor een scherm:
1. open het schermdossier
2. lees alleen de relevante UI-file(s)
3. voer alleen presentatiewijzigingen uit tenzij expliciet anders gevraagd
4. compileer minimaal de geraakte file(s)
5. noteer kort welke invarianten bewust behouden zijn

## Eerste scherm

Het hoofdscherm is uitgewerkt in:
- `docs/ui_refactor/screens/main_screen.md`

