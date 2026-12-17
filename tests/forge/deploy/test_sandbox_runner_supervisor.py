"""The sandbox runner's stop really ends the work inside the sandbox.

WHY THIS TEST EXISTS (24 September 2026). The service under test
(``deploy/compose/sandbox-runner/run.sh``) replaces two host units. The whole
reason those units were hard is written in one of them
(``ops/systemd/forge-sandbox-runner@.service``, "WHY ExecStop"): the client
runs outside the sandbox and all the work runs inside it, so ending the client
ends nothing, and every restart quietly added another supervisor in there. On
2026-09-11 four of them had piled up, fighting over the same two ports, and a
build died one second after its gate was tapped with nothing reporting a
problem.

So the one thing this service must get right is that a stop signal reaches
*inside* the sandbox, through the same door the start went through, and is
WAITED for. That is what is proven here.

HOW, without a sandbox. The script's whole contact with the outside world is
one binary. The tests put a stand-in on PATH that records every call, so what
is checked is exactly what the service would have asked the real client to do,
in order. Nothing here creates, touches or needs a sandbox, a container or a
daemon.

Nothing in this file names a language, a test runner, a package manager or any
project's layout: the service forwards names a project declares, and the test
declares its own throwaway ones.
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

#: forge/deploy/compose/sandbox-runner/run.sh — the service under test.
RUN_SH = (
    Path(__file__).resolve().parents[3]
    / "deploy"
    / "compose"
    / "sandbox-runner"
    / "run.sh"
)

#: A stand-in for the sandbox client. It records the whole of every call, one
#: line each, and then behaves the way the real client would for that call:
#: the hold and the bootstrap stay open until they are killed, the stop takes a
#: moment and then returns, and anything else returns at once.
FAKE_CLIENT = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$CALLS"
for word in "$@"; do
  case "$word" in
    *keeper-hold*) exec sleep 600 ;;
    stop)
      sleep "${FAKE_STOP_SECONDS:-1}"
      printf 'stop-finished %s\\n' "$(date +%s.%N)" >> "$CALLS"
      exit 0
      ;;
    pkill) exit 0 ;;
  esac
done
exec sleep "${FAKE_BOOTSTRAP_SECONDS:-600}"
"""


def _settings(root: Path) -> dict[str, str]:
    """A whole, valid environment for the service, with a stand-in client."""
    return {
        "PATH": os.environ["PATH"],
        "SANDBOX_CLIENT": str(root / "sbx"),
        "SANDBOX_NAME": "a-throwaway-sandbox",
        "SANDBOX_BOOTSTRAP": "the/projects/own/bootstrap",
        "SANDBOX_BOOTSTRAP_STOP_ARGUMENT": "stop",
        "SANDBOX_RESTART_SECONDS": "1",
        "SANDBOX_STOP_TIMEOUT_SECONDS": "20",
        "SANDBOXES_STORAGE_ROOT": str(root / "client-state"),
        "CALLS": str(root / "calls"),
    }


@pytest.fixture()
def root():
    """A throwaway folder holding the stand-in client and a real socket.

    The socket is real (and bound) because the service checks for one at the
    exact path the client looks for it under its storage root — the fact the
    24 September probe cost two tries to learn.
    """
    made = Path(tempfile.mkdtemp(prefix="sbxrun-"))
    client = made / "sbx"
    client.write_text(FAKE_CLIENT)
    client.chmod(0o755)
    socket_dir = made / "client-state" / "state" / "sandboxes" / "sandboxes" / "sandboxd"
    socket_dir.mkdir(parents=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_dir / "sandboxd.sock"))
    try:
        yield made
    finally:
        listener.close()
        shutil.rmtree(made, ignore_errors=True)


def _calls(root: Path) -> list[str]:
    path = root / "calls"
    if not path.exists():
        return []
    return [line for line in path.read_text().splitlines() if line.strip()]


def _start(root: Path, script: Path = RUN_SH, **extra: str) -> subprocess.Popen:
    env = _settings(root)
    env.update(extra)
    return subprocess.Popen(
        ["bash", str(script)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _wait_for(predicate, seconds: float = 20.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


class TestTheStopEndsTheWorkInside:
    def test_a_stop_signal_runs_the_bootstraps_own_stop_mode(self, root: Path) -> None:
        service = _start(root)
        try:
            assert _wait_for(
                lambda: any("the/projects/own/bootstrap" in c for c in _calls(root))
            ), "the bootstrap was never started inside the sandbox"

            service.send_signal(signal.SIGTERM)
            output = service.communicate(timeout=60)[0]
        finally:
            if service.poll() is None:
                service.kill()

        calls = _calls(root)
        stop_calls = [
            c for c in calls if c.endswith("the/projects/own/bootstrap stop")
        ]
        assert stop_calls, (
            "no stop went into the sandbox. Ending the client ends nothing in "
            f"there; this is the whole point of the service.\ncalls: {calls}\n"
            f"{output}"
        )
        assert "exec a-throwaway-sandbox" in stop_calls[0], (
            "the stop must go through the same door as the start — an exec "
            f"into the same named sandbox: {stop_calls[0]}"
        )
        assert service.returncode == 0

    def test_it_waits_for_that_stop_before_it_exits(self, root: Path) -> None:
        """A container that dies without waiting is the defect, not the fix."""
        service = _start(root, FAKE_STOP_SECONDS="3")
        try:
            # Wait for the START, not the stop that precedes it: a stop signal
            # sent during that first stop is answered by finishing it and
            # exiting, which is right, and would measure the wrong stop here.
            assert _wait_for(
                lambda: any(c.endswith("the/projects/own/bootstrap") for c in _calls(root))
            )
            service.send_signal(signal.SIGTERM)
            started_waiting = time.monotonic()
            service.communicate(timeout=60)
            waited = time.monotonic() - started_waiting
        finally:
            if service.poll() is None:
                service.kill()

        assert any(c.startswith("stop-finished") for c in _calls(root)), (
            "the service exited before the stop inside the sandbox had finished"
        )
        assert waited >= 3, (
            f"the stop takes three seconds and the service was gone in {waited:.1f}s"
        )

    def test_it_lets_the_sandbox_sleep_again_afterwards(self, root: Path) -> None:
        """Its own hold, and only its own — by a name nothing else uses."""
        service = _start(root)
        try:
            # Wait for the START, as the test above does: the stop before the
            # first start already makes two calls, and a stop signal sent
            # then is answered by exiting before any hold was taken.
            assert _wait_for(
                lambda: any(c.endswith("the/projects/own/bootstrap") for c in _calls(root))
            )
            service.send_signal(signal.SIGTERM)
            service.communicate(timeout=60)
        finally:
            if service.poll() is None:
                service.kill()

        calls = _calls(root)
        assert any("pkill" in c and "keeper-hold" in c for c in calls), (
            f"the hold on the sandbox was never released: {calls}"
        )
        stop_at = next(
            i for i, c in enumerate(calls) if c.endswith("bootstrap stop")
        )
        hold_at = next(i for i, c in enumerate(calls) if "pkill" in c)
        assert stop_at < hold_at, (
            "the work inside must be stopped before the sandbox is let go: "
            f"{calls}"
        )


class TestItNeverLeavesTwoSupervisorsBehind:
    def test_a_dropped_session_is_stopped_before_another_is_opened(
        self, root: Path
    ) -> None:
        """Why the units needed an ExecStop on every automatic restart.

        A session that merely drops leaves its supervisor running inside the
        sandbox. Opening a second one without stopping the first is exactly
        how four of them piled up on 2026-09-11.
        """
        service = _start(root, FAKE_BOOTSTRAP_SECONDS="2")
        try:
            assert _wait_for(
                lambda: len(
                    [c for c in _calls(root) if c.endswith("own/bootstrap")]
                )
                >= 2,
                seconds=30,
            ), f"the bootstrap session was never opened again: {_calls(root)}"
            calls = _calls(root)
            service.send_signal(signal.SIGTERM)
            service.communicate(timeout=60)
        finally:
            if service.poll() is None:
                service.kill()

        starts = [i for i, c in enumerate(calls) if c.endswith("own/bootstrap")]
        stops = [i for i, c in enumerate(calls) if c.endswith("bootstrap stop")]
        assert stops, f"a dropped session was replaced without a stop: {calls}"
        assert stops[0] < starts[1], (
            "the second session was opened before the first was stopped: "
            f"{calls}"
        )


class TestWhatItHandsTheBootstrap:
    def test_names_with_values_are_handed_in_and_empty_ones_are_not(
        self, root: Path
    ) -> None:
        service = _start(
            root,
            SANDBOX_ENV_NAMES="A_NAME_WITH_A_VALUE A_NAME_WITH_NOTHING",
            A_NAME_WITH_A_VALUE="something",
        )
        try:
            assert _wait_for(
                lambda: any(c.endswith("own/bootstrap") for c in _calls(root))
            )
            calls = _calls(root)
            start = next(c for c in calls if c.endswith("own/bootstrap"))
            # Before the FIRST start, the bootstrap is asked to stop once, so a
            # container that died without stopping never starts a second
            # supervisor beside the one still running inside.
            first_stop = next(
                i for i, c in enumerate(calls) if c.endswith("own/bootstrap stop")
            )
            assert first_stop < calls.index(start)
        finally:
            service.send_signal(signal.SIGTERM)
            try:
                service.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                service.kill()

        assert "env A_NAME_WITH_A_VALUE=something" in start
        assert "A_NAME_WITH_NOTHING" not in start

    def test_it_prints_names_and_never_a_value(self, root: Path) -> None:
        service = _start(
            root,
            SANDBOX_ENV_NAMES="A_NAME_WITH_A_VALUE",
            A_NAME_WITH_A_VALUE="a-value-that-must-not-be-printed",
        )
        try:
            assert _wait_for(
                lambda: any("own/bootstrap" in c for c in _calls(root))
            )
        finally:
            service.send_signal(signal.SIGTERM)
            output = service.communicate(timeout=60)[0]

        assert "A_NAME_WITH_A_VALUE" in output
        assert "a-value-that-must-not-be-printed" not in output


class TestItRefusesAtTheDoor:
    @pytest.mark.parametrize(
        "missing, expected",
        [
            ("SANDBOX_NAME", "SANDBOX_NAME is not set"),
            ("SANDBOX_BOOTSTRAP", "SANDBOX_BOOTSTRAP is not set"),
            ("SANDBOXES_STORAGE_ROOT", "SANDBOXES_STORAGE_ROOT is not set"),
        ],
    )
    def test_a_missing_setting_is_one_sentence_and_no_start(
        self, root: Path, missing: str, expected: str
    ) -> None:
        env = _settings(root)
        env.pop(missing)
        done = subprocess.run(
            ["bash", str(RUN_SH)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 2
        assert expected in done.stdout
        assert not _calls(root), "it reached into a sandbox before checking itself"

    def test_a_socket_that_is_not_there_says_so_and_says_where(
        self, root: Path
    ) -> None:
        env = _settings(root)
        env["SANDBOXES_STORAGE_ROOT"] = str(root / "somewhere-else")
        (root / "somewhere-else").mkdir()
        done = subprocess.run(
            ["bash", str(RUN_SH)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 2
        assert "state/sandboxes/sandboxes/sandboxd/sandboxd.sock" in done.stdout


# ---------------------------------------------------------------------------
# THE RELEASE'S OWN START SCRIPT IS PUT IN PLACE BEFORE EVERY START
# (17 December 2026). The sandboxes were running a two-month-old copy of the
# factory's start script, because nothing in a release refreshed it. The
# supervisor now puts the copy that sits beside it in the release image at the
# path SANDBOX_BOOTSTRAP names, after every stop that worked and before every
# start, and only when that path is the factory's own file. These tests lay
# the supervisor out as the image does (the script beside it) and use a
# stand-in client that runs the placement in a folder standing for the
# project's clone inside the sandbox. Design note:
# docs/designs/sandbox-start-script-from-the-release-2026-12-17.md in the
# owner's planning repository. The two halves run together, for real, in
# test_the_supervisor_and_the_start_script_together.py.

import hashlib  # noqa: E402

import forge.cli.deploy_templates as templates  # noqa: E402
from forge.factory_files import SHIPPED_SCRIPTS, is_shipped_script  # noqa: E402
from tests.forge.deploy.test_sandbox_bootstrap_from_the_release_image import (  # noqa: E402
    an_old_copy,
)

#: The release's start script, as the image carries it beside the supervisor.
TEMPLATE = Path(templates.__file__).resolve().parent / "sandbox-runner.sh"

#: A stand-in client for the placement tests. The placement call (``exec -i``)
#: is recorded as ``exec -i <sandbox> place <path> <sha256>`` and RUN, in the
#: folder standing for the clone, with what the supervisor sends on standard
#: input; FAKE_TRANSPORT makes that transport go wrong in one way. Every other
#: call behaves as FAKE_CLIENT above.
PLACING_CLIENT = r"""#!/usr/bin/env bash
if [[ "$2" == "-i" ]]; then
  name="$3"; shift 3
  # sh -c <what runs inside> forge-place <path> <sha256> <header>
  printf 'exec -i %s place %s %s\n' "$name" "$5" "$6" >> "$CALLS"
  inside() { cd "$STANDIN_INSIDE" && "$@"; }
  case "${FAKE_TRANSPORT:-whole}" in
    whole) inside "$@" ;;
    cut-short) head -c 4096 | inside "$@" ;;
    changed) sed 's/sandbox/SANDBOX/' | inside "$@" ;;
    dropped) cat >/dev/null; exit 255 ;;
    hangs) exec sleep 600 ;;
    no-sha256sum) PATH="$STANDIN_BIN_WITHOUT_SHA256SUM" inside "$@" ;;
  esac
  exit $?
fi
printf '%s\n' "$*" >> "$CALLS"
for word in "$@"; do
  case "$word" in
    *keeper-hold*) exec sleep 600 ;;
    stop)
      sleep "${FAKE_STOP_SECONDS:-1}"
      printf 'stop-finished %s\n' "$(date +%s.%N)" >> "$CALLS"
      exit 0
      ;;
    pkill) exit 0 ;;
  esac
done
exec sleep "${FAKE_BOOTSTRAP_SECONDS:-600}"
"""

#: What the supervisor is told to run, in the factory's usual form.
FACTORY_PATH = "deploy/sandbox-runner.sh"


@pytest.fixture()
def placing(root: Path) -> dict:
    """The supervisor beside the release's start script, as in the image, and
    a stand-in clone holding an OLD copy of the start script."""
    image = root / "image"
    image.mkdir()
    shutil.copy2(RUN_SH, image / "run.sh")
    template = TEMPLATE.read_bytes()
    (image / "sandbox-runner.sh").write_bytes(template)
    inside = root / "inside"
    (inside / "deploy").mkdir(parents=True)
    old = an_old_copy(template)
    (inside / FACTORY_PATH).write_bytes(old)
    (inside / FACTORY_PATH).chmod(0o755)
    (root / "sbx").write_text(PLACING_CLIENT)
    # Every tool the placement uses except sha256sum, for the case of a
    # sandbox that has no sha256sum at all.
    without = root / "bin-without-sha256sum"
    without.mkdir()
    for tool in ("sh", "cat", "head", "sed", "grep", "chmod", "mv", "rm"):
        found = shutil.which(tool)
        assert found, tool
        (without / tool).symlink_to(found)
    return {
        "run": image / "run.sh",
        "template": template,
        "old": old,
        "inside": inside,
        "copy": inside / FACTORY_PATH,
        "env": {
            "SANDBOX_BOOTSTRAP": FACTORY_PATH,
            "STANDIN_INSIDE": str(inside),
            "STANDIN_BIN_WITHOUT_SHA256SUM": str(without),
        },
    }


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run_until_started(root: Path, placing: dict, starts: int = 1, **extra: str) -> str:
    """Start the supervisor, wait for ``starts`` starts of the bootstrap, stop
    it, and return what it logged."""
    env = dict(placing["env"])
    env.update(extra)
    bootstrap = env["SANDBOX_BOOTSTRAP"]
    service = _start(root, placing["run"], **env)
    try:
        assert _wait_for(
            lambda: _what_happened(root, bootstrap).count("start")
            >= starts,
            seconds=40,
        ), f"the bootstrap was not started {starts} time(s): {_calls(root)}"
    finally:
        service.send_signal(signal.SIGTERM)
        try:
            output = service.communicate(timeout=60)[0]
        except subprocess.TimeoutExpired:
            service.kill()
            output = service.communicate(timeout=30)[0]
    assert service.returncode == 0, output
    return output


def _what_happened(root: Path, bootstrap: str = FACTORY_PATH) -> list[str]:
    """The calls as three words: stop, place and start, in order."""
    out = []
    for call in _calls(root):
        if call.startswith("exec -i ") and " place " in call:
            out.append("place")
        elif call.startswith("exec ") and call.endswith(f" {bootstrap} stop"):
            out.append("stop")
        elif call.startswith("exec ") and call.endswith(f" {bootstrap}"):
            out.append("start")
    return out


def _leftovers(placing: dict) -> list[Path]:
    return sorted(placing["copy"].parent.glob("*.forge-new.*"))


class TestTheReleasesStartScriptIsPutInPlace:
    def test_the_order_is_stop_then_place_then_start(self, root, placing) -> None:
        _run_until_started(root, placing)
        assert _what_happened(root)[:3] == ["stop", "place", "start"], _calls(root)

    def test_the_bytes_placed_are_the_images_copy_and_arrive_by_rename(
        self, root, placing
    ) -> None:
        """A new file renamed onto the path: whatever still holds the old one
        open keeps reading the old bytes, as a running bash would."""
        copy = placing["copy"]
        old_inode = copy.stat().st_ino
        with copy.open("rb") as held:
            output = _run_until_started(root, placing)
            assert held.read() == placing["old"], (
                "the old file was overwritten in place, under whatever was reading it"
            )
        assert copy.read_bytes() == placing["template"]
        assert copy.stat().st_ino != old_inode, "the path was written in place, not renamed onto"
        assert copy.stat().st_mode & 0o777 == 0o755
        assert not _leftovers(placing)
        want = _sha(placing["template"])
        assert f"placed the release's start script at {FACTORY_PATH}" in output
        assert want in output and _sha(placing["old"]) in output, output
        assert f"place {FACTORY_PATH} {want}" in "\n".join(_calls(root))

    def test_a_copy_that_is_already_the_releases_is_left_as_it_is(
        self, root, placing
    ) -> None:
        placing["copy"].write_bytes(placing["template"])
        inode = placing["copy"].stat().st_ino
        output = _run_until_started(root, placing)
        assert placing["copy"].stat().st_ino == inode
        assert placing["copy"].read_bytes() == placing["template"]
        assert "is already the release's" in output and "nothing to place" in output

    def test_a_file_without_the_factorys_header_is_left_alone(
        self, root, placing
    ) -> None:
        own = b"#!/bin/sh\n# the project's own start script\nexec sleep 600\n"
        placing["copy"].write_bytes(own)
        inode = placing["copy"].stat().st_ino
        output = _run_until_started(root, placing)
        assert placing["copy"].read_bytes() == own
        assert placing["copy"].stat().st_ino == inode
        assert not _leftovers(placing)
        assert "it is the project's own start script; it is left as it is" in output
        assert _what_happened(root)[:3] == ["stop", "place", "start"]

    @pytest.mark.parametrize("there", ["present", "absent"])
    def test_another_start_command_is_never_written(
        self, root, placing, there: str
    ) -> None:
        """Even a file carrying the factory's header: the path decides first."""
        theirs = placing["inside"] / "tools" / "start-it.sh"
        theirs.parent.mkdir()
        if there == "present":
            theirs.write_bytes(placing["old"])
        output = _run_until_started(root, placing, SANDBOX_BOOTSTRAP="tools/start-it.sh")
        if there == "present":
            assert theirs.read_bytes() == placing["old"]
        else:
            assert not theirs.exists()
        assert sorted(p.name for p in theirs.parent.iterdir()) == (
            ["start-it.sh"] if there == "present" else []
        )
        assert not any(c.startswith("exec -i ") for c in _calls(root)), _calls(root)
        assert "tools/start-it.sh is the project's own start command" in output
        assert _what_happened(root, "tools/start-it.sh")[:2] == ["stop", "start"]

    @pytest.mark.parametrize("named", ["relative", "absolute"])
    def test_the_factorys_path_with_nothing_there_gets_the_releases_copy(
        self, root, placing, named: str
    ) -> None:
        placing["copy"].unlink()
        path = FACTORY_PATH if named == "relative" else str(placing["copy"])
        output = _run_until_started(root, placing, SANDBOX_BOOTSTRAP=path)
        assert placing["copy"].read_bytes() == placing["template"]
        assert placing["copy"].stat().st_mode & 0o777 == 0o755
        assert "there was none there before" in output

    def test_it_is_put_in_place_again_before_a_restart_after_a_dropped_session(
        self, root, placing
    ) -> None:
        env = dict(placing["env"], FAKE_BOOTSTRAP_SECONDS="2")
        service = _start(root, placing["run"], **env)
        try:
            assert _wait_for(lambda: "start" in _what_happened(root), seconds=30)
            # Something puts an old copy back while the first session runs.
            placing["copy"].write_bytes(placing["old"])
            assert _wait_for(
                lambda: _what_happened(root).count("start") >= 2, seconds=40
            ), _calls(root)
        finally:
            service.send_signal(signal.SIGTERM)
            output = service.communicate(timeout=60)[0]
        assert service.returncode == 0, output
        assert _what_happened(root)[:6] == [
            "stop", "place", "start", "stop", "place", "start"
        ], _calls(root)
        assert placing["copy"].read_bytes() == placing["template"]

    @pytest.mark.parametrize(
        "transport", ["cut-short", "changed", "dropped", "hangs", "no-sha256sum"]
    )
    def test_a_transfer_that_goes_wrong_leaves_the_old_copy_and_still_starts(
        self, root, placing, transport: str
    ) -> None:
        copy = placing["copy"]
        inode = copy.stat().st_ino
        output = _run_until_started(
            root,
            placing,
            FAKE_TRANSPORT=transport,
            SANDBOX_STOP_TIMEOUT_SECONDS="3",
        )
        assert copy.read_bytes() == placing["old"], output
        assert copy.stat().st_ino == inode
        assert not _leftovers(placing), _leftovers(placing)
        assert _what_happened(root)[:3] == ["stop", "place", "start"], _calls(root)
        assert "was NOT placed" in output
        assert "the copy already there is started instead" in output

    def test_no_setting_value_reaches_the_log_or_the_placement(
        self, root, placing
    ) -> None:
        output = _run_until_started(
            root,
            placing,
            SANDBOX_ENV_NAMES="A_NAME_WITH_A_VALUE",
            A_NAME_WITH_A_VALUE="a-value-that-must-not-be-printed",
        )
        assert "a-value-that-must-not-be-printed" not in output
        place = [c for c in _calls(root) if c.startswith("exec -i ")]
        assert place and not any("a-value-that-must-not-be-printed" in c for c in place)

    def test_the_header_it_looks_for_is_the_one_forge_recognises(self) -> None:
        text = RUN_SH.read_text(encoding="utf-8")
        line = text.split('FACTORY_START_SCRIPT_HEADER="', 1)[1].split('"\n', 1)[0]
        assert line == SHIPPED_SCRIPTS["sandbox-runner.sh"]
        assert is_shipped_script(FACTORY_PATH, TEMPLATE.read_text(encoding="utf-8"))
