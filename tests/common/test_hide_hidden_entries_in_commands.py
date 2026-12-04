import subprocess
from pathlib import Path

import pytest

from useagent.common.command_utility import (
    hide_hidden_entries_from_grep,
    hide_hidden_folders_from_find,
)


@pytest.fixture
def c_project(tmp_path: Path) -> Path:
    """A small C-like project with hidden folders that should be skipped."""
    (tmp_path / "src" / ".cache").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    (tmp_path / "Makefile").write_text("all:\n")
    (tmp_path / "src" / "main.c").write_text("int main(){return 0;}\n")
    (tmp_path / "src" / "util.h").write_text("int main_helper;\n")
    (tmp_path / "tests" / "test_main.c").write_text("int main(){return 1;}\n")
    (tmp_path / "src" / ".cache" / "cached.c").write_text("int main;\n")
    (tmp_path / ".git" / "objects" / "obj.c").write_text("int main;\n")
    (tmp_path / ".env").write_text("KEY=main\n")
    return tmp_path


def _run(command: str, cwd: Path) -> list[str]:
    out = subprocess.run(
        command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=10
    )
    assert "paths must precede expression" not in out.stderr, out.stderr
    assert "warning" not in out.stderr.lower(), out.stderr
    return sorted(line for line in out.stdout.splitlines() if line.strip())


# ---------------------------------------------------------------- find


@pytest.mark.tool
@pytest.mark.regression
@pytest.mark.parametrize(
    "command",
    [
        'find . -name "*.c"',
        "find . -name '*.c' -type f",
        "find ./src ./tests -name '*.c'",
        "find src tests -name '*.c'",
        "find -L . -name '*.c'",
        "find . \\( -name '*.c' -o -name '*.h' \\)",
        "find . -maxdepth 3 -name '*.c'",
        "find . -type f",
        "find .",
        "find",
        "find . -name '*.c' | sort",
        "find . -name '*.c' 2>/dev/null",
        "find . -name '*.c' -print",
        "find . -name '*.c' -exec echo {} \\;",
    ],
)
def test_rewritten_find_should_match_original_minus_hidden_entries(
    c_project: Path, command: str
):
    original = _run(command, c_project)
    rewritten_command = hide_hidden_folders_from_find(command)
    rewritten = _run(rewritten_command, c_project)

    def _in_or_is_hidden_folder(line: str) -> bool:
        parts = [p for p in Path(line).parts if p not in {".", ".."}]
        hidden_parents = any(p.startswith(".") for p in parts[:-1])
        is_hidden_dir = (
            bool(parts) and parts[-1].startswith(".") and (c_project / line).is_dir()
        )
        return hidden_parents or is_hidden_dir

    # hidden folders (and their content) are skipped, hidden files like `.env` stay visible
    expected = [line for line in original if not _in_or_is_hidden_folder(line)]
    assert rewritten == expected, rewritten_command
    assert rewritten, "rewritten find must still find the project files"


@pytest.mark.tool
@pytest.mark.regression
def test_find_dot_with_name_should_not_return_only_dot(c_project: Path):
    # Regression: the old rewrite pruned the start point `.` itself and only printed `.`
    result = _run(hide_hidden_folders_from_find('find . -name "*.c"'), c_project)
    assert result == ["./src/main.c", "./tests/test_main.c"]


@pytest.mark.tool
@pytest.mark.parametrize(
    "command",
    [
        "find .git -name '*.c'",
        "find ./src/.cache -name '*.c'",
        "find . -depth -name '*.c'",
        "find . -name '*.o' -delete",
        "ls -la",
        "findmnt",
        "find . -name 'unterminated",
    ],
)
def test_find_rewrite_should_leave_command_untouched(command: str):
    assert hide_hidden_folders_from_find(command) == command


@pytest.mark.tool
def test_find_rewrite_should_keep_trailing_pipeline():
    rewritten = hide_hidden_folders_from_find("find . -name '*.c' | head -n 5")
    assert rewritten.endswith(" | head -n 5")
    assert rewritten.startswith("find . -type d -name '.?*' -prune -o ")


# ---------------------------------------------------------------- grep


@pytest.mark.tool
@pytest.mark.regression
@pytest.mark.parametrize(
    "command, expected_files",
    [
        (
            "grep -rln main .",
            ["./.env", "./src/main.c", "./src/util.h", "./tests/test_main.c"],
        ),
        ("grep -rln main ./src", ["./src/main.c", "./src/util.h"]),
        ("grep -rln main src tests", ["src/main.c", "src/util.h", "tests/test_main.c"]),
        ("grep -rln main", [".env", "src/main.c", "src/util.h", "tests/test_main.c"]),
        ("grep -rln --include='*.c' main .", ["./src/main.c", "./tests/test_main.c"]),
        ("grep -rln main . --include='*.h'", ["./src/util.h"]),
        ("grep -ln main src/main.c", ["src/main.c"]),
    ],
)
def test_rewritten_grep_should_find_project_files_but_skip_hidden_folders(
    c_project: Path, command: str, expected_files: list[str]
):
    rewritten_command = hide_hidden_entries_from_grep(command)
    assert rewritten_command != command
    assert _run(rewritten_command, c_project) == sorted(expected_files)


@pytest.mark.tool
@pytest.mark.parametrize(
    "command",
    ["grep KEY .env", "grep -rn main .git", "egrep -rn main .", "rg main"],
)
def test_grep_rewrite_should_leave_command_untouched(command: str):
    assert hide_hidden_entries_from_grep(command) == command


@pytest.mark.tool
@pytest.mark.regression
def test_grep_rewrite_should_not_disable_include(c_project: Path):
    # Regression: a prepended `--exclude` made GNU grep ignore the agent's `--include`
    command = hide_hidden_entries_from_grep("grep -rl --include='*.h' main .")
    assert _run(command, c_project) == ["./src/util.h"]


@pytest.mark.tool
def test_grep_on_explicit_hidden_file_should_still_work(c_project: Path):
    command = hide_hidden_entries_from_grep("grep KEY .env")
    assert _run(command, c_project) == ["KEY=main"]
