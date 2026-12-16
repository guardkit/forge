"""The short named list of settings a build is launched with.

Until now a build was launched with ``env=os.environ.copy()``: whatever the
runner's own process happened to be holding, in full. The design pass of
21 September 2026 (item 1, second revision, section D) says plainly why that has
to stop: *"Builds and checks are launched with a short list of named settings,
not a copy of everything. That is worth doing whatever else is decided, and the
list is the one the runner's settings file already names."*

THE LIST IS THE FACTORY'S OWN. Every name on it is something the factory
itself sets or reads (its own binary, its own settings file, its receipts
folder, its bus, its memory service, its model router, its switches) or the
shell's own. Corrected 22 September 2026 after the stage's independent review:
an earlier version said the list "is read from two places that already name
these settings and nothing else"; in truth about half the names come from
GuardKit's own code and appear in no unit or start script. The places that
DO name some of them, and were the starting point:

* the runner's unit and its drop-in on this machine — ``forge``'s
  ``ops/systemd/forge-langgraph-sidecar.service`` and
  ``…service.d/override.conf``, whose own comment says the block exists
  *because* "the runner spawns guardkit with ``env=os.environ.copy()``";
* the start script every repository's sandbox runs —
  ``forge``'s ``src/forge/cli/deploy_templates/sandbox-runner.sh``, shipped
  into each repository as ``deploy/sandbox-runner.sh``, whose own "SETTINGS"
  and "load-bearing settings" sections name the same ones again;
* the runner's other drop-ins on this machine, each of which is an operator
  switch somebody turned on by hand and whose own comment says the file is the
  whole switch. Those are on the list too — see "the switches the owner turned
  on" below, and the fault that put them there.

NOTHING ON THIS LIST BELONGS TO THE PROJECT'S OWN TOOLS (22 September 2026,
after the stage's independent review). An earlier version carried
``UV_CACHE_DIR``, one Python package manager's cache; a project built with
any other tool got nothing, and this is central code that applies to every
project whatever it is written in. What a project's own builds need beyond
this list (a package cache, a toolchain home) is the project's to declare, by
NAME only, in its own ``.guardkit/config.yaml``, read at the commit the work
starts from like its memory name.

THAT DECLARATION LANDED 22 September 2026, and it is the second half of this
module: a project writes

    launch:
      settings: [SOME_TOOL_CACHE, ANOTHER_HOME]

and those names are appended to the list below for its own builds, each value
taken from the launching process only if it has one. NAMES ONLY — a value
never comes out of a project's settings file. The names are checked for shape
and against what this factory keeps for itself
(:func:`declared_setting_refusal`), and a project that asks for a reserved or
credential-shaped name is refused in plain words at the door. Central code
here carries the names as text and knows nothing about what tool they belong
to, which is the whole point: a project built with any toolchain says what its
builds need, in its own file, in its own words.

STILL TO BE ENUMERATED, and named here rather than quietly assumed: the
installed runner carries a third drop-in, ``…service.d/litellm.conf``
(1 September 2026), whose only line is an ``EnvironmentFile=`` pointing at a
secrets file. The list above was built from the repository's own captured unit
and the sandbox start script, neither of which carries that line, so whatever
NAMES that file supplies to the runner have not been read off. Nobody here
opened it — it is a secrets file, and reading one to write a list is not a
trade worth making. Before this list is relied on in anger somebody with the
right to open it should enumerate its NAMES (never its values) and either add
them with their reasons or say here why they stop at the runner.

WHAT IS NOT ON THE LIST IS NOT PASSED. Not a credential the operator's shell
happens to be carrying, not an agent socket, not a cloud token, not the
coordinator's own ledger. That is the point: what a build can reach is now a
list somebody wrote down, rather than the accident of what the process that
launched it was holding.

NOTHING HERE NAMES A LANGUAGE, A TEST RUNNER, A PROTOCOL, A DATABASE OR A
PRODUCT. Every entry is either the shell's own (where to find programs, where
home is, where scratch files go), the factory's own (which build system, which
harness, which settings file, where receipts go, which bus), the model seat's,
or the memory's. A project says what it is made of in its own
``.guardkit/config.yaml``, and nothing in this file knows or cares.

WHERE THIS MODULE LIVES, and why it is not under ``subagents`` beside the
runner: two different things launch the build system — the long-running build
(``forge.subagents.autobuild_runner``) and the bounded legs
(``forge.adapters.guardkit.run``, the planning stages and the fix journey's two
stages) — and the adapter layer deliberately keeps no dependency on the subagent
layer. One list serves both, so it sits above both.

ADDING ONE. Add the name here with its one-line reason, and nowhere else. A
setting that is not worth a sentence is not worth handing to a build.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Mapping, Sequence

if TYPE_CHECKING:  # pragma: no cover - typing only
    from forge.deploy.review_preview import IssuedPreviewValues

logger = logging.getLogger(__name__)

__all__ = [
    "DECLARED_NAME_PATTERN",
    "GUARDKIT_FACTORY_LAUNCH_ENV",
    "GUARDKIT_MEMORY_PROJECT_ENV",
    "GUARDKIT_RUN_OWNER_ENV",
    "GUARDKIT_FEATURE_ROUTING_ID_ENV",
    "GUARDKIT_FEATURE_ROUTING_REQUIRED_ENV",
    "LAUNCH_SETTINGS",
    "MAX_DECLARED_SETTINGS",
    "MAX_DECLARED_NAME_LENGTH",
    "PROJECT_CHECKED_PROXY_NAMES",
    "PROJECT_HOME_DIRNAME",
    "PROJECT_PROXY_NAMES",
    "ProjectCommandEnvironmentError",
    "RESERVED_CREDENTIAL_WORDS",
    "RESERVED_NAMES",
    "RESERVED_PREFIXES",
    "SETTINGS_DELIBERATELY_NOT_PASSED",
    "build_launch_env",
    "build_project_command_env",
    "factory_python_folders",
    "declared_settings_not_set",
    "minimal_environment_note",
    "project_program_note",
    "withheld_settings",
    "declared_setting_refusal",
    "launch_setting_names",
]


#: The setting that hands a build its memory name on purpose. Forge reads the
#: project's own declaration at the recorded starting commit and sets this; the
#: build system uses the name it was handed (the project's own memory, item 2,
#: 2026-09-21).
GUARDKIT_MEMORY_PROJECT_ENV: str = "GUARDKIT_MEMORY_PROJECT"

#: The setting that says "a factory launched you", added 22 September 2026
#: after the stage's second independent review. It closes a hole the review
#: found: with a name recorded in the ledger but not handed to a particular
#: call, the build system fell back to the declaration in whatever folder it
#: was pointed at — so a changed working copy could choose the memory for a
#: call the factory made. With this set, the build system uses ONLY the name it
#: was handed, and runs with memory OFF when it was handed none. Every launch
#: built here sets it, because every launch built here is a factory launch.
GUARDKIT_FACTORY_LAUNCH_ENV: str = "GUARDKIT_FACTORY_LAUNCH"

#: The setting that says WHICH BUILD a launch belongs to, added 3 October 2026
#: for concurrent builds. With several builds in one sandbox, the build system
#: names each build's test containers after it (so two builds never delete each
#: other's database), copies it into the separate environment its start-up
#: probe runs in, and a stop finds every process the build left running by it.
#: Decided from the build's own record (its build ID), like the memory name,
#: and never inherited.
GUARDKIT_RUN_OWNER_ENV: str = "GUARDKIT_RUN_OWNER"
GUARDKIT_FEATURE_ROUTING_ID_ENV: str = "GUARDKIT_FEATURE_ROUTING_ID"
GUARDKIT_FEATURE_ROUTING_REQUIRED_ENV: str = "GUARDKIT_FEATURE_ROUTING_REQUIRED"

#: The three settings decided per launch rather than taken from the parent.
_DECIDED_PER_LAUNCH: frozenset[str] = frozenset(
    {
        GUARDKIT_MEMORY_PROJECT_ENV,
        GUARDKIT_FACTORY_LAUNCH_ENV,
        GUARDKIT_RUN_OWNER_ENV,
        GUARDKIT_FEATURE_ROUTING_ID_ENV,
        GUARDKIT_FEATURE_ROUTING_REQUIRED_ENV,
    }
)


#: Every setting a build is launched with, and why each one is there. The order
#: is the order a person would want to read them in, and it is the order they
#: are put into the launch environment, so two launches of the same build are
#: byte-identical.
LAUNCH_SETTINGS: tuple[tuple[str, str], ...] = (
    # --- the shell's own ---------------------------------------------------
    (
        "PATH",
        "where the build finds git, the build system itself and the programs "
        "its project declares; the runner's unit pins an enriched one because "
        "the minimal one has almost nothing on it",
    ),
    (
        "HOME",
        "the build system, uv and git all keep their per-user state under it, "
        "and the sandbox's own start script builds every path it uses from it",
    ),
    (
        "TMPDIR",
        "where a build's scratch files go; left off, a build writes into the "
        "machine's shared temporary folder, which a reboot empties underneath "
        "anything still running",
    ),
    # --- the factory's own -------------------------------------------------
    (
        "FORGE_GUARDKIT_PATH",
        "WHICH build system binary is run — the one in the factory's own venv, "
        "never one that happens to be on somebody's disk",
    ),
    (
        "GUARDKIT_HARNESS",
        "which harness the build system runs its agents under; the unit pins "
        "it so a build never falls through to a different one by accident",
    ),
    (
        "FORGE_CONFIG_PATH",
        "the factory's settings file, which the build system's own legs read "
        "back for the project's registration",
    ),
    (
        "FORGE_RECEIPTS_DIR",
        "where a build's receipts are written, so its evidence lands where the "
        "factory looks for it rather than beside the code",
    ),
    (
        "FORGE_NATS_URL",
        "the bus a build publishes its progress on; without it the build runs "
        "blind and nothing can be shown while it works",
    ),
    (
        "FORGE_IMAGE_IDENTITY",
        "WHICH release image the build ran in (13 October 2026): the identity "
        "the sandbox's start script checked the running image against, which "
        "the build system records beside each build; unset, it records 'not "
        "set', as on the host. A hash, not a secret, and never printed here",
    ),
    # --- the model seat ----------------------------------------------------
    (
        "OPENAI_BASE_URL",
        "the local model seat the build's agents talk to; this is what keeps a "
        "build on this estate's own hardware",
    ),
    (
        "OPENAI_API_KEY",
        "satisfies that client's key check. In the sandbox it is a fixed "
        "placeholder, not a secret: the model door on the gateway adds the "
        "real key outside the sandbox (14 October 2026). It is never read or "
        "logged here",
    ),
    (
        "ANTHROPIC_BASE_URL",
        "the same seat for the build system's other client; it is also what "
        "the build system's own timeout arithmetic reads to decide it is "
        "talking to a local seat, so dropping it would change how long a "
        "build is given",
    ),
    (
        "FACTORY_WEB_DOOR_URL",
        "the web door's address (12 December 2026): web search and public "
        "pages for the builder and the end review, through a door at the "
        "gateway that holds the search key, so no key is handed in. Unset, "
        "the agents have no web tools",
    ),
    (
        "GUARDKIT_LOCAL_SEAT_HOSTS",
        "the extra host names the build system's local-models-only fence "
        "accepts as a local seat (1 November 2026); the sandbox's settings "
        "carried it but this list left it out, so a seat on a dotted internal "
        "name would have been refused as not local",
    ),
    (
        "GUARDKIT_TIMEOUT_MULTIPLIER",
        "the build system's own timeout multiplier; the runner's supervision "
        "mirrors this exact number, so the two must see the same value or the "
        "supervisor pre-empts the build system's own timeout",
    ),
    (
        "GUARDKIT_AUTOBUILD_TASK_TIMEOUT_FLOOR",
        "the build system's per-task timeout floor, mirrored by the same "
        "supervision for the same reason",
    ),
    (
        "GUARDKIT_SDK_TIMEOUT",
        "the base of the time one attempt at a task is given; the machine's "
        "settings have set it since 18 September 2026, and leaving it off "
        "this list quietly put every build back on the shorter default",
    ),
    # --- the model the plan's stamp check asks (5 October 2026) ------------
    # At the end of planning the build system's stamp check may ask a model
    # to stamp the scenarios its rules could not. It reads these four names
    # (GuardKit's ``guardkit/orchestrator/stamp_model_fallback.py``). The
    # release set the first one in the sandbox's settings, but this list left
    # it out. The build system of that day then fell back to its built-in
    # model name: a retired model whose load ran the machine's GPU out of
    # memory on 5 October. (A newer build system makes no model call at all
    # when the name is missing.) The endpoint falls back to OPENAI_BASE_URL and
    # the key is OPENAI_API_KEY, both above, so no new secret travels here.
    (
        "GUARDKIT_STAMP_MODEL",
        "WHICH model the plan's stamp check asks; left off, an older build "
        "system falls back to a built-in default model, and a current one "
        "makes no model call",
    ),
    (
        "GUARDKIT_STAMP_MODEL_URL",
        "where the stamp check asks, when it should not be the model seat "
        "above; unset, the build system uses OPENAI_BASE_URL",
    ),
    (
        "GUARDKIT_STAMP_MODEL_TIMEOUT_S",
        "how long the stamp check waits for that model's answer",
    ),
    (
        "GUARDKIT_STAMP_MODEL_MAX_TOKENS",
        "how long that model's answer, thinking included, may be; a number, "
        "not a credential",
    ),
    # --- the model the whole-feature check's calls use (5 December 2026) ---
    # The build system hands the product's whole-feature check a model name
    # and the model door's address (GuardKit's
    # ``guardkit/orchestrator/feature_check.py``). Unset, the name is the
    # builder's own model group, which thinks at length; set, it names a group
    # with thinking off. A name, not a credential; the address and key are the
    # ones above.
    (
        "GUARDKIT_FEATURE_CHECK_MODEL",
        "WHICH model group the product's whole-feature check calls; unset, "
        "the build system hands the check the builder's own model, as before",
    ),
    # --- the QA verifier's second opinion (5 October 2026) ----------------
    # Beside every Coach verdict the build system can ask a small QA model for
    # a second opinion. It only writes that opinion down: it never changes,
    # delays or fails a build, and a call that fails or times out is recorded
    # as "absent" (GuardKit's ``guardkit/qa/qav_shadow.py``). A project
    # switches it on in its own settings file; the sandbox's settings carry
    # the two addresses below, but this list left them out, so inside a
    # sandbox every call went to the project file's own "localhost" and was
    # recorded absent. The owner asked for it to work (5 October 2026). The
    # key is OPENAI_API_KEY, above, so no new secret travels here.
    (
        "GUARDKIT_QAV_SHADOW",
        "the machine's own on/off switch for that second opinion, over the "
        "project's; unset, the project's settings file decides",
    ),
    (
        "GUARDKIT_QAV_SHADOW_URL",
        "where the second opinion is asked, from inside the sandbox; it wins "
        "over the address in the project's settings file",
    ),
    (
        "GUARDKIT_QAV_PROBE_URL",
        "where the build system checks the QA model is loaded before asking; "
        "an unreachable check never stops the asking",
    ),
    # --- how much of one build runs at once (3 October 2026) ---------------
    # Concurrent builds. Each is the build system's own setting, unset on this
    # estate today, and unset keeps the build system's own default exactly. They
    # are named here so that setting one on the machine reaches a build, rather
    # than being quietly dropped by this list the way the time limits were.
    (
        "GUARDKIT_MAX_PARALLEL_TASKS",
        "how many of one build's tasks run at once; with several builds "
        "running, the owner may want each to take fewer, and a comparison of "
        "build concurrency sets it to one so it measures builds, not tasks",
    ),
    (
        "GUARDKIT_WAVE_SAME_AREA",
        "whether two tasks of one build that touch the same part of the code "
        "wait for each other; the build system's own choice when unset",
    ),
    (
        "GUARDKIT_PLAYER_MODEL_LIMITS",
        "the builder's model window and reply limit, as guardkitfactory's JSON read "
        "for the builder only; empty is not unset: it gives 131,072 and 8,192 tokens",
    ),
    # --- the switches the owner turned on ----------------------------------
    # These four are a class of their own, and the reason they are named here
    # is a fault this list caused on the day it was written. Each one is a
    # check the build system ships with turned OFF; an operator turns it on by
    # dropping a file beside the runner's unit that sets it, and that file is
    # the WHOLE switch. Before this list existed they reached a build because
    # the launch was a copy of everything — which is exactly what the drop-in's
    # own comment says its ``Environment=`` lines are for. A named list that
    # leaves them out turns them off again silently: no error, no log line, the
    # drop-in still sitting there looking switched on. So a switch an owner
    # turned on travels, and if one is ever to stop travelling it moves to the
    # list below with the sentence that says why.
    (
        "GUARDKIT_ARCH_CONFORMANCE_BLOCKING",
        "The owner turned this on, 31 August 2026: a rule the project itself "
        "declares, broken by freshly written code, is sent back to whatever "
        "wrote it as a fix-this on its next turn instead of being filed as a "
        "note. Unset, the build system adds no such rule at all",
    ),
    (
        "GUARDKIT_SECURITY_CHECK_BLOCKING",
        "the security check on each change (17 October 2026), the same shape "
        "of switch: on, a secret or a newly vulnerable, malicious or brand-new "
        "dependency in a task's own changes is sent back to the coder to fix. "
        "OFF today by the owner's decision (Rich, 17 October 2026: not until "
        "the problems already in the projects are fixed), and named here so "
        "that turning it on is one setting and not a hunt through this list",
    ),
    (
        "GUARDKIT_ZERO_TEST_BLOCKING",
        "the same shape of switch for work that arrives with no check of its "
        "own: on, that stops the work; off, it is recorded. Not set on this "
        "machine today, and it travels for the same reason the one above does",
    ),
    (
        "GUARDKIT_BOOT_SMOKE_BLOCKING",
        "the same shape of switch for the project's own does-it-start check. "
        "Also unset today, and named here so turning it on is one file and "
        "not a hunt through this list",
    ),
    (
        "GUARDKIT_REVIEW_REPAIR_TURN",
        "whether the build reviewer's located findings get the builder one "
        "repair turn (0 turns it off; unset, it is on). Release 2026.10.29-2 "
        "set it to 0 in every sandbox, but this list left it out, so every "
        "build ran with the repair turn on until 1 November 2026",
    ),
    (
        "GUARDKIT_AUTOBUILD_PRESERVE_DEBUG",
        "whether the build system keeps its rendered prompts and full model "
        "message streams for debugging; the sandbox's settings carried it, "
        "but this list left it out, so turning it on did nothing",
    ),
    # --- the memory --------------------------------------------------------
    (
        GUARDKIT_MEMORY_PROJECT_ENV,
        "WHICH MEMORY this build reads and writes — the name the project "
        "declares, read at the commit the work started from and handed over "
        "on purpose, so a stale checkout cannot supply it",
    ),
    (
        GUARDKIT_FACTORY_LAUNCH_ENV,
        "says a FACTORY launched this, so the build system uses only the name "
        "handed over above and never the declaration in the folder it happens "
        "to be pointed at; handed no name, it runs with memory off",
    ),
    (
        GUARDKIT_RUN_OWNER_ENV,
        "WHICH BUILD this is, from the build's own record: the build system "
        "names its test containers after it so two builds never share or "
        "remove each other's, and a stop finds this build's processes by it",
    ),
    (
        "FLEET_MEMORY_ENABLED",
        "whether this build uses memory at all",
    ),
    (
        "FLEET_MEMORY_MCP_URL",
        "the memory door: the memory service at the gateway address, which "
        "needs no key. In the sandbox, where no database address or bus "
        "password is handed in (14 October 2026), the build system reads and "
        "writes memory through it",
    ),
    (
        "FLEET_MEMORY_PG_DSN",
        "where the memory store is, for a build that reads it directly. It is "
        "not handed into the sandbox, where reads go through the memory door "
        "above instead",
    ),
    (
        "FLEET_MEMORY_EMBED_URL",
        "where memory's embedder is, so a read is embedded the same way the "
        "corpus was",
    ),
    (
        "FLEET_MEMORY_EMBED_MODEL",
        "which embedding model, for the same reason: a different one silently "
        "mis-matches against the stored corpus",
    ),
    (
        "FLEET_MEMORY_EMBED_DIMS",
        "and its width, for the same reason",
    ),
    (
        "FLEET_MEMORY_NATS_URL",
        "where a build's memory writes are published, outside the sandbox; in "
        "the sandbox they go through the memory door instead",
    ),
    (
        "GUARDKIT_NATS_PASSWORD",
        "what lets those writes be published at all; it moves opaquely and is "
        "never read or printed here, and it is not handed into the sandbox",
    ),
)


#: Named on purpose so nobody has to wonder whether they were forgotten. Each
#: one WAS in the runner's whole environment and is deliberately not handed to a
#: build.
SETTINGS_DELIBERATELY_NOT_PASSED: tuple[tuple[str, str], ...] = (
    (
        "FORGE_DB_PATH",
        "the coordinator's ledger. A build has no business opening it, and the "
        "design pass (item 1, second revision, section D) turns on the ledger "
        "being something a build cannot write. The sandbox's own start script "
        "already unsets it before it starts anything; this does the same for a "
        "build launched on this side",
    ),
    (
        "FORGE_SIDECAR_IN_SANDBOX",
        "tells the sandbox's helper service which deploy script it may run. It "
        "is the service's setting, not a build's",
    ),
    (
        "FORGE_BUILD_MONITOR",
        "switches the runner's own supervision on and off. It belongs to the "
        "thing doing the supervising, not to the thing being supervised",
    ),
    (
        "FORGE_DEFAULT_REPO",
        "the runner's own fallback for a launch that names no repository. The "
        "runner has already resolved the repository by the time it launches "
        "anything, so a build has no use for it",
    ),
    (
        "everything else",
        "whatever else the process that launched the build happened to be "
        "holding — an operator's shell, an agent socket, a cloud token, a "
        "forwarded credential. None of it is named above, so none of it is "
        "passed",
    ),
)


#: The shape of a setting name a project may declare: letters, digits and
#: underscores, never starting with a digit. That is the shape almost every
#: shell will actually pass on, and it is checked rather than corrected — a
#: rewritten name is a second place a value can hide.
DECLARED_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: A declared name longer than this is refused: an accidental paste is not a
#: setting name.
MAX_DECLARED_NAME_LENGTH: int = 128

#: How many names a project may declare. A list, not a copy of everything —
#: the whole point of the named list is that somebody wrote each entry down.
MAX_DECLARED_SETTINGS: int = 32

#: Name prefixes the factory keeps for itself. A project may not declare one of
#: these, because a project that could would be choosing what the factory hands
#: its own build system — which memory to write, which model seat to talk to,
#: which ledger to open — from a file inside the project.
RESERVED_PREFIXES: tuple[tuple[str, str], ...] = (
    ("FORGE_", "the factory's own settings: its binary, its settings file, its receipts folder, its bus, its ledger"),
    ("GUARDKIT_", "the build system's own settings, including the memory name this factory hands over and the switches an owner turned on"),
    ("FLEET_MEMORY_", "where the memory store is and how a read is embedded; a project choosing these would choose what its own outcomes are checked against"),
    ("OPENAI_", "the model seat's address and key; a project must not be able to point its build at another seat"),
    ("ANTHROPIC_", "the same seat for the build system's other client, and the number its timeout arithmetic reads"),
)

#: Exact names the factory keeps for itself, beyond the prefixes: the shell's
#: own three, which the list already sets, and the agent socket, which is a
#: credential by another name.
RESERVED_NAMES: tuple[tuple[str, str], ...] = (
    ("PATH", "where the launch finds programs; the list sets it and a project redeclaring it would be choosing which binaries run"),
    ("HOME", "where per-user state lives; the list sets it"),
    ("TMPDIR", "where scratch files go; the list sets it"),
    ("SSH_AUTH_SOCK", "an agent socket is a live credential, not a setting"),
)

#: Words that make a name credential-shaped. This is a rule rather than a list
#: because the factory cannot enumerate every credential a launching process
#: might be holding, and a project asking for one by name is asking for the
#: wrong thing whatever it is called. A project that genuinely needs a secret
#: gets it the way secrets already move here, not from the parent's settings.
RESERVED_CREDENTIAL_WORDS: tuple[str, ...] = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "APIKEY",
    "CREDENTIAL",
    "PRIVATE_KEY",
)


def declared_setting_refusal(name: object) -> str | None:
    """``None`` when a project may declare this name, or the sentence why not.

    The same answer wherever it is asked: at the door, where a run is refused
    in plain words before anything is cut, and again at the launch, where a
    name that somehow got past the door is dropped rather than passed.

    Nothing here knows what tool a name belongs to. It is text, checked for
    shape and against the names the factory reserves for itself.
    """
    if not isinstance(name, str):
        return (
            f"a declared setting name must be text (this one reads as "
            f"{type(name).__name__})"
        )
    candidate = name.strip()
    if not candidate:
        return "a declared setting name is empty"
    if len(candidate) > MAX_DECLARED_NAME_LENGTH:
        return (
            f"the declared setting name is longer than "
            f"{MAX_DECLARED_NAME_LENGTH} characters"
        )
    if not DECLARED_NAME_PATTERN.fullmatch(candidate):
        return (
            f"{candidate!r} is not the shape of a setting name: letters, "
            f"digits and underscores, never starting with a digit"
        )
    upper = candidate.upper()
    for prefix, why in RESERVED_PREFIXES:
        if upper.startswith(prefix):
            return (
                f"{candidate!r} starts with {prefix}, which this factory keeps "
                f"for itself — {why}"
            )
    for reserved, why in RESERVED_NAMES:
        if upper == reserved:
            return (
                f"{candidate!r} is one of the settings this factory sets "
                f"itself — {why}"
            )
    for word in RESERVED_CREDENTIAL_WORDS:
        if word in upper:
            return (
                f"{candidate!r} is credential-shaped (it contains {word!r}), "
                f"and a build is never handed a credential out of the settings "
                f"the launching process happens to be holding"
            )
    return None


def launch_setting_names() -> tuple[str, ...]:
    """Just the names, in the order they are set."""
    return tuple(name for name, _ in LAUNCH_SETTINGS)


def build_launch_env(
    *,
    parent: Mapping[str, str] | None = None,
    memory_project: str | None = None,
    declared: Sequence[str] | Iterable[str] | None = None,
    run_owner: str | None = None,
    feature_routing_id: str | None = None,
    feature_routing_required: bool = False,
) -> dict[str, str]:
    """The environment a build is launched with: the named list and nothing else.

    Args:
        parent: The settings to take the named ones from. Defaults to this
            process's own.
        memory_project: The memory name recorded for this build, handed over on
            purpose. ``None`` means nothing was recorded — a build queued by
            hand, or one from before the memory rule — and then the name is NOT
            set at all. The build system then runs with memory OFF, because
            this launch also says a factory made it
            (:data:`GUARDKIT_FACTORY_LAUNCH_ENV`) and a factory-launched build
            never takes the name from the folder it is pointed at. It is never
            filled in with a guess.
        declared: The NAMES the project itself declared it needs, read at the
            recorded starting commit from its own settings file (22 September
            2026). Each is appended to the list above and its value taken from
            ``parent`` — only if ``parent`` has one. Names only: a value never
            comes out of the project. A name the factory reserves for itself,
            or one that is not the shape of a setting name, is DROPPED here
            with a warning; the door refuses such a name in plain words long
            before a launch, and this is the second fence rather than the
            first.
        run_owner: The build this launch belongs to — its build ID, from the
            build's own record (3 October 2026, concurrent builds). Set as
            :data:`GUARDKIT_RUN_OWNER_ENV` when given; ``None`` leaves it
            unset, and a value the parent happens to hold is never used.

    Returns:
        A new dictionary. A name the parent does not have is simply absent: an
        unset setting stays unset rather than becoming an empty string, because
        the two mean different things to almost everything that reads them.
    """
    source: Mapping[str, str] = os.environ if parent is None else parent
    env: dict[str, str] = {}
    for name, _reason in LAUNCH_SETTINGS:
        if name in _DECIDED_PER_LAUNCH:
            continue  # decided below, never inherited
        value = source.get(name)
        if value is not None:
            env[name] = str(value)
    # THE PROJECT'S OWN NAMES, after the factory's and never over them: a
    # project declares what its builds need beyond this list, and central code
    # carries those names as text without knowing what tool they belong to.
    for raw in declared or ():
        refusal = declared_setting_refusal(raw)
        if refusal is not None:
            logger.warning(
                "launch: a declared setting name is not passed — %s", refusal
            )
            continue
        name = str(raw).strip()
        value = source.get(name)
        if value is not None:
            env[name] = str(value)
    # A factory made this launch, always: these two are decided from the
    # record, never inherited from whatever the launching process holds.
    env[GUARDKIT_FACTORY_LAUNCH_ENV] = "1"
    if memory_project and str(memory_project).strip():
        env[GUARDKIT_MEMORY_PROJECT_ENV] = str(memory_project).strip()
    if run_owner and str(run_owner).strip():
        env[GUARDKIT_RUN_OWNER_ENV] = str(run_owner).strip()
    if feature_routing_id is not None:
        from forge.lifecycle.feature_routing import validate_feature_routing_id

        env[GUARDKIT_FEATURE_ROUTING_ID_ENV] = validate_feature_routing_id(
            feature_routing_id
        )
    if feature_routing_required:
        if feature_routing_id is None:
            raise ValueError(
                "required feature routing launch has no admitted routing identity"
            )
        env[GUARDKIT_FEATURE_ROUTING_REQUIRED_ENV] = "1"
    return env


# ===========================================================================
# A PROJECT'S OWN PROGRAMS: built from nothing (13 October 2026)
# ===========================================================================
#
# The list above is the factory's own, and it is right for the build system,
# which needs the model seat, the bus and the memory. It is WRONG for a
# project's own program — its declared test, its live-gate driver, its deploy
# script and checks — because that program is code a local model wrote, and a
# library that reads ``OPENAI_API_KEY`` by default would spend the factory's
# key with it. So a project's program gets an environment built from an empty
# dictionary, in the same five steps GuardKit's
# ``guardkit/orchestrator/project_command_env.py`` uses (design "Project
# commands run without the factory's credentials", 13 October 2026). Forge
# does not import GuardKit as a library, so the rule is mirrored here, as the
# name rules above already are, and a mirror test pins the passed names.

#: Proxy settings copied into the base when set: GuardKit's ``PROXY_NAMES``.
PROJECT_PROXY_NAMES: tuple[str, ...] = tuple(
    name
    for base in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY")
    for name in (base, base.lower())
)

#: Proxy settings, in any case, checked for a user name or password on the
#: composed environment: GuardKit's ``_CHECKED_PROXY_NAMES``.
PROJECT_CHECKED_PROXY_NAMES: frozenset[str] = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY"}
)

#: The folder, inside the repository's own git directory, that holds a
#: project program's private ``HOME``. Outside the project's files, and
#: outside every candidate tree (those are copies with no git directory), so
#: nothing a program writes there is ever committed or deployed.
PROJECT_HOME_DIRNAME: str = "forge-project-home"

#: Where a project program's short private ``TMPDIR`` lives (1 November
#: 2026). Fixed and short on purpose: a tool that opens a Unix socket there,
#: such as ``dotnet test``'s named pipe, needs the whole socket path within
#: 103 bytes, and a 32-character name under ``<git directory>/
#: forge-project-home/TMPDIR`` is too long once a repository lives deep.
#: GuardKit does the same with ``/tmp/gk-<8 hex>``.
SHORT_TMP_ROOT: str = "/tmp"


def short_tmpdir_path(git_directory: Path | str) -> Path:
    """``/tmp/fg-<first 8 hex of the git directory's SHA-256>``: one per
    repository, as the folder under its git directory was, and the same on
    every call."""
    import hashlib

    digest = hashlib.sha256(
        str(Path(git_directory)).encode("utf-8", "surrogateescape")
    ).hexdigest()
    return Path(SHORT_TMP_ROOT) / f"fg-{digest[:8]}"


def _short_private_tmpdir(directory: Path) -> Path:
    """Make ``directory`` (owner-only) or reuse it, only when it is a real
    folder this user owns; then make it owner-only. It sits in a folder every
    user can write to, so a name someone else made first, or a link, is
    refused and never followed."""
    import stat

    try:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise ProjectCommandEnvironmentError(
                f"the private temporary folder {directory} is not a folder this "
                f"user owns, so the project program was not run"
            )
        if stat.S_IMODE(info.st_mode) != 0o700:
            directory.chmod(0o700)
    except ProjectCommandEnvironmentError:
        raise
    except OSError as exc:
        raise ProjectCommandEnvironmentError(
            f"the private temporary folder {directory} could not be made "
            f"({exc.strerror or exc}), so the project program was not run"
        ) from exc
    return directory


class ProjectCommandEnvironmentError(OSError):
    """A project program's environment could not be built, so it was not run.

    An ``OSError``, so every caller that already treats "the command could
    not start" as the command's failure treats this the same way, with this
    plain sentence. No sentence here ever quotes a setting's value.
    """


def _a_real_git_directory(folder: Path) -> Path | None:
    """``folder`` resolved, when it is a real git directory; else ``None``.

    A real one has a ``HEAD`` file and either its own ``objects`` folder or a
    ``commondir`` file naming the shared one (a linked worktree's). A folder
    that merely happens to be called ``.git`` — empty, or made by somebody
    else — is not one. With a ``commondir``, the shared directory it names is
    returned, and it must be a real one too.
    """
    try:
        folder = folder.resolve()
    except OSError:
        return None
    if not folder.is_dir() or not (folder / "HEAD").is_file():
        return None
    common = folder / "commondir"
    if common.is_file():
        try:
            named = common.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not named:
            return None
        shared = Path(named)
        shared = (shared if shared.is_absolute() else folder / shared).resolve()
        if shared == folder or not (shared / "HEAD").is_file() or not (shared / "objects").is_dir():
            return None
        return shared
    return folder if (folder / "objects").is_dir() else None


def _git_directory_from_marker(marker: Path) -> Path | None:
    """The shared git directory a checkout's ``.git`` entry names, or ``None``.

    A folder must be the checkout's own git directory: real, and not itself
    pointing elsewhere with a ``commondir``. A file (a linked worktree's) must
    say ``gitdir: <path>`` with a path that is not empty, and that path must
    be one of a real git directory's own worktree folders
    (``<git directory>/worktrees/<name>``) whose ``gitdir`` file points back
    at this very ``.git`` file — so a checkout cannot borrow an unrelated
    repository's git directory. A link is never followed.
    """
    if marker.is_symlink():
        return None
    if marker.is_dir():
        if (marker / "commondir").exists():
            return None
        return _a_real_git_directory(marker)
    if not marker.is_file():
        return None
    try:
        line = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    named = line[len("gitdir:"):].strip()
    if not named:
        return None
    own = Path(named)
    if not own.is_absolute():
        own = marker.parent / own
    try:
        own = own.resolve()
    except OSError:
        return None
    shared = _a_real_git_directory(own)
    if shared is None or shared == own or own.parent != shared / "worktrees":
        return None
    try:
        back = Path((own / "gitdir").read_text(encoding="utf-8").strip())
        if not back.is_absolute():
            back = own / back
        if back.resolve() != marker.resolve():
            return None
    except OSError:
        return None
    return shared


def _git_directory_of(
    work_folder: Path, repository: Path | None = None
) -> Path | None:
    """The real git directory a project program's private home goes in.

    With ``repository`` — the checkout the caller knows the program belongs
    to — only that checkout's own ``.git`` is used, and ``work_folder`` must
    be inside it; nothing above it is ever looked at. Without one, the walk
    up from ``work_folder`` stops at the FIRST ``.git`` it meets: a real one
    is used, and anything else (an empty folder called ``.git``, a ``gitdir:``
    with no path, a link) is ``None``, never a reason to keep climbing.

    The answer is never ``work_folder`` itself nor a folder above it, so the
    private home can never land among the project's own files. Read, never
    run: no program is started to find it.
    """
    try:
        here = work_folder.resolve()
    except OSError:
        return None
    if repository is not None:
        try:
            root = Path(repository).resolve()
        except OSError:
            return None
        if here != root and root not in here.parents:
            return None
        markers = [root / ".git"]
    else:
        markers = []
        for folder in (here, *here.parents):
            marker = folder / ".git"
            if marker.is_symlink() or marker.exists():
                markers = [marker]
                break
    for marker in markers:
        found = _git_directory_from_marker(marker)
        if found is None or found == here or found in here.parents:
            return None
        return found
    return None


def _private_folder(path: Path) -> Path:
    """Make ``path`` (owner-only) or refuse; never follow a link."""
    if path.is_symlink():
        raise ProjectCommandEnvironmentError(
            f"the private folder {path} is a link, so a project program was "
            f"not given it and was not run"
        )
    try:
        # Never ``parents=True``: the git directory must already be there, and
        # a folder that is not is never made on a guess.
        path.mkdir(mode=0o700, exist_ok=True)
        path.chmod(0o700)
    except OSError as exc:
        raise ProjectCommandEnvironmentError(
            f"the private folder {path} could not be made ({exc.strerror or exc}), "
            f"so the project program was not run"
        ) from exc
    if not path.is_dir():
        raise ProjectCommandEnvironmentError(
            f"the private folder {path} is not a folder, so the project program "
            f"was not run"
        )
    return path


def _addition_refusal(name: object) -> str | None:
    """Why a value the factory sets may not be passed, or ``None``.

    The same rule a project's own declared names meet
    (:func:`declared_setting_refusal`): never one of the factory's own names
    or prefixes, never credential-shaped, and never the run-owner marker.
    """
    if not isinstance(name, str) or not DECLARED_NAME_PATTERN.fullmatch(name):
        return f"{name!r} is not the shape of a setting name"
    upper = name.upper()
    if upper == GUARDKIT_RUN_OWNER_ENV:
        return f"{name!r} comes only from the build's own record (run_owner)"
    return declared_setting_refusal(name)


#: Settings the factory keeps for itself whose values are fixed public
#: markers, never a secret or an address (20 October 2026, Codex review of the
#: factory-launch flag). Their NAMES stay reserved; only their values are left
#: out of the value comparison below, because "1" is a value a project's own
#: addition can legitimately have (a release version, for one).
PUBLIC_MARKER_SETTINGS: frozenset[str] = frozenset(
    {
        # Set to 1 for every GuardKit the factory starts, and in every
        # factory container's environment.
        GUARDKIT_FACTORY_LAUNCH_ENV,
        # Set to 1 by the sandbox start-up script for its deploy helper.
        "FORGE_SIDECAR_IN_SANDBOX",
    }
)

_DIGITS_ONLY = re.compile(r"[0-9]+")


def _value_can_carry_a_secret(name: str, value: str) -> bool:
    """Whether a reserved setting's value is worth guarding by value.

    Not a public marker's, and not a plain number under a name that is not
    credential-shaped (a timeout, a count, a port, an on-switch): a number of
    that kind is neither an address nor a key, and a project's own value can
    equal it by chance. A credential-shaped name's value is always guarded.
    """
    if name.upper() in PUBLIC_MARKER_SETTINGS:
        return False
    if _DIGITS_ONLY.fullmatch(value) and not any(
        word in name.upper() for word in RESERVED_CREDENTIAL_WORDS
    ):
        return False
    return True


def _carries_a_factory_value(
    values: Mapping[str, str], source: Mapping[str, str]
) -> str | None:
    """The sentence when one of ``values`` equals the value of a setting the
    factory keeps for itself in ``source``; never shows the value.

    A value the factory sets for a command under an ordinary name (say
    ``DATABASE_URL``) could otherwise carry the memory store's address or the
    bus's out of the factory's own settings, past every check on names. Only
    values that could be such a thing are compared
    (:func:`_value_can_carry_a_secret`).
    """
    reserved = {
        str(value): name
        for name, value in source.items()
        if str(value)
        and declared_setting_refusal(name) is not None
        and _value_can_carry_a_secret(name, str(value))
    }
    for name, value in values.items():
        held = reserved.get(str(value))
        if held is not None:
            return (
                f"the value given for {name!r} is the value of {held!r}, a "
                f"setting the factory keeps for itself"
            )
    return None


def factory_python_folders() -> tuple[str, ...]:
    """The folders on PATH that hold the factory's OWN Python and its packages.

    That is the bin folder of the virtual environment this process runs from
    (``/opt/venv/bin`` in the image), and nothing when it runs from no virtual
    environment. A project's own commands do not get it (31 October 2026,
    Rich: "Hidden Python defaults: I don't want any more hidden surprises"):
    with it first on PATH, a project that never declared Python still ran the
    factory's ``python``, ``pip`` and ``pytest``, and a verdict could depend
    on what the factory happened to have installed.
    """
    if sys.prefix == sys.base_prefix:
        return ()
    return (os.path.realpath(os.path.join(sys.prefix, "bin")),)


def _without_factory_python(path: str) -> str:
    """``path`` with the factory's own Python folders taken out, order kept."""
    dropped = set(factory_python_folders())
    if not dropped:
        return path
    kept = [
        entry
        for entry in path.split(os.pathsep)
        if not entry or os.path.realpath(entry) not in dropped
    ]
    return os.pathsep.join(kept)


def build_project_command_env(
    work_folder: Path | str,
    *,
    declared: Sequence[str] | Iterable[str] | None = (),
    additions: Mapping[str, str] | None = None,
    issued: "IssuedPreviewValues | None" = None,
    overlay: Mapping[str, str] | None = None,
    run_owner: str | None = None,
    parent: Mapping[str, str] | None = None,
    repository: Path | str | None = None,
    keep_factory_python: bool = False,
) -> dict[str, str]:
    """The whole environment for one of a project's own programs.

    ``repository`` is the checkout the caller knows the program belongs to;
    when given, the private home goes in that checkout's own git directory
    and ``work_folder`` must be inside it. Without it, the first ``.git``
    above ``work_folder`` is used, and only if it is a real git directory.

    Built from an empty dictionary, in this order, each step working on the
    one before:

    1. **The base:** ``PATH`` from ``parent``, without the factory's own
       Python folders (:func:`factory_python_folders`) unless the caller
       passes ``keep_factory_python=True`` and says why at the call site;
       ``TMPDIR`` set to the short private folder
       ``/tmp/fg-<8 hex>`` (:func:`short_tmpdir_path`); ``HOME`` set to
       a private folder under ``<git directory>/forge-project-home``; ``LANG``,
       ``LC_ALL`` and ``LC_*`` when set; the eight proxy names when set; and
       the names the project ``declared`` (``launch.settings``), when set and
       when the project may declare them.
    2. **Additions:** values the factory itself sets for this one command
       (``ENV_FILE``, the identity and artifact the step must deploy). A
       credential-shaped name, or the run-owner marker, is a programming error
       and raises ``ValueError``.
    3. **Issued values:** the review preview's values, made for this one
       preview (:class:`forge.deploy.review_preview.IssuedPreviewValues`, and
       nothing else). Their names and the link token's shape are checked, and
       the token may equal no value in ``parent``, the additions or the
       overlay.
    4. **Overlay:** the profile-allowed values a request carries. A name a
       project could not declare, a name an addition set, or a preview name
       sent this way is refused.
    5. **The proxy check, on everything composed so far**, then **the
       run-owner marker, last**: set from ``run_owner`` (the build on the
       coordinator's record) when given, and absent otherwise — never taken
       from ``parent`` or the overlay.

    Raises
    ------
    ProjectCommandEnvironmentError
        No private folder can be made (``work_folder`` is in no git
        checkout), an overlay or issued value is refused, or a proxy setting
        carries a user name or password. The sentence names the setting and
        never its value.
    ValueError
        ``additions`` holds a refused name.
    """
    source: Mapping[str, str] = os.environ if parent is None else parent
    additions = dict(additions or {})
    overlay = dict(overlay or {})
    for name in additions:
        refusal = _addition_refusal(name)
        if refusal is not None:
            raise ValueError(
                f"a factory-set value for a project program was refused: {refusal}"
            )

    # Step 1: the base, from an empty dictionary.
    env: dict[str, str] = {}
    if "PATH" in source:
        env["PATH"] = (
            str(source["PATH"])
            if keep_factory_python
            else _without_factory_python(str(source["PATH"]))
        )
    for name, value in source.items():
        if name in ("LANG", "LC_ALL") or name.startswith("LC_"):
            env[name] = str(value)
    for name in PROJECT_PROXY_NAMES:
        if name in source:
            env[name] = str(source[name])
    git_directory = _git_directory_of(
        Path(work_folder), Path(repository) if repository is not None else None
    )
    if git_directory is None:
        where = (
            f"{work_folder} is not inside the checkout {repository} that has a "
            f"real git directory"
            if repository is not None
            else f"{work_folder} is in no git checkout with a real git directory"
        )
        raise ProjectCommandEnvironmentError(
            f"{where}, so there is nowhere outside the project to give its "
            f"program a private HOME and TMPDIR, and it was not run"
        )
    home_root = _private_folder(git_directory / PROJECT_HOME_DIRNAME)
    env["HOME"] = str(_private_folder(home_root / "HOME"))
    env["TMPDIR"] = str(_short_private_tmpdir(short_tmpdir_path(git_directory)))
    for raw in declared or ():
        refusal = declared_setting_refusal(raw)
        name = str(raw).strip()
        if refusal is not None:
            logger.warning(
                "project program: a declared setting name is not passed — %s",
                refusal,
            )
            continue
        if name in source:
            env[name] = str(source[name])
        else:
            logger.info(
                "the project declares `%s` in `launch.settings`, but it is not "
                "set where the factory runs, so the command ran without it",
                name,
            )

    # Step 2: additions — and none of them may carry a value of the
    # factory's own settings under another name.
    carried = _carries_a_factory_value(additions, source)
    if carried is not None:
        raise ProjectCommandEnvironmentError(
            f"a value the factory set for this project program was refused, so "
            f"it was not run: {carried}"
        )
    env.update({name: str(value) for name, value in additions.items()})

    # Step 3: issued values.
    issued_names: set[str] = set()
    if issued is not None:
        from forge.deploy.review_preview import (
            IssuedPreviewValues,
            issued_preview_refusal,
        )

        if not isinstance(issued, IssuedPreviewValues):
            raise ProjectCommandEnvironmentError(
                "values handed to a project program as issued by the preview "
                "must come from the preview's own preparation; a plain mapping "
                "is not accepted, so the program was not run"
            )
        values = issued.as_dict()
        refusal = issued_preview_refusal(
            values, parent=source, others=(additions, overlay)
        )
        if refusal is not None:
            raise ProjectCommandEnvironmentError(
                f"a value issued to this project program was refused, so it "
                f"was not run: {refusal}"
            )
        env.update(values)
        issued_names = set(values)

    # Step 4: overlay.
    from forge.deploy.review_preview import PREVIEW_ENV_KEYS

    # Outside a preview, COMPOSE_PROJECT_NAME is the project's own setting: a
    # profile names its candidate's compose project with it ("notes-live-cand"),
    # and refusing it stopped every candidate check before a merge (FEAT-0A2A,
    # 15 October 2026). In a preview it is issued, so issued_names still keeps
    # the overlay from replacing it. The other preview names are refused always.
    reserved = PREVIEW_ENV_KEYS - {"COMPOSE_PROJECT_NAME"}
    for name in overlay:
        refusal = declared_setting_refusal(name)
        if refusal is None and name in additions:
            refusal = f"{name!r} is set by the factory for this command"
        if refusal is None and (name in reserved or name in issued_names):
            refusal = (
                f"{name!r} is one of the review preview's own values, which "
                f"travel only as values the preview issued"
            )
        if refusal is not None:
            raise ProjectCommandEnvironmentError(
                f"a setting the request carried for this project program was "
                f"refused, so the program was not run: {refusal}"
            )
    env.update({name: str(value) for name, value in overlay.items()})

    # Step 5: the proxy check on everything composed, then the marker last.
    carrying = sorted(
        name
        for name, value in env.items()
        if name.upper() in PROJECT_CHECKED_PROXY_NAMES and "@" in str(value)
    )
    if carrying:
        raise ProjectCommandEnvironmentError(
            f"could not run: the proxy setting {', '.join(carrying)} carries a "
            f"user name and password, and the factory does not pass credentials "
            f"to project commands"
        )
    for name in [key for key in env if key.upper() == GUARDKIT_RUN_OWNER_ENV]:
        del env[name]
    if run_owner and str(run_owner).strip():
        env[GUARDKIT_RUN_OWNER_ENV] = str(run_owner).strip()
    return env


# ===========================================================================
# What the project is told when its program fails: names only, never values
# ===========================================================================
#
# Design section 4. A project program now runs with the factory's minimal
# environment, so a command that used to find a setting by accident may fail
# without it. Its failure detail says so in plain words, naming the settings
# the factory holds that the project could ask for and the ones it declared
# that are not set here. No value of any setting ever appears. The wording
# mirrors GuardKit's ``project_command_env.minimal_environment_note``.

#: Shell bookkeeping nobody means to pass; left out so the names that matter
#: are not buried.
_SHELL_BOOKKEEPING: frozenset[str] = frozenset({"_", "PWD", "OLDPWD", "SHLVL"})


def withheld_settings(
    env: Mapping[str, str], *, parent: Mapping[str, str] | None = None
) -> tuple[list[str], int]:
    """Settings ``parent`` holds that a program given ``env`` did not get.

    Returns the names a project may declare (they pass
    :func:`declared_setting_refusal`), sorted, and how many of the factory's
    own reserved names were held back too. Those are counted, never offered.
    Values are never read out.
    """
    source: Mapping[str, str] = os.environ if parent is None else parent
    offerable: list[str] = []
    own = 0
    for name in source:
        if name in env or name in _SHELL_BOOKKEEPING:
            continue
        if declared_setting_refusal(name) is None:
            offerable.append(name)
        else:
            own += 1
    return sorted(offerable), own


def declared_settings_not_set(
    declared: Sequence[str] | Iterable[str] | None,
    *,
    parent: Mapping[str, str] | None = None,
) -> list[str]:
    """The declared names this process does not hold (so none were passed)."""
    source: Mapping[str, str] = os.environ if parent is None else parent
    return [
        str(name).strip()
        for name in (declared or ())
        if declared_setting_refusal(name) is None and str(name).strip() not in source
    ]


def minimal_environment_note(
    env: Mapping[str, str] | None,
    *,
    declared: Sequence[str] | Iterable[str] | None = (),
    parent: Mapping[str, str] | None = None,
) -> str:
    """The plain words added to a failed project program's detail.

    Empty when ``env`` is ``None`` (the program never had an environment, so
    it never ran). Names only: no value of any setting appears in it.
    """
    if env is None:
        return ""
    offerable, own = withheld_settings(env, parent=parent)
    listed = ", ".join(f"`{name}`" for name in offerable)
    held = (
        f"Settings the factory holds that were not given to it: {listed}."
        if offerable
        else "The factory holds no other setting a project could declare."
    )
    if own:
        held += (
            f" ({own} of the factory's own settings were also held back; a "
            f"project cannot declare those.)"
        )
    unset = "".join(
        f" The project declares `{name}` in `launch.settings`, but it is not "
        f"set where the factory runs, so the command ran without it."
        for name in declared_settings_not_set(declared, parent=parent)
    )
    return (
        "This command ran with the factory's minimal environment. "
        + held
        + unset
        + " If the command needs one, add its name to `launch.settings` in "
        "`.guardkit/config.yaml`."
    )


def project_program_note(
    *,
    declared: Sequence[str] | Iterable[str] | None = (),
    additions: Mapping[str, str] | None = None,
    overlay: Mapping[str, str] | None = None,
    issued: "IssuedPreviewValues | None" = None,
    run_owner: str | None = None,
    parent: Mapping[str, str] | None = None,
) -> str:
    """:func:`minimal_environment_note` worked out from the same inputs
    :func:`build_project_command_env` was given, without the environment.

    A launch hands the environment it built to the program and to nothing
    else (the launch guard holds it to that), so the plain words for a failed
    program are worked out here from what went in: the names it was given are
    the shell's own three, the locale and proxy settings this process holds,
    the declared names this process holds, the additions, the overlay, the
    issued values and the run-owner marker. Names only, never a value.
    """
    source: Mapping[str, str] = os.environ if parent is None else parent
    declared_names = [str(name).strip() for name in (declared or ())]
    given: dict[str, str] = {name: "" for name in ("PATH", "HOME", "TMPDIR")}
    for name in source:
        if (
            name in ("LANG", "LC_ALL")
            or name.startswith("LC_")
            or name in PROJECT_PROXY_NAMES
            or (name in declared_names and declared_setting_refusal(name) is None)
        ):
            given[name] = ""
    given.update({name: "" for name in (additions or {})})
    given.update({name: "" for name in (overlay or {})})
    if issued is not None:
        given.update({name: "" for name in issued.names()})
    if run_owner and str(run_owner).strip():
        given[GUARDKIT_RUN_OWNER_ENV] = ""
    return minimal_environment_note(given, declared=declared_names, parent=source)
