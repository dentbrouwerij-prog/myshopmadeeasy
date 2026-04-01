from __future__ import annotations

from PyQt6.QtCore import QSettings

SETTINGS_ORG = "myshopmadeeasy"
SETTINGS_APP = "myshopmadeeasy"
SETTINGS_KEY_CATEGORY_SUGGEST_MODE = "ai/category_suggest_mode"
SETTINGS_KEY_AI_OLLAMA_URL = "ai/ollama_url"
SETTINGS_KEY_AI_OLLAMA_MODEL = "ai/ollama_model"
SETTINGS_KEY_AI_SERVER_URL = "ai/server_url"
SETTINGS_KEY_AI_SERVER_MODEL = "ai/server_model"
SETTINGS_KEY_AI_SERVER_API_KEY = "ai/server_api_key"


def app_settings() -> QSettings:
    return QSettings(SETTINGS_ORG, SETTINGS_APP)
