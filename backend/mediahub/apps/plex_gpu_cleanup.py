from pydantic import Field

from mediahub.contracts import StrictModel


class AdapterVersions(StrictModel):
    revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    confirm: bool = False
