"""Central configuration and model factory for the Resilience Analysis Agent's LLM.

Every analysis path (the executor's ``node_analyze`` and the dashboard's manual
"Analyze experiment" job) obtains its chat model from :func:`create_analyzer_model`,
so both use the same provider, model and temperature.

Configuration is read from environment variables when the process starts a
generation; changing them requires restarting the backend that runs analyses:

    STACKTESTER_ANALYZER_PROVIDER         default "openai" (the only supported provider)
    STACKTESTER_ANALYZER_MODEL            default "gpt-4o-mini"
    STACKTESTER_ANALYZER_TEMPERATURE      default 0.3   (0.0 – 2.0)
    STACKTESTER_ANALYZER_TIMEOUT_SECONDS  default 120   (per LLM request)

Authentication uses the existing ``OPENAI_API_KEY``. The key is never returned,
logged or stored; only whether it is configured.
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

SUPPORTED_PROVIDERS = ("openai",)

DEFAULT_PROVIDER = "openai"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_TEMPERATURE = 0.3
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_RETRIES = 2

ENV_PROVIDER = "STACKTESTER_ANALYZER_PROVIDER"
ENV_MODEL = "STACKTESTER_ANALYZER_MODEL"
ENV_TEMPERATURE = "STACKTESTER_ANALYZER_TEMPERATURE"
ENV_TIMEOUT = "STACKTESTER_ANALYZER_TIMEOUT_SECONDS"
API_KEY_ENV = {"openai": "OPENAI_API_KEY"}

_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-/]{0,99}$")
_SECRET = re.compile(r"\b(sk-[A-Za-z0-9_\-*]{4,})")


class AnalyzerConfigError(ValueError):
    """The Analyzer LLM cannot be configured (invalid settings or missing credentials)."""


@dataclass(frozen=True)
class AnalyzerLLMConfig:
    provider: str = DEFAULT_PROVIDER
    model: str = DEFAULT_MODEL
    temperature: float = DEFAULT_TEMPERATURE
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    # Which values came from the environment ("env") and which are defaults.
    sources: dict[str, str] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        """JSON-safe description (no credentials)."""
        return asdict(self)


def _raw(env: Mapping[str, str], name: str) -> str | None:
    value = (env.get(name) or "").strip()
    return value or None


def load_analyzer_config(env: Mapping[str, str] | None = None) -> AnalyzerLLMConfig:
    """Read and validate the Analyzer LLM configuration.

    Raises:
        AnalyzerConfigError: with a message naming the offending variable.
    """
    env = os.environ if env is None else env
    sources: dict[str, str] = {}

    provider_raw = _raw(env, ENV_PROVIDER)
    provider = (provider_raw or DEFAULT_PROVIDER).lower()
    sources["provider"] = "env" if provider_raw else "default"
    if provider not in SUPPORTED_PROVIDERS:
        raise AnalyzerConfigError(
            f"{ENV_PROVIDER}={provider_raw!r} is not supported; "
            f"supported providers: {', '.join(SUPPORTED_PROVIDERS)}.")

    model_raw = _raw(env, ENV_MODEL)
    model = model_raw or DEFAULT_MODEL
    sources["model"] = "env" if model_raw else "default"
    if not _MODEL_NAME.match(model):
        raise AnalyzerConfigError(
            f"{ENV_MODEL}={model_raw!r} is not a valid model name "
            "(letters, digits and . _ : - / only, at most 100 characters).")

    temperature = DEFAULT_TEMPERATURE
    temp_raw = _raw(env, ENV_TEMPERATURE)
    sources["temperature"] = "env" if temp_raw else "default"
    if temp_raw:
        try:
            temperature = float(temp_raw)
        except ValueError:
            raise AnalyzerConfigError(
                f"{ENV_TEMPERATURE}={temp_raw!r} is not a number.") from None
        if not 0.0 <= temperature <= 2.0 or temperature != temperature:
            raise AnalyzerConfigError(
                f"{ENV_TEMPERATURE}={temp_raw!r} is outside the allowed range 0.0 – 2.0.")

    timeout = DEFAULT_TIMEOUT_SECONDS
    timeout_raw = _raw(env, ENV_TIMEOUT)
    sources["timeout_seconds"] = "env" if timeout_raw else "default"
    if timeout_raw:
        try:
            timeout = float(timeout_raw)
        except ValueError:
            raise AnalyzerConfigError(f"{ENV_TIMEOUT}={timeout_raw!r} is not a number.") from None
        if not 5.0 <= timeout <= 600.0:
            raise AnalyzerConfigError(
                f"{ENV_TIMEOUT}={timeout_raw!r} is outside the allowed range 5 – 600 seconds.")

    return AnalyzerLLMConfig(provider=provider, model=model, temperature=temperature,
                             timeout_seconds=timeout, sources=sources)


def api_key_configured(provider: str = DEFAULT_PROVIDER,
                       env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    name = API_KEY_ENV.get(provider)
    return bool(name and (env.get(name) or "").strip())


def create_analyzer_model(config: AnalyzerLLMConfig | None = None,
                          env: Mapping[str, str] | None = None) -> Any:
    """The single factory for the Analyzer's chat model.

    Raises:
        AnalyzerConfigError: invalid configuration or missing API key.
    """
    env = os.environ if env is None else env
    config = config or load_analyzer_config(env)
    if not api_key_configured(config.provider, env):
        raise AnalyzerConfigError(
            f"{API_KEY_ENV[config.provider]} is not set: the Analyzer cannot call "
            f"{config.provider}/{config.model}. Set the key in the backend environment "
            "and restart it.")
    if config.provider == "openai":
        from langchain_openai import ChatOpenAI
        try:
            # The key is read from the same source that was checked above; it is never logged.
            return ChatOpenAI(model=config.model, temperature=config.temperature,
                              timeout=config.timeout_seconds, max_retries=config.max_retries,
                              api_key=env[API_KEY_ENV[config.provider]].strip())
        except Exception as exc:  # e.g. client-side validation of the model settings
            raise AnalyzerConfigError(
                f"Could not initialise {config.provider}/{config.model}: "
                f"{redact(str(exc))}") from exc
    raise AnalyzerConfigError(f"Unsupported provider {config.provider!r}.")  # pragma: no cover


def config_from_model(model: Any) -> AnalyzerLLMConfig:
    """Best-effort description of a caller-supplied model object (tests, custom wiring)."""
    name = getattr(model, "model_name", None) or getattr(model, "model", None)
    temperature = getattr(model, "temperature", None)
    provider = "openai" if type(model).__name__ == "ChatOpenAI" else "custom"
    return AnalyzerLLMConfig(
        provider=provider,
        model=name if isinstance(name, str) and name else "unknown",
        temperature=float(temperature) if isinstance(temperature, (int, float)) else float("nan"),
        sources={"provider": "caller", "model": "caller", "temperature": "caller"},
    )


def redact(text: str) -> str:
    """Remove anything that looks like an API key from an error message."""
    return _SECRET.sub("[redacted]", text)


def describe_error(exc: BaseException, config: AnalyzerLLMConfig | None = None) -> str:
    """Short, user-facing explanation of an analysis failure (never contains the key)."""
    if isinstance(exc, AnalyzerConfigError):
        return str(exc)
    target = f"{config.provider}/{config.model}" if config else "the Analyzer LLM"
    name = type(exc).__name__
    message = redact(str(exc))
    if name == "AuthenticationError":
        return f"{target} rejected the API key (authentication failed)."
    if name == "NotFoundError":
        return f"Model not available for this API key ({target}): {message}"
    if name == "RateLimitError":
        return f"{target} rate limit or quota exceeded: {message}"
    if name in ("APITimeoutError", "TimeoutError", "ReadTimeout"):
        return f"{target} request timed out: {message}"
    if name in ("APIConnectionError", "ConnectError"):
        return f"Could not reach {target}: {message}"
    if "credentials" in message.lower() and "api_key" in message.lower():
        return (f"OPENAI_API_KEY is not set: the Analyzer cannot call {target}. "
                "Set the key in the backend environment and restart it.")
    return f"{name}: {message}"


def settings_view(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Runtime Analyzer configuration for the Settings page (never includes the key)."""
    env = os.environ if env is None else env
    try:
        config = load_analyzer_config(env)
        error = None
    except AnalyzerConfigError as exc:
        config, error = None, str(exc)
    provider = config.provider if config else (_raw(env, ENV_PROVIDER) or DEFAULT_PROVIDER)
    return {
        "provider": provider,
        "model": config.model if config else _raw(env, ENV_MODEL),
        "temperature": config.temperature if config else None,
        "timeout_seconds": config.timeout_seconds if config else None,
        "sources": config.sources if config else {},
        "valid": config is not None,
        "error": error,
        "api_key_env": API_KEY_ENV.get(provider, "OPENAI_API_KEY"),
        "api_key_configured": api_key_configured(provider, env) if provider in API_KEY_ENV
        else False,
        "supported_providers": list(SUPPORTED_PROVIDERS),
        "env_vars": {"provider": ENV_PROVIDER, "model": ENV_MODEL,
                     "temperature": ENV_TEMPERATURE, "timeout_seconds": ENV_TIMEOUT},
        "editable": False,
        "restart_required": True,
    }
