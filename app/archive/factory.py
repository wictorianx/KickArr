"""Construct configured archive destinations."""
import importlib
import logging
from typing import Any, Dict, List, Tuple

from app.archive.telegram_mtproto import TelegramMTProtoUploader

logger = logging.getLogger(__name__)


BUILTIN_BACKENDS = {"telegram_mtproto": TelegramMTProtoUploader}

BOT_API_BACKENDS = ("telegram", "telegram_bot_api")  # Old aliases remain supported.


def create_backends(config: Dict[str, Any]) -> List[Tuple[Any, bool]]:
    """Return enabled adapters paired with whether their failure is fatal."""
    archive_settings = config.get("archive", {})
    backend_settings = archive_settings.get("backends", [{"type": "telegram_mtproto", "enabled": True}])
    result: List[Tuple[Any, bool]] = []

    for entry in backend_settings:
        if isinstance(entry, str):
            entry = {"type": entry}
        if not entry.get("enabled", True):
            continue
        backend_type = entry.get("type")
        try:
            if backend_type in BUILTIN_BACKENDS:
                backend = BUILTIN_BACKENDS[backend_type](config, entry)
            elif backend_type in BOT_API_BACKENDS:
                # Load the higher-footprint HTTP client only if explicitly selected.
                from app.archive.telegram import TelegramUploader
                backend = TelegramUploader(config, entry)
            elif backend_type == "plugin":
                module_name, class_name = entry["class"].split(":", 1)
                backend_class = getattr(importlib.import_module(module_name), class_name)
                backend = backend_class(config, entry)
            else:
                raise ValueError("Unknown archive backend: %s" % backend_type)
            result.append((backend, bool(entry.get("required", True))))
            logger.info("Enabled archive backend: %s", getattr(backend, "name", backend_type))
        except Exception:
            logger.exception("Could not initialize archive backend %s", backend_type)
            if entry.get("required", True):
                raise

    if not result:
        raise ValueError("No archive backends are enabled")
    names = [getattr(backend, "name", backend.__class__.__name__) for backend, _ in result]
    if len(names) != len(set(names)):
        raise ValueError("Each enabled archive backend must have a unique name")
    if not any(required for _, required in result):
        raise ValueError("At least one enabled archive backend must be marked required")
    return result
