#!/usr/bin/env python3
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sys

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from myshopmadeeasy.versioning import get_version  # noqa: E402


OUTPUT_PATH = REPO_ROOT / "MyShopMadeEasy_Complete_Release_Handleiding_macOS.pdf"


def build_story() -> list:
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "GuideTitle",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=20,
        leading=24,
        textColor=colors.HexColor("#0f172a"),
        alignment=TA_LEFT,
        spaceAfter=8,
    )
    subtitle_style = ParagraphStyle(
        "GuideSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=10,
        leading=13,
        textColor=colors.HexColor("#475569"),
        spaceAfter=12,
    )
    h_style = ParagraphStyle(
        "GuideHeading",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=13,
        leading=16,
        textColor=colors.HexColor("#0f172a"),
        spaceBefore=6,
        spaceAfter=6,
    )
    body_style = ParagraphStyle(
        "GuideBody",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=9.6,
        leading=13,
        textColor=colors.HexColor("#111827"),
        spaceAfter=5,
    )
    bullet_style = ParagraphStyle(
        "GuideBullet",
        parent=body_style,
        leftIndent=14,
        firstLineIndent=-8,
        bulletIndent=0,
        spaceAfter=3,
    )
    small_style = ParagraphStyle(
        "GuideSmall",
        parent=body_style,
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#64748b"),
    )

    today = datetime.now().strftime("%d-%m-%Y")
    version = get_version()

    story: list = []
    story.append(Paragraph("MyShopMadeEasy macOS Handleiding", title_style))
    story.append(
        Paragraph(
            f"Versie {version} • bijgewerkt op {today}. Deze handleiding hoort bij de actuele desktop-app en DMG-release.",
            subtitle_style,
        )
    )

    story.append(Paragraph("1. Installatie op macOS", h_style))
    for line in [
        "Open de DMG en sleep <b>MyShopMadeEasy.app</b> naar <b>Applications</b>.",
        "Bij een eerste start kan macOS een beveiligingsmelding tonen. Open de app dan via Finder met <b>Rechtsklik → Open</b>.",
        "De DMG bevat ook een PDF-handleiding. De app zelf bevat buildinformatie via <b>About</b>.",
    ]:
        story.append(Paragraph(line, bullet_style, bulletText="•"))

    story.append(Paragraph("2. Eerste gebruik", h_style))
    for line in [
        "Open een bestaande SQLite-database of laat de app een nieuwe database aanmaken.",
        "Ga daarna naar <b>Instellingen</b> om Shopify-credentials te controleren of in te voeren.",
        "De app werkt DB-first: de geopende database bepaalt welke shop, credentials en syncstatus actief zijn.",
    ]:
        story.append(Paragraph(line, bullet_style, bulletText="•"))

    story.append(Paragraph("3. Shopify Credentials", h_style))
    for line in [
        "Het <b>shop domain</b> is vergrendeld zodra de database al aan een shop is gebonden.",
        "Wil je naar een andere shop, gebruik dan in <b>Instellingen → Shopify credentials</b> onderaan <b>Reset Shopify binding…</b> of <b>Rebind this database to another shop (wipe)…</b>.",
        "Gebruik hiervoor niet de algemene reset in het tabblad <b>Algemeen</b>; die reset alleen appinstellingen.",
    ]:
        story.append(Paragraph(line, bullet_style, bulletText="•"))

    story.append(Paragraph("4. Dashboard", h_style))
    story.append(
        Paragraph(
            "De <b>Products</b>-tile bevat meerdere analyses, waaronder onder meer collage, tags, inventory, publication state, vendors, product types, category, image coverage, category coverage, SEO coverage, age, age since update, percentage price drop en price distribution.",
            body_style,
        )
    )
    for line in [
        "Donut-views tonen ontbrekende waarden als <b>None</b>. Wanneer er meer categorieën zijn dan direct passen, wordt de rest samengevoegd onder <b>Overige</b>.",
        "Klik op een gewone donutcategorie om de bijbehorende productsubset te openen.",
        "Klik op <b>Overige</b> om lokaal in de donut door te drillen. De breadcrumb naast de metriek helpt daarna terug omhoog, inclusief terug naar <b>All</b>.",
        "Frequency-views zoals <b>Price</b>, <b>Age</b> en <b>Percentage Price Drop</b> ondersteunen eveneens drilldown en breadcrumbs.",
    ]:
        story.append(Paragraph(line, bullet_style, bulletText="•"))

    story.append(Paragraph("5. Filter Mode in het Dashboard", h_style))
    for line in [
        "Zet in de header van de <b>Products</b>-tile <b>Filter</b> aan om dashboardfilters op te bouwen zonder direct de producteditor te openen.",
        "Klik vervolgens op bijvoorbeeld <b>Vendor</b>, <b>Publication State</b>, <b>Price</b> of <b>Age</b> om filters toe te voegen.",
        "De actieve filters verschijnen als chips in dezelfde tile-header. Met <b>Wis alles</b> of het <b>×</b> op een chip verwijder je filters.",
        "De andere productviews rekenen in filtermode direct door op de actuele subset. Na bijvoorbeeld <b>Vendor = Khaite</b> tonen <b>Publication State</b>, <b>Price</b> en andere views dus alleen nog cijfers voor Khaite.",
        "Met <b>Open</b> open je de productlijst met de volledige gecombineerde subset.",
    ]:
        story.append(Paragraph(line, bullet_style, bulletText="•"))

    story.append(Paragraph("6. Sync en beheer", h_style))
    story.append(
        Paragraph(
            "De tile <b>Sync Control</b> geeft directe toegang tot download, upload en full sync. De tile <b>System snapshot</b> toont onder meer laatste sync, errors, pending queue, cache size en cache files.",
            body_style,
        )
    )
    for line in [
        "Gebruik <b>Download</b> om Shopify-data opnieuw in de lokale database te laden.",
        "Gebruik <b>Upload</b> voor lokale wijzigingen die nog naar Shopify moeten.",
        "Gebruik <b>Full Sync</b> wanneer je een complete download + uploadcyclus wilt uitvoeren.",
    ]:
        story.append(Paragraph(line, bullet_style, bulletText="•"))

    story.append(Paragraph("7. Praktische notities", h_style))
    data = [
        ["Onderwerp", "Actueel gedrag"],
        ["About", "Toont versie, build timestamp, git commit en runtime-info."],
        ["Price = 0 of ontbrekend", "In de prijsviews wordt dit zichtbaar als None of 0, afhankelijk van de metriek."],
        ["None in donuts", "Blijft zichtbaar in de eerste view en verdwijnt niet in Overige."],
        ["Release-DMG", "Bevat de app, Applications-link en deze handleiding."],
    ]
    table = Table(data, colWidths=[48 * mm, 112 * mm])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e2e8f0")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.8),
                ("LEADING", (0, 0), (-1, -1), 11),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("BACKGROUND", (0, 1), (-1, -1), colors.white),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(table)
    story.append(Spacer(1, 8))
    story.append(
        Paragraph(
            "Deze handleiding is automatisch gegenereerd vanuit de actuele repositorystatus. Genereer opnieuw na UI- of releasewijzigingen om hem synchroon te houden.",
            small_style,
        )
    )
    return story


def main() -> int:
    doc = SimpleDocTemplate(
        str(OUTPUT_PATH),
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title="MyShopMadeEasy macOS Handleiding",
        author="MyShopMadeEasy",
    )
    doc.build(build_story())
    print(f"[ok] wrote {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
