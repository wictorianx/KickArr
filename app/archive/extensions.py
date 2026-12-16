"""Load optional user extensions using ``module:ClassName`` paths."""
import importlib
import logging
from typing import Any, Dict, Iterable, List

logger = logging.getLogger(__name__)


class ExtensionManager:
    def __init__(self, config: Dict[str, Any]):
        self.extensions: List[Any] = []
        settings = config.get("extensions", {})
        if not settings.get("enabled", False):
            return

        for path in settings.get("plugins", []):
            try:
                module_name, class_name = path.split(":", 1)
                plugin_class = getattr(importlib.import_module(module_name), class_name)
                self.extensions.append(plugin_class(config))
                logger.info("Loaded extension: %s", path)
            except Exception:
                logger.exception("Could not load extension %s", path)
                if settings.get("required", False):
                    raise

    def emit(self, event: str, vod: Dict[str, Any], **context: Any) -> None:
        """Call a matching optional hook on each configured extension."""
        for extension in self.extensions:
            callback = getattr(extension, event, None)
            if callback is None:
                continue
            try:
                callback(vod, **context)
            except Exception:
                logger.exception("Extension %s failed during %s", extension.__class__.__name__, event)
                # Hooks are observational by default. Extensions can opt into
                # failure propagation when a hook must be part of the pipeline.
                if getattr(extension, "required", False):
                    raise
