"""What a build is launched with: the short named list, and nothing else.

The design pass of 21 September 2026 (item 1, second revision, section D):
*"Builds and checks are launched with a short list of named settings, not a copy
of everything."* Until then a build was launched with ``env=os.environ.copy()``
— whatever the launching process happened to be holding, an operator's shell and
all.

These tests hold two things down. The list is the list, in one place. And
nothing that is not on it gets through, **including a credential planted in the
parent environment** — which is the whole reason the list exists.

Nothing here starts a process, reads anyone's real environment, or touches any
service. The "parent environment" in every test is a dictionary made here.
"""

from __future__ import annotations

import re
from pathlib import Path

from forge.launch_environment import (
    GUARDKIT_FACTORY_LAUNCH_ENV,
    GUARDKIT_MEMORY_PROJECT_ENV,
    GUARDKIT_RUN_OWNER_ENV,
    LAUNCH_SETTINGS,
    SETTINGS_DELIBERATELY_NOT_PASSED,
    build_launch_env,
    launch_setting_names,
)

#: A parent environment shaped like the runner's, plus everything a real
#: process picks up that a build has no business seeing.
PARENT = {
    # on the list
    "PATH": "/opt/venv/bin:/usr/bin",
    "HOME": "/home/agent",
    "TMPDIR": "/scratch",
    "FORGE_GUARDKIT_PATH": "/opt/venv/bin/guardkit",
    "GUARDKIT_HARNESS": "langgraph",
    "FORGE_CONFIG_PATH": "/state/forge.yaml",
    "FORGE_RECEIPTS_DIR": "/receipts",
    "FORGE_NATS_URL": "nats://bus:4222",
    "FORGE_IMAGE_IDENTITY": "e" * 64,
    "OPENAI_BASE_URL": "http://localhost:9000/v1",
    "OPENAI_API_KEY": "placeholder",
    "ANTHROPIC_BASE_URL": "http://localhost:9000",
    "GUARDKIT_LOCAL_SEAT_HOSTS": "seat.internal",
    "GUARDKIT_TIMEOUT_MULTIPLIER": "4.0",
    "GUARDKIT_AUTOBUILD_TASK_TIMEOUT_FLOOR": "900",
    "GUARDKIT_SDK_TIMEOUT": "1800",
    "GUARDKIT_STAMP_MODEL": "a-stamp-model",
    "GUARDKIT_STAMP_MODEL_URL": "http://localhost:4000/v1",
    "GUARDKIT_STAMP_MODEL_TIMEOUT_S": "30",
    "GUARDKIT_STAMP_MODEL_MAX_TOKENS": "4096",
    "GUARDKIT_FEATURE_CHECK_MODEL": "a-check-model",
    "GUARDKIT_QAV_SHADOW": "1",
    "GUARDKIT_QAV_SHADOW_URL": "http://router:4000/v1",
    "GUARDKIT_QAV_PROBE_URL": "http://switchboard:9000",
    "GUARDKIT_MAX_PARALLEL_TASKS": "2",
    "GUARDKIT_WAVE_SAME_AREA": "parallel",
    "GUARDKIT_PLAYER_MODEL_LIMITS": "another-model=4",
    "GUARDKIT_ARCH_CONFORMANCE_BLOCKING": "1",
    "GUARDKIT_ZERO_TEST_BLOCKING": "1",
    "GUARDKIT_BOOT_SMOKE_BLOCKING": "1",
    "GUARDKIT_SECURITY_CHECK_BLOCKING": "1",
    "GUARDKIT_REVIEW_REPAIR_TURN": "0",
    "GUARDKIT_AUTOBUILD_PRESERVE_DEBUG": "1",
    "FLEET_MEMORY_ENABLED": "true",
    "FLEET_MEMORY_MCP_URL": "http://memory-door:31822/mcp",
    "FACTORY_WEB_DOOR_URL": "http://web-door:31826",
    "FLEET_MEMORY_PG_DSN": "postgresql://somewhere/memory",
    "FLEET_MEMORY_EMBED_URL": "http://embed:9000",
    "FLEET_MEMORY_EMBED_MODEL": "embed",
    "FLEET_MEMORY_EMBED_DIMS": "1024",
    "FLEET_MEMORY_NATS_URL": "nats://bus:4222",
    "GUARDKIT_NATS_PASSWORD": "opaque",
    # NOT on the list, and every one of these was reaching builds before
    "FORGE_DB_PATH": "/state/.forge/forge.db",
    "FORGE_SIDECAR_IN_SANDBOX": "1",
    "FORGE_BUILD_MONITOR": "1",
    "SSH_AUTH_SOCK": "/run/user/1000/keyring/ssh",
    "GH_TOKEN": "the-publishing-credential-nobody-should-see",
    "AWS_SECRET_ACCESS_KEY": "another-one",
    "SUDO_ASKPASS": "/usr/bin/askpass",
    "LS_COLORS": "an operator's shell, in full",
}


# ---------------------------------------------------------------------------
# The list is a list, written down once
# ---------------------------------------------------------------------------


def test_a_project_tools_own_setting_is_not_on_the_central_list() -> None:
    """A package manager's cache is the project's to declare, not the factory's.

    22 September 2026: the central list once carried one Python package
    manager's cache, and a project built with any other tool got nothing.
    Central code names no project tool; what a project's builds need beyond
    the factory's own settings is declared by the project (next stage).
    """
    parent = dict(PARENT)
    parent.update({"UV_CACHE_DIR": "/scratch/uv", "npm_config_cache": "/scratch/npm",
                   "CARGO_HOME": "/scratch/cargo", "GRADLE_USER_HOME": "/scratch/gradle"})
    env = build_launch_env(parent=parent)
    for name in ("UV_CACHE_DIR", "npm_config_cache", "CARGO_HOME", "GRADLE_USER_HOME"):
        assert name not in env
    assert "UV_CACHE_DIR" not in launch_setting_names()


def test_every_setting_carries_a_reason() -> None:
    """A setting that is not worth a sentence is not worth handing to a build."""
    for name, reason in LAUNCH_SETTINGS:
        assert name and name.strip() == name
        assert reason and len(reason) > 20, name


def test_the_list_names_nothing_twice() -> None:
    names = launch_setting_names()
    assert len(names) == len(set(names))


def test_the_list_is_short() -> None:
    """"A SHORT named list" is the design's own wording, and it stays short: a
    list nobody can read is the copy-of-everything by another name.

    Raised from 30 to 37 on 5 October 2026 for the four settings of the plan's
    stamp check and the three of the QA verifier's second opinion, which the
    list had left out (see the tests below).

    Raised from 37 to 38 on 13 October 2026 for FORGE_IMAGE_IDENTITY, which
    the build system records beside each build and this list had left out.

    Raised from 38 to 39 on 14 October 2026 for FLEET_MEMORY_MCP_URL, the
    memory door a build in the sandbox reads and writes memory through now
    that no database address or bus password is handed in there.

    Raised from 39 to 40 on 17 October 2026 for GUARDKIT_SECURITY_CHECK_BLOCKING,
    the security check's operator switch, off today, which must travel when it is
    turned on rather than be dropped silently as the first switch once was.

    Raised from 40 to 43 on 1 November 2026 for GUARDKIT_REVIEW_REPAIR_TURN,
    GUARDKIT_LOCAL_SEAT_HOSTS and GUARDKIT_AUTOBUILD_PRESERVE_DEBUG, which every
    sandbox carried and this list dropped (see the drift test below).

    Raised from 43 to 44 on 5 December 2026 for GUARDKIT_FEATURE_CHECK_MODEL,
    the model group the product's whole-feature check calls, which must reach
    the build or the check silently keeps the builder's thinking model.

    Raised from 44 to 45 on 12 December 2026 for FACTORY_WEB_DOOR_URL, the web
    door's address, which the builder and the end review need for their web
    search and page tools; the door holds the search key, so no key travels."""
    assert len(LAUNCH_SETTINGS) <= 45


def test_the_list_names_no_language_framework_or_product() -> None:
    """The factory is agnostic: nothing on this list belongs to one kind of
    project."""
    forbidden = (
        "PYTHON", "PYTEST", "PIP", "POETRY", "NODE", "NPM", "YARN", "PNPM",
        "GRADLE", "MAVEN", "JAVA", "DOTNET", "GO", "CARGO", "RUBY", "RAILS",
        "DJANGO", "FLASK", "POSTGRES", "MYSQL", "REDIS", "MONGO", "HTTP_PORT",
        "DOCKER", "KUBE", "AWS", "GCP", "AZURE", "API_TEST", "STUDY_TUTOR",
    )
    for name, _reason in LAUNCH_SETTINGS:
        upper = name.upper()
        for word in forbidden:
            assert word not in upper, f"{name} names {word}"


def test_what_is_left_out_is_named_too() -> None:
    """So nobody has to wonder whether they were forgotten."""
    left_out = {name for name, _ in SETTINGS_DELIBERATELY_NOT_PASSED}
    assert "FORGE_DB_PATH" in left_out
    assert left_out.isdisjoint(set(launch_setting_names()))


# ---------------------------------------------------------------------------
# Nothing that is not on the list gets through
# ---------------------------------------------------------------------------


def test_the_launch_environment_is_exactly_the_list() -> None:
    env = build_launch_env(
        parent=PARENT, memory_project="widget_shop", run_owner="build-FEAT-W-1"
    )

    expected = set(launch_setting_names())
    assert set(env) == expected


def test_a_credential_planted_in_the_parent_environment_does_not_leak() -> None:
    """The reason the list exists, said as a test."""
    env = build_launch_env(parent=PARENT, memory_project="widget_shop")

    assert "GH_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "SSH_AUTH_SOCK" not in env
    # and not hiding inside a value, either
    assert all(
        "the-publishing-credential-nobody-should-see" not in value
        for value in env.values()
    )


def test_the_coordinators_ledger_is_not_handed_to_a_build() -> None:
    """Section D of the design turns on a build being unable to write the
    ledger. The sandbox's own start script already unsets this; so does this."""
    env = build_launch_env(parent=PARENT, memory_project="widget_shop")

    assert "FORGE_DB_PATH" not in env


def test_the_values_that_do_come_through_are_the_parents_own() -> None:
    env = build_launch_env(parent=PARENT, memory_project="widget_shop")

    assert env["PATH"] == "/opt/venv/bin:/usr/bin"
    assert env["FORGE_GUARDKIT_PATH"] == "/opt/venv/bin/guardkit"
    assert env["GUARDKIT_HARNESS"] == "langgraph"
    assert env["FLEET_MEMORY_PG_DSN"] == "postgresql://somewhere/memory"


def test_both_time_limits_the_machine_sets_reach_the_build() -> None:
    """The base time for one attempt, and the time for one task.

    3 October 2026: the machine's settings had set both since 18 September,
    but this list carried only the second, so every build ran each attempt on
    the build system's shorter default. Both names are written out here rather
    than imported from the build system, which this repository does not depend
    on.
    """
    env = build_launch_env(parent=PARENT, memory_project="widget_shop")

    assert env["GUARDKIT_SDK_TIMEOUT"] == "1800"
    assert env["GUARDKIT_AUTOBUILD_TASK_TIMEOUT_FLOOR"] == "900"


def test_a_setting_the_parent_does_not_have_stays_unset() -> None:
    """An unset setting is not an empty one: almost everything that reads these
    treats the two differently."""
    env = build_launch_env(parent={"PATH": "/usr/bin"}, memory_project="widget_shop")

    # The two the launch DECIDES rather than inherits are always there: which
    # memory this work belongs to, and the fact that a factory launched it.
    assert set(env) == {
        "PATH",
        GUARDKIT_MEMORY_PROJECT_ENV,
        GUARDKIT_FACTORY_LAUNCH_ENV,
    }
    assert "GUARDKIT_HARNESS" not in env


# ---------------------------------------------------------------------------
# A switch the owner turned on keeps working
# ---------------------------------------------------------------------------

#: The three switches the build system reads straight out of the environment at
#: build time. Each one ships OFF, and an operator turns it on by dropping a
#: file beside the runner's unit that sets it — the drop-in's own comment calls
#: itself "the whole switch". They are written out here, and not imported from
#: the build system, because this repository does not depend on it: if one is
#: ever renamed there, this test is where the rename surfaces.
#:
#: WHY THIS TEST EXISTS. The named list was written without them, and a named
#: list that leaves out a switch turns it off — silently. No error, no log line,
#: the drop-in still sitting there looking switched on, and architecture
#: findings quietly not reaching the code generator any more.
OPERATOR_SWITCHES = (
    "GUARDKIT_ARCH_CONFORMANCE_BLOCKING",
    "GUARDKIT_ZERO_TEST_BLOCKING",
    "GUARDKIT_BOOT_SMOKE_BLOCKING",
    "GUARDKIT_SECURITY_CHECK_BLOCKING",
)


def test_a_switch_the_owner_turned_on_reaches_the_build() -> None:
    env = build_launch_env(parent=PARENT, memory_project="widget_shop")

    for switch in OPERATOR_SWITCHES:
        assert env.get(switch) == "1", switch


def test_every_operator_switch_is_accounted_for_one_way_or_the_other() -> None:
    """On the list with its reason, or on the left-out list with its reason.
    Never simply missing, which is how the first one was lost."""
    named = set(launch_setting_names()) | {
        name for name, _ in SETTINGS_DELIBERATELY_NOT_PASSED
    }
    for switch in OPERATOR_SWITCHES:
        assert switch in named, switch


def test_a_switch_nobody_turned_on_is_not_invented() -> None:
    """Today only the architecture one is set on this estate. The other two must
    stay unset rather than arrive as an empty string, which several readers of
    these treat as a value."""
    parent = {
        name: value
        for name, value in PARENT.items()
        if name not in (
            "GUARDKIT_ZERO_TEST_BLOCKING",
            "GUARDKIT_BOOT_SMOKE_BLOCKING",
            "GUARDKIT_SECURITY_CHECK_BLOCKING",
        )
    }

    env = build_launch_env(parent=parent, memory_project="widget_shop")

    assert env["GUARDKIT_ARCH_CONFORMANCE_BLOCKING"] == "1"
    assert "GUARDKIT_ZERO_TEST_BLOCKING" not in env
    assert "GUARDKIT_BOOT_SMOKE_BLOCKING" not in env
    assert "GUARDKIT_SECURITY_CHECK_BLOCKING" not in env


# ---------------------------------------------------------------------------
# The memory name is decided per build, never inherited
# ---------------------------------------------------------------------------


def test_the_memory_name_is_set_from_the_record() -> None:
    env = build_launch_env(parent=PARENT, memory_project="widget_shop")

    assert env[GUARDKIT_MEMORY_PROJECT_ENV] == "widget_shop"


def test_nothing_recorded_means_the_name_is_not_set_at_all() -> None:
    """Never a guess, and never "guardkit": with no name the build system reads
    the project's own declaration in the folder it is building, and runs with
    memory off if there is none."""
    env = build_launch_env(parent=PARENT, memory_project=None)

    assert GUARDKIT_MEMORY_PROJECT_ENV not in env
    env_blank = build_launch_env(parent=PARENT, memory_project="   ")
    assert GUARDKIT_MEMORY_PROJECT_ENV not in env_blank


def test_a_name_in_the_parent_environment_never_decides_it() -> None:
    """The name comes from what Forge read at the starting commit, not from
    whatever the launching process was carrying."""
    parent = {**PARENT, GUARDKIT_MEMORY_PROJECT_ENV: "somebody_elses_memory"}

    handed = build_launch_env(parent=parent, memory_project="widget_shop")
    none_recorded = build_launch_env(parent=parent, memory_project=None)

    assert handed[GUARDKIT_MEMORY_PROJECT_ENV] == "widget_shop"
    assert GUARDKIT_MEMORY_PROJECT_ENV not in none_recorded


def test_the_name_is_trimmed_but_never_rewritten() -> None:
    env = build_launch_env(parent=PARENT, memory_project="  widget_shop  ")

    assert env[GUARDKIT_MEMORY_PROJECT_ENV] == "widget_shop"


def test_two_launches_of_the_same_build_are_identical() -> None:
    first = build_launch_env(parent=PARENT, memory_project="widget_shop")
    second = build_launch_env(parent=PARENT, memory_project="widget_shop")

    assert first == second
    assert list(first) == list(second)


def test_the_answer_is_a_new_dictionary_every_time() -> None:
    first = build_launch_env(parent=PARENT, memory_project="widget_shop")
    first["PATH"] = "tampered"
    second = build_launch_env(parent=PARENT, memory_project="widget_shop")

    assert second["PATH"] == "/opt/venv/bin:/usr/bin"


# ---------------------------------------------------------------------------
# Concurrent builds (3 October 2026)
# ---------------------------------------------------------------------------

#: The build system's own concurrency settings. Written out here rather than
#: imported from the build system, which this repository does not depend on.
CONCURRENCY_SETTINGS = {
    "GUARDKIT_MAX_PARALLEL_TASKS": "1",
    "GUARDKIT_WAVE_SAME_AREA": "serial",
    "GUARDKIT_PLAYER_MODEL_LIMITS": "a-model=2",
}


def test_the_build_systems_concurrency_settings_reach_the_build() -> None:
    """How many tasks at once, whether two tasks in one area wait for each
    other, and the builder's model window and reply limit. Set on the machine,
    they reach the build; unset, the build system keeps its own defaults."""
    env = build_launch_env(parent={**PARENT, **CONCURRENCY_SETTINGS})
    for name, value in CONCURRENCY_SETTINGS.items():
        assert env[name] == value

    unset = build_launch_env(
        parent={k: v for k, v in PARENT.items() if k not in CONCURRENCY_SETTINGS}
    )
    for name in CONCURRENCY_SETTINGS:
        assert name not in unset


def test_the_run_owner_is_the_build_and_never_inherited() -> None:
    """Which build this child belongs to, so its test fixtures carry the
    build's own name and a stop can find every process it started. Decided
    from the record like the memory name; one the launching process happens
    to hold never decides it."""
    parent = {**PARENT, GUARDKIT_RUN_OWNER_ENV: "somebody-elses-build"}

    handed = build_launch_env(parent=parent, run_owner="build-FEAT-A-1")
    none_given = build_launch_env(parent=parent)

    assert handed[GUARDKIT_RUN_OWNER_ENV] == "build-FEAT-A-1"
    assert GUARDKIT_RUN_OWNER_ENV not in none_given


# ---------------------------------------------------------------------------
# The model the plan's stamp check asks (5 October 2026)
# ---------------------------------------------------------------------------

#: The stamp check's own settings, as the build system reads them
#: (``guardkit/orchestrator/stamp_model_fallback.py``). Written out here
#: rather than imported from the build system, which this repository does not
#: depend on.
STAMP_SETTINGS = {
    "GUARDKIT_STAMP_MODEL": "flash-next-t06",
    "GUARDKIT_STAMP_MODEL_URL": "http://router:4000/v1",
    "GUARDKIT_STAMP_MODEL_TIMEOUT_S": "60",
    "GUARDKIT_STAMP_MODEL_MAX_TOKENS": "8192",
}

#: The parent above with none of the stamp check's settings in it.
PARENT_WITHOUT_STAMP = {k: v for k, v in PARENT.items() if k not in STAMP_SETTINGS}


def test_the_stamp_checks_model_settings_reach_the_check() -> None:
    """5 October 2026: the release set GUARDKIT_STAMP_MODEL in the sandbox's
    settings and the sandbox helper had it, but this list left it out, so the
    build system of that day asked its built-in default instead — a retired
    model whose load ran the GPU out of memory (a newer one makes no model
    call when the name is missing). Set, each one reaches the launch with the
    parent's own value; unset, it stays unset and the build system does what
    it does with no name."""
    env = build_launch_env(parent={**PARENT_WITHOUT_STAMP, **STAMP_SETTINGS})
    for name, value in STAMP_SETTINGS.items():
        assert env[name] == value, f"{name} was not handed to the launch"

    unset = build_launch_env(parent=PARENT_WITHOUT_STAMP)
    for name in STAMP_SETTINGS:
        assert name not in unset


def test_each_stamp_setting_travels_on_its_own() -> None:
    """Any one of them set alone is passed, so setting only the model name —
    which is what the release does — is enough."""
    for name, value in STAMP_SETTINGS.items():
        env = build_launch_env(parent={**PARENT_WITHOUT_STAMP, name: value})
        assert env[name] == value
        for other in STAMP_SETTINGS:
            if other != name:
                assert other not in env


# ---------------------------------------------------------------------------
# The model the whole-feature check calls (5 December 2026)
# ---------------------------------------------------------------------------


def test_the_feature_checks_model_name_reaches_the_build() -> None:
    """The build system hands the product's whole-feature check the group
    named in GUARDKIT_FEATURE_CHECK_MODEL (GuardKit's
    ``guardkit/orchestrator/feature_check.py``), a group with thinking off.
    Names left off this list have failed silently before. Set, it reaches the
    launch with the parent's own value; unset, it stays unset and the check
    gets the builder's own model, as before."""
    name = "GUARDKIT_FEATURE_CHECK_MODEL"
    without = {k: v for k, v in PARENT.items() if k != name}
    env = build_launch_env(parent={**without, name: "product-check"})
    assert env[name] == "product-check"

    unset = build_launch_env(parent=without)
    assert name not in unset


# ---------------------------------------------------------------------------
# The QA verifier's second opinion (5 October 2026)
# ---------------------------------------------------------------------------

#: The build system's own settings for it (``guardkit/qa/qav_shadow.py``),
#: written out here rather than imported.
QAV_SETTINGS = {
    "GUARDKIT_QAV_SHADOW": "1",
    "GUARDKIT_QAV_SHADOW_URL": "http://10.0.0.1:4000/v1",
    "GUARDKIT_QAV_PROBE_URL": "http://10.0.0.1:9000",
}


def test_the_qa_verifiers_settings_reach_the_build() -> None:
    """The sandbox's settings carried the two addresses, and this list left
    them out, so inside a sandbox every second opinion went to the project
    file's own "localhost" and was recorded absent. Set, each reaches the
    build with the parent's own value; unset, it stays unset, so the
    project's own settings file still decides whether it is on."""
    without = {k: v for k, v in PARENT.items() if k not in QAV_SETTINGS}
    env = build_launch_env(parent={**without, **QAV_SETTINGS})
    for name, value in QAV_SETTINGS.items():
        assert env[name] == value, f"{name} was not handed to the launch"

    unset = build_launch_env(parent=without)
    for name in QAV_SETTINGS:
        assert name not in unset


# ---------------------------------------------------------------------------
# The three the sandbox carried and this list dropped (1 November 2026)
# ---------------------------------------------------------------------------

#: Each is the build system's own setting, written out here rather than
#: imported from the build system, which this repository does not depend on:
#: the build reviewer's repair-turn switch, the extra host names the
#: local-models-only fence accepts, and the keep-debugging-output switch.
DROPPED_UNTIL_1_NOVEMBER = {
    "GUARDKIT_REVIEW_REPAIR_TURN": "0",
    "GUARDKIT_LOCAL_SEAT_HOSTS": "seat.internal,other-seat.internal",
    "GUARDKIT_AUTOBUILD_PRESERVE_DEBUG": "1",
}


def test_the_three_settings_the_sandbox_carried_reach_the_build() -> None:
    """Release 2026.10.29-2 set the repair turn off in every sandbox, and it
    never reached a build, so the repair turn stayed on. Set, each of the three
    reaches the build with the parent's own value; unset, each stays unset, so
    the build system's own default applies."""
    without = {k: v for k, v in PARENT.items() if k not in DROPPED_UNTIL_1_NOVEMBER}
    env = build_launch_env(parent={**without, **DROPPED_UNTIL_1_NOVEMBER})
    for name, value in DROPPED_UNTIL_1_NOVEMBER.items():
        assert env[name] == value, f"{name} was not handed to the launch"

    unset = build_launch_env(parent=without)
    for name in DROPPED_UNTIL_1_NOVEMBER:
        assert name not in unset


# ---------------------------------------------------------------------------
# Nothing the sandbox carries is dropped without a reason
# ---------------------------------------------------------------------------

_REPO = Path(__file__).resolve().parents[2]
_RUNNER_TEMPLATE = _REPO / "src" / "forge" / "cli" / "deploy_templates" / "sandbox-runner.sh"
_EXAMPLE_ENV_FILES = (
    _REPO / "deploy" / "estate" / ".env.example",
    _REPO / "deploy" / "compose" / ".env.example",
)


def _names_the_host_hands_the_sandbox(path: Path) -> list[str]:
    match = re.search(r"^SANDBOX_ENV_NAMES=(.*)$", path.read_text(), re.M)
    assert match, f"{path} has no SANDBOX_ENV_NAMES line"
    return match.group(1).split()


def _names_the_runner_hands_its_containers() -> list[str]:
    text = _RUNNER_TEMPLATE.read_text()
    match = re.search(r"^FACTORY_ENV_NAMES=\($(.*?)^\)$", text, re.M | re.S)
    assert match, "sandbox-runner.sh no longer declares FACTORY_ENV_NAMES"
    names = []
    for line in match.group(1).splitlines():
        line = line.split("#", 1)[0].strip()
        names.extend(line.split())
    return names


def test_every_build_system_setting_the_sandbox_carries_reaches_the_build() -> None:
    """The drift test. Four times a GUARDKIT_ setting was set on the machine,
    handed into the sandbox, and silently dropped before the build (the time
    limit, the stamp model, the QA verifier's addresses, and on 1 November 2026
    the repair turn with two others). A setting travels three hops: the host
    hands the sandbox the names in SANDBOX_ENV_NAMES (the example env files
    every install starts from), the sandbox's runner hands its containers the
    names in FACTORY_ENV_NAMES (sandbox-runner.sh), and Forge hands the build
    the names in LAUNCH_SETTINGS. Every GUARDKIT_ name on the first two lists
    must be on the next list along, or named, with its reason, in
    SETTINGS_DELIBERATELY_NOT_PASSED. Only GUARDKIT_ names are held to this:
    they are the build system's own settings, read by the build process."""
    left_out = {name for name, _ in SETTINGS_DELIBERATELY_NOT_PASSED}
    launched = set(launch_setting_names())
    runner = _names_the_runner_hands_its_containers()
    assert "GUARDKIT_HARNESS" in runner, "the runner's list was not read"

    # The checks below only look forwards, so a name missing from the first
    # list passes them and never arrives. The whole-feature check's model
    # group (5 December 2026) is held on all three lists here.
    check_model = "GUARDKIT_FEATURE_CHECK_MODEL"
    for path in _EXAMPLE_ENV_FILES:
        assert check_model in _names_the_host_hands_the_sandbox(path), (
            f"{path.relative_to(_REPO)} does not hand {check_model} to the sandbox"
        )
    assert check_model in runner, f"sandbox-runner.sh does not pass {check_model}"
    assert check_model in launched, f"LAUNCH_SETTINGS does not pass {check_model}"

    problems = []
    for path in _EXAMPLE_ENV_FILES:
        for name in _names_the_host_hands_the_sandbox(path):
            if name.startswith("GUARDKIT_") and name not in left_out:
                if name not in runner:
                    problems.append(
                        f"{name}: {path.relative_to(_REPO)} hands it into the "
                        "sandbox, but sandbox-runner.sh's FACTORY_ENV_NAMES "
                        "does not pass it to the runner"
                    )
    for name in runner:
        if name.startswith("GUARDKIT_") and name not in left_out | launched:
            problems.append(
                f"{name}: sandbox-runner.sh passes it to the runner, but "
                "LAUNCH_SETTINGS does not pass it to the build"
            )
    assert not problems, (
        "a build-system setting the sandbox carries is dropped before the "
        "build. Add it to the next list along, or to "
        "SETTINGS_DELIBERATELY_NOT_PASSED with the reason:\n  "
        + "\n  ".join(problems)
    )
