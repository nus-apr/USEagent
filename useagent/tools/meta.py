import time
from pathlib import Path

from loguru import logger
from pydantic_ai import RunContext
from pydantic_ai.exceptions import (
    ToolRetryError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelMessage
from pydantic_ai.usage import Usage, UsageLimits

import useagent.common.constants as constants
from useagent.agents.advisor.agent import init_agent as init_advisor_agent
from useagent.agents.checklist.agent import (
    construct_instructions as construct_checklist_instructions,
)
from useagent.agents.checklist.agent import init_agent as init_checklist_agent
from useagent.agents.edit_code.agent import init_agent as init_edit_code_agent
from useagent.agents.probing.agent import init_agent as init_probing_agent
from useagent.agents.search_code.agent import init_agent as init_search_code_agent
from useagent.agents.test_execution.agent import init_agent as init_test_execution_agent
from useagent.agents.vcs.agent import init_agent as init_vcs_agent
from useagent.config import ConfigSingleton
from useagent.pydantic_models.artifacts.code import Location
from useagent.pydantic_models.artifacts.git.diff import DiffEntry
from useagent.pydantic_models.artifacts.git.diff_store import DiffEntryKey, DiffStore
from useagent.pydantic_models.artifacts.test_result import TestResult
from useagent.pydantic_models.common.constrained_types import NonEmptyStr, PositiveInt
from useagent.pydantic_models.info.checklist import CheckList
from useagent.pydantic_models.info.environment import (
    Commands,
    Environment,
    GitStatus,
    Package,
)
from useagent.pydantic_models.task_state import TaskState
from useagent.pydantic_models.tools.cliresult import CLIResult
from useagent.pydantic_models.tools.errorinfo import ArgumentEntry, ToolErrorInfo
from useagent.state.usage_tracker import UsageTracker
from useagent.tools.bash import get_bash_history

USAGE_TRACKER: UsageTracker


def _set_usage_tracker(tracker: UsageTracker) -> None:
    # Small helper to avoid circular imports.
    # We pass the tracker as a reference, so if the agents here write into it, its shared.
    global USAGE_TRACKER
    USAGE_TRACKER = tracker


# ===================================================================
#             Meta-Information Retrieval & Interaction
#    (Non Agentic Interaction with e.g. Task-State or Bash History)
# ===================================================================


def select_diff_from_diff_store(
    ctx: RunContext[TaskState], diff_store_key: str
) -> str | ToolErrorInfo:
    """
    Select a diff (represented as a string) from the TaskState diff_store.
    This tool is suitable to select a final patch to solve some tasks, or can be used to view intermediate results and compare candidates.

    Args:
        diff_store_key (str): the key of which element in the diff store to select.

    Returns:
        str: A string representation of a git diff originating fro mthe current TaskStates diff_store
    """
    if (
        ConfigSingleton.is_initialized()
        and ConfigSingleton.config.optimization_toggles["meta-agent-speed-bumps"]
    ):
        time.sleep(constants.DIFF_STORE_INTERACTION_DELAY)
    diff_store = ctx.deps.diff_store
    return _select_diff_from_diff_store(diff_store, diff_store_key)


def _select_diff_from_diff_store(
    diff_store: DiffStore, index: str
) -> str | ToolErrorInfo:
    logger.info(
        f"[Tool] Invoked select_diff_from_diff_store tool with index {index} ({len(diff_store)} entries in diff_store [{','.join(list(diff_store.id_to_diff.keys())[:8])}])"  # type: ignore
    )
    if len(diff_store) == 0:
        return ToolErrorInfo(
            message="There are currently no diffs stored in the diff-store",
            supplied_arguments=[
                ArgumentEntry("diff_store", str(diff_store)),
                ArgumentEntry("index", str(index)),
            ],
        )
    # DevNote: Let's help a little if we got an integer
    if index.isdigit() and int(index) >= 0:
        index = "diff_" + index
    if index not in diff_store.id_to_diff.keys():  # type: ignore
        logger.debug(
            f"[Tool] poor key-choice: {index} was tried to select but does not exist [{','.join(list(diff_store.id_to_diff.keys())[:8])}]"  # type: ignore
        )
        appendix = "Available keys in diff_store: " + " ".join(
            list(diff_store.id_to_diff.keys())[:8]  # type: ignore
        )
        return ToolErrorInfo(
            message=f"Key {index} was not in the diff_store. {appendix}",
            supplied_arguments=[
                ArgumentEntry("diff_store", str(diff_store)),
                ArgumentEntry("index", str(index)),
            ],
        )
    else:
        # TODO: Pull diff_store.id_to_diff up and have only one type ignore here.
        entry: DiffEntry = diff_store.id_to_diff[index]  # type: ignore
        if not entry.diff_content or not (entry.diff_content.strip()):
            logger.warning("[Tool] An empty diff was selected by the agent.")
        return entry.diff_content


def view_task_state(ctx: RunContext[TaskState]) -> str:
    """View the current task state.
    Use this tool to retrieve the up-to-date task state, including code locations, test locations, the diff store, and additional knowledge.

    Returns:
        str: The string representation of the current task state.
    """
    if (
        ConfigSingleton.is_initialized()
        and ConfigSingleton.config.optimization_toggles["meta-agent-speed-bumps"]
    ):
        time.sleep(constants.DIFF_STORE_INTERACTION_DELAY)
    logger.info("[Tool] Invoked view_task_state")
    res = ctx.deps.to_model_repr()
    logger.debug(f"[Tool] view_task_state result: {res}")
    return res


def view_command_history(
    limit: PositiveInt = 5,
) -> list[tuple[NonEmptyStr, NonEmptyStr, CLIResult | ToolErrorInfo | Exception]]:
    """
    Inspect the recently used commands and their outputs.
    Can be an empty list, in case you have not used any agent that uses any commandline.

    Args:
        limit (PositiveInt): additional limitation to the last `limit` entries, default: last 5.
    Returns:
        list(Tuple[str,str,CLIResult | ToolErrorInfo | Exception]): A list of (utmost) the last 50 commands used and their output.
    """
    return list(get_bash_history())[-limit:]


# ===================================================================
#                      Agent-Agent Calls
#           (complex tools that wrap other agents)
# ===================================================================


# DevNote: Every probing agent needs a user prompt. Without one the request only holds instructions,
# which the OpenAI Responses API (used e.g. for `openai-responses:` and `ollama:` models) rejects with
# "One of input ... must be provided". It also gives the model an explicit goal for each probing step.
_PROBE_PROMPTS: dict[str, str] = {
    "project_root": "Determine the root directory of the project, starting from the current working directory.",
    "git_status": "Report the git status of the project in the current working directory.",
    "commands": "Identify and verify the most relevant commands (setup, build, test, run, linting) of the project in the current working directory.",
    "packages": "Identify the relevant packages installed on the system and in the development environment of the project in the current working directory.",
}


async def probe_environment(ctx: RunContext[TaskState]) -> Environment:
    """Investigate the currently active environment relevant to the project.

    This is a tool very relevant if you
        - start a new task
        - received a lot of errors related to project structure
        - received a lot of errors related to commands and command arguments
        - perceived errors related to permission
        - switched environments
        - altered the environment, e.g. by performing installations

    This action can be considered safe, but you might want to avoid calling it too often in favour of costs and runtime.

    Returns:
        Environment: Currently active environment, as detected by the sub-agent.

    As a side effect, the current environment in the TaskState will be set to the newly obtained one.
    """
    logger.info("[MetaAgent] Invoked probe_environment")

    logger.trace("[Probing Agent] Looking for Project root (Path)")
    path_probing_agent = init_probing_agent(output_type=Path, deps_type=None)
    path_probing_agent_result = await path_probing_agent.run(
        _PROBE_PROMPTS["project_root"],
        deps=None,
        usage_limits=UsageLimits(
            request_limit=constants.PROBING_AGENT_WORKDIR_REQUEST_LIMIT
        ),
    )
    project_root = path_probing_agent_result.output

    logger.trace("[Probing Agent] Looking for Git Information")
    git_probing_agent = init_probing_agent(output_type=GitStatus, deps_type=None)
    git_probing_agent_result = await git_probing_agent.run(
        _PROBE_PROMPTS["git_status"],
        usage_limits=UsageLimits(
            request_limit=constants.PROBING_AGENT_GIT_REQUEST_LIMIT
        ),
    )
    git_status = git_probing_agent_result.output

    logger.trace("[Probing Agent] Looking for Important Commands")
    dep_commands = Commands(build_command='echo "TODO: Identify" && :')
    command_probing_agent = init_probing_agent(output_type=Commands, deps_type=Commands)
    command_probing_agent_result = await command_probing_agent.run(
        _PROBE_PROMPTS["commands"],
        deps=dep_commands,
        usage_limits=UsageLimits(
            request_limit=constants.PROBING_AGENT_COMMAND_REQUEST_LIMIT
        ),
    )
    commands = command_probing_agent_result.output

    logger.trace("[Probing Agent] Looking for Packages")
    package_probing_agent = init_probing_agent(
        output_type=list[Package], deps_type=list[Package]
    )
    package_probing_agent_result = await package_probing_agent.run(
        _PROBE_PROMPTS["packages"],
        deps=[],
        usage_limits=UsageLimits(
            request_limit=constants.PROBING_AGENT_PACKAGE_REQUEST_LIMIT
        ),
    )
    packages = package_probing_agent_result.output

    env = Environment(
        project_root=project_root,
        git_status=git_status,
        commands=commands,
        packages=packages,
    )

    next_id: int = len(ctx.deps.known_environments.keys())

    logger.info(
        f"[MetaAgent] Probing finished for {env.project_root} @ {env.git_status.active_git_commit} (Stored as {'env_'+str(next_id)})"
    )
    ctx.deps.active_environment = env
    ctx.deps.known_environments["env_" + str(next_id)] = env

    probing_usage: Usage = (
        path_probing_agent_result.usage()
        + git_probing_agent_result.usage()
        + command_probing_agent_result.usage()
        + package_probing_agent_result.usage()
    )

    USAGE_TRACKER.add("PROBE", probing_usage)

    return env


async def execute_tests(ctx: RunContext[TaskState], instruction: str) -> TestResult:
    """Execute the projects tests or a subset of the tests.

    The required instructions should contain a detailed description of
    - The goal of the tests that you want to execute (i.e. what is it that you want to test)
    - any test files you already know to be relevant
    - whether you expect to need the whole test-suite, or only a subset
    - any code-locations that you want to be tested

    This test execution might be costly, so consider gathering information first on what to execute.

    Args:
        instruction (str): Comprehensive instruction for the test execution, including tests, files, test-goals, relevant locations. Give as many details as possible.

    Returns:
        TestResult: A summary of the executed tests and their output, as well as the actually executed command.
    """
    logger.info("[MetaAgent] Invoked execute_tests")
    logger.debug(f"[MetaAgent] Instructions to Execute Tests: {instruction}")

    test_agent = init_test_execution_agent()
    test_agent_output = await test_agent.run(
        instruction,
        deps=ctx.deps,
        usage_limits=UsageLimits(
            request_limit=constants.EXECUTE_TESTS_AGENT_REQUEST_LIMIT
        ),
    )
    test_result: TestResult = test_agent_output.output

    logger.info(f"[Test Execution Agent] Tests resulted in {test_result}")

    USAGE_TRACKER.add(test_agent.name, test_agent_output.usage())

    return test_result


async def search_code(ctx: RunContext[TaskState], instruction: str) -> list[Location]:
    """Search for relevant locations in the codebase. Only search in source code files, not test files.

    Args:
        instruction (str): Comprehensive instruction for the search, including keywords, file types, and other criteria. Give as many details as possible to improve the search results.

    Returns:
        list[Location]: List of locations in the codebase that match the search criteria.
    """
    logger.info(f"[MetaAgent] Invoked search_code with instruction: {instruction}")
    search_code_agent = init_search_code_agent()
    search_code_agent_result = await search_code_agent.run(
        instruction,
        deps=ctx.deps,
        usage_limits=UsageLimits(request_limit=constants.SEARCH_AGENT_REQUEST_LIMIT),
    )
    locations = search_code_agent_result.output
    logger.info(
        f"[MetaAgent] search_code result found: {len(locations)} locations (see TRACE for detail)"
    )
    logger.trace(f"Locations were: {locations}")

    # update task state with the found code locations
    ctx.deps.code_locations.extend(locations)

    USAGE_TRACKER.add(search_code_agent.name, search_code_agent_result.usage())
    return locations


async def edit_code(
    ctx: RunContext[TaskState], instruction: str
) -> DiffEntryKey | ToolErrorInfo | None:
    """Edit the codebase based on the provided instruction.

    To invoke the EditCode tool, think step by step:
        1. What kind of new edit is needed?
        2. Are there already existing, promising partial changes? If so, point them out, relative to the patches you have seen so far
        3. Are there any bad or distracting elements in existing changes? If so, point out to correct noisy and poor elements

    In your instructions, do not reference any existing artifacts or conversations - describe the necessary changes as if you start a new conversation.
    If there is important information, such as files, lines or snippets that you would like, re-introduce them in your instruction.

    Args:
        instruction (str): Instruction for the code edit. The instrution should be very specific, typically should include where in the codebase to edit (files, lines, etc.), what to change, and how to change it.

    Returns:
        DiffEntryKey: A pointer into your TaskState's diff_store that contains a unified diff of the changes that can be applied to the codebase.
    """
    logger.info(f"[MetaAgent] Invoked edit_code with instruction: {instruction}")
    try:
        edit_code_agent = init_edit_code_agent()

        edit_result = await edit_code_agent.run(
            instruction,
            deps=ctx.deps,
            usage_limits=UsageLimits(
                request_limit=constants.EDIT_CODE_AGENT_REQUEST_LIMIT
            ),
        )
        diff_key: DiffEntryKey = edit_result.output
        logger.info(f"[MetaAgent] edit_code result: {diff_key}")
        # DevNote: Since #44 adding diffs to diffstore is done at `extract_diff`
        USAGE_TRACKER.add(edit_code_agent.name, edit_result.usage())
        return diff_key

    except UsageLimitExceeded as usage_exc:
        logger.error(
            f"[MetaAgent] `edit_code` failed due to number of requests {usage_exc}, returning a ToolErrorInfo about it"
        )
        return ToolErrorInfo(
            message="There have been issue following your instructions for `edit_code`. Either they have been too complex or too vague, or they caused an issue within the pydantic_ai framework. Reconsider your instructions and consider doing `step-by-step` changes. If the task is in a corrupted / poor state (e.g. a file was deleted that should not be), try to restore a good state of the project before editing again."
        )
    except (
        UnexpectedModelBehavior,
        ToolRetryError,
    ) as ai_model_behavior_exc:
        # DevNote: UnexpectedModelBehavior is for output retries, ToolRetryError is for tool retries.
        logger.error(
            f"[MetaAgent] `edit_code` failed due to model behavior {ai_model_behavior_exc}, returning a ToolErrorInfo about it"
        )
        return ToolErrorInfo(
            message=f"There have been issue executing your instructions for `edit_code`. Either they have been too complex, or they caused an issue within the pydantic_ai framework. Reconsider your instructions regarding to the error {ai_model_behavior_exc} and try to avoid it. If the task is in a corrupted / poor state (e.g. a file was deleted that should not be), try to restore a good state of the project before editing again."
        )
    except Exception as e:
        # TODO: Do we have to look for more issues here? Do we want to?
        # There are at least ModelHTTP Errors but I think those are valid to end the run.
        raise e


async def vcs(
    ctx: RunContext[TaskState], instruction: str
) -> DiffEntryKey | str | None:
    """Perform tasks related to version-management given the provided instruction.

    Args:
        instruction (str): Instruction for the version management. The instruction should be specific, typically should include the expected outcome and whether or not a action should be performed. Pay special attention to describe the expected start and end state, if a change in the VCS is required.

    Returns:
        DiffEntryKey | str | None: A pointer to a git-diff in the diffstore of the relevant entry, a string answering a question or retrieving other information, or None in case the performed action did not need any return value.
    """
    logger.info(f"[MetaAgent] Invoked vcs_agent with instruction: {instruction}")
    vcs_agent = init_vcs_agent()

    vcs_result = await vcs_agent.run(
        instruction,
        deps=ctx.deps,
        usage_limits=UsageLimits(request_limit=constants.VCS_AGENT_REQUEST_LIMIT),
    )

    if isinstance(vcs_result.output, str) and vcs_result.output.startswith("diff_"):
        diff_key: DiffEntryKey = vcs_result.output
        logger.info(f"[MetaAgent] vcs_agent diff-key result: {diff_key}")
    elif isinstance(vcs_result.output, str):
        logger.info(
            f"[MetaAgent] VCS-agent returned a string-response: {vcs_result.output}"
        )
    elif vcs_result.output is None:
        logger.info("[MetaAgent] VCS-agent returned `None`")
    USAGE_TRACKER.add(vcs_agent.name, vcs_result.usage())
    return vcs_result.output


# ==========================================================================
#                             Non-Tool Agent Calls
#    (We call agents in the broader logic, but not provide them as tools)
# ==========================================================================


def advising_on_doubts(
    artifact: str,
    doubts: str,
    task_desc: str,
    cmd_history: list[str],
    message_history: list[ModelMessage] | None = None,
) -> NonEmptyStr:
    instructions = (
        f"The user was given this task:\n{task_desc}\n For which you created {artifact} \nThere are doubts remaining about this:\n{doubts}\n"
        f"For your judgement, also consider the existing message history. The provided message history might have been shortened to only the newest messages."
        f"These were the last executed commands and their results:"
        "\n".join(cmd_history)
    )

    advisor_agent = init_advisor_agent()
    advise_result = advisor_agent.run_sync(
        instructions,
        message_history=message_history,
        usage_limits=UsageLimits(request_limit=constants.ADVISOR_AGENT_REQUEST_LIMIT),
    )
    logger.debug(f"[Meta] Advice received from Advisor Agent: {advise_result.output}")
    USAGE_TRACKER.add(advisor_agent.name, advise_result.usage())
    return advise_result.output


def _gather_checklist(
    task_instruction: str,
    task_state: TaskState,
    cmd_history: list[str],
    environment: Environment | None,
    message_history: list[ModelMessage] | None = None,
) -> CheckList:
    logger.debug("[Meta] Asking for CheckList")
    instructions = construct_checklist_instructions(
        original_task=task_instruction,
        bash_history=cmd_history,
        task_state=task_state,
        environment=environment,
    )

    checklist_agent = init_checklist_agent()
    empty_checklist: CheckList = CheckList()

    checklist_result = checklist_agent.run_sync(
        instructions,
        deps=empty_checklist,
        usage_limits=UsageLimits(request_limit=constants.CHECKLIST_AGENT_REQUEST_LIMIT),
        message_history=message_history,
    )
    logger.debug(f"[Meta] CheckList result: {checklist_result.output}")
    USAGE_TRACKER.add(checklist_agent.name, checklist_result.usage())
    return checklist_result.output
