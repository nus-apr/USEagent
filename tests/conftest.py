import functools
import subprocess

import pytest

pytest_plugins = ["pytest_asyncio"]


@functools.cache
def _github_ssh_available() -> bool:
    """True if `git@github.com` accepts this machine's SSH key (checked once per session)."""
    try:
        result = subprocess.run(
            [
                "ssh",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                "-o",
                "StrictHostKeyChecking=accept-new",
                "git@github.com",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    # GitHub answers `ssh -T` with exit code 1 and "successfully authenticated" on success
    return "successfully authenticated" in (result.stderr + result.stdout)


def pytest_runtest_setup(item: pytest.Item) -> None:
    if item.get_closest_marker("requires_github_ssh") and not _github_ssh_available():
        pytest.skip(
            "GitHub SSH authentication is not available (e.g. missing or revoked CI deploy key)"
        )
