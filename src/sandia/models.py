from datetime import UTC, datetime

from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(UTC)


class User(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(unique=True, index=True)
    password_hash: str
    role: str  # "admin" | "operator" | "viewer"
    is_active: bool = True
    created_at: datetime = Field(default_factory=utcnow)
    last_login: datetime | None = None
    theme: str = "dark"  # "dark" | "light"
    language: str = "en"  # "en" | "es" | "fr" | "pt"


class AuditLog(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    timestamp: datetime = Field(default_factory=utcnow, index=True)
    username: str
    action: str
    detail: str
    success: bool
    ip_address: str


class AiSettings(SQLModel, table=True):
    # Single row (id=1): the Ollama server backing the AI assistant.
    id: int | None = Field(default=None, primary_key=True)
    ollama_url: str = ""
    model: str = ""
    connect_timeout: int = 10  # seconds; also bounds the model-list request
    reply_timeout: int = 300  # seconds of silence from Ollama before giving up
    context_size: int = 16384  # tokens, sent as Ollama's num_ctx on every question
    system_prompt: str = ""  # empty = built-in default prompt

    @property
    def configured(self) -> bool:
        return bool(self.ollama_url and self.model)


class DnsStatSample(SQLModel, table=True):
    # One reading of Unbound's cumulative counters (dns/stats.py).
    id: int | None = Field(default=None, primary_key=True)
    ts: int = Field(index=True)
    up: int  # Unbound's uptime in seconds; it drops when Unbound restarts
    queries: int
    cachehits: int
    cachemiss: int
    noerror: int
    nxdomain: int
    servfail: int
    refused: int
    blocked: int = 0  # answers given by a blocklist (num.rpz.action.*); custom rules are not counted by Unbound


class DnsUpstreamSample(SQLModel, table=True):
    # One upstream resolver's round-trip time as Unbound estimates it (dns/speed.py).
    id: int | None = Field(default=None, primary_key=True)
    ts: int = Field(index=True)
    server: str
    rtt_ms: int
