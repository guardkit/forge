"""The supervisor and the start script, run together: the release's script runs.

WHY THIS FILE EXISTS (17 December 2026). The start script Forge ships
(``src/forge/cli/deploy_templates/sandbox-runner.sh``) sits inside each
project's sandbox as a copy, at ``deploy/sandbox-runner.sh`` in the project's
clone. The supervisor (``deploy/compose/sandbox-runner/run.sh``) comes from
the release image and runs that copy. Nothing in a release refreshed the copy,
so on 17 December all five sandboxes were running the 20 October version, and
a setting added to the template on 16 December (``GRPC_ENABLE_FORK_SUPPORT=0``)
reached no runner: two real builds were killed as they started.

No test saw it, because no test ran the two halves together: the supervisor's
tests use a stand-in sandbox client, and the start script's tests use a
stand-in Docker. This file joins them. It runs the real supervisor, laid out
as the release image lays it out (the script beside it), against a stand-in
sandbox client that runs what it is asked to run in a folder standing for the
inside of the sandbox, where the real start script then runs against its own
stand-in Docker. It starts with an OLD copy of the start script at the path,
and asks the two questions that decide the change: after one start, is the
file at the path the release's own, byte for byte, and did the runner
container start with a line only the current template has?

Design note: ``docs/designs/sandbox-start-script-from-the-release-2026-12-17.md``
in the owner's planning repository.

Nothing here creates, touches or needs a sandbox, a container, an image or a
daemon. Nothing here names a language, a test runner or any project's layout.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from tests.forge.deploy.test_sandbox_bootstrap_from_the_release_image import (
    BOOTSTRAP as THE_RELEASES_TEMPLATE,
    STANDIN_DOCKER,
    _settings as _the_start_scripts_settings,
    _the_identity_the_other_engine_recorded,
    _write_the_engine,
    an_engine,
    an_old_copy,
)

#: The supervisor, exactly as the repository holds it.
RUN_SH = (
    Path(__file__).resolve().parents[3]
    / "deploy"
    / "compose"
    / "sandbox-runner"
    / "run.sh"
)

#: A stand-in sandbox client that RUNS WHAT IT IS ASKED TO RUN, in the folder
#: standing for the project's clone inside the sandbox, the working directory
#: the real client's sessions start in. Like the real client, it hands over
#: nothing of the caller's environment except what crosses on the front of the
#: line (``env NAME=VALUE ...``); it keeps PATH so the commands can be found.
#: The hold on the sandbox and the release of the hold are the only two calls
#: it answers by itself, so no process of anybody else's is ever looked for.
#: Every call is recorded as one line: ``exec`` or ``exec -i``, then the first
#: two words of what was asked.
A_DOOR_THAT_REALLY_OPENS = r"""#!/usr/bin/env bash
shift                                   # exec
door="exec"
if [[ "$1" == "-i" ]]; then door="exec -i"; shift; fi
shift                                   # the sandbox's name
words=("$@")
# For the record only: the command, past `env` and its NAME=VALUE words.
if [[ "${words[0]:-}" == env ]]; then
  words=("${words[@]:1}")
  while [[ "${words[0]:-}" == *=* ]]; do words=("${words[@]:1}"); done
fi
printf '%s %s %s\n' "${door}" "${words[0]:-}" "${words[1]:-}" >> "${STANDIN_SANDBOX_CALLS}"
if [[ "${words[0]:-}" == pkill ]]; then exit 0; fi   # the release of the hold
case "$*" in
  *keeper-hold*) exec sleep 600 ;;                  # the hold itself
esac
cd "${STANDIN_SANDBOX_CLONE}" || exit 1
exec env -i PATH="${PATH}" "$@"
"""


@pytest.fixture()
def estate(tmp_path):
    """The two halves, each laid out as it is in life.

    * ``image/`` holds the supervisor and, beside it, the release's start
      script: the layout of ``/opt/forge/sandbox-runner/`` in the release image.
    * ``inside/a-throwaway-project/`` stands for the project's clone inside
      the sandbox, with an OLD copy of the start script at ``deploy/``.
    * the stand-in Docker and its engine are the start script's own test's.
    """
    image = tmp_path / "image"
    image.mkdir()
    shutil.copy2(RUN_SH, image / "run.sh")
    template = THE_RELEASES_TEMPLATE.read_bytes()
    (image / "sandbox-runner.sh").write_bytes(template)

    clone = tmp_path / "inside" / "a-throwaway-project"
    (clone / "deploy").mkdir(parents=True)
    old_copy = clone / "deploy" / "sandbox-runner.sh"
    old_copy.write_bytes(an_old_copy(template))
    old_copy.chmod(0o755)

    door = tmp_path / "sbx"
    door.write_text(A_DOOR_THAT_REALLY_OPENS)
    door.chmod(0o755)

    # The socket the supervisor checks for at the exact path the client looks
    # for it under its storage root. A short folder of its own, as the
    # supervisor's own tests use: a socket's path has a length limit, and
    # this test's own folder name is long.
    storage = Path(tempfile.mkdtemp(prefix="sbxjoin-"))
    socket_dir = storage / "state" / "sandboxes" / "sandboxes" / "sandboxd"
    socket_dir.mkdir(parents=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_dir / "sandboxd.sock"))

    # The start script's own stand-in Docker, engine and settings, as its own
    # test makes them.
    docker = tmp_path / "docker-standin"
    docker.write_text(STANDIN_DOCKER)
    docker.chmod(0o755)
    home = tmp_path / "inside" / "home"
    home.mkdir()
    settings_file = tmp_path / "inside" / "sandbox-settings" / "forge.yaml"
    settings_file.parent.mkdir()
    settings_file.write_text("planning: {}\n")
    made = {
        "image": image,
        "template": template,
        "clone": clone,
        "copy": old_copy,
        "door": door,
        "storage": storage,
        "door_calls": tmp_path / "door-calls",
        "project": clone,
        "script": old_copy,
        "client": docker,
        "home": home,
        "settings_file": settings_file,
        "calls": tmp_path / "calls",
        "state": tmp_path / "engine",
        "table": tmp_path / "image-table.json",
    }
    _write_the_engine(made, an_engine())
    made["identity"] = _the_identity_the_other_engine_recorded(made, made["engine"])
    try:
        yield made
    finally:
        listener.close()
        shutil.rmtree(storage, ignore_errors=True)


def _the_supervisors_settings(estate) -> dict[str, str]:
    """The supervisor's environment: its own settings, and every setting the
    start script needs, handed in BY NAME through SANDBOX_ENV_NAMES as the
    estate's env file does."""
    inside = _the_start_scripts_settings(estate)
    inside.pop("PATH")
    env = {
        "PATH": os.environ["PATH"],
        "SANDBOX_CLIENT": str(estate["door"]),
        "SANDBOX_NAME": "a-throwaway-sandbox",
        "SANDBOX_BOOTSTRAP": "deploy/sandbox-runner.sh",
        "SANDBOX_BOOTSTRAP_STOP_ARGUMENT": "stop",
        "SANDBOX_RESTART_SECONDS": "1",
        "SANDBOX_STOP_TIMEOUT_SECONDS": "30",
        "SANDBOXES_STORAGE_ROOT": str(estate["storage"]),
        "SANDBOX_ENV_NAMES": " ".join(sorted(inside)),
        "STANDIN_SANDBOX_CLONE": str(estate["clone"]),
        "STANDIN_SANDBOX_CALLS": str(estate["door_calls"]),
    }
    env.update(inside)
    return env


def _runner_starts(estate) -> list[str]:
    path = estate["calls"]
    calls = path.read_text().splitlines() if path.exists() else []
    return [c for c in calls if c.startswith("run ") and "--name forge-sandbox-runner" in c]


def _wait_for(predicate, seconds: float = 60.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


class TestOneStartRunsTheReleasesStartScript:
    def test_an_old_copy_is_replaced_and_the_runner_starts_as_the_release_says(
        self, estate
    ) -> None:
        assert estate["copy"].read_bytes() != estate["template"]
        service = subprocess.Popen(
            ["bash", str(estate["image"] / "run.sh")],
            env=_the_supervisors_settings(estate),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        output = ""
        try:
            started = _wait_for(lambda: bool(_runner_starts(estate)))
            service.send_signal(signal.SIGTERM)
            try:
                output = service.communicate(timeout=120)[0]
            except subprocess.TimeoutExpired:
                os.killpg(service.pid, signal.SIGKILL)
                output = service.communicate(timeout=30)[0]
        finally:
            if service.poll() is None:
                os.killpg(service.pid, signal.SIGKILL)
                service.wait(timeout=30)

        door_calls = estate["door_calls"].read_text() if estate["door_calls"].exists() else ""
        assert started, (
            "the runner container was never started inside the stand-in "
            f"sandbox.\nsupervisor:\n{output}\ndoor calls:\n{door_calls}"
        )
        assert estate["copy"].read_bytes() == estate["template"], (
            "after a start, the start script inside the sandbox is still not "
            f"the release's own.\nsupervisor:\n{output}"
        )
        placed = hashlib.sha256(estate["template"]).hexdigest()
        assert placed in output, (
            f"the supervisor's log does not name the sha256 it placed:\n{output}"
        )
        runner = _runner_starts(estate)[0]
        assert "--env GRPC_ENABLE_FORK_SUPPORT=0" in runner, (
            "the runner was started by an old copy of the start script: "
            f"{runner}"
        )
        # Through the door, in order: the stop (run by the OLD copy, which
        # started nothing and says so), then the placement, then the start.
        lines = door_calls.splitlines()
        first_stop = lines.index("exec deploy/sandbox-runner.sh stop")
        first_place = lines.index("exec -i sh -c")
        first_start = lines.index("exec deploy/sandbox-runner.sh ")
        assert first_stop < first_place < first_start, door_calls
        assert service.returncode == 0, output
