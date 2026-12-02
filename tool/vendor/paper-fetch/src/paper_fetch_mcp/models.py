from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Format = Literal["pdf", "jats_xml", "html"]
Version = Literal["published", "accepted", "preprint", "unknown"]
State = Literal["enabled", "needs_config", "disabled"]
Role = Literal["metadata", "repository", "aggregator"]
Status = Literal["resolved", "downloaded", "ambiguous", "not_found", "metadata_only", "incomplete"]
InputText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
DEFAULT_FORMATS: tuple[Format, ...] = ("pdf", "jats_xml", "html")
DEFAULT_VERSIONS: tuple[Version, ...] = ("published", "accepted")
VERSION_ORDER: tuple[Version, ...] = (*DEFAULT_VERSIONS, "preprint", "unknown")
MIME = {"pdf": "application/pdf", "jats_xml": "application/xml", "html": "text/html"}
EXTENSION = {"pdf": "pdf", "jats_xml": "xml", "html": "html"}


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Citation(InputModel):
    doi: InputText | None = None
    title: InputText | None = None
    authors: list[InputText] = Field(default_factory=list, max_length=50)
    year: int | None = Field(None, ge=1400, le=2200)
    journal: InputText | None = None
    issn: InputText | None = None
    volume: InputText | None = None
    issue: InputText | None = None
    pages: InputText | None = None
    article_number: InputText | None = None

    @model_validator(mode="after")
    def nonempty(self):
        if not any(self.model_dump().values()):
            raise ValueError("Укажите хотя бы одно поле библиографии")
        return self


class ResolveArgs(InputModel):
    query: InputText | Citation


class FetchArgs(InputModel):
    query: InputText | Citation | None = None
    candidate_id: Annotated[str, StringConstraints(pattern=r"^paper_[0-9a-f]{32}$")] | None = None
    output_dir: InputText | None = Field(
        None, description="Папка, указанная пользователем. Абсолютный путь или путь относительно корня проекта."
    )
    short_description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] | None = Field(
        None, description="Краткое описание для имени нового файла. По умолчанию формируется из заголовка статьи."
    )
    formats: list[Format] = Field(default_factory=lambda: list(DEFAULT_FORMATS), min_length=1, max_length=3)
    accepted_versions: list[Version] = Field(default_factory=lambda: list(DEFAULT_VERSIONS), min_length=1, max_length=4)

    @model_validator(mode="after")
    def validate_selection(self):
        if (self.query is None) == (self.candidate_id is None):
            raise ValueError("Укажите ровно одно из query и candidate_id")
        if len(set(self.formats)) != len(self.formats) or len(set(self.accepted_versions)) != len(self.accepted_versions):
            raise ValueError("Форматы и версии должны быть уникальны")
        return self


class SourcesArgs(InputModel):
    role: Role | None = None
    state: State | None = None


class Relation(BaseModel):
    kind: str
    identifier: str


class Article(BaseModel):
    title: str
    doi: str | None = None
    doi_original: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    archive_ids: dict[str, str] = Field(default_factory=dict)
    authors: list[str] = Field(default_factory=list)
    author_variants: list[str] = Field(default_factory=list)
    year: int | None = None
    alternate_years: list[int] = Field(default_factory=list)
    alternate_titles: list[str] = Field(default_factory=list)
    journal: str | None = None
    journal_aliases: list[str] = Field(default_factory=list)
    issn: list[str] = Field(default_factory=list)
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    article_number: str | None = None
    kind: str | None = None
    part: str | None = None
    event: str | None = None
    retracted: bool = False
    landing_url: str | None = None
    relations: list[Relation] = Field(default_factory=list)


class Candidate(BaseModel):
    candidate_id: str
    article: Article
    matched: list[str] = Field(default_factory=list)
    differing: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class Artifact(BaseModel):
    path: str
    format: Format
    mime_type: str
    byte_size: int
    sha256: str
    version: Version
    access: Literal["free"] = "free"
    license_url: str | None = None
    discovered_via: list[str]
    host: str
    landing_url: str | None = None
    file_url: str | None = None
    retrieved_at: str
    identity_evidence: list[str]


class Attempt(BaseModel):
    source: str
    outcome: str
    available_format: Format | None = None
    detail: str | None = None


class Alternative(BaseModel):
    source: str
    reason: str
    landing_url: str | None = None
    format: Format | None = None
    version: Version | None = None
    doi: str | None = None
    related_doi: str | None = None


class Action(BaseModel):
    kind: Literal["choose_candidate", "repeat_search", "open_landing", "change_formats", "change_versions", "retry"]
    url: str | None = None


class PaperResult(BaseModel):
    schema_version: Literal["1"] = "1"
    status: Status
    article: Article | None = None
    artifact: Artifact | None = None
    attempts: list[Attempt] = Field(default_factory=list)
    candidates: list[Candidate] = Field(default_factory=list)
    alternatives: list[Alternative] = Field(default_factory=list)
    next_actions: list[Action] = Field(default_factory=list)


class SourceInfo(BaseModel):
    position: int
    name: str
    role: Role
    state: State
    free_access: str
    checked_at: str


class SourcesResult(BaseModel):
    schema_version: Literal["1"] = "1"
    sources: list[SourceInfo]
