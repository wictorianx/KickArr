from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Protocol


@dataclass
class ArchiveResult:
    """Stable result shape shared by archive destination adapters."""

    backend: str
    remote_id: Optional[str] = None
    message_id: Optional[str] = None
    chat_id: Optional[str] = None
    message_url: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


class PermanentArchiveError(RuntimeError):
    """An archive failure that another identical attempt will not fix."""


class ArchiveBackend(Protocol):
    """Interface for upload destinations; implement upload and optional restore."""

    name: str

    def upload(self, file_path: str, vod: Dict[str, Any]) -> ArchiveResult:
        ...

    def download(self, remote_id: str, destination: str) -> str:
        ...
