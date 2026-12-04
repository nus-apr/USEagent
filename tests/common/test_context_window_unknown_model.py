import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from useagent.common.context_window import fit_messages_into_context_window
from useagent.config import ConfigSingleton


@pytest.fixture(autouse=True)
def reset_config():
    ConfigSingleton.reset()
    yield
    ConfigSingleton.reset()


def _short_probing_conversation():
    return [
        ModelRequest(parts=[UserPromptPart(content="probe the project")]),
        ModelResponse(parts=[ToolCallPart("bash_tool", {"command": "ls"}, "1")]),
        ModelRequest(parts=[ToolReturnPart("bash_tool", "Makefile\nsrc", "1")]),
        ModelResponse(
            parts=[ToolCallPart("bash_tool", {"command": "cat Makefile"}, "2")]
        ),
        ModelRequest(parts=[ToolReturnPart("bash_tool", "all:\n\tcc main.c", "2")]),
    ]


@pytest.mark.regression
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model", ["openai:gpt-4o", "openai:gpt-4.1", "google-gla:gemini-2.0-flash"]
)
async def test_messages_for_model_without_known_context_window_should_be_unchanged(
    monkeypatch, model: str
):
    # Regression: models missing from the context-window table had a limit of -1, i.e. a budget of 0,
    # so every request replaced the agent's entire history with empty messages and agents looped.
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    ConfigSingleton.init(model)
    assert ConfigSingleton.config.lookup_model_context_window() == -1

    messages = _short_probing_conversation()
    assert await fit_messages_into_context_window(messages) == messages
