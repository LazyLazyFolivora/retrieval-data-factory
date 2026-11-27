from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

ROOT = Path(__file__).resolve().parents[2]


class ModelSettings(BaseModel):
    base_url: str = "http://127.0.0.1:8000/v1"
    model: str = "Qwen3.6-FP8"
    api_key_env: str = "FACTORY_MODEL_API_KEY"
    context_window: int = Field(default=131072, ge=4096)
    work_tokens: int = Field(default=48000, ge=1024)
    output_tokens: int = Field(default=8192, ge=256)
    safety_tokens: int = Field(default=4096, ge=256)
    timeout: int = Field(default=180, ge=5, le=900)
    max_concurrent_requests: int = Field(default=2, ge=1, le=16)
    tokenize_url: str = ""
    extra_body: dict[str, Any] = Field(default_factory=lambda: {"chat_template_kwargs": {"enable_thinking": False}})

    @model_validator(mode="after")
    def valid_budget(self) -> ModelSettings:
        if self.work_tokens + self.output_tokens + self.safety_tokens > self.context_window:
            raise ValueError("Model input, output and safety budgets exceed context_window")
        return self


class SourceSettings(BaseModel):
    enabled: bool = True
    base_url: str = ""
    path: str = ""
    api_key_env: str = ""
    knowledge_base_ids: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)


DEFAULT_SOURCES = {
    "primekg": SourceSettings(),
    "ctd": SourceSettings(),
    "pubmed": SourceSettings(base_url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils"),
    "europe_pmc": SourceSettings(base_url="https://www.ebi.ac.uk/europepmc/webservices/rest"),
    "pubtator": SourceSettings(base_url="https://www.ncbi.nlm.nih.gov/research/pubtator3-api"),
    "hgnc": SourceSettings(base_url="https://rest.genenames.org"),
    "ncbi_gene": SourceSettings(base_url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils"),
    "ensembl": SourceSettings(base_url="https://rest.ensembl.org"),
    "doi_fulltext": SourceSettings(),
    "web": SourceSettings(base_url="https://html.duckduckgo.com/html/", extra={"driver": "duckduckgo"}),
    "fda_labels": SourceSettings(base_url="https://api.fda.gov/drug/label.json"),
    "fda_approvals": SourceSettings(base_url="https://api.fda.gov/drug/drugsfda.json"),
}


class DatabaseSettings(BaseModel):
    url_env: str = "FACTORY_DATABASE_URL"
    schema_name: str = Field(default="retrieval_factory", pattern=r"^[a-z][a-z0-9_]{0,45}$")

    @property
    def url(self) -> str:
        value = os.environ.get(self.url_env, "")
        if not value:
            raise ValueError(f"Set {self.url_env} in the environment or project .env (PostgreSQL required)")
        return value


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace: str = "workspace"
    database: DatabaseSettings = Field(default_factory=lambda: DatabaseSettings())
    model: ModelSettings = Field(default_factory=ModelSettings)
    sources: dict[str, SourceSettings] = Field(
        default_factory=lambda: {k: v.model_copy(deep=True) for k, v in DEFAULT_SOURCES.items()}
    )
    embedded_worker: bool = True
    worker_concurrency: int = Field(default=3, ge=1, le=16)
    allowed_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"])

    @property
    def workspace_path(self) -> Path:
        path = Path(os.environ.get("FACTORY_WORKSPACE", self.workspace)).expanduser()
        return path.resolve() if path.is_absolute() else (ROOT / path).resolve()

    @property
    def source_proxy(self) -> str:
        return os.environ.get("FACTORY_SOURCE_PROXY", "").strip()

    @property
    def source_proxy_sources(self) -> set[str]:
        if not self.source_proxy:
            return set()
        names = os.environ.get("FACTORY_SOURCE_PROXY_SOURCES", "hgnc,ensembl,europe_pmc")
        return {name.strip() for name in names.split(",") if name.strip()}


def config_path() -> Path:
    return Path(os.environ.get("FACTORY_CONFIG", ROOT / "config.local.json")).resolve()


def load_settings() -> Settings:
    # dotenv is deliberately small: values are literal, never evaluated as shell code.
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))
    path = config_path()
    payload = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    sources = {k: v.model_dump() for k, v in DEFAULT_SOURCES.items()}
    sources.update(payload.get("sources", {}))
    payload["sources"] = sources
    result = Settings.model_validate(payload)
    if result.model.work_tokens + result.model.output_tokens + result.model.safety_tokens > result.model.context_window:
        raise ValueError("Model input, output and safety budgets exceed context_window")
    return result


def save_settings(settings: Settings) -> None:
    settings = Settings.model_validate(settings.model_dump())
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix("." + uuid4().hex + ".tmp")
    temporary.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
    temporary.replace(path)
