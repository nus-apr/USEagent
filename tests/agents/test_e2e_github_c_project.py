"""
End-to-end test of the `github` task on a small C project, without a real LLM.

The full pipeline is exercised: GithubTask clones a (local, file://) repository, the task runner starts the
MetaAgent, which calls `probe_environment`, which runs all four probing agents with the real BashTool.
Only the LLM is replaced by a scripted `FunctionModel` that behaves like a typical model on a C project:
it orients itself with `find` / `grep`, and derives its answers *from the actual tool output it observes*.

This makes the test sensitive to anything between the model and the shell, e.g. the command rewriting that
used to turn `find . -name Makefile` into a command that only returned `.` - in which case the scripted
model (like a real one) never finds the Makefile and cannot report a build command.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from useagent import task_runner
from useagent.config import ConfigSingleton
from useagent.pydantic_models.info.environment import Environment
from useagent.pydantic_models.output.answer import Answer
from useagent.tasks.github_task import GithubTask
from useagent.tools.bash import __reset_bash_tool

pytestmark = pytest.mark.skipif(
    not (shutil.which("cc") and shutil.which("make") and shutil.which("git")),
    reason="requires a C compiler, make and git",
)

# ---------------------------------------------------------------- C project fixture

_FILES: dict[str, str] = {
    "README.md": "# calc\n\nA tiny calculator library. Build with `make`, test with `make test`.\n",
    ".gitignore": "build/\n",
    "Makefile": (
        "CC ?= cc\n"
        "CFLAGS ?= -Wall -Werror\n\n"
        "all: build/calc\n\n"
        "build/calc: src/main.c src/calc.c src/calc.h\n"
        "\tmkdir -p build && $(CC) $(CFLAGS) -o $@ src/main.c src/calc.c\n\n"
        "build/test_calc: tests/test_calc.c src/calc.c src/calc.h\n"
        "\tmkdir -p build && $(CC) $(CFLAGS) -Isrc -o $@ tests/test_calc.c src/calc.c\n\n"
        "test: build/test_calc\n"
        "\t./build/test_calc\n\n"
        ".PHONY: all test\n"
    ),
    "src/calc.h": "#ifndef CALC_H\n#define CALC_H\nint add(int a, int b);\n#endif\n",
    "src/calc.c": '#include "calc.h"\nint add(int a, int b) { return a + b; }\n',
    "src/main.c": (
        "#include <stdio.h>\n"
        '#include "calc.h"\n'
        'int main(void) { printf("%d\\n", add(2, 3)); return 0; }\n'
    ),
    "tests/test_calc.c": (
        "#include <stdio.h>\n"
        '#include "calc.h"\n'
        "int main(void) {\n"
        '  if (add(2, 3) != 5) { puts("FAIL"); return 1; }\n'
        '  puts("PASS"); return 0;\n'
        "}\n"
    ),
    # Decoys in hidden folders - these must not be picked up as the project's build files.
    ".devcontainer/Makefile": "all:\n\t@echo decoy\n",
    ".github/workflows/ci.yml": "on: push\njobs: {}\n",
}


@pytest.fixture
def c_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "calc-origin"
    for rel, content in _FILES.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
    return repo


@pytest.fixture(autouse=True)
def clean_global_state():
    __reset_bash_tool()
    ConfigSingleton.reset()
    yield
    __reset_bash_tool()
    ConfigSingleton.reset()


# ---------------------------------------------------------------- scripted model


def _instructions(messages: list[ModelMessage]) -> str:
    texts: list[str] = []
    for m in messages:
        if isinstance(m, ModelRequest):
            texts.append(m.instructions or "")
            texts += [p.content for p in m.parts if isinstance(p, SystemPromptPart)]
    return "\n".join(texts)


def _tool_returns(messages: list[ModelMessage]) -> list[ToolReturnPart]:
    return [
        p
        for m in messages
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    ]


def _text_of(tool_return: ToolReturnPart) -> str:
    content = tool_return.content
    return (
        getattr(content, "output", None)
        or getattr(content, "error", None)
        or getattr(content, "message", None)
        or ""
    )


def _silent(output: str) -> bool:
    return not output.strip() or "finished silently" in output


def _version(output: str) -> str | None:
    match = re.search(r"(\d+\.\d+(?:\.\d+)?)", output.splitlines()[0] if output else "")
    return match.group(1) if match else None


class Final:
    """Marks the final output of an agent run (as opposed to a bash command to run next)."""

    def __init__(self, value: Any) -> None:
        self.value = value


class ScriptedCDeveloper:
    """Plays every agent role. Each `_<role>` returns a bash command to run next, or the final output."""

    def __init__(self) -> None:
        self.probed_environments: list[Environment] = []

    # ---- entry point for FunctionModel
    def respond(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tool_names = {t.name for t in info.function_tools}
        observed = [_text_of(t) for t in _tool_returns(messages)]
        instructions = _instructions(messages)

        if "probe_environment" not in tool_names:
            # Regression: probing agents were started without a user prompt, which the OpenAI Responses API rejects.
            prompts = [
                p.content
                for p in messages[0].parts
                if isinstance(p, UserPromptPart) and isinstance(p.content, str)
            ]
            assert (
                prompts and prompts[0].strip()
            ), "probing agent started without a user prompt"

        if "probe_environment" in tool_names:
            step = self._meta(messages)
        elif "return a pathlib.Path" in instructions:
            step = self._project_root(observed)
        elif "A `GitStatus` consists of" in instructions:
            step = self._git_status(observed)
        elif "A `Commands` object consists of" in instructions:
            step = self._commands(observed)
        elif "find packages installed" in instructions:
            step = self._packages(observed)
        else:
            raise AssertionError(
                f"Scripted model called by an unexpected agent: {tool_names}"
            )

        if isinstance(step, str):
            return ModelResponse(parts=[ToolCallPart("bash_tool", {"command": step})])
        if isinstance(step, ToolCallPart):
            return ModelResponse(parts=[step])
        assert isinstance(step, Final)
        return ModelResponse(
            parts=[
                ToolCallPart(info.output_tools[0].name, self._wrap(info, step.value))
            ]
        )

    @staticmethod
    def _wrap(info: AgentInfo, value: Any) -> dict[str, Any]:
        # Non-object output types (Path, list[...]) are wrapped by pydantic-ai into {"response": ...}
        props = info.output_tools[0].parameters_json_schema.get("properties", {})
        return {"response": value} if set(props) == {"response"} else value

    # ---- roles
    def _meta(self, messages: list[ModelMessage]) -> ToolCallPart | Final:
        returns = [
            t for t in _tool_returns(messages) if t.tool_name == "probe_environment"
        ]
        if not returns:
            return ToolCallPart("probe_environment", {})
        env = returns[-1].content
        assert isinstance(env, Environment)
        self.probed_environments.append(env)
        return Final(
            {
                "answer": f"build: {env.commands.build_command} / test: {env.commands.test_command}",
                "explanation": "Probed the environment of the C project.",
                "doubts": None,
                "environment": None,
            }
        )

    def _project_root(self, observed: list[str]) -> str | Final:
        if not observed:
            return "pwd"
        return Final(observed[0].strip())

    def _git_status(self, observed: list[str]):
        script = [
            "git rev-parse HEAD",
            "git rev-parse --abbrev-ref HEAD",
            "git status --porcelain",
        ]
        if len(observed) < len(script):
            return script[len(observed)]
        return Final(
            {
                "active_git_commit": observed[0].strip(),
                "active_git_commit_is_head": True,
                "active_git_branch": observed[1].strip(),
                "has_uncommited_changes": not _silent(observed[2]),
            }
        )

    def _commands(self, observed: list[str]):
        # Orientation, exactly the kind of commands models issue on C projects
        orientation = [
            "find . -maxdepth 2 -name Makefile",
            'find ./src -name "*.c"',
            'grep -rn "^test:" .',
        ]
        if len(observed) < len(orientation):
            return orientation[len(observed)]
        makefiles, sources, test_targets = observed[:3]
        has_makefile = "./Makefile" in makefiles.splitlines()
        has_test_target = "Makefile:" in test_targets

        # Verify what was found, like the probing prompt asks for
        verification = (["make && echo BUILD_OK"] if has_makefile else []) + (
            ["make test"] if has_makefile and has_test_target else []
        )
        done = observed[3:]
        if len(done) < len(verification):
            return verification[len(done)]

        build_ok = has_makefile and "BUILD_OK" in done[0]
        test_ok = len(done) > 1 and "PASS" in done[1]
        return Final(
            {
                "build_command": "make" if build_ok else None,
                "test_command": "make test" if test_ok else None,
                "other_important_commands": ["ls"]
                + (["./build/calc"] if build_ok else []),
                "can_install_system_packages": False,
                "can_install_project_packages": False,
            }
        )

    def _packages(self, observed: list[str]):
        script = ["cc --version", "make --version"]
        if len(observed) < len(script):
            return script[len(observed)]
        packages = []
        for name, out in zip(["cc", "make"], observed):
            if version := _version(out):
                packages.append({"name": name, "version": version, "source": "system"})
        return Final(packages)


# ---------------------------------------------------------------- the test


@pytest.mark.agent
@pytest.mark.integration
@pytest.mark.regression
def test_github_task_on_c_project_probing_finds_build_and_test_commands(
    tmp_path: Path, c_repo: Path
):
    scripted = ScriptedCDeveloper()
    ConfigSingleton.init(
        FunctionModel(scripted.respond), task_type=GithubTask, output_type=Answer
    )
    working_dir = tmp_path / "working_dir"
    output_dir = tmp_path / "output"

    task = GithubTask(
        issue_statement="Find out how to build and test this project.",
        repo_url=f"file://{c_repo}",
        working_dir=working_dir,
    )
    task_runner.run(task, str(output_dir), output_type=Answer)

    # --- the probing result, as seen by the MetaAgent
    assert scripted.probed_environments, "MetaAgent never received a probed environment"
    env = scripted.probed_environments[-1]
    assert Path(env.project_root) == working_dir
    assert env.git_status.active_git_branch == "main"
    assert env.git_status.has_uncommited_changes is False
    head = subprocess.run(
        ["git", "-C", str(c_repo), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert env.git_status.active_git_commit == head
    assert env.commands.build_command == "make"
    assert env.commands.test_command == "make test"
    assert {p.name for p in env.packages} == {"cc", "make"}

    # --- the build really happened inside the cloned working directory
    assert (working_dir / "build" / "calc").exists()
    assert (working_dir / "build" / "test_calc").exists()

    # --- run artifacts were written, and the bash history shows what the agents saw
    run_dirs = list(output_dir.iterdir())
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    for artifact in ["bash_commands.jsonl.log", "messages.jsonl.log", "usage.json.log"]:
        assert (run_dir / artifact).exists(), artifact

    history = [
        json.loads(line)
        for line in (run_dir / "bash_commands.jsonl.log").read_text().splitlines()
    ]
    by_command = {h["command"]: h["output"] for h in history}
    assert all(h["agent"] == "PROBE" for h in history)
    # hidden folders are skipped, but the project's own files are visible
    assert "output='./Makefile'" in by_command["find . -maxdepth 2 -name Makefile"]
    assert ".devcontainer" not in by_command["find . -maxdepth 2 -name Makefile"]
    assert "./src/main.c" in by_command['find ./src -name "*.c"']
    assert "./src/calc.c" in by_command['find ./src -name "*.c"']
    assert "./Makefile:" in by_command['grep -rn "^test:" .']
    assert "PASS" in by_command["make test"]
