from __future__ import annotations

from typing import Optional

from PyQt6.QtWidgets import QMessageBox

from myshopmadeeasy.db.products_repo import ProductDatabase, ShopifyWriteBlocked
from myshopmadeeasy.shopify.client import ShopifyClient


def _token_prefix(client: ShopifyClient) -> str:
    return str(getattr(client, "admin_token", "") or "")[:10]


def get_write_client_or_warn(db: ProductDatabase, parent) -> Optional[ShopifyClient]:
    try:
        client = db.build_shopify_client_from_db()
    except ShopifyWriteBlocked as e:
        QMessageBox.warning(parent, "Shopify", str(e))
        return None
    except Exception as e:
        QMessageBox.critical(parent, "Shopify", str(e))
        return None

    try:
        token_shop = db.ensure_db_bound_to_token_shop(client)
    except ShopifyWriteBlocked as e:
        QMessageBox.critical(parent, "Shop mismatch", str(e))
        return None
    except Exception as e:
        QMessageBox.critical(parent, "Shopify", str(e))
        return None

    try:
        db_shop = db.get_db_shop_domain()
        prefix = _token_prefix(client)
        setattr(client, "_write_guard_token_shop", str(token_shop or ""))
        setattr(client, "_write_guard_db_shop", str(db_shop or ""))
        print(
            f"[write-guard] db_shop={db_shop} token_shop={token_shop} token_prefix={prefix}"
        )
    except Exception:
        pass

    return client


def log_shopify_write_operation(client: ShopifyClient, op_name: str) -> None:
    try:
        prefix = _token_prefix(client)
        token_shop = str(getattr(client, "_write_guard_token_shop", "") or "")
        if not token_shop:
            token_shop = str(getattr(client, "shop_url", "") or "").strip().lower()
        print(
            f"[shopify-write] op={str(op_name or '').strip() or 'unknown'} token_prefix={prefix} shop={token_shop}"
        )
    except Exception:
        pass
