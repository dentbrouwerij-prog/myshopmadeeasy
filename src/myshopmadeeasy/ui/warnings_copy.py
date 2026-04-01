from __future__ import annotations

from typing import List


def build_app_managed_warning_text(
    action: str,
    *,
    lang: str,
    count: int,
    examples: List[str],
    reasons: List[str],
) -> str:
    # Example (unit-style):
    # assert "external app" in build_app_managed_warning_text(
    #     "delete", lang="en", count=2,
    #     examples=["Hidden Option"], reasons=["product_type contains 'options'"]
    # )
    action_key = (action or "").strip().lower()
    lang_key = (lang or "").strip().lower()
    if lang_key not in {"en", "nl"}:
        lang_key = "en"

    action_lines_en = {
        "delete": "Deleting them may remove required hidden products and can break options or checkout.",
        "archive": "Archiving them may disable options or pricing logic and can affect checkout.",
        "unarchive": "Unarchiving them may re-enable app-managed products and can affect options or checkout.",
        "edit": "Editing them may overwrite app-managed data and can break options or checkout.",
    }
    action_lines_nl = {
        "delete": "Verwijderen kan vereiste verborgen producten verwijderen en kan opties of checkout verstoren.",
        "archive": "Archiveren kan opties of prijslogica uitschakelen en kan checkout beinvloeden.",
        "unarchive": "De-archiveren kan app-beheerde producten opnieuw activeren en kan opties of checkout beinvloeden.",
        "edit": "Bewerken kan app-beheerde gegevens overschrijven en kan opties of checkout verstoren.",
    }

    examples_list = [e for e in (examples or []) if str(e).strip()][:3]
    reasons_list = [r for r in (reasons or []) if str(r).strip()][:3]

    if count and count > 0:
        if lang_key == "nl":
            count_line = (
                "1 product in je selectie is gemarkeerd als app-beheerd."
                if count == 1
                else f"{count} producten in je selectie zijn gemarkeerd als app-beheerd."
            )
        else:
            count_line = (
                "1 product in your selection is flagged as app-managed."
                if count == 1
                else f"{count} products in your selection are flagged as app-managed."
            )
    else:
        count_line = (
            "Some products in your selection are flagged as app-managed."
            if lang_key == "en"
            else "Sommige producten in je selectie zijn gemarkeerd als app-beheerd."
        )

    if lang_key == "nl":
        header = (
            "Deze producten lijken beheerd te worden door een externe app "
            "(productopties/add-ons)."
        )
        action_line = action_lines_nl.get(
            action_key, "Deze actie kan opties of checkout beinvloeden."
        )
        closing = (
            "Als je het niet zeker weet, annuleer en controleer de selectie "
            "of raadpleeg de app."
        )
    else:
        header = (
            "These products appear to be managed by an external app "
            "(product options/add-ons)."
        )
        action_line = action_lines_en.get(
            action_key, "This action may affect options or checkout."
        )
        closing = (
            "If you're not sure, cancel and review the selection or check the app."
        )

    lines = [header, action_line, count_line]
    if examples_list:
        label = "Examples" if lang_key == "en" else "Voorbeelden"
        lines.append(f"{label}: {', '.join(examples_list)}.")
    if reasons_list:
        label = "Signals" if lang_key == "en" else "Signalen"
        lines.append(f"{label}: {'; '.join(reasons_list)}.")
    lines.append(closing)

    return "\n\n".join(lines)
