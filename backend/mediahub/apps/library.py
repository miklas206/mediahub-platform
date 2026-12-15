"""Library requests carry opaque mount identities, never a caller-provided base path."""

import hashlib
import re
from pathlib import PurePosixPath
from typing import Literal

from pydantic import Field, SecretStr, model_validator

from mediahub.contracts import StrictModel

ID = r"^[0-9a-f]{64}$"
VIDEO = re.compile(r".+\.(?:mp4|m4v|mkv|avi|webm|mov|mpg|mpeg|m2ts|ts|wmv|flv)$", re.I)


def fingerprint(source: str) -> str:
    return hashlib.sha256(source.encode()).hexdigest()


def safe_path(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= 1024
        and not PurePosixPath(value).is_absolute()
        and "\\" not in value
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
        and all(part and not part.startswith(".") for part in value.split("/"))
    )


class LibraryRequest(StrictModel):
    purpose: Literal["download", "upload"] = "download"
    provider: Literal["plex", "jellyfin"]
    action: Literal["list", "scan", "check", "jellyfin-all"] = "list"
    choice: str | None = Field(default=None, pattern=ID)
    file: str | None = Field(default=None, max_length=1024)
    offset: int = Field(default=0, ge=0, le=1_000_000, strict=True)

    @model_validator(mode="after")
    def valid_file(self):
        if self.action == "list":
            if self.choice or self.file is not None or self.offset:
                raise ValueError("Choose a library first")
        elif not self.choice or not safe_path(self.file) or not VIDEO.fullmatch(self.file):
            raise ValueError("Choose an existing media file")
        if self.action == "jellyfin-all" and self.provider != "jellyfin":
            raise ValueError("Jellyfin confirmation required")
        if self.action != "check" and self.offset:
            raise ValueError("Unexpected cursor")
        return self


class LibrarySource(StrictModel):
    location: str = Field(pattern=r"^[a-zA-Z0-9-]{1,64}$")
    root: str = Field(pattern=ID)
    prefix: Literal["", "MediaUpload", "files"] = ""


class AgentLibraryRequest(LibraryRequest):
    sources: list[LibrarySource] = Field(max_length=32)


class LibraryKey(StrictModel):
    key: SecretStr = Field(min_length=16, max_length=128)
