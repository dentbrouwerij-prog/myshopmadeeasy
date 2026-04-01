# Screen Dossier: <naam>

## Scope

- Hoofdbestand(en):
- Openingspunt(en):
- Verwante files:

## Huidige functie

- Wat doet dit scherm?
- Voor welke gebruiker/flow is dit bedoeld?

## Functionele invarianten

- Welke callbacks moeten intact blijven?
- Welke DB- of Shopify-write paths mogen niet veranderen?
- Welke selectie-, save-, delete- of sync-semantiek moet gelijk blijven?

## UI-zones

- Header:
- Hoofdinhoud:
- Actiezone:
- Status/feedback:

## Vrij aanpasbaar

- Layout en groepering
- Labels en koppen
- Iconen en visuele nadruk
- Widgetkeuze zolang betekenis gelijk blijft

## Niet zonder expliciete opdracht wijzigen

- Querylogica
- Save/write-logica
- Typevalidatie
- Functionele reikwijdte van acties
- Welke records wel/niet worden meegenomen

## Minimale checks na wijziging

- `python3 -m py_compile <geraakte files>`
- Visueel controleren:
- Belangrijkste click-path:

