import pytest
from pydantic import ValidationError

from zanii_memory.config import Settings


@pytest.mark.parametrize("field", ["ZANII_LLM_TIMEOUT_S", "ZANII_RECALL_TIMEOUT_S"])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "-1"])
def test_rejects_non_finite_or_negative_timeouts(monkeypatch, field, value):
    monkeypatch.setenv(field, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_rejects_zero_recall_timeout(monkeypatch):
    monkeypatch.setenv("ZANII_RECALL_TIMEOUT_S", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_accepts_defaults_and_zero_llm_override(monkeypatch):
    monkeypatch.setenv("ZANII_LLM_TIMEOUT_S", "0")
    s = Settings(_env_file=None)
    assert s.llm_timeout_s == 0 and s.recall_timeout_s == 5.0
