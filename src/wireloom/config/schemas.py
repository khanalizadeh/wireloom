"""Typed configuration shared across providers."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

Name = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
PluginModule = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z_][a-zA-Z_0-9]*(\.[a-zA-Z_][a-zA-Z_0-9]*)*$")]


class _ConfigModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _ModuleConfig(_ConfigModel):
    type: Name
    options: dict[str, JsonValue] = Field(default_factory=dict, repr=False)


class SourceConfig(_ModuleConfig):
    interval_seconds: int = Field(gt=0)


class ProcessorConfig(_ModuleConfig):
    pass


class DeliveryConfig(_ConfigModel):
    mode: Literal["individual", "digest"] = "individual"
    interval_seconds: int | None = Field(default=None, gt=0)
    batch_size: int | None = Field(default=None, ge=2)


class PublisherConfig(_ModuleConfig):
    delivery: DeliveryConfig = Field(default_factory=DeliveryConfig)


class SourceReference(_ConfigModel):
    source: Name
    processors: list[ProcessorConfig] = Field(default_factory=list)


class FeedConfig(_ConfigModel):
    sources: list[SourceReference] = Field(min_length=1)
    processors: list[ProcessorConfig] = Field(default_factory=list)
    publishers: list[Name] = Field(min_length=1)


class StorageConfig(_ConfigModel):
    path: NonBlank = "./data/wireloom.sqlite3"


class RetryConfig(_ConfigModel):
    max_attempts: int = Field(default=3, ge=1)
    initial_delay_seconds: float = Field(default=2, gt=0, allow_inf_nan=False)
    max_delay_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_delay_range(self) -> "RetryConfig":
        if self.max_delay_seconds < self.initial_delay_seconds:
            raise ValueError("max_delay_seconds must be at least initial_delay_seconds")
        return self


class EngineConfig(_ConfigModel):
    max_concurrent_sources: int = Field(default=4, ge=1)
    request_timeout_seconds: float = Field(default=20, gt=0, allow_inf_nan=False)
    retry: RetryConfig = Field(default_factory=RetryConfig)


class WireloomConfig(_ConfigModel):
    version: int = Field(ge=1, le=1)
    plugins: list[PluginModule] = Field(default_factory=list)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    engine: EngineConfig = Field(default_factory=EngineConfig)
    sources: dict[Name, SourceConfig] = Field(min_length=1)
    publishers: dict[Name, PublisherConfig] = Field(min_length=1)
    feeds: dict[Name, FeedConfig] = Field(min_length=1)
