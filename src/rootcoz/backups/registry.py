"""Backup destination plugin registry and declarative settings derivation.

Mirrors :mod:`rootcoz.auth.sso`: every registered :class:`BackupDestination`
declares its own ``settings_fields`` and ``sensitive_settings``, so
``settings_registry.py`` derives Server Settings metadata automatically.
Adding a future cloud plugin (``s3``, ``gdrive``, etc.) takes one plugin module
and one entry in :data:`BACKUP_DESTINATION_CLASSES`.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rootcoz.backups.base import (
    BackupConfigError,
    BackupDestination,
    BackupDestinationError,
)
from rootcoz.backups.local import LocalBackupDestination

if TYPE_CHECKING:
    from rootcoz.config import Settings

#: Every registered backup destination plugin, in display order.
BACKUP_DESTINATION_CLASSES: tuple[type[BackupDestination], ...] = (
    LocalBackupDestination,
)

#: Lookup by machine name.
DESTINATION_BY_NAME: dict[str, type[BackupDestination]] = {
    cls.name: cls for cls in BACKUP_DESTINATION_CLASSES
}


def backup_destination_names(
    destinations: Sequence[type[BackupDestination]] | None = None,
) -> tuple[str, ...]:
    """Return registered destination plugin names in display order."""
    classes = BACKUP_DESTINATION_CLASSES if destinations is None else destinations
    return tuple(cls.name for cls in classes)


def backup_destination_settings(
    destinations: Sequence[type[BackupDestination]] | None = None,
) -> tuple[str, ...]:
    """Return all Settings field names declared by registered backup destinations."""
    classes = BACKUP_DESTINATION_CLASSES if destinations is None else destinations
    return tuple(
        field_name
        for cls in classes
        for field_name in getattr(cls, "settings_fields", ())
    )


def backup_destination_sensitive_settings(
    destinations: Sequence[type[BackupDestination]] | None = None,
) -> frozenset[str]:
    """Return sensitive Settings field names declared by backup destinations."""
    classes = BACKUP_DESTINATION_CLASSES if destinations is None else destinations
    return frozenset(
        field_name
        for cls in classes
        for field_name in getattr(cls, "sensitive_settings", ())
    )


def backup_destination_restart_required_settings(
    destinations: Sequence[type[BackupDestination]] | None = None,
) -> frozenset[str]:
    """Return restart-required Settings field names declared by backup destinations."""
    classes = BACKUP_DESTINATION_CLASSES if destinations is None else destinations
    return frozenset(
        field_name
        for cls in classes
        for field_name in getattr(cls, "restart_required_settings", ())
    )


def get_destination_class(name: str) -> type[BackupDestination] | None:
    """Look up a destination plugin class by machine name (case-insensitive)."""
    cleaned = (name or "").strip().lower()
    return DESTINATION_BY_NAME.get(cleaned)


def get_destination(
    name: str,
    settings: Settings,
    *,
    db_path: Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> BackupDestination:
    """Instantiate a registered destination plugin or raise :class:`BackupConfigError`."""
    cls = get_destination_class(name)
    if cls is None:
        known = ", ".join(backup_destination_names())
        raise BackupConfigError(
            f"Unknown backup destination {name!r} (known: {known})",
            reason="unknown_destination",
        )
    return cls.from_settings(settings, db_path=db_path, overrides=overrides)


def list_destinations(
    settings: Settings,
    *,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return discovery metadata and current configuration readiness for every plugin."""
    items: list[dict[str, Any]] = []
    for cls in BACKUP_DESTINATION_CLASSES:
        instance = cls.from_settings(settings, db_path=db_path)
        configured = True
        config_error: str | None = None
        try:
            instance.validate_config()
        except (BackupConfigError, BackupDestinationError, OSError) as exc:
            configured = False
            config_error = str(exc)
        items.append(
            {
                "name": cls.name,
                "display_name": cls.display_name or cls.name,
                "settings_fields": list(cls.settings_fields),
                "configured": configured,
                "config_error": config_error,
            }
        )
    return items
