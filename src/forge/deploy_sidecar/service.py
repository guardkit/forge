"""The forge-deploy-sidecar service (S1, C4 residue #24).

A small, loopback-only HTTP service that executes the *vetted, profile-named*
deploy scripts for a target repo. It exists because the forge container
deliberately has no docker access (C4 catch #24): the sidecar runs on Rich's
box, as Rich's user, and adds **zero new privilege** — it can only run scripts
the target repo's own ``deploy/profile.yaml`` already names (deny by default).

Design of record: docs/factory-deploy-execution-surface-design-2026-07-16.md §1.

The narrow contract:

    GET  /healthz -> {"status": "healthy", "rev": "git-<sha>", "instance": "<id>"}
    GET  /busy    -> {"busy": bool, "executing": [{route, repo, seconds,
                                                   leg?, cancelled?}]}
    POST /guardkit-leg/cancel {build} | {leg}
              -> {cancelled: [{leg, build, started}]}
              (stops a running fix-journey leg and everything it started;
              see the block above :func:`process_guardkit_leg_request`; it
              stops a running planning step of that build the same way)
    POST /planning-step {repo, build, declared_at, role, request,
                         start_commit?, memory_project?, timeout?}
              -> {result, exit_code, timed_out, stdout, stderr_tail,
                  container, warnings, record, cancelled?, error?}
              (one planning step in a container from the planner image; see
              the block above :func:`process_planning_step_request`; each
              step is kept under <receipts>/planning, see
              :mod:`forge.deploy_sidecar.planning_records`)
    POST /run  {repo, script, env, timeout_seconds, cwd?}
              -> {exit_code, output_tail, cwd}
    POST /run  {repo, driver, args, env, timeout_seconds, cwd?}
              -> {exit_code, stdout, stderr_tail, timed_out, cwd, warnings}
    POST /run  {repo, declared_test, cwd, timeout_seconds}
              -> {exit_code, stdout, stderr_tail, timed_out, cwd, command,
                  warnings}
    POST /guardkit-merge  {repo, feature_id, branch, expect_main_sha,
                           timeout_seconds, verify_timeout_seconds}
              -> {exit_code, stdout, stderr_tail}
    POST /git/prepare-branch-and-write-tree
              {repo, branch, files, message, checks: [{name, args, blocking}]}
              -> {status, sha, checks: [{name, blocking, ran, passed, exit_code,
                                          stdout, stderr_tail, timed_out,
                                          detail, note}], detail}
    POST /git/read-file-from-branch {repo, branch, file_path} -> {content|null}
    POST /git/rev-parse {repo, ref} -> {sha|null}
    POST /git/remote-start-point {repo, branch?, fetch_address}
              -> {branch|null, commit|null, refusal|null, branch_commit?}
    POST /git/read-file-at-commit {repo, commit, file_path, ordinary_file_only?, raw?, mode_only?}
              -> {content|null, found, refusal|null, ordinary?}
    POST /git/list-tree-at-commit {repo, commit}
              -> {entries: [[mode, type, object, base64 of the path's bytes]]|null,
                  names: "base64", refusal|null}
    POST /git/is-ancestor {repo, ancestor, descendant} -> {is_ancestor|null}
    POST /git/candidate-tree {repo, feature_id, sha}
              -> {path, tree, exclude_written}
    POST /git/candidate-tree-remove {repo, feature_id} -> {removed, path}
    POST /git/worktree-changed-files {repo, path, base}
              -> {name_status, approval_patch, truncated, head|null,
                  test_patch, test_patch_truncated}
    POST /git/branch-scope {repo, base, head, feature_id}
              -> {name_status, feature_file, plan_documents, patch,
                  patch_truncated, patch_read, stat, head|null, error|null}
    POST /code/list-files {repo, under?, commit?}
              -> {files, count, total_tracked, under, capped, cap}
    POST /code/read-file  {repo, path, first_line?, last_line?, commit?}
              -> {path, content, bytes, total_lines|null, first_line,
                  last_line, partial, note|null}
    POST /code/imports    {repo, path, commit?}
              -> {path, files: [{path, language, imports, note?}],
                  files_walked, capped, cap}
    POST /code/search     {repo, pattern, under?, fixed_string?,
                           case_insensitive?, max_results?, commit?}
              -> {matches: [{path, line, text, line_truncated}], count,
                  files_searched, capped, cap, line_cap,
                  long_lines_partly_searched, timed_out}
              (with ``commit``, every /code route reads that commit out of
              git's objects, never the working tree, and answers ``commit``
              too; a commit the clone cannot get is 409 with
              ``commit_unavailable`` — see "the code door at a commit")
    POST /preview/tree {repo, lease_id, onto, candidate} -> {commit, tree, path}
    POST /preview/tree-remove {repo, lease_id} -> {removed, path}
    POST /preview/probe {repo, lease_id, port, token}
              -> {no_token, wrong_token, right_token}
    POST /preview/evidence {repo, lease_id} -> {archive, files, bytes}
    POST /preview/projects {repo} -> {leases, running}
    POST /preview/project-remove {repo, lease_id} -> {removed, remaining}
              (the review preview's routes, web readiness W7 — see the block
              above :func:`process_preview_request`)

The three routes after ``/git/rev-parse`` are the merge press's own git
(sandbox first, 2026-09-07, rule 89): its ancestry guards, and the lay-out and
removal of the branch's tree for the candidate check. Each derives the tree's
place from the repository its ``repo`` key names, so no path a caller sends
ever reaches git or the filesystem here. See the section above
:func:`process_git_is_ancestor_request`.

The four ``/code`` routes are THE CODE DOOR (Rich's ruling, 2026-09-11): a
READ-ONLY way for a plan or architect seat to ask what a repository already
holds, instead of forge guessing in advance which facts to push at it. They
run git for one thing — listing the files the repository tracks — and run
nothing else, write nothing, check nothing out, touch no worktree and execute
none of the repository's own code. Only files git TRACKS are served, so the
door can never hand back a virtual environment, a build artefact or a stray
secret file. See the block above :func:`process_code_list_files_request`.

The three git operations (sandbox first, 2026-09-07, rule 70) make the
planning chain's commits where the repository lives: the caller declares the
pre-commit checks by name and the sidecar runs them with the guardkit beside
it. See LAW 9 below the merge operation.

The second operation exists because the merge word's post-merge checks must run
where the builds run. The forge container has no host virtual environment, so a
check resolved to ``<repo>/.venv/bin/python`` exits 127 inside it and the merge
answers "the test runner could not start" (this happened on the first real press
of a merge card, 2026-09-06). The sidecar already runs on the host as Rich's
user, so the merge command runs here instead. It is deny-by-default in the same
way: one fixed command, one known repository, a feature name and a target commit
that must both be well formed.

Since 2026-09-10 that request may also name the branch to be merged. It has to:
a fix journey's commits are on ``fix/<task id>-<build8>``, not on the feature's
own ``autobuild/<feature id>``, and a door that could not be told which branch
merged the wrong name and refused ("branch autobuild/FEAT-39F6 does not exist")
after the candidate had passed every check. Naming the branch grants the caller
nothing it did not already have: this door merges into ``main`` and only main —
``--target main`` is a fixed part of the command it builds — so the branch says
which commits are offered to a merge the caller could already ask for. The name
is shape-checked before anything starts, by the same rule every branch name on
this service is checked by, and a request that leaves it out merges the
feature's own branch exactly as it always did.

THE DENY-BY-DEFAULT LAWS (each one a test in tests/forge/deploy_sidecar):

1. ``repo`` resolves via the SAME ``planning.target_repo_paths`` mapping the
   daemon uses; an unknown key is a loud 4xx naming the known keys.
2. The sidecar re-reads ``<repo>/deploy/profile.yaml`` ITSELF (via
   :func:`forge.deploy.profile.load_deploy_profile`) and REFUSES any script the
   profile does not name. The ONLY runnable scripts are ``compose.script``,
   each ``health_checks[].cmd``, and the ``live_gate.driver`` script path.
3. Every env key must be in the allowlist
   ``{REVERT, ROLLBACK_IMAGE_REF, ENV_FILE, CANDIDATE, PROMOTE, CANDIDATE_DOWN,
   SANDBOX_NAME, SANDBOX_MEMORY, SANDBOX_CPUS, SANDBOX_PUBLISH,
   SANDBOX_ALLOW_NETWORK, SANDBOX_SIDECAR_PUBLISH, SANDBOX_RUNNER_PUBLISH}``
   UNION the profile's ``live_gate.env`` and ``candidate.env`` key names;
   anything else is refused loudly — ``SANDBOX_ENV_FILE``, ``SANDBOX_FORGE_PATH``,
   ``SANDBOX_GUARDKIT_PATH`` and ``SANDBOX_RECEIPTS_PATH`` deliberately
   included, because each of them would let a request choose what a sandbox
   being created reads or mounts; the reason is written beside the list below.
   Values must be strings.
4. ``timeout_seconds`` is capped (default 600, max 1800).
5. The server binds ``127.0.0.1`` ONLY.
6. There is NO shell: execution goes through the existing
   :func:`forge.executor.shell_steps._run_script_step` subprocess core (reused
   with ``extra_env``) — never a second executor, never freehand shell. The
   merge operation has no vetted script to run, so it runs ONE fixed argument
   list (:func:`run_merge_command`) — still no shell, and on a timeout the whole
   process group is killed, not just the command's own process.
7. The merge operation runs ``guardkit autobuild merge`` and nothing else. The
   repository key, the feature name (``FEAT-`` plus three to twelve capitals or
   digits) and the forty-character target commit are all checked before any
   process starts, and the timeout may not exceed two hours.
8. A working directory named by the caller (``cwd``) takes effect in ONE case
   only — protect-main (2026-09-07): an existing directory directly under
   ``<repo>/.forge-candidates/``, where the merge word lays out the feature
   branch's tree so the candidate is built from the exact commit the merge
   will land. A path under that directory that does not exist, or is not
   directly under it, is refused loudly. Any other value is ignored and the
   profile's own working directory is used, as it always was. The script
   still has to be one the profile names; it is found relative to the
   working directory, so the candidate's own copy runs. The answer carries
   the working directory the script actually ran in (``cwd``), so the
   caller can tell a sidecar that honoured the candidate tree from one that
   is running old code or a different checkout path and silently ran the
   script from the checkout — main, checked and reported as the branch.
11. The two shapes of ``/run`` whose work is not a vetted script (sandbox
   first, rules 85 and 88) keep the same posture by a different route: the
   program comes from the repository, never from the message. ``driver`` must
   be exactly the argument list ``deploy/profile.yaml`` declares as the
   live-gate driver, and ``declared_test`` must be exactly the command
   ``.guardkit/config.yaml`` declares as the toolchain's test; anything else
   is refused in one plain sentence before a process starts. The declared
   test command's working directory must be one of this repository's own
   journey worktrees (LAW 10), and the live-gate driver's may be a candidate
   tree exactly as LAW 8 allows. Both are answered ONLY by a sidecar running
   inside a repository's sandbox (the bootstrap sets
   ``FORGE_SIDECAR_IN_SANDBOX``): they exist so a repository's own code is run
   where the repository lives, and a host sidecar refuses both in one plain
   sentence saying where the request belongs.

Each request-processing core (:func:`process_run_request` and
:func:`process_guardkit_merge_request`) is a pure function
``(payload, config, runner) -> (http_status, body)`` so every law is
unit-testable without a live socket. Neither **ever raises** past its boundary.
"""

from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import contextlib
import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol, Sequence

import yaml

from forge.adapters.guardkit.context_resolver import resolve_context_flags
from forge.config.loader import load_config
from forge.config.models import ForgeConfig
from forge.deploy.candidate_tree import (
    candidate_trees_root,
    is_candidate_tree_path,
    read_file_at_commit_sync,
)
from forge.deploy.profile_selection import (
    CANDIDATE_ARCHIVE_NOT_CONFIRMED,
    parse_profile_reference,
    validate_committed_profile_path,
)
from forge.deploy.profile import (
    DeployProfile,
    DeployProfileError,
    load_deploy_profile,
    parse_deploy_profile,
    wrapper_inner_script,
)
from forge.deploy.review_preview import (
    PREVIEW_ROUTES,
    PREVIEW_ROUTES_NEEDING_THE_SWITCH,
    IssuedPreviewValues,
    issued_preview_refusal,
    sandbox_preview,
    serve_preview_operation,
)
from forge.deploy_sidecar.deploy_executor import (
    NOTES_SETTING_NAME,
    DeployExecutor,
    request_from as deploy_request_from,
)
from forge.deploy_sidecar.planning_records import keep_planning_step
from forge.executor.programs import (
    RaisedWhileRunning,
    RefusedBeforeStart,
    StoppableRun,
    TimedOut,
    run_program,
    stoppable,
)
from forge.executor.shell_steps import _run_script_step
from forge.launch_environment import (
    build_launch_env,
    build_project_command_env,
    declared_setting_refusal,
    project_program_note,
)
from forge.leg_time_limits import LEG_TIMEOUT_MAX
from forge.memory.redaction import scrub_process_output
from forge.pipeline.deployment_identity import declared_identity
from forge.planning.declared_memory import (
    DECLARATION_PATH,
    LAUNCH_KEY,
    NAME_PATTERN,
    SETTINGS_KEY,
    read_declared_launch_settings,
)
from forge.planning.handoff import (
    PRE_COMMIT_CHECK_NAMES,
    PreCommitCheckOutcome,
    PreCommitResult,
)
from forge.project_git import failure_sentence, open_git, run_git

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Loopback-only bind host (LAW 5). The box is on the host network, so binding
#: anything but 127.0.0.1 would expose the runner on every interface.
HOST: str = "127.0.0.1"

#: Default listen port for the sidecar.
DEFAULT_PORT: int = 8125

#: Default per-request timeout in seconds (mirrors the executor default).
TIMEOUT_DEFAULT: float = 600.0

#: Hard cap on a request-supplied timeout (LAW 4). A caller cannot ask the
#: sidecar to hold a subprocess open longer than this.
TIMEOUT_MAX: float = 1800.0

#: Base env-key allowlist (LAW 3). The profile's live_gate.env / candidate.env
#: key names are unioned onto this per request.
ENV_ALLOWLIST_BASE: frozenset[str] = frozenset(
    {
        "REVERT",
        "ROLLBACK_IMAGE_REF",
        "ENV_FILE",
        "CANDIDATE",
        "PROMOTE",
        # Make-merge-work (2026-08-24): the candidate-stack teardown env.
        # Without it every sidecar-surface run leaks the candidate stack on
        # :8902 — the teardown request's env key was refused 400.
        "CANDIDATE_DOWN",
        # Deploying into a Docker Sandbox (2026-09-06 decision). The five
        # settings of the repository's own deployment sandbox, threaded by the
        # deploy stage and read by the repository's vetted wrapper. They name a
        # sandbox and its size, ports and network rules — they carry no secret
        # and grant no new privilege, and a repository whose profile has no
        # sandbox block never sends them.
        "SANDBOX_NAME",
        "SANDBOX_MEMORY",
        "SANDBOX_CPUS",
        "SANDBOX_PUBLISH",
        "SANDBOX_ALLOW_NETWORK",
        # The settings that make a sandbox carry the factory's own two
        # services (2026-09-07/08). A profile's sandbox block can set six of
        # those, and the deploy stage threads every one it finds onto a
        # HOST-WRAPPER deploy, so this list has to know the ones we accept or
        # the first deploy of such a repository is refused at its first step —
        # which is exactly what happened on the first real merge press
        # (2026-09-09). Two of the six are here: they name the two ports the
        # sandbox publishes for those services, the same kind of setting as
        # SANDBOX_PUBLISH above, and neither of them carries a secret.
        #
        # SAY PLAINLY WHAT THE PAIR SWITCHES ON. In the wrapper
        # (deploy/sandbox-deploy.sh) carries_the_factory() is true exactly
        # when BOTH of these are set, and that is the branch which creates a
        # sandbox carrying the factory: the factory's own clone (--clone), the
        # read-only mounts of forge, guardkit and their estate siblings, the
        # read-write receipts mount, the sandbox's own environment file, the
        # two published service ports, and `systemctl --user start
        # forge-sandbox-runner@<name>`, which starts the build runner. So a
        # request to a host sidecar that permits that wrapper, naming a
        # sandbox which does not exist yet, can now cause a factory-carrying
        # sandbox to be created and the runner started — which it could not do
        # before. We accept that, for three reasons, and this is the whole
        # argument: it is what this lane was asked to fix, because
        # SANDBOX_SIDECAR_PUBLISH is the key the first real merge press was
        # refused for; the four keys that would let a request choose WHAT such
        # a sandbox reads and mounts are refused just below, so the wrapper
        # falls back to its own estate defaults for the forge and guardkit
        # folders and passes no environment file and no receipts mount at all;
        # and creating a sandbox and choosing the ports it publishes were
        # already the caller's to do through the five settings above.
        "SANDBOX_SIDECAR_PUBLISH",
        "SANDBOX_RUNNER_PUBLISH",
        # THE OTHER FOUR ARE DELIBERATELY NOT HERE, and this is the reason.
        # SANDBOX_ENV_FILE, SANDBOX_FORGE_PATH, SANDBOX_GUARDKIT_PATH and
        # SANDBOX_RECEIPTS_PATH each name somewhere on this box, and the
        # wrapper reads them only where it CREATES a sandbox: the env file
        # becomes that sandbox's whole environment (it is the sops-rendered
        # file of secrets), the forge and guardkit folders are mounted into it
        # read-only — and forge's parent folder decides three more mounts —
        # and the receipts folder is mounted READ-WRITE, the one writable
        # mount the wrapper makes. This service checks key NAMES and never
        # values, and the sandbox's name has always been the caller's to
        # choose, so a request naming a sandbox that does not exist yet takes
        # the wrapper's "create it" branch. Allowing these four would
        # therefore let one request decide which file on this box becomes a
        # new sandbox's environment and which folders that sandbox mounts —
        # including one it can write to — before it runs any code. That is a
        # widening of what a message can do, and deny-by-default says no.
        # Nothing needs them today: a deploy that runs inside the sandbox is
        # not sent the sandbox's creation settings at all
        # (forge.deploy.runbook_builder's sandbox_env), and creating a
        # factory-carrying sandbox is an attended host-side command, not a
        # request to this service. A repository that one day needs the wrapper
        # driven from here gets these keys by a decision, written down, rather
        # than by accident.
    }
)

#: Maximum characters of script output returned as ``output_tail``. The
#: _run_script_step core already byte-caps its capture; this trims to the TAIL
#: (the interesting end — the failure/last lines) for the wire response.
OUTPUT_TAIL_CHARS: int = 65_536

#: Truncation marker prepended when the tail drops leading output.
_TAIL_MARKER = "... [OUTPUT HEAD TRUNCATED] ...\n"


# --- the two answers /run gives when the work is not a vetted script --------
#
# SANDBOX FIRST (2026-09-07, rules 85 and 88). Two pieces of work that used to
# happen in the forge container have to happen where the repository lives: the
# live-gate driver (rule 85 — the candidate's port is on the sandbox's own
# loopback, not the host's) and the merge-ready gates reader's declared test
# command (rule 88 — for a sandbox repository neither the toolchain nor the
# journey worktree exists on the host, so the reader could only ever answer
# UNKNOWN, and a fix journey could never publish a merge card).
#
# Both ride ``POST /run``, and both keep LAW 2's posture exactly: THE PROGRAM
# COMES FROM THE REPOSITORY, NEVER FROM THE MESSAGE. The caller sends what it
# wants run, and this service checks it against the repository's own
# checked-in declaration — the driver against ``deploy/profile.yaml``'s
# ``live_gate.driver``, the test command against ``.guardkit/config.yaml``'s
# ``toolchain.test`` — and refuses anything else in one plain sentence. So a
# message can choose between the repository's own two declared commands and
# can name no other program at all.

#: How many extra argument tokens the live-gate driver may carry, and how long
#: one may be. The driver's own flags are few; these exist so a runaway caller
#: cannot hand the service an unbounded argument list.
DRIVER_MAX_ARGS: int = 32
DRIVER_MAX_ARG_CHARS: int = 4_096

#: Where a repository's toolchain declaration lives, and the two shapes the
#: estate installs guardkit in. The same candidates
#: :func:`forge.cli._serve_conductor.load_declared_toolchain` uses — resolved
#: here rather than imported so the sidecar never pulls the daemon's CLI in.
#: Both delegate to guardkit's OWN loader; neither parses the YAML itself.
TOOLCHAIN_MODULE_CANDIDATES: tuple[str, ...] = (
    "guardkit.orchestrator.toolchain_declaration",
    "orchestrator.toolchain_declaration",
)


# --- the merge operation's own constants -----------------------------------

#: Default wall on the merge command, in seconds (fifteen minutes).
MERGE_TIMEOUT_DEFAULT: float = 900.0

#: The branch the merge goes into when the caller names none. It is what every
#: caller written before the merge word's join asked for, so leaving the field
#: out runs exactly the command it always ran.
MERGE_DEFAULT_TARGET: str = "main"

#: The one other family of branches this service will merge into: the
#: factory's own integration branches, made at the commit the remote is at and
#: joined in a working folder of their own. Anything else is refused here
#: rather than run, because a service that merges into whatever it is told is
#: a service that can be told to merge into a person's branch.
MERGE_INTEGRATION_PREFIX: str = "factory-integration/"

#: Hard cap on a caller-supplied merge timeout, in seconds (two hours). A
#: request asking for longer is refused, not quietly shortened, so nobody can
#: believe they asked for something the sidecar did not do. Raised from an
#: hour on 1 November 2026: the merge runs the root install, then each part's
#: install, then the root and every part's tests one after another, each to
#: its own declared limit, and the coordinator sizes its wall from that
#: declaration (``pipeline.merge_executor.MERGE_WALL_CAP_SECONDS``, pinned
#: equal to this by a test).
MERGE_TIMEOUT_MAX: float = 7200.0

#: How long the merge command's process group gets to stop politely after a
#: timeout before it is killed outright.
MERGE_KILL_GRACE_SECONDS: float = 5.0

#: How long to keep reading a killed command's output before giving up on it.
MERGE_POST_KILL_READ_SECONDS: float = 10.0

#: Exit code reported when the merge command ran out of time (the shell
#: convention the rest of the estate already uses).
MERGE_TIMEOUT_EXIT_CODE: int = 124

#: Exit code reported when the merge command could not be started at all.
MERGE_NOT_STARTED_EXIT_CODE: int = 127

#: Maximum characters of merge stdout returned. The merge report is printed
#: last, so the TAIL is the part worth keeping.
MERGE_STDOUT_CHARS: int = 262_144

#: Maximum characters of merge stderr returned as ``stderr_tail``.
MERGE_STDERR_TAIL_CHARS: int = 16_384

#: The shape a feature name must have. This is the wire's own pattern
#: (``nats_core.events._pipeline.FEATURE_ID_PATTERN``), written out here rather
#: than imported because that module does not export it.
FEATURE_ID_PATTERN = re.compile(r"^FEAT-[A-Z0-9]{3,12}$")

#: The shape a target commit must have: a full forty-character git hash.
MAIN_SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{40}$")

#: Where the operator can name the guardkit command explicitly. The same knob
#: the build runner already honours, so one setting configures both.
GUARDKIT_PATH_ENV: str = "FORGE_GUARDKIT_PATH"

#: The command's name, as looked up on PATH when the env var is unset. The
#: sidecar unit's PATH puts ``~/.agentecflow/bin`` first, which is where the
#: host's guardkit lives.
GUARDKIT_BINARY_NAME: str = "guardkit"


# ---------------------------------------------------------------------------
# The script-runner protocol (signature-compatible with _run_script_step)
# ---------------------------------------------------------------------------


class ScriptRunner(Protocol):
    """A callable with the :func:`_run_script_step` keyword signature.

    Injected so tests can substitute a stub runner and the production path uses
    the real credential-scrubbing subprocess core — never a second executor.

    ``issued_env`` (13 October 2026) is the values a review preview issued to
    the project, as :class:`forge.deploy.review_preview.IssuedPreviewValues`.
    It is passed only when a request carries some, so a runner written before
    it is called exactly as before. ``repository`` is the checkout the script
    belongs to, so its private home is made in that checkout's own git
    directory.
    """

    def __call__(
        self,
        *,
        cwd: str,
        script: str,
        env_file: str | None,
        timeout: float = ...,
        extra_env: dict[str, str] | None = ...,
        issued_env: IssuedPreviewValues | None = ...,
        repository: str | None = ...,
    ) -> tuple[int, str]: ...


class MergeRunner(Protocol):
    """A callable that runs one fixed argument list and reports what happened.

    Injected so tests can record exactly what the sidecar would have run
    without starting a process. Returns ``(exit_code, stdout, stderr)``.

    ``what`` names the command in a "could not be started" sentence, and
    ``extra_env`` is a non-secret overlay for the command's own environment.
    ``memory_project`` is which memory the command reads and writes, as the
    request carried it, and ``launch_settings`` the NAMES the request's project
    declared its builds need. All four are optional: every caller that predates
    them leaves them out, so a runner that does not accept them is still a
    runner.

    Two runners have this shape (13 October 2026): :func:`run_merge_command`,
    which starts the build system with the factory's list, and
    :func:`run_project_program`, which starts the project's own program with
    none of it. The project runner also takes ``issued`` (a review preview's
    issued values), passed only when there are some, and ``repository`` (the
    checkout the program belongs to).
    """

    def __call__(
        self,
        *,
        argv: list[str],
        cwd: str,
        timeout: float = ...,
        what: str = ...,
        extra_env: dict[str, str] | None = ...,
        memory_project: str | None = ...,
        launch_settings: Sequence[str] | None = ...,
    ) -> tuple[int, str, str]: ...


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SidecarConfigError(RuntimeError):
    """The sidecar could not resolve a forge config to read repo paths from."""


# ---------------------------------------------------------------------------
# Code-version stamp (boot-visible staleness signal, DEFECT #18a sibling)
# ---------------------------------------------------------------------------


def resolve_code_version() -> str:
    """Return ``git-<short-sha>`` of the running code, or a fallback.

    Mirrors ``forge.subagents.autobuild_runner._resolve_runner_code_version`` so
    an operator can grep the journal to confirm the sidecar is serving the
    intended git rev (a ``--restart``ed unit only picks up new code on restart).
    Never raises: the stamp must not block boot.
    """
    module_dir = Path(__file__).resolve().parent
    try:
        # Forge's own install folder, but still through the one git helper
        # (14 October 2026): no git command here runs outside it.
        result = run_git(
            ["-C", str(module_dir), "rev-parse", "--short", "HEAD"], timeout=5
        )
        rev = result.stdout.strip() if result.returncode == 0 else ""
        if rev:
            return f"git-{rev}"
    except Exception:  # noqa: BLE001 — never block boot on the stamp
        pass
    try:
        from importlib.metadata import version

        return f"pkg-{version('forge')}"
    except Exception:  # noqa: BLE001
        return "unknown"


#: Import-time code-version stamp (see :func:`resolve_code_version`).
SIDECAR_CODE_VERSION: str = resolve_code_version()

#: THIS HELPER PROCESS'S OWN ID (one sandbox per project, stage S2): a random
#: id made once when the helper process starts, so it changes whenever the
#: helper is recreated (a VM restart recreates it). ``/healthz`` reports it as
#: ``instance``, and the sandbox starter binds a deployment's readiness to it.
HELPER_INSTANCE: str = uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Allowlist derivation (LAWS 2 + 3)
# ---------------------------------------------------------------------------


def _looks_like_script_path(token: str) -> bool:
    """True iff ``token`` looks like a runnable script path (not a bare interp)."""
    return ("/" in token) or token.endswith((".py", ".sh"))


#: The environment value the in-sandbox bootstrap (``deploy_templates/
#: sandbox-runner.sh``) sets before it starts this service. It says one thing:
#: *this copy of the sidecar is running inside a repository's sandbox*.
SIDECAR_IN_SANDBOX_ENV: str = "FORGE_SIDECAR_IN_SANDBOX"

#: What counts as "yes" in that value.
_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def sidecar_is_inside_sandbox(env: "dict[str, str] | None" = None) -> bool:
    """Is this sidecar the one inside a repository's sandbox?

    Read from the environment the bootstrap sets, and ``False`` whenever it is
    absent or says anything else — so the sidecar on the HOST, which is the
    one every repository without a sandbox still uses, never widens anything
    on the strength of a value nobody set.
    """
    source = os.environ if env is None else env
    return str(source.get(SIDECAR_IN_SANDBOX_ENV, "")).strip().lower() in _TRUTHY


#: The setting that says where the executor's own notes live. They have to
#: outlive the service, because a note is what stops a restarted helper coming
#: back with an empty slot while an old deploy command is still running.
DEPLOY_NOTES_ENV: str = NOTES_SETTING_NAME

#: Where they go when nothing says otherwise: beside the receipts, under the
#: same root the rest of this service's durable state uses.
DEPLOY_NOTES_DEFAULT: str = "/var/lib/forge/deploy-executor"


def deploy_executor_notes_root(env: "dict[str, str] | None" = None) -> Path:
    """Where the executor writes down what it is about to deploy.

    One folder, named by a setting so an operator can put it on durable
    storage. Nothing in it is a credential: a target, a counter, a build, a
    process group and a start time.
    """
    source = os.environ if env is None else env
    named = str(source.get(DEPLOY_NOTES_ENV, "")).strip()
    return Path(named or DEPLOY_NOTES_DEFAULT)


#: The setting that names the coordinator's own READ-ONLY answer about who
#: owns a deployment target. The executor asks it exactly once, and only when
#: its own note for a target is gone and nothing is alive on it (rule f): a
#: delayed request presenting an old counter cannot establish who owns the
#: target, so the question goes to the thing that granted it.
#:
#: WHAT IT HAS TO ANSWER. One request, ``GET <url>?target=<the target>``, and
#: one object back: ``{"counter": <the target's own deployment counter>,
#: "build": "<the build it was granted to>"}``. Nothing else is read off it and
#: nothing is sent to it but the target's name. Unset ⇒ nobody can be asked,
#: and the executor refuses rather than believing the request — which is the
#: safe side and is what it does today.
#:
#: AND THE SAME ANSWER IS ASKED ABOUT A BUILD (23 September 2026, the sixth
#: review). ``GET <url>?build=<the build>`` answers ``{"build": "<the same
#: build>", "start_commit": "<the commit the coordinator recorded that build as
#: starting from>"}``. That is the one fact this service needs and cannot hold:
#: it has no ledger, so without it a request naming the commit its own
#: declarations are read at is choosing its own authority. See
#: :func:`_bound_commit`.
#:
#: WHAT SERVES IT (23 September 2026, the seventh review). The small read-only
#: service :mod:`forge.record_answer`, which answers exactly these two
#: questions off the coordinator's own record and changes nothing. Until it
#: existed this setting named an address nothing in the estate served, so a
#: helper started by the settings of the day had no way to ask and refused
#: every request that named a commit: safe, and the factory not deploying.
#: The address reaches this service's own settings on the host through
#: ``scripts/systemd/forge-deploy-sidecar.service``, and inside a repository's
#: sandbox through that sandbox's environment, which ``deploy/sandbox-deploy.sh``
#: carries it into when the host has it.
COORDINATOR_OWNER_ENV: str = "FORGE_TARGET_OWNER_URL"

#: How long the executor waits for that one answer. Short on purpose: it is
#: asked while a deploy request is being settled, and "the coordinator did not
#: answer" is a refusal, not a delay worth holding a merge open for.
COORDINATOR_ASK_SECONDS: float = 10.0


def coordinator_owner_asker(
    env: "dict[str, str] | None" = None,
) -> "Callable[[str], dict[str, Any] | None] | None":
    """Build the executor's way of asking the coordinator who owns a target.

    ``None`` when the setting names no address, and then the executor refuses
    on that path instead of accepting a counter on the request's own word.

    Nothing here knows what is deployed, what an identity is or what the
    coordinator is written in. It sends a target's name and reads two fields
    back.
    """
    source = os.environ if env is None else env
    address = str(source.get(COORDINATOR_OWNER_ENV, "")).strip()
    if not address:
        return None

    def _ask(target: str) -> "dict[str, Any] | None":
        return _one_read_only_question(
            address, "target", str(target), about="who owns"
        )

    return _ask


def _one_read_only_question(
    address: str, field: str, value: str, *, about: str
) -> "dict[str, Any] | None":
    """Ask the coordinator's read-only answer one question; never raise.

    One field goes out and one object comes back. ``None`` means the question
    could not be answered — the address could not be reached, it took too
    long, or what came back was not an object — and every caller treats that
    as "nobody said", never as "the answer is no".
    """
    from urllib import error as urllib_error, parse, request as urllib_request

    query = parse.urlencode({field: value})
    joined = f"{address}{'&' if '?' in address else '?'}{query}"
    try:
        with urllib_request.urlopen(  # noqa: S310 — an operator's own address
            urllib_request.Request(joined, method="GET"),
            timeout=COORDINATOR_ASK_SECONDS,
        ) as answer:
            decoded = json.loads(answer.read().decode("utf-8", errors="replace"))
    except (urllib_error.URLError, OSError, ValueError, TimeoutError) as exc:
        logger.warning(
            "deploy sidecar: the coordinator at %s could not be asked %s %s (%s: %s)",
            address,
            about,
            value,
            type(exc).__name__,
            exc,
        )
        return None
    return decoded if isinstance(decoded, dict) else None


def coordinator_recorded_build(
    env: "dict[str, str] | None" = None,
) -> "Callable[[str], dict[str, Any] | None] | None":
    """Build the way to ask the coordinator what it RECORDED for one build.

    The same read-only answer the executor already asks who owns a target,
    asked about a build instead: one field out, one object back, carrying the
    build and the commit the coordinator wrote down as the one that build
    starts from.

    ``None`` when the setting names no address, and then this service accepts
    no commit on a request at all — see :func:`_bound_commit` for why that is
    the safe side rather than an inconvenience.
    """
    source = os.environ if env is None else env
    address = str(source.get(COORDINATOR_OWNER_ENV, "")).strip()
    if not address:
        return None

    def _ask(build: str) -> "dict[str, Any] | None":
        return _one_read_only_question(
            address, "build", str(build), about="what it recorded for build"
        )

    return _ask


def _not_inside_a_sandbox(what: str, *, verb: str = "run") -> str:
    """The refusal a HOST sidecar gives to the sandbox-only shapes.

    Written for whoever reads it in a log or a receipt: it says which sidecar
    answered, why it will not do this, and where the request should have gone.
    """
    return (
        "this sidecar is running on the host, not inside a repository's "
        f"sandbox, so it will not {verb} a repository's {what}. That is what the "
        "sidecar inside the repository's sandbox is for: a repository's own "
        "code runs where the repository lives, never on the host. Send this "
        "request to that sandbox's sidecar (its address is the repository's "
        "sidecar_url in planning.sandboxes)."
    )


def allowed_scripts(
    profile: DeployProfile, *, inside_sandbox: bool | None = None
) -> set[str]:
    """The ONLY scripts this profile permits the sidecar to run (LAW 2).

    ``compose.script`` + every ``health_checks[].cmd`` + the ``live_gate.driver``
    script path(s). If a driver argv names no path-like element (an odd shape),
    every element is allowlisted so a deliberately-vetted driver is not silently
    un-runnable — but only elements the profile itself names.
    """
    scripts: set[str] = set()
    if profile.compose.script:
        scripts.add(profile.compose.script)
        # SANDBOX FIRST (rule 85), AND ONLY INSIDE ONE (L3b's coach, 2026-09-08).
        # A profile that names a HOST sandbox wrapper (``deploy/
        # sandbox-deploy.sh``) names its inner script too, by the shared
        # template's fixed pairing: the wrapper's whole job is to put the
        # sandbox in place and then run ``deploy/deploy.sh`` inside it. The
        # sidecar INSIDE that sandbox cannot run the wrapper — it would ask
        # ``sbx`` for a sandbox from inside one — so the deploy stage sends it
        # the inner script and this allowlist has to name it.
        #
        # The sidecar on the HOST must NOT name it. There the wrapper is the
        # whole point: it is what puts the work inside a sandbox, and
        # permitting the inner script would let something ask the host sidecar
        # to run the repository's deploy straight against the host's Docker
        # engine — the wall Rich's rule of 2026-09-07 puts up. So the widening
        # is gated on the bootstrap's own flag, and a host sidecar's allowlist
        # is byte for byte what it was before this lane.
        if (
            sidecar_is_inside_sandbox()
            if inside_sandbox is None
            else bool(inside_sandbox)
        ):
            inner = wrapper_inner_script(profile.compose.script)
            if inner:
                scripts.add(inner)
    for check in profile.health_checks:
        if check.cmd:
            scripts.add(check.cmd)
    if profile.live_gate is not None:
        driver = [d for d in profile.live_gate.driver if d]
        path_like = [d for d in driver if _looks_like_script_path(d)]
        scripts.update(path_like or driver)
    return scripts


#: Passed as ``committed`` to say "nobody has read the profile at a commit for
#: this call", which keeps the working-copy reading every caller had before the
#: door's other half was closed. Every route in this service passes a real
#: answer — a profile read at the bound commit, or ``None`` for one that could
#: not be read there.
NOT_READ_AT_A_COMMIT: Any = object()


def allowed_env_keys(
    profile: DeployProfile,
    *,
    declared: Sequence[str] | None = None,
    committed: Any = NOT_READ_AT_A_COMMIT,
) -> set[str]:
    """The allowlisted env-key names for this profile (LAW 3).

    ``committed`` is the project's profile AS IT IS AT THE BOUND COMMIT, and
    when it is given it — not ``profile`` — is what widens this door.

    THE OTHER HALF OF THE SAME DOOR (23 September 2026, the sixth review; the
    reviewer of the 23rd carried it forward three times). The names a project
    declares in its ``.guardkit/config.yaml`` had been made committed lines,
    and the names it declares in its ``deploy/profile.yaml`` had not: this
    function was handed the profile loaded off the WORKING COPY, so an
    uncommitted ``identity:`` or ``candidate: env:`` line in the very checkout
    a build was about to run out of still widened which settings a request
    might carry. Both halves read the same committed file at the same bound
    commit now. A profile that cannot be read there widens nothing, which is
    the factory's own base list and the safe side.

    The factory's own base allowlist, UNION the names THIS PROJECT declared in
    its own ``deploy/profile.yaml``:

    * ``live_gate.env`` keys and ``candidate.env`` keys;
    * the three settings of its ``identity`` block — the setting the identity
      of what was checked is handed over in, the setting that artifact is
      handed back in, and the setting its read-only "what are you running"
      step is asked with. The block's other three entries are MARKERS: they
      name lines the step PRINTS, not settings it is given, and a marker is
      never permitted as an environment key;
    * the ``declared`` names on the request — the settings the project said its
      builds need, already checked at the door.

    Every project-declared name is put through
    :func:`declared_setting_refusal` first: letters, digits and underscores,
    never starting with a digit, and never one of the names or prefixes this
    factory keeps for itself. A project cannot widen this door onto the
    factory's own settings by writing a name in its own file.

    WHY THE IDENTITY SETTINGS ARE HERE (23 September 2026, the third review of
    the executor stage). They were not, and nothing noticed, because every
    drive of the deploy had gone round this route rather than through it.
    Through the real route with api_test's committed profile, the candidate
    check was refused 400 for ``DEPLOY_IDENTITY`` and the read-only question
    was refused 400 for ``RUNNING_IDENTITY``: **neither command started**. A
    project declaring the names and central code refusing them is one half of
    the factory disagreeing with the other, and the cure is that the permitted
    list is READ FROM THE SAME DECLARATION the deploy stage reads.

    The base list carries the settings a profile's ``sandbox`` block can put
    in a deploy step's environment except four — ``SANDBOX_ENV_FILE``,
    ``SANDBOX_FORGE_PATH``, ``SANDBOX_GUARDKIT_PATH`` and
    ``SANDBOX_RECEIPTS_PATH`` are refused on purpose, because each one names a
    file or a folder that a sandbox being created would take its environment
    from or mount, one of them writable. See the note beside
    :data:`ENV_ALLOWLIST_BASE` for the reasoning.
    ``candidate`` is a first-class profile field (S2F): its ``env`` keys are read
    from ``profile.candidate``. A defensive fallback to ``profile.extra`` is kept
    for a profile parsed by an older loader that still parked ``candidate`` in
    ``extra`` (present-and-well-shaped only).
    """
    keys: set[str] = set(ENV_ALLOWLIST_BASE)
    # WHICH COPY OF THE PROFILE WIDENS THIS DOOR. The committed one whenever a
    # caller has read one; ``None`` there means it could not be read at the
    # bound commit, and then this project widens nothing at all.
    widens = profile if committed is NOT_READ_AT_A_COMMIT else committed
    if widens is None:
        return keys | _permitted_declared_names(declared)
    if widens.live_gate is not None:
        keys.update(widens.live_gate.env.keys())
    if widens.candidate is not None:
        keys.update(widens.candidate.env.keys())
    else:
        candidate = widens.extra.get("candidate")
        if isinstance(candidate, dict):
            cand_env = candidate.get("env")
            if isinstance(cand_env, dict):
                keys.update(str(k) for k in cand_env)
    # THE REVIEW PREVIEW'S VALUES DO NOT COME THROUGH THIS DOOR (13 October
    # 2026). They used to widen it, for a project whose committed profile
    # switches its preview on. They are values the preview ISSUES to the
    # project — the link token among them — so they now travel in a field of
    # their own, ``issued_env``, which :func:`_read_issued_env` checks; a
    # preview name sent here is refused like any other undeclared key.
    # THE NAMES THE PROJECT DECLARED, each one checked before it is permitted.
    declaration = declared_identity(widens)
    return keys | _permitted_declared_names(
        (
            declaration.setting,
            declaration.artifact_setting,
            declaration.asked_with,
            *(str(name) for name in (declared or ())),
        )
    )


def _permitted_declared_names(names: Sequence[str] | None) -> set[str]:
    """Of these project-declared names, the ones this door may be widened onto.

    A name the factory keeps for itself is dropped here with a warning; the
    project is not refused over it, because it is refused the moment it tries
    to USE it, in one plain sentence, by the loop that reads this set.
    """
    permitted: set[str] = set()
    for raw in names or ():
        name = str(raw or "").strip()
        if not name:
            continue
        refusal = declared_setting_refusal(name)
        if refusal is not None:
            logger.warning(
                "deploy-sidecar: a name this project declared is not permitted "
                "as a setting — %s",
                refusal,
            )
            continue
        permitted.add(name)
    return permitted


def _resolve_cwd(repo_path: Path, profile: DeployProfile) -> Path:
    """The subprocess cwd: the target repo root, honouring ``profile.cwd``."""
    if profile.cwd:
        p = Path(profile.cwd)
        return p if p.is_absolute() else repo_path / p
    return repo_path


def _resolve_requested_cwd(
    repo_path: Path, requested: Any
) -> tuple[Path | None, str | None]:
    """LAW 8 — the caller's working directory, honoured only for a candidate tree.

    Returns ``(cwd, error)``: a directory to run in when the request names an
    existing candidate tree; ``(None, None)`` when the value is absent or is
    anything other than a path under the candidate trees directory (ignored,
    as before); ``(None, <plain sentence>)`` when it points under that
    directory but is not an existing directory directly under it.
    """
    if not isinstance(requested, str) or not requested.strip():
        return None, None
    wanted = Path(requested)
    if not wanted.is_absolute():
        wanted = repo_path / wanted
    try:
        trees_root = candidate_trees_root(repo_path).resolve()
        resolved = wanted.resolve()
    except OSError:
        return None, None
    if trees_root not in resolved.parents:
        return None, None
    if not is_candidate_tree_path(repo_path, resolved) or not resolved.is_dir():
        return None, (
            f"working directory {requested!r} is not a candidate tree — the "
            "only working directory the sidecar accepts besides the profile's "
            f"own is an existing directory directly under {trees_root}"
        )
    return resolved, None


def _tail(output: str) -> str:
    """Return the last :data:`OUTPUT_TAIL_CHARS` chars of ``output``."""
    if len(output) <= OUTPUT_TAIL_CHARS:
        return output
    return _TAIL_MARKER + output[-OUTPUT_TAIL_CHARS:]


# ---------------------------------------------------------------------------
# The request-processing core — pure, never raises
# ---------------------------------------------------------------------------


def _allowlisted_env(
    raw_env: Any,
    profile: DeployProfile,
    *,
    declared: Sequence[str] | None = None,
    committed: Any = NOT_READ_AT_A_COMMIT,
) -> tuple[dict[str, str], str | None]:
    """LAW 3 — the caller's env, or one plain sentence saying why not.

    One implementation for every shape ``/run`` carries: the vetted script,
    the live-gate driver. Absent reads as no overlay at all.

    ``declared`` are the setting names the project said its builds need, off
    the request and already checked at the door; they are permitted alongside
    the ones its deploy profile declares.

    ``committed`` is that deploy profile as it is AT THE BOUND COMMIT. When it
    is given it is the only copy consulted — a working-copy line is not a
    declaration on either half of this door (23 September 2026).
    """
    if raw_env is None:
        raw_env = {}
    if not isinstance(raw_env, dict):
        return {}, "'env' must be a JSON object of allowlisted string values"
    permitted_keys = allowed_env_keys(profile, declared=declared, committed=committed)
    env: dict[str, str] = {}
    for key, value in raw_env.items():
        if key not in permitted_keys:
            names = ", ".join(sorted(permitted_keys))
            return {}, (
                f"env key {key!r} is not allowlisted — deny by default. "
                f"Allowed: {names}"
            )
        if not isinstance(value, str):
            return {}, (
                f"env value for {key!r} must be a string, got "
                f"{type(value).__name__}"
            )
        env[key] = value
    return env, None


def _read_issued_env(
    raw: Any, committed: Any
) -> tuple[IssuedPreviewValues | None, str | None]:
    """A request's ``issued_env``, as values the review preview issued.

    ``(values, None)``, ``(None, None)`` when the request carries none, or
    ``(None, <plain sentence>)``. The sentence names the setting and never
    shows a value (13 October 2026; design "Project commands run without the
    factory's credentials", section 1a).

    The checks, where the values are read:

    * every name is one of the review preview's own (:data:`PREVIEW_ENV_KEYS`);
    * the project's committed profile, at the bound commit, switches its
      preview on (``committed``; ``None`` means it could not be read there,
      and then nothing is accepted);
    * the link token has the shape of a freshly made one;
    * the token equals no value this service holds, so a credential of the
      factory's own cannot be passed off as one the preview issued.

    The helper that builds the program's environment checks the last three
    again, against the additions and the overlay too.
    """
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, "'issued_env' must be a JSON object of text values"
    refusal = issued_preview_refusal(raw, parent=os.environ)
    if refusal is not None:
        return None, f"the values sent as issued by the review preview were refused: {refusal}"
    preview = getattr(committed, "preview", None) if committed is not None else None
    if preview is None or not preview.enabled:
        return None, (
            "this request carries values issued by a review preview, and this "
            "project's committed deploy profile does not switch its preview "
            "on, so nothing was started"
        )
    return IssuedPreviewValues(raw), None


def _not_declared_by_the_project(
    name: str,
    *,
    repo: str | None,
    declared: Sequence[str],
    note: str | None = None,
    where: str = "",
) -> str:
    """The one sentence a request gets for a name its project never declared.

    It names the name, says whose project it is, lists what that project does
    declare, says WHERE it was read (which commit), and says where a project
    declares such a thing — so the person reading it can either correct the
    request or add the line to the project and commit it.
    """
    whose = f"{repo}" if repo else "this project"
    known = ", ".join(sorted(declared))
    what_it_declares = (
        f"the names it declares are {known}"
        if known
        else "it declares no setting names at all"
    )
    read_at = f" at {where}" if where else ""
    tail = f" ({note})" if note else ""
    return (
        f"this request asks for a setting called {name!r} to be handed to the "
        f"command, and {whose} does not declare that name{read_at} — "
        f"{what_it_declares}{tail}. A project says what its own builds need in "
        f"its own {DECLARATION_PATH}, under '{LAUNCH_KEY}: {SETTINGS_KEY}:', "
        f"or as one of the identity settings in its deploy/profile.yaml; a "
        f"request never widens that list, and an uncommitted line in a working "
        f"copy is not a declaration. Nothing was started."
    )


#: The project's own two declaration files, in the order they are read.
PROFILE_PATH: str = "deploy/profile.yaml"

#: What is said, in place of a commit, about a copy of a project that has no
#: commits in it at all. A declaration is a committed line, so such a copy
#: declares nothing — and the honest sentence names the copy rather than
#: telling a person to commit two lines to a history that is not there.
_NO_COMMITTED_HISTORY: str = (
    "the copy of this project at {path}, which carries no committed history "
    "at all"
)


def _has_committed_history(repo_path: Path) -> bool:
    """True when this copy of a project has at least one commit in it.

    Asked only when a read at a commit has already failed, to tell "this copy
    has no history" from every other reason a read could not be made. Never
    raises: an unanswerable question is False, and the caller says so plainly.
    """
    from forge.deploy.candidate_tree import git_rev_parse

    try:
        return bool(_run_coroutine(git_rev_parse(repo_path, "HEAD")))
    except Exception:  # noqa: BLE001 — a probe never crashes the door
        return False


def _the_project_at(repo_path: Path, commit: str, file_path: str) -> tuple[
    str | None, bool, str | None
]:
    """One of a project's files as it is AT A COMMIT: ``(text, found, why not)``.

    ``found`` false with no reason means the commit is readable and simply does
    not carry that file — a fact about the project. A reason means the read
    could not be made at all. Never raises: git and a project's own history are
    input here, not code.
    """
    from forge.deploy.candidate_tree import read_file_at_commit

    try:
        answer = _run_coroutine(read_file_at_commit(repo_path, commit, file_path))
    except Exception as exc:  # noqa: BLE001 — a read never crashes the door
        return None, True, f"reading it raised {type(exc).__name__}"
    if answer.refusal:
        return None, True, str(answer.refusal)
    if not answer.found:
        return None, False, None
    return answer.content, True, None


def profile_at_commit(
    repo_path: Path, commit: str | None = None
) -> tuple[DeployProfile | None, str | None]:
    """A project's deploy profile AS IT IS AT A COMMIT, never off the disk.

    Returns ``(profile, why it could not be read)``. Both can be ``None``: a
    repository need not be deployable at all — a fix journey has no deploy
    profile — and one that is not simply declares nothing, which is not a
    fault and has no reason to give.

    THE SAME RULE AS THE SETTINGS FILE'S (23 September 2026, the sixth review).
    The half of the environment door that reads the profile's own ``identity``
    and ``candidate: env:`` names was still handed the profile loaded off the
    working copy, so an uncommitted line there widened which settings a request
    might carry — the very hole the other half had already been closed against.
    A declaration is a committed line in BOTH files now, read at the one commit
    the request is bound to.

    Never raises: a file out of a project this factory did not write is input,
    not code.
    """
    text, found, unreadable = _the_project_at(
        repo_path, str(commit or "").strip() or "HEAD", PROFILE_PATH
    )
    if unreadable is not None:
        return None, unreadable
    if not found or text is None:
        return None, None
    try:
        # The same bounded read the file load does, on text that came out of
        # the history rather than off the disk.
        return parse_deploy_profile(
            yaml.safe_load(text) or {}, source_ref=PROFILE_PATH
        ), None
    except Exception as exc:  # noqa: BLE001 — a project's own file is input
        return None, f"{PROFILE_PATH} there cannot be used: {exc}"


def project_declared_settings(
    repo_path: Path, *, commit: str | None = None
) -> tuple[tuple[str, ...], str | None, str]:
    """The setting names THIS PROJECT declares, a note, and where they were read.

    A DECLARATION IS A COMMITTED LINE, NOT A LINE ON DISK (23 September 2026,
    the fifth review). Both files used to be read as they are in the working
    copy this service was pointed at, so a line nobody had committed — including
    one a build had just written into the very checkout the command was about to
    run out of — counted as a declaration, and a build could widen its own
    environment door. Both are read at a commit now, with git, exactly the way
    the coordinator reads the same file for the same project:

    * ``commit`` is the recorded commit the work starts from, sent on the
      request. Both files are read there and nowhere else;
    * with no commit on the request, the fallback is the COMMITTED HEAD of the
      copy of the project this service has (``git show HEAD:…``) — never the
      working tree.

    A COPY WITH NO COMMITS IN IT DECLARES NOTHING, and says exactly that (23
    September 2026, after the review of the change that brought the rule in). There is no committed line to read in such a copy, so no
    name comes out of either file and every request naming one is refused with
    nothing started. That is the rule working, not a fault, but the sentence a
    person was shown for it was the general one — "correct these two lines and
    commit them" — about a history that is not there. The refusal now names the
    copy and its missing history instead.

    The third element of the answer says which of the two was used, in plain
    words, so the sentence a person reads names it.

    Two places, both the project's own committed files, and nothing else:

    * the ``launch:`` block of its :data:`DECLARATION_PATH` — the names a
      project says its own builds need beyond the factory's list;
    * the setting names its ``deploy/profile.yaml`` declares in its
      ``identity`` block: the setting the identity of what was checked is
      handed to its deploy step in, the setting that artifact is handed back
      in, and the setting its read-only "what are you running" question is
      asked with. The block's other three entries are MARKERS — they name
      lines a step PRINTS, not settings it is given — and a marker is never a
      setting name here, exactly as in :func:`allowed_env_keys`.

    THE SAME READING AS THE ENVIRONMENT DOOR'S, deliberately: these are the
    names :func:`allowed_env_keys` already permits as environment keys, read
    the same way and through the same reader, so the two halves cannot come to
    disagree about what a project said. A profile with no ``identity`` block at
    all — every profile written before that block existed — reads as the
    factory's own two defaults there, which is what that door has always
    permitted, so nothing is widened by this being read here too.

    THIS SERVICE STILL CANNOT SEE THE LEDGER, and does not need to: the
    request carries the build, and the coordinator holds that build's recorded
    starting commit, so it sends it. The copy of the project this service is
    pointed at — resolved by :data:`planning.target_repo_paths` — is where the
    history is read from, and nothing here ever reads that copy's working tree.

    Every name is put through :func:`declared_setting_refusal`, so a project
    that declares one of the names or prefixes the factory keeps for itself
    gets nothing from it: the reserved list wins over any declaration, here as
    everywhere else. A ``launch:`` block with such a name in it is unusable as
    a whole — the shared reader refuses the file rather than quietly keeping
    the rest of it, which is the same answer the coordinator gets from the same
    file, and the honest one: a project whose declaration is wrong has not
    declared anything.

    Returns ``(names, note, where)``. ``note`` is one plain clause when the
    project's settings file is there and could not be used, so a refusal below
    can say that rather than "it does not declare that name"; ``where`` names
    the commit the two files were read at. Never raises: a file out of a
    project this factory did not write is input.
    """
    names: list[str] = []
    note: str | None = None

    wanted = str(commit or "").strip()
    read_at = wanted or "HEAD"
    where = (
        f"the commit this work starts from ({wanted})"
        if wanted
        else "the committed HEAD of the copy of this project this service has"
    )

    content, found, unreadable_because = _the_project_at(
        repo_path, read_at, DECLARATION_PATH
    )
    if unreadable_because is not None and not _has_committed_history(repo_path):
        # THE NO-HISTORY CASE, SAID IN ITS OWN WORDS (23 September 2026, after
        # the review of the change that brought the rule in). A copy of a project with no commits in it cannot have
        # a committed line in it either, so it declares nothing — but the
        # sentence a person got was the general one, which told them to commit
        # two lines to a copy that has nowhere to commit them to. This is a
        # fact about the copy, not about what the project wrote, and it is now
        # said that way in the refusal a request is answered with.
        where = _NO_COMMITTED_HISTORY.format(path=repo_path)
        note = (
            f"a declaration is a committed line and this copy has none, so no "
            f"name was taken from its own {DECLARATION_PATH} or its "
            f"{PROFILE_PATH}"
        )
        logger.warning(
            "deploy-sidecar: no setting names were taken from %s or %s — %s, "
            "so it declares nothing until its declaration is committed",
            DECLARATION_PATH,
            PROFILE_PATH,
            where,
        )
        return (), note, where

    answer = read_declared_launch_settings(
        repo=str(repo_path),
        commit=read_at,
        at=where,
        content=content,
        found=found,
        unreadable_because=unreadable_because,
    )
    if answer.refusal is not None:
        if unreadable_because is not None:
            # THE READ COULD NOT BE MADE AT ALL, which is a fact about the copy
            # and the commit, not about what the project wrote (27 September
            # 2026, the sixth review). The sentence a caller read used to say
            # the project's own settings file "says something this factory
            # cannot use" even when the real reason was that this copy does not
            # carry the commit — and it sent a person to look at a file that is
            # perfectly fine. The reader's own words say which it is, so they
            # are the ones passed on.
            note = (
                f"its own {DECLARATION_PATH} could not be read at {where} — "
                f"{unreadable_because}"
            )
        else:
            note = (
                f"its own {DECLARATION_PATH} at {where} says something this "
                f"factory cannot use, so no name was taken from that file"
            )
        logger.warning(
            "deploy-sidecar: no launch settings were taken from %s at %s — %s",
            DECLARATION_PATH,
            where,
            answer.refusal.splitlines()[0],
        )
    else:
        names.extend(answer.names)

    # AND THE PROFILE'S OWN THREE, read at the same commit and the same way the
    # environment door already reads them. A repository need not be deployable
    # at all — a fix journey has no deploy profile — and one that is not simply
    # declares nothing here.
    profile, profile_unreadable = profile_at_commit(repo_path, read_at)
    if profile_unreadable is not None:
        logger.info(
            "deploy-sidecar: %s could not be read at %s (%s), so this project "
            "declares no identity settings here",
            PROFILE_PATH,
            where,
            profile_unreadable,
        )
    if profile is not None:
        identity = declared_identity(profile)
        names.extend(
            (identity.setting, identity.artifact_setting, identity.asked_with)
        )

    permitted: list[str] = []
    for raw in names:
        name = str(raw or "").strip()
        if not name or name in permitted:
            continue
        refusal = declared_setting_refusal(name)
        if refusal is not None:
            # THE RESERVED LIST WINS OVER ANY DECLARATION. The project is not
            # refused over it here; it is refused the moment a request tries to
            # USE the name, in one plain sentence.
            logger.warning(
                "deploy-sidecar: a name this project declares is not permitted "
                "as a setting — %s",
                refusal,
            )
            continue
        permitted.append(name)
    return tuple(permitted), note, where


#: What a build is called on a request: a bounded token the coordinator writes
#: down and this service only ever compares and hands back. Nothing here knows
#: or cares how a build id is composed.
BUILD_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

#: The one field read off the coordinator's answer about a build.
RECORDED_START_KEY: str = "start_commit"

#: Passed as ``ask`` to say "make one from this service's own settings". A
#: caller that has its own way of asking passes that instead; ``None`` says
#: there is no way to ask at all, which is a refusal and not a shrug.
FROM_THIS_SERVICES_SETTINGS: Any = object()


def _same_commit(recorded: str, presented: str) -> bool:
    """Do these two spellings name the same commit?

    The same text, or one a prefix of the other and at least seven characters
    long — the way every other part of this estate compares an abbreviated
    commit with a full one. Nothing shorter is accepted as a match, because a
    very short prefix names many commits and this comparison is a gate.
    """
    first = str(recorded or "").strip().lower()
    second = str(presented or "").strip().lower()
    if not first or not second:
        return False
    if first == second:
        return True
    shorter, longer = (first, second) if len(first) <= len(second) else (second, first)
    return len(shorter) >= 7 and longer.startswith(shorter)


def _bound_commit(
    payload: Any,
    *,
    ask: Any = FROM_THIS_SERVICES_SETTINGS,
    reads_declaration: bool = False,
) -> tuple[str | None, str | None, str]:
    """The commit this request's declarations are read at, or why none is.

    Returns ``(commit, refusal, how it was bound)``. ``commit`` ``None`` with
    no refusal means the committed HEAD of the copy of the project this
    service has — never its working tree.

    ``reads_declaration`` is the caller saying "this route reads the project's
    declared names whatever the request's own fields say" — the deploy block's
    two setting names are read that way, and so is a setting name on the
    request that only the project's own declaration can permit. A request that
    carries ``launch_settings`` or ``memory_project`` is asking for a
    declaration to be read by its own fields and needs no such flag.

    THE COMMIT IS BOUND TO THE RECORD, NOT TAKEN FROM THE REQUEST (27
    September 2026, the sixth review, Codex's requirement of the 23rd). Until
    now the commit a project's two declaration files were read at was whatever
    the request said, and the fallback with no commit on it was committed HEAD.
    Reading a committed line rather than a working-copy one closed the larger
    hole, but it left a smaller one of exactly the same shape: **a request
    chose its own authority**. Whoever could send a request could name a
    commit at which the project declared a setting it does not declare now,
    and the door opened on that commit's say-so.

    This service cannot see the ledger and never will, so it cannot look the
    answer up. What it can do is refuse to take the answer from the thing
    being checked. So:

    * a request that names a commit must say WHICH BUILD it is for, and the
      pair — that build, that commit — is confirmed with the coordinator's own
      read-only answer before anything is read. The commit that is then read
      at is the one the COORDINATOR named, not the one on the request;
    * a request that names a build and no commit is bound to whatever the
      coordinator has recorded for that build, which is the same binding
      arrived at from the other end;
    * with no way to ask the coordinator, a request that names a BUILD — with
      or without a commit — is REFUSED. That is deliberate and it is the same
      cost the executor's ownership route already accepts: the alternative is
      a request letting itself in, which is the hole being closed;
    * and a build the coordinator IS asked about and says nothing about is
      refused for the same reason, rather than falling to this copy's
      committed HEAD (23 September 2026, the ninth review);
    * a request that names neither — a by-hand run — reads at the committed
      HEAD of this copy, and the sentence it is answered with says so.

    AND A BY-HAND RUN SAYS IT IS ONE (23 September 2026, the eighth review).
    Until now "no build and no commit" was the SILENT default, so a factory
    request whose coordinator stamp had been dropped was not refused: it was
    served, quietly, at whatever the committed HEAD of this copy happened to
    be. A dropped stamp is exactly the mistake this whole binding exists to
    catch, so it may not be the quiet path. A request that asks for this
    project's own declarations to be read and names neither a build nor a
    commit is served ONLY when it says ``by_hand: true`` — an explicit claim,
    said back in the sentence. Without it, refused in plain words.

    AND SO DOES A REQUEST THAT ASKS THE PROJECT TO WIDEN ITS ENVIRONMENT DOOR
    (23 September 2026, the ninth review). The other half of that door was
    still unbound: a request carrying a setting name that only the project's
    own committed declaration can permit is asking for that declaration to be
    read, exactly as one carrying ``launch_settings`` is, but it was not
    counted as asking, so it was served with no build and no claim. The route
    that reads names off the request tells this helper so, through
    ``reads_declaration``.

    A request that asks for NOTHING declared — no ``launch_settings``, no
    ``memory_project``, no setting name beyond the factory's own list, and a
    route that does not read the deploy block's own setting names — needs no
    binding at all and is untouched by this: it is served with the factory's
    own named list and nothing else, exactly as every caller written before
    these fields asks for. That is most of the planning routes, and refusing
    them would be refusing work that never asked a project what it declares.

    THE STAMP IS A LABEL; BINDING IS WHAT HAPPENS WHEN A DECLARATION IS READ
    (23 September 2026, the tenth review). Every request the factory makes
    says whose work it is — the build it is for, and the commit that build
    was recorded as starting from — because a request wearing a person's
    label gets a person's handling, and the factory is not a person. That
    label is worth having on a request that asks for nothing declared too: it
    is how a log says which build ran a command. But a label is not a
    question, and this helper asks the coordinator ONLY when the answer is
    going to be used. So a request that asks for nothing declared is bound to
    nothing and the coordinator is not asked, whatever stamp the request
    carries; the stamp travels on and is refused nowhere. Before this, a
    stamped request that asked for nothing declared was dragged into the
    binding path and could be refused over a record it was never going to
    read anything at — measured on the merge word's own command, which names
    neither a memory nor a setting.

    Never raises: a request is input, and a coordinator that cannot be reached
    is an unanswered question, never an answer.
    """
    if not isinstance(payload, dict):
        return None, None, "by hand"

    # WHAT IS BEING ASKED FOR, BEFORE ANYTHING IS ASKED OF ANYBODY. A request
    # that reads none of this project's own declarations has nothing to bind:
    # there is no commit anything is read at, so there is no record to check
    # one against and no question for the coordinator.
    asks_for_a_declaration = bool(reads_declaration) or (
        payload.get("launch_settings") is not None
        or payload.get("memory_project") is not None
    )

    raw_commit = payload.get("declared_at")
    presented: str | None = None
    if raw_commit is not None:
        shape = _ref_error(raw_commit, what="declared_at")
        if shape is not None:
            return None, shape, ""
        presented = str(raw_commit).strip()

    raw_build = payload.get("build")
    build = ""
    if raw_build is not None:
        build = str(raw_build).strip() if isinstance(raw_build, str) else ""
        if not build or not BUILD_ID_PATTERN.match(build):
            return None, (
                "'build', when present, is the build this request is for, as "
                "the coordinator writes it down: letters, digits, dots, "
                "dashes, colons and underscores, at most 128 of them; got "
                f"{raw_build!r}"
            ), ""

    if not asks_for_a_declaration:
        # THE STAMP IS STILL A LABEL, so its shape is checked above even when
        # nothing is bound: rubbish in 'build' or 'declared_at' is refused as
        # it always was, and a well-formed pair is said back so a log can say
        # which build ran a command that read none of the project's own
        # declarations (the second review of 23 September 2026).
        label = f" (build {build})" if build else ""
        return None, None, (
            "nothing declared was asked for, so no commit was bound" + label
        )

    if presented is None and not build:
        # NOTHING NAMES A BUILD, so there is no record to bind to — and this
        # request does ask for a declaration to be read, or it would have been
        # answered above.
        if payload.get("by_hand") is True:
            # AN EXPLICIT CLAIM, said back in the sentence.
            return None, None, "by hand, at this copy's committed HEAD"
        return None, (
            "this request asks for this project's own declarations to be "
            "read, and it names neither the build it is for nor a commit. A "
            "factory request always carries its build — the coordinator "
            "stamps it — and a person running one by hand says so, by "
            "sending 'by_hand': true, which reads at this copy's committed "
            "HEAD. Neither was said, so nothing was read and nothing was "
            "started."
        ), ""

    if presented is not None and not build:
        return None, (
            f"this request asks for {repr(presented)} to be the commit this "
            "project's declarations are read at, and it does not say which "
            "build it is for. A request cannot establish its own authority: "
            "the commit a build starts from is the coordinator's record, and "
            "the only way this helper can check one is to ask the coordinator "
            "about the build it belongs to. Nothing was read and nothing was "
            "started."
        ), ""

    asker = coordinator_recorded_build() if ask is FROM_THIS_SERVICES_SETTINGS else ask
    if not callable(asker):
        if presented is None:
            # A BUILD WITH NOBODY TO ASK IS A REFUSAL, NOT A FALL TO HEAD (23
            # September 2026, the eighth review). This used to read at this
            # copy's committed HEAD, so a request that named a build this
            # helper could not confirm anything about was served anyway, at a
            # commit nobody recorded. The executor's ownership route already
            # accepts this cost and this takes it too: a build's declarations
            # are read at the commit the RECORD names, or they are not read.
            return None, (
                f"this request says it is for build {build}, and this helper "
                "has no way to ask the coordinator what commit that build was "
                "recorded as starting from, so the build could not be "
                "confirmed. It was not read at this copy's committed HEAD "
                "instead: a build's declarations are read at the commit the "
                "record names, and there is no record here to name one. "
                "Nothing was read and nothing was started. (The coordinator's "
                f"read-only answer is named by the setting "
                f"{COORDINATOR_OWNER_ENV}.)"
            ), ""
        return None, (
            f"this request asks for {repr(presented)} to be the commit build "
            f"{build} has its declarations read at, and this helper has no way "
            "to ask the coordinator what commit that build was recorded as "
            "starting from. A request cannot establish its own authority, so "
            "the commit on it was not used and nothing was read at it. "
            f"Nothing was started. (The coordinator's read-only answer is "
            f"named by the setting {COORDINATOR_OWNER_ENV}.)"
        ), ""

    try:
        answer = asker(build)
    except Exception as exc:  # noqa: BLE001 — a refusal, never a crash
        logger.warning(
            "deploy-sidecar: the coordinator could not be asked what build %s "
            "starts from (%s: %s)",
            build,
            type(exc).__name__,
            exc,
        )
        answer = None

    recorded = ""
    said_build = ""
    if isinstance(answer, Mapping):
        recorded = str(answer.get(RECORDED_START_KEY) or "").strip()
        said_build = str(answer.get("build") or "").strip()

    if said_build and said_build != build:
        return None, (
            f"this request says it is for build {build}, and the coordinator "
            f"answered about build {said_build} instead, so the two could not "
            "be confirmed as the same build. Nothing was read and nothing was "
            "started."
        ), ""

    if not recorded:
        if presented is None:
            # AND A BUILD THE COORDINATOR SAYS NOTHING ABOUT IS REFUSED TOO
            # (23 September 2026, the ninth review). This was the last quiet
            # way in: asking the coordinator and being told nothing fell
            # through to this copy's committed HEAD, with a log line for its
            # only trace. That is the shape a wrong or stale build takes
            # wherever the coordinator's route IS set, which is every place
            # this runs in earnest — so the weaker case (nobody to ask) was
            # refused above while the case that actually occurs was served.
            # Both are the same question with the same answer: a build's
            # declarations are read at the commit the record names, or they
            # are not read.
            return None, (
                f"this request says it is for build {build}, and the "
                "coordinator did not say what commit it recorded that build "
                "as starting from, so the build could not be confirmed. It "
                "was not read at this copy's committed HEAD instead: a "
                "build's declarations are read at the commit the record "
                "names, and no record here names one. Nothing was read and "
                "nothing was started. (Somebody running this by hand says so "
                "instead, by sending 'by_hand': true and no build.)"
            ), ""
        return None, (
            f"this request asks for {repr(presented)} to be the commit build "
            f"{build} has its declarations read at, and the coordinator did "
            "not say what commit it recorded that build as starting from. A "
            "request cannot establish its own authority, so nothing was read "
            "at that commit and nothing was started."
        ), ""

    if presented is not None and not _same_commit(recorded, presented):
        return None, (
            f"this request asks for this project's declarations to be read at "
            f"the commit {presented}, and the coordinator says build {build} "
            f"was recorded as starting from {recorded}. Those are different "
            "commits, and a request does not choose the commit its own "
            f"declarations are read at. Nothing was read at {presented} and "
            "nothing was started."
        ), ""

    # THE COORDINATOR'S OWN SPELLING IS THE ONE READ AT, even when the request
    # presented a matching abbreviation of it: the record is the authority all
    # the way down to which characters are used.
    return recorded, None, (
        f"the commit the coordinator recorded build {build} as starting from"
    )


def _launch_fields(
    payload: Any,
    *,
    repo_path: Path,
    repo: str | None = None,
    ask: Any = FROM_THIS_SERVICES_SETTINGS,
    reads_declaration: bool = False,
) -> tuple[str | None, tuple[str, ...], str | None, str | None]:
    """``(memory name, declared setting names, refusal, the bound commit)``.

    Both are optional and both are the coordinator's own facts, read off the
    ledger for the build this request is for and sent with it: which memory the
    command reads and writes, and the NAMES the project declared its builds
    need. A request that carries neither runs the command with the factory's
    own named list and memory explicitly off, which is what every caller
    written before these fields existed asks for.

    They are checked here for the same reason every other field is: this
    service starts processes, and a request is input. The shapes are the ones
    the rest of the estate uses — a memory name is letters, digits and
    underscores; a setting name is a setting name and never one the factory
    keeps for itself.

    THE REQUEST DOES NOT WIDEN THE DOOR (23 September 2026). Until now a name
    of the right shape that was not one the factory keeps for itself was
    admitted on the request's say-so alone, which meant whoever could send a
    request could hand a build any setting this service's own process happens
    to hold. The environment door is the PROJECT'S to widen: a name presented
    here is permitted only if the project this request names declares it, in
    its own committed files, read by :func:`project_declared_settings`. A name
    it does not declare is refused in plain words and nothing is started.

    AND THE DECLARATION IS READ AT A COMMIT (23 September 2026). ``declared_at``
    is the recorded commit the work starts from, which the coordinator holds
    and sends; the two files are read THERE. Without it the fallback is the
    committed HEAD of the copy of the project this service has, never its
    working tree — so a line a build writes into the checkout it is about to
    run out of is not a declaration, and cannot widen its own door. Which of
    the two was used is named in the sentence either way.

    AND THAT COMMIT IS BOUND TO THE RECORD (23 September 2026). Which commit
    is read at is settled by :func:`_bound_commit`, against the coordinator's
    own read-only answer for the build this request names — never by the
    request. The fourth answer is that commit, so the OTHER half of the same
    door, :func:`allowed_env_keys`, reads the project's profile at exactly the
    same place rather than off the working copy.

    AND A REQUEST THAT ASKS FOR ONE SAYS WHOSE IT IS (23 September 2026, the
    eighth review). ``reads_declaration`` is passed by a route that reads the
    project's declared names whatever fields the request carries — the deploy
    block's two setting names, and a setting name on the request that only
    this project's own declaration can permit (the ninth review) — so such a
    request is bound like one carrying ``launch_settings``. A request that
    asks for nothing declared is bound to nothing and served as it always was.
    """
    if not isinstance(payload, dict):
        return None, (), None, None
    declared_at, bind_refusal, how = _bound_commit(
        payload, ask=ask, reads_declaration=reads_declaration
    )
    if bind_refusal is not None:
        return None, (), bind_refusal, None
    raw_name = payload.get("memory_project")
    name: str | None = None
    if raw_name is not None:
        if not isinstance(raw_name, str) or not NAME_PATTERN.fullmatch(raw_name.strip()):
            return None, (), (
                "'memory_project', when present, is the memory name this work "
                "belongs to: letters, digits and underscores; got "
                f"{raw_name!r}"
            ), None
        name = raw_name.strip()
    raw_settings = payload.get("launch_settings")
    names: list[str] = []
    if raw_settings is not None:
        if isinstance(raw_settings, str) or not isinstance(raw_settings, (list, tuple)):
            return None, (), (
                "'launch_settings', when present, is the list of setting NAMES "
                "the project declared its builds need; got "
                f"{type(raw_settings).__name__}"
            ), None
        declared, note, where = project_declared_settings(
            repo_path, commit=declared_at
        )
        for entry in raw_settings:
            refusal = declared_setting_refusal(entry)
            if refusal is not None:
                return None, (), f"'launch_settings' cannot be used: {refusal}", None
            wanted = str(entry).strip()
            if wanted not in declared:
                return None, (), _not_declared_by_the_project(
                    wanted, repo=repo, declared=declared, note=note, where=where
                ), None
            names.append(wanted)
        if names:
            # THE ACCEPTANCE SAYS WHERE IT READ THEM TOO, so a person reading
            # the log never has to guess which commit a name was admitted from,
            # or on whose word that commit was chosen.
            logger.info(
                "deploy-sidecar: %s declares %s at %s (%s), so this request may "
                "hand them to the command",
                repo or str(repo_path),
                ", ".join(names),
                where,
                how,
            )
    return name, tuple(names), None, declared_at


def _text_list(
    value: Any, *, field: str, max_items: int, max_chars: int
) -> tuple[list[str], str | None]:
    """Read a list of plain-text tokens; return ``(tokens, error)``.

    Absent reads as an empty list. Anything that is not a bounded list of
    text is a refusal in one sentence, checked before a process starts.
    """
    if value is None:
        return [], None
    if not isinstance(value, list):
        return [], f"'{field}' must be a list of text values"
    if len(value) > max_items:
        return [], (
            f"'{field}' may carry at most {max_items} values; got {len(value)}"
        )
    tokens: list[str] = []
    for entry in value:
        if not isinstance(entry, str):
            return [], (
                f"every entry in '{field}' must be written as text; got "
                f"{type(entry).__name__}"
            )
        if len(entry) > max_chars:
            return [], (
                f"a value in '{field}' may be at most {max_chars} characters "
                f"long; one is {len(entry)}"
            )
        tokens.append(entry)
    return tokens, None


def declared_test_command(
    repo_path: "Path | str",
    *,
    module_candidates: Sequence[str] = TOOLCHAIN_MODULE_CANDIDATES,
) -> tuple[str | None, int | None, str | None]:
    """The repository's own declared test command, read where it lives.

    Returns ``(command, timeout_seconds, error)``. Delegates to guardkit's OWN
    ``toolchain_declaration.load_toolchain_declaration`` — the loader that
    owns the schema — so this service never forms a second opinion about what
    a repository declared. ``error`` is one plain sentence when guardkit is
    not importable here, when the repository declares no toolchain, or when it
    declares one with no ``test:`` command; the caller turns that into a
    refusal and the gates reader turns the refusal into UNKNOWN, which is red.
    Never raises.
    """
    for candidate in module_candidates:
        # The imported module is only ever the base of an attribute (the
        # launch guard holds every module object to that, 14 October 2026).
        try:
            import_module(candidate)
        except (ImportError, ModuleNotFoundError, ValueError):
            continue
        try:
            declaration = import_module(candidate).load_toolchain_declaration(
                Path(repo_path)
            )
        except Exception as exc:  # noqa: BLE001 — a loader defect is not a pass
            return None, None, (
                f"{repo_path}/.guardkit/config.yaml could not be read: "
                f"{type(exc).__name__}: {exc}"
            )
        if declaration is None:
            return None, None, (
                f"{repo_path}/.guardkit/config.yaml declares no toolchain, so "
                "there is no declared test command to run"
            )
        command = getattr(declaration, "test", None)
        if not command:
            return None, None, (
                f"{repo_path}/.guardkit/config.yaml declares a toolchain but "
                "no `test:` command, so there is no verdict-bearing gate to run"
            )
        timeout = getattr(declaration, "test_timeout", None)
        return (
            str(command),
            int(timeout) if isinstance(timeout, int) and timeout > 0 else None,
            None,
        )
    return None, None, (
        "guardkit's toolchain declaration loader is not importable in this "
        f"service (tried {', '.join(module_candidates)}), so "
        f"{repo_path}'s declared test command cannot be read"
    )


def _declared_toolchain_here(
    repo_path: "Path | str",
    *,
    module_candidates: Sequence[str] | None = None,
) -> tuple[Any | None, str | None]:
    """The repository's whole ``toolchain`` declaration, read by GuardKit's
    own loader where it lives; ``(declaration, None)`` or ``(None, why)``."""
    module_candidates = (
        TOOLCHAIN_MODULE_CANDIDATES if module_candidates is None else module_candidates
    )
    for candidate in module_candidates:
        try:
            import_module(candidate)
        except (ImportError, ModuleNotFoundError, ValueError):
            continue
        try:
            declaration = import_module(candidate).load_toolchain_declaration(
                Path(repo_path)
            )
        except Exception as exc:  # noqa: BLE001 — a loader defect is not a pass
            return None, (
                f"{repo_path}/.guardkit/config.yaml could not be read: "
                f"{type(exc).__name__}: {exc}"
            )
        if declaration is None:
            return None, f"{repo_path}/.guardkit/config.yaml declares no toolchain"
        return declaration, None
    return None, (
        "guardkit's toolchain declaration loader is not importable in this "
        f"service (tried {', '.join(module_candidates)})"
    )


def _process_declared_full_check(
    *,
    cwd: str,
    repo_path: Path,
    command_runner: "MergeRunner",
    memory_project: str | None,
    launch_settings: Sequence[str] | None,
) -> tuple[int, dict[str, Any]]:
    """The project's whole declared check, run here (1 November 2026).

    The same full check the join runs: the root command plus every declared
    component and part, found in the journey's worktree ``cwd`` by GuardKit's
    own reader, each run in its own folder with its own install first and its
    own declared limit (:mod:`forge.full_check`). The declaration is read from
    the repository's own clone, never from the worktree, as for the root
    command. Answers 200 with ``exit_code`` 0 (passed) or 1 (failed), or with
    ``could_not_run`` and no exit code when any part could not run.
    """
    from forge.full_check import (
        RanOutput,
        TimedOut,
        full_check_parts_of,
        run_full_check,
    )

    declaration, error = _declared_toolchain_here(repo_path)
    if error or declaration is None:
        return 200, {"cwd": cwd, "exit_code": None, "could_not_run": error}
    parts = full_check_parts_of(
        declaration, cwd, module_candidates=TOOLCHAIN_MODULE_CANDIDATES
    )
    if parts is None:
        return 200, {
            "cwd": cwd,
            "exit_code": None,
            "could_not_run": (
                "GuardKit's own reader of the full check "
                "(toolchain_declaration.full_check_parts, with its "
                "declared_no_tests_ran and ran_marker_problem) is not "
                "available here"
            ),
        }

    # THE CHECKOUT IS THE JOURNEY'S WORKTREE (Codex's check, 31 October
    # 2026): every part runs in its own folder, and the worktree it sits in is
    # the checkout the command belongs to, as on the coordinator's side.
    worktree = cwd

    def run(*, command: str, cwd: Any, timeout_seconds: int) -> tuple[int | None, str]:
        timeout = min(float(timeout_seconds), MERGE_TIMEOUT_MAX)
        try:
            ran = command_runner(
                argv=["/bin/sh", "-c", command],
                cwd=str(cwd),
                timeout=timeout,
                what="the declared check",
                memory_project=memory_project,
                launch_settings=launch_settings,
                repository=worktree,
            )
            exit_code, stdout, stderr = ran
        except Exception as exc:  # noqa: BLE001 — never raise past the boundary
            return None, f"it raised {type(exc).__name__}: {exc}"
        if _a_program_that_did_not_finish(ran) is not None:
            return None, f"`{command}` could not be started or did not finish: {stderr}"
        if exit_code == MERGE_TIMEOUT_EXIT_CODE:
            return None, TimedOut(
                f"`{command}` did not finish within {timeout:g}s in {cwd}"
            )
        tail = (str(stderr or "") or str(stdout or "")).strip().splitlines()
        # The whole output is kept, as GuardKit's join reads it, so the
        # part's declared "no tests ran" text is looked for in the same text
        # (31 October 2026).
        return exit_code, RanOutput(
            f"`{command}` exited {exit_code} in {cwd}"
            + (f" — last line: {tail[-1]}" if tail else ""),
            output=str(stdout or "") + "\n" + str(stderr or ""),
        )

    logger.info(
        "forge-deploy-sidecar: running the declared full check (%d part(s)) in %s",
        len(parts),
        cwd,
    )
    check = run_full_check(parts, tree=cwd, run=run)
    if check.exit_code is None:
        return 200, {
            "cwd": cwd,
            "exit_code": None,
            "could_not_run": check.detail,
            "parts": list(check.parts),
        }
    return 200, {
        "cwd": cwd,
        "exit_code": check.exit_code,
        "stdout": "\n".join(
            f"{p['label']}: {p['status']} — {p['detail']}" for p in check.parts
        ),
        "stderr_tail": "",
        "parts": list(check.parts),
    }


def _bounded_timeout(value: Any, *, default: float, ceiling: float) -> tuple[
    float, list[dict[str, str]], str | None
]:
    """The wall this run gets: the caller's, clamped, never refused for length.

    Ruled 2026-09-07 21:05Z on the leg route and applied here for the same
    reason: a stage wall wider than a route's ceiling should run at the
    ceiling with a warning on the result, not fail a run that could have
    happened. A wall that is not a positive number is still a refusal, because
    that is a mistake in the caller rather than an ambitious budget.
    """
    if value is None:
        return default, [], None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return default, [], "'timeout_seconds' must be a positive number"
    timeout = float(value)
    if timeout <= ceiling:
        return timeout, [], None
    return ceiling, [
        {
            "code": "timeout_clamped",
            "message": (
                f"this run was asked for up to {timeout:g} seconds, which is "
                f"longer than the longest wall this route allows, so it was "
                f"given {ceiling:g} seconds instead"
            ),
        }
    ], None


def process_live_gate_run(
    payload: dict[str, Any],
    *,
    repo_path: Path,
    profile: DeployProfile,
    extra_env: dict[str, str],
    command_runner: MergeRunner,
    memory_project: str | None = None,
    launch_settings: Sequence[str] | None = None,
    issued: IssuedPreviewValues | None = None,
) -> tuple[int, dict[str, Any]]:
    """``/run`` carrying the repository's own live-gate driver (rule 85).

    The candidate stands up inside the sandbox and its port is on the
    sandbox's own loopback, so the driver that checks it has to run in there
    too. The driver is the profile's ``live_gate.driver`` and nothing else:
    the request must send that exact argument list, and any other program is
    refused. The flags the caller adds (``--feature``, ``--target``,
    ``--gates``) ride in ``args``.

    The answer carries ``stdout`` whole (up to the merge route's cap) rather
    than a combined tail, because the driver prints its results envelope
    there and the caller reads the verdict out of it.

    WHAT THE DRIVER IS LAUNCHED WITH (threaded 22 September 2026). This route
    called the filtered runner with neither the memory name nor the project's
    declared setting names, so a project's own declarations were stripped on
    the way through: a driver that needs a toolchain setting the project
    declared did not get it, and a driver that launches the build system got
    memory OFF. Both now come off the request, which the coordinator fills
    from the ledger for the build the check belongs to. A request that
    carries neither is exactly what it was.
    """
    spec = profile.live_gate
    if spec is None:
        return 400, {
            "error": (
                "this repository's deploy/profile.yaml declares no live_gate "
                "driver, so there is no gate for the sidecar to run"
            )
        }
    driver, error = _text_list(
        payload.get("driver"),
        field="driver",
        max_items=DRIVER_MAX_ARGS,
        max_chars=DRIVER_MAX_ARG_CHARS,
    )
    if error:
        return 400, {"error": error}
    declared = [token for token in spec.driver]
    if driver != declared:
        return 400, {
            "error": (
                "the live-gate driver must be the one this repository's "
                f"deploy/profile.yaml declares ({' '.join(declared)}); it was "
                f"asked to run {' '.join(driver) if driver else '(nothing)'}"
            )
        }
    args, error = _text_list(
        payload.get("args"),
        field="args",
        max_items=DRIVER_MAX_ARGS,
        max_chars=DRIVER_MAX_ARG_CHARS,
    )
    if error:
        return 400, {"error": error}
    timeout, warnings, error = _bounded_timeout(
        payload.get("timeout_seconds"),
        default=float(spec.timeout_seconds),
        ceiling=MERGE_TIMEOUT_MAX,
    )
    if error:
        return 400, {"error": error}

    cwd = _resolve_cwd(repo_path, profile)
    candidate_cwd, cwd_error = _resolve_requested_cwd(repo_path, payload.get("cwd"))
    if cwd_error is not None:
        return 400, {"error": cwd_error}
    if candidate_cwd is not None:
        cwd = candidate_cwd

    argv = [*driver, *args]
    logger.info(
        "forge-deploy-sidecar: running the live-gate driver %s in %s (up to "
        "%g seconds)",
        " ".join(argv),
        cwd,
        timeout,
    )
    # THE VALUES THE REVIEW PREVIEW ISSUED, for its recorded journey (13
    # October 2026): handed on as a keyword of their own, and only when there
    # are some, so a runner written before them is called exactly as before.
    issued_kwargs: dict[str, Any] = {"issued": issued} if issued is not None else {}
    try:
        ran = command_runner(
            argv=argv,
            cwd=str(cwd),
            timeout=timeout,
            what="the live-gate driver",
            extra_env=extra_env or None,
            memory_project=memory_project,
            launch_settings=launch_settings,
            # The checkout the driver belongs to, so its private home is
            # made in that checkout's own git directory and nowhere above.
            repository=str(repo_path),
            # NAMED EXCEPTION (31 October 2026): the live gate is factory
            # tooling the project's script calls, and it imports GuardKit's
            # live_gate library, which lives only in the factory's Python.
            keep_factory_python=True,
            **issued_kwargs,
        )
        exit_code, stdout, stderr = ran
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {
            "error": f"sidecar execution error: {type(exc).__name__}: {exc}",
            "exit_code": 1,
            "stdout": "",
            "stderr_tail": "",
        }
    ended = _a_program_that_did_not_finish(ran)
    if ended is not None:
        return ended
    return 200, {
        "exit_code": exit_code,
        "stdout": _tail_chars(stdout, MERGE_STDOUT_CHARS),
        "stderr_tail": _tail_chars(stderr, MERGE_STDERR_TAIL_CHARS),
        "timed_out": exit_code == MERGE_TIMEOUT_EXIT_CODE,
        "cwd": str(cwd),
        "warnings": warnings,
    }


def process_declared_test_run(
    payload: dict[str, Any],
    *,
    repo_path: Path,
    command_runner: MergeRunner,
    memory_project: str | None = None,
    launch_settings: Sequence[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """``/run`` carrying the repository's own declared test command (rule 88).

    The merge-ready gates reader runs the command the repository declares in
    ``.guardkit/config.yaml`` in the fix journey's worktree, and for a
    repository with a sandbox neither that file nor that worktree exists on
    the host. So it runs here. The command is read from the repository's own
    declaration by guardkit's own loader and the request must send that exact
    command; anything else is refused. The working directory must be one of
    this repository's own journey worktrees.

    A declaration is a *command line* (``uv run --frozen pytest -q``), which
    is what the repository owner wrote and what guardkit's own executor runs,
    so it is handed to ``/bin/sh -c`` — the same shape the in-container reader
    uses. What may reach that shell is the repository's own checked-in text
    and nothing a caller composed.

    WHAT THE COMMAND IS LAUNCHED WITH (threaded 22 September 2026). This route
    called the filtered runner with neither the memory name nor the project's
    declared setting names, so a project's own declarations were stripped on
    the way through — the command that most needs them, since it is the
    project's own test command, got the factory's list alone. Both now come
    off the request, which the coordinator fills from the ledger for the build
    whose gates are being read. A request that carries neither is exactly what
    it was.
    """
    error = _worktree_path_error(repo_path, payload.get("cwd"), what="cwd")
    if error:
        return 400, {"error": error}
    cwd = os.path.normpath(os.path.abspath(str(payload["cwd"])))
    if not os.path.isdir(cwd):
        return 400, {
            "error": (
                f"the working directory {cwd} is not there, so there is "
                "nowhere to run the declared test command"
            )
        }
    if payload.get("full_check") is True:
        return _process_declared_full_check(
            cwd=cwd,
            repo_path=repo_path,
            command_runner=command_runner,
            memory_project=memory_project,
            launch_settings=launch_settings,
        )
    declared, declared_timeout, error = declared_test_command(repo_path)
    if error or declared is None:
        return 400, {"error": error}
    asked = payload.get("declared_test")
    if not isinstance(asked, str) or asked != declared:
        return 400, {
            "error": (
                "the test command must be the one this repository declares in "
                f".guardkit/config.yaml ({declared!r}); it was asked to run "
                f"{asked!r}"
            )
        }
    timeout, warnings, error = _bounded_timeout(
        payload.get("timeout_seconds"),
        default=float(declared_timeout or 300),
        ceiling=MERGE_TIMEOUT_MAX,
    )
    if error:
        return 400, {"error": error}

    logger.info(
        "forge-deploy-sidecar: running the declared test command %r in %s "
        "(up to %g seconds)",
        declared,
        cwd,
        timeout,
    )
    try:
        ran = command_runner(
            argv=["/bin/sh", "-c", declared],
            cwd=cwd,
            timeout=timeout,
            what="the declared test command",
            memory_project=memory_project,
            launch_settings=launch_settings,
            repository=str(repo_path),
        )
        exit_code, stdout, stderr = ran
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {
            "error": f"sidecar execution error: {type(exc).__name__}: {exc}",
            "exit_code": 1,
            "stdout": "",
            "stderr_tail": "",
        }
    ended = _a_program_that_did_not_finish(ran)
    if ended is not None:
        return ended
    return 200, {
        "exit_code": exit_code,
        "stdout": _tail_chars(stdout, MERGE_STDOUT_CHARS),
        "stderr_tail": _tail_chars(stderr, MERGE_STDERR_TAIL_CHARS),
        "timed_out": exit_code == MERGE_TIMEOUT_EXIT_CODE,
        "cwd": cwd,
        "command": declared,
        "warnings": warnings,
    }


def _selection_file(
    repo_path: Path, commit: str, name: str
) -> tuple[str | None, str | None]:
    """Read an ordinary committed source file, distinguishing absence from errors."""
    answer = read_file_at_commit_sync(repo_path, commit, name, raw=True)
    if answer.refusal:
        return None, answer.refusal
    if not answer.found or not answer.ordinary or answer.content is None:
        return None, f"{name} is not an ordinary file at {commit}"
    return answer.content, None


def _same_selection_wire(left: object, right: object) -> bool:
    try:
        return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
            right, sort_keys=True, allow_nan=False
        )
    except (TypeError, ValueError):
        return False


def _same_archive_source(
    repo_path: Path, archive: Path, commit: str, name: str
) -> str | None:
    """A directly named executable source must equal the checked Git blob."""
    relative = Path(name)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        return f"executable source {name!r} is outside the selected archive"
    actual = archive / relative
    try:
        if actual.resolve() != actual or not actual.is_file():
            return f"executable source {name!r} is missing or links elsewhere"
        expected, refusal = _selection_file(repo_path, commit, relative.as_posix())
        if refusal:
            return refusal
        if actual.read_bytes() != expected.encode("utf-8"):
            return f"executable source {name!r} differs from the joined commit"
    except OSError as exc:
        return f"executable source {name!r} cannot be checked: {exc}"
    return None


def _driver_archive_sources(
    repo_path: Path, archive: Path, commit: str, argv: Sequence[str]
) -> tuple[list[str], str | None]:
    """Find directly named committed files, not directories or generated outputs.

    Absolute runtime and data paths outside the project are ordinary argv.
    Registered-clone paths cannot substitute for the selected archive.
    Inline commands remain bound by the exact committed driver declaration.
    Only exact Git entries are checked here; indirect sources reached through
    linked directories retain the existing sandbox-trust limit.
    """
    sources: list[str] = []
    for token in argv:
        if token.startswith("-"):
            _option, equals, token = token.partition("=")
            if not equals:
                continue
        path = Path(token)
        if path.is_absolute():
            if path.is_relative_to(archive):
                token = path.relative_to(archive).as_posix()
                path = Path(token)
            else:
                try:
                    outside = path.resolve()
                except (OSError, RuntimeError) as exc:
                    return [], f"the live driver path cannot be checked: {exc}"
                if outside.is_relative_to(repo_path):
                    return [], "the live driver names a source outside the candidate archive"
                continue
        if ".." in path.parts:
            return [], "the live driver names a source outside the candidate archive"
        if not token or token in (".", ".."):
            continue
        answer = read_file_at_commit_sync(repo_path, commit, path.as_posix(), raw=True)
        if answer.refusal:
            return [], answer.refusal
        if answer.mode in ("100644", "100755", "120000"):
            sources.append(token)
    return sources, None


def _first_profile_precheck(
    payload: dict[str, Any], repo_path: Path, *, inside_sandbox: bool
) -> tuple[DeployProfile | None, Mapping[str, Any] | None, str | None]:
    """Confirm the exact selection before any profile becomes executable."""
    from forge.deploy.candidate_tree import git_rev_parse

    try:
        repo_path = repo_path.resolve()
    except (OSError, RuntimeError) as exc:
        return None, None, f"the registered repository could not be resolved: {exc}"
    raw_ref = payload.get("first_deployment_profile")
    try:
        selected, _turn = parse_profile_reference(raw_ref)
    except ValueError as exc:
        return None, None, str(exc)
    if not inside_sandbox:
        return None, None, "a first deployment profile runs only inside its sandbox"
    if payload.get("helper_instance") != HELPER_INSTANCE:
        return None, None, "the helper instance changed before the command arrived"
    if payload.get("repo") != selected.repo or payload.get("build") != selected.build:
        return None, None, "the selected repository or build differs from this request"
    if payload.get("declared_at") != selected.start_commit:
        return None, None, "the selected build start differs from this request"
    if payload.get("by_hand") is True or payload.get("declared_test") is not None:
        return None, None, "this first deployment selection is only for factory deployment"
    cwd, cwd_error = _resolve_requested_cwd(repo_path, payload.get("cwd"))
    if cwd_error or cwd is None or str(cwd) != selected.candidate_cwd:
        return None, None, cwd_error or "the requested archive is not the selected candidate archive"
    asker = coordinator_recorded_build()
    if not callable(asker):
        return None, None, "the coordinator's recorded answer is unavailable"
    try:
        answer = asker(selected.build)
    except Exception as exc:  # noqa: BLE001 — uncertain authority is a refusal
        return None, None, f"the coordinator's recorded answer could not be read: {exc}"
    if not isinstance(answer, Mapping):
        return None, None, "the coordinator gave no recorded deployment authority"
    if (
        answer.get("build") != selected.build
        or answer.get(RECORDED_START_KEY) != selected.start_commit
        or not _same_selection_wire(answer.get("first_deployment_profile"), raw_ref)
    ):
        return None, None, "the coordinator did not confirm this exact deployment profile and current turn"
    for commit, tree in (
        (selected.candidate_commit, selected.candidate_tree),
        (selected.joined_commit, selected.joined_tree),
    ):
        try:
            actual = _run_coroutine(git_rev_parse(repo_path, f"{commit}^{{tree}}"))
        except Exception:  # noqa: BLE001 — unverifiable tree identity
            actual = None
        if actual != tree:
            return None, None, "the selected commit and tree do not match"
    for commit in (selected.start_commit, selected.target_commit):
        absent = read_file_at_commit_sync(repo_path, commit, PROFILE_PATH, raw=True)
        parent = None
        if not absent.found and absent.mode is None and not absent.refusal:
            parent = read_file_at_commit_sync(repo_path, commit, "deploy", raw=True)
        try:
            validate_committed_profile_path(absent, parent)
        except ValueError:
            return None, None, "the first profile was not provably absent at build start and target"
        if absent.found:
            return None, None, "the first profile was not provably absent at build start and target"
    candidate, refusal = _selection_file(repo_path, selected.candidate_commit, PROFILE_PATH)
    if refusal:
        return None, None, refusal
    joined, refusal = _selection_file(repo_path, selected.joined_commit, PROFILE_PATH)
    if refusal or candidate != joined or hashlib.sha256(candidate.encode("utf-8")).hexdigest() != selected.profile_sha256:
        return None, None, refusal or "the selected profile differs from the approved candidate or digest"
    disk = cwd / PROFILE_PATH
    try:
        if disk.resolve() != disk or not disk.is_file() or disk.read_bytes() != joined.encode("utf-8"):
            return None, None, "the archive profile differs from the selected committed profile"
        profile = load_deploy_profile(disk)
    except (OSError, DeployProfileError) as exc:
        return None, None, f"the archive profile cannot be used: {exc}"
    sources: list[str] = []
    if payload.get("driver") is not None:
        if profile.live_gate is not None:
            sources, refusal = _driver_archive_sources(
                repo_path, cwd, selected.joined_commit, profile.live_gate.driver
            )
            if refusal:
                return None, None, refusal
    else:
        script = payload.get("script")
        if not isinstance(script, str) or not script.strip():
            return None, None, "the selected deployment names no direct script source file"
        sources.append(script)
    for name in sources:
        refusal = _same_archive_source(repo_path, cwd, selected.joined_commit, name)
        if refusal:
            return None, None, refusal
    return profile, answer, None


def process_run_request(
    payload: Any,
    *,
    config: ForgeConfig,
    script_runner: ScriptRunner = _run_script_step,
    command_runner: "MergeRunner | None" = None,
    inside_sandbox: bool | None = None,
    deploy_executor: "DeployExecutor | None" = None,
) -> tuple[int, dict[str, Any]]:
    """Run a command after resolving optional first-profile authority."""
    selected_profile = None
    recorded_answer = None
    raw_ref = payload.get("first_deployment_profile") if isinstance(payload, dict) else None
    has_reference = isinstance(payload, dict) and "first_deployment_profile" in payload
    if has_reference:
        repo = payload.get("repo")
        paths = config.planning.target_repo_paths
        if not isinstance(repo, str) or repo not in paths:
            refusal = "the selected repository is not registered"
        else:
            selected_profile, recorded_answer, refusal = _first_profile_precheck(
                payload,
                Path(paths[repo]),
                inside_sandbox=sidecar_is_inside_sandbox() if inside_sandbox is None else bool(inside_sandbox),
            )
        if refusal:
            return 400, {
                "error": refusal,
                "helper_instance": HELPER_INSTANCE,
                "requested_first_deployment_profile": raw_ref,
                "execution_started": False,
            }
    status, body = _process_run_request_impl(
        payload, config=config, script_runner=script_runner,
        command_runner=command_runner, inside_sandbox=inside_sandbox,
        deploy_executor=deploy_executor, selected_profile=selected_profile,
        recorded_answer=recorded_answer,
    )
    if has_reference:
        body = dict(body)
        body["helper_instance"] = HELPER_INSTANCE
        if status < 400:
            body["first_deployment_profile"] = raw_ref
        elif status < 500:
            body["requested_first_deployment_profile"] = raw_ref
            body["execution_started"] = False
    return status, body


def _process_run_request_impl(
    payload: Any,
    *,
    config: ForgeConfig,
    script_runner: ScriptRunner = _run_script_step,
    command_runner: "MergeRunner | None" = None,
    inside_sandbox: bool | None = None,
    deploy_executor: "DeployExecutor | None" = None,
    selected_profile: DeployProfile | None = None,
    recorded_answer: Mapping[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Validate + execute a ``/run`` payload; return ``(http_status, body)``.

    Enforces every deny-by-default law before any subprocess is spawned. Returns
    a 4xx with a loud ``error`` on a refusal, a 500 on an unexpected internal
    error, and a 200 with ``{exit_code, output_tail, cwd}`` on a permitted run (the
    script's non-zero exit is a 200 with a non-zero ``exit_code``, not an HTTP
    error — the script's verdict is data, not a transport failure). Never raises.

    Two other kinds of work reach this route (sandbox first, rules 85 and 88),
    each named by its own field and each running the repository's own declared
    command rather than one the caller composed: ``driver`` runs the profile's
    live-gate driver (:func:`process_live_gate_run`), and ``declared_test``
    runs the repository's declared test command in a journey worktree
    (:func:`process_declared_test_run`). A request carrying neither is the
    vetted-script request this route has always served, unchanged.

    BOTH of those are refused unless this sidecar is the one INSIDE a
    repository's sandbox (L3b's coach, 2026-09-08). They exist so that a
    repository's own code runs where the repository lives; answering them on
    the host would be the opposite — the host sidecar would run a
    repository's whole test suite, or its live-gate driver, under the
    operator's account, which is the wall Rich's rule of 2026-09-07 puts up.
    The host sidecar therefore still runs exactly what it ran before this
    lane: the programs ``deploy/profile.yaml`` names, and nothing else.

    ``inside_sandbox`` is the answer to "is this sidecar inside a sandbox?".
    Left as ``None`` it is read from the bootstrap's own environment value
    (:func:`sidecar_is_inside_sandbox`), which is how the running service
    answers it; a caller passes it only in tests.

    ``memory_project`` and ``launch_settings`` on the body are checked here
    once and handed to EVERY route that starts a project's own program — the
    live-gate driver, the declared test command, and, since 23 September 2026,
    the vetted-script path below. That last one used to be THE DOOR: it ran
    the project's deploy script through ``_run_script_step``, which built the
    child's environment with ``os.environ.copy()`` and handed it everything
    this process held. The environment door is now closed (the design's fourth
    revision H): the script's environment is BUILT, and since 13 October 2026
    it is built from nothing (:func:`build_project_command_env`): the names the
    project declared, the allowed values and the values a review preview
    issued (``issued_env``, checked by :func:`_read_issued_env`), and none of
    the factory's credentials.

    A REQUEST THAT CARRIES A ``deploy`` BLOCK is a deploy of the live thing,
    and it goes through the EXECUTOR (the design's H, I and J) rather than
    straight to the runner: one deploy command per target, the slot held for
    the whole life of the command's process group, ownership enforced on the
    target's own counter bound to the build it was granted to, and a note
    written down durably before anything starts. A request without that block
    is what this route has always served — a candidate leg, a teardown — and
    it does not change the live target, so it is not gated; it goes through
    the same environment door all the same.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}

    repo = payload.get("repo")
    script = payload.get("script")
    raw_env = payload.get("env")
    timeout_seconds = payload.get("timeout_seconds")

    # LAW 1 — repo resolves via planning.target_repo_paths (loud on miss).
    paths = config.planning.target_repo_paths
    if not isinstance(repo, str) or not repo.strip():
        return 400, {
            "error": (
                "'repo' is required (an org/name key from "
                "planning.target_repo_paths)"
            )
        }
    if repo not in paths:
        known = ", ".join(sorted(paths)) or "(none configured)"
        return 400, {
            "error": (
                f"unknown target repo {repo!r} — not in "
                f"planning.target_repo_paths. Known keys: {known}"
            )
        }
    repo_path = Path(paths[repo])
    # Journey worktree creation and the conductor retain this configured path
    # spelling. Only deployment authority uses the canonical checkout root.
    if payload.get("declared_test") is None:
        try:
            repo_path = repo_path.resolve()
        except (OSError, RuntimeError) as exc:
            return 400, {"error": f"the registered repository could not be resolved: {exc}"}

    in_sandbox = (
        sidecar_is_inside_sandbox() if inside_sandbox is None else bool(inside_sandbox)
    )

    # WHAT THE PROJECT DECLARED, AND WHICH MEMORY THE WORK BELONGS TO. Both
    # are the coordinator's own facts off the ledger, and both are checked
    # here for the same reason every other field is: this service starts
    # processes, and a request is input. They are read once, before either of
    # the two routes below, because both of them launch the project's own
    # program and both were stripping these until 22 September 2026. A NAME
    # THE REQUEST PRESENTS IS CHECKED AGAINST THE PROJECT'S OWN DECLARATION
    # (23 September 2026): the request carries the coordinator's reading of
    # it, and this service confirms it against the copy of the project it has.
    #
    # AND A DEPLOY OF THE LIVE THING ASKS FOR A DECLARATION EVEN WHEN IT NAMES
    # NO SETTING OF ITS OWN (23 September 2026, the eighth review): the deploy
    # block's two setting names are read off the same committed declaration
    # below. So such a request is bound the same way one carrying
    # ``launch_settings`` is — it carries its build, or it says it is being
    # run by hand.
    #
    # AND SO DOES A REQUEST THAT ASKS THIS PROJECT TO WIDEN ITS ENVIRONMENT
    # DOOR (23 September 2026, the ninth review). The env half of the door was
    # still unbound: the permitted setting names below are the factory's own
    # list UNION what this project declares in its committed profile, read at
    # the bound commit — so a request carrying a name the factory's own list
    # does not hold is asking for that declaration to be read, just as one
    # carrying ``launch_settings`` is. It was not counted as asking, so it was
    # served with no build and no claim, and that is the shape of three of the
    # deploy stage's own legs. A request whose names are all the factory's own
    # asks the project for nothing and is bound to nothing, as before.
    asks_the_project_to_widen = isinstance(raw_env, dict) and any(
        str(key) not in ENV_ALLOWLIST_BASE for key in raw_env
    )
    profile_path = repo_path / PROFILE_PATH
    # A registered checkout may remain stale after publication. A missing
    # profile in that checkout is a special factory path, never by-hand
    # authority and never a reason to read implicit HEAD.
    clone_profile_missing = False
    if payload.get("declared_test") is None:
        try:
            # Preserve usable present-profile behavior. Selection and absence
            # need a stricter check, confined below the canonical checkout root.
            if selected_profile is not None or not profile_path.is_file():
                component = repo_path
                for part in Path(PROFILE_PATH).parts:
                    component = component / part
                    component.lstat()
                    if component.is_symlink():
                        return 400, {"error": "the registered profile path contains a symbolic link; nothing was started"}
        except FileNotFoundError:
            clone_profile_missing = True
        except (OSError, RuntimeError) as exc:
            return 400, {"error": f"the registered profile could not be inspected: {exc}"}
    if clone_profile_missing and selected_profile is None and payload.get("declared_test") is None:
        if not isinstance(payload.get("build"), str) or not payload["build"].strip() or payload.get("by_hand") is True:
            return 400, {"error": "target repo is not deployable: a missing registered profile needs a confirmed factory build; nothing was started"}
        candidate_cwd, candidate_error = _resolve_requested_cwd(repo_path, payload.get("cwd"))
        if candidate_error or candidate_cwd is None:
            return 400, {"error": candidate_error or "a missing registered profile needs a confirmed candidate archive; nothing was started"}
        asker = coordinator_recorded_build()
        if not callable(asker):
            return 400, {"error": "the coordinator's recorded answer is unavailable; nothing was started"}
        try:
            recorded_answer = asker(payload["build"])
        except Exception as exc:  # noqa: BLE001 — no authority on read failure
            return 400, {"error": f"the coordinator's recorded answer could not be read: {exc}; nothing was started"}
        layout = recorded_answer.get("deployment_layout") if isinstance(recorded_answer, Mapping) else None
        if not isinstance(layout, Mapping) or (
            layout.get("repo") != repo
            or layout.get("build") != payload["build"]
            or layout.get("start_commit") != recorded_answer.get(RECORDED_START_KEY)
            or layout.get("start_commit") != payload.get("declared_at")
            or layout.get("candidate_cwd") != str(candidate_cwd)
            or type(layout.get("attempt")) is not int or layout["attempt"] < 1
            or type(layout.get("turn")) is not int or layout["turn"] < 1
        ):
            return 400, {"error": f"{CANDIDATE_ARCHIVE_NOT_CONFIRMED}; nothing was started"}
        joined_commit = layout.get("joined_commit")
        joined_tree = layout.get("joined_tree")
        if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value)
                   for value in (joined_commit, joined_tree)):
            return 400, {"error": "the coordinator's joined identity is invalid; nothing was started"}
        from forge.deploy.candidate_tree import git_rev_parse

        try:
            actual_tree = _run_coroutine(git_rev_parse(repo_path, f"{joined_commit}^{{tree}}"))
        except Exception:  # noqa: BLE001 — unverifiable archive authority
            actual_tree = None
        if actual_tree != joined_tree:
            return 400, {"error": "the coordinator's joined commit and tree do not match; nothing was started"}
    launch_memory, launch_names, launch_error, bound_at = _launch_fields(
        payload,
        repo_path=repo_path,
        repo=repo,
        ask=(lambda _build: recorded_answer) if recorded_answer is not None else FROM_THIS_SERVICES_SETTINGS,
        reads_declaration=(
            payload.get("deploy") is not None
            or asks_the_project_to_widen
            # Issued preview values are accepted only when the project's
            # committed profile switches the preview on, so a request that
            # carries them asks for that declaration to be read too.
            or payload.get("issued_env") is not None
            or clone_profile_missing
            or selected_profile is not None
        ),
    )
    if launch_error is not None:
        return 400, {"error": launch_error}

    # AND THE PROFILE THE ENVIRONMENT DOOR READS IS THE COMMITTED ONE, at the
    # same bound commit (23 September 2026). Read once here, so both shapes
    # below — the live-gate driver and the vetted script — are widened by the
    # same committed declaration rather than by whatever is on the disk.
    #
    # ONE READER FOR EVERY SETTING NAME THIS ROUTE CONSULTS (28 September
    # 2026). This is that reader: the env-key allowlist below and the deploy
    # block's own two setting names are both taken from this one answer, so
    # they cannot come to disagree about what the project declared. What it
    # does NOT decide is which of the project's own programs runs — the
    # script allowlist, the working directory and the live-gate driver are
    # read off the profile on disk, because the program's own contents come
    # off that same working copy and reading its NAME out of history would not
    # make the program committed. That is a different question from "what may
    # a request name", which is the one this reader answers.
    committed_profile, _ = profile_at_commit(repo_path, bound_at)
    if selected_profile is not None:
        committed_profile = selected_profile
    elif clone_profile_missing and payload.get("declared_test") is None:
        if bound_at is None:
            return 400, {"error": "the confirmed build start has no usable deployment profile; nothing was started"}
        source, source_error = _selection_file(repo_path, bound_at, PROFILE_PATH)
        if source_error:
            return 400, {"error": f"the confirmed build start profile cannot be used: {source_error}; nothing was started"}
        try:
            committed_profile = parse_deploy_profile(
                yaml.safe_load(source) or {}, source_ref=PROFILE_PATH
            )
        except Exception as exc:  # noqa: BLE001 — invalid project file
            return 400, {"error": f"the confirmed build start profile is invalid: {exc}; nothing was started"}
        archive_profile = candidate_cwd / PROFILE_PATH
        try:
            if archive_profile.resolve() != archive_profile or archive_profile.read_bytes() != source.encode("utf-8"):
                return 400, {"error": "the candidate archive profile differs from the confirmed build start; nothing was started"}
        except OSError as exc:
            return 400, {"error": f"the candidate archive profile cannot be checked: {exc}; nothing was started"}
        if payload.get("driver") is not None:
            sources, source_error = _driver_archive_sources(
                repo_path, candidate_cwd, joined_commit,
                committed_profile.live_gate.driver if committed_profile.live_gate else (),
            )
            if source_error:
                return 400, {"error": f"{source_error}; nothing was started"}
        else:
            script = payload.get("script")
            if not isinstance(script, str) or not script.strip():
                return 400, {"error": "the confirmed profile names no direct script source; nothing was started"}
            sources = [script]
        for source_name in sources:
            mismatch = _same_archive_source(repo_path, candidate_cwd, joined_commit, source_name)
            if mismatch:
                return 400, {"error": f"{mismatch}; nothing was started"}

    # THE VALUES A REVIEW PREVIEW ISSUED TO THE PROJECT (13 October 2026),
    # read and checked here, where they arrive, and again where the program's
    # environment is built. They never come through ``env``.
    issued, issued_error = _read_issued_env(
        payload.get("issued_env"), committed_profile
    )
    if issued_error is not None:
        return 400, {"error": issued_error}

    # SANDBOX FIRST (rule 88) — the merge-ready gates reader's declared test
    # command. It is answered BEFORE the deploy profile is read, because a
    # repository can have a fix journey without being deployable at all: what
    # it needs is a toolchain declaration and a journey worktree, not a deploy
    # profile. Its own function checks both.
    if payload.get("declared_test") is not None:
        if not in_sandbox:
            return 400, {"error": _not_inside_a_sandbox("declared test command")}
        if issued is not None:
            return 400, {
                "error": (
                    "the declared test command is not part of a review preview, "
                    "so it takes no values a preview issued; nothing was started"
                )
            }
        return process_declared_test_run(
            payload,
            repo_path=repo_path,
            command_runner=command_runner or run_project_program,
            memory_project=launch_memory,
            launch_settings=launch_names,
        )

    # LAW 2 (part a) — re-read the target's profile ourselves.
    if selected_profile is not None or clone_profile_missing:
        profile = committed_profile
    else:
        try:
            profile = load_deploy_profile(profile_path)
        except DeployProfileError as exc:
            return 400, {"error": f"target repo {repo!r} is not deployable: {exc}"}

    # SANDBOX FIRST (rule 85) — the live-gate driver, whose program comes from
    # the repository's profile rather than from ``script``. Answered whole by
    # its own function, before a single line of the vetted-script path below
    # is reached, so that path is exactly what it always was for every request
    # that does not name a driver.
    if payload.get("driver") is not None:
        if not in_sandbox:
            return 400, {"error": _not_inside_a_sandbox("live-gate driver")}
        env_only, error = _allowlisted_env(
            payload.get("env"),
            profile,
            declared=launch_names,
            committed=committed_profile,
        )
        if error:
            return 400, {"error": error}
        return process_live_gate_run(
            payload,
            repo_path=repo_path,
            profile=profile,
            extra_env=env_only,
            command_runner=command_runner or run_project_program,
            memory_project=launch_memory,
            launch_settings=launch_names,
            issued=issued,
        )

    # LAW 2 (part b) — refuse any script the profile does not name.
    if not isinstance(script, str) or not script.strip():
        return 400, {
            "error": (
                "'script' is required (a script named in the target's "
                "deploy/profile.yaml)"
            )
        }
    permitted = allowed_scripts(profile, inside_sandbox=in_sandbox)
    if script not in permitted:
        names = ", ".join(sorted(permitted)) or (
            "(none — the profile names no runnable scripts)"
        )
        return 400, {
            "error": (
                f"script {script!r} is not named in {repo}'s "
                f"deploy/profile.yaml — deny by default. Runnable scripts: "
                f"{names}"
            )
        }

    # LAW 3 — env keys allowlisted, values must be strings.
    extra_env, env_error = _allowlisted_env(
        raw_env, profile, declared=launch_names, committed=committed_profile
    )
    if env_error is not None:
        return 400, {"error": env_error}

    # LAW 4 — timeout cap.
    timeout = TIMEOUT_DEFAULT
    if timeout_seconds is not None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds <= 0
        ):
            return 400, {"error": "'timeout_seconds' must be a positive number"}
        timeout = min(float(timeout_seconds), TIMEOUT_MAX)

    # ENV_FILE is routed through the dedicated _run_script_step param (its
    # documented purpose); anything else rides extra_env.
    env_file = extra_env.pop("ENV_FILE", None)
    cwd = _resolve_cwd(repo_path, profile)

    # LAW 8 — a candidate tree named by the caller is the working directory;
    # anything else the caller names is ignored in favour of the profile's.
    candidate_cwd, cwd_error = _resolve_requested_cwd(repo_path, payload.get("cwd"))
    if cwd_error is not None:
        return 400, {"error": cwd_error}
    if candidate_cwd is not None:
        cwd = candidate_cwd

    # THE EXECUTOR IS THE GATE ON A DEPLOY OF THE LIVE THING (the design's
    # fourth revision H and fifth revision I and J). A request that owns a
    # deployment target says so, and then this route does not run anything
    # itself: it hands the request to the one thing that keeps a slot per
    # target, enforces that target's own counter bound to the build it was
    # granted to, and can find and stop a command that is already running.
    if payload.get("deploy") is not None:
        if deploy_executor is None:
            return 400, {
                "error": (
                    "this request owns a deployment target, and this helper "
                    "has no executor to run it through — so nothing was "
                    "deployed. A deploy is only run where one command per "
                    "target can be held and stopped."
                )
            }
        # THE SETTING NAMES IN THIS BLOCK ARE THE PROJECT'S OWN, and they are
        # read from the SAME declaration the environment door above reads (26
        # September 2026, the fourth review of this stage). Without this the
        # door was closed and the deploy block was not: a name refused as an
        # env key was accepted here, and went into the environment of the one
        # command that deploys the live thing.
        #
        # AND FROM THE SAME COPY OF IT: THE COMMITTED ONE (23 September 2026,
        # the seventh review, which drove it). "The same declaration" was true
        # of the FILE and not of the COPY — the env door had been moved onto
        # the profile read at the bound commit and this line was left reading
        # the working copy, so the two halves disagreed about what the project
        # said. An ``identity: setting:`` line written into the checkout and
        # never committed passed here, and the name the project really
        # declares at the bound commit was refused. One reader now serves both
        # halves: ``committed_profile``, read once above at the commit the
        # coordinator recorded this build as starting from. A profile that
        # cannot be read there declares nothing of its own, so the names left
        # are the factory's own two defaults, which is the safe side and what
        # a project that has never written an ``identity:`` block always got.
        declaration = declared_identity(committed_profile)
        built = deploy_request_from(
            payload.get("deploy"),
            permitted_settings=(
                declaration.setting,
                declaration.artifact_setting,
            ),
            cwd=str(cwd),
            script=script,
            env_file=env_file,
            extra_env=extra_env,
            memory_project=launch_memory,
            launch_settings=launch_names,
            timeout=timeout,
            issued_env=issued,
            repository=str(repo_path),
        )
        if isinstance(built, str):
            return 400, {"error": built}
        try:
            answered = deploy_executor.run(built)
        except Exception as exc:  # noqa: BLE001 — never raise past the boundary
            return 500, {
                "error": f"sidecar deploy error: {type(exc).__name__}: {exc}",
                "exit_code": 1,
                "output_tail": "",
            }
        # RAISED WHILE THE COMMAND WAS RUNNING (15 October 2026): a 5xx, which
        # every caller reads as no answer, whatever the executor then did.
        answer_timed_out = (
            answered.word == "the-deploy-command-ran-out-of-time"
            or getattr(answered, "timed_out", False) is True
        )
        if getattr(answered, "raised_while_running", False) is True or (
            # NOT CONFIRMED (15 October 2026, R14): a command that returned
            # but whose group could not be confirmed stopped, or one started
            # and killed without confirmation — a 5xx, which every caller
            # reads as no answer. A timeout is said as one, below.
            getattr(answered, "confirmed", False) is not True and not answer_timed_out
        ):
            return 500, {
                "error": f"sidecar deploy error: {answered.sentence}",
                "exit_code": answered.exit_code,
                "output_tail": "",
            }
        # A REFUSAL IS NOT A TRANSPORT FAILURE and it is not a script that went
        # red: it is the executor saying this request may not run. Either way
        # the answer is a 200 carrying ``accepted``, the machine-readable word
        # and the plain sentence, so the caller records the reason rather than
        # a number it has to interpret.
        return 200, {
            "accepted": answered.accepted,
            "word": answered.word,
            "sentence": answered.sentence,
            "marker": answered.marker,
            "exit_code": answered.exit_code,
            "output_tail": _tail(answered.output) if answered.output else "",
            "cwd": str(cwd),
            # A deploy stopped at its time limit (15 October 2026): the caller
            # counts it like a request with no answer.
            **({"timed_out": True} if answer_timed_out else {}),
        }

    # LAW 6 — execute through the shared subprocess core, no shell. The runner
    # itself never raises, but we still fence it so a stub/HTTP-layer surprise
    # cannot take the process down.
    issued_kwargs: dict[str, Any] = {"issued_env": issued} if issued is not None else {}
    try:
        ran = script_runner(
            **issued_kwargs,
            repository=str(repo_path),
            cwd=str(cwd),
            script=script,
            env_file=env_file,
            timeout=timeout,
            extra_env=extra_env or None,
            # THE ENVIRONMENT DOOR, closed for the vetted-script path too
            # (23 September 2026), and since 13 October 2026 built from
            # nothing: the runner gives the project's script no credential of
            # the factory's, only the names the project declared.
            memory_project=launch_memory,
            launch_settings=launch_names,
        )
        exit_code, output = ran
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {
            "error": f"sidecar execution error: {type(exc).__name__}: {exc}",
            "exit_code": 1,
            "output_tail": "",
        }
    # The script was never started: a 4xx in the sidecar's own words, an
    # answer (15 October 2026). It raised after it may have started: a 5xx,
    # which every caller reads as no answer.
    if getattr(ran, "refused_before_running", False) is True:
        return 400, {
            "error": (
                output.strip()
                or f"the script {script} could not be started (exit {exit_code})"
            ),
            "exit_code": exit_code,
            "output_tail": "",
        }
    if getattr(ran, "answer_lost", False) is True and not getattr(
        ran, "timed_out", False
    ):
        return 500, {
            "error": f"sidecar execution error: {output}",
            "exit_code": exit_code,
            "output_tail": _tail(output),
        }

    # LAW 8, the other half: say where the script ran, so a caller that named
    # a candidate tree can tell it was honoured. A script stopped at its time
    # limit says so (15 October 2026): what it started may still be running.
    return 200, {
        "exit_code": exit_code,
        "output_tail": _tail(output),
        "cwd": str(cwd),
        **({"timed_out": True} if getattr(ran, "timed_out", False) is True else {}),
    }


# ---------------------------------------------------------------------------
# The merge operation — one fixed command, run where the builds run
# ---------------------------------------------------------------------------


def resolve_guardkit_command() -> str | None:
    """Return the path of the ``guardkit`` command, or ``None`` if there is none.

    Two rungs, the same two the build runner walks:

    1. the ``FORGE_GUARDKIT_PATH`` setting, when it names a file that can be
       run;
    2. a lookup of ``guardkit`` on PATH — the sidecar unit's PATH puts
       ``~/.agentecflow/bin`` first, which is where the host's guardkit lives.

    A setting that names something unusable is reported in the log and the PATH
    lookup is tried anyway, so a stale setting cannot stop the merge on its own.
    """
    override = os.environ.get(GUARDKIT_PATH_ENV, "").strip()
    if override:
        candidate = os.path.abspath(os.path.expanduser(override))
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
        logger.warning(
            "forge-deploy-sidecar: %s=%r does not name a file this user can "
            "run — looking for %r on PATH instead",
            GUARDKIT_PATH_ENV,
            override,
            GUARDKIT_BINARY_NAME,
        )
    found = shutil.which(GUARDKIT_BINARY_NAME)
    return os.path.abspath(found) if found else None


def _kill_process_group(process: "subprocess.Popen[bytes]") -> None:
    """Stop the command AND everything it started. Never raises.

    A test run starts children of its own; killing only the command we spawned
    would leave those children holding the output pipes open, and the read that
    follows would never end. So the whole process group is stopped politely,
    then killed outright if it is still there after the grace window.
    """
    try:
        group = os.getpgid(process.pid)
    except (ProcessLookupError, OSError):
        return
    for sig, wait_for in (
        (signal.SIGTERM, MERGE_KILL_GRACE_SECONDS),
        (signal.SIGKILL, 0.0),
    ):
        try:
            os.killpg(group, sig)
        except (ProcessLookupError, PermissionError, OSError):
            return
        if wait_for <= 0:
            return
        try:
            process.wait(timeout=wait_for)
            return
        except subprocess.TimeoutExpired:
            continue


def run_merge_command(
    *,
    argv: list[str],
    cwd: str,
    timeout: float = MERGE_TIMEOUT_DEFAULT,
    what: str = "the merge command",
    extra_env: dict[str, str] | None = None,
    memory_project: str | None = None,
    launch_settings: Sequence[str] | None = None,
    feature_routing_id: str | None = None,
    feature_routing_required: bool = False,
    feature_routing_receipt: object = None,
) -> tuple[int, str, str]:
    """Run one fixed argument list with no shell; return exit code and output.

    The command is started in a session of its own so a timeout can stop the
    whole process group (see :func:`_kill_process_group`). Output is captured
    separately — the caller needs the report on stdout intact — decoded, and
    passed through the same credential scrub the deploy scripts already use.

    Never raises: a command that cannot be started comes back as a non-zero
    exit code with a plain sentence saying so.

    ``what`` names the command in those sentences. It is the merge command by
    default, because that is what this runner was written for and what every
    existing caller runs; the live gate and the gates reader (sandbox first,
    rules 85 and 88) pass their own name so a person reading a failure is told
    which command would not start.

    ``extra_env`` is laid over this service's own environment for the command
    only. The live-gate driver needs it: the candidate leg's gate must address
    the candidate's port rather than the live one, and that address is one of
    the allowlisted, non-secret values the profile itself declares. ``None``
    (every caller before the live gate) inherits the environment exactly as
    before.

    ``memory_project`` is which memory the command this runs reads and writes —
    the name the caller's request carried, which the coordinator read off the
    ledger for that build. ``None`` means the request named none, and then the
    command runs with memory explicitly OFF: this launch says a factory made it,
    so the build system uses only the name it was handed and never the one
    declared in the folder it is pointed at.

    ``launch_settings`` is the NAMES the request's project declared its own
    builds need beyond the factory's list. Names only; each value is taken from
    this service's own environment, and only if it has one.

    WHAT THE CHILD IS GIVEN, and why this was changed on 22 September 2026.
    This function used to hand its child everything this service holds, and
    said so with a reason: it runs inside the repository's sandbox, and the
    sandbox's own start script builds the environment it inherits. The stage's
    second independent review showed that reason to be wrong on the fact it
    rests on. The start script EXPORTS the settings the list names and unsets
    the coordinator's ledger path; it does not FILTER what else the service's
    process is holding. A fake publishing credential, an agent socket and a
    name on no list at all were all planted in this service's environment and
    all three reached the child.

    So the child is built from the same short named list every other launch of
    the build system uses (:func:`forge.launch_environment.build_launch_env`),
    plus the project's own declared names, plus the memory name when the
    request carries one. The exceptions, each with its reason:

    * ``extra_env`` is still laid on top. It is the live-gate driver's
      allowlisted, non-secret overlay — the candidate leg's gate must address
      the candidate's port rather than the live one — and every value in it is
      one the profile itself declares, checked by ``_allowlisted_env`` before
      it reaches here. It is a named list of its own, which is the same
      discipline, not an exception to it;
    * this service's OWN settings stay with this service and are not passed on.
      ``FORGE_SIDECAR_IN_SANDBOX`` tells it which deploy script it may run; a
      child of it has no business reading that, and the named list already
      leaves it out.

    ONLY THE FACTORY'S OWN LAUNCHES COME HERE NOW (13 October 2026). This
    runner starts the build system — the merge, a fix journey's legs, the
    declared checks — and the build system needs the factory's list. The
    project's OWN programs (its declared test command and its live-gate
    driver) go through :func:`run_project_program` instead, which hands them
    no credential at all; the service's ``/run`` route defaults to that one.
    """
    # This is the sidecar's last local subprocess boundary.  The HTTP handler
    # validates first as well, before it resolves repositories/settings/git;
    # keeping the same check here protects direct runner callers and makes a
    # required launch structurally unable to spawn without its receipt.
    try:
        from forge.lifecycle.feature_routing import (
            validate_feature_routing_launch_receipt,
        )

        feature_routing_id, _canonical_receipt = (
            validate_feature_routing_launch_receipt(
                feature_routing_id,
                feature_routing_receipt,
                required=feature_routing_required,
            )
        )
    except (RuntimeError, ValueError) as exc:
        return (
            MERGE_NOT_STARTED_EXIT_CODE,
            "",
            f"{what} refused feature routing authority: {exc}",
        )

    env = build_launch_env(
        parent=os.environ,
        memory_project=memory_project,
        declared=launch_settings,
        feature_routing_id=feature_routing_id,
        feature_routing_required=feature_routing_required,
    )
    protected_routing = {
        name: value
        for name, value in env.items()
        if name
        in {
            "GUARDKIT_FEATURE_ROUTING_ID",
            "GUARDKIT_FEATURE_ROUTING_REQUIRED",
        }
    }
    if extra_env:
        env |= extra_env
    # Driver/profile environment is additive, but routing authority is decided
    # by the coordinator and cannot be replaced by a project-supplied value.
    env |= protected_routing
    return _start_and_collect(argv=argv, cwd=cwd, env=env, timeout=timeout, what=what)


def run_project_program(
    *,
    argv: list[str],
    cwd: str,
    timeout: float = MERGE_TIMEOUT_DEFAULT,
    what: str = "the project's program",
    extra_env: dict[str, str] | None = None,
    memory_project: str | None = None,  # noqa: ARG001 — one runner signature
    launch_settings: Sequence[str] | None = None,
    issued: IssuedPreviewValues | None = None,
    run_owner: str | None = None,
    repository: str | None = None,
    keep_factory_python: bool = False,
) -> tuple[int, str, str]:
    """Run one of the PROJECT'S own programs; return exit code and output.

    The declared test command and the live-gate driver (rules 88 and 85) are
    the project's own code, not the factory's, so — unlike
    :func:`run_merge_command`, which starts the build system and must hand it
    the factory's list — this runner gives the child an environment built from
    nothing (:func:`forge.launch_environment.build_project_command_env`, 13
    October 2026): ``PATH``, a private ``HOME`` and ``TMPDIR`` under the
    repository's own git directory, the locale, the proxies, the NAMES the
    project declared (``launch_settings``), the values a review preview issued
    (``issued``) and the profile-allowed overlay (``extra_env``). The model
    key, the bus password and the memory store's address stay with this
    service, and so does the memory name: a project's program is not a build,
    so ``memory_project`` is accepted for the one runner signature and never
    handed on. ``run_owner`` sets the run-owner marker when a caller has the
    build on the coordinator's record; nothing here guesses one.

    ``repository`` is the checkout the program belongs to, when the caller
    knows it: the private home then goes in that checkout's own git directory
    and ``cwd`` must be inside it.

    ``keep_factory_python`` leaves the factory's own Python on ``PATH``; only
    the live-gate driver asks for it, at its call site, with the reason.

    Never raises: a program whose environment is refused (a credential-shaped
    overlay name, a proxy carrying a password, an issued value that does not
    check out) is reported as not started, with a sentence that names the
    setting and never its value. A program that ran and failed has a plain
    note added to its error output naming, never showing, the settings it was
    not given (design section 4).
    """
    try:
        env = build_project_command_env(
            cwd,
            declared=launch_settings or (),
            issued=issued,
            overlay=extra_env,
            run_owner=run_owner,
            repository=repository,
            keep_factory_python=keep_factory_python,
        )
    except (OSError, ValueError) as exc:
        # NOTHING RAN, AND THE RESULT SAYS SO IN ITS OWN FIELD (Codex's check,
        # 31 October 2026). A plain (127, "", reason) tuple read exactly like
        # a project script that ran and exited 127, so a refused environment
        # became a failed test and a repair cycle. It is the same "refused
        # before it started" result the spawn's own refusal gives.
        return RefusedBeforeStart(
            MERGE_NOT_STARTED_EXIT_CODE, "", f"{what} was not started: {exc}"
        )
    ran = _start_and_collect(argv=argv, cwd=cwd, env=env, timeout=timeout, what=what)
    exit_code, stdout, stderr = ran
    if exit_code != 0:
        note = project_program_note(
            declared=launch_settings or (),
            issued=issued,
            overlay=extra_env,
            run_owner=run_owner,
        )
        stderr = f"{stderr}\n{note}" if stderr else note
    # The same kind of result, with the note added (15 October 2026).
    return type(ran)((exit_code, stdout, stderr)) if type(ran) is not tuple else (
        exit_code,
        stdout,
        stderr,
    )


def _start_and_collect(
    *,
    argv: list[str],
    cwd: str,
    env: dict[str, str],
    timeout: float,
    what: str,
) -> tuple[int, str, str]:
    """Start ``argv`` in a session of its own with exactly ``env``, wait, read.

    The one place the two runners above start a process, so a timeout stops
    the whole process group for both and both outputs pass through the same
    credential scrub. Which environment the child gets is decided by the
    caller and only by the caller. Never raises.
    """
    # THROUGH THE ONE PLACE PROGRAMS ARE STARTED (15 October 2026): the
    # spawn's own error is a refusal (nothing ran); anything raised once the
    # program had started is RaisedWhileRunning; a timeout stops the whole
    # group and is TimedOut.
    ran = run_program(
        argv,
        cwd=cwd,
        env=env,
        timeout=timeout,
        new_session=True,
        kill_grace_seconds=MERGE_KILL_GRACE_SECONDS,
        post_kill_read_seconds=MERGE_POST_KILL_READ_SECONDS,
    )
    if ran.refused_before_start:
        error = ran.error
        if isinstance(error, (FileNotFoundError, NotADirectoryError)):
            code = MERGE_NOT_STARTED_EXIT_CODE
            said = f"{what} could not be started: {error}"
        elif isinstance(error, PermissionError):
            code, said = 126, f"{what} could not be run: {error}"
        else:
            code, said = 1, f"{what} could not be started: {error}"
        return RefusedBeforeStart(code, "", said)
    stdout = scrub_process_output(ran.stdout.decode("utf-8", errors="replace"))
    stderr = scrub_process_output(ran.stderr.decode("utf-8", errors="replace"))
    if ran.raised_while_running:
        error = ran.error
        return RaisedWhileRunning(
            1,
            stdout,
            f"{stderr}\n{what} raised while it was running: "
            f"{type(error).__name__}: {error}".strip(),
        )
    if ran.timed_out:
        stderr += (
            f"\n{what} was stopped after {timeout:g} seconds and "
            "everything it had started was stopped with it"
        )
        return StoppedAtItsTimeLimit(MERGE_TIMEOUT_EXIT_CODE, stdout, stderr)
    exit_code = ran.exit_code if ran.exit_code is not None else 1
    return exit_code, stdout, stderr


#: The results the process collector answers with, from the one place
#: programs are started (15 October 2026). The old name for a timeout is kept.
StoppedAtItsTimeLimit = TimedOut


def _a_program_that_did_not_finish(
    ran: Any, *, stdout_key: str = "stdout"
) -> tuple[int, dict[str, Any]] | None:
    """The reply for a program that never started or raised while running.

    15 October 2026, the one rule every route follows: a program the system
    refused to start is a 4xx in the sidecar's own words (nothing ran: an
    answer); one that raised once it had started is a 5xx (nobody knows
    whether it is still running: every caller reads it as no answer).
    ``None`` for a program that ran to an end or was stopped at its limit,
    which the route answers as it always has.
    """
    if getattr(ran, "refused_before_running", False) is True:
        exit_code, _out, said = ran
        return 400, {
            "error": str(said or "").strip() or "the program could not be started",
            "exit_code": exit_code,
            stdout_key: "",
        }
    if getattr(ran, "answer_lost", False) is True and not getattr(ran, "timed_out", False):
        exit_code, _out, said = ran
        return 500, {
            "error": f"sidecar execution error: {said}",
            "exit_code": exit_code,
            stdout_key: "",
        }
    return None


def _tail_chars(text: str, limit: int) -> str:
    """Return the last ``limit`` characters of ``text``, marked when trimmed."""
    if len(text) <= limit:
        return text
    return _TAIL_MARKER + text[-limit:]


def _merge_branch_error(value: Any) -> str | None:
    """A plain sentence when the request's ``branch`` cannot be used.

    Only reached when the request carries a ``branch`` at all: leaving it out
    is not an error, it means "merge the feature's own branch", which is what
    every routine feature build has always asked for.

    The shape rule is the one the git routes below use
    (:func:`_ref_error`, over :data:`REF_NAME_PATTERN`), so this service has
    one answer to "is that a branch name git will accept" and not two. Only
    the sentence for a value that is not text at all is written here, because
    the git routes' version of it says "is required" and this field is not.
    """
    if not isinstance(value, str) or not value.strip():
        return (
            "'branch' must be the name of the branch to merge, written as "
            f"text; got {value!r}. Leave it out to merge the feature's own "
            "branch."
        )
    return _ref_error(value, what="branch")


def process_guardkit_merge_request(
    payload: Any,
    *,
    config: ForgeConfig,
    merge_runner: MergeRunner = run_merge_command,
    command_resolver: Callable[[], str | None] = resolve_guardkit_command,
) -> tuple[int, dict[str, Any]]:
    """Validate and run a ``/guardkit-merge`` payload; return ``(status, body)``.

    Everything is checked before a process starts: the repository must be one
    the forge configuration names, the feature name and the target commit must
    both be well formed, the branch to merge — when one is named — must be a
    name git will accept, and the timeout must be a positive number no larger
    than two hours. A refusal is a 4xx with one plain sentence saying what was
    wrong. A ``baseline_failing`` field from an older caller is ignored: the
    merge no longer compares against a list of tests already failing (after-
    task check redesign, 31 October 2026).

    ``branch`` is how a fix journey's repair reaches the merge: its commits
    are on ``fix/<task id>-<build8>``, so the merge word has to say so or the
    command looks for ``autobuild/<feature id>`` and refuses a branch nobody
    made. A request without one merges the feature's own branch exactly as it
    always has, so a routine feature build and any caller written before this
    field existed run the same command as before, argument for argument.

    A permitted run is a 200 carrying ``{exit_code, stdout, stderr_tail}`` —
    the exit code is data, exactly as it is for a deploy script, because
    "merged but the checks failed" is an answer, not a transport failure.

    Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}

    (
        feature_routing_id,
        feature_routing_required,
        feature_routing_receipt,
        routing_error,
    ) = _feature_routing_fields(payload, what="merge")
    if routing_error is not None:
        return 400, {"error": routing_error}

    # The repository must be one the forge configuration already names.
    repo = payload.get("repo")
    paths = config.planning.target_repo_paths
    if not isinstance(repo, str) or not repo.strip():
        return 400, {
            "error": (
                "'repo' is required (an org/name key from "
                "planning.target_repo_paths)"
            )
        }
    if repo not in paths:
        known = ", ".join(sorted(paths)) or "(none configured)"
        return 400, {
            "error": (
                f"unknown target repo {repo!r} — not in "
                f"planning.target_repo_paths. Known keys: {known}"
            )
        }
    repo_path = Path(paths[repo])

    # The feature name must have the shape the rest of the estate uses.
    feature_id = payload.get("feature_id")
    if not isinstance(feature_id, str) or not FEATURE_ID_PATTERN.match(feature_id):
        return 400, {
            "error": (
                f"'feature_id' must look like FEAT-ABC1 (the letters FEAT, a "
                f"dash, then three to twelve capitals or digits); got "
                f"{feature_id!r}"
            )
        }

    # The branch to merge, when the caller names one. Absent means the
    # feature's own branch: the command derives it from the feature name
    # exactly as it did before this field existed, so nothing changes for a
    # routine build. The sidecar never derives a branch of its own — the
    # single answer to "which branch does the merge word merge" lives in
    # forge.pipeline.merge_offer.branch_to_merge, on the caller's side, and
    # re-deriving it here is how two readers come to disagree.
    branch = payload.get("branch")
    if branch is not None:
        branch_error = _merge_branch_error(branch)
        if branch_error is not None:
            return 400, {"error": branch_error}
        branch = branch.strip()

    # WHICH BRANCH IS MERGED INTO, and WHERE (22 September 2026, the merge
    # word's join). The merge used to go into ``main`` in the repository's own
    # copy, which switched the branch that copy had checked out underneath
    # whoever else was using it. It now goes onto a branch of the factory's
    # own, made at the commit the remote is at, in a working folder of its
    # own. So the caller names both, and both are shape-checked before git
    # sees them: the target must be ``main`` or one of the factory's own
    # integration branches, and the folder must be a working folder of THIS
    # repository (the same rule the worktree routes use, and no other path).
    target = payload.get("target")
    if target is None:
        target = MERGE_DEFAULT_TARGET
    if not isinstance(target, str) or not target.strip():
        return 400, {
            "error": (
                "'target' must be the branch to merge into, written as text; "
                f"got {target!r}. Leave it out to merge into "
                f"{MERGE_DEFAULT_TARGET!r}."
            )
        }
    target = target.strip()
    target_error = _ref_error(target, what="target")
    if target_error is not None:
        return 400, {"error": target_error}
    if target != MERGE_DEFAULT_TARGET and not target.startswith(
        MERGE_INTEGRATION_PREFIX
    ):
        return 400, {
            "error": (
                f"this service merges into {MERGE_DEFAULT_TARGET!r} or into one "
                f"of the factory's own {MERGE_INTEGRATION_PREFIX}* branches, "
                f"and into nothing else; it was asked to merge into {target!r}"
            )
        }

    in_worktree = payload.get("in_worktree")
    if in_worktree is not None:
        worktree_error = _worktree_path_error(
            repo_path, in_worktree, what="in_worktree"
        )
        if worktree_error is not None:
            return 400, {"error": worktree_error}
        in_worktree = str(in_worktree).strip()

    # The names on the request are checked against what THIS project declares
    # in its own committed files, read from the copy this service has.
    memory_project, launch_settings, launch_error, _bound_at = _launch_fields(
        payload, repo_path=repo_path, repo=str(payload.get("repo") or "") or None
    )
    if launch_error is not None:
        return 400, {"error": launch_error}

    # The target commit must be a full git hash — a short one would let the
    # merge run against a branch that has moved since the checks ran.
    expect_main_sha = payload.get("expect_main_sha")
    if not isinstance(expect_main_sha, str) or not MAIN_SHA_PATTERN.match(
        expect_main_sha
    ):
        return 400, {
            "error": (
                "'expect_main_sha' must be a full forty-character commit hash; "
                f"got {expect_main_sha!r}"
            )
        }

    # The timeout must be a positive number, and no longer than the cap.
    timeout_seconds = payload.get("timeout_seconds")
    timeout = MERGE_TIMEOUT_DEFAULT
    if timeout_seconds is not None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds <= 0
        ):
            return 400, {"error": "'timeout_seconds' must be a positive number"}
        if float(timeout_seconds) > MERGE_TIMEOUT_MAX:
            return 400, {
                "error": (
                    f"'timeout_seconds' may not be longer than "
                    f"{MERGE_TIMEOUT_MAX:g} seconds; got {timeout_seconds}"
                )
            }
        timeout = float(timeout_seconds)

    # How long ONE run of the post-merge checks may take. It is separate from
    # the wall above: that one holds the whole command, this one holds each
    # check run inside it, and the merge command needs to be told it or the
    # checks fall back to guardkit's own default.
    verify_timeout_seconds = payload.get("verify_timeout_seconds")
    verify_timeout: int | None = None
    if verify_timeout_seconds is not None:
        if (
            isinstance(verify_timeout_seconds, bool)
            or not isinstance(verify_timeout_seconds, (int, float))
            or not float(verify_timeout_seconds).is_integer()
            or int(verify_timeout_seconds) < 1
        ):
            return 400, {
                "error": (
                    "'verify_timeout_seconds' must be a positive whole number "
                    "of seconds"
                )
            }
        if float(verify_timeout_seconds) > MERGE_TIMEOUT_MAX:
            return 400, {
                "error": (
                    f"'verify_timeout_seconds' may not be longer than "
                    f"{MERGE_TIMEOUT_MAX:g} seconds; got {verify_timeout_seconds}"
                )
            }
        verify_timeout = int(verify_timeout_seconds)

    command = command_resolver()
    if not command:
        # A refusal BEFORE anything runs is a 4xx (15 October 2026): only that
        # is an answer; every 5xx is read as an answer that cannot be relied
        # on.
        return 400, {
            "error": (
                "this host has no guardkit command to run — set "
                f"{GUARDKIT_PATH_ENV} to its path, or put {GUARDKIT_BINARY_NAME} "
                "on the service's PATH"
            )
        }

    argv = [
        command,
        "autobuild",
        "merge",
        feature_id,
        "--target",
        target,
        "--expect-main-sha",
        expect_main_sha,
        "--json",
    ]
    # The folder is named ONLY when the caller named one, so a request written
    # before this field existed runs the command it always ran, token for
    # token.
    if in_worktree is not None:
        argv += ["--in-worktree", in_worktree]
    if verify_timeout is not None:
        argv += ["--verify-timeout", str(verify_timeout)]
    # The branch is named ONLY when the caller named it, so a routine feature
    # build's command is byte for byte the one it has always been.
    if branch is not None:
        argv += ["--branch", branch]

    logger.info(
        "forge-deploy-sidecar: running the merge word's checks for %s (%s) in "
        "%s (up to %g seconds)",
        feature_id,
        f"branch {branch}" if branch is not None else "the feature's own branch",
        repo_path,
        timeout,
    )
    try:
        runner_kwargs: dict[str, Any] = dict(
            argv=argv,
            cwd=str(repo_path),
            timeout=timeout,
            # WHICH MEMORY, AND WHAT ELSE THE PROJECT ASKED FOR: the merge word
            # runs the build system, which reads and writes memory, so the name
            # the coordinator recorded for this build travels with the request
            # and is handed over here. Absent, the command runs with memory
            # explicitly off rather than taking the name out of the folder it
            # is standing in.
            memory_project=memory_project,
            launch_settings=launch_settings,
        )
        if feature_routing_id is not None or feature_routing_required:
            runner_kwargs["feature_routing_id"] = feature_routing_id
            runner_kwargs["feature_routing_required"] = feature_routing_required
        if feature_routing_receipt is not None:
            runner_kwargs["feature_routing_receipt"] = feature_routing_receipt
        ran = merge_runner(**runner_kwargs)
        exit_code, stdout, stderr = ran
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        # Raised while the command may already have been running: a 5xx,
        # which every caller reads as no answer (15 October 2026).
        return 500, {
            "error": f"sidecar execution error: {type(exc).__name__}: {exc}",
            "exit_code": 1,
            "stdout": "",
            "stderr_tail": "",
        }

    # NEVER STARTED, or RAISED WHILE RUNNING (15 October 2026): a 4xx and a
    # 5xx, as every route answers them.
    ended = _a_program_that_did_not_finish(ran)
    if ended is not None:
        return ended

    return 200, {
        "exit_code": exit_code,
        "stdout": _tail_chars(stdout, MERGE_STDOUT_CHARS),
        "stderr_tail": _tail_chars(stderr, MERGE_STDERR_TAIL_CHARS),
        # Stopped at its time limit (15 October 2026): what it started may
        # still be running, whatever its output says.
        **({"timed_out": True} if getattr(ran, "timed_out", False) is True else {}),
    }


# ---------------------------------------------------------------------------
# The git operations — the planning chain's commits, made where the
# repository lives (sandbox first, 2026-09-07, rule 70)
#
# Rich's rule: nothing the factory runs on a repository runs on the host. The
# planning chain's commits (the spec, the plan) used to be made by forge's
# own git runner in a worktree of the operator's checkout, with the plan
# stage's pre-commit checks run as a Python closure beside it. In the sandbox, the sidecar makes those commits
# on the factory's clone instead: the caller declares the checks BY NAME with
# their arguments, the sidecar materialises the worktree exactly as the
# in-container runner does (the same class, imported), writes the files, runs
# each named check with the guardkit installed beside it, and commits only
# when every check that blocks has passed. The outcomes ride the answer so
# the caller reads them through the parsers it always used.
#
# LAW 9 (the git routes' own): the repository is the same key as everywhere
# else; a branch, a ref and every file path are shape-checked before git sees
# them; a check must be the one name below (nothing else runs); a check is
# one fixed argument list through the same no-shell runner the merge uses.
# ---------------------------------------------------------------------------

#: The three routes.
#: ``GET /busy`` — the requests this helper is executing now (stage S2).
BUSY_ROUTE: str = "/busy"

GIT_WRITE_TREE_ROUTE: str = "/git/prepare-branch-and-write-tree"
GIT_READ_FILE_ROUTE: str = "/git/read-file-from-branch"
GIT_REV_PARSE_ROUTE: str = "/git/rev-parse"

#: The starting rule's own route (one true copy, item 1, 2026-09-21):
#: fetch the clone's remote ``origin`` in here and say which commit its
#: default branch is at. It reads the remote and writes one
#: remote-tracking ref; it never changes a checked-out branch and never
#: touches a working folder.
GIT_REMOTE_START_POINT_ROUTE: str = "/git/remote-start-point"

#: The project's own memory (item 2, 2026-09-21): read ONE file exactly as
#: it is at ONE commit. Distinct from ``/git/read-file-from-branch``, which
#: answers ``null`` alike for "the file is not there", "the commit is not
#: there" and "the venue could not be reached"; this one says which, because
#: the sentence a person is shown turns on the difference. It writes nothing,
#: changes no checked-out branch and touches no working folder.
GIT_READ_FILE_AT_COMMIT_ROUTE: str = "/git/read-file-at-commit"
#: Every leaf of one commit's tree: names, modes, types and object ids, never
#: any file's content (15 October 2026, the merge-check design). Read-only.
#: Each name is sent as base64 of its exact bytes, so a name that is not UTF-8
#: arrives as itself and never as another file's name.
GIT_LIST_TREE_AT_COMMIT_ROUTE: str = "/git/list-tree-at-commit"

#: The files ON A BRANCH under one folder (3 October 2026). ``/code/list-files``
#: lists the clone's checked-out tree, which is not the branch a repair is cut
#: from when that is a feature's own autobuild branch. Read-only:
#: ``git ls-tree -r --name-only -z <branch> -- <under>``.
GIT_LIST_FILES_ON_BRANCH_ROUTE: str = "/git/list-files-on-branch"

#: The checks the sidecar knows how to run — the closed list.
GIT_CHECK_NAMES: tuple[str, ...] = PRE_COMMIT_CHECK_NAMES

#: Each check's own time limit when the caller names none: the gherkin
#: normalizer's usual ten minutes, the budget the driver's own closure gives it.
GIT_CHECK_TIMEOUT_DEFAULTS: dict[str, float] = {
    "normalize-feature": 600.0,
}

#: Whether a check blocks the commit when the caller does not say.
GIT_CHECK_BLOCKING_DEFAULTS: dict[str, bool] = {
    "normalize-feature": True,
}

#: The one argument each path-shaped check takes, by name. Every value is a
#: repository-relative path, shape-checked before the worktree is joined to it.
GIT_CHECK_PATH_ARGS: dict[str, str] = {
    "normalize-feature": "feature_file",
}

#: Ceiling on the whole pre-commit step (every check together) — the same
#: ceiling the in-container runner puts on its closure.
GIT_HOOK_TIMEOUT_SECONDS: float = 900.0

#: How long a ``rev-parse`` may take.
GIT_REV_PARSE_TIMEOUT_SECONDS: float = 30.0

#: The shape a branch name or a ref must have before git sees it: it starts
#: with a letter or digit (never a dash, so it can never be read as an
#: option), and carries only the characters branch names and revisions use.
#:
#: It ends, optionally, in ONE of the two suffixes the press asks for: a
#: peel (``^{tree}``, ``^{commit}``) or a numbered parent (``^1``, ``^2``).
#: The parent form was missing, and without it the whole of "picking up" was
#: dead in a sandbox: asking whether an interrupted attempt's branch is a
#: merge of exactly G and the build's tip is asking for ``<branch>^1`` and
#: ``<branch>^2``, this route refused both, and the answer came back "it is
#: not a merge commit" for a branch that was one. A sandboxed repository
#: would have set its real join aside and joined afresh, every time, for
#: ever. Neither form can carry a space, a dash at the front or anything the
#: rest of the pattern does not already allow, so git still sees one plain
#: revision.
REF_NAME_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._/\-]*(\^[1-9][0-9]*|\^\{[a-z]+\})?$"
)


@dataclass(frozen=True)
class _DeclaredCheck:
    """One check as the request declared it, after validation."""

    name: str
    args: dict[str, Any]
    blocking: bool
    timeout: float


def _resolve_repo_key(
    payload: dict[str, Any], config: ForgeConfig
) -> tuple[Path | None, str | None]:
    """LAW 1 for the git routes — ``(repo_path, None)`` or ``(None, error)``."""
    repo = payload.get("repo")
    paths = config.planning.target_repo_paths
    if not isinstance(repo, str) or not repo.strip():
        return None, (
            "'repo' is required (an org/name key from planning.target_repo_paths)"
        )
    if repo not in paths:
        known = ", ".join(sorted(paths)) or "(none configured)"
        return None, (
            f"unknown target repo {repo!r} — not in planning.target_repo_paths. "
            f"Known keys: {known}"
        )
    return Path(paths[repo]), None


def _ref_error(value: Any, *, what: str) -> str | None:
    """A plain sentence when ``value`` is not a usable branch name or ref."""
    if not isinstance(value, str) or not value.strip():
        return f"'{what}' is required (a branch name or a commit)"
    if (
        not REF_NAME_PATTERN.match(value)
        or ".." in value
        or "//" in value
        or value.endswith("/")
        or value.endswith(".lock")
    ):
        return (
            f"'{what}' {value!r} is not a branch name or a commit the sidecar "
            "will pass to git (letters, digits, dots, dashes and slashes, not "
            "starting with a dash)"
        )
    return None


def _relative_path_error(value: Any, *, what: str) -> str | None:
    """A plain sentence when ``value`` is not a relative path inside the tree."""
    if not isinstance(value, str) or not value.strip():
        return f"'{what}' must be a relative path inside the repository"
    if value.startswith("/") or "\\" in value:
        return f"'{what}' {value!r} must be a relative path inside the repository"
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return (
            f"'{what}' {value!r} must be a relative path inside the repository "
            "(no '..', no '.', no empty segments)"
        )
    return None


def _validate_files(raw: Any) -> tuple[dict[str, str] | None, str | None]:
    """The files to write: a non-empty object of relative path → text."""
    if not isinstance(raw, dict) or not raw:
        return None, "'files' must be a non-empty JSON object of relative path → text"
    files: dict[str, str] = {}
    for rel, content in raw.items():
        error = _relative_path_error(rel, what="files key")
        if error:
            return None, error
        if not isinstance(content, str):
            return None, (
                f"the content of {rel!r} must be text, got {type(content).__name__}"
            )
        files[rel] = content
    return files, None


def _parse_checks(raw: Any) -> tuple[list[_DeclaredCheck] | None, str | None]:
    """The declared checks, validated name by name (LAW 9)."""
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return None, "'checks' must be a list of {name, args, blocking} objects"
    checks: list[_DeclaredCheck] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            return None, f"checks[{index}] must be an object with a 'name'"
        name = item.get("name")
        if name not in GIT_CHECK_NAMES:
            return None, (
                f"checks[{index}] names {name!r}, which the sidecar does not run "
                f"— the checks it runs are: {', '.join(GIT_CHECK_NAMES)}"
            )
        args = item.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return None, f"checks[{index}] ({name}): 'args' must be an object"
        blocking_raw = item.get("blocking")
        if blocking_raw is None:
            blocking = GIT_CHECK_BLOCKING_DEFAULTS[name]
        elif isinstance(blocking_raw, bool):
            blocking = blocking_raw
        else:
            return None, f"checks[{index}] ({name}): 'blocking' must be true or false"
        timeout_raw = item.get("timeout_seconds")
        timeout = GIT_CHECK_TIMEOUT_DEFAULTS[name]
        if timeout_raw is not None:
            if (
                isinstance(timeout_raw, bool)
                or not isinstance(timeout_raw, (int, float))
                or timeout_raw <= 0
                or float(timeout_raw) > TIMEOUT_MAX
            ):
                return None, (
                    f"checks[{index}] ({name}): 'timeout_seconds' must be a "
                    f"positive number no larger than {TIMEOUT_MAX:g}"
                )
            timeout = float(timeout_raw)
        key = GIT_CHECK_PATH_ARGS[name]
        error = _relative_path_error(
            args.get(key), what=f"checks[{index}] args.{key}"
        )
        if error:
            return None, error
        clean: dict[str, Any] = {key: str(args[key])}
        allowed = {key}
        extra = sorted(set(args) - allowed)
        if extra:
            return None, (
                f"checks[{index}] ({name}) carries arguments the check does not "
                f"take: {', '.join(extra)}"
            )
        checks.append(
            _DeclaredCheck(name=name, args=clean, blocking=blocking, timeout=timeout)
        )
    return checks, None


def resolve_check_command(
    *,
    command_resolver: Callable[[], str | None] = resolve_guardkit_command,
    find_spec: Callable[[str], object | None] = importlib.util.find_spec,
    python_executable: str = sys.executable,
) -> tuple[str, ...] | None:
    """The guardkit command the checks run, or ``None`` when there is none.

    Three rungs: the ``FORGE_GUARDKIT_PATH`` setting and a ``guardkit`` on
    PATH (the same two the merge walks, through :func:`resolve_guardkit_command`),
    then the module form ``python -m guardkit.cli.main`` when guardkit is
    importable by the interpreter the sidecar runs under — the way the
    planning tools resolve their own normalizer, so a sandbox whose guardkit
    is installed in the sidecar's venv but not on the unit's PATH still has
    its command.
    """
    found = command_resolver()
    if found:
        return (found,)
    try:
        spec = find_spec("guardkit.cli.main")
    except (ImportError, ModuleNotFoundError, ValueError):
        spec = None
    if spec is not None:
        return (python_executable, "-m", "guardkit.cli.main")
    return None


#: The check whose command is NOT guardkit's: the gherkin normalizer the spec
#: leg runs is a guardkit MODULE (``python -m …``), resolved by its own dual
#: candidate probe.
NORMALIZER_CHECK_NAME: str = "normalize-feature"


def resolve_normalizer_command_for_checks(
    *, python_executable: str = sys.executable
) -> tuple[str, ...] | None:
    """The ``python -m <module>`` prefix the ``normalize-feature`` check runs,
    or ``None`` when guardkit's normalizer module is not importable here.

    The same resolution the spec leg's own oracle uses
    (:func:`forge.planning.target_terminal_tools.resolve_normalizer_command`):
    the wheel layout first, the source checkout second, probed in the
    interpreter the sidecar runs under — which is the interpreter the
    subprocess will use, so an importable spec here predicts the subprocess.
    ``None`` becomes one plain sentence to the caller, before any worktree is
    made; it is never a silent skip of the normalizer.
    """
    from forge.planning.target_terminal_tools import (
        NormalizerModuleUnresolved,
        resolve_normalizer_command,
    )

    try:
        return resolve_normalizer_command(python_executable=python_executable)
    except NormalizerModuleUnresolved as exc:
        logger.error("forge-deploy-sidecar: %s", exc)
        return None


def _check_outcome(
    check: _DeclaredCheck,
    *,
    exit_code: int,
    stdout: str,
    stderr: str,
    passed: bool,
    detail: str,
    note: str = "",
) -> PreCommitCheckOutcome:
    return PreCommitCheckOutcome(
        name=check.name,
        blocking=check.blocking,
        ran=True,
        passed=passed,
        exit_code=exit_code,
        stdout=_tail_chars(stdout, MERGE_STDOUT_CHARS),
        stderr_tail=_tail_chars(stderr, MERGE_STDERR_TAIL_CHARS),
        timed_out=exit_code == MERGE_TIMEOUT_EXIT_CODE,
        detail=detail,
        note=note,
    )


def run_declared_check(
    check: _DeclaredCheck,
    *,
    worktree: Path,
    command: tuple[str, ...],
    check_runner: MergeRunner = run_merge_command,
    normalizer_command: tuple[str, ...] | None = None,
    memory_project: str | None = None,
    launch_settings: Sequence[str] | None = None,
    feature_routing_id: str | None = None,
    feature_routing_required: bool = False,
    feature_routing_receipt: object = None,
) -> PreCommitCheckOutcome:
    """Run one declared check in ``worktree`` and judge it the way the
    driver's closure judged it.

    ``normalize-feature`` — the spec leg's gherkin normalizer over the
    committed ``.feature``: the box-drawing divider repair first (the
    closure's own, in place, its receipt riding ``note``), then ``python -m
    <the normalizer module> <the file>``; passed means exit 0, and the
    sentence a failure carries is the closure's word for word.

    Never raises: a runner that blows up is a failed check with the reason.
    """
    from forge.planning.target_terminal_tools import _repair_box_drawing_dividers

    def _run(argv: list[str]) -> tuple[int, str, str]:
        # Every check is launched with the factory's own named list, the
        # project's own declared names, and the memory this work belongs to —
        # the same three things every other launch of the build system gets.
        kwargs: dict[str, Any] = dict(
            argv=argv,
            cwd=str(worktree),
            timeout=check.timeout,
            memory_project=memory_project,
            launch_settings=launch_settings,
        )
        if feature_routing_id is not None or feature_routing_required:
            kwargs["feature_routing_id"] = feature_routing_id
            kwargs["feature_routing_required"] = feature_routing_required
        if feature_routing_receipt is not None:
            kwargs["feature_routing_receipt"] = feature_routing_receipt
        return check_runner(**kwargs)

    try:
        feature_rel = str(check.args["feature_file"])
        target = (worktree / feature_rel).resolve()
        # The closure's own pre-parse repair, in place, before the parse:
        # a top-level box-drawing divider becomes a comment so the run
        # gets a parseable spec instead of dying with no revision loop.
        repair_note = _repair_box_drawing_dividers(target, feature_rel) or ""
        if repair_note:
            logger.warning(
                "forge-deploy-sidecar: normalize-feature — %s", repair_note
            )
        if not normalizer_command:
            return _check_outcome(
                check,
                exit_code=1,
                stdout="",
                stderr="",
                passed=False,
                detail=(
                    "the gherkin normalizer module could not be resolved "
                    "in this sidecar's interpreter"
                ),
            )
        exit_code, stdout, stderr = _run([*normalizer_command, str(target)])
        if exit_code == MERGE_TIMEOUT_EXIT_CODE:
            return _check_outcome(
                check,
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                passed=False,
                detail=(
                    f"normalizer timed out after {check.timeout:g}s "
                    f"({feature_rel})"
                ),
                note=repair_note,
            )
        if exit_code != 0:
            return _check_outcome(
                check,
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                passed=False,
                detail=(
                    f"normalizer exit {exit_code} for {feature_rel}: "
                    f"{(stderr or stdout).strip()[:500]}"
                ),
                note=repair_note,
            )
        return _check_outcome(
            check,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            passed=True,
            detail=repair_note,
            note=repair_note,
        )
    except Exception as exc:  # noqa: BLE001 — never raise past the check
        logger.exception("forge-deploy-sidecar: check %s raised", check.name)
        return PreCommitCheckOutcome(
            name=check.name,
            blocking=check.blocking,
            ran=True,
            passed=False,
            exit_code=1,
            detail=f"the check could not be run: {type(exc).__name__}: {exc}",
        )


def _not_run(check: _DeclaredCheck) -> PreCommitCheckOutcome:
    return PreCommitCheckOutcome(
        name=check.name,
        blocking=check.blocking,
        ran=False,
        passed=False,
        exit_code=-1,
        detail="not run: an earlier check refused the commit",
    )


def _declared_checks_hook(
    checks: list[_DeclaredCheck],
    *,
    command: tuple[str, ...],
    check_runner: MergeRunner,
    outcomes: list[PreCommitCheckOutcome],
    normalizer_command: tuple[str, ...] | None = None,
    memory_project: str | None = None,
    launch_settings: Sequence[str] | None = None,
    feature_routing_id: str | None = None,
    feature_routing_required: bool = False,
    feature_routing_receipt: object = None,
) -> Callable[[Path], Awaitable[PreCommitResult]]:
    """The pre-commit hook the in-container runner takes, built from the
    declaration: each check in order, in a worker thread (the runner is
    async, the checks are subprocesses); the first blocking failure refuses
    the commit and the rest are reported as not run."""

    async def _hook(worktree: Path) -> PreCommitResult:
        for index, check in enumerate(checks):
            outcome = await asyncio.to_thread(
                run_declared_check,
                check,
                worktree=worktree,
                command=command,
                check_runner=check_runner,
                normalizer_command=normalizer_command,
                memory_project=memory_project,
                launch_settings=launch_settings,
                feature_routing_id=feature_routing_id,
                feature_routing_required=feature_routing_required,
                feature_routing_receipt=feature_routing_receipt,
            )
            outcomes.append(outcome)
            if check.blocking and not outcome.passed:
                outcomes.extend(_not_run(rest) for rest in checks[index + 1 :])
                return PreCommitResult(ok=False, detail=outcome.detail)
        return PreCommitResult(ok=True)

    return _hook


def _run_coroutine(coro: Awaitable[Any]) -> Any:
    """Run ``coro`` to completion from synchronous code.

    The request handlers are plain threads with no event loop, so
    :func:`asyncio.run` is the ordinary path; when a loop is already running
    in this thread (a test calling the core from async code) the coroutine
    runs on a fresh thread of its own instead.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)  # type: ignore[arg-type]
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()  # type: ignore[arg-type]


def _git_runner(worktrees_root: Path | None) -> Any:
    """The in-container planning runner, imported — the sidecar makes its
    worktrees exactly the way forge's own runner does, never a second way."""
    from forge.adapters.git.planning_runner import WorktreeGitRunner

    return WorktreeGitRunner(
        worktrees_root=worktrees_root, hook_timeout_s=GIT_HOOK_TIMEOUT_SECONDS
    )


def process_git_write_tree_request(
    payload: Any,
    *,
    config: ForgeConfig,
    check_runner: MergeRunner = run_merge_command,
    command_resolver: Callable[[], tuple[str, ...] | None] = resolve_check_command,
    normalizer_resolver: Callable[
        [], tuple[str, ...] | None
    ] = resolve_normalizer_command_for_checks,
    worktrees_root: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Validate and perform a ``/git/prepare-branch-and-write-tree`` payload.

    ``{repo, branch, files, message, checks, expected_head?, start_commit?}`` →
    on a permitted request a 200
    carrying ``{status, sha, checks, detail}``: ``status`` is the runner's
    (``success`` with the commit's ``sha``, or ``failed`` with ``detail``
    saying why — a check that refused the commit is a ``failed`` with the
    checks' outcomes beside it, data rather than a transport error); every
    declared check appears in ``checks`` in order, run or not. A refusal of
    the request itself is a 4xx with one plain sentence; a sidecar with no
    guardkit to run the checks is a 500 saying so, before any worktree is
    made. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    (
        feature_routing_id,
        feature_routing_required,
        feature_routing_receipt,
        routing_error,
    ) = _feature_routing_fields(payload, what="tree write")
    if routing_error is not None:
        return 400, {"error": routing_error}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    branch = payload.get("branch")
    error = _ref_error(branch, what="branch")
    if error:
        return 400, {"error": error}
    expected_head = payload.get("expected_head")
    if expected_head is not None:
        error = _ref_error(expected_head, what="expected_head")
        if error:
            return 400, {"error": error}
    # The named starting point (one true copy, item 1, 2026-09-21): the commit
    # a BRAND NEW branch is cut from. Shape-checked before git sees it, like
    # every other ref on these routes; a branch that already exists is
    # re-attached and never moved onto it.
    start_commit = payload.get("start_commit")
    if start_commit is not None:
        error = _ref_error(start_commit, what="start_commit")
        if error:
            return 400, {"error": error}
    files, error = _validate_files(payload.get("files"))
    if error or files is None:
        return 400, {"error": error}
    message = payload.get("message")
    if not isinstance(message, str) or not message.strip():
        return 400, {"error": "'message' is required (the commit message)"}
    checks, error = _parse_checks(payload.get("checks"))
    if error or checks is None:
        return 400, {"error": error}
    # The same two launch facts the merge and leg routes carry: the checks
    # declared here ARE the build system, run against a tree, so they are
    # launched the way every other call of it is — and a setting name on the
    # request is checked against the project's own declaration the same way.
    memory_project, launch_settings, launch_error, _bound_at = _launch_fields(
        payload, repo_path=repo_path, repo=str(payload.get("repo") or "") or None
    )
    if launch_error is not None:
        return 400, {"error": launch_error}

    command: tuple[str, ...] | None = None
    if any(check.name != NORMALIZER_CHECK_NAME for check in checks):
        command = command_resolver()
        if not command:
            return 500, {
                "error": (
                    "this sidecar has no guardkit command to run the declared "
                    f"checks with — set {GUARDKIT_PATH_ENV} to its path, put "
                    f"{GUARDKIT_BINARY_NAME} on the service's PATH, or install "
                    "guardkit beside the sidecar"
                )
            }
    normalizer_command: tuple[str, ...] | None = None
    if any(check.name == NORMALIZER_CHECK_NAME for check in checks):
        normalizer_command = normalizer_resolver()
        if not normalizer_command:
            return 500, {
                "error": (
                    "this sidecar cannot resolve guardkit's gherkin normalizer "
                    "module, so the spec leg's check cannot be run here — "
                    "install guardkit in the interpreter the sidecar runs "
                    "under, or provide a checkout with an importable "
                    "top-level installer package"
                )
            }

    outcomes: list[PreCommitCheckOutcome] = []
    hook = (
        _declared_checks_hook(
            checks,
            command=command or (),
            check_runner=check_runner,
            outcomes=outcomes,
            normalizer_command=normalizer_command,
            memory_project=memory_project,
            launch_settings=launch_settings,
            feature_routing_id=feature_routing_id,
            feature_routing_required=feature_routing_required,
            feature_routing_receipt=feature_routing_receipt,
        )
        if checks
        else None
    )
    logger.info(
        "forge-deploy-sidecar: writing %d file(s) onto %s in %s with %d declared "
        "check(s): %s",
        len(files),
        branch,
        repo_path,
        len(checks),
        ", ".join(c.name for c in checks) or "(none)",
    )
    try:
        result = _run_coroutine(
            _git_runner(worktrees_root).prepare_branch_and_write_tree(
                repo_path=str(repo_path),
                branch=str(branch),
                files=files,
                message=message,
                pre_commit=hook,
                expected_head=(
                    str(expected_head) if expected_head is not None else None
                ),
                start_commit=(
                    str(start_commit) if start_commit is not None else None
                ),
            )
        )
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {
            "error": f"sidecar git error: {type(exc).__name__}: {exc}",
            "status": "failed",
            "sha": None,
            "checks": [o.to_wire() for o in outcomes],
            "detail": "",
        }
    return 200, {
        "status": result.status,
        "sha": result.sha,
        "checks": [o.to_wire() for o in outcomes],
        "detail": result.stderr or "",
    }


def process_git_read_file_request(
    payload: Any,
    *,
    config: ForgeConfig,
    worktrees_root: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """``{repo, branch, file_path}`` → ``{content}`` (``null`` when the file
    is not on the branch), through the in-container runner's own read.
    Never raises."""
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    branch = payload.get("branch")
    error = _ref_error(branch, what="branch")
    if error:
        return 400, {"error": error}
    file_path = payload.get("file_path")
    error = _relative_path_error(file_path, what="file_path")
    if error:
        return 400, {"error": error}
    try:
        content = _run_coroutine(
            _git_runner(worktrees_root).read_file_from_branch(
                repo_path=str(repo_path), branch=str(branch), file_path=str(file_path)
            )
        )
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}
    return 200, {"content": content}


def process_git_rev_parse_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, ref}`` → ``{sha}`` (``null`` when the ref names no commit):
    ``git rev-parse --verify --quiet <ref>^{commit}``, one fixed argument
    list, no shell. Never raises."""
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    ref = payload.get("ref")
    # Admission verifies exactly one parent through this existing read door.
    parent_probe = isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{40}\^[12]", ref)
    error = None if parent_probe else _ref_error(ref, what="ref")
    if error:
        return 400, {"error": error}
    spec = str(ref) if str(ref).endswith("}") else f"{ref}^{{commit}}"
    try:
        # Through the one git helper (14 October 2026): a refusal or a
        # timeout carries only its fixed sentence, never git's own words.
        result = run_git(
            ["-C", str(repo_path), "rev-parse", "--verify", "--quiet", spec],
            timeout=GIT_REV_PARSE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}
    sha = result.stdout.strip() if result.returncode == 0 else ""
    return 200, {"sha": sha or None}


def process_git_list_files_on_branch_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, branch, under}`` → ``{files}``: the paths on ``branch`` under
    the folder ``under``, sorted; ``files`` is ``null`` when the branch names
    no commit. One fixed argument list, no shell, nothing written. Never
    raises."""
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    branch = payload.get("branch")
    error = _ref_error(branch, what="branch") or _relative_path_error(
        payload.get("under"), what="under"
    )
    if error:
        return 400, {"error": error}
    try:
        # Through the one git helper (14 October 2026); ``under`` is passed
        # as a literal file name, never a pattern.
        result = run_git(
            [
                "-C", str(repo_path), "ls-tree", "-r", "--name-only", "-z",
                str(branch) if str(branch).endswith("}") else f"{branch}^{{commit}}",
                "--", str(payload["under"]),
            ],
            timeout=GIT_REV_PARSE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}
    if result.returncode != 0:
        return 200, {"files": None}
    return 200, {"files": sorted(p for p in result.stdout.split("\0") if p)}


def _fetch_address_of(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    """The request's ``fetch_address``, checked: ``(address, None)``,
    ``(None, None)`` when none was sent, or ``(None, sentence)``.

    The coordinator sends the project's recorded address
    (``planning.fetch_addresses``) with each request (Forge git hardening,
    14 October 2026). It is never read from this sandbox's own settings file,
    which sits inside a project clone, and never from the clone's origin. The
    shape check is the coordinator's own; the sentence never repeats the
    value, which may hold a credential.
    """
    from forge.network_git import check_fetch_address

    sent = payload.get("fetch_address")
    if sent is None or (isinstance(sent, str) and not sent.strip()):
        return None, None
    if not isinstance(sent, str):
        return None, "'fetch_address' must be a string"
    door, error = _git_door_of(payload)
    if error:
        return None, error
    problem = check_fetch_address(sent, git_door=door)
    if problem:
        return None, problem
    return sent.strip(), None


def _git_door_of(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    """The request's ``git_door``, checked: ``(door, None)``, ``(None, None)``
    when none was sent, or ``(None, sentence)``.

    The coordinator sends its declared Git door (``planning.git_door``, 17
    October 2026) beside the fetch address, so an address through the door
    is taken here exactly as the coordinator's own settings took it. Like the
    address, it is never read from this sandbox's own settings file.
    """
    from forge.network_git import git_door_problem

    sent = payload.get("git_door")
    if sent is None or (isinstance(sent, str) and not sent.strip()):
        return None, None
    if not isinstance(sent, str):
        return None, "'git_door' must be a string"
    problem = git_door_problem(sent)
    if problem:
        return None, (
            f"'git_door' is not an http://<address>:<port>/ address: {problem} "
            "(the value is not repeated here)"
        )
    return sent, None


def process_git_remote_start_point_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, fetch_address}`` → ``{branch, commit, refusal}`` — the
    starting rule's answer.

    Fetches the project's RECORDED address (``fetch_address``, which the
    coordinator sends from ``planning.fetch_addresses``) into the factory's
    own copy inside this container, brings the commit into this repository's
    clone as ``refs/remotes/origin/<branch>``, and says which branch the
    remote calls its default and which commit it is at, through the same
    code the in-container venue runs
    (:func:`forge.deploy.candidate_tree.fetch_remote_start_point`), so both
    venues give the same answer and the same sentences. The clone's own
    origin is never asked; a request with no address is answered with a
    refusal that names the setting.

    A request this route refuses (an unknown repository key, a body that is
    not an object) is a 4xx with one plain sentence, as every git route here
    is. A remote that is missing, unreachable or nameless is NOT a 4xx: it is
    a 200 carrying ``refusal``, because it is an answer about the project
    rather than a fault in the request. Never raises.

    An optional ``branch`` (4 October 2026, a prepared feature's admission)
    also fetches that branch from the same remote and answers its commit as
    ``branch_commit``; a branch the remote does not have is a 200 refusal, an
    unusable name a 400. Without it the answer is exactly what it always was.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    branch = payload.get("branch")
    if branch is not None:
        error = _ref_error(branch, what="branch")
        if error:
            return 400, {"error": error}
    fetch_address, error = _fetch_address_of(payload)
    if error:
        return 400, {"error": error}
    git_door, _ = _git_door_of(payload)
    from forge.deploy.candidate_tree import fetch_remote_start_point

    try:
        answer = _run_coroutine(
            fetch_remote_start_point(
                repo_path,
                str(branch) if branch else None,
                fetch_address=fetch_address,
                repo=str(payload.get("repo") or "") or None,
                git_door=git_door,
            )
        )
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}
    logger.info(
        "forge-deploy-sidecar: the starting point for %s is %s",
        repo_path,
        f"{answer.branch} at {answer.commit}" if answer.ok else answer.refusal,
    )
    return 200, answer.to_wire()


def process_git_read_file_at_commit_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, commit, file_path}`` → ``{content, found, refusal}``.

    The project's own memory (item 2, 2026-09-21): read one file exactly as it
    is at one commit in the clone inside the sandbox, through the same code the
    in-container venue runs
    (:func:`forge.deploy.candidate_tree.read_file_at_commit`), so both venues
    give the same answer and the same sentences.

    A request this route refuses (an unknown repository key, a commit or path
    this service will not pass to git, a body that is not an object) is a 4xx
    with one plain sentence, as every git route here is. A file that is simply
    not in that commit is a 200 with ``found`` false and no refusal: it is an
    answer about the project rather than a fault in the request, and the caller
    is the one that decides what to say about it. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    commit = payload.get("commit")
    error = _ref_error(commit, what="commit")
    if error:
        return 400, {"error": error}
    file_path = payload.get("file_path")
    error = _relative_path_error(file_path, what="file_path")
    if error:
        return 400, {"error": error}
    # An ordinary file only (4 October 2026): the commit's tree entry is
    # checked and a symbolic link is refused, so a binding document cannot be
    # satisfied by a link's target name. Absent, the read is unchanged.
    ordinary_file_only = payload.get("ordinary_file_only") is True
    # The RAW read (4 October 2026, the one reading rule for a project's
    # documents): the entry's mode reported and the blob's exact bytes, strict
    # UTF-8. Absent, the read is unchanged.
    raw = payload.get("raw") is True
    # Existence and mode only, nothing read out of the blob (R7).
    mode_only = payload.get("mode_only") is True
    from forge.deploy.candidate_tree import read_file_at_commit

    try:
        answer = _run_coroutine(
            read_file_at_commit(
                repo_path,
                str(commit),
                str(file_path),
                ordinary_file_only=ordinary_file_only,
                raw=raw,
                mode_only=mode_only,
            )
        )
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}
    logger.info(
        "forge-deploy-sidecar: %s at %s in %s: %s",
        file_path,
        commit,
        repo_path,
        (
            "read"
            if answer.ok and answer.found
            else ("not in that commit" if answer.ok else answer.refusal)
        ),
    )
    return 200, answer.to_wire()


def process_git_list_tree_at_commit_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, commit}`` → ``{entries, refusal}``: every leaf of one commit's
    tree in the clone inside the sandbox, with its mode, type and object id,
    through the same code the in-container venue runs
    (:func:`forge.deploy.candidate_tree.list_tree_at_commit_sync`). Nothing is
    read out of any file, and nothing is written. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    commit = payload.get("commit")
    error = _ref_error(commit, what="commit")
    if error:
        return 400, {"error": error}
    from forge.deploy.candidate_tree import list_tree_at_commit_sync

    try:
        listing = list_tree_at_commit_sync(Path(repo_path), str(commit))
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}
    logger.info(
        "forge-deploy-sidecar: listed %s in %s: %s",
        commit,
        repo_path,
        f"{len(listing.entries or ())} entries" if listing.ok else listing.refusal,
    )
    return 200, listing.to_wire()


# ---------------------------------------------------------------------------
# The merge press's own git, made where the repository lives
# (sandbox first, 2026-09-07, rule 89)
# ---------------------------------------------------------------------------
#
# The merge word is one of Rich's three touches, and for a repository whose
# factory lives in its sandbox the branch the build made is in the clone in
# there — not in the copy of the repository on this side. So the press's own
# git comes here: the ancestry questions it asks before and after the merge,
# the lay-out of the branch's tree for the candidate check, and that tree's
# removal when the run ends. The branch look-up, main's commit and the tree
# ids are the existing ``/git/rev-parse`` route, which already answers a
# ``^{tree}`` revision.
#
# Each route acts on the repository its ``repo`` key names and on NO path the
# caller sends: the tree's place is derived here, from that repository's own
# path, exactly as :mod:`forge.deploy.candidate_tree` derives it on the other
# side. Refs and ids are shape-checked before git is started, and no shell is
# ever used.
#
# WHY THESE THREE ARE NOT GATED ON "AM I INSIDE A SANDBOX?", when the two
# ``/run`` shapes and the routing-law evidence are. Those three run or read a
# repository's OWN things — its test suite, its live-gate driver, its records
# — and running a repository's code on the host is the wall Rich's rule of
# 2026-09-07 puts up. These three run git and nothing else: a commit look-up,
# an ancestry question, and an archive of a commit extracted into a directory,
# with no repository code executed and no shell. They are the same class of
# thing as ``/git/rev-parse`` and ``/git/read-file-from-branch``, which the
# sidecar on the host has answered since L1 because the planning chain uses
# them. So the host sidecar answers these too, for the repositories it already
# serves, and gains no power it did not have.

#: The three routes.
GIT_IS_ANCESTOR_ROUTE: str = "/git/is-ancestor"
GIT_CANDIDATE_TREE_ROUTE: str = "/git/candidate-tree"
GIT_CANDIDATE_TREE_REMOVE_ROUTE: str = "/git/candidate-tree-remove"
GIT_AUTOBUILD_WORKTREE_INSPECT_ROUTE: str = "/git/autobuild-worktree-inspect"
GIT_AUTOBUILD_WORKTREE_RETIRE_ROUTE: str = "/git/autobuild-worktree-retire"
#: The frozen local copy of a mission's tip (missions, 17 October 2026):
#: ``forge/source/<build_id>`` made at a commit already in the clone, by the
#: prepared route's rule. The only write these routes make is that one ref.
GIT_SOURCE_BRANCH_ROUTE: str = "/git/source-branch"


def _feature_id_error(value: Any) -> str | None:
    """A plain sentence unless ``value`` is one plain feature id.

    The id becomes one directory name under the trees root, so it is held to
    the same shape every other id on these routes is: letters, digits and the
    three separators, and never a path.
    """
    if not isinstance(value, str) or not SAFE_NAME_PATTERN.match(value):
        return (
            "'feature_id' is required and must be a plain feature id (letters, "
            "digits, dots, dashes and underscores, no slashes); got "
            f"{value!r}"
        )
    return None


def process_git_is_ancestor_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, ancestor, descendant}`` → ``{is_ancestor}``.

    ``git merge-base --is-ancestor`` in this repository: ``true``, ``false``,
    or ``null`` when git could not say (a commit it does not know, or git not
    running), which is exactly the three answers the press's guards are
    written for. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    ancestor = payload.get("ancestor")
    error = _ref_error(ancestor, what="ancestor")
    if error:
        return 400, {"error": error}
    descendant = payload.get("descendant")
    error = _ref_error(descendant, what="descendant")
    if error:
        return 400, {"error": error}
    try:
        # Through the one git helper (14 October 2026).
        result = run_git(
            [
                "-C",
                str(repo_path),
                "merge-base",
                "--is-ancestor",
                str(ancestor),
                str(descendant),
            ],
            timeout=GIT_REV_PARSE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}
    if result.returncode == 0:
        return 200, {"is_ancestor": True}
    if result.returncode == 1:
        return 200, {"is_ancestor": False}
    return 200, {
        "is_ancestor": None,
        "detail": (
            f"git could not say whether {ancestor} is in {descendant} "
            f"(it exited {result.returncode})"
        ),
    }


def process_git_source_branch_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, build_id, commit}`` → ``{branch, commit, refusal}``.

    ``forge/source/<build_id>`` at ``commit`` in this repository, by
    :func:`forge.deploy.candidate_tree.make_source_branch_sync` — the very
    code the in-container venue runs: the commit must already be in the
    clone (it is never fetched), the branch is forced so a stale one is put
    back, and the answer is what the branch resolves to afterwards. A refusal
    about the repository is a 200 with ``refusal``. Never raises.
    """
    from forge.deploy.candidate_tree import make_source_branch_sync

    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    build_id = payload.get("build_id")
    if not isinstance(build_id, str) or not SAFE_NAME_PATTERN.match(build_id):
        return 400, {
            "error": (
                "'build_id' is required and must be a plain build id (letters, "
                f"digits, dots, dashes and underscores); got {build_id!r}"
            )
        }
    commit = payload.get("commit")
    if not isinstance(commit, str) or not commit.strip():
        return 400, {"error": "'commit' is required, as text"}
    return 200, make_source_branch_sync(repo_path, build_id, commit).to_wire()


def process_git_candidate_tree_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, feature_id, sha}`` → ``{path, tree, exclude_written}``.

    Lays the tree of ``sha`` out at ``<clone>/.forge-candidates/<feature id>``
    with the very code the in-container venue runs
    (:func:`forge.deploy.candidate_tree.materialise_candidate_tree`), keeps
    that directory out of the clone's eyes first, and answers the commit's
    tree id so the caller need not ask twice.

    A lay-out that fails leaves nothing behind and comes back as a 400 with
    git's own words: it is an answer about this repository, not a transport
    failure. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    feature_id = payload.get("feature_id")
    error = _feature_id_error(feature_id)
    if error:
        return 400, {"error": error}
    sha = payload.get("sha")
    error = _ref_error(sha, what="sha")
    if error:
        return 400, {"error": error}

    from forge.deploy.candidate_tree import (
        CandidateTreeError,
        ensure_candidate_trees_excluded,
        git_rev_parse,
        materialise_candidate_tree,
    )

    logger.info(
        "forge-deploy-sidecar: laying %s's tree out for %s in %s",
        sha,
        feature_id,
        repo_path,
    )
    try:
        excluded = _run_coroutine(ensure_candidate_trees_excluded(repo_path))
        laid_out = _run_coroutine(
            materialise_candidate_tree(repo_path, str(feature_id), str(sha))
        )
        tree = _run_coroutine(git_rev_parse(repo_path, f"{sha}^{{tree}}"))
    except CandidateTreeError as exc:
        return 400, {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}
    return 200, {
        "path": str(laid_out),
        "tree": tree,
        "exclude_written": excluded,
    }


def process_git_candidate_tree_remove_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, feature_id}`` → ``{removed, path}``.

    Removes ``<clone>/.forge-candidates/<feature id>``. A tree that is already
    gone is a removal that succeeded — the press calls this on every ending,
    including endings where nothing was ever laid out. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    feature_id = payload.get("feature_id")
    error = _feature_id_error(feature_id)
    if error:
        return 400, {"error": error}

    from forge.deploy.candidate_tree import (
        CandidateTreeError,
        candidate_tree_path,
        remove_candidate_tree,
    )

    try:
        path = candidate_tree_path(repo_path, str(feature_id))
    except CandidateTreeError as exc:
        return 400, {"error": str(exc)}
    logger.info("forge-deploy-sidecar: removing the candidate tree at %s", path)
    try:
        removed = _run_coroutine(remove_candidate_tree(path))
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}
    return 200, {"removed": bool(removed), "path": str(path)}


# ---------------------------------------------------------------------------
# The review preview's six routes (web readiness W7, 12 October 2026)
# ---------------------------------------------------------------------------
#
# A preview's join, its link check, its evidence and its removal all happen
# where the repository and its Docker engine are: in this sandbox. The work
# itself is in :mod:`forge.deploy.review_preview`; this adapter only applies
# the laws every route here keeps — the repository is a known key (LAW 1),
# the work happens only inside a sandbox (as LAW 11's routes), and the
# project's profile, read at its committed HEAD, decides which ports the link
# check may reach and whether a preview may be started at all. Removal and
# the evidence read never need the switch, so a preview switched off later
# is still cleaned up. Only resources labelled ``forge.preview.lease`` with
# the request's exact lease id are ever removed.


def process_preview_request(
    route: str, payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """One ``/preview/...`` request. Never raises."""
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    if not sidecar_is_inside_sandbox():
        return 400, {"error": _not_inside_a_sandbox("review preview", verb="prepare")}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    profile, _why = profile_at_commit(repo_path)
    preview = getattr(profile, "preview", None) if profile is not None else None
    switched_on = preview is not None and preview.enabled
    if route in PREVIEW_ROUTES_NEEDING_THE_SWITCH and not switched_on:
        return 400, {
            "error": (
                f"{payload.get('repo')}'s committed deploy profile does not switch "
                "a review preview on, so none is started here"
            )
        }
    ports: frozenset[int] = frozenset()
    if switched_on:
        # The link check reaches the ports this sandbox publishes for the
        # repository's previews: its own preview_ports when its entry names
        # them (one sandbox per project, 18 October 2026), else the profile's.
        from forge.config.sandboxes import sandboxes_of

        own, _refused = sandbox_preview(
            str(payload.get("repo") or ""), preview, sandboxes_of(config), profile=profile
        )
        ports = frozenset(slot.port for slot in own.slots) if own is not None else frozenset()
    return serve_preview_operation(route, payload, repo_path=repo_path, slot_ports=ports)


def _autobuild_worktree_request(
    payload: Any, *, config: ForgeConfig, retire: bool
) -> tuple[int, dict[str, Any]]:
    """Inspect or retire one exact configured autobuild worktree.

    The repository key resolves the Git repository. The requested path is
    accepted only when it is exactly ``<FORGE_AUTOBUILD_WORKTREE_BASE>/<build
    id>``; the shared lifecycle helper then derives every nested removal from
    Git's own registrations.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    build_id = payload.get("build_id")
    if not isinstance(build_id, str) or not SAFE_NAME_PATTERN.match(build_id):
        return 400, {"error": "'build_id' must be one safe path segment"}
    path = payload.get("path")
    if not isinstance(path, str) or not path.strip():
        return 400, {"error": "'path' is required"}

    from forge.subagents.autobuild_worktree_lifecycle import (
        DEFAULT_AUTOBUILD_WORKTREE_BASE,
        FORGE_AUTOBUILD_WORKTREE_BASE_ENV,
        inspect_autobuild_worktree,
        retire_autobuild_worktree,
    )

    base = Path(
        os.environ.get(FORGE_AUTOBUILD_WORKTREE_BASE_ENV, "").strip()
        or DEFAULT_AUTOBUILD_WORKTREE_BASE
    ).expanduser()
    if not retire:
        return 200, inspect_autobuild_worktree(
            repo=repo_path, base=base, build_id=build_id, path=Path(path)
        )
    expected = payload.get("expected")
    if not isinstance(expected, dict):
        return 400, {"error": "'expected' retained worktree identity is required"}
    retired = retire_autobuild_worktree(
        repo=repo_path,
        base=base,
        build_id=build_id,
        path=Path(path),
        expected=expected,
    )
    # A git command in it raised instead of answering (15 October 2026): a
    # 5xx, which every caller reads as no answer.
    if retired.get("git_raised"):
        return 500, {
            "error": "sidecar git error: a git command raised during the retirement",
            **retired,
        }
    return 200, retired


def process_git_autobuild_worktree_inspect_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    return _autobuild_worktree_request(payload, config=config, retire=False)


def process_git_autobuild_worktree_retire_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    return _autobuild_worktree_request(payload, config=config, retire=True)


# ---------------------------------------------------------------------------
# The fix journey's tree and its receipts, made where the repository lives
# (sandbox first, 2026-09-07, rules 76 and 77)
# ---------------------------------------------------------------------------
#
# The conductor used to cut a fix journey's worktree with git inside
# forge-prod, against the operator's bind-mounted checkout, and to copy that
# tree's receipts out with the container's own filesystem. For a repository
# that has a sandbox neither is possible any more, and neither should be:
# nothing the factory runs on a repository runs on the host. These three
# routes are the same work, done inside the sandbox, on the factory's clone.
#
# LAW 10 (the worktree routes' own): the routes act on the given repository's
# path and on nothing else. A journey tree is
# ``<repo>/.forge/worktrees/<build id>`` — one directory, directly under that
# one parent — and a path that is not exactly that shape is refused before
# git is started. The work itself is the conductor's own module, imported,
# so the two sides cannot drift apart.

#: The three routes, and the fix journey's commit count (2026-09-08).
GIT_WORKTREE_ADD_ROUTE: str = "/git/worktree-add"
GIT_WORKTREE_REMOVE_ROUTE: str = "/git/worktree-remove"
GIT_WORKTREE_COMMIT_COUNT_ROUTE: str = "/git/worktree-commit-count"
RECEIPTS_EXPORT_ROUTE: str = "/receipts/export"

#: The shape a build id, a stage name or a worktree leaf may have before it
#: is joined to a path or put in a directory name: letters, digits and the
#: three separators the estate's own ids use. No slash, no dot, so ``..`` and
#: a second path component are both impossible by construction.
SAFE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _worktree_path_error(
    repo_path: Path, value: Any, *, what: str = "path"
) -> str | None:
    """LAW 10 — a plain sentence unless ``value`` is this repository's own
    journey-tree path (``<repo>/.forge/worktrees/<leaf>``)."""
    if not isinstance(value, str) or not value.strip():
        return (
            f"'{what}' is required (the journey worktree's path, "
            "<repo>/.forge/worktrees/<build id>)"
        )
    from forge.cli._conductor_worktree import WORKTREES_DIR

    wanted = os.path.normpath(os.path.abspath(value))
    parent = os.path.normpath(os.path.abspath(str(repo_path / WORKTREES_DIR)))
    leaf = os.path.basename(wanted)
    if os.path.dirname(wanted) != parent or not SAFE_NAME_PATTERN.match(leaf):
        return (
            f"'{what}' {value!r} is not a journey worktree of this repository — "
            f"the sidecar acts on {parent}/<build id> and on no other path"
        )
    return None


def process_git_worktree_add_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """Validate and perform a ``/git/worktree-add`` payload.

    ``{repo, path, branch, base_ref}`` → on a permitted request a 200 carrying
    ``{status, path, branch, base_ref, reused, detail}``: ``status`` is
    ``success`` when the tree is there (``reused`` says whether it was
    already), or ``failed`` with ``detail`` saying in one sentence why not — a
    collision or a base branch nobody made is an answer, not a transport
    error. A refusal of the request itself is a 400 with one plain sentence.
    Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    # The caller may name the folder by its own NAME rather than by a path.
    # A repository that lives in a sandbox has a path in here that has nothing
    # to do with the path the coordinator knows it by, so a caller that cannot
    # know this side's path sends the name and this service builds the path
    # from the repository it already resolved.
    leaf = payload.get("leaf")
    if leaf is not None and not payload.get("path"):
        if not isinstance(leaf, str) or not SAFE_NAME_PATTERN.match(leaf):
            return 400, {
                "error": (
                    "'leaf' is the working folder's own name — letters, "
                    "digits, dots, dashes and underscores, no slash; got "
                    f"{leaf!r}"
                )
            }
        from forge.cli._conductor_worktree import WORKTREES_DIR

        payload = dict(payload)
        payload["path"] = str(repo_path / WORKTREES_DIR / leaf)
    error = _worktree_path_error(repo_path, payload.get("path"))
    if error:
        return 400, {"error": error}
    branch = payload.get("branch")
    error = _ref_error(branch, what="branch")
    if error:
        return 400, {"error": error}
    from forge.cli._conductor_worktree import (
        JOURNEY_BASE_REF,
        cut_worktree_in_checkout,
    )

    base_ref = payload.get("base_ref") or JOURNEY_BASE_REF
    error = _ref_error(base_ref, what="base_ref")
    if error:
        return 400, {"error": error}

    build_id = os.path.basename(os.path.normpath(str(payload["path"])))
    logger.info(
        "forge-deploy-sidecar: cutting %s in %s on %s off %s",
        build_id,
        repo_path,
        branch,
        base_ref,
    )
    try:
        cut = _run_coroutine(
            cut_worktree_in_checkout(
                checkout=repo_path,
                build_id=build_id,
                branch=str(branch),
                base_ref=str(base_ref),
            )
        )
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {
            "error": f"sidecar git error: {type(exc).__name__}: {exc}",
            "status": "failed",
            "path": None,
            "reused": False,
            "detail": "",
        }
    # GIT GAVE NO ANSWER THAT COULD BE READ (15 October 2026): a 5xx, which
    # every caller reads as no answer — never an answered "failed".
    if not cut.ok and not cut.confirmed:
        return 500, {
            "error": f"sidecar git error: {cut.reason}",
            "status": "failed",
            "path": cut.path or None,
            "reused": False,
        }
    return 200, {
        "status": "success" if cut.ok else "failed",
        "path": cut.path or None,
        "branch": cut.branch,
        "base_ref": cut.base_ref,
        "reused": bool(cut.reused),
        "detail": cut.reason,
    }


def process_git_worktree_remove_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """Validate and perform a ``/git/worktree-remove`` payload.

    ``{repo, leaf}`` or ``{repo, path}`` → ``{status, path, detail}``. A path
    that is already gone is a success: there is nothing left to remove, and a
    second call must be safe. Never raises.

    ``leaf`` (8 October 2026) is the folder's own name, exactly as
    ``/git/worktree-add`` takes it: the path is built here, from the
    repository this service resolved, because the coordinator knows a
    sandboxed repository by a different path. Sending its own path made every
    merge's clean-up a 400 and left each ``integration-FEAT-*`` folder behind
    (FEAT-A804, window 12). The full ``path`` form is still accepted for older
    callers, under the same rule as before.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    leaf = payload.get("leaf")
    if leaf is not None and not payload.get("path"):
        if not isinstance(leaf, str) or not SAFE_NAME_PATTERN.match(leaf):
            return 400, {
                "error": (
                    "'leaf' is the working folder's own name — letters, "
                    "digits, dots, dashes and underscores, no slash; got "
                    f"{leaf!r}"
                )
            }
        from forge.cli._conductor_worktree import WORKTREES_DIR

        payload = dict(payload)
        payload["path"] = str(repo_path / WORKTREES_DIR / leaf)
    error = _worktree_path_error(repo_path, payload.get("path"))
    if error:
        return 400, {"error": error}

    from forge.cli._conductor_worktree import remove_journey_worktree

    worktree = str(payload["path"])
    logger.info("forge-deploy-sidecar: removing the worktree at %s", worktree)
    try:
        removed = _run_coroutine(remove_journey_worktree(worktree=worktree))
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {
            "error": f"sidecar git error: {type(exc).__name__}: {exc}",
            "status": "failed",
            "path": worktree,
            "detail": "",
        }
    # GIT GAVE NO ANSWER THAT COULD BE READ (15 October 2026): a 5xx.
    if not removed.ok and not removed.confirmed:
        return 500, {
            "error": f"sidecar git error: {removed.reason}",
            "status": "failed",
            "path": removed.path,
            "detail": removed.reason,
        }
    return 200, {
        "status": "success" if removed.ok else "failed",
        "path": removed.path,
        "detail": removed.reason,
    }


def process_git_worktree_commit_count_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, path, base}`` → ``{count, head}`` — did this fix journey
    actually commit anything?

    The thirteenth seam (2026-09-08). The conductor asks this question at the
    end of every fix journey, and it used to ask it by running git itself,
    against the journey worktree. For a repository whose factory lives in its
    sandbox that worktree is inside the sandbox and forge cannot see it, so
    the journey died with a "file not found" one step short of its card. The
    question comes here instead, the way the tree's cutting and the legs
    already do.

    Two fixed git commands in the tree the caller names: ``rev-list --count
    <base>..HEAD`` for the number, and ``rev-parse HEAD`` for the commit the
    count was taken at (an answer the caller can put in a log and check
    later). No shell, no repository code, nothing written.

    LAW 10 applies unchanged: the path must be this repository's own journey
    worktree and nothing else, and ``base`` is shape-checked exactly like
    every other ref this sidecar passes to git. A request that breaks either
    rule is a 400 with one plain sentence; git failing to answer is a 500
    saying so, because a probe that cannot answer must never be read as "this
    journey changed nothing". Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    error = _worktree_path_error(repo_path, payload.get("path"))
    if error:
        return 400, {"error": error}
    worktree = os.path.normpath(os.path.abspath(str(payload["path"])))
    if not os.path.isdir(worktree):
        return 400, {
            "error": (
                f"the journey worktree {worktree} is not there, so there are "
                "no commits to count in it"
            )
        }
    base = payload.get("base")
    error = _ref_error(base, what="base")
    if error:
        return 400, {"error": error}

    def _git(*args: str) -> "subprocess.CompletedProcess[str]":
        # Through the one git helper (14 October 2026).
        return run_git(["-C", worktree, *args], timeout=GIT_REV_PARSE_TIMEOUT_SECONDS)

    try:
        counted = _git("rev-list", "--count", f"{base}..HEAD")
        head = _git("rev-parse", "HEAD") if counted.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}

    if counted.returncode != 0:
        # Only the helper's fixed sentence: git's own words, and anything a
        # failed command printed, never reach the answer (14 October 2026).
        detail = (counted.stderr or "").strip() or failure_sentence(
            "rev-list", counted.returncode
        )
        return 500, {
            "error": (
                f"git could not count {base}..HEAD in {worktree} "
                f"(it exited {counted.returncode}): {detail}"
            )
        }
    raw = (counted.stdout or "").strip()
    try:
        count = int(raw)
    except (TypeError, ValueError):
        return 500, {
            "error": (
                f"git rev-list --count answered {raw!r} for {base}..HEAD in "
                f"{worktree}, which is not a number"
            )
        }
    sha = (head.stdout or "").strip() if head is not None and head.returncode == 0 else ""
    return 200, {"count": count, "head": sha or None}


# ---------------------------------------------------------------------------
# WHAT THIS BRANCH CHANGED, READ WHERE THE REPOSITORY LIVES
# (the specification fence, Rich's ruling 2026-09-09, rule 88)
# ---------------------------------------------------------------------------
#
# The merge-ready checkpoint refuses to card a branch that rewrote the files
# the repository calls its specification, or a line recording somebody's
# approval. To do that it has to read the branch's own changes, and for a
# repository whose factory lives in its sandbox that branch is in the clone in
# there. So the reading comes here, exactly as the commit count and the
# worktree's own cutting already do.
#
# This route runs git and nothing else — two diffs, fixed argument lists, no
# shell, nothing written, no repository code executed. It is the same class of
# thing as ``/git/rev-parse`` and ``/git/worktree-commit-count`` and is gated
# the same way: LAW 1 resolves the repository from its key, LAW 10 holds the
# path to this repository's own journey worktree, and the base is shape-checked
# like every other ref before git sees it. It is deliberately NOT gated on "am
# I inside a sandbox?", for the reason written above the ancestry routes: that
# wall is about running a repository's OWN code, and this runs none.
#
# It answers with what git printed, not with a verdict. The rules — which
# paths are the specification, what a recorded approval line looks like — live
# in one place, :mod:`forge.pipeline.merge_ready_checkpoint`, so the sandbox
# answer and the host answer are judged by the same code and cannot drift.

#: The route.
GIT_WORKTREE_CHANGED_FILES_ROUTE: str = "/git/worktree-changed-files"

#: How long the two diffs may take. Longer than a rev-parse (a diff over a
#: long branch is real work) and far short of anything a person waits for.
GIT_BRANCH_DIFF_TIMEOUT_SECONDS: float = 120.0

#: How much of either diff is carried back: 512 KiB each. A name list and a
#: patch already filtered to the lines holding the approval word are both
#: small; anything past this is cut and the answer SAYS it was cut, because a
#: refusal that missed the line it was looking for is worse than an honest
#: "this could not be read whole".
GIT_BRANCH_DIFF_LIMIT_BYTES: int = 512 * 1024


def process_git_worktree_changed_files_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, path, base}`` → the branch's three readings.

    Three fixed diffs in the journey worktree the caller names, all against
    ``<base>...HEAD`` — the three-dot form, so what comes back is what THIS
    branch changed and never what its base has moved on to since — and a
    ``rev-parse HEAD`` saying which commit was read:

    * ``diff --name-status -M -z`` — which files changed, with renames
      detected, so the refusal can say "renamed to" rather than "deleted" and
      "added" about the same file. ``-z`` so a path with a space or a tab in
      it comes back exactly as git wrote it.
    * ``diff -U0 --no-renames -G <the approval word>`` — the lines the branch
      adds or removes in files whose change touches that word. Renames are
      turned OFF here on purpose: with them on, a file moved wholesale carries
      no changed lines at all and an approval carried along with it would be
      invisible. With them off the move is a removal and an addition, which is
      what it is.
    * ``diff -U0 -M -G <the test words>`` — the same again for the words that
      could be a test function or an assertion, which is what the count on
      the merge card is read from (Rich's ruling, 2026-09-10). This is the
      one the route was WIDENED for rather than answered beside: the caller
      needs the diff's own LINES and this route already had the branch open,
      so a second walk of the branch would have been a second answer to a
      question already being asked. Renames stay ON here, because a test file
      that only moved has lost nothing and must not be counted as if it had.

    ``test_patch`` can NEVER refuse anything: it is a report on the card. A
    diff too long to carry, one git could not answer, and one git could not
    be run at all — every one of those comes back empty, with
    ``test_patch_truncated`` true and a 200 beside the other two readings.
    That is why it is taken outside their ``try``: an exception in there is a
    500, and the caller reads a 500 as a reason to refuse the branch.
    ``truncated`` keeps meaning exactly what it always meant — the two
    readings the fence refuses on could not be read whole.

    A 400 is a refusal of the request; a 500 is git failing to answer, which
    the caller must read as "this could not be read" and never as "this branch
    changed nothing". Never raises.
    """
    from forge.pipeline.merge_ready_checkpoint import (
        APPROVAL_MARKER,
        TEST_CHANGE_MARKER,
    )

    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    error = _worktree_path_error(repo_path, payload.get("path"))
    if error:
        return 400, {"error": error}
    worktree = os.path.normpath(os.path.abspath(str(payload["path"])))
    if not os.path.isdir(worktree):
        return 400, {
            "error": (
                f"the journey worktree {worktree} is not there, so what its "
                "branch changed cannot be read"
            )
        }
    base = payload.get("base")
    error = _ref_error(base, what="base")
    if error:
        return 400, {"error": error}

    def _git(*args: str) -> "subprocess.CompletedProcess[str]":
        # Through the one git helper (14 October 2026).
        return run_git(
            ["-c", "core.quotepath=false", "-C", worktree, *args],
            timeout=GIT_BRANCH_DIFF_TIMEOUT_SECONDS,
        )

    span = f"{base}...HEAD"
    try:
        names = _git("diff", "--name-status", "-M", "-z", span)
        patch = (
            _git("diff", "-U0", "--no-color", "--no-renames", f"-G{APPROVAL_MARKER}", span)
            if names.returncode == 0
            else None
        )
        head = _git("rev-parse", "HEAD") if names.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"}

    # THE TEST DIFF IS TAKEN ON ITS OWN, outside the try above, because the
    # caller reads a 500 from here as "this could not be read" and refuses the
    # branch on it. The count this feeds is a line on a card and may never do
    # that, so anything this call raises is caught here and answered as an
    # empty test_patch, exactly like a git that exits non-zero.
    tests: "subprocess.CompletedProcess[str] | None" = None
    if names.returncode == 0:
        try:
            tests = _git(
                "diff", "-U0", "--no-color", "-M", f"-G{TEST_CHANGE_MARKER}", span
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning(
                "the test count: reading what %s changed in the tests of %s "
                "raised %s: %s — the answer says so and carries nothing",
                span,
                worktree,
                type(exc).__name__,
                exc,
            )

    for label, result in (("the changed files", names), ("the approval lines", patch)):
        if result is not None and result.returncode != 0:
            # Only the helper's fixed sentence: git's own words, and anything
            # a failed command printed, never reach the answer (14 October
            # 2026).
            detail = (result.stderr or "").strip() or failure_sentence(
                "diff", result.returncode
            )
            return 500, {
                "error": (
                    f"git could not read {label} of {span} in {worktree} "
                    f"(it exited {result.returncode}): {detail}"
                )
            }

    name_status = names.stdout or ""
    approval_patch = (patch.stdout if patch is not None else "") or ""
    truncated = (
        len(name_status.encode("utf-8")) > GIT_BRANCH_DIFF_LIMIT_BYTES
        or len(approval_patch.encode("utf-8")) > GIT_BRANCH_DIFF_LIMIT_BYTES
    )
    # The test diff stands apart from the two above: a git that could not
    # answer it, or an answer too long to carry, is said plainly and carries
    # nothing, because the count it feeds is a line on a card and may never
    # stop a journey.
    test_patch = (
        (tests.stdout or "") if tests is not None and tests.returncode == 0 else ""
    )
    test_patch_truncated = (
        tests is None
        or tests.returncode != 0
        or len(test_patch.encode("utf-8")) > GIT_BRANCH_DIFF_LIMIT_BYTES
    )
    sha = (head.stdout or "").strip() if head is not None and head.returncode == 0 else ""
    return 200, {
        "name_status": name_status[:GIT_BRANCH_DIFF_LIMIT_BYTES],
        "approval_patch": approval_patch[:GIT_BRANCH_DIFF_LIMIT_BYTES],
        "truncated": truncated,
        "test_patch": "" if test_patch_truncated else test_patch,
        "test_patch_truncated": test_patch_truncated,
        "head": sha or None,
    }


# ---------------------------------------------------------------------------
# What a FINISHED BUILD's branch changed, for the merge card's scope line
# (the planner fix, 2026-09-15)
# ---------------------------------------------------------------------------
#
# The route above answers for a FIX JOURNEY's worktree: one exact path under
# <repo>/.forge/worktrees/<leaf>, with the span fixed at <base>...HEAD. A
# routine build has no such worktree — the column is empty on every one of
# them — and its question is main...autobuild/FEAT-XXXX in the clone root,
# which that route cannot express. So this is one more git question rather
# than a widening of that one, and the fix journey's route is left alone.
#
# It runs read-only git and nothing else: two diffs and two file reads, fixed
# argument lists, no shell, nothing written, no repository code executed. LAW
# 1 resolves the repository from its key and both refs are shape-checked
# before git sees them, exactly as every other git route does it.
#
# The work itself is forge's own module, imported, so the answer from inside
# a sandbox and the answer taken on this side cannot drift apart. It answers
# with what git printed and judges nothing: the comparing is done by
# forge.pipeline.scope_report, in one place, for both venues.
#
# A reading that failed comes back as a 200 carrying an 'error' sentence, NOT
# a 500. The line this feeds is a report on a card and may never refuse a
# merge, and the caller's own reading of "this could not be read here" is
# what the card then says.

#: The route.
GIT_BRANCH_SCOPE_ROUTE: str = "/git/branch-scope"


def process_git_branch_scope_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, base, head, feature_id}`` → what that branch changed and added,
    plus the plan of record behind it.

    A 400 is a refusal of the request itself — an unknown repository, a ref
    that is not a ref, a feature id that is not one. Everything else is a 200,
    with ``error`` set when git could not answer. Never raises.
    """
    from forge.pipeline.branch_scope import read_branch_scope, reading_to_answer

    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    base = payload.get("base")
    error = _ref_error(base, what="base")
    if error:
        return 400, {"error": error}
    head = payload.get("head")
    error = _ref_error(head, what="head")
    if error:
        return 400, {"error": error}
    feature_id = payload.get("feature_id")
    if not isinstance(feature_id, str) or not SAFE_NAME_PATTERN.match(feature_id):
        return 400, {
            "error": (
                "'feature_id' is required and must be a plain identifier "
                "(letters, digits, dots, dashes and underscores)"
            )
        }
    logger.info(
        "forge-deploy-sidecar: reading what %s changed against %s in %s for %s",
        head,
        base,
        repo_path,
        feature_id,
    )
    reading = read_branch_scope(
        repo_root=repo_path, base=str(base), head=str(head), feature_id=feature_id
    )
    return 200, reading_to_answer(reading)


def process_receipts_export_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """Validate and perform a ``/receipts/export`` payload.

    ``{build_id, stage, worktree, extra_files}`` → ``{status, stage_key, dest,
    families, files}``: the fix journey's own receipts export, run here, so
    the tree it copies from never leaves the sandbox and what it writes lands
    under the receipts root forge resolves (``FORGE_RECEIPTS_DIR``), which is
    mounted read-write and is the same directory forge-prod reads.

    ``extra_files`` is the small text the conductor writes beside the copied
    families (the turn's rationale); each name must be a plain file name.

    The worktree must be inside one of the repositories this sidecar knows,
    for the same reason the git routes fence their paths: the sidecar copies
    from where the factory works and from nowhere else. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    build_id = payload.get("build_id")
    if not isinstance(build_id, str) or not SAFE_NAME_PATTERN.match(build_id):
        return 400, {
            "error": (
                "'build_id' is required and must be a plain build id (letters, "
                f"digits, dots, dashes and underscores); got {build_id!r}"
            )
        }
    stage = payload.get("stage")
    if not isinstance(stage, str) or not SAFE_NAME_PATTERN.match(stage):
        return 400, {
            "error": (
                "'stage' is required and must be a plain stage name; got "
                f"{stage!r}"
            )
        }
    worktree = payload.get("worktree")
    if not isinstance(worktree, str) or not worktree.strip():
        return 400, {"error": "'worktree' is required (the tree to export from)"}
    wanted = os.path.normpath(os.path.abspath(worktree))
    inside = any(
        _is_inside(wanted, os.path.normpath(os.path.abspath(str(root))))
        for root in config.planning.target_repo_paths.values()
    )
    if not inside:
        known = ", ".join(sorted(config.planning.target_repo_paths)) or "(none)"
        return 400, {
            "error": (
                f"'worktree' {worktree!r} is not inside any repository this "
                f"sidecar knows ({known}), so there is nothing here to export "
                "receipts from"
            )
        }
    extra_files, error = _validate_extra_files(payload.get("extra_files"))
    if error:
        return 400, {"error": error}

    from forge.pipeline.fix_journey_receipts import export_stage_receipts

    logger.info(
        "forge-deploy-sidecar: exporting %s receipts for %s from %s",
        stage,
        build_id,
        wanted,
    )
    try:
        result = export_stage_receipts(
            build_id=build_id,
            stage=stage,
            worktree_path=wanted,
            extra_files=extra_files or None,
        )
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {"error": f"sidecar receipts error: {type(exc).__name__}: {exc}"}
    dest = str(result.dest)
    families = list(result.families)
    return 200, {
        "status": "success" if result.ok else "failed",
        "stage_key": result.stage_key,
        "dest": dest,
        "families": families,
        "files": [f"{dest}/{name}" for name in families]
        + [f"{dest}/{name}" for name in sorted(extra_files or {})],
    }



def _is_inside(candidate: str, root: str) -> bool:
    """Containment by path components, never by ``startswith``."""
    try:
        return os.path.commonpath([candidate, root]) == root
    except ValueError:  # pragma: no cover — different drives (win32)
        return False


def _validate_extra_files(raw: Any) -> tuple[dict[str, str], str | None]:
    """The small text files written beside the copied families."""
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return {}, "'extra_files' must be a JSON object of file name → text"
    out: dict[str, str] = {}
    for name, text in raw.items():
        if not isinstance(name, str) or not SAFE_NAME_PATTERN.match(name):
            return {}, (
                f"'extra_files' name {name!r} must be a plain file name "
                "(letters, digits, dots, dashes and underscores)"
            )
        if not isinstance(text, str):
            return {}, f"'extra_files' value for {name!r} must be text"
        out[name] = text
    return out, None


# ---------------------------------------------------------------------------
# The fix journey's legs, run where the repository lives (rule 75)
# ---------------------------------------------------------------------------
#
# A journey's review and work legs (``guardkit task-review``, ``guardkit
# task-work``) install and run the repository's own code, so for a repository
# with a sandbox they run inside it. The sidecar already carried the merge
# word's one command; this route carries those two, and nothing else.
#
# LAW 11 (the leg route's own): the subcommand is one of two words; the
# working directory is a journey worktree of the repository named, and no
# other directory; the arguments are passed as one fixed argument list with
# no shell, exactly as the merge's are; the exit code is data, because "the
# leg ran and failed" is an answer.
#
# A leg is given what it would have been given in the container: the
# conductor's forward-context paths, the ``--context`` flags the
# repository's own manifest asks for (read HERE, against the tree the leg
# runs in), and ``--nats`` when the caller wants progress messages. The
# answer carries the whole of stdout, whether the leg was stopped at its
# wall, and anything the manifest reading had to say — so the caller can
# read the leg's own findings out of it exactly as it reads a leg that ran
# in the container.

#: The route.
GUARDKIT_LEG_ROUTE: str = "/guardkit-leg"

#: STOPPING A RUNNING LEG (19 October 2026). ``forge cancel`` ends a fix
#: journey from outside; the coordinator then frees the build's place, but the
#: leg it had sent here kept running to its end, up to half an hour of model
#: time, because a client that hangs up does nothing to a request in progress
#: here. ``POST /guardkit-leg/cancel`` with ``{"build": "<build id>"}`` (what
#: the coordinator sends: every leg request carries its build) or ``{"leg":
#: <n>}`` (the number ``GET /busy`` lists for a leg) stops that leg's process
#: group, and the group of every process it started (GuardKit starts a
#: project's test commands in sessions of their own): TERM, then KILL after
#: :data:`LEG_CANCEL_GRACE_SECONDS`. A leg is listed from the moment its
#: request is admitted, so a cancel that lands before its process starts
#: means it never starts. A finished leg is never signalled (see
#: :class:`forge.executor.programs.StoppableRun`). The leg's own request then
#: answers as it always does, with ``"cancelled": true`` added. A build or
#: number with no leg running here is refused in one sentence.
GUARDKIT_LEG_CANCEL_ROUTE: str = "/guardkit-leg/cancel"

#: How long a cancelled leg is given to stop on TERM before it is killed.
LEG_CANCEL_GRACE_SECONDS: float = 5.0

#: The only two subcommands this route will carry.
LEG_SUBCOMMANDS: tuple[str, ...] = ("task-review", "task-work")

#: A leg's own time limits. The default matches the conductor's work-stage
#: tripwire; the cap is longer than either tripwire so an operator who widens
#: a leg's budget in a profile is not silently cut back here.
#: The cap lives in ``forge.leg_time_limits`` so config loading can refuse a
#: leg budget whose outer limit would be longer than it.
LEG_TIMEOUT_DEFAULT: float = 1800.0

#: How many argument tokens a leg may carry, and how long one may be. The
#: forward context rides as text pairs, so these are generous; they exist so
#: a runaway caller cannot hand the sidecar an unbounded argument list.
LEG_MAX_ARGS: int = 256
LEG_MAX_ARG_CHARS: int = 65_536

#: How many paths a leg's ``extra_context_paths`` or ``read_allowlist`` may
#: carry. The same reason as ``LEG_MAX_ARGS``: generous, and bounded.
LEG_MAX_PATHS: int = 256


def _leg_path_list(value: Any, *, field: str) -> tuple[list[str], str | None]:
    """Read one of the leg route's path lists; return ``(paths, error)``.

    Absent reads as an empty list. Anything that is not a list of plain text
    paths is a refusal in one sentence, checked before a process starts.
    """
    if value is None:
        return [], None
    if not isinstance(value, list):
        return [], f"'{field}' must be a list of paths written as text"
    if len(value) > LEG_MAX_PATHS:
        return [], (
            f"'{field}' may carry at most {LEG_MAX_PATHS} paths; got {len(value)}"
        )
    paths: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry:
            return [], (
                f"every entry in '{field}' must be a path written as text; got "
                f"{type(entry).__name__}"
            )
        if len(entry) > LEG_MAX_ARG_CHARS:
            return [], (
                f"a path in '{field}' may be at most {LEG_MAX_ARG_CHARS} "
                f"characters long; one is {len(entry)}"
            )
        paths.append(entry)
    return paths, None


def _leg_context_flags(
    *,
    cwd: str,
    repo_path: str,
    subcommand: str,
    read_allowlist: list[str],
) -> tuple[list[str], list[dict[str, str]]]:
    """Work out the leg's ``--context`` flags from the manifest, in here.

    The in-container runner reads the repository's own
    ``.guardkit/context-manifest.yaml`` and turns it into ``--context`` flags
    before it spawns guardkit. A leg run in the sandbox must be told the same
    thing, and the manifest it must be read from is the one in the sandbox's
    own tree — so the reading happens here, against the journey worktree the
    leg will run in, rather than in the forge container where that tree may
    not exist at all.

    Never raises: a manifest that cannot be read costs the leg its context
    flags and says so, exactly as it does in the container.
    """
    allowlist = [Path(entry) for entry in read_allowlist] or [Path(repo_path)]
    try:
        resolved = resolve_context_flags(Path(cwd), subcommand, allowlist)
    except KeyError:
        return [], [
            {
                "code": "context_resolver_unknown_subcommand",
                "message": (
                    f"resolver has no category filter for subcommand "
                    f"{subcommand!r}; proceeding with no --context flags"
                ),
            }
        ]
    except Exception as exc:  # noqa: BLE001 — a leg never dies of its context
        logger.warning(
            "forge-deploy-sidecar: reading the context manifest under %s "
            "raised %s: %s — the leg runs with no --context flags",
            cwd,
            type(exc).__name__,
            exc,
        )
        return [], [
            {
                "code": "context_manifest_unreadable",
                "message": (
                    f"could not read the context manifest under {cwd}: "
                    f"{type(exc).__name__}: {exc}"
                ),
            }
        ]
    warnings = [
        {"code": warning.code, "message": warning.message}
        for warning in resolved.warnings
    ]
    return list(resolved.flags), warnings


def _feature_routing_fields(
    payload: Mapping[str, Any], *, what: str
) -> tuple[str | None, bool, dict[str, object] | None, str | None]:
    """Read and canonicalise routing authority before any side effect."""
    required = payload.get("feature_routing_required", False)
    if not isinstance(required, bool):
        return None, False, None, "'feature_routing_required' must be true or false"
    if required and payload.get("feature_routing_id") is None:
        return None, required, None, f"required {what} has no feature_routing_id"
    try:
        from forge.lifecycle.feature_routing import (
            validate_feature_routing_launch_receipt,
        )

        key, receipt = validate_feature_routing_launch_receipt(
            payload.get("feature_routing_id"),
            payload.get("feature_routing_receipt"),
            required=required,
        )
    except (RuntimeError, ValueError) as exc:
        return None, required, None, f"{what} feature routing is invalid: {exc}"
    return key, required, receipt, None


def process_guardkit_leg_request(
    payload: Any,
    *,
    config: ForgeConfig,
    leg_runner: MergeRunner = run_merge_command,
    command_resolver: Callable[[], str | None] = resolve_guardkit_command,
) -> tuple[int, dict[str, Any]]:
    """Validate and run a ``/guardkit-leg`` payload; return ``(status, body)``.

    ``{repo, cwd, subcommand, args, timeout_seconds, extra_context_paths,
    read_allowlist, with_nats_streaming}`` → on a permitted request a 200
    carrying ``{exit_code, stdout, stderr_tail, timed_out,
    context_warnings}``. The exit code is data, because "the leg ran and
    failed" is an answer; ``timed_out`` is separate from it, because a leg
    stopped at its wall is not a leg that failed.

    The last three fields of the request are how a leg is told what it would
    have been told in the container: ``extra_context_paths`` are the
    conductor's own forward-context paths, ``read_allowlist`` bounds which of
    the manifest's documents may be read (absent: the repository itself), and
    ``with_nats_streaming`` asks for ``--nats`` so the leg publishes its
    progress. The manifest's own ``--context`` flags are worked out here,
    against the tree the leg runs in.

    Everything is checked before a process starts: the repository must be one
    the forge configuration names; the working directory must be one of that
    repository's own journey worktrees and must exist; the subcommand must be
    ``task-review`` or ``task-work``; every argument and every path must be
    text; the timeout must be a positive number. A wall longer than this
    route's ceiling is cut back to the ceiling and said so in the result's
    warnings, never refused — a profile that asks for a longer stage wall
    should run, not fail. A refusal is a 4xx with one plain sentence. Never
    raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    (
        feature_routing_id,
        feature_routing_required,
        feature_routing_receipt,
        routing_error,
    ) = _feature_routing_fields(payload, what="guardkit leg")
    if routing_error is not None:
        return 400, {"error": routing_error}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    error = _worktree_path_error(repo_path, payload.get("cwd"), what="cwd")
    if error:
        return 400, {"error": error}
    cwd = os.path.normpath(os.path.abspath(str(payload["cwd"])))
    if not os.path.isdir(cwd):
        return 400, {
            "error": (
                f"the working directory {cwd} is not there, so there is no "
                "worktree for this leg to run in"
            )
        }
    subcommand = payload.get("subcommand")
    if subcommand not in LEG_SUBCOMMANDS:
        return 400, {
            "error": (
                "'subcommand' must be one of "
                f"{', '.join(LEG_SUBCOMMANDS)}; got {subcommand!r}"
            )
        }
    raw_args = payload.get("args") or []
    if not isinstance(raw_args, list):
        return 400, {"error": "'args' must be a list of text arguments"}
    if len(raw_args) > LEG_MAX_ARGS:
        return 400, {
            "error": (
                f"'args' may carry at most {LEG_MAX_ARGS} arguments; got "
                f"{len(raw_args)}"
            )
        }
    args: list[str] = []
    for entry in raw_args:
        if not isinstance(entry, str):
            return 400, {
                "error": (
                    "every entry in 'args' must be written as text; got "
                    f"{type(entry).__name__}"
                )
            }
        if len(entry) > LEG_MAX_ARG_CHARS:
            return 400, {
                "error": (
                    f"an argument may be at most {LEG_MAX_ARG_CHARS} characters "
                    f"long; one is {len(entry)}"
                )
            }
        args.append(entry)

    # THE LEG IS TOLD WHAT IT WOULD HAVE BEEN TOLD IN THE CONTAINER. Rule 75
    # moves where a leg runs, not what it is given: the conductor's forward
    # context paths, the manifest's own context flags and the progress switch
    # all travel with the request, and the flags are assembled below in the
    # same order the in-container runner assembles them.
    extra_context_paths, error = _leg_path_list(
        payload.get("extra_context_paths"), field="extra_context_paths"
    )
    if error:
        return 400, {"error": error}
    read_allowlist, error = _leg_path_list(
        payload.get("read_allowlist"), field="read_allowlist"
    )
    if error:
        return 400, {"error": error}
    memory_project, launch_settings, launch_error, _bound_at = _launch_fields(
        payload, repo_path=repo_path, repo=str(payload.get("repo") or "") or None
    )
    if launch_error is not None:
        return 400, {"error": launch_error}
    with_nats_streaming = payload.get("with_nats_streaming", False)
    if not isinstance(with_nats_streaming, bool):
        return 400, {
            "error": (
                "'with_nats_streaming' must be true or false; got "
                f"{type(with_nats_streaming).__name__}"
            )
        }

    timeout_seconds = payload.get("timeout_seconds")
    timeout = LEG_TIMEOUT_DEFAULT
    # A WALL WIDER THAN THIS ROUTE ALLOWS IS CUT BACK, NEVER REFUSED (ruled
    # 2026-09-07 21:05Z). Refusing it with a 400 would fail a leg that could
    # have run: the caller would get "internal error before dispatch" for a
    # profile that merely asked for a longer stage wall than this route's
    # ceiling. So the leg runs with the longest wall the route has, and the
    # result says so in plain words alongside the context warnings.
    timeout_warnings: list[dict[str, str]] = []
    if timeout_seconds is not None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds <= 0
        ):
            return 400, {"error": "'timeout_seconds' must be a positive number"}
        timeout = float(timeout_seconds)
        if timeout > LEG_TIMEOUT_MAX:
            timeout_warnings.append(
                {
                    "code": "leg_timeout_clamped",
                    "message": (
                        f"this leg was asked for up to {timeout:g} seconds, "
                        f"which is longer than the longest wall this route "
                        f"allows, so it was given {LEG_TIMEOUT_MAX:g} seconds "
                        f"instead"
                    ),
                }
            )
            timeout = LEG_TIMEOUT_MAX

    command = command_resolver()
    if not command:
        return 500, {
            "error": (
                "this sidecar has no guardkit command to run a leg with — set "
                f"{GUARDKIT_PATH_ENV} to its path, or put {GUARDKIT_BINARY_NAME} "
                "on the service's PATH"
            )
        }

    context_flags, context_warnings = _leg_context_flags(
        cwd=cwd,
        repo_path=repo_path,
        subcommand=str(subcommand),
        read_allowlist=read_allowlist,
    )
    context_warnings = [*timeout_warnings, *context_warnings]
    for path in extra_context_paths:
        context_flags.extend(["--context", path])
    nats_flag = ["--nats"] if with_nats_streaming else []
    argv = [command, str(subcommand), *args, *context_flags, *nats_flag]
    logger.info(
        "forge-deploy-sidecar: running guardkit %s in %s (up to %g seconds, "
        "%d context paths, progress %s)",
        subcommand,
        cwd,
        timeout,
        len(context_flags) // 2,
        "on" if with_nats_streaming else "off",
    )
    try:
        runner_kwargs: dict[str, Any] = dict(
            argv=argv,
            cwd=cwd,
            timeout=timeout,
            # The same handover as the merge route's, for the same reason: a
            # journey's review and work legs read and write memory, and the
            # name they use is the one recorded for their build, not the one
            # the worktree they run in happens to declare.
            memory_project=memory_project,
            launch_settings=launch_settings,
        )
        if feature_routing_id is not None or feature_routing_required:
            runner_kwargs["feature_routing_id"] = feature_routing_id
            runner_kwargs["feature_routing_required"] = feature_routing_required
        if feature_routing_receipt is not None:
            runner_kwargs["feature_routing_receipt"] = feature_routing_receipt
        exit_code, stdout, stderr = leg_runner(**runner_kwargs)
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return 500, {
            "error": f"sidecar execution error: {type(exc).__name__}: {exc}",
            "exit_code": 1,
            "stdout": "",
            "stderr_tail": "",
        }
    return 200, {
        "exit_code": exit_code,
        "stdout": _tail_chars(stdout, MERGE_STDOUT_CHARS),
        "stderr_tail": _tail_chars(stderr, MERGE_STDERR_TAIL_CHARS),
        # A leg that was stopped at its wall is not a leg that failed, and the
        # caller can only tell the two apart if this side says which happened.
        "timed_out": exit_code == MERGE_TIMEOUT_EXIT_CODE,
        "context_warnings": context_warnings,
    }


# ---------------------------------------------------------------------------
# ONE PLANNING STEP IN THIS SANDBOX (28 October 2026)
# ---------------------------------------------------------------------------
#
# Specialist-agent's planner (the product owner's ``greenfield`` and
# ``feature_spec``, the architect's ``feature_plan``) used to run only in the
# two shared seat containers on the Dell, reached over the message bus, with no
# copy of the project to read. Rich, 27 October: "option A please" — the seat
# image is copied into each sandbox, and this helper starts ONE short-lived
# container from it per planning step, on this sandbox's own engine.
#
# Forge's request is unchanged: the CommandPayload it would have published on
# the bus (``{"command", "args", "correlation_id"}``) is written to a file and
# handed to ``specialist-agent run-mode``, which answers through the seat's own
# command handler and writes the ResultPayload the bus path publishes to
# ``result.json``. That is returned as it is, so Forge reads it with the very
# parser it reads a bus reply with.
#
# Built from the leg route's parts: a fixed argument list, no shell, a time
# limit, scrubbed output, listed on ``GET /busy`` and stopped by
# ``POST /guardkit-leg/cancel`` with the build it belongs to. A container is
# not stopped by stopping the client that started it, so it is NAMED, and
# removed by that name (``docker rm -f``) when the step is stopped at its time
# limit, cancelled, or lost.
#
# The spec and plan steps read a plain copy of the project at the planning
# start commit, laid out with the candidate-tree internals (tracked files only,
# no branch) under the clone, which is bound into this helper at the same path
# as on the sandbox's engine, so the engine can mount it. It is mounted
# read-only and removed afterwards, whatever the ending. The request file and
# the answer folder sit beside it for the same reason (this helper's own
# temporary folder is not visible to the engine). Before they are removed, the
# request (byte for byte as Forge posted it), the request file and the whole
# answer folder are kept under the project's receipts folder (1 November 2026,
# :mod:`forge.deploy_sidecar.planning_records`), so every step can be replayed.
# ``greenfield`` runs before the start commit is recorded and has no tools, so
# it gets no copy and no memory.
#
# The container is given the seats' non-secret planning settings, per role
# (:data:`PLANNER_ROLE_SETTINGS`), the model door as its model address and the
# project's own memory door. None of the seats' secrets: there is no bus login,
# database address or model key in here to give.

#: The route.
PLANNING_STEP_ROUTE: str = "/planning-step"

#: This helper's setting naming the planner image (the seat image, copied into
#: the sandbox at release). Unset: the route answers that it is not configured.
PLANNER_IMAGE_ENV: str = "FORGE_PLANNER_IMAGE"

#: Passed through to the planner when this helper has it set (it turns the
#: writer's thinking on; unset leaves it off, as on the seats).
PLANNER_WRITER_THINKING_ENV: str = "SPECIALIST_AGENT_WRITER_THINKING"

#: The two roles, and the three verbs Forge sends them.
PLANNER_ROLES: tuple[str, ...] = ("architect", "product-owner")
PLANNING_VERBS: tuple[str, ...] = ("greenfield", "feature_spec", "feature_plan")
#: The verbs that read the project: a copy at the start commit, the code root
#: and the project's memory.
PLANNING_VERBS_WITH_A_COPY: tuple[str, ...] = ("feature_spec", "feature_plan")

#: The user the planner image runs as.
PLANNER_USER: str = "1000:1000"

#: Where the step's three folders appear inside the container.
PLANNER_CODE_ROOT: str = "/work"
PLANNER_OUTPUT_DIR: str = "/app/output"
PLANNER_REQUEST_FILE: str = "/in/request.json"

#: The seats' non-secret planning settings, per role and for both (read off
#: the live seats on 28 October 2026). The key is the builder's placeholder:
#: the model door replaces whatever key a caller sends with its own.
PLANNER_ROLE_SETTINGS: dict[str, dict[str, str]] = {
    "architect": {
        "LOCAL_MODEL": "architect-agent",
        "SPECIALIST_AGENT_REASK_TEMPERATURE": "0",
        "SPECIALIST_AGENT_SCENARIO_OWNERSHIP": "on",
        "SPECIALIST_AGENT_TASK_MAX_CRITERIA": "8",
        "SPECIALIST_AGENT_TASK_MAX_MINUTES": "180",
    },
    "product-owner": {
        "LOCAL_MODEL": "product-owner-agent",
        "SPECIALIST_AGENT_REASK_TEMPERATURE": "1.0",
    },
}
PLANNER_SHARED_SETTINGS: dict[str, str] = {
    "SPECIALIST_AGENT_LOCAL_TIMEOUT": "900",
    "SPECIALIST_AGENT_FEATURE_ROUTING_REQUIRED": "1",
    "AGENT_MODELS__REASONING_MODEL": "local",
    "HOME": "/tmp",
    "OPENAI_API_KEY": "no-key-the-model-door-adds-it",
}

#: The step's time limit when the request names none (Forge's own planning
#: cut-off). A longer one is cut back to the leg route's ceiling, never refused.
PLANNING_STEP_TIMEOUT_DEFAULT: float = 3600.0

#: How long removing a stopped step's container may take.
PLANNER_REMOVE_TIMEOUT_SECONDS: float = 60.0

#: The largest request this route carries (a plan step's request holds the
#: spec it plans from).
PLANNING_REQUEST_MAX_BYTES: int = 16 * 1024 * 1024

#: The settings the container client itself is started with: enough to find
#: the engine, nothing of the factory's.
_PLANNER_CLIENT_ENV_NAMES: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "DOCKER_HOST",
    "DOCKER_CONFIG",
    "DOCKER_CONTEXT",
)


def run_planning_container(
    *,
    argv: list[str],
    cwd: str,
    timeout: float,
    what: str = "the planning step's container",
) -> tuple[int, str, str]:
    """Run the container client with no shell; the planning route's runner.

    The client gets only what it needs to reach this sandbox's engine; the
    container's own settings travel in the env file the route writes. Never
    raises (see :func:`_start_and_collect`).
    """
    env = {
        name: os.environ[name]
        for name in _PLANNER_CLIENT_ENV_NAMES
        if os.environ.get(name)
    }
    return _start_and_collect(argv=argv, cwd=cwd, env=env, timeout=timeout, what=what)


def _planner_container_name(build: str | None, command: str) -> str:
    """A container name from the build and the step, unique per request."""
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "-", build or "unnamed").strip("-.") or "unnamed"
    return f"forge-planning-{stem[:80]}-{command.replace('_', '-')}-{uuid.uuid4().hex[:8]}"


def planner_container_settings(
    *,
    role: str,
    with_copy: bool,
    memory_project: str | None,
    env: Mapping[str, str],
) -> dict[str, str]:
    """The planner container's settings, from the table and this helper's own.

    ``LLM_BASE_URL`` is this helper's ``OPENAI_BASE_URL`` (the model door) and
    ``FLEET_MEMORY_MCP_URL`` its own memory door. The code root and memory are
    given only to the steps that read the project; memory is on only when the
    step names the project's memory. The web door's address,
    ``FACTORY_WEB_DOOR_URL`` (12 December 2026: web search and public pages),
    goes with the code root, to the steps that read the project, when this
    helper has one; it is an address, and the door holds the search key.
    """
    settings = {**PLANNER_SHARED_SETTINGS, **PLANNER_ROLE_SETTINGS[role]}
    model_door = str(env.get("OPENAI_BASE_URL") or "").strip()
    if model_door:
        settings["LLM_BASE_URL"] = model_door
    thinking = str(env.get(PLANNER_WRITER_THINKING_ENV) or "").strip()
    if thinking:
        settings[PLANNER_WRITER_THINKING_ENV] = thinking
    if with_copy:
        settings["SPECIALIST_CODE_ROOT"] = PLANNER_CODE_ROOT
        web_door = str(env.get("FACTORY_WEB_DOOR_URL") or "").strip()
        if web_door:
            settings["FACTORY_WEB_DOOR_URL"] = web_door
        memory_door = str(env.get("FLEET_MEMORY_MCP_URL") or "").strip()
        if memory_project and memory_door:
            settings["FLEET_MEMORY_ENABLED"] = "true"
            settings["FLEET_MEMORY_MCP_URL"] = memory_door
            settings["SPECIALIST_MEMORY_PROJECT"] = memory_project
        else:
            settings["FLEET_MEMORY_ENABLED"] = "false"
    else:
        settings["FLEET_MEMORY_ENABLED"] = "false"
    # One setting per line: a value that would break the file is left out.
    return {name: value for name, value in settings.items() if "\n" not in value}


def process_planning_step_request(
    payload: Any,
    *,
    config: ForgeConfig,
    runner: MergeRunner = run_planning_container,
    stop_run: StoppableRun | None = None,
    env: Mapping[str, str] | None = None,
    ask: Any = FROM_THIS_SERVICES_SETTINGS,
    docker: str | None = None,
    raw_body: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    """Validate and run one ``/planning-step``; return ``(status, body)``.

    ``{repo, build, declared_at, role, request, start_commit, memory_project,
    timeout}`` → a 200 carrying ``{result, exit_code, timed_out, stdout,
    stderr_tail, container, warnings}``, where ``result`` is the planner's
    ``result.json`` (the ResultPayload) or ``null`` with an ``error`` saying
    why there is none. Everything is checked before anything is made or
    started; a refusal is a 4xx in one sentence. ``stop_run`` is the leg-style
    handle a cancel stops the container client through. Never raises.

    Every step that starts is kept before its files are removed (1 November
    2026, :mod:`forge.deploy_sidecar.planning_records`): ``raw_body`` is the
    request exactly as Forge posted it, and the answer names the kept folder
    as ``record`` (``null`` when none could be kept).
    """
    source = os.environ if env is None else env
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    if not sidecar_is_inside_sandbox(dict(source)):
        return 400, {"error": _not_inside_a_sandbox("planning step", verb="start")}
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    role = payload.get("role")
    if role not in PLANNER_ROLES:
        return 400, {
            "error": f"'role' must be one of {', '.join(PLANNER_ROLES)}; got {role!r}"
        }
    request = payload.get("request")
    if not isinstance(request, dict):
        return 400, {
            "error": (
                "'request' must be the command as Forge publishes it: an object "
                "with 'command', 'args' and 'correlation_id'"
            )
        }
    command = request.get("command")
    if command not in PLANNING_VERBS:
        return 400, {
            "error": (
                f"'request.command' must be one of {', '.join(PLANNING_VERBS)}; "
                f"got {command!r}"
            )
        }
    if not isinstance(request.get("args", {}), dict):
        return 400, {"error": "'request.args' must be an object"}
    try:
        request_bytes = json.dumps(request).encode("utf-8")
    except (TypeError, ValueError) as exc:
        return 400, {"error": f"'request' could not be written as JSON: {exc}"}
    if len(request_bytes) > PLANNING_REQUEST_MAX_BYTES:
        return 400, {
            "error": (
                f"'request' may be at most {PLANNING_REQUEST_MAX_BYTES} bytes as "
                f"JSON; it is {len(request_bytes)}"
            )
        }
    with_copy = command in PLANNING_VERBS_WITH_A_COPY
    start_commit: str | None = None
    if with_copy:
        raw_start = payload.get("start_commit")
        if not isinstance(raw_start, str) or not MAIN_SHA_PATTERN.match(raw_start):
            return 400, {
                "error": (
                    f"'start_commit' is required for {command}, as the full "
                    f"40-character commit the planning started from; got "
                    f"{raw_start!r}"
                )
            }
        start_commit = raw_start.lower()
    memory_project, _settings, launch_error, _bound_at = _launch_fields(
        payload,
        repo_path=repo_path,
        repo=str(payload.get("repo") or "") or None,
        ask=ask,
    )
    if launch_error is not None:
        return 400, {"error": launch_error}
    timeout = PLANNING_STEP_TIMEOUT_DEFAULT
    warnings: list[dict[str, str]] = []
    raw_timeout = payload.get("timeout")
    if raw_timeout is not None:
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or raw_timeout <= 0
        ):
            return 400, {"error": "'timeout' must be a positive number of seconds"}
        timeout = float(raw_timeout)
        if timeout > LEG_TIMEOUT_MAX:
            warnings.append(
                {
                    "code": "planning_step_timeout_clamped",
                    "message": (
                        f"this planning step was asked for up to {timeout:g} "
                        "seconds, which is longer than this route allows, so "
                        f"it was given {LEG_TIMEOUT_MAX:g} seconds instead"
                    ),
                }
            )
            timeout = LEG_TIMEOUT_MAX
    image = str(source.get(PLANNER_IMAGE_ENV) or "").strip()
    if not image:
        return 500, {
            "error": (
                "planner image not configured: this helper has no "
                f"{PLANNER_IMAGE_ENV}, so it cannot start a planning step"
            )
        }
    engine = docker or shutil.which("docker") or "docker"

    from forge.deploy.candidate_tree import (
        CandidateTreeError,
        candidate_tree_path,
        ensure_candidate_trees_excluded,
        materialise_candidate_tree,
        remove_candidate_tree,
    )

    raw_build = payload.get("build")
    build = raw_build.strip() if isinstance(raw_build, str) else None
    name = _planner_container_name(build, str(command))
    try:
        copy_path = candidate_tree_path(repo_path, name)
        io_path = candidate_tree_path(repo_path, f"{name}.io")
    except CandidateTreeError as exc:
        return 400, {"error": str(exc)}
    output_path = io_path / "output"
    request_path = io_path / "request.json"
    env_file: str | None = None
    laid_out = False

    def answered(status: int, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Keep the step (its files still exist here), then answer."""
        kept = keep_planning_step(
            env=source,
            container=name,
            payload=payload,
            raw_body=raw_body,
            request_path=request_path,
            output_path=output_path,
            status=status,
            reply=body,
        )
        body["record"] = str(kept) if kept is not None else None
        return status, body

    try:
        try:
            _run_coroutine(ensure_candidate_trees_excluded(repo_path))
            if start_commit is not None:
                _run_coroutine(
                    materialise_candidate_tree(repo_path, name, start_commit)
                )
                laid_out = True
        except CandidateTreeError as exc:
            return 400, {"error": str(exc)}
        output_path.mkdir(parents=True, exist_ok=False)
        _writable_by_the_planner(output_path)
        request_path.write_bytes(request_bytes)
        request_path.chmod(0o644)
        settings = planner_container_settings(
            role=str(role),
            with_copy=with_copy,
            memory_project=memory_project if with_copy else None,
            env=source,
        )
        handle, env_file = tempfile.mkstemp(prefix="forge-planning-", suffix=".env")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            for key, value in settings.items():
                stream.write(f"{key}={value}\n")
        argv = [
            engine,
            "run",
            "--rm",
            "--name",
            name,
            "--user",
            PLANNER_USER,
            "--network",
            "host",
            *(["-v", f"{copy_path}:{PLANNER_CODE_ROOT}:ro"] if laid_out else []),
            "-v",
            f"{output_path}:{PLANNER_OUTPUT_DIR}",
            "-v",
            f"{request_path}:{PLANNER_REQUEST_FILE}:ro",
            "--env-file",
            env_file,
            image,
            "run-mode",
            "--role",
            str(role),
            "--request",
            PLANNER_REQUEST_FILE,
            "--output",
            PLANNER_OUTPUT_DIR,
        ]
        logger.info(
            "forge-deploy-sidecar: starting the %s planning step for %s as "
            "container %s (up to %g seconds, %s)",
            command,
            build or "an unnamed build",
            name,
            timeout,
            f"a copy at {start_commit}" if laid_out else "no copy",
        )
        with stoppable(stop_run) if stop_run is not None else contextlib.nullcontext():
            ran = runner(
                argv=argv,
                cwd=str(io_path),
                timeout=timeout,
                what="the planning step's container",
            )
        cancelled = stop_run is not None and stop_run.stop_requested
        started = not getattr(ran, "refused_before_running", False)
        if started and (
            cancelled
            or getattr(ran, "timed_out", False)
            or getattr(ran, "answer_lost", False)
        ):
            # Stopping the client does not stop the container it started.
            removed = runner(
                argv=[engine, "rm", "-f", name],
                cwd=str(io_path),
                timeout=PLANNER_REMOVE_TIMEOUT_SECONDS,
                what="removing the planning step's container",
            )
            if removed[0] != 0:
                logger.warning(
                    "forge-deploy-sidecar: the planning container %s could not "
                    "be removed (exit %s): %s",
                    name,
                    removed[0],
                    str(removed[2])[-500:],
                )
        if cancelled:
            exit_code, stdout, stderr = ran
            return answered(
                200,
                {
                    "result": None,
                    "error": "the planning step was cancelled",
                    "exit_code": exit_code,
                    "timed_out": False,
                    "cancelled": True,
                    "stdout": _tail_chars(stdout, MERGE_STDERR_TAIL_CHARS),
                    "stderr_tail": _tail_chars(stderr, MERGE_STDERR_TAIL_CHARS),
                    "container": name,
                    "warnings": warnings,
                },
            )
        unfinished = _a_program_that_did_not_finish(ran)
        if unfinished is not None:
            status, body = unfinished
            body["container"] = name
            return answered(status, body)
        exit_code, stdout, stderr = ran
        timed_out = bool(getattr(ran, "timed_out", False))
        result, why_not = _read_planner_result(output_path / "result.json")
        body: dict[str, Any] = {
            "result": result,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "stdout": _tail_chars(stdout, MERGE_STDERR_TAIL_CHARS),
            "stderr_tail": _tail_chars(stderr, MERGE_STDERR_TAIL_CHARS),
            "container": name,
            "warnings": warnings,
        }
        if result is None:
            body["error"] = (
                f"the planning step was stopped after {timeout:g} seconds"
                if timed_out
                else f"the planning step exited {exit_code} and {why_not}"
            )
        return answered(200, body)
    except Exception as exc:  # noqa: BLE001 — never raise past the boundary
        return answered(
            500, {"error": f"sidecar execution error: {type(exc).__name__}: {exc}"}
        )
    finally:
        if env_file is not None:
            with contextlib.suppress(OSError):
                os.unlink(env_file)
        for path in (copy_path, io_path):
            if not _run_coroutine(remove_candidate_tree(path)):
                logger.warning(
                    "forge-deploy-sidecar: %s could not be removed after the "
                    "planning step",
                    path,
                )


def _writable_by_the_planner(path: Path) -> None:
    """Let the planner's user write the answer folder."""
    owner, group = (int(part) for part in PLANNER_USER.split(":"))
    if os.geteuid() == owner:
        return
    try:
        os.chown(path, owner, group)
    except OSError:
        path.chmod(0o777)


def _read_planner_result(path: Path) -> tuple[dict[str, Any] | None, str]:
    """The planner's ``result.json`` as an object, or ``None`` and why not."""
    if not path.exists():
        return None, "wrote no result.json"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"its result.json could not be read: {type(exc).__name__}: {exc}"
    if not isinstance(parsed, dict):
        return None, "its result.json is not a JSON object"
    return parsed, ""


# ---------------------------------------------------------------------------
# THE CODE DOOR — FOUR READ-ONLY ROUTES INTO A REPOSITORY'S OWN SOURCE
# (Rich's ruling, 2026-09-11: do the long-term thing now)
# ---------------------------------------------------------------------------
#
# WHY THIS EXISTS. A plan seat that has never seen the target repository
# proposed creating a user model, a data-access module and a router that the
# repository has had since it was born. A file inventory now rides on the
# description forge pushes to that seat, which stops that exact plan — but a
# pushed summary is forge guessing in advance what a seat will need, and every
# gap found later costs another field: architecture rules on 31 August, file
# paths on 11 September, columns next. The long-term thing is that the seat can
# ASK. The tools to ask with already exist in specialist-agent (scan a file
# tree, read a source file, extract imports by syntax tree, search the
# codebase); what blocks them is that a seat container mounts exactly one
# directory, its own output, and can see no repository at all. Mounting
# repositories into a seat container would spend the isolation that makes a
# seat safe to run untrusted output through, so the seat reads through the
# repository's OWN sandbox sidecar instead — this service, which already fences
# paths by repository key and already serves git.
#
# THIS DOOR IS READ ONLY. That sentence is the whole of its posture, and every
# route below keeps it:
#
#   * it runs git for ONE thing — listing the files the repository tracks —
#     and runs no other git command, ever;
#   * it never writes, never checks out, never creates, moves or removes a
#     branch, a commit or a worktree, and never touches a worktree at all;
#   * it never executes anything belonging to the repository — no test, no
#     script, no driver, no installed package;
#   * there is no shell anywhere, and the search never shells out to grep: it
#     is Python's own regular expressions over bytes this service read itself.
#
# IT IS GATED EXACTLY AS THE EXISTING GIT ROUTES ARE, for the reason written
# above the ancestry routes: the wall Rich's rule of 2026-09-07 puts up is
# about running a REPOSITORY'S OWN CODE on the host, and these routes run none.
# They are the same class of thing as ``/git/rev-parse`` and
# ``/git/read-file-from-branch``, which a host sidecar has answered since L1.
# So a host sidecar answers these too, for the repositories it already serves,
# and gains no power it did not have.
#
# EVERY PATH A CALLER SENDS IS FENCED FOUR TIMES. LAW 1 resolves the
# repository from its key and nothing else, so no caller ever names a
# directory. :func:`_relative_path_error` refuses anything that is not a plain
# relative path (no '..', no leading slash, no empty segment) — the same fence
# the planning routes use. The path is then RESOLVED and compared against the
# resolved repository root, so a symbolic link that leaves the tree is refused
# after resolution even though its spelling looked innocent. And the path it
# LANDS ON, inside the tree, must itself be tracked
# (:func:`_resolved_not_tracked_error`).
#
# AND A FILE IS ONLY SERVED IF GIT TRACKS IT — the file, not the name it was
# asked for by. Tracking is the repository's own statement of what belongs to
# it (the same argument the pushed inventory makes), so this door can never
# serve a virtual environment, a build artefact, a local database or a stray
# secret file that happens to sit in the tree, and no exclusion list has to
# guess at them. The fourth fence is what makes that sentence true rather than
# nearly true: git tracks a symbolic link as a link, so asking only whether
# the path a caller SENT is tracked would serve a tracked link pointing at an
# untracked file beside it — including ``.git/config``, which sits inside the
# tree, is never tracked, and is where a remote's access token lives. The
# tracked test is therefore applied AFTER resolution, on every route that
# reads a byte: ``/code/read-file``, every file ``/code/imports`` parses, and
# every file ``/code/search`` opens. ``/code/list-files`` answers names out of
# git's own listing and opens nothing, so there is nothing there to fence.
#
# Every refusal is one plain sentence a person can act on — including the
# sentences nobody means to reach: a path carrying a null character is refused
# like any other bad path rather than raising, and every refusal's advice is
# something the route that gave it can actually do. And no route here changes
# the behaviour of any route above it.
#
# LINES ARE COUNTED ON NEWLINES, the way git, grep, every editor and every
# traceback count them, so a line number from this door means the same thing
# as a line number from anywhere else (see :func:`_split_lines`).

#: The four routes.
CODE_LIST_FILES_ROUTE: str = "/code/list-files"
CODE_READ_FILE_ROUTE: str = "/code/read-file"
CODE_IMPORTS_ROUTE: str = "/code/imports"
CODE_SEARCH_ROUTE: str = "/code/search"
#: Code search with the pinned programs at a commit (12 October 2026): ranked
#: blocks, exact or regex lines, symbol outlines and structural patterns,
#: over an immutable snapshot of that commit's tracked files.
CODE_QUERY_ROUTE: str = "/code/query"

#: How long the one git command this door runs may take. Listing an index is
#: fast; this is a wall against a repository on a stalled filesystem, not a
#: budget anybody is meant to spend.
CODE_GIT_TIMEOUT_SECONDS: float = 60.0

#: How many tracked paths one listing answers with. Past this the answer is
#: cut and SAYS it was cut, because a silently short list reads like a whole
#: repository and is exactly the kind of quiet wrongness this door exists to
#: end. (api_test tracks 695 files; forge's own main tracks about 3,000.)
CODE_MAX_TRACKED_PATHS: int = 5_000

#: The largest file this door will hand back, in bytes. A quarter of a
#: megabyte is a very large source file and a small fraction of a seat's
#: context; anything bigger is refused in one sentence rather than quietly
#: truncated, so a reader never mistakes half a file for the whole of it.
CODE_MAX_FILE_BYTES: int = 262_144

#: How many bytes are sniffed for a null byte before a file is called text.
CODE_BINARY_SNIFF_BYTES: int = 8_192

#: How far this door reads INTO a file that is over the byte cap, looking for
#: the lines a caller asked for, and how much it reads at a time while it
#: looks. A file over the cap is not refused outright: a caller can ask for a
#: line range and get exactly those lines, which is what a reader wants from a
#: three-hundred-kilobyte file. What that costs has to be bounded too, though,
#: or a request for line nine million of a huge file would walk the whole of
#: it, so the walk stops here and says where it stopped. The memory it costs
#: is the size of the window asked for, not the size of the file.
CODE_READ_SCAN_BYTES: int = 16 * 1024 * 1024
CODE_READ_CHUNK_BYTES: int = 65_536

#: How many files one imports request parses. A directory of a thousand
#: modules is a request to read the whole repository one syntax tree at a
#: time; the answer stops here and says it stopped.
CODE_IMPORTS_MAX_FILES: int = 200

#: How many matching lines one search answers with, and how much of a single
#: line is SEARCHED and comes back. A minified file is one line of half a
#: megabyte, and without the second cap one match could be the whole answer.
#: The same number bounds the text this door hands the regular-expression
#: engine in one go, which is half of what keeps a search finishing; the other
#: half is written under the timeout below. A line longer than this is
#: searched up to here and no further, and the answer says how many lines that
#: happened to, because a search that quietly skipped the end of a line would
#: be exactly the sort of silent wrongness this door exists to end.
CODE_SEARCH_MAX_MATCHES: int = 200
CODE_SEARCH_MAX_LINE_CHARS: int = 500

#: How long a search may spend before it stops and says so — and exactly what
#: that promise is worth, because half a promise here would be worse than
#: none.
#:
#: WHAT THE CLOCK HOLDS. It is read before every file and again before every
#: line, so a search across any number of files, and down any number of lines
#: inside one file, ends at this wall and comes back with ``timed_out`` true.
#:
#: WHAT NO CLOCK OF OURS CAN HOLD. Python's regular expressions backtrack, one
#: ``search()`` call cannot be interrupted, and while it runs it holds the
#: interpreter — so a single pathological line would freeze not just its own
#: request but every other request this sidecar is serving, and the only cure
#: would be restarting the sidecar, which this estate's own rule forbids while
#: a build is in flight. Two things stand in for the clock there. The text
#: handed to the engine for one line is capped (above). And a pattern whose
#: SHAPE makes that work grow with every character of the line is refused in
#: one plain sentence before a single file is read — the two shapes that do
#: that, and the measurements behind them, are written above the check itself.
#: That is the honest size of the promise: the clock holds everywhere the
#: clock can see, and the two shapes it could not have stopped never reach the
#: engine.
CODE_SEARCH_TIMEOUT_SECONDS: float = 30.0

#: The longest pattern a search may carry. A pattern is a person's sentence,
#: not a payload.
CODE_SEARCH_MAX_PATTERN_CHARS: int = 1_000

#: Which file extensions this door parses for imports. Python only — the
#: syntax-tree reader is Python's own, and a door that guessed at another
#: language by searching its text would be doing the thing this route exists
#: to avoid. A file of any other kind is NAMED in the answer, plainly, rather
#: than skipped or guessed at.
CODE_PYTHON_SUFFIXES: frozenset[str] = frozenset({".py", ".pyi"})


def _code_repo_error(repo_path: Path) -> str | None:
    """A plain sentence unless ``repo_path`` really is a git repository.

    ``git -C`` walks UP to find a repository, so a configured path that is a
    plain directory inside somebody else's checkout would otherwise be
    answered with THAT checkout's files. The repository's own marker is asked
    for first (a file for a worktree, a directory for a normal clone).
    """
    if not repo_path.is_dir():
        return (
            f"the repository is configured at {repo_path}, which is not a "
            "directory on this box"
        )
    if not (repo_path / ".git").exists():
        return (
            f"{repo_path} is not a git repository (it has no .git), so the "
            "sidecar cannot tell which files belong to it"
        )
    return None


def _tracked_files(repo_path: Path) -> tuple[list[str] | None, str | None]:
    """Every path the repository tracks, sorted — or one plain sentence.

    ONE git command, a fixed argument list, no shell, nothing written:
    ``git -c safe.directory=* -C <repo> ls-files -z``. ``-z`` is what makes
    the answer trustworthy — it turns off git's quoting, so a path with a
    space or a non-ASCII character arrives as itself rather than as a quoted
    approximation nothing else here would match.
    """
    try:
        # Through the one git helper (14 October 2026).
        completed = run_git(
            [
                "-c",
                "safe.directory=*",
                "-C",
                str(repo_path),
                "ls-files",
                "-z",
            ],
            encoding="utf-8",
            errors="replace",
            timeout=CODE_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"sidecar git error: {type(exc).__name__}: {exc}"
    if completed.returncode != 0:
        # This sentence reaches the planner model, so it carries only the
        # helper's fixed sentence: never git's own words, and never what a
        # failed command printed (14 October 2026).
        detail = (completed.stderr or "").strip() or failure_sentence(
            "ls-files", completed.returncode
        )
        return None, (
            f"git could not list the tracked files of {repo_path} (it exited "
            f"{completed.returncode}): {detail}"
        )
    return sorted(entry for entry in completed.stdout.split("\0") if entry), None


def _resolve_inside_repo(
    repo_path: Path, relative: str, *, what: str
) -> tuple[Path | None, str | None]:
    """The absolute path of ``relative``, refused unless it stays inside.

    The spelling fence above already refuses '..', an absolute path and an
    empty segment. This is the second half of the same guard and the half a
    spelling check cannot do: both sides are RESOLVED — every symbolic link
    followed — and the result must still be the repository root or something
    under it. A tracked link pointing at somebody's key file outside the tree
    is refused here, after resolution, however innocent its name looked.

    Never raises. Looking a path up can fail in two different families: the
    operating system saying no (``OSError``), and the path being one no
    operating system can be asked about at all (``ValueError`` — a null
    character in the middle of it, or half of a surrogate pair, both of which
    ordinary JSON can carry). Both come back as a sentence, because a caller
    that gets a stack trace instead of a sentence has been told nothing.
    """
    if "\x00" in relative:
        return None, (
            f"'{what}' {relative!r} carries a null character, which no file "
            "name on this box can contain — send the path exactly as git "
            "spells it"
        )
    try:
        root = repo_path.resolve()
        resolved = (root / relative).resolve()
    except (OSError, ValueError) as exc:
        return None, (
            f"'{what}' {relative!r} could not be resolved inside the "
            f"repository: {type(exc).__name__}: {exc}"
        )
    if resolved != root and root not in resolved.parents:
        return None, (
            f"'{what}' {relative!r} resolves to {resolved}, which is outside "
            f"the repository at {root} — this door reads only files inside it"
        )
    return resolved, None


def _resolved_not_tracked_error(
    repo_path: Path, resolved: Path, relative: str, tracked: "set[str]"
) -> str | None:
    """A plain sentence unless the path a request LANDS ON is tracked too.

    The fence above keeps a link inside the tree; this one keeps it on a file
    the repository actually owns, and it is the half that matters for a secret.
    Asking "is the path the caller SENT tracked?" is not the same question as
    "is the file about to be read tracked?": git tracks a symbolic link as a
    link, so a tracked ``config.txt`` pointing at an untracked
    ``local-secrets.env`` beside it passes the first question and reads the
    secret. Worse, it can point at ``.git/config``, which is inside the tree,
    is never tracked, and is where a remote's access token lives.

    So the RESOLVED path is turned back into a repository-relative path and
    that is the one held to the tracked list. An ordinary file resolves to
    itself and is unaffected. A link to a tracked file is still served, because
    that is a legitimate thing for a repository to contain and the file it
    lands on is one this door would have served under its own name anyway.

    The refusal names the link and the path it lands on — both are file names
    the caller could have listed for itself — and never any part of what is in
    there, because a refusal that quotes the thing it is refusing has served
    it. Fails towards refusing: a path that cannot be worked out here is not
    read.
    """
    try:
        root = repo_path.resolve()
        landed = resolved.relative_to(root).as_posix()
    except (OSError, ValueError) as exc:
        return (
            f"{relative} could not be checked against this repository's "
            f"tracked files after it was resolved "
            f"({type(exc).__name__}: {exc}), so this door will not read it"
        )
    if landed == relative or landed in tracked:
        return None
    if landed == ".":
        landed = "the repository's own root directory"
    return (
        f"{relative} is a link to {landed}, which git does not track, so this "
        "door will not read it — a link is served only when the file it lands "
        "on is one of the repository's own committed files"
    )


def _code_repo_and_files(
    payload: dict[str, Any], config: ForgeConfig
) -> tuple[Path | None, list[str] | None, tuple[int, dict[str, Any]] | None]:
    """The four routes' shared opening: the repository, and what it tracks.

    Answers ``(repo_path, tracked, None)`` or ``(None, None, (status, body))``
    with the refusal already shaped. A caller's mistake is a 400; git failing
    to answer is a 500, because a listing that could not be read must never be
    passed off as "this repository tracks nothing".
    """
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return None, None, (400, {"error": error})
    error = _code_repo_error(repo_path)
    if error:
        return None, None, (400, {"error": error})
    tracked, error = _tracked_files(repo_path)
    if error or tracked is None:
        return None, None, (500, {"error": error})
    return repo_path, tracked, None


def _code_under_error(
    repo_path: Path, value: Any
) -> tuple[str | None, str | None]:
    """The optional ``under`` directory: ``(prefix, None)`` or ``(None, error)``.

    Absent means the whole repository. Present, it is held to the same fence
    every relative path on this service is held to, resolved inside the tree
    like any other, and must actually be a directory — a plain sentence is
    more use than an empty list that could mean either "nothing there" or
    "you spelled it wrong".
    """
    if value is None:
        return None, None
    error = _relative_path_error(value, what="under")
    if error:
        return None, error
    resolved, error = _resolve_inside_repo(repo_path, str(value), what="under")
    if error or resolved is None:
        return None, error
    if not resolved.is_dir():
        return None, (
            f"'under' {str(value)!r} is not a directory in this repository"
        )
    return str(value).rstrip("/"), None


def _under_filter(tracked: Sequence[str], prefix: str | None) -> list[str]:
    """The tracked paths inside ``prefix`` (all of them when it is absent)."""
    if prefix is None:
        return list(tracked)
    head = prefix + "/"
    return [path for path in tracked if path.startswith(head)]


def _positive_int(value: Any, *, what: str) -> tuple[int | None, str | None]:
    """An optional whole number of at least one, or one plain sentence."""
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, int):
        return None, f"'{what}' must be a whole number of at least 1"
    if value < 1:
        return None, f"'{what}' must be a whole number of at least 1"
    return value, None


def _split_lines(text: str) -> list[str]:
    """``text`` in lines, counted the way every other tool counts them.

    Broken on the newline and nothing else. Python's own ``splitlines()`` also
    breaks on the form feed, the vertical tab, the file, group and record
    separators and the Unicode line and paragraph separators — git, grep,
    every editor, every traceback and every "file.py:12" anybody ever pasted
    do not. One form feed in a Python file is enough to put this door's line
    numbers one out from the file's own for the whole rest of it, and a caller
    feeding a search result's line number back into a read, or quoting it into
    a plan, would be wrong and never told. A carriage return before the
    newline is folded in, because a Windows line ending is one line ending.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


#: What a reader is told when a file is over the byte cap — one sentence per
#: route, because the two routes can do different things about it. Read-file
#: CAN serve part of such a file, so its sentence offers that and the offer
#: works. Imports parses whole files only, so its sentence says so instead of
#: sending a caller to line numbers that route has never had.
OVER_SIZE_READ_ADVICE: str = (
    "ask for the part you need with 'first_line' and 'last_line' (a file "
    "this size is served a line range at a time), or read a smaller file"
)
OVER_SIZE_IMPORTS_ADVICE: str = (
    "this door reads imports by parsing a whole file, so a file this size is "
    "left unparsed and its imports were not read"
)


def _over_size_error(relative: str, size: int, advice: str) -> str:
    """The one sentence for a file bigger than this door hands back whole."""
    return (
        f"{relative} is {size} bytes, over this door's limit of "
        f"{CODE_MAX_FILE_BYTES} bytes — {advice}"
    )


def _unreadable_error(relative: str, exc: Exception) -> str:
    """Tracked by git, and still not readable here — say which and why."""
    return (
        f"{relative} is tracked by git but could not be read here: "
        f"{type(exc).__name__}: {exc}"
    )


def _not_text_error(relative: str) -> str:
    """Text only, and the reason named so a caller knows what to do next."""
    return (
        f"{relative} is not a text file (there is a null byte in its first "
        "block), and this door serves text only"
    )


def _looks_binary(data: bytes) -> bool:
    """True when the first block carries a null byte — the same test the
    seats' own reader uses, and the one git itself uses to call a file
    binary."""
    return b"\x00" in data[:CODE_BINARY_SNIFF_BYTES]


def _read_text_file(
    resolved: Path,
    relative: str,
    *,
    over_size_advice: str = OVER_SIZE_READ_ADVICE,
) -> tuple[str | None, int, tuple[int, dict[str, Any]] | None]:
    """One tracked file's whole text: ``(text, size, None)`` or a refusal.

    The order matters. Size before anything is read, so an enormous file is
    refused without being loaded; then the first block only, to say whether it
    is text at all; then the whole of it. Each refusal names the file and the
    limit it broke, because "it did not work" sends a reader looking in the
    wrong place — and the sentence for an over-size file is the CALLER'S, not
    a general one, because what a caller can do about it depends on which
    route asked.
    """
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        return None, 0, (400, {"error": _unreadable_error(relative, exc)})
    if size > CODE_MAX_FILE_BYTES:
        return None, size, (
            400,
            {"error": _over_size_error(relative, size, over_size_advice)},
        )
    try:
        with open(resolved, "rb") as handle:
            head = handle.read(CODE_BINARY_SNIFF_BYTES)
            rest = handle.read()
    except OSError as exc:
        return None, size, (400, {"error": _unreadable_error(relative, exc)})
    if _looks_binary(head):
        return None, size, (400, {"error": _not_text_error(relative)})
    return (head + rest).decode("utf-8", errors="replace"), size, None


def _read_line_window(
    resolved: "Path | Callable[[], Any]", relative: str, first: int, last: int | None
) -> tuple[list[str] | None, tuple[int, dict[str, Any]] | None]:
    """Lines ``first`` to ``last`` of a file too big to hand back whole.

    A block at a time: count the newlines, keep only the lines asked for, stop
    at the last of them. So what this costs is the size of the window, not the
    size of the file, and a reader facing a three-hundred-kilobyte file gets
    the part it needs instead of a refusal telling it to do something that
    cannot work.

    Three walls, each with its own sentence: the file must still be text, the
    lines kept must still come to less than the byte limit, and the walk stops
    after :data:`CODE_READ_SCAN_BYTES` and says where it stopped.

    ``resolved`` is the file on disk, or (7 October 2026, reads at a commit)
    a callable that opens a binary stream of the file's committed bytes as a
    context manager.
    """
    kept: list[str] = []
    kept_bytes = 0
    number = 1
    scanned = 0
    opener = resolved if callable(resolved) else (lambda: open(resolved, "rb"))
    try:
        with opener() as handle:
            block = handle.read(CODE_BINARY_SNIFF_BYTES)
            if _looks_binary(block):
                return None, (400, {"error": _not_text_error(relative)})
            buffer = block
            scanned = len(block)
            while True:
                newline = buffer.find(b"\n")
                while newline != -1:
                    raw, buffer = buffer[:newline], buffer[newline + 1 :]
                    if number >= first:
                        kept.append(_decode_line(raw))
                        kept_bytes += len(raw) + 1
                        if kept_bytes > CODE_MAX_FILE_BYTES:
                            return None, (400, {"error": _window_too_big(relative)})
                    number += 1
                    if last is not None and number > last:
                        return kept, None
                    newline = buffer.find(b"\n")
                if scanned >= CODE_READ_SCAN_BYTES:
                    return None, (
                        400,
                        {
                            "error": (
                                f"this door read the first {scanned} bytes of "
                                f"{relative} looking for the lines you asked "
                                "for and stopped there, because it reads no "
                                f"further than {CODE_READ_SCAN_BYTES} bytes "
                                "into a file this size — ask for earlier lines"
                            )
                        },
                    )
                chunk = handle.read(CODE_READ_CHUNK_BYTES)
                if not chunk:
                    break
                buffer += chunk
                scanned += len(chunk)
            if buffer and number >= first:
                # The last line of a file that does not end in a newline. It
                # is held to the same limit as every other line, because a
                # minified file IS one line of half a megabyte and letting
                # this one through would hand back more than the whole-file
                # cap allows.
                kept_bytes += len(buffer)
                if kept_bytes > CODE_MAX_FILE_BYTES:
                    return None, (400, {"error": _window_too_big(relative)})
                kept.append(_decode_line(buffer))
    except OSError as exc:
        return None, (400, {"error": _unreadable_error(relative, exc)})
    return kept, None


def _window_too_big(relative: str) -> str:
    """The window keeps the same byte limit the whole file would have."""
    return (
        f"the lines you asked for from {relative} come to more than this "
        f"door's limit of {CODE_MAX_FILE_BYTES} bytes — ask for fewer lines"
    )


def _decode_line(raw: bytes) -> str:
    """One line's bytes as text, with a Windows line ending folded in."""
    if raw.endswith(b"\r"):
        raw = raw[:-1]
    return raw.decode("utf-8", errors="replace")


def _read_file_lines(
    resolved: Path, relative: str, first: int | None, last: int | None
) -> tuple[list[str] | None, int, bool, tuple[int, dict[str, Any]] | None]:
    """The lines of one tracked file: ``(lines, size, partial, None)``.

    Whole when the file is small enough to hand back whole. When it is over
    the byte cap, a caller that asked for a line range gets exactly those
    lines and ``partial`` comes back true, so the route can say plainly that
    the rest of the file was never read; a caller that asked for no range is
    refused with a sentence whose advice actually works.
    """
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        return None, 0, False, (400, {"error": _unreadable_error(relative, exc)})
    if size > CODE_MAX_FILE_BYTES:
        if first is None and last is None:
            return None, size, False, (
                400,
                {"error": _over_size_error(relative, size, OVER_SIZE_READ_ADVICE)},
            )
        kept, refusal = _read_line_window(resolved, relative, first or 1, last)
        if refusal is not None or kept is None:
            return None, size, True, refusal or (
                500,
                {"error": f"{relative} could not be read"},
            )
        return kept, size, True, None
    text, _size, refusal = _read_text_file(resolved, relative)
    if refusal is not None or text is None:
        return None, size, False, refusal or (
            500,
            {"error": f"{relative} could not be read"},
        )
    return _split_lines(text), size, False, None


def process_code_list_files_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, under?}`` → the repository's tracked files, sorted.

    What git tracks is the repository's own statement of what belongs to it,
    so this is the honest answer to "what is in here?" without an exclusion
    list guessing at caches and build output. ``under`` narrows it to one
    directory. The list is capped and the answer says when the cap was
    reached. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    if payload.get("commit") is not None:
        return _code_at_commit("list-files", payload, config)
    repo_path, tracked, refusal = _code_repo_and_files(payload, config)
    if refusal is not None or repo_path is None or tracked is None:
        return refusal or (500, {"error": "the sidecar could not read the repository"})
    prefix, error = _code_under_error(repo_path, payload.get("under"))
    if error:
        return 400, {"error": error}
    chosen = _under_filter(tracked, prefix)
    capped = len(chosen) > CODE_MAX_TRACKED_PATHS
    return 200, {
        "files": chosen[:CODE_MAX_TRACKED_PATHS],
        "count": min(len(chosen), CODE_MAX_TRACKED_PATHS),
        "total_tracked": len(tracked),
        "under": prefix,
        "capped": capped,
        "cap": CODE_MAX_TRACKED_PATHS,
    }


def process_code_read_file_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, path, first_line?, last_line?}`` → one tracked file's text.

    The path is fenced for its spelling, resolved and compared against the
    repository root (so a link out of the tree is refused), and must be a file
    git TRACKS — both the path sent and the path it lands on once every link
    has been followed, so a tracked link to an untracked file beside it is
    refused rather than served. A file that is not text is refused in one
    sentence rather than half-served.

    A file over the byte cap is served a LINE RANGE at a time: ask for one and
    exactly those lines come back, with ``partial`` true, ``total_lines``
    null — the rest of the file was never read, so its length is not known
    here — and a note saying so. Ask for no range and it is refused, with the
    same advice, which works. Line numbers are the file's own, counted on
    newlines exactly as git, grep and every editor count them. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    if payload.get("commit") is not None:
        return _code_at_commit("read-file", payload, config)
    repo_path, tracked, refusal = _code_repo_and_files(payload, config)
    if refusal is not None or repo_path is None or tracked is None:
        return refusal or (500, {"error": "the sidecar could not read the repository"})
    relative = payload.get("path")
    error = _relative_path_error(relative, what="path")
    if error:
        return 400, {"error": error}
    relative = str(relative)
    resolved, error = _resolve_inside_repo(repo_path, relative, what="path")
    if error or resolved is None:
        return 400, {"error": error}
    tracked_set = set(tracked)
    if relative not in tracked_set:
        return 400, {
            "error": (
                f"git does not track {relative} in this repository, so this "
                "door will not read it — it serves the repository's own "
                "committed files and nothing else"
            )
        }
    # The same question asked of the path this one LANDS on, after every link
    # has been followed. Tracking the link is not tracking the file.
    error = _resolved_not_tracked_error(repo_path, resolved, relative, tracked_set)
    if error:
        return 400, {"error": error}
    first, error = _positive_int(payload.get("first_line"), what="first_line")
    if error:
        return 400, {"error": error}
    last, error = _positive_int(payload.get("last_line"), what="last_line")
    if error:
        return 400, {"error": error}
    if first is not None and last is not None and last < first:
        return 400, {
            "error": (
                f"'last_line' {last} is before 'first_line' {first}, so there "
                "are no lines to read"
            )
        }
    lines, size, partial, refusal = _read_file_lines(resolved, relative, first, last)
    if refusal is not None or lines is None:
        return refusal or (500, {"error": f"{relative} could not be read"})
    start = (first or 1) - 1
    note: str | None = None
    if partial:
        # Only the window was read, so the file's own length is not known
        # from here and is answered as null rather than as the window's
        # length, which would be a lie a reader could not check.
        chosen = lines
        total: int | None = None
        if not chosen:
            return 400, {
                "error": (
                    f"'first_line' {start + 1} is past the end of {relative}, "
                    "which has fewer lines than that"
                )
            }
        note = (
            f"{relative} is {size} bytes, over this door's limit of "
            f"{CODE_MAX_FILE_BYTES} bytes, so only the lines you asked for "
            "were read — the number of lines in the whole file is not known "
            "from here"
        )
    else:
        if start >= len(lines) and lines:
            return 400, {
                "error": (
                    f"'first_line' {start + 1} is past the end of {relative}, "
                    f"which has {len(lines)} lines"
                )
            }
        end = last if last is not None else len(lines)
        chosen = lines[start:end]
        total = len(lines)
    return 200, {
        "path": relative,
        "content": "\n".join(chosen) + ("\n" if chosen else ""),
        "bytes": size,
        "total_lines": total,
        "first_line": start + 1,
        "last_line": start + len(chosen),
        "partial": partial,
        "note": note,
    }


def _import_statements(source: str) -> list[dict[str, str]]:
    """Every import in ``source``, by walking the syntax tree.

    Python's own parser, never a text search: a line inside a string or a
    comment is not an import, and a search cannot tell the difference. Raises
    ``SyntaxError`` when the file does not parse, which the caller turns into
    a plain sentence naming the file.
    """
    found: list[dict[str, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                statement = f"import {alias.name}"
                if alias.asname:
                    statement += f" as {alias.asname}"
                found.append(
                    {
                        "statement": statement,
                        "module": alias.name,
                        "kind": _import_kind(alias.name),
                    }
                )
        elif isinstance(node, ast.ImportFrom):
            module = "." * (node.level or 0) + (node.module or "")
            names = ", ".join(
                alias.name + (f" as {alias.asname}" if alias.asname else "")
                for alias in node.names
            )
            found.append(
                {
                    "statement": f"from {module} import {names}",
                    "module": module,
                    "kind": _import_kind(module),
                }
            )
    return found


def _import_kind(module: str) -> str:
    """``local`` for a relative import, ``stdlib`` for a name Python ships,
    ``third-party`` for everything else — the same three words the seats'
    own reader uses, so an answer from this door reads exactly like one read
    beside the repository."""
    if not module or module.startswith("."):
        return "local"
    top = module.split(".")[0]
    return "stdlib" if top in sys.stdlib_module_names else "third-party"


def process_code_imports_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, path}`` → what one tracked file, or one tracked directory of
    files, imports — read from the syntax tree, never from the text.

    Python only. A tracked file this door cannot parse that way is NAMED in
    the answer with the reason ("not a Python file", "it does not parse", "it
    is a link to a file git does not track"),
    because a reader who is not told which files were skipped will read the
    answer as the whole truth. The number of files walked is capped and the
    answer says when the cap was reached. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    if payload.get("commit") is not None:
        return _code_at_commit("imports", payload, config)
    repo_path, tracked, refusal = _code_repo_and_files(payload, config)
    if refusal is not None or repo_path is None or tracked is None:
        return refusal or (500, {"error": "the sidecar could not read the repository"})
    relative = payload.get("path")
    error = _relative_path_error(relative, what="path")
    if error:
        return 400, {"error": error}
    relative = str(relative).rstrip("/")
    resolved, error = _resolve_inside_repo(repo_path, relative, what="path")
    if error or resolved is None:
        return 400, {"error": error}
    tracked_set = set(tracked)
    if relative in tracked_set:
        error = _resolved_not_tracked_error(
            repo_path, resolved, relative, tracked_set
        )
        if error:
            return 400, {"error": error}
        chosen = [relative]
    else:
        chosen = _under_filter(tracked, relative)
        if not chosen:
            return 400, {
                "error": (
                    f"git does not track {relative} in this repository, and it "
                    "tracks no files under it either, so there is nothing here "
                    "to read imports from"
                )
            }
    capped = len(chosen) > CODE_IMPORTS_MAX_FILES
    chosen = chosen[:CODE_IMPORTS_MAX_FILES]
    files: list[dict[str, Any]] = []
    for path in chosen:
        entry: dict[str, Any] = {"path": path, "imports": []}
        if Path(path).suffix not in CODE_PYTHON_SUFFIXES:
            entry["language"] = "other"
            entry["note"] = (
                f"{path} is not a Python file; this door reads imports by "
                "parsing Python and does not guess at other languages"
            )
            files.append(entry)
            continue
        entry["language"] = "python"
        inside, sub_error = _resolve_inside_repo(repo_path, path, what="path")
        if sub_error or inside is None:
            entry["note"] = sub_error
            files.append(entry)
            continue
        # A tracked link inside a walked directory gets the same answer as one
        # asked for by name: the file it lands on has to be tracked as well.
        sub_error = _resolved_not_tracked_error(repo_path, inside, path, tracked_set)
        if sub_error:
            entry["note"] = sub_error
            files.append(entry)
            continue
        text, _size, refusal = _read_text_file(
            inside, path, over_size_advice=OVER_SIZE_IMPORTS_ADVICE
        )
        if refusal is not None:
            entry["note"] = refusal[1].get("error")
            files.append(entry)
            continue
        if text is None:
            entry["note"] = f"{path} could not be read"
            files.append(entry)
            continue
        try:
            entry["imports"] = _import_statements(text)
        except SyntaxError as exc:
            entry["note"] = (
                f"{path} does not parse as Python (line {exc.lineno}: "
                f"{exc.msg}), so its imports were not read"
            )
        except (ValueError, RecursionError) as exc:
            entry["note"] = (
                f"{path} could not be parsed as Python: {type(exc).__name__}: {exc}"
            )
        files.append(entry)
    return 200, {
        "path": relative,
        "files": files,
        "files_walked": len(files),
        "capped": capped,
        "cap": CODE_IMPORTS_MAX_FILES,
    }


# --- the one limit a clock cannot keep -------------------------------------
#
# Everything else this door promises is kept by reading a number. The search's
# time limit cannot be, for one line at a time: Python's engine backtracks
# inside a single call, that call holds the interpreter, and no timer, thread
# or signal in this process can take it back. So the pattern's own shape is
# read BEFORE any file is, and the shapes whose work grows explosively are
# refused. There are two of those shapes, and both were measured on this
# machine before this code was written:
#
#   * A GROUP REPEATED AROUND SOMETHING THAT ITSELF REPEATS or offers
#     alternatives — ``(a+)+``, ``(\w+\.)+`` — where the engine can split the
#     same text more ways at every extra character. ``(a+)+$`` against a
#     sixty-four-character line of a's does not finish.
#   * TWO REPEATED PIECES THAT CAN BOTH MATCH THE SAME CHARACTER, side by side
#     with only optional pieces between them — ``a+a+a+a+a+$``, or the far more
#     ordinary-looking ``\s*\w+\s*\w+\s*\w+$``. Neither finishes on a line of
#     five hundred characters, which is this door's own line cap, so the cap
#     does not save us and the clock cannot.
#
# Two repeated pieces that CANNOT match the same character are not ambiguous
# and are not refused, which is why the patterns people actually write —
# ``def\s+\w+\s*\(``, ``^\s*import\s+os``, ``[a-z]+_[a-z]+`` — all still run.
#
# The shape is read with the parser and the compiler Python's own ``re`` module
# uses, so this is the engine's understanding of the pattern rather than a
# guess at its text. If either is ever missing, or a pattern defeats the
# reading, the fallback refuses any quantifier applied to a group at all, and a
# piece whose characters cannot be worked out counts as matching everything —
# both of which refuse more than they need to, and never less. This side fails
# towards refusing.

try:  # pragma: no cover - present in every Python this service runs on
    from re import _compiler as _re_compiler  # type: ignore[attr-defined]
    from re import _parser as _re_parser  # type: ignore[attr-defined]

    # The parser's three pieces this reader uses, held as functions and a
    # class rather than the modules themselves (the launch guard allows a
    # module object only as the base of an attribute).
    _re_parse: Any = _re_parser.parse
    _re_compile: Any = _re_compiler.compile
    _re_sub_pattern: Any = _re_parser.SubPattern
except Exception:  # pragma: no cover - a Python without the private parser
    _re_parse = None
    _re_compile = None
    _re_sub_pattern = None

#: The fallback used only if the parser above is missing: a quantifier applied
#: to a group.
_QUANTIFIED_GROUP = re.compile(r"\)(?:[*+]|\{\d+,\})")

#: What the parser calls "repeat this".
_REPEAT_OPS = frozenset({"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"})


def _pattern_parts(arguments: Any) -> list[Any]:
    """Every sub-pattern buried in one parsed node's arguments."""
    if _re_sub_pattern is not None and isinstance(arguments, _re_sub_pattern):
        return [arguments]
    if isinstance(arguments, (tuple, list)):
        found: list[Any] = []
        for item in arguments:
            found.extend(_pattern_parts(item))
        return found
    return []


def _repeats_or_chooses(parsed: Any) -> bool:
    """True if this piece of a pattern repeats anything or offers a choice."""
    for opcode, arguments in parsed:
        name = getattr(opcode, "name", str(opcode))
        if name in _REPEAT_OPS:
            _low, high, body = arguments
            if high > 1 or _repeats_or_chooses(body):
                return True
        elif name == "BRANCH":
            return True
        elif any(_repeats_or_chooses(part) for part in _pattern_parts(arguments)):
            return True
    return False


def _work_can_explode(parsed: Any) -> bool:
    """True if a repeated group wraps something that repeats or chooses."""
    for opcode, arguments in parsed:
        name = getattr(opcode, "name", str(opcode))
        if name in _REPEAT_OPS:
            _low, high, body = arguments
            if high > 1 and _repeats_or_chooses(body):
                return True
            if _work_can_explode(body):
                return True
        elif any(_work_can_explode(part) for part in _pattern_parts(arguments)):
            return True
    return False


#: The characters the second rule asks about. One of each kind a source file
#: is made of is enough to tell two repeated pieces apart; a piece that none of
#: them fits is treated as matching everything, which refuses more, not less.
_SAMPLE_CHARACTERS: tuple[str, ...] = tuple(
    [chr(code) for code in range(32, 127)] + ["\t", "\n", "é", "€"]
)


def _characters_matched(body: Any, flags: int) -> frozenset[str] | None:
    """Which sample characters this piece of a pattern can begin with.

    ``None`` means "this piece could match anything", which is what a piece
    this reader cannot work out is treated as.
    """
    if _re_compile is None:
        return None
    try:
        matcher = _re_compile(body, flags)
    except Exception:  # noqa: BLE001 — an unreadable piece matches everything
        return None
    found = set()
    for character in _SAMPLE_CHARACTERS:
        match = matcher.match(character)
        if match is not None and match.end() > 0:
            found.add(character)
    return frozenset(found) or None


def _can_match_nothing(opcode: Any, arguments: Any) -> bool:
    """True if this node can be skipped over without matching a character."""
    name = getattr(opcode, "name", str(opcode))
    if name in _REPEAT_OPS:
        return arguments[0] == 0
    if name in {"AT", "ASSERT", "ASSERT_NOT"}:
        return True
    if name == "BRANCH":
        return any(
            all(_can_match_nothing(*node) for node in branch)
            for branch in arguments[1]
        )
    parts = _pattern_parts(arguments)
    if name == "SUBPATTERN" and parts:
        return all(_can_match_nothing(*node) for node in parts[0])
    return False


def _repeats_overlap(parsed: Any, flags: int) -> bool:
    """True if one run of the pattern repeats two pieces side by side that can
    both match the same character — the shape whose work grows with every
    character of the line, with only optional pieces allowed between them."""
    nodes = list(parsed)
    repeats: list[tuple[int, frozenset[str] | None]] = []
    for index, (opcode, arguments) in enumerate(nodes):
        name = getattr(opcode, "name", str(opcode))
        if name in _REPEAT_OPS and arguments[1] > 1:
            repeats.append((index, _characters_matched(arguments[2], flags)))
    for first in range(len(repeats)):
        for second in range(first + 1, len(repeats)):
            left, left_chars = repeats[first]
            right, right_chars = repeats[second]
            if not all(
                _can_match_nothing(*node) for node in nodes[left + 1 : right]
            ):
                continue
            if (
                left_chars is None
                or right_chars is None
                or left_chars & right_chars
            ):
                return True
    return any(
        _repeats_overlap(part, flags)
        for _opcode, arguments in nodes
        for part in _pattern_parts(arguments)
    )


def _explosive_pattern_error(pattern: str, flags: int) -> str | None:
    """One plain sentence if this pattern's shape could outlast every limit.

    ``None`` means the pattern is a shape the search's clock can hold. Never
    raises: a pattern that cannot be parsed here has already been refused by
    the compiler above, with the engine's own reason.
    """
    nested = "repeats a group whose own content repeats or offers alternatives"
    side_by_side = (
        "repeats two pieces side by side that can both match the same "
        "characters"
    )
    try:
        if _re_parse is None:
            raise RuntimeError("this Python has no regular-expression parser")
        parsed = _re_parse(pattern, flags)
        if _work_can_explode(parsed):
            shape = nested
        elif _repeats_overlap(parsed, flags):
            shape = side_by_side
        else:
            return None
    except re.error:  # already refused above, with the engine's own reason
        return None
    except Exception:  # noqa: BLE001 — a shape this door cannot read is read crudely
        if _QUANTIFIED_GROUP.search(pattern) is None:
            return None
        shape = nested
    return (
        f"'pattern' {pattern!r} {shape}, and that shape can make the search "
        "engine's work grow past any time limit this door is able to enforce, "
        "so it is refused before any file is read — send 'fixed_string': true "
        "to search for it as plain text, or write it so that no repeated piece "
        "can be matched two ways"
    )


def process_code_search_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, pattern, under?, fixed_string?, case_insensitive?,
    max_results?}`` → matching lines across the repository's tracked files.

    Python's own regular expressions over files this service reads itself:
    there is no grep, no shell and no program of any kind started here — git
    is asked once for the tracked listing and never again, so the walk costs
    no processes at all. Only files git tracks are opened, and a tracked link
    is opened only when the file it lands on is tracked too, so no line of an
    untracked file can come back as a match. A
    pattern that does not compile is refused with the reason the regular
    expression engine gave, so the caller can fix it. ``fixed_string`` asks
    for the pattern to be taken literally, which is what somebody searching
    for ``get_user(`` wants. Matches, the length of each searched and returned
    line and the time spent are all capped, and the answer says which cap it
    met. Never raises.

    The time limit is read before every file AND before every line, so a
    search always ends and says whether it ended early. The one thing no clock
    in this process can interrupt is a single ``search()`` call inside the
    engine, so two other limits stand there instead. At most
    :data:`CODE_SEARCH_MAX_LINE_CHARS` characters of any one line are handed to
    the engine, and ``long_lines_partly_searched`` counts the lines that were
    longer than that, so a caller is never told a whole line was searched when
    part of it was. And a pattern of either shape whose work grows with every
    character of the line — a group repeated around something that itself
    repeats, or two repeated pieces side by side that can both match the same
    character — is refused in one sentence before any file is read. A pattern
    that passes both checks and still outlasts the clock is possible in
    principle; both shapes we have been able to make do that are refused here.

    With ``commit`` (7 October 2026) the search walks that commit's files, out
    of git's objects, and never the working tree (see the code door at a
    commit, below).
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    if payload.get("commit") is not None:
        return _code_at_commit("search", payload, config)
    repo_path, tracked, refusal = _code_repo_and_files(payload, config)
    if refusal is not None or repo_path is None or tracked is None:
        return refusal or (500, {"error": "the sidecar could not read the repository"})
    compiled, pattern, fixed, refusal = _search_pattern(payload)
    if refusal is not None or compiled is None:
        return refusal or (400, {"error": "'pattern' could not be used"})
    prefix, error = _code_under_error(repo_path, payload.get("under"))
    if error:
        return 400, {"error": error}
    wanted, error = _positive_int(payload.get("max_results"), what="max_results")
    if error:
        return 400, {"error": error}
    limit = min(wanted or CODE_SEARCH_MAX_MATCHES, CODE_SEARCH_MAX_MATCHES)

    # The tracked list is turned into a set ONCE, here, and every file in the
    # walk below is tested against it in memory. The walk must never start a
    # process per file: this door pays for git exactly once a request (the
    # listing above), and a repository with three thousand tracked files would
    # otherwise be three thousand git processes for one search.
    tracked_set = set(tracked)

    def contents() -> Any:
        for path in _under_filter(tracked, prefix):

            def read(path: str = path) -> bytes | None:
                resolved, _error = _resolve_inside_repo(repo_path, path, what="path")
                if resolved is None or not resolved.is_file():
                    return None
                # A tracked link whose target git does not track is passed
                # over unsearched, exactly as a link out of the tree already
                # is: a search that matched a line of an untracked file would
                # hand back its contents, which is the one thing this door
                # must never do.
                if _resolved_not_tracked_error(repo_path, resolved, path, tracked_set):
                    return None
                try:
                    if resolved.stat().st_size > CODE_MAX_FILE_BYTES:
                        return None
                    return resolved.read_bytes()
                except OSError:
                    return None

            yield path, read

    return 200, _search_walk(compiled, pattern, fixed, prefix, limit, contents())


def _search_pattern(
    payload: dict[str, Any],
) -> tuple[Any, str, bool, tuple[int, dict[str, Any]] | None]:
    """``(compiled, pattern, fixed, None)``, or the refusal already shaped."""
    pattern = payload.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        return None, "", False, (400, {"error": "'pattern' is required (the text to search for)"})
    if len(pattern) > CODE_SEARCH_MAX_PATTERN_CHARS:
        return None, pattern, False, (
            400,
            {
                "error": (
                    f"'pattern' is {len(pattern)} characters, over this door's "
                    f"limit of {CODE_SEARCH_MAX_PATTERN_CHARS}"
                )
            },
        )
    fixed = bool(payload.get("fixed_string", False))
    flags = re.IGNORECASE if bool(payload.get("case_insensitive", False)) else 0
    try:
        compiled = re.compile(re.escape(pattern) if fixed else pattern, flags)
    except re.error as exc:
        return None, pattern, fixed, (
            400,
            {
                "error": (
                    f"'pattern' {pattern!r} is not a regular expression this door "
                    f"can use ({exc}) — fix it, or send 'fixed_string': true to "
                    "search for it as plain text"
                )
            },
        )
    if not fixed:
        explosive = _explosive_pattern_error(pattern, flags)
        if explosive is not None:
            return None, pattern, fixed, (400, {"error": explosive})
    return compiled, pattern, fixed, None


def _search_walk(
    compiled: Any,
    pattern: str,
    fixed: bool,
    prefix: str | None,
    limit: int,
    contents: Any,
) -> dict[str, Any]:
    """The search's walk over ``(path, read)`` pairs, in order: ``read()``
    gives the file's bytes, or ``None`` for a file passed over unsearched."""
    matches: list[dict[str, Any]] = []
    files_searched = 0
    long_lines = 0
    capped = False
    timed_out = False
    deadline = time.monotonic() + CODE_SEARCH_TIMEOUT_SECONDS
    for path, read in contents:
        if len(matches) >= limit:
            capped = True
            break
        if time.monotonic() > deadline:
            timed_out = True
            break
        data = read()
        if data is None or _looks_binary(data):
            continue
        files_searched += 1
        for number, line in enumerate(
            _split_lines(data.decode("utf-8", errors="replace")), start=1
        ):
            # The clock is read here as well as once per file, because one
            # file can carry more lines than the whole rest of a repository
            # and a limit checked only at a file boundary is not a limit.
            if time.monotonic() > deadline:
                timed_out = True
                break
            # Only this much of the line is handed to the engine, and the
            # count below means the answer can say so.
            over_cap = len(line) > CODE_SEARCH_MAX_LINE_CHARS
            if over_cap:
                long_lines += 1
            searched = line[:CODE_SEARCH_MAX_LINE_CHARS] if over_cap else line
            if not compiled.search(searched):
                continue
            if len(matches) >= limit:
                capped = True
                break
            matches.append(
                {
                    "path": path,
                    "line": number,
                    "text": searched,
                    "line_truncated": over_cap,
                }
            )
        if timed_out:
            break
    return {
        "pattern": pattern,
        "fixed_string": fixed,
        "under": prefix,
        "matches": matches,
        "count": len(matches),
        "files_searched": files_searched,
        "capped": capped,
        "cap": limit,
        "line_cap": CODE_SEARCH_MAX_LINE_CHARS,
        "long_lines_partly_searched": long_lines,
        "timed_out": timed_out,
    }


# ---------------------------------------------------------------------------
# The code door AT A COMMIT (7 October 2026)
# ---------------------------------------------------------------------------
#
# WHY. Every route above reads the clone's WORKING TREE. The factory's own
# clone inside a sandbox is not kept on the commit a piece of work starts
# from: on 7 October its checked-out main was four days behind its remote's
# main, and its working tree carried the factory's own edits to two deploy
# files. Every plan written in those four days was shown four-day-old code,
# and one planned "nothing found" for a route the project already had.
#
# So each of the four routes takes an optional ``commit``: the commit the
# work starts from, which the planner already records. With it, nothing is
# read from the working tree at all. The listing is ``git ls-tree`` of that
# commit, every byte is read out of git's own objects (``git cat-file``), and
# the working tree, the index and any local edit cannot reach the answer.
# A symbolic link is followed inside the commit only, to a file the commit
# itself holds, so nothing outside the commit can be served through one.
#
# A commit the clone does not have is fetched once from the clone's remote
# (the same fetch the starting rule makes); one still missing after that is
# refused with ``409`` and ``commit_unavailable``: "could not read the
# starting commit". Never the working tree instead. Every answer made at a
# commit carries that commit's full id as ``commit``, so a caller can tell a
# helper that read at the commit from one too old to know the field.
#
# Without ``commit`` every route answers exactly as before.

#: A commit as this door takes it: a full or abbreviated id, lower-case hex.
_CODE_COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")
#: Git's modes for an ordinary file, a symbolic link and a submodule.
_CODE_FILE_MODES = frozenset({"100644", "100755"})
_CODE_LINK_MODE = "120000"
_CODE_GITLINK_MODE = "160000"
#: How many links in a row are followed before the chain is refused.
_CODE_MAX_LINK_HOPS = 8


@dataclass(frozen=True)
class _TreeEntry:
    mode: str
    oid: str
    size: int | None


class _GitStalled(OSError):
    """git stopped producing output within :data:`CODE_GIT_TIMEOUT_SECONDS`."""


class _DeadlinePipe:
    """A child's stdout read with a deadline on every wait for output. A
    child that goes quiet past the deadline is killed and reaped, and the
    read raises :class:`_GitStalled` with one plain sentence."""

    def __init__(self, process: "subprocess.Popen[bytes]", what: str) -> None:
        self.process = process
        self.what = what
        self.buffer = b""
        assert process.stdout is not None
        self._fd = process.stdout.fileno()

    def _more(self) -> bytes:
        # poll(), never select(): select() refuses any descriptor numbered
        # 1024 or more, which a long-running helper reaches (coach check 2).
        import select

        poller = select.poll()
        poller.register(self._fd, select.POLLIN | select.POLLHUP | select.POLLERR)
        ready = poller.poll(CODE_GIT_TIMEOUT_SECONDS * 1000)
        if not ready:
            self.stop()
            raise _GitStalled(
                f"git stopped answering while {self.what} (no output for "
                f"{CODE_GIT_TIMEOUT_SECONDS:g} seconds); it was stopped"
            )
        return os.read(self._fd, CODE_READ_CHUNK_BYTES)

    def read(self, size: int = -1) -> bytes:
        """Up to ``size`` bytes (``b""`` at the end), as a file's read."""
        if not self.buffer:
            self.buffer = self._more()
        if size < 0 or size >= len(self.buffer):
            out, self.buffer = self.buffer, b""
        else:
            out, self.buffer = self.buffer[:size], self.buffer[size:]
        return out

    def read_line(self) -> bytes:
        while b"\n" not in self.buffer:
            chunk = self._more()
            if not chunk:
                break
            self.buffer += chunk
        line, sep, rest = self.buffer.partition(b"\n")
        self.buffer = rest
        return line + sep

    def read_exactly(self, size: int) -> bytes:
        while len(self.buffer) < size:
            chunk = self._more()
            if not chunk:
                break
            self.buffer += chunk
        out, self.buffer = self.buffer[:size], self.buffer[size:]
        return out

    def stop(self) -> None:
        try:
            self.process.kill()
        except OSError:
            pass
        try:
            self.process.wait(timeout=CODE_GIT_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            pass


class _CommitTree:
    """One commit's tracked files, read only out of git's objects."""

    def __init__(self, repo_path: Path, commit: str, entries: dict[str, _TreeEntry]) -> None:
        self.repo_path = repo_path
        self.commit = commit
        self.entries = entries
        self.files = sorted(entries)
        self._batch: _DeadlinePipe | None = None
        #: Set once git stalls: every later read of this request says it.
        self.stalled: str | None = None

    # -- reading blobs ------------------------------------------------------

    def _git_argv(self, *args: str) -> list[str]:
        """The command for :func:`forge.project_git.open_git`, which starts
        every git reader here (14 October 2026): the protected command line
        and environment, git's own error text discarded."""
        return ["-c", "safe.directory=*", "-C", str(self.repo_path), *args]

    def _open(self, *args: str, stdin: Any = None) -> "subprocess.Popen[bytes]":
        """Start one streaming git reader through the helper. Raises
        ``OSError`` (the helper's ``GitRefused``) when it is refused."""
        return open_git(
            self._git_argv(*args), stdin=stdin, timeout=CODE_GIT_TIMEOUT_SECONDS
        )

    def blob(self, oid: str) -> bytes:
        """One object's whole content, through one ``cat-file --batch``
        process kept for the request, so a search costs one process, not one
        per file. Every wait for output has the door's git deadline; a git
        that stalls is stopped, and this and every later read raise
        :class:`_GitStalled`. Raises ``OSError`` when git cannot answer."""
        if self.stalled is not None:
            raise _GitStalled(self.stalled)
        if self._batch is None:
            process = self._open("cat-file", "--batch", stdin=subprocess.PIPE)
            self._batch = _DeadlinePipe(process, f"reading the commit {self.commit[:12]}")
        batch = self._batch
        stdin = batch.process.stdin
        assert stdin is not None
        try:
            stdin.write(oid.encode("ascii") + b"\n")
            stdin.flush()
            header = batch.read_line().decode("ascii", errors="replace").split()
            if len(header) != 3 or header[1] != "blob":
                # A fixed sentence: what git printed about the object is not
                # passed on to the caller (14 October 2026).
                raise OSError(f"git could not read object {oid} as a file's content")
            size = int(header[2])
            data = batch.read_exactly(size)
            batch.read_exactly(1)
        except _GitStalled as exc:
            self.stalled = str(exc)
            self._batch = None
            raise
        if len(data) != size:
            raise OSError(f"git answered {len(data)} of the {size} bytes of object {oid}")
        return data

    def stream(self, oid: str) -> Any:
        """A context manager giving a binary stream of one object, for a
        file too big to hold whole, with the same deadline on every wait;
        the process is stopped and reaped when the stream ends."""
        import contextlib

        @contextlib.contextmanager
        def opened() -> Any:
            if self.stalled is not None:
                raise _GitStalled(self.stalled)
            process = self._open("cat-file", "blob", oid)
            pipe = _DeadlinePipe(process, f"reading a file at the commit {self.commit[:12]}")
            try:
                yield pipe
            except _GitStalled as exc:
                self.stalled = str(exc)
                raise
            finally:
                pipe.stop()

        return opened

    def close(self) -> None:
        if self._batch is not None:
            self._batch.stop()
            self._batch = None

    # -- which file a path is -----------------------------------------------

    def landed(self, path: str) -> tuple[str | None, _TreeEntry | None, str | None]:
        """``(path it lands on, its entry, None)`` or ``(None, None, why)``.

        An ordinary file is itself. A symbolic link is followed inside the
        commit, up to :data:`_CODE_MAX_LINK_HOPS` links, and must land on an
        ordinary file the commit holds; a link out of the tree, to nothing,
        or to a folder or a submodule is refused. A submodule is refused."""
        import posixpath

        current = path
        for _hop in range(_CODE_MAX_LINK_HOPS + 1):
            entry = self.entries.get(current)
            if entry is None:
                if current == path:
                    return None, None, (
                        f"{path} is not a file at the commit {self.commit[:12]}, so "
                        "this door will not read it — at a commit it serves that "
                        "commit's own files and nothing else"
                    )
                return None, None, (
                    f"{path} is a link to {current}, which is not a file at the "
                    f"commit {self.commit[:12]}, so this door will not read it"
                )
            if entry.mode in _CODE_FILE_MODES:
                return current, entry, None
            if entry.mode == _CODE_GITLINK_MODE:
                return None, None, (
                    f"{current} is a submodule at the commit {self.commit[:12]}, "
                    "not a file, so this door will not read it"
                )
            if entry.mode != _CODE_LINK_MODE:
                return None, None, f"{current} is not a file this door reads (mode {entry.mode})"
            if (entry.size or 0) > CODE_MAX_FILE_BYTES:
                # A link's target is a path; one this big is not read at all.
                return None, None, _over_size_error(current, entry.size or 0, "a link this size is not followed")
            try:
                target = self.blob(entry.oid).decode("utf-8", errors="replace")
            except OSError as exc:
                return None, None, _unreadable_error(current, exc)
            if target.startswith("/"):
                return None, None, (
                    f"{path} is a link to {target}, outside the repository — this "
                    "door reads only files inside it"
                )
            joined = posixpath.normpath(posixpath.join(posixpath.dirname(current), target))
            if joined == ".." or joined.startswith("../") or joined == ".":
                return None, None, (
                    f"{path} is a link that leaves the repository, so this door "
                    "will not read it"
                )
            current = joined
        return None, None, f"{path} is a chain of more than {_CODE_MAX_LINK_HOPS} links"

    def text(
        self, path: str, *, over_size_advice: str = OVER_SIZE_READ_ADVICE
    ) -> tuple[str | None, int, tuple[int, dict[str, Any]] | None]:
        """As :func:`_read_text_file`, out of the commit."""
        landed, entry, why = self.landed(path)
        if why is not None or entry is None or landed is None:
            return None, 0, (400, {"error": why or f"{path} could not be read"})
        size = entry.size or 0
        if size > CODE_MAX_FILE_BYTES:
            return None, size, (400, {"error": _over_size_error(path, size, over_size_advice)})
        try:
            data = self.blob(entry.oid)
        except OSError as exc:
            return None, size, (400, {"error": _unreadable_error(path, exc)})
        if _looks_binary(data):
            return None, size, (400, {"error": _not_text_error(path)})
        return data.decode("utf-8", errors="replace"), size, None


def _open_commit_tree(
    repo_path: Path, commit: Any, fetch_address: str | None = None,
    git_door: str | None = None,
) -> tuple[_CommitTree | None, tuple[int, dict[str, Any]] | None]:
    """The commit's tree, or the refusal already shaped. Fetches the
    project's recorded address (``fetch_address``) once when the commit is
    not in the clone; a commit still missing is ``409`` with
    ``commit_unavailable`` and never the working tree."""
    if not isinstance(commit, str) or not _CODE_COMMIT_RE.fullmatch(commit):
        return None, (
            400,
            {"error": "'commit' must be a commit id: 7 to 40 lower-case hex characters"},
        )

    def resolve() -> str | None:
        # Through the one git helper (14 October 2026).
        completed = run_git(
            [
                "-c", "safe.directory=*", "-C", str(repo_path),
                "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}",
            ],
            timeout=CODE_GIT_TIMEOUT_SECONDS,
        )
        out = (completed.stdout or "").strip()
        return out if completed.returncode == 0 and out else None

    try:
        full = resolve()
        fetched = ""
        if full is None:
            from forge.deploy.candidate_tree import fetch_remote_start_point

            answer = _run_coroutine(
                fetch_remote_start_point(
                    repo_path, None, fetch_address=fetch_address, git_door=git_door
                )
            )
            fetched = (
                f"; its remote was fetched and {answer.branch} is at {answer.commit}"
                if answer.ok
                else f"; fetching its remote failed: {answer.refusal}"
            )
            full = resolve()
        if full is None:
            return None, (
                409,
                {
                    "error": (
                        f"could not read the starting commit {commit}: it is not in "
                        f"the clone at {repo_path}{fetched}"
                    ),
                    "commit_unavailable": True,
                },
            )
        # Through the one git helper (14 October 2026); bytes, as before.
        listed = run_git(
            [
                "-c", "safe.directory=*", "-C", str(repo_path),
                "ls-tree", "-r", "-z", "-l", "--full-tree", full,
            ],
            text=False,
            timeout=CODE_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired, Exception) as exc:  # noqa: BLE001
        return None, (500, {"error": f"sidecar git error: {type(exc).__name__}: {exc}"})
    if listed.returncode != 0:
        # This sentence reaches the planner model, so it carries only the
        # helper's fixed sentence, never git's own words (14 October 2026).
        detail = (listed.stderr or b"").decode("utf-8", errors="replace").strip() or (
            failure_sentence("ls-tree", listed.returncode)
        )
        return None, (
            500,
            {"error": f"git could not list the files of the commit {full[:12]} ({detail})"},
        )
    entries: dict[str, _TreeEntry] = {}
    for record in listed.stdout.split(b"\0"):
        if not record:
            continue
        head, _, name = record.partition(b"\t")
        parts = head.decode("ascii", errors="replace").split()
        if len(parts) != 4 or parts[1] == "tree":
            continue
        size = int(parts[3]) if parts[3].isdigit() else None
        entries[name.decode("utf-8", errors="replace")] = _TreeEntry(parts[0], parts[2], size)
    return _CommitTree(repo_path, full, entries), None


def _code_at_commit(
    kind: str, payload: dict[str, Any], config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """One of the four routes, answered at ``payload['commit']``."""
    repo_path, error = _resolve_repo_key(payload, config)
    if error or repo_path is None:
        return 400, {"error": error}
    error = _code_repo_error(repo_path)
    if error:
        return 400, {"error": error}
    fetch_address, error = _fetch_address_of(payload)
    if error:
        return 400, {"error": error}
    git_door, _ = _git_door_of(payload)
    tree, refusal = _open_commit_tree(
        repo_path, payload.get("commit"), fetch_address, git_door
    )
    if refusal is not None or tree is None:
        return refusal or (500, {"error": "the sidecar could not read the commit"})
    try:
        handler = {
            "list-files": _list_files_at,
            "read-file": _read_file_at,
            "imports": _imports_at,
            "search": _search_at,
            "query": _query_at,
        }[kind]
        status, body = handler(tree, payload)
    finally:
        tree.close()
    if tree.stalled is not None and kind != "search":
        # git went quiet past the door's deadline and was stopped: said as
        # what it is, never as a file that is not there.
        return 504, {"error": tree.stalled, "git_stalled": True}
    if status == 200:
        body["commit"] = tree.commit
    return status, body


# ---------------------------------------------------------------------------
# Code search at a commit (12 October 2026)
#
# The pinned programs (ripgrep, Probe, ast-grep) read files on disk, not git
# objects, so the commit's tracked files are written once into an immutable
# snapshot folder in the helper's own temporary storage — never the product
# clone, its working tree or the receipts — and searched there. The runner is
# GuardKitFactory's ``code_search``, installed in this same image. Every file
# the snapshot leaves out is named in the answer's ``source.omitted``, and an
# omission inside the searched path makes the answer ``partial``, never
# ``no_matches``.

#: Where commit snapshots are kept; the helper's temporary folder by default.
CODE_SNAPSHOT_ROOT_ENV: str = "FORGE_CODE_SNAPSHOT_ROOT"
#: How many commit snapshots are kept; older ones are removed once no request
#: has used them for :data:`CODE_SNAPSHOT_IDLE_SECONDS` (a snapshot a request
#: may still be reading is never removed under it).
CODE_SNAPSHOT_KEEP: int = 4
CODE_SNAPSHOT_IDLE_SECONDS: float = 120.0
#: A half-written staging folder older than this is left over from a stopped
#: helper and is removed.
CODE_SNAPSHOT_STALE_STAGING_SECONDS: float = 3600.0
#: The most file bytes one snapshot holds.
CODE_SNAPSHOT_MAX_BYTES: int = 64 * 1024 * 1024
#: How long the search program may run.
CODE_QUERY_TIMEOUT_SECONDS: float = 30.0
#: The most characters one answer carries.
CODE_QUERY_MAX_CHARS: int = 60_000
CODE_QUERY_DEFAULT_CHARS: int = 24_000
#: Omitted files named in an answer; the rest are counted.
CODE_QUERY_OMITTED_SHOWN: int = 20

_SNAPSHOT_LOCK = threading.Lock()


def _snapshot_root() -> Path:
    import tempfile

    return Path(os.environ.get(CODE_SNAPSHOT_ROOT_ENV) or tempfile.gettempdir()) / (
        "forge-code-snapshots"
    )


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _prune_snapshots(root: Path, keep: str) -> None:
    """Keep the newest :data:`CODE_SNAPSHOT_KEEP` snapshots; remove older ones
    no request has used for :data:`CODE_SNAPSHOT_IDLE_SECONDS`, and staging
    folders a stopped helper left behind."""
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    now = time.time()
    for staging in (p for p in entries if p.is_dir() and p.name.startswith(".")):
        if now - _mtime(staging) >= CODE_SNAPSHOT_STALE_STAGING_SECONDS:
            shutil.rmtree(staging, ignore_errors=True)
    folders = [p for p in entries if p.is_dir() and not p.name.startswith(".")]
    folders.sort(key=_mtime, reverse=True)
    for folder in folders[CODE_SNAPSHOT_KEEP:]:
        if folder.name == keep or now - _mtime(folder) < CODE_SNAPSHOT_IDLE_SECONDS:
            continue
        shutil.rmtree(folder, ignore_errors=True)
        with contextlib.suppress(OSError):
            (root / f"{folder.name}.json").unlink()


def _commit_snapshot(tree: _CommitTree) -> tuple[Path, dict[str, Any]]:
    """The commit's tracked files on disk, and what was left out.

    Written into a hidden staging folder and renamed into place, so a
    reader never sees half a snapshot and two plans of one commit share it.
    Raises ``OSError`` (including :class:`_GitStalled`) when git cannot
    answer.
    """
    import uuid

    root = _snapshot_root()
    root.mkdir(parents=True, exist_ok=True)
    final = root / tree.commit
    manifest_path = root / f"{tree.commit}.json"
    with _SNAPSHOT_LOCK:
        if final.is_dir() and manifest_path.is_file():
            os.utime(final)
            return final, json.loads(manifest_path.read_text(encoding="utf-8"))
    staging = root / f".{tree.commit}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    staging.mkdir()
    omitted: list[dict[str, str]] = []
    written = 0
    total = 0
    try:
        for path in tree.files:
            entry = tree.entries[path]
            parts = Path(path).parts
            if not parts or Path(path).is_absolute() or ".." in parts:
                omitted.append({"path": path, "reason": "unsafe path"})
            elif entry.mode == _CODE_LINK_MODE:
                omitted.append({"path": path, "reason": "symbolic link"})
            elif not entry.mode.startswith("100"):
                omitted.append({"path": path, "reason": "not a regular file"})
            elif written >= CODE_MAX_TRACKED_PATHS:
                omitted.append({"path": path, "reason": "beyond the path limit"})
            elif entry.size is None or entry.size > CODE_MAX_FILE_BYTES:
                omitted.append({"path": path, "reason": "larger than the file size limit"})
            elif total + entry.size > CODE_SNAPSHOT_MAX_BYTES:
                omitted.append({"path": path, "reason": "beyond the snapshot size limit"})
            else:
                try:
                    data = tree.blob(entry.oid)
                except _GitStalled:
                    raise
                except OSError:
                    omitted.append({"path": path, "reason": "could not be read from git"})
                    continue
                target = staging / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                target.chmod(0o444)
                written += 1
                total += entry.size
        manifest = {
            "commit": tree.commit,
            "files": written,
            "bytes": total,
            "omitted": omitted,
        }
        with _SNAPSHOT_LOCK:
            if final.is_dir() and manifest_path.is_file():
                shutil.rmtree(staging, ignore_errors=True)
                os.utime(final)
                return final, json.loads(manifest_path.read_text(encoding="utf-8"))
            if final.exists():
                shutil.rmtree(final, ignore_errors=True)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            staging.rename(final)
        _prune_snapshots(root, keep=final.name)
        return final, manifest
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _load_code_search() -> Any:
    """GuardKitFactory's ``code_search`` module, loaded on its own.

    The module uses only the standard library. Importing it as
    ``guardkitfactory.code_search`` would first run the package's
    ``__init__``, which imports the whole agent harness and changes this
    process's environment, so the file is loaded by itself instead. Raises
    ``ImportError`` when GuardKitFactory is not installed.
    """
    with _CODE_SEARCH_LOAD_LOCK:
        cached = sys.modules.get("_forge_code_search")
        if cached is not None:
            return cached
        return _load_code_search_once()


#: One request at a time loads the module, so none sees it half loaded.
_CODE_SEARCH_LOAD_LOCK = threading.Lock()


def _load_code_search_once() -> Any:
    package = importlib.util.find_spec("guardkitfactory")
    locations = list(package.submodule_search_locations or []) if package else []
    source = next(
        (Path(where) / "code_search.py" for where in locations
         if (Path(where) / "code_search.py").is_file()),
        None,
    )
    if source is None:
        raise ImportError("guardkitfactory.code_search is not installed")
    spec = importlib.util.spec_from_file_location("_forge_code_search", source)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {source}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["_forge_code_search"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("_forge_code_search", None)
        raise
    return module


def _query_at(tree: _CommitTree, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        code_search = _load_code_search()
    except Exception as exc:  # noqa: BLE001 — any failure to load is "not installed"
        return 503, {"error": f"code search is not installed in this image ({exc})"}
    operation = payload.get("operation")
    if operation not in code_search.OPERATIONS:
        return 400, {
            "error": f"'operation' must be one of {', '.join(code_search.OPERATIONS)}"
        }
    try:
        snapshot, manifest = _commit_snapshot(tree)
    except _GitStalled as exc:
        return 504, {"error": str(exc), "git_stalled": True}
    except OSError as exc:
        return 500, {"error": f"could not write the commit's snapshot: {exc}"}
    try:
        max_chars = int(payload.get("max_chars") or CODE_QUERY_DEFAULT_CHARS)
    except (TypeError, ValueError):
        max_chars = CODE_QUERY_DEFAULT_CHARS
    max_chars = max(2_000, min(CODE_QUERY_MAX_CHARS, max_chars))
    omitted = manifest.get("omitted") or []
    answer = code_search.run(
        operation,
        snapshot,
        query=str(payload.get("query") or ""),
        mode=str(payload.get("mode") or "ranked"),
        path=payload.get("path") if isinstance(payload.get("path"), str) else None,
        pattern=str(payload.get("pattern") or ""),
        language=str(payload.get("language") or ""),
        items=str(payload.get("items") or "all"),
        max_results=payload.get("max_results"),
        max_chars=max_chars,
        timeout_s=CODE_QUERY_TIMEOUT_SECONDS,
        # The answer names the first few omitted files and counts the rest;
        # the runner gets the whole list to decide whether the search was
        # complete, without copying it into the answer.
        source={
            "kind": "commit",
            "commit": tree.commit,
            "files": manifest.get("files"),
            "omitted": omitted[:CODE_QUERY_OMITTED_SHOWN],
            "omitted_count": len(omitted),
        },
        omitted=omitted,
        respect_ignore=False,
    )
    return 200, answer


def process_code_query_request(
    payload: Any, *, config: ForgeConfig
) -> tuple[int, dict[str, Any]]:
    """``{repo, commit, operation, query?, mode?, path?, pattern?, language?,
    items?, max_results?, max_chars?}`` → one code search answer at the commit.

    The commit is required: this route only ever answers about a recorded
    commit, read out of git's objects into a snapshot, never the clone's
    working tree. The answer's ``status`` says whether the search covered
    everything (``ok``/``no_matches``), only part (``partial``, with every
    reason in ``truncation``), or could not run. Never raises.
    """
    if not isinstance(payload, dict):
        return 400, {"error": "request body must be a JSON object"}
    if payload.get("commit") is None:
        return 400, {
            "error": "'commit' is required: /code/query only answers at a recorded commit"
        }
    return _code_at_commit("query", payload, config)


def _under_at(tree: _CommitTree, value: Any) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    error = _relative_path_error(value, what="under")
    if error:
        return None, error
    prefix = str(value).rstrip("/")
    if not any(path.startswith(prefix + "/") for path in tree.files):
        return None, (
            f"'under' {str(value)!r} is not a directory at the commit {tree.commit[:12]}"
        )
    return prefix, None


def _list_files_at(tree: _CommitTree, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    prefix, error = _under_at(tree, payload.get("under"))
    if error:
        return 400, {"error": error}
    chosen = _under_filter(tree.files, prefix)
    return 200, {
        "files": chosen[:CODE_MAX_TRACKED_PATHS],
        "count": min(len(chosen), CODE_MAX_TRACKED_PATHS),
        "total_tracked": len(tree.files),
        "under": prefix,
        "capped": len(chosen) > CODE_MAX_TRACKED_PATHS,
        "cap": CODE_MAX_TRACKED_PATHS,
    }


def _read_file_at(tree: _CommitTree, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    relative = payload.get("path")
    error = _relative_path_error(relative, what="path")
    if error:
        return 400, {"error": error}
    relative = str(relative)
    landed, entry, why = tree.landed(relative)
    if why is not None or entry is None or landed is None:
        return 400, {"error": why or f"{relative} could not be read"}
    first, error = _positive_int(payload.get("first_line"), what="first_line")
    if error:
        return 400, {"error": error}
    last, error = _positive_int(payload.get("last_line"), what="last_line")
    if error:
        return 400, {"error": error}
    if first is not None and last is not None and last < first:
        return 400, {
            "error": (
                f"'last_line' {last} is before 'first_line' {first}, so there "
                "are no lines to read"
            )
        }
    size = entry.size or 0
    partial = size > CODE_MAX_FILE_BYTES
    if partial:
        if first is None and last is None:
            return 400, {"error": _over_size_error(relative, size, OVER_SIZE_READ_ADVICE)}
        lines, refusal = _read_line_window(tree.stream(entry.oid), relative, first or 1, last)
        if refusal is not None or lines is None:
            return refusal or (500, {"error": f"{relative} could not be read"})
    else:
        text, _size, refusal = tree.text(relative)
        if refusal is not None or text is None:
            return refusal or (500, {"error": f"{relative} could not be read"})
        lines = _split_lines(text)
    start = (first or 1) - 1
    note: str | None = None
    if partial:
        chosen = lines
        total: int | None = None
        if not chosen:
            return 400, {
                "error": (
                    f"'first_line' {start + 1} is past the end of {relative}, "
                    "which has fewer lines than that"
                )
            }
        note = (
            f"{relative} is {size} bytes, over this door's limit of "
            f"{CODE_MAX_FILE_BYTES} bytes, so only the lines you asked for "
            "were read — the number of lines in the whole file is not known "
            "from here"
        )
    else:
        if start >= len(lines) and lines:
            return 400, {
                "error": (
                    f"'first_line' {start + 1} is past the end of {relative}, "
                    f"which has {len(lines)} lines"
                )
            }
        end = last if last is not None else len(lines)
        chosen = lines[start:end]
        total = len(lines)
    return 200, {
        "path": relative,
        "content": "\n".join(chosen) + ("\n" if chosen else ""),
        "bytes": size,
        "total_lines": total,
        "first_line": start + 1,
        "last_line": start + len(chosen),
        "partial": partial,
        "note": note,
    }


def _imports_at(tree: _CommitTree, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    relative = payload.get("path")
    error = _relative_path_error(relative, what="path")
    if error:
        return 400, {"error": error}
    relative = str(relative).rstrip("/")
    if relative in tree.entries:
        chosen = [relative]
    else:
        chosen = _under_filter(tree.files, relative)
        if not chosen:
            return 400, {
                "error": (
                    f"{relative} is not a file at the commit {tree.commit[:12]}, and "
                    "that commit holds no files under it either, so there is "
                    "nothing here to read imports from"
                )
            }
    capped = len(chosen) > CODE_IMPORTS_MAX_FILES
    chosen = chosen[:CODE_IMPORTS_MAX_FILES]
    files: list[dict[str, Any]] = []
    for path in chosen:
        entry: dict[str, Any] = {"path": path, "imports": []}
        if Path(path).suffix not in CODE_PYTHON_SUFFIXES:
            entry["language"] = "other"
            entry["note"] = (
                f"{path} is not a Python file; this door reads imports by "
                "parsing Python and does not guess at other languages"
            )
            files.append(entry)
            continue
        entry["language"] = "python"
        text, _size, refusal = tree.text(path, over_size_advice=OVER_SIZE_IMPORTS_ADVICE)
        if refusal is not None or text is None:
            entry["note"] = (refusal[1].get("error") if refusal else None) or (
                f"{path} could not be read"
            )
            files.append(entry)
            continue
        try:
            entry["imports"] = _import_statements(text)
        except SyntaxError as exc:
            entry["note"] = (
                f"{path} does not parse as Python (line {exc.lineno}: "
                f"{exc.msg}), so its imports were not read"
            )
        except (ValueError, RecursionError) as exc:
            entry["note"] = (
                f"{path} could not be parsed as Python: {type(exc).__name__}: {exc}"
            )
        files.append(entry)
    return 200, {
        "path": relative,
        "files": files,
        "files_walked": len(files),
        "capped": capped,
        "cap": CODE_IMPORTS_MAX_FILES,
    }


def _search_at(tree: _CommitTree, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    compiled, pattern, fixed, refusal = _search_pattern(payload)
    if refusal is not None or compiled is None:
        return refusal or (400, {"error": "'pattern' could not be used"})
    prefix, error = _under_at(tree, payload.get("under"))
    if error:
        return 400, {"error": error}
    wanted, error = _positive_int(payload.get("max_results"), what="max_results")
    if error:
        return 400, {"error": error}
    limit = min(wanted or CODE_SEARCH_MAX_MATCHES, CODE_SEARCH_MAX_MATCHES)

    def contents() -> Any:
        for path in _under_filter(tree.files, prefix):

            def read(path: str = path) -> bytes | None:
                # A link is followed inside the commit only, to a file the
                # commit holds; anything else is passed over unsearched.
                _landed, entry, why = tree.landed(path)
                if why is not None or entry is None:
                    return None
                if (entry.size or 0) > CODE_MAX_FILE_BYTES:
                    return None
                try:
                    return tree.blob(entry.oid)
                except OSError:
                    return None

            yield path, read

    body = _search_walk(compiled, pattern, fixed, prefix, limit, contents())
    if tree.stalled is not None:
        # The walk was cut short by git going quiet: the answer is partial,
        # and says so the way a search that ran out of time does.
        body["timed_out"] = True
        body["stalled"] = tree.stalled
    return 200, body


# ---------------------------------------------------------------------------
# Config resolution (re-read per request so path changes are picked up)
# ---------------------------------------------------------------------------


ConfigLoader = Callable[[], ForgeConfig]


def default_config_loader() -> ForgeConfig:
    """Load the forge config the sidecar validates ``repo`` keys against.

    Reads ``FORGE_CONFIG_PATH`` (the systemd unit sets it), else ``./forge.yaml``.
    Raises :class:`SidecarConfigError` when neither is present.
    """
    env_path = os.environ.get("FORGE_CONFIG_PATH")
    if env_path:
        return load_config(Path(env_path))
    default = Path("forge.yaml")
    if default.exists():
        return load_config(default)
    raise SidecarConfigError(
        "no forge config: set FORGE_CONFIG_PATH or run from a directory that "
        "ships forge.yaml"
    )


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------


class _SidecarServer(ThreadingHTTPServer):
    """A ThreadingHTTPServer carrying the injected loader + runner seams."""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        config_loader: ConfigLoader,
        script_runner: ScriptRunner,
        merge_runner: MergeRunner = run_merge_command,
        check_runner: MergeRunner = run_merge_command,
        worktrees_root: Path | None = None,
        deploy_executor: DeployExecutor | None = None,
        project_runner: MergeRunner = run_project_program,
        planning_runner: MergeRunner = run_planning_container,
    ) -> None:
        super().__init__(server_address, handler_cls)
        # WHAT THIS HELPER IS EXECUTING NOW (one sandbox per project, stage S2,
        # design 2.3a, Codex S2 round 4): every POST from the moment it is
        # routed until its answer is written, in this process only. ``GET
        # /busy`` lists them, and the sandbox starter asks it immediately
        # before every stop, so a request whose answer was lost is never
        # stopped under while it still runs.
        self.executing: dict[int, dict[str, Any]] = {}
        self.executing_lock = threading.Lock()
        self._next_request = 0
        # The fix-journey legs among them, by the same number, so one can be
        # stopped from another request (``/guardkit-leg/cancel``).
        self.running_legs: dict[int, _RunningLeg] = {}
        #: Test hook: ``(number, route)``, called on the request's thread
        #: straight after its admission.
        self.after_admission: Callable[[int, str], None] | None = None
        self.config_loader = config_loader
        self.script_runner = script_runner
        # TWO RUNNERS, NOT ONE (13 October 2026). ``merge_runner`` starts the
        # build system (the merge and the legs) with the factory's list;
        # ``project_runner`` starts the PROJECT'S own programs (the declared
        # test and the live-gate driver on ``/run``) with none of it.
        self.merge_runner = merge_runner
        self.project_runner = project_runner
        # The container client a planning step is started with (28 October
        # 2026): only what it needs to reach this sandbox's engine.
        self.planning_runner = planning_runner
        # The git routes' seams: the subprocess core the declared checks run
        # through, and where the worktrees are made (None = the runner's own
        # default under the temp directory).
        self.check_runner = check_runner
        self.worktrees_root = worktrees_root
        # THE GATE ON EVERY DEPLOY THIS HELPER RUNS. One per service, because
        # one deploy command per target is a property of the SERVICE and not
        # of a request: two requests landing together have to meet the same
        # slot. ``None`` means this helper runs no deploys of the live thing
        # at all, and a request that owns a target is refused in plain words
        # rather than run ungated.
        self.deploy_executor = deploy_executor

    def admit(self, route: str, payload: Any) -> tuple[int, "_RunningLeg | None"]:
        """Note a request as executing and, for a leg, as cancellable — both
        under ONE hold of the lock, so a cancel sees both or neither (Codex
        round 2). The number to end it with, and the leg when it is one."""
        repo = payload.get("repo") if isinstance(payload, dict) else None
        leg: _RunningLeg | None = None
        with self.executing_lock:
            self._next_request += 1
            number = self._next_request
            self.executing[number] = {
                "route": route,
                "repo": str(repo)[:200] if isinstance(repo, str) else None,
                "started": time.monotonic(),
            }
            if route in (GUARDKIT_LEG_ROUTE, PLANNING_STEP_ROUTE):
                # A planning step is stopped exactly as a leg is, by its
                # build or its number (28 October 2026).
                raw = payload.get("build") if isinstance(payload, dict) else None
                build = raw.strip() if isinstance(raw, str) and raw.strip() else None
                leg = _RunningLeg(
                    number=number,
                    build=build,
                    what=(
                        "planning step"
                        if route == PLANNING_STEP_ROUTE
                        else "fix-journey leg"
                    ),
                )
                self.running_legs[number] = leg
        return number, leg

    def end_request(self, number: int) -> None:
        with self.executing_lock:
            self.executing.pop(number, None)
            self.running_legs.pop(number, None)

    def cancel_legs(self, payload: Any) -> tuple[int, dict[str, Any]]:
        """``POST /guardkit-leg/cancel``: stop the leg(s) named; never raises.

        ``{"build": id}`` stops every leg of that build running here (a
        journey runs one at a time); ``{"leg": n}`` the one ``GET /busy``
        numbers ``n``. Exactly one of the two. Answers once each process
        group has been stopped (TERM, then KILL after the grace).
        """
        if not isinstance(payload, dict):
            return 400, {"error": "request body must be a JSON object"}
        build = payload.get("build")
        number = payload.get("leg")
        if (build is None) == (number is None):
            return 400, {
                "error": (
                    "name the leg to stop by exactly one of 'build' (the build "
                    "it belongs to) or 'leg' (its number on GET /busy)"
                )
            }
        if build is not None and (
            not isinstance(build, str) or not BUILD_ID_PATTERN.match(build.strip())
        ):
            return 400, {
                "error": (
                    "'build' is a build id as the coordinator writes it down: "
                    "letters, digits, dots, dashes, colons and underscores, at "
                    f"most 128 of them; got {build!r}"
                )
            }
        if number is not None and (
            isinstance(number, bool) or not isinstance(number, int)
        ):
            return 400, {"error": f"'leg' is a whole number; got {number!r}"}
        with self.executing_lock:
            if build is not None:
                wanted = build.strip()
                legs = [leg for leg in self.running_legs.values() if leg.build == wanted]
            else:
                found = self.running_legs.get(number)
                legs = [found] if found is not None else []
        if not legs:
            named = f"build {build.strip()}" if build is not None else f"number {number}"
            return 404, {
                "error": (
                    f"no fix-journey leg of {named} is running on this helper "
                    "(it may have finished already), so nothing was stopped"
                )
            }
        for leg in legs:
            leg.cancel()
        return 200, {
            "cancelled": [
                {"leg": leg.number, "build": leg.build, "started": leg.started}
                for leg in legs
            ]
        }

    def busy_answer(self) -> dict[str, Any]:
        """``GET /busy``: the requests executing now, oldest first. Read-only:
        the route and repository of each and how long it has run, nothing a
        request carried beyond those."""
        now = time.monotonic()
        with self.executing_lock:
            entries = sorted(self.executing.items())
            legs = dict(self.running_legs)
        listed = []
        for number, entry in entries:
            item: dict[str, Any] = {
                "route": entry["route"],
                "repo": entry["repo"],
                "seconds": round(max(0.0, now - entry["started"]), 1),
            }
            leg = legs.get(number)
            if leg is not None:
                # The leg's number, so it can be stopped by hand, and whether
                # it has been asked to stop. Nothing the request carried.
                item["leg"] = number
                if leg.cancelled:
                    item["cancelled"] = True
            listed.append(item)
        return {"busy": bool(listed), "executing": listed}


class _RunningLeg:
    """One ``/guardkit-leg`` request in progress, from its admission.

    Its program runs as a :class:`forge.executor.programs.StoppableRun`: a
    cancel before the start means it is never started, and a cancel while it
    runs stops it and everything it started, never once it has finished.
    """

    def __init__(
        self, *, number: int, build: str | None, what: str = "fix-journey leg"
    ) -> None:
        self.number = number
        self.build = build
        self.what = what
        self.run = StoppableRun(
            label=f"the {what} number {number} (build {build or 'not named'})"
        )

    @property
    def started(self) -> bool:
        return self.run.started

    @property
    def cancelled(self) -> bool:
        return self.run.stop_requested

    def cancel(self) -> None:
        logger.warning(
            "forge-deploy-sidecar: stopping the %s number %d "
            "(build %s) and everything it started, because it was cancelled",
            self.what,
            self.number,
            self.build or "not named",
        )
        self.run.request_stop(grace=LEG_CANCEL_GRACE_SECONDS)


class DeploySidecarHandler(BaseHTTPRequestHandler):
    """The request handler. Every path is fenced so a request cannot crash the
    server (never-raises posture) — an internal error becomes an honest 500."""

    server_version = "forge-deploy-sidecar/1"

    # Route logging through the module logger instead of stderr.
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
        logger.info("sidecar %s - %s", self.address_string(), fmt % args)

    def _write_json(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler contract
        try:
            if self.path.split("?", 1)[0] == "/healthz":
                self._write_json(
                    200,
                    {
                        "status": "healthy",
                        "rev": SIDECAR_CODE_VERSION,
                        "instance": HELPER_INSTANCE,
                        "capabilities": ["first_deployment_profile_v1"],
                    },
                )
                return
            if self.path.split("?", 1)[0] == BUSY_ROUTE:
                self._write_json(200, self.server.busy_answer())  # type: ignore[attr-defined]
                return
            self._write_json(404, {"error": f"no such path: {self.path}"})
        except Exception as exc:  # noqa: BLE001 — never crash the server
            logger.exception("sidecar GET handler error")
            self._safe_500(exc)

    def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler contract
        try:
            route = self.path.split("?", 1)[0]
            if route not in (
                "/run",
                "/guardkit-merge",
                GIT_WRITE_TREE_ROUTE,
                GIT_READ_FILE_ROUTE,
                GIT_REV_PARSE_ROUTE,
                GIT_LIST_FILES_ON_BRANCH_ROUTE,
                GIT_REMOTE_START_POINT_ROUTE,
                GIT_READ_FILE_AT_COMMIT_ROUTE,
                GIT_LIST_TREE_AT_COMMIT_ROUTE,
                GIT_IS_ANCESTOR_ROUTE,
                GIT_CANDIDATE_TREE_ROUTE,
                GIT_CANDIDATE_TREE_REMOVE_ROUTE,
                GIT_AUTOBUILD_WORKTREE_INSPECT_ROUTE,
                GIT_AUTOBUILD_WORKTREE_RETIRE_ROUTE,
                GIT_SOURCE_BRANCH_ROUTE,
                GIT_WORKTREE_ADD_ROUTE,
                GIT_WORKTREE_REMOVE_ROUTE,
                GIT_WORKTREE_COMMIT_COUNT_ROUTE,
                GIT_WORKTREE_CHANGED_FILES_ROUTE,
                GIT_BRANCH_SCOPE_ROUTE,
                RECEIPTS_EXPORT_ROUTE,
                GUARDKIT_LEG_ROUTE,
                GUARDKIT_LEG_CANCEL_ROUTE,
                PLANNING_STEP_ROUTE,
                CODE_LIST_FILES_ROUTE,
                CODE_READ_FILE_ROUTE,
                CODE_IMPORTS_ROUTE,
                CODE_SEARCH_ROUTE,
                CODE_QUERY_ROUTE,
                *PREVIEW_ROUTES,
            ):
                self._write_json(404, {"error": f"no such path: {self.path}"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else None
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                self._write_json(400, {"error": f"invalid JSON body: {exc}"})
                return
            # A leg is cancellable from its admission, before anything else
            # (configuration included) is done for it.
            number, leg = self.server.admit(route, payload)  # type: ignore[attr-defined]
            try:
                hook = self.server.after_admission  # type: ignore[attr-defined]
                if hook is not None:
                    hook(number, route)
                self._answer_post(route, payload, leg=leg, raw_body=raw)
            finally:
                self.server.end_request(number)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 — never crash the server
            logger.exception("sidecar POST handler error")
            self._safe_500(exc)

    def _answer_post(
        self,
        route: str,
        payload: Any,
        *,
        leg: "_RunningLeg | None" = None,
        raw_body: bytes | None = None,
    ) -> None:
        """Route one POST and write its answer (counted on ``/busy`` meanwhile)."""
        if route == GUARDKIT_LEG_CANCEL_ROUTE:
            # Needs no configuration: it only stops what this process started.
            status, body = self.server.cancel_legs(payload)  # type: ignore[attr-defined]
            self._write_json(status, body)
            return
        try:
            config = self.server.config_loader()  # type: ignore[attr-defined]
        except SidecarConfigError as exc:
            self._write_json(500, {"error": str(exc)})
            return
        if route == "/guardkit-merge":
            status, body = process_guardkit_merge_request(
                payload,
                config=config,
                merge_runner=self.server.merge_runner,  # type: ignore[attr-defined]
            )
        elif route == GIT_WRITE_TREE_ROUTE:
            status, body = process_git_write_tree_request(
                payload,
                config=config,
                check_runner=self.server.check_runner,  # type: ignore[attr-defined]
                worktrees_root=self.server.worktrees_root,  # type: ignore[attr-defined]
            )
        elif route == GIT_READ_FILE_ROUTE:
            status, body = process_git_read_file_request(
                payload,
                config=config,
                worktrees_root=self.server.worktrees_root,  # type: ignore[attr-defined]
            )
        elif route == GIT_REV_PARSE_ROUTE:
            status, body = process_git_rev_parse_request(payload, config=config)
        elif route == GIT_LIST_FILES_ON_BRANCH_ROUTE:
            status, body = process_git_list_files_on_branch_request(
                payload, config=config
            )
        elif route == GIT_REMOTE_START_POINT_ROUTE:
            status, body = process_git_remote_start_point_request(
                payload, config=config
            )
        elif route == GIT_READ_FILE_AT_COMMIT_ROUTE:
            status, body = process_git_read_file_at_commit_request(
                payload, config=config
            )
        elif route == GIT_LIST_TREE_AT_COMMIT_ROUTE:
            status, body = process_git_list_tree_at_commit_request(
                payload, config=config
            )
        elif route == GIT_IS_ANCESTOR_ROUTE:
            status, body = process_git_is_ancestor_request(payload, config=config)
        elif route == GIT_CANDIDATE_TREE_ROUTE:
            status, body = process_git_candidate_tree_request(
                payload, config=config
            )
        elif route == GIT_CANDIDATE_TREE_REMOVE_ROUTE:
            status, body = process_git_candidate_tree_remove_request(
                payload, config=config
            )
        elif route == GIT_AUTOBUILD_WORKTREE_INSPECT_ROUTE:
            status, body = process_git_autobuild_worktree_inspect_request(
                payload, config=config
            )
        elif route == GIT_AUTOBUILD_WORKTREE_RETIRE_ROUTE:
            status, body = process_git_autobuild_worktree_retire_request(
                payload, config=config
            )
        elif route == GIT_SOURCE_BRANCH_ROUTE:
            status, body = process_git_source_branch_request(
                payload, config=config
            )
        elif route == GIT_WORKTREE_ADD_ROUTE:
            status, body = process_git_worktree_add_request(
                payload, config=config
            )
        elif route == GIT_WORKTREE_REMOVE_ROUTE:
            status, body = process_git_worktree_remove_request(
                payload, config=config
            )
        elif route == GIT_WORKTREE_COMMIT_COUNT_ROUTE:
            status, body = process_git_worktree_commit_count_request(
                payload, config=config
            )
        elif route == GIT_WORKTREE_CHANGED_FILES_ROUTE:
            status, body = process_git_worktree_changed_files_request(
                payload, config=config
            )
        elif route == GIT_BRANCH_SCOPE_ROUTE:
            status, body = process_git_branch_scope_request(
                payload, config=config
            )
        elif route == RECEIPTS_EXPORT_ROUTE:
            status, body = process_receipts_export_request(payload, config=config)
        elif route == CODE_LIST_FILES_ROUTE:
            status, body = process_code_list_files_request(
                payload, config=config
            )
        elif route == CODE_READ_FILE_ROUTE:
            status, body = process_code_read_file_request(payload, config=config)
        elif route == CODE_IMPORTS_ROUTE:
            status, body = process_code_imports_request(payload, config=config)
        elif route == CODE_SEARCH_ROUTE:
            status, body = process_code_search_request(payload, config=config)
        elif route == CODE_QUERY_ROUTE:
            status, body = process_code_query_request(payload, config=config)
        elif route in PREVIEW_ROUTES:
            status, body = process_preview_request(route, payload, config=config)
        elif route == PLANNING_STEP_ROUTE:
            if leg is not None and leg.cancelled:
                # Cancelled before it started: it never starts.
                status, body = 200, {
                    "result": None,
                    "error": "the planning step was cancelled before it started",
                    "exit_code": MERGE_NOT_STARTED_EXIT_CODE,
                    "timed_out": False,
                    "cancelled": True,
                    "stdout": "",
                    "stderr_tail": "",
                    "warnings": [],
                }
            else:
                status, body = process_planning_step_request(
                    payload,
                    config=config,
                    runner=self.server.planning_runner,  # type: ignore[attr-defined]
                    stop_run=leg.run if leg is not None else None,
                    raw_body=raw_body,
                )
        elif route == GUARDKIT_LEG_ROUTE:
            if leg is not None and leg.cancelled:
                # Cancelled before it started: it never starts.
                status, body = 200, {
                    "exit_code": MERGE_NOT_STARTED_EXIT_CODE,
                    "stdout": "",
                    "stderr_tail": "",
                    "timed_out": False,
                    "context_warnings": [],
                }
            else:
                with (
                    stoppable(leg.run) if leg is not None else contextlib.nullcontext()
                ):
                    status, body = process_guardkit_leg_request(
                        payload,
                        config=config,
                        leg_runner=self.server.merge_runner,  # type: ignore[attr-defined]
                    )
            if leg is not None and leg.cancelled and status == 200:
                # Answered as cancelled: the coordinator asked for this leg to
                # stop because its build was cancelled, so its end is not a
                # failure of the work.
                body["cancelled"] = True
                said = (
                    "this leg was stopped, with everything it had started, "
                    "because it was cancelled"
                    if leg.started
                    else "this leg was not started, because it was cancelled "
                    "before it could start"
                )
                body["stderr_tail"] = (
                    f"{body.get('stderr_tail') or ''}\n{said}"
                ).strip()
        else:
            status, body = process_run_request(
                payload,
                config=config,
                script_runner=self.server.script_runner,  # type: ignore[attr-defined]
                # The project's own programs: never the merge runner,
                # which hands its child the factory's credentials.
                command_runner=self.server.project_runner,  # type: ignore[attr-defined]
                deploy_executor=self.server.deploy_executor,  # type: ignore[attr-defined]
            )
        self._write_json(status, body)

    def _safe_500(self, exc: Exception) -> None:
        try:
            self._write_json(
                500, {"error": f"internal error: {type(exc).__name__}: {exc}"}
            )
        except Exception:  # noqa: BLE001 — headers may already be sent
            pass


def build_server(
    *,
    host: str = HOST,
    port: int = DEFAULT_PORT,
    config_loader: ConfigLoader = default_config_loader,
    script_runner: ScriptRunner = _run_script_step,
    merge_runner: MergeRunner = run_merge_command,
    check_runner: MergeRunner = run_merge_command,
    worktrees_root: Path | None = None,
    deploy_executor: DeployExecutor | None = None,
    project_runner: MergeRunner = run_project_program,
    planning_runner: MergeRunner = run_planning_container,
) -> _SidecarServer:
    """Build (but do not start) the loopback-only sidecar HTTP server.

    ``host`` defaults to the loopback constant (LAW 5). Tests pass ``port=0`` to
    claim an ephemeral port and assert the bound address is loopback.
    ``check_runner`` and ``worktrees_root`` are the git routes' seams.

    ``project_runner`` runs the project's own programs on ``/run`` (the
    declared test and the live-gate driver); it defaults to
    :func:`run_project_program`, which hands them none of the factory's
    credentials. ``merge_runner`` (the merge and the legs) and
    ``check_runner`` keep :func:`run_merge_command`, because they start the
    build system.

    ``deploy_executor`` is the gate on deploys of the live thing. Left unset,
    this helper runs no such deploy: a request that owns a deployment target
    is refused in plain words. :func:`serve` builds one, because the running
    service is the thing a real deploy goes through.
    """
    return _SidecarServer(
        (host, port),
        DeploySidecarHandler,
        config_loader=config_loader,
        script_runner=script_runner,
        merge_runner=merge_runner,
        check_runner=check_runner,
        worktrees_root=worktrees_root,
        deploy_executor=deploy_executor,
        project_runner=project_runner,
        planning_runner=planning_runner,
    )


def serve(
    *,
    host: str = HOST,
    port: int = DEFAULT_PORT,
    config_loader: ConfigLoader = default_config_loader,
    script_runner: ScriptRunner = _run_script_step,
    merge_runner: MergeRunner = run_merge_command,
    check_runner: MergeRunner = run_merge_command,
    project_runner: MergeRunner = run_project_program,
) -> None:
    """Run the sidecar forever (the ``python -m forge.deploy_sidecar`` body)."""
    logging.basicConfig(level=logging.INFO)
    # THE EXECUTOR RECONCILES BEFORE THE SERVICE ANSWERS ANYTHING (the
    # design's J): a helper that comes back with an empty slot while an old
    # deploy command is still alive undoes the whole of H. Its notes live in a
    # folder of its own, so they survive this process.
    # ...and it is given the ONE question rule (f) makes it ask: when its own
    # note for a target is gone and nothing is alive on it, who does the
    # COORDINATOR say owns that target. Without an address for that answer the
    # branch the design's sign-off note singles out could only ever refuse,
    # which is safe but is not the rule built. The address is an operator's
    # setting; unset, the refusal is exactly what it was.
    executor = DeployExecutor(
        notes_root=deploy_executor_notes_root(),
        ask_the_coordinator=coordinator_owner_asker(),
    )
    executor.reconcile()
    server = build_server(
        host=host,
        port=port,
        config_loader=config_loader,
        script_runner=script_runner,
        merge_runner=merge_runner,
        check_runner=check_runner,
        deploy_executor=executor,
        project_runner=project_runner,
    )
    bound_host, bound_port = server.server_address[:2]
    logger.info(
        "forge-deploy-sidecar: import-time code version stamp rev=%s "
        "(boot-visible staleness signal)",
        SIDECAR_CODE_VERSION,
    )
    logger.info(
        "forge-deploy-sidecar listening on http://%s:%s (loopback-only)",
        bound_host,
        bound_port,
    )
    # WHERE IT IS LISTENING, said once on its own stream, so a parent that
    # started it on a port the kernel picked can find it without reading a
    # log. The publisher already says the same thing the same way. It carries
    # an address and nothing else.
    print(
        json.dumps({"listening_on": f"http://{bound_host}:{bound_port}"}),
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()


__all__ = [
    "HOST",
    "DEFAULT_PORT",
    "TIMEOUT_DEFAULT",
    "TIMEOUT_MAX",
    "ENV_ALLOWLIST_BASE",
    "OUTPUT_TAIL_CHARS",
    "SIDECAR_CODE_VERSION",
    "HELPER_INSTANCE",
    "BUSY_ROUTE",
    "MERGE_TIMEOUT_DEFAULT",
    "MERGE_TIMEOUT_MAX",
    "MERGE_TIMEOUT_EXIT_CODE",
    "MERGE_NOT_STARTED_EXIT_CODE",
    "MERGE_STDOUT_CHARS",
    "MERGE_STDERR_TAIL_CHARS",
    "FEATURE_ID_PATTERN",
    "MAIN_SHA_PATTERN",
    "GUARDKIT_PATH_ENV",
    "GUARDKIT_BINARY_NAME",
    "ScriptRunner",
    "MergeRunner",
    "SidecarConfigError",
    "ConfigLoader",
    "resolve_code_version",
    "resolve_guardkit_command",
    "run_merge_command",
    "run_project_program",
    "allowed_scripts",
    "sidecar_is_inside_sandbox",
    "SIDECAR_IN_SANDBOX_ENV",
    "allowed_env_keys",
    "project_declared_settings",
    "profile_at_commit",
    "coordinator_recorded_build",
    "BUILD_ID_PATTERN",
    "RECORDED_START_KEY",
    "process_run_request",
    "process_guardkit_merge_request",
    "GIT_WRITE_TREE_ROUTE",
    "GIT_READ_FILE_ROUTE",
    "GIT_READ_FILE_AT_COMMIT_ROUTE",
    "GIT_LIST_TREE_AT_COMMIT_ROUTE",
    "GIT_REMOTE_START_POINT_ROUTE",
    "GIT_REV_PARSE_ROUTE",
    "GIT_LIST_FILES_ON_BRANCH_ROUTE",
    "GIT_AUTOBUILD_WORKTREE_INSPECT_ROUTE",
    "GIT_AUTOBUILD_WORKTREE_RETIRE_ROUTE",
    "GIT_SOURCE_BRANCH_ROUTE",
    "GIT_CHECK_NAMES",
    "GIT_CHECK_PATH_ARGS",
    "GIT_CHECK_TIMEOUT_DEFAULTS",
    "GIT_CHECK_BLOCKING_DEFAULTS",
    "NORMALIZER_CHECK_NAME",
    "resolve_normalizer_command_for_checks",
    "GIT_HOOK_TIMEOUT_SECONDS",
    "REF_NAME_PATTERN",
    "resolve_check_command",
    "run_declared_check",
    "process_git_write_tree_request",
    "process_git_read_file_request",
    "process_git_rev_parse_request",
    "process_git_list_files_on_branch_request",
    "process_git_remote_start_point_request",
    "process_git_read_file_at_commit_request",
    "process_git_list_tree_at_commit_request",
    "process_git_autobuild_worktree_inspect_request",
    "process_git_autobuild_worktree_retire_request",
    "GIT_WORKTREE_ADD_ROUTE",
    "GIT_WORKTREE_REMOVE_ROUTE",
    "GIT_WORKTREE_COMMIT_COUNT_ROUTE",
    "GIT_WORKTREE_CHANGED_FILES_ROUTE",
    "GIT_BRANCH_SCOPE_ROUTE",
    "RECEIPTS_EXPORT_ROUTE",
    "SAFE_NAME_PATTERN",
    "process_git_worktree_add_request",
    "process_git_worktree_remove_request",
    "process_git_worktree_commit_count_request",
    "process_git_worktree_changed_files_request",
    "process_git_branch_scope_request",
    "GIT_BRANCH_DIFF_TIMEOUT_SECONDS",
    "GIT_BRANCH_DIFF_LIMIT_BYTES",
    "process_receipts_export_request",
    "GUARDKIT_LEG_ROUTE",
    "GUARDKIT_LEG_CANCEL_ROUTE",
    "LEG_CANCEL_GRACE_SECONDS",
    "LEG_SUBCOMMANDS",
    "LEG_TIMEOUT_DEFAULT",
    "LEG_TIMEOUT_MAX",
    "LEG_MAX_PATHS",
    "process_guardkit_leg_request",
    "PLANNING_STEP_ROUTE",
    "PLANNER_IMAGE_ENV",
    "PLANNER_ROLE_SETTINGS",
    "planner_container_settings",
    "process_planning_step_request",
    "run_planning_container",
    "CODE_LIST_FILES_ROUTE",
    "CODE_READ_FILE_ROUTE",
    "CODE_IMPORTS_ROUTE",
    "CODE_SEARCH_ROUTE",
    "CODE_QUERY_ROUTE",
    "process_code_query_request",
    "CODE_GIT_TIMEOUT_SECONDS",
    "CODE_MAX_TRACKED_PATHS",
    "CODE_MAX_FILE_BYTES",
    "CODE_IMPORTS_MAX_FILES",
    "CODE_SEARCH_MAX_MATCHES",
    "CODE_SEARCH_MAX_LINE_CHARS",
    "CODE_SEARCH_TIMEOUT_SECONDS",
    "CODE_SEARCH_MAX_PATTERN_CHARS",
    "CODE_PYTHON_SUFFIXES",
    "process_code_list_files_request",
    "process_code_read_file_request",
    "process_code_imports_request",
    "process_code_search_request",
    "default_config_loader",
    "DeploySidecarHandler",
    "build_server",
    "serve",
]
