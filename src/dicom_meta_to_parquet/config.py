"""Optional TOML configuration."""

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .schema import SCALARS


@dataclass
class Config:
    deny: list = field(default_factory=list)
    types: dict = field(default_factory=dict)
    rendering: list = field(default_factory=list)
    categorical_ratio: float = 0.5

    def override(self, *names: str) -> str | None:
        """First override matching a dotted path, column name or keyword."""
        return next((self.types[n] for n in names if n in self.types), None)


def load(path: Path | None) -> Config:
    if path is None:
        return Config()
    data = tomllib.loads(Path(path).read_text())
    unknown = set(data) - set(Config.__dataclass_fields__)
    if unknown:
        raise ValueError(f"unknown config keys: {', '.join(sorted(unknown))}")
    config = Config(**data)
    for name, type_name in config.types.items():
        if type_name not in SCALARS or type_name == "bulk":
            allowed = ", ".join(sorted(set(SCALARS) - {"bulk"}))
            raise ValueError(f"types.{name}: {type_name!r} is not one of {allowed}")
    return config
