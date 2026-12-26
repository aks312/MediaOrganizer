"""Profile registry for safe, fully isolated MediaVault libraries inside one desktop app.

Default profile invariant:
    The built-in ``default`` profile always has ``data_dir = None`` and resolves directly
    to ``base_dir`` (``%LOCALAPPDATA%\\MediaVault`` on Windows). Existing ``mediavault.db``
    and ``settings.json`` files are NEVER moved, renamed, copied, or mutated.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .logging_config import get_logger
from .paths import get_default_data_dir, is_subpath
from .trash import move_to_recycle_bin

logger = get_logger(__name__)

DEFAULT_PROFILE_ID = "default"
DEFAULT_PROFILE_NAME = "Default (My Media)"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug[:40] or "profile"


@dataclass(slots=True, frozen=True)
class ProfileRecord:
    """One isolated MediaVault library profile entry in ``profiles.json``."""

    id: str
    name: str
    data_dir: str | None = None
    is_default: bool = False
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ProfileRecord:
        pid = str(raw.get("id") or "").strip()
        is_def = bool(raw.get("is_default", False)) or pid == DEFAULT_PROFILE_ID
        return cls(
            id=DEFAULT_PROFILE_ID if is_def else pid,
            name=str(raw.get("name") or (DEFAULT_PROFILE_NAME if is_def else pid)).strip(),
            data_dir=None if is_def else (str(raw["data_dir"]).strip() if raw.get("data_dir") else None),
            is_default=is_def,
            created_at=str(raw.get("created_at") or _utc_now_iso()),
        )


def _safe_remove_catalog_entries(
    target_dir: Path,
    profiles_root: Path,
    trash_fn: Callable[[str | Path], None] | None = None,
) -> None:
    """Remove only catalog artifacts (never user media folders).

    When ``target_dir`` lives strictly under ``<base_dir>/profiles/``, moves the profile
    folder to the Recycle Bin. For custom storage directories outside ``profiles/``,
    targets ONLY ``mediavault.db*``, ``settings.json``, and ``logs/``.
    """
    recycler = trash_fn or move_to_recycle_bin
    if not target_dir.exists():
        return

    if is_subpath(target_dir, profiles_root) and target_dir.resolve() != profiles_root.resolve():
        try:
            recycler(target_dir)
            return
        except Exception as exc:
            logger.warning("Recycle Bin unavailable for profile folder %s (%s); removing catalog files only.", target_dir, exc)

    # Strict allowlist: never delete arbitrary files inside a custom folder.
    allowlisted_files = (
        target_dir / "mediavault.db",
        target_dir / "mediavault.db-wal",
        target_dir / "mediavault.db-shm",
        target_dir / "settings.json",
    )
    for fpath in allowlisted_files:
        if fpath.is_file():
            try:
                recycler(fpath)
            except Exception as exc:
                logger.warning("Recycle Bin failed for %s (%s); removing file directly.", fpath, exc)
                with contextlib.suppress(OSError):
                    fpath.unlink()

    logs_dir = target_dir / "logs"
    if logs_dir.is_dir():
        try:
            recycler(logs_dir)
        except Exception:
            import shutil

            shutil.rmtree(logs_dir, ignore_errors=True)

    # Remove empty directory only if it lives inside profiles_root.
    if is_subpath(target_dir, profiles_root):
        try:
            if target_dir.is_dir() and not any(target_dir.iterdir()):
                target_dir.rmdir()
        except OSError:
            pass


class ProfileManager:
    """Manages isolated MediaVault profiles via ``profiles.json`` with strict safety locks."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        create_if_missing: bool = True,
    ) -> None:
        self.base_dir = (base_dir if base_dir is not None else get_default_data_dir()).resolve()
        self.registry_path = self.base_dir / "profiles.json"
        self.profiles_root = self.base_dir / "profiles"
        self._active_id: str = DEFAULT_PROFILE_ID
        self._profiles: list[ProfileRecord] = []
        self._load(create_if_missing=create_if_missing)

    def _default_record(self) -> ProfileRecord:
        return ProfileRecord(
            id=DEFAULT_PROFILE_ID,
            name=DEFAULT_PROFILE_NAME,
            data_dir=None,
            is_default=True,
            created_at=_utc_now_iso(),
        )

    def _load(self, *, create_if_missing: bool) -> None:
        if not self.registry_path.is_file():
            self._active_id = DEFAULT_PROFILE_ID
            self._profiles = [self._default_record()]
            if create_if_missing:
                self._save()
            return

        try:
            raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("profiles.json root must be a JSON object.")
            loaded: list[ProfileRecord] = []
            seen_ids: set[str] = set()
            for item in raw.get("profiles") or []:
                if not isinstance(item, dict):
                    continue
                rec = ProfileRecord.from_dict(item)
                if not rec.id or rec.id in seen_ids:
                    continue
                seen_ids.add(rec.id)
                loaded.append(rec)

            # Guarantee built-in default profile always exists and points to base_dir.
            if DEFAULT_PROFILE_ID not in seen_ids:
                loaded.insert(0, self._default_record())
            else:
                loaded = [
                    ProfileRecord(
                        id=DEFAULT_PROFILE_ID,
                        name=p.name or DEFAULT_PROFILE_NAME,
                        data_dir=None,
                        is_default=True,
                        created_at=p.created_at,
                    )
                    if p.id == DEFAULT_PROFILE_ID
                    else p
                    for p in loaded
                ]

            self._profiles = loaded
            req_active = str(raw.get("active_profile_id") or DEFAULT_PROFILE_ID).strip()
            self._active_id = req_active if any(p.id == req_active for p in self._profiles) else DEFAULT_PROFILE_ID
        except Exception as exc:
            logger.warning("Failed to parse %s (%s); keeping default profile intact.", self.registry_path, exc)
            self._active_id = DEFAULT_PROFILE_ID
            self._profiles = [self._default_record()]

    def _save(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "active_profile_id": self._active_id,
            "profiles": [p.to_dict() for p in self._profiles],
        }
        tmp_path = self.registry_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.registry_path)

    @property
    def active_profile_id(self) -> str:
        return self._active_id

    def list_profiles(self) -> list[ProfileRecord]:
        return list(self._profiles)

    def get_profile(self, id_or_name: str) -> ProfileRecord | None:
        key = id_or_name.strip().lower()
        if not key:
            return None
        for p in self._profiles:
            if p.id.lower() == key:
                return p
        for p in self._profiles:
            if p.name.lower() == key:
                return p
        return None

    def get_active_profile(self) -> ProfileRecord:
        found = self.get_profile(self._active_id)
        if found is not None:
            return found
        return self._profiles[0]

    def resolve_data_dir(self, profile_or_id: ProfileRecord | str) -> Path:
        rec = profile_or_id if isinstance(profile_or_id, ProfileRecord) else self.get_profile(profile_or_id)
        if rec is None or rec.is_default or not rec.data_dir:
            return self.base_dir
        return Path(rec.data_dir).expanduser().resolve()

    def db_size_bytes(self, profile_or_id: ProfileRecord | str) -> int:
        db_file = self.resolve_data_dir(profile_or_id) / "mediavault.db"
        try:
            return int(db_file.stat().st_size) if db_file.is_file() else 0
        except OSError:
            return 0

    def set_active_profile(self, profile_id: str) -> ProfileRecord:
        rec = self.get_profile(profile_id)
        if rec is None:
            raise ValueError(f"Profile '{profile_id}' does not exist.")
        self._active_id = rec.id
        self._save()
        return rec

    def create_profile(
        self,
        name: str,
        custom_dir: str | Path | None = None,
    ) -> ProfileRecord:
        """Create a new isolated library profile with its own DB, settings, and logs."""
        cleaned = name.strip()
        if not cleaned:
            raise ValueError("Profile name cannot be empty.")
        if any(p.name.lower() == cleaned.lower() for p in self._profiles):
            raise ValueError(f"A profile named '{cleaned}' already exists.")

        base_slug = _slugify(cleaned)
        slug = base_slug
        existing_ids = {p.id.lower() for p in self._profiles}
        counter = 2
        while slug.lower() in existing_ids or slug.lower() == DEFAULT_PROFILE_ID:
            slug = f"{base_slug}-{counter}"
            counter += 1

        if custom_dir is not None and str(custom_dir).strip():
            target_dir = Path(custom_dir).expanduser().resolve()
            if target_dir == self.base_dir:
                raise ValueError(
                    "Custom profile folder cannot be the same as the Default library directory."
                )
            for existing in self._profiles:
                if self.resolve_data_dir(existing) == target_dir:
                    raise ValueError(
                        f"Folder '{target_dir}' is already used by profile '{existing.name}'."
                    )
            stored_dir: str | None = str(target_dir)
        else:
            target_dir = (self.profiles_root / slug).resolve()
            stored_dir = str(target_dir)

        target_dir.mkdir(parents=True, exist_ok=True)
        record = ProfileRecord(
            id=slug,
            name=cleaned,
            data_dir=stored_dir,
            is_default=False,
            created_at=_utc_now_iso(),
        )
        self._profiles.append(record)
        self._save()
        logger.info("Created isolated profile '%s' (%s) at %s", record.name, record.id, target_dir)
        return record

    def rename_profile(self, profile_id: str, new_name: str) -> ProfileRecord:
        """Rename a profile's display label without moving its DB folder on disk."""
        cleaned = new_name.strip()
        if not cleaned:
            raise ValueError("Profile name cannot be empty.")
        rec = self.get_profile(profile_id)
        if rec is None:
            raise ValueError(f"Profile '{profile_id}' does not exist.")
        if any(p.id != rec.id and p.name.lower() == cleaned.lower() for p in self._profiles):
            raise ValueError(f"A profile named '{cleaned}' already exists.")

        updated = ProfileRecord(
            id=rec.id,
            name=cleaned,
            data_dir=rec.data_dir,
            is_default=rec.is_default,
            created_at=rec.created_at,
        )
        self._profiles = [updated if p.id == rec.id else p for p in self._profiles]
        self._save()
        return updated

    def delete_profile(
        self,
        profile_id: str,
        *,
        delete_catalog_files: bool = True,
        trash_fn: Callable[[str | Path], None] | None = None,
    ) -> None:
        """Delete an inactive, non-default profile (never touches user media folders)."""
        rec = self.get_profile(profile_id)
        if rec is None:
            raise ValueError(f"Profile '{profile_id}' does not exist.")
        if rec.is_default or rec.id == DEFAULT_PROFILE_ID:
            raise ValueError("The built-in Default profile cannot be deleted.")
        if rec.id == self._active_id:
            raise ValueError("Cannot delete the currently active profile. Switch to another profile first.")

        target_dir = self.resolve_data_dir(rec)
        self._profiles = [p for p in self._profiles if p.id != rec.id]
        self._save()

        if delete_catalog_files and target_dir != self.base_dir:
            _safe_remove_catalog_entries(target_dir, self.profiles_root, trash_fn=trash_fn)
        logger.info("Deleted profile '%s' (%s); delete_catalog_files=%s", rec.name, rec.id, delete_catalog_files)
