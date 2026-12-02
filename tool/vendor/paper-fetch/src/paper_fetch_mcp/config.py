import os
import re
from dataclasses import dataclass, field
from pathlib import Path


def project_root():
    source = Path(__file__).resolve().parents[2]
    return source if (source / "pyproject.toml").is_file() else Path.cwd()


def output_directory(value):
    try:
        path = Path(value).expanduser()
        if path.is_absolute():
            return path.resolve()
        root = project_root()
        destination = (root / path).resolve()
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Некорректный путь output_dir") from None
    if not destination.is_relative_to(root):
        raise ValueError("Относительный output_dir должен находиться внутри проекта")
    return destination


@dataclass(frozen=True)
class Settings:
    library: Path
    email: str | None = None
    source_timeout: float = 15
    total_timeout: float = 90
    max_bytes: int = 100 * 1024 * 1024
    negative_ttl: int = 300
    candidate_ttl: int = 1800
    disabled: frozenset[str] = frozenset()
    openalex_api_key: str | None = field(default=None, repr=False)
    core_api_key: str | None = field(default=None, repr=False)
    semantic_scholar_api_key: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls):
        email = os.getenv("PAPER_FETCH_EMAIL", "").strip() or None
        if email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise ValueError("PAPER_FETCH_EMAIL must be a contact email address")
        library = Path(os.getenv("PAPER_FETCH_LIBRARY", str(project_root() / "paper"))).expanduser()
        if not library.is_absolute():
            raise ValueError("PAPER_FETCH_LIBRARY must be an absolute path")
        return cls(
            library=library,
            email=email,
            source_timeout=positive_env("PAPER_FETCH_SOURCE_TIMEOUT", 15.0),
            total_timeout=positive_env("PAPER_FETCH_TOTAL_TIMEOUT", 90.0),
            max_bytes=positive_env("PAPER_FETCH_MAX_BYTES", 100 * 1024 * 1024),
            disabled=frozenset(os.getenv("PAPER_FETCH_DISABLED", "").replace(",", " ").split()),
            openalex_api_key=api_key("OPENALEX"),
            core_api_key=api_key("CORE"),
            semantic_scholar_api_key=api_key("SEMANTIC_SCHOLAR"),
        )


def positive_env(name, default):
    value = type(default)(os.getenv(name, str(default)))
    if not 0 < value < float("inf"):
        raise ValueError(f"{name} must be positive and finite")
    return value


def api_key(service):
    return os.getenv(f"PAPER_FETCH_{service}_API_KEY", "").strip() or None
