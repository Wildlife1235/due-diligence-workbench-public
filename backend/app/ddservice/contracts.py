from dataclasses import asdict, dataclass, field
from typing import Any


class CapabilityError(RuntimeError):
    """Controlled error; messages must not include provider payload or secrets."""


@dataclass
class Block:
    block_id: str
    text: str
    method: str
    page: int | None = None
    locator: str | None = None


@dataclass
class ParsedDocument:
    file_id: str
    sha256: str
    filename: str
    profile: str
    blocks: list[Block] = field(default_factory=list)
    expected_pages: int | None = None
    processed_pages: list[int] = field(default_factory=list)
    failed_pages: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    status: str = "partial"
    elapsed_ms: int = 0
    parser_version: str = "0.5.0"
    timings: dict[str, float] = field(default_factory=dict)
    failed_units: list[dict] = field(default_factory=list)
    assets: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
