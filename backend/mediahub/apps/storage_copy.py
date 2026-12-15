"""Administrator commands refer to one installed app, never to caller-selected paths."""

from typing import Literal

from pydantic import Field, StrictBool, model_validator

from mediahub.contracts import StrictModel


class StorageCopyCommand(StrictModel):
    action: Literal["check", "copy", "cancel", "activate", "recover"]
    storageId: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9._:-]{1,80}$")
    folder: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}$")
    operationId: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    confirm: StrictBool = False

    @model_validator(mode="after")
    def command(self):
        required = {
            "check": {"action", "storageId", "folder"},
            "cancel": {"action", "operationId"},
            "copy": {"action", "operationId", "sha256", "confirm"},
            "activate": {"action", "operationId", "sha256", "confirm"},
            "recover": {"action", "operationId", "confirm"},
        }[self.action]
        if self.model_fields_set != required or any(not getattr(self, field) for field in required):
            raise ValueError("Confirm the exact operation on the selected folder.")
        return self
