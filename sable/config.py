"""Configuration, secret redaction, and backwards-compatible config loading."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import date
from pathlib import Path


def resolve_config_dir(environ: dict | None = None) -> Path:
    """Resolve the Sable state root: ``SABLE_HOME`` or ``~/.sable``.

    The override lets external usage tools and tests point at a fixture
    home. It must be an absolute path (``~`` is expanded first); anything
    else is rejected loudly rather than silently splitting config,
    sessions, and the usage log across two roots.
    """

    env = os.environ if environ is None else environ
    raw = str(env.get("SABLE_HOME") or "").strip()
    if not raw:
        return Path(os.path.expanduser("~/.sable"))
    message = "SABLE_HOME must be an absolute path, such as ~/.sable"
    if any(ord(char) < 33 or ord(char) == 127 for char in raw):
        raise ValueError(message)
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        raise ValueError(message)
    return path


CONFIG_DIR = resolve_config_dir()
CONFIG_FILE = CONFIG_DIR / "config.json"
LEGACY_GIT_CREDS_FILE = CONFIG_DIR / "git_creds.json"

SUPPORTED_PROVIDERS = (
    "groq",
    "openai",
    "anthropic",
    "deepseek",
    "agentrouter",
    "ollama",
    "google-vertex",
)
AGENTROUTER_DEFAULT_BASE_URL = "https://co.agentrouter.org/v1"
OLLAMA_DEFAULT_BASE_URL = "http://127.0.0.1:11434/v1"
GOOGLE_VERTEX_DEFAULT_LOCATION = "global"
GOOGLE_VERTEX_DEFAULT_API_VERSION = "v1beta1"

PROVIDER_ENV_VARS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "agentrouter": "AGENTROUTER_API_KEY",
    "google-vertex": "SABLE_GOOGLE_VERTEX_API_KEY",
}
PROVIDER_KEY_FIELDS = {
    "openai": "openai_key",
    "anthropic": "anthropic_key",
    "deepseek": "deepseek_key",
    "agentrouter": "agentrouter_key",
    "google-vertex": "google_vertex_api_key",
}

DEFAULTS = {
    "provider": "groq",
    "groq_key_1": "",
    "groq_key_2": "",
    "groq_key_3": "",
    "openai_key": "",
    "anthropic_key": "",
    "deepseek_key": "",
    "agentrouter_key": "",
    "agentrouter_base_url": AGENTROUTER_DEFAULT_BASE_URL,
    "ollama_base_url": OLLAMA_DEFAULT_BASE_URL,
    "google_vertex_api_key": "",
    "google_vertex_project": "",
    "google_vertex_location": GOOGLE_VERTEX_DEFAULT_LOCATION,
    "google_vertex_api_version": GOOGLE_VERTEX_DEFAULT_API_VERSION,
    "active_key_index": 1,
    "token_usage": {"1": 0, "2": 0, "3": 0},
    "token_reset_date": "",
    "rate_limits": {},
    "main_model": "openai/gpt-oss-120b",
    "fast_model": "openai/gpt-oss-20b",
    "max_agent_steps": 12,
    "max_tool_calls": 24,
    "max_fix_loops": 2,
    "project_dir": os.path.expanduser("~/sable-projects"),
    "git_auto_commit": True,
    "git_auto_push": False,
    "git_filter_policy": None,
    "verify_after_changes": True,
    "verification_scope": "affected",
    "temperature": 0.2,
    "reasoning_effort": "auto",
    "streaming": True,
    # User-supplied per-model prices ($/1M tokens) for /cost; Sable ships
    # no prices. Shape: {"provider/model": {"input_per_million": ...}}.
    "model_pricing": {},
    # Vertex explicit cachedContent: opt-in, default off (see
    # docs/google-vertex.md). Stateful + minimum-token thresholds make it
    # unsafe to enable silently.
    "google_vertex_cached_content": False,
    "google_vertex_cache_ttl_seconds": 3600,
    "mode": "build",
    "command_timeout": 120,
    "execution_backend": "auto",
    "proot_rootfs": "",
}

PROVIDER_MODEL_HINTS = {
    "groq": ["openai/gpt-oss-120b", "openai/gpt-oss-20b"],
    "openai": [],
    "anthropic": [],
    "deepseek": ["deepseek-v4-pro", "deepseek-flash"],
    "google-vertex": ["gemini-3.1-pro-preview"],
}

# Kept as compatibility aliases for older CLI imports.
PRODUCTION_MODEL_HINTS = PROVIDER_MODEL_HINTS["groq"]
AVAILABLE_MODELS = PRODUCTION_MODEL_HINTS

REASONING_EFFORTS = ("auto", "low", "medium", "high")


def get_reasoning_effort(cfg: dict) -> str:
    """Configured reasoning effort: auto/low/medium/high (default auto).

    ``SABLE_REASONING_EFFORT`` overrides the config value. Invalid values
    fall back to ``auto`` rather than failing startup: a typo here must
    never take the agent down, and providers gate the field per model.
    """

    raw = str(os.environ.get("SABLE_REASONING_EFFORT") or cfg.get("reasoning_effort") or "auto")
    value = raw.strip().lower()
    return value if value in REASONING_EFFORTS else "auto"


SECRET_BASENAMES = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    "secrets.json",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
    ".netrc",
    ".npmrc",
    ".pypirc",
}

SECRET_PATTERNS = [
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{30,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"glpat-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{32,}"),
    # Google API keys (Vertex AI / AI Studio).
    re.compile(r"AIza[A-Za-z0-9_\-]{35}"),
    re.compile(
        r"(?i)(api[_\-]?key|token|secret|password)\s*[:=]\s*[\"']?"
        r"[A-Za-z0-9_\-.]{16,}"
    ),
    # PEM/OpenSSH private-key blocks (whole block first, truncated body
    # next, lone header as fallback for a bare header) — the base64 body
    # is the secret, not just the header.
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[ \t]*\r?\n"
        r"[A-Za-z0-9+/=]{16,76}[ \t]*\r?\n?"
        r"(?:[A-Za-z0-9+/=]{4,76}[ \t]*\r?\n?)*"
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # AWS access key IDs (long-term AKIA… and temporary ASIA…).
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # Credentials embedded in a URL (scheme://user:password@host). The user
    # part may be empty (scheme://:password@host) — the password is secret
    # either way.
    re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]*:[^/\s@]+@"),
]


def is_blocked_path(path: str) -> bool:
    """Return True for paths Sable must never expose to the model."""
    raw = str(path).replace("\\", "/")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    lowered = [p.lower() for p in parts]

    if ".sable" in lowered:
        return True
    if ".ssh" in lowered:
        return True
    if any(p.startswith(".env") for p in lowered):
        return True
    if lowered and lowered[-1] in {p.lower() for p in SECRET_BASENAMES}:
        return True
    if ".git" in lowered:
        # The whole .git subtree is off-limits to file tools: config can
        # embed credentials, and hooks/HEAD/refs/index are writable paths an
        # attacker could use to plant a hook that fires on the user's next
        # manual commit or push. Git state is read via subprocess, never
        # through file tools, so no legitimate model read is lost.
        return True
    return False


def redact_secrets(text: str) -> str:
    text = str(text)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def contains_secret(text: str) -> bool:
    return any(pattern.search(str(text)) for pattern in SECRET_PATTERNS)


def _fresh_defaults() -> dict:
    cfg = dict(DEFAULTS)
    cfg["token_usage"] = dict(DEFAULTS["token_usage"])
    cfg["rate_limits"] = {}
    cfg["model_pricing"] = {}
    return cfg


def reset_daily_tokens(cfg: dict) -> bool:
    today = date.today().isoformat()
    if cfg.get("token_reset_date") == today:
        return False
    cfg["token_usage"] = {"1": 0, "2": 0, "3": 0}
    cfg["token_reset_date"] = today
    save_config(cfg)
    return True


def load_config() -> dict:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    cfg = _fresh_defaults()
    saved: dict = {}
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text())
            if isinstance(loaded, dict):
                saved = loaded
                cfg.update(saved)
        except (OSError, json.JSONDecodeError):
            pass

    # Migrate old v1 names without preserving obsolete debug-agent behaviour.
    if "debug_model" in saved and "fast_model" not in saved:
        cfg["fast_model"] = saved.get("debug_model") or DEFAULTS["fast_model"]
    cfg.pop("debug_model", None)

    if str(cfg.get("provider", "groq")).lower() not in SUPPORTED_PROVIDERS:
        cfg["provider"] = "groq"

    cfg.setdefault("token_usage", {})
    for key in ("1", "2", "3"):
        cfg["token_usage"].setdefault(key, 0)
    cfg.setdefault("rate_limits", {})

    reset_daily_tokens(cfg)
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkstemp creates the file privately before any secret bytes are written.
    # Explicit /keys values remain local plaintext by documented user choice.
    fd, name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=CONFIG_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(cfg, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, CONFIG_FILE)
    finally:
        Path(name).unlink(missing_ok=True)


def get_provider(cfg: dict) -> str:
    value = str(cfg.get("provider", "groq")).strip().lower()
    return value if value in SUPPORTED_PROVIDERS else "groq"


def provider_label(provider: str) -> str:
    return {
        "agentrouter": "AgentRouter",
        "openai": "OpenAI",
        "deepseek": "DeepSeek",
        "google-vertex": "Google Vertex AI",
    }.get(provider, provider.title())


def provider_requires_key(provider: str) -> bool:
    return provider != "ollama"


def get_provider_key(cfg: dict, provider: str | None = None) -> str:
    """Resolve a single-key provider credential without persisting environment values."""
    selected = str(provider or get_provider(cfg)).strip().lower()
    if selected == "groq":
        key, _ = _get_active_groq_key(cfg)
        return key
    field = PROVIDER_KEY_FIELDS.get(selected)
    env_var = PROVIDER_ENV_VARS.get(selected)
    if not field or not env_var:
        return ""
    return str(cfg.get(field, "") or os.environ.get(env_var, ""))


def get_configured_key(cfg: dict, index: int) -> str:
    """Resolve an environment-only Groq key at use time, never into persisted config."""
    key = cfg.get(f"groq_key_{index}", "")
    if not key and index == 1:
        key = os.environ.get("GROQ_API_KEY", "")
    return key


def configured_key_indices(cfg: dict) -> list[int]:
    return [i for i in (1, 2, 3) if get_configured_key(cfg, i)]


def _get_active_groq_key(cfg: dict) -> tuple[str, int]:
    configured = configured_key_indices(cfg)
    if not configured:
        return "", 1
    active = int(cfg.get("active_key_index", 1))
    if active in configured:
        return get_configured_key(cfg, active), active
    first = configured[0]
    cfg["active_key_index"] = first
    return get_configured_key(cfg, first), first


def get_active_key(cfg: dict) -> tuple[str, int]:
    """Return the active credential for the configured model provider."""
    provider = get_provider(cfg)
    if provider != "groq":
        return get_provider_key(cfg, provider), 1
    return _get_active_groq_key(cfg)


def rotate_to_next_key(cfg: dict, current: int | None = None) -> int:
    configured = configured_key_indices(cfg)
    if not configured:
        return 1
    current = int(current or cfg.get("active_key_index", configured[0]))
    if current not in configured:
        next_idx = configured[0]
    else:
        pos = configured.index(current)
        next_idx = configured[(pos + 1) % len(configured)]
    cfg["active_key_index"] = next_idx
    save_config(cfg)
    return next_idx
