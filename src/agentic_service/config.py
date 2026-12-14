"""Configuration management for agentic service."""

from functools import cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Service configuration from environment."""

    # API URLs
    ticket_api_url: str = "http://localhost:5000"
    odoo_bridge_url: str = ""

    # API Keys
    ticket_api_key: str = ""
    odoo_bridge_api_key: str = ""
    api_key: SecretStr = SecretStr("")
    # Shared credential Prometheus sends as a bearer token on /metrics (T-52).
    # Unset means "refuse to serve", not "serve to everyone".
    metrics_token: SecretStr = SecretStr("")

    # API server
    api_host: str = "0.0.0.0"
    api_port: int = 3001
    # Interactive docs and the OpenAPI schema are off unless asked for. They cost
    # nothing to disable and hand an unauthenticated caller a complete map of the
    # API (DAST D-06). Set API_DOCS_ENABLED=1 for local exploration.
    api_docs_enabled: bool = False

    # HTTP client timeout (seconds)
    client_timeout: float = Field(default=30.0, ge=1.0)

    # CORS — comma-separated origins (empty disables cross-origin access)
    cors_origins: str = ""

    # RabbitMQ
    rabbitmq_host: str = "localhost"
    rabbitmq_port: int = 5672
    rabbitmq_user: str = "guest"
    rabbitmq_pass: str = "guest"
    rabbitmq_vhost: str = "/"

    @property
    def rabbitmq_url(self) -> str:
        return f"amqp://{self.rabbitmq_user}:{self.rabbitmq_pass}@{self.rabbitmq_host}:{self.rabbitmq_port}{self.rabbitmq_vhost}"

    # Logging
    log_level: str = "INFO"

    # LLM Provider (openai, openrouter, ollama, llamacpp).
    # Defaults to the local server: an unset variable must not silently ship
    # ticket and customer text to a third party (T-22).
    llm_provider: str = "llamacpp"
    #: Acknowledges that ticket data will leave for a third-party model. Unset
    #: means "refuse", not "send anyway" (T-22).
    allow_third_party_llm: bool = False
    #: Replace emails, phone numbers and IBANs in what a third-party model sees.
    #: Local providers are never redacted — the model is inside the boundary.
    redact_pii_for_third_party: bool = True
    llm_model: str = ""
    llm_base_url: str = ""
    llm_temperature: float = 0.1
    # Ollama-specific alias for llm_base_url
    ollama_base_url: str = ""
    # Comma-separated allowlist for caller-supplied ChatRequest.model overrides (empty = disabled)
    allowed_llm_models: str = ""
    # Bound LangGraph agent supersteps per turn and resident agent cache size
    agent_recursion_limit: int = Field(default=6, ge=1, le=25)
    max_agent_cache: int = Field(default=20, ge=1, le=100)

    # Backward compatibility — used when llm_model / llm_base_url are empty
    openai_api_key: SecretStr = SecretStr("")
    openai_model: str = "gpt-4o-mini"

    # Approval threshold for invoices requiring human approval
    approval_threshold: float = Field(default=500.0, ge=0)

    # MCP server transport & write-tool gate (read-only by default)
    mcp_transport: str = "sse"
    mcp_allow_writes: bool = False

    # Agent persistence — default to a shared file path for production
    agent_db_path: str = "/app/data/approvals.db"

    # Mail defaults
    mail_from_email: str = "support@garamatic.com"
    mail_from_name: str = "Garamatic Support"
    mail_billing_from_email: str = "billing@garamatic.com"
    mail_billing_from_name: str = "Garamatic Billing"
    mail_system_from_email: str = "system@garamatic.com"
    mail_system_from_name: str = "Garamatic System"

    @property
    def cors_origin_list(self) -> list[str]:
        """Get the CORS origin list."""
        origins = self.cors_origins.strip()
        if not origins:
            return []
        if origins == "*":
            return ["*"]
        return [o.strip() for o in origins.split(",") if o.strip()]

    @property
    def allowed_llm_model_list(self) -> list[str]:
        """Get the allowlist of caller-selectable LLM models."""
        return [m.strip() for m in self.allowed_llm_models.split(",") if m.strip()]

    @field_validator("approval_threshold", mode="after")
    @classmethod
    def _warn_zero_threshold(cls, v: float) -> float:
        if v == 0:
            import warnings

            warnings.warn(
                "APPROVAL_THRESHOLD is 0 — all invoices will require approval. "
                "Set a positive value to enable auto-approval.",
                stacklevel=2,
            )
        return v

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # A .env shared with the rest of the stack (compose passes the same file
        # to every service) carries variables this process does not read. Without
        # `extra="ignore"` one unrelated variable refuses to start the service.
        extra="ignore",
    )


@cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()
