"""Central Analyzer LLM configuration, model factory and provenance metadata."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from stacktester import analyzer, executor, llm_config
from stacktester.analyzer import AnalysisFailed, analyze_experiment
from stacktester.llm_config import (
    AnalyzerConfigError,
    AnalyzerLLMConfig,
    create_analyzer_model,
    load_analyzer_config,
    settings_view,
)
from test_analyzer import EXPERIMENT, full_report, make_result


class Resp:
    def __init__(self, content: str, *, usage: Any = None, meta: Any = None, id: Any = None) -> None:
        self.content = content
        self.usage_metadata = usage
        self.response_metadata = meta or {}
        self.id = id


class Model:
    def __init__(self, response: Resp, model_name: str = "gpt-4o-mini",
                 temperature: float = 0.3) -> None:
        self.response = response
        self.model_name = model_name
        self.temperature = temperature
        self.calls = 0

    def invoke(self, messages: list[Any]) -> Resp:
        self.calls += 1
        return self.response


# ── 18–19. configuration ────────────────────────────────────

def test_default_configuration() -> None:
    cfg = load_analyzer_config({})
    assert (cfg.provider, cfg.model, cfg.temperature) == ("openai", "gpt-4o-mini", 0.3)
    assert cfg.sources == {"provider": "default", "model": "default",
                           "temperature": "default", "timeout_seconds": "default"}


def test_environment_overrides() -> None:
    cfg = load_analyzer_config({"STACKTESTER_ANALYZER_PROVIDER": "OpenAI",
                                "STACKTESTER_ANALYZER_MODEL": "gpt-4.1-mini",
                                "STACKTESTER_ANALYZER_TEMPERATURE": "0",
                                "STACKTESTER_ANALYZER_TIMEOUT_SECONDS": "45"})
    assert (cfg.provider, cfg.model, cfg.temperature, cfg.timeout_seconds) == (
        "openai", "gpt-4.1-mini", 0.0, 45.0)
    assert cfg.sources["model"] == "env" and cfg.sources["temperature"] == "env"


def test_factory_builds_chat_openai_from_config() -> None:
    model = create_analyzer_model(
        AnalyzerLLMConfig(model="gpt-4.1-mini", temperature=0.1, timeout_seconds=30),
        env={"OPENAI_API_KEY": "sk-test-not-real"})
    assert type(model).__name__ == "ChatOpenAI"
    assert model.model_name == "gpt-4.1-mini" and model.temperature == 0.1
    assert model.request_timeout == 30


# ── 22. invalid configuration ───────────────────────────────

@pytest.mark.parametrize("env, fragment", [
    ({"STACKTESTER_ANALYZER_PROVIDER": "anthropic"}, "is not supported"),
    ({"STACKTESTER_ANALYZER_MODEL": "gpt 4o; rm -rf"}, "not a valid model name"),
    ({"STACKTESTER_ANALYZER_TEMPERATURE": "hot"}, "is not a number"),
    ({"STACKTESTER_ANALYZER_TEMPERATURE": "3.5"}, "outside the allowed range"),
    ({"STACKTESTER_ANALYZER_TIMEOUT_SECONDS": "1"}, "outside the allowed range"),
])
def test_invalid_configuration_is_rejected_clearly(env: dict[str, str], fragment: str) -> None:
    with pytest.raises(AnalyzerConfigError, match=fragment):
        load_analyzer_config(env)
    view = settings_view(env)
    assert view["valid"] is False and fragment in view["error"]


def test_invalid_configuration_fails_analysis_safely(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("STACKTESTER_ANALYZER_TEMPERATURE", "9")
    with pytest.raises(AnalysisFailed) as info:
        analyze_experiment(EXPERIMENT, make_result(), reports_dir=tmp_path)
    record = info.value.record
    assert record["status"] == "failed" and "STACKTESTER_ANALYZER_TEMPERATURE" in record["error"]
    assert not list(tmp_path.iterdir())                     # no report written


# ── 21. missing API key ─────────────────────────────────────

def test_missing_api_key_produces_clear_failure(tmp_path: Path) -> None:
    with pytest.raises(AnalyzerConfigError, match="OPENAI_API_KEY is not set"):
        create_analyzer_model(env={})
    with pytest.raises(AnalysisFailed) as info:
        analyze_experiment(EXPERIMENT, make_result(), reports_dir=tmp_path)
    record = info.value.record
    assert record["rca_markdown"].startswith("Analysis failed: OPENAI_API_KEY is not set")
    assert record["analyzer"]["status"] == "failed"
    assert record["analyzer"]["model"] == "gpt-4o-mini"
    assert record["analyzer"]["usage"] is None


def test_executor_runs_without_an_api_key() -> None:
    """Execution never needs the LLM: evidence is saved, no analysis is attempted."""
    out = executor.node_collect_evidence({"results": [make_result()], "current_index": 0,
                                          "experiments": [EXPERIMENT.model_dump()]})
    assert out["current_index"] == 1 and "analyses" not in out
    assert out["evidence"][0]["experiment_id"] == EXPERIMENT.experiment_id


def test_errors_never_contain_api_keys() -> None:
    class AuthenticationError(Exception):
        pass

    msg = llm_config.describe_error(
        AuthenticationError("Incorrect API key provided: sk-proj-abcdef123456"),
        AnalyzerLLMConfig())
    assert "sk-proj" not in msg and "rejected the API key" in msg
    assert "sk-" not in llm_config.redact("key sk-abc123def456 leaked")


# ── 20. one factory for both paths ──────────────────────────

def test_explicit_cli_analysis_uses_the_central_factory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    built: list[AnalyzerLLMConfig] = []
    fake = Model(Resp(full_report()))

    def factory(config: AnalyzerLLMConfig | None = None, env: Any = None) -> Model:
        built.append(config)
        return fake

    monkeypatch.setattr(llm_config, "create_analyzer_model", factory)
    monkeypatch.setattr(analyzer, "REPORTS_DIR", tmp_path)
    monkeypatch.setenv("STACKTESTER_ANALYZER_MODEL", "gpt-4.1-mini")
    import run_executor

    plan = {"experiments": [EXPERIMENT.model_dump(mode="json")]}
    executed = {"results": [make_result()],
                "evidence": [{"experiment_id": EXPERIMENT.experiment_id, "logs": None}]}
    analysis = run_executor.analyze_results(plan, executed, str(tmp_path))[0]
    assert fake.calls == 1 and built[0].model == "gpt-4.1-mini"
    assert analysis["analyzer"]["model"] == "gpt-4.1-mini"        # actual config, not a constant
    assert analysis["analyzer"]["source"] == "cli"


# ── 6–8. metadata ───────────────────────────────────────────

def test_provider_model_and_usage_are_persisted(tmp_path: Path) -> None:
    resp = Resp(full_report(),
                usage={"input_tokens": 4500, "output_tokens": 1800, "total_tokens": 6300},
                meta={"id": "chatcmpl-abc123", "model_name": "gpt-4o-mini-2024-07-18",
                      "finish_reason": "stop", "model_provider": "openai"},
                id="lc_run--1234")
    out = analyze_experiment(EXPERIMENT, make_result(), model=Model(resp), reports_dir=tmp_path,
                             config=AnalyzerLLMConfig(), source="dashboard")
    meta = out["analyzer"]
    assert (meta["provider"], meta["model"], meta["temperature"]) == ("openai", "gpt-4o-mini", 0.3)
    assert meta["response_model"] == "gpt-4o-mini-2024-07-18"
    assert meta["usage"] == {"input_tokens": 4500, "output_tokens": 1800, "total_tokens": 6300}
    assert meta["response_id"] == "chatcmpl-abc123"
    assert meta["prompt_version"] == analyzer.PROMPT_VERSION == "2.2"
    assert meta["source"] == "dashboard" and meta["status"] == "completed"
    assert meta["validation_status"] == out["validation_status"]
    assert meta["duration_seconds"] >= meta["llm_duration_seconds"] >= 0
    assert out["generated_at"] == meta["generated_at"]
    header = Path(out["report_path"]).read_text(encoding="utf-8").splitlines()[:3]
    assert header[2].startswith(
        f"_Analyzer: openai/gpt-4o-mini · temperature 0.3 · prompt v{analyzer.PROMPT_VERSION}")


def test_token_usage_from_legacy_token_usage_field() -> None:
    meta = analyzer.response_metadata(Resp("x", meta={"token_usage": {
        "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}))
    assert meta["usage"] == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def test_missing_usage_metadata_is_not_invented(tmp_path: Path) -> None:
    out = analyze_experiment(EXPERIMENT, make_result(), model=Model(Resp(full_report(), id="run-xyz")),
                             reports_dir=tmp_path)
    meta = out["analyzer"]
    assert meta["usage"] is None and meta["response_id"] is None
    assert meta["response_model"] is None and meta["finish_reason"] is None
    assert meta["provider"] == "custom"           # a caller-supplied model is not assumed to be OpenAI


def test_reports_are_never_overwritten(tmp_path: Path) -> None:
    first = analyzer.save_rca_report("exp-1", "original", reports_dir=tmp_path)
    second = analyzer.save_rca_report("exp-1", "new", reports_dir=tmp_path)
    assert first != second and first.name == "stacktester_report_exp-1.md"
    assert "original" in first.read_text(encoding="utf-8")
    assert second.name.startswith("stacktester_report_exp-1_")
