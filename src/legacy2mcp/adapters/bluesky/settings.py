"""Settings for public Bluesky reads."""

from pydantic import BaseModel, Field, HttpUrl, TypeAdapter, field_validator

from legacy2mcp.config_base import PositiveFiniteFloat


class BlueskyAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    service: str = "https://public.api.bsky.app"
    max_results: int = Field(default=25, ge=1, le=100)
    timeout_seconds: PositiveFiniteFloat = 10

    @field_validator("service")
    @classmethod
    def validate_service(cls, value: str) -> str:
        url = TypeAdapter(HttpUrl).validate_python(value)
        if url.username or url.password or url.query is not None or url.fragment is not None:
            raise ValueError("Use a service URL without credentials, query or fragment.")
        return str(url).rstrip("/")
