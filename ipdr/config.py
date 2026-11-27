import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


@dataclass(frozen=True)
class Settings:
    ch_url: str = os.getenv("CH_URL", "http://localhost:8123")
    ch_user: str = os.getenv("CH_USER", "default")
    ch_password: str = os.getenv("CH_PASSWORD", "")
    ch_database: str = os.getenv("CH_DATABASE", "wms_dist")
    table: str = os.getenv("IPDR_TABLE", "ntc_ssl_log")

    max_exec_seconds: int = _int("IPDR_MAX_EXEC_SECONDS", 1800)
    max_result_rows: int = _int("IPDR_MAX_RESULT_ROWS", 5000)
    max_rows_to_read: int = _int("IPDR_MAX_ROWS_TO_READ", 0)
    max_memory_bytes: int = _int("IPDR_MAX_MEMORY_BYTES", 8_000_000_000)
    # Big GROUP BY / ORDER BY spill to disk past this many bytes instead of failing (0 = half the memory limit).
    spill_bytes: int = _int("IPDR_SPILL_BYTES", 0)
    # Seconds of silence from the database before the connection is checked (a stalled SSH tunnel is detected
    # by a failed ping, so a long final merge is never cut off).
    stall_seconds: int = _int("IPDR_STALL_SECONDS", 30)
    # Server-side result cache (seconds; 0 turns it off). The same SQL then answers in well under a second.
    query_cache_ttl: int = _int("IPDR_QUERY_CACHE_TTL", 1800)
    # A GROUP BY that runs out of memory is re-run as this many exact hash buckets, this many at a time.
    split_parts: int = _int("IPDR_SPLIT_PARTS", 4)
    split_workers: int = _int("IPDR_SPLIT_WORKERS", 2)

    default_provider: str = os.getenv("IPDR_PROVIDER", "anthropic")
    default_model: str = os.getenv("IPDR_MODEL", "claude-opus-5-5")
    default_base_url: str = os.getenv("IPDR_BASE_URL", "")
    server_api_key: str = os.getenv("IPDR_API_KEY", "") or os.getenv("ANTHROPIC_API_KEY", "")
    max_agent_turns: int = _int("IPDR_MAX_AGENT_TURNS", 12)
    review_pass: str = os.getenv("IPDR_REVIEW_PASS", "auto")
    # Ask back (place, measure, period, topic) before answering an unclear question (on), or use defaults (off).
    ask_first: str = os.getenv("IPDR_ASK_FIRST", "on")
    # Second, independent AI query for risky question shapes (auto), every question (on), or never (off).
    second_opinion: str = os.getenv("IPDR_SECOND_OPINION", "auto")
    attempts: int = _int("IPDR_ATTEMPTS", 3)  # independent AI queries per question, compared by vote

    store_path: str = os.getenv("IPDR_STORE_PATH", str(ROOT / "data" / "ipdr.sqlite3"))

    timezone: str = "Asia/Karachi"

    @property
    def full_table(self) -> str:
        return f"{self.ch_database}.{self.table}"


settings = Settings()
