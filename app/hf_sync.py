"""Synchronizacja bazy bota z prywatnym repozytorium datasetow Hugging Face.

Dla wdrozenia na Hugging Face Spaces (darmowy kontener w chmurze): dysk Space'a jest ulotny,
wiec baza (filtry, uzytkownicy, ciasteczka Vinted, seen) jest pobierana przy starcie i
wysylana z powrotem co kilka minut, gdy sie zmieni.

Wlaczane, gdy ustawione sa HF_SYNC_REPO (np. "uzytkownik/vinted-bot-data") oraz HF_TOKEN.
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
import threading
from pathlib import Path

log = logging.getLogger(__name__)


class HFSync:
    def __init__(self, db_path: str | Path, repo: str, token: str, interval: float = 300.0):
        self.db_path = Path(db_path)
        self.repo = repo
        self.token = token
        self.interval = max(30.0, float(interval))
        self.filename = self.db_path.name
        self._last_sig: tuple[int, int] | None = None
        self._stop = threading.Event()

    # ---------------------------------------------------------------- download
    def download(self) -> bool:
        """Pull the newest bot.db from the dataset repo (called once before DB init)."""
        try:
            from huggingface_hub import hf_hub_download
        except Exception as exc:  # huggingface_hub not installed
            log.info("HF sync: huggingface_hub unavailable (%s)", exc)
            return False
        try:
            local = hf_hub_download(
                repo_id=self.repo,
                repo_type="dataset",
                filename=self.filename,
                token=self.token,
            )
        except Exception as exc:
            log.info("HF sync: no remote DB yet (%s)", exc.__class__.__name__)
            return False
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            for suffix in ("-wal", "-shm"):
                side = Path(str(self.db_path) + suffix)
                if side.exists():
                    side.unlink()
            shutil.copyfile(local, self.db_path)
            log.info("HF sync: downloaded DB from %s (%d bytes)", self.repo, self.db_path.stat().st_size)
            return True
        except Exception as exc:
            log.warning("HF sync: could not copy downloaded DB: %s", exc)
            return False

    # ------------------------------------------------------------------ upload
    def upload(self, force: bool = False) -> bool:
        if not self.db_path.exists():
            return False
        try:
            stat = self.db_path.stat()
            sig = (stat.st_size, stat.st_mtime_ns)
            if not force and sig == self._last_sig:
                return False
            # fold the WAL back into the main file so the uploaded copy is complete
            conn = sqlite3.connect(str(self.db_path), timeout=15)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
            from huggingface_hub import HfApi

            HfApi(token=self.token).upload_file(
                path_or_fileobj=str(self.db_path),
                path_in_repo=self.filename,
                repo_id=self.repo,
                repo_type="dataset",
                commit_message="bot.db sync",
            )
            self._last_sig = sig
            log.info("HF sync: uploaded DB to %s", self.repo)
            return True
        except Exception as exc:
            log.warning("HF sync: upload failed: %s", exc)
            return False

    # -------------------------------------------------------------------- loop
    def start(self) -> None:
        threading.Thread(target=self._loop, name="hf-sync", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.upload()
            except Exception:
                log.exception("HF sync loop error")
