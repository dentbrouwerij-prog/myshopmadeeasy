from __future__ import annotations

from typing import Any

from PyQt6.QtWidgets import QDialog, QHBoxLayout, QPushButton, QVBoxLayout

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.shopify.client import ShopifyClient
from myshopmadeeasy.ui.collection_metaobjects_dialog import CollectionMetaobjectsDialog
from myshopmadeeasy.ui.collection_details_pane import CollectionDetailsPane


class CollectionDetailsDialog(QDialog):
    """Deprecated compatibility wrapper.

    Collections v2 uses an embedded `CollectionDetailsPane` inside `CollectionsDialog`.
    This dialog remains only for legacy call sites and now hosts the same pane.
    """

    def __init__(
        self,
        db: ProductDatabase,
        *,
        collection_id: int | None = None,
        collection_gid: str | None = None,
        client: ShopifyClient | None = None,
        thumb_ns: str | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.client = client
        self.collection_id = collection_id
        self.collection_gid = str(collection_gid or "").strip() or None
        self.thumb_ns = str(thumb_ns or "")

        self.setWindowTitle("Collection details")
        self.resize(1200, 760)

        lay = QVBoxLayout(self)
        self.pane = CollectionDetailsPane(db, thumb_ns=thumb_ns, parent=self)
        lay.addWidget(self.pane, 1)

        footer = QHBoxLayout()
        self.btn_metaobjects = QPushButton("Metaobjects...", self)
        self.btn_metaobjects.clicked.connect(self._open_metaobjects_dialog)
        footer.addWidget(self.btn_metaobjects)
        footer.addStretch(1)
        btn_close = QPushButton("Close", self)
        btn_close.clicked.connect(self.accept)
        footer.addWidget(btn_close)
        lay.addLayout(footer)

        rec = self._resolve_record()
        try:
            self.collection_id = int(rec.get("id")) if rec.get("id") is not None else self.collection_id
        except Exception:
            pass
        self.collection_gid = str(rec.get("shopify_gid") or self.collection_gid or "").strip() or self.collection_gid
        self.pane.set_collection(rec if rec else None)
        self.btn_metaobjects.setEnabled(bool(self.collection_id))

    def _resolve_record(self) -> dict[str, Any]:
        gid = str(self.collection_gid or "").strip()
        if gid:
            try:
                row = self.db.get_collection_by_gid(gid)
            except Exception:
                row = None
            if row:
                return dict(row)

        if self.collection_id is not None:
            try:
                row = self.db.get_collection_by_id(int(self.collection_id))
            except Exception:
                row = None
            if row:
                return dict(row)

        return {}

    def _open_metaobjects_dialog(self) -> None:
        if self.collection_id is None:
            return
        dlg = CollectionMetaobjectsDialog(
            self.db,
            collection_id=int(self.collection_id),
            collection_gid=self.collection_gid,
            thumb_ns=self.thumb_ns,
            parent=self,
        )
        dlg.exec()
