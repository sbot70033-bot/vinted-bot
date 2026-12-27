"""Serwer licencji na Google Cloud Run + Firestore (entrypoint: ``main:app``).

Zmienne środowiskowe (Cloud Run ustawia je z Secret Manager):
  TOKEN_KEY    — prywatny klucz Ed25519 w JWK (JSON w jednej linii), sekret ``vintedbot-token-key``
  ADMIN_TOKEN  — token administracyjny, sekret ``vintedbot-admin-token``
  PORT         — port HTTP (Cloud Run ustawia automatycznie, domyślnie 8080)
  LICENSE_COLLECTION — nazwa kolekcji Firestore (domyślnie ``kv``)
"""
from __future__ import annotations

import logging
import os
from typing import Any

from google.cloud import firestore

from service import LicenseApp, parse_seed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
log = logging.getLogger("gcp_license.main")

COLLECTION = os.environ.get("LICENSE_COLLECTION", "kv") or "kv"


class _FirestoreTx:
    """Mini-transakcja o interfejsie get/set/delete używanym przez ``service.py``."""

    def __init__(self, transaction: Any, collection: Any):
        self.transaction = transaction
        self.collection = collection

    def get(self, key: str) -> dict[str, Any] | None:
        snap = self.collection.document(key).get(transaction=self.transaction)
        if not snap.exists:
            return None
        data = snap.to_dict()
        return data if isinstance(data, dict) else None

    def set(self, key: str, value: dict[str, Any]) -> None:
        self.transaction.set(self.collection.document(key), value)

    def delete(self, key: str) -> None:
        self.transaction.delete(self.collection.document(key))


class FirestoreStore:
    """KV na kolekcji Firestore: dokument ID = klucz (np. ``lic:<instance>``)."""

    def __init__(self, client: Any | None = None, collection: str = COLLECTION):
        self.db = client or firestore.Client()
        self.collection = self.db.collection(collection)

    def get(self, key: str) -> dict[str, Any] | None:
        snap = self.collection.document(key).get()
        if not snap.exists:
            return None
        data = snap.to_dict()
        return data if isinstance(data, dict) else None

    def set(self, key: str, value: dict[str, Any]) -> None:
        self.collection.document(key).set(value)

    def delete(self, key: str) -> None:
        self.collection.document(key).delete()

    def list_all(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for snap in self.collection.stream():
            data = snap.to_dict()
            if isinstance(data, dict):
                out[snap.id] = data
        return out

    def run_transaction(self, fn: Any) -> Any:
        @firestore.transactional
        def runner(transaction: Any) -> Any:
            return fn(_FirestoreTx(transaction, self.collection))

        return runner(self.db.transaction())


_store = FirestoreStore()
_seed = parse_seed(os.environ.get("TOKEN_KEY", ""))
app = LicenseApp(_store, seed=_seed, admin_token=os.environ.get("ADMIN_TOKEN", ""))
log.info("License server started (token_key_ready=%s)", bool(_seed))


if __name__ == "__main__":  # lokalny podgląd (na Cloud Run działa gunicorn z Procfile)
    from wsgiref.simple_server import make_server

    port = int(os.environ.get("PORT", "8080") or 8080)
    make_server("0.0.0.0", port, app).serve_forever()
