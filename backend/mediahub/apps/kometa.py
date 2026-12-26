"""Small, closed rule vocabulary. Neither YAML nor Docker options cross the API."""

import re
from typing import Literal

from pydantic import Field, SecretStr, model_validator

from mediahub.contracts import StrictModel

Rule = Literal[
    "popular", "new", "friday", "atmos", "vision", "transformers", "imdb", "christmas", "custom"
]


class Collection(StrictModel):
    rule: Rule
    name: str = Field(min_length=1, max_length=70, pattern=r"^[\p{L}\p{N}][\p{L}\p{N} &'’.()!+-]*$")
    home: bool = True
    ids: list[int] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def check_rule(self):
        if self.name.strip() != self.name or self.name.endswith("."):
            raise ValueError("Invalid title")
        if (
            bool(self.ids) != (self.rule in {"transformers", "custom"})
            or len(set(self.ids)) != len(self.ids)
            or any(i < 1 or i > 99999999 for i in self.ids)
        ):
            raise ValueError("Use unique TMDB movie IDs for a film series")
        return self


class KometaSettings(StrictModel):
    library: str = Field(pattern=r"^[1-9][0-9]{0,9}$")
    collections: list[Collection] = Field(min_length=1, max_length=24)
    daily: bool = False
    hour: int = Field(default=4, ge=0, le=23)
    posters: bool = False
    recentDays: int = Field(default=90, ge=1, le=365)
    maxMinutes: int = Field(default=120, ge=60, le=300)

    @model_validator(mode="after")
    def unique(self):
        if len({c.name.casefold() for c in self.collections}) != len(self.collections):
            raise ValueError("Choose different collection names")
        return self


class KometaCommand(StrictModel):
    action: Literal["save", "run", "stop", "forget"]
    settings: KometaSettings | None = None
    key: SecretStr | None = None

    @model_validator(mode="after")
    def check_command(self):
        if (self.action == "save") != (self.settings is not None) or (
            self.key is not None
            and (
                self.action != "save"
                or not re.fullmatch(r"[a-fA-F0-9]{32}", self.key.get_secret_value())
            )
        ):
            raise ValueError("Invalid Kometa settings or TMDB key")
        return self
