"""Inspect known client locations for local account and API configuration."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from urllib.parse import urlsplit

from compat import loads_toml


MAX_CONFIG_SIZE = 16 * 1024 * 1024
ACCOUNT_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.ASCII | re.IGNORECASE)
JSONC_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\r\n]*|/\*[\s\S]*?\*/')
TRAILING_COMMA = re.compile(r'"(?:[^"\\]|\\.)*"|,(?=\s*[}\]])')
KNOWN_PROVIDERS = {
    "amazon-bedrock", "anthropic", "azure", "azure-openai", "bedrock", "cerebras",
    "claude", "cloudflare", "copilot", "custom", "deepinfra", "deepseek",
    "fireworks", "foundry", "gemini", "github-copilot", "google", "google-vertex",
    "google-vertex-anthropic", "groq", "kimi", "llama", "miaoapi", "minimax",
    "mistral", "moonshot", "ollama", "openai", "opencode", "openrouter",
    "qwen", "together", "vertex", "vercel", "xai", "zai",
}
API_ENVIRONMENTS = (
    ("openai", "OpenAI API", ("OPENAI_API_KEY", "CODEX_API_KEY")),
    ("anthropic", "Anthropic API", ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")),
    ("gemini", "Gemini API", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    ("openrouter", "OpenRouter API", ("OPENROUTER_API_KEY",)),
    ("deepseek", "DeepSeek API", ("DEEPSEEK_API_KEY",)),
    ("xai", "xAI API", ("XAI_API_KEY",)),
    ("azure-openai", "Azure OpenAI API", ("AZURE_OPENAI_API_KEY",)),
    ("mistral", "Mistral API", ("MISTRAL_API_KEY",)),
    ("groq", "Groq API", ("GROQ_API_KEY",)),
    ("together", "Together AI API", ("TOGETHER_API_KEY",)),
    ("fireworks", "Fireworks AI API", ("FIREWORKS_API_KEY",)),
    ("cerebras", "Cerebras API", ("CEREBRAS_API_KEY",)),
)


def _settings(environ, home):
    environ = os.environ if environ is None else environ
    home = Path(home or environ.get("HOME") or environ.get("USERPROFILE") or Path.home())
    return environ, home


def _path(value, home):
    if value.startswith("~/") or value.startswith("~\\"):
        return home / value[2:]
    return home if value == "~" else Path(value)


def _xdg(environ, variable, fallback, home):
    value = environ.get(variable)
    if value and Path(value).is_absolute():
        return Path(value)
    return home / fallback


def _win_dirs(environ, subdir):
    dirs = []
    for var in ("APPDATA", "LOCALAPPDATA"):
        val = environ.get(var)
        if val:
            dirs.append(Path(val) / subdir)
    return dirs


def _roots(explicit, defaults, markers, home):
    roots = []
    explicit_paths = [(_path(value, home), True) for value in explicit if value]
    default_paths = [(path, False) for path in defaults]
    for candidate, is_explicit in explicit_paths + default_paths:
        try:
            path = candidate.resolve()
            if path in roots or not path.is_dir():
                continue
            if is_explicit or any((path / marker).exists() for marker in markers):
                roots.append(path)
        except (OSError, ValueError, RuntimeError):
            continue
    return tuple(roots)


def codex_homes(environ=None, home=None):
    """Return distinct existing Codex storage roots in discovery order."""
    environ, home = _settings(environ, home)
    return _roots(
        [environ.get("CODEX_HOME"), *environ.get("AI_USAGE_HUB_CODEX_HOMES", "").split(os.pathsep)],
        [
            home / ".codex",
            *_win_dirs(environ, "codex"),
            *_win_dirs(environ, "Codex"),
            home / "Library" / "Application Support" / "Codex",
            _xdg(environ, "XDG_CONFIG_HOME", ".config", home) / "codex",
            _xdg(environ, "XDG_DATA_HOME", ".local/share", home) / "codex",
            _xdg(environ, "XDG_STATE_HOME", ".local/state", home) / "codex",
        ],
        ("config.toml", "auth.json", "sessions", "archived_sessions", "state_5.sqlite"),
        home,
    )


def claude_homes(environ=None, home=None):
    """Return distinct existing Claude Code configuration and log roots."""
    environ, home = _settings(environ, home)
    return _roots(
        [environ.get("CLAUDE_CONFIG_DIR"), *environ.get("AI_USAGE_HUB_CLAUDE_HOMES", "").split(os.pathsep)],
        [
            home / ".claude",
            *_win_dirs(environ, "Claude"),
            *_win_dirs(environ, "claude"),
            _xdg(environ, "XDG_CONFIG_HOME", ".config", home) / "claude",
        ],
        ("projects", "settings.json", ".credentials.json", ".claude.json"),
        home,
    )


def _read_object(path, *, toml=False, jsonc=False):
    try:
        if not path.is_file():
            return {}
        with path.open("rb") as stream:
            raw = stream.read(MAX_CONFIG_SIZE + 1)
        if len(raw) > MAX_CONFIG_SIZE:
            return {}
        data = raw.decode("utf-8-sig")
        if toml:
            value = loads_toml(data)
        else:
            if jsonc:
                data = JSONC_TOKEN.sub(lambda match: match[0] if match[0].startswith('"') else " ", data)
                data = TRAILING_COMMA.sub(lambda match: match[0] if match[0].startswith('"') else "", data)
            value = json.loads(data)
    except (OSError, ValueError, RecursionError):
        return {}
    return _object(value)


def _object(value):
    return value if isinstance(value, dict) else {}


def _is_set(value):
    return isinstance(value, str) and bool(value.strip())


def safe_provider(value):
    """Keep known provider identifiers and use a stable alias for arbitrary IDs."""
    if not isinstance(value, str) or not (identifier := value.strip().lower()):
        return ""
    if identifier in KNOWN_PROVIDERS or re.fullmatch(r"custom-[a-f0-9]{12}", identifier):
        return identifier
    digest = hashlib.sha256(identifier.encode("utf-8", errors="replace")).hexdigest()
    return "custom-" + digest[:12]


def _account_id(value):
    return value.lower() if isinstance(value, str) and ACCOUNT_ID.fullmatch(value) else ""


def _record(client, profile, kind="unknown", provider="", account_id=""):
    result = {
        "client": client,
        "profile": profile,
        "status": "detected" if kind == "unknown" else "configured",
        "kind": kind,
        "provider": provider,
    }
    if account_id:
        result["accountId"] = account_id
    return result


def _has_nondefault_endpoint(value, official):
    # The URL itself may carry credentials, so report only its classification.
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        return urlsplit(value.strip()).hostname != official
    except ValueError:
        return True


def _current_root(environ, variable, default, home):
    value = environ.get(variable)
    try:
        return (_path(value, home) if value else default).resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def codex_profiles(environ=None, home=None):
    """Report current configuration by storage root. Historical usage uses logs instead."""
    environ, home = _settings(environ, home)
    roots = codex_homes(environ, home)
    current_root = _current_root(environ, "CODEX_HOME", home / ".codex", home)
    result = {}
    for index, root in enumerate(roots, 1):
        auth = _read_object(root / "auth.json")
        config = _read_object(root / "config.toml", toml=True)
        model_provider = config.get("model_provider")
        model_provider = model_provider if isinstance(model_provider, str) else "openai"
        providers = _object(config.get("model_providers"))
        provider_config = _object(providers.get(model_provider))
        provider = safe_provider(model_provider) or "openai"
        active_env = environ if root == current_root else {}
        is_gateway = _has_nondefault_endpoint(
            provider_config.get("base_url") or config.get("openai_base_url") or active_env.get("OPENAI_BASE_URL"),
            "api.openai.com",
        )
        mode = auth.get("auth_mode")
        mode = mode if isinstance(mode, str) else ""
        account_id = _account_id(_object(auth.get("tokens")).get("account_id"))
        api_configured = (
            provider != "openai"
            or is_gateway
            or mode.casefold() in {"apikey", "api_key", "api"}
            or _is_set(auth.get("OPENAI_API_KEY"))
            or (_is_set(active_env.get("OPENAI_API_KEY")) and not mode and not account_id)
        )
        if api_configured:
            kind = "api"
        elif account_id or mode.casefold() in {"chatgpt", "chatgptauthtokens", "oauth"}:
            kind = "account"
        else:
            kind = "unknown"
        profile = "Codex" if len(roots) == 1 else f"Codex {index}"
        result[root] = _record(
            "codex",
            profile,
            kind,
            "custom" if is_gateway and provider == "openai" else provider,
            account_id if kind == "account" else "",
        )
    return result


def _claude_profiles(environ, home):
    roots = claude_homes(environ, home)
    current_root = _current_root(environ, "CLAUDE_CONFIG_DIR", home / ".claude", home)
    default_root = _current_root({}, "CLAUDE_CONFIG_DIR", home / ".claude", home)
    if not roots and (home / ".claude.json").is_file() and default_root:
        roots = (default_root,)
    for index, root in enumerate(roots, 1):
        global_config = home / ".claude.json" if root == default_root else root / ".claude.json"
        account = _object(_read_object(global_config).get("oauthAccount"))
        credentials = _read_object(root / ".credentials.json")
        settings = _read_object(root / "settings.json")
        active_env = dict(_object(settings.get("env")))
        if root == current_root:
            for key in (
                "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
                "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
            ):
                if key in environ:
                    active_env[key] = environ[key]
        provider = next(
            (name for key, name in (
                ("CLAUDE_CODE_USE_BEDROCK", "amazon-bedrock"),
                ("CLAUDE_CODE_USE_VERTEX", "google-vertex"),
                ("CLAUDE_CODE_USE_FOUNDRY", "foundry"),
            ) if str(active_env.get(key, "")).lower() in {"1", "true"}),
            "anthropic",
        )
        if _has_nondefault_endpoint(active_env.get("ANTHROPIC_BASE_URL"), "api.anthropic.com"):
            provider = "custom"
        account_id = _account_id(account.get("accountUuid"))
        oauth = _object(credentials.get("claudeAiOauth"))
        if provider != "anthropic" or any(
            _is_set(active_env.get(key)) for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
        ) or _is_set(settings.get("apiKeyHelper")):
            kind = "api"
        elif account_id or _is_set(account.get("emailAddress")) or any(
            _is_set(oauth.get(key)) for key in ("accessToken", "refreshToken")
        ):
            kind = "account"
        else:
            kind = "unknown"
        profile = "Claude Code" if len(roots) == 1 else f"Claude Code {index}"
        yield _record("claude", profile, kind, provider, account_id if kind == "account" else "")


def _gemini_profiles(environ, home):
    cli_home = environ.get("GEMINI_CLI_HOME")
    legacy_home = environ.get("GEMINI_HOME")
    if cli_home:
        cli_home = _path(cli_home, home)
    roots = _roots(
        [str(cli_home / ".gemini") if cli_home else None, legacy_home],
        [home / ".gemini"],
        ("settings.json", "google_accounts.json", "oauth_creds.json"),
        home,
    )
    current_root = _current_root(
        {"gemini": str(cli_home / ".gemini") if cli_home else legacy_home},
        "gemini",
        home / ".gemini",
        home,
    )
    for index, root in enumerate(roots, 1):
        settings = _read_object(root / "settings.json")
        account = _read_object(root / "google_accounts.json").get("active")
        security = _object(settings.get("security"))
        method = _object(security.get("auth")).get("selectedType") or settings.get("selectedAuthType")
        current_env = environ if root == current_root else {}
        provider = "google-vertex" if method == "vertex-ai" else "gemini"
        if method in ("oauth-personal", "cloud-shell") or (_is_set(account) and not method):
            kind = "account"
        elif method in ("gemini-api-key", "vertex-ai") or any(
            _is_set(current_env.get(key)) for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY")
        ):
            kind = "api"
        else:
            kind = "unknown"
        profile = "Gemini CLI" if len(roots) == 1 else f"Gemini CLI {index}"
        yield _record("gemini", profile, kind, provider)


def _opencode_profiles(environ, home):
    config_root = _xdg(environ, "XDG_CONFIG_HOME", ".config", home) / "opencode"
    data_root = _xdg(environ, "XDG_DATA_HOME", ".local/share", home) / "opencode"
    config_paths = [config_root / "opencode.json", config_root / "opencode.jsonc"]
    for win_root in _win_dirs(environ, "opencode"):
        config_paths.extend((win_root / "opencode.json", win_root / "opencode.jsonc"))
    if environ.get("OPENCODE_CONFIG_DIR"):
        alternate = _path(environ["OPENCODE_CONFIG_DIR"], home)
        config_paths.extend((alternate / "opencode.json", alternate / "opencode.jsonc"))
    if environ.get("OPENCODE_CONFIG"):
        config_paths.append(_path(environ["OPENCODE_CONFIG"], home))
    credentials = _read_object(data_root / "auth.json")
    providers = {}
    for path in config_paths:
        config = _read_object(path, jsonc=True)
        for table in ("providers", "provider"):
            for identifier, entry in _object(config.get(table)).items():
                entry = _object(entry)
                options = _object(entry.get("settings")) or _object(entry.get("options"))
                if _is_set(options.get("apiKey")) or _is_set(options.get("baseURL")):
                    providers[identifier] = "api"
                elif identifier not in providers:
                    providers[identifier] = "unknown"
    for identifier, value in credentials.items():
        auth_type = _object(value).get("type")
        if auth_type in ("api", "oauth", "wellknown"):
            providers[identifier] = "account" if auth_type == "oauth" else "api"
    safe_providers = {
        safe_provider(identifier): kind for identifier, kind in providers.items()
    }
    for identifier, kind in sorted(safe_providers.items()):
        if identifier:
            yield _record("opencode", "OpenCode", kind, identifier)
    if not safe_providers and (data_root.is_dir() or any(path.is_file() for path in config_paths)):
        yield _record("opencode", "OpenCode")


def discover_sources(environ=None, home=None):
    """Summarize current-user client/configuration presence without exposing credentials."""
    environ, home = _settings(environ, home)
    result = [
        *codex_profiles(environ, home).values(),
        *_claude_profiles(environ, home),
        *_gemini_profiles(environ, home),
        *_opencode_profiles(environ, home),
    ]
    present = {row["client"] for row in result}
    if "PATH" in environ:
        for client, executable, label in (
            ("codex", "codex", "Codex"),
            ("claude", "claude", "Claude Code"),
            ("gemini", "gemini", "Gemini CLI"),
            ("opencode", "opencode", "OpenCode"),
            ("cursor", "cursor", "Cursor"),
        ):
            if client not in present and shutil.which(executable, path=environ["PATH"]):
                result.append(_record(client, label))
    gemini_home = _path(environ["GEMINI_HOME"], home) if environ.get("GEMINI_HOME") else home / ".gemini"
    if (gemini_home / "antigravity").is_dir():
        result.append(_record("agy", "Antigravity"))
    dsh_dir = environ.get("AI_USAGE_HUB_DSH_SESSIONS")
    if dsh_dir:
        dsh_dir = _path(dsh_dir, home)
    else:
        dsh_dir = home / ".dsh" / "storages" / "session_projcache" / "sessions"
    if dsh_dir.is_dir():
        result.append(_record("dsh", "DeepSeek"))
    observed_api = {row["provider"] for row in result if row["kind"] == "api"}
    clients_with_custom_api = {
        row["client"] for row in result if row["kind"] == "api" and row["provider"] == "custom"
    }
    for provider, label, keys in API_ENVIRONMENTS:
        if not any(_is_set(environ.get(key)) for key in keys):
            continue
        configured_base = {
            "openai": ("OPENAI_BASE_URL", "api.openai.com", "codex", "OpenAI-compatible API"),
            "anthropic": ("ANTHROPIC_BASE_URL", "api.anthropic.com", "claude", "Anthropic-compatible API"),
        }.get(provider)
        if configured_base:
            variable, official_host, client, alternative_label = configured_base
            if _has_nondefault_endpoint(environ.get(variable), official_host):
                if client not in clients_with_custom_api:
                    result.append(_record("api", alternative_label, "api", "custom"))
                continue
        if provider not in observed_api:
            result.append(_record("api", label, "api", provider))
    return result
