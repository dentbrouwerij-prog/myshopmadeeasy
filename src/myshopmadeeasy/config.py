# src/myshopmadeeasy/config.py
import os
from pathlib import Path
from dotenv import load_dotenv  # als je python-dotenv gebruikt

BASE_DIR = Path(__file__).resolve().parents[2]  # projectroot (myshopmadeeasy/)
ENV_PATH = BASE_DIR / ".env"

if ENV_PATH.exists():
    load_dotenv(ENV_PATH)

MY_ADMIN_API_ACCESS_TOKEN = os.getenv("MY_ADMIN_API_ACCESS_TOKEN", "")
MY_API_VERSION = os.getenv("MY_API_VERSION", "2025-10")
MY_SHOP_URL = os.getenv("MY_SHOP_URL", "maison-quotidien.myshopify.com")

DB_PATH = Path(os.getenv("DB_PATH", BASE_DIR / "data" / "dev" / "products.sqlite"))