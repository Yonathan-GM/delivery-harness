"""Settings read from the environment (.env is loaded by the start script)."""
import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    # Signing secret shown once by Sim Hours ("whsec_..." or raw). SIMHOURS_SECRET is an
    # alias. Empty = dev mode (no auth check).
    secret: str = field(default_factory=lambda: os.environ.get("SIMHOURS_SIGNING_SECRET")
                        or os.environ.get("SIMHOURS_SECRET", ""), repr=False)
    # Relay transport (no public address): the front door connects out to Sim Hours.
    # Set SIMHOURS_RELAY_KEY to start it; the key is never logged.
    relay_url: str = field(default_factory=lambda: os.environ.get("SIMHOURS_RELAY_URL")
                           or "https://simhours.10academy.org/api/mcp/relay")
    relay_key: str = field(default_factory=lambda: os.environ.get("SIMHOURS_RELAY_KEY", ""),
                           repr=False)
    # How old a signed call may be before we refuse it (seconds).
    signature_max_age: int = int(os.environ.get("SIGNATURE_MAX_AGE", "300"))
    port: int = int(os.environ.get("PORT", "8080"))
    workdir: str = os.environ.get("SIMHOURS_WORKDIR", os.path.abspath("./work"))
    harness_name: str = os.environ.get("HARNESS_NAME", "trp2-delivery-harness")
    harness_version: str = os.environ.get("HARNESS_VERSION", "0.1.0")
    repo_url: str = os.environ.get("HARNESS_REPO_URL", "")
    # Default deliver deadline in seconds (scenario may override; Halden is 120 s).
    deliver_deadline: float = float(os.environ.get("DELIVER_DEADLINE", "60"))

    @property
    def db_path(self) -> str:
        os.makedirs(self.workdir, exist_ok=True)
        return os.path.join(self.workdir, "frontdoor.sqlite3")


settings = Settings()
