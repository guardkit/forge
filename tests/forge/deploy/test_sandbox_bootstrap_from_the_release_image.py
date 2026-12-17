"""The bootstrap inside a project's sandbox runs the factory from the release image.

WHY THIS FILE EXISTS (24 September 2026, stage 4d of the containerisation
rollout gate). Until this pass the script under test —
``src/forge/cli/deploy_templates/sandbox-runner.sh``, the bootstrap Forge ships
into every registered repository — copied the factory's own code out of
read-only mounts of five checkouts on one machine, built a virtual environment
inside the sandbox from them and ran the two services out of that. None of
those five checkouts exists on a clean machine. Rich, 23 September: *"Why are
we still using systemd after I asked for containerisation to allow easy
deployment both locally and to the cloud?"*

So the bootstrap now checks the release image the machine handed into the
sandbox and runs the deploy helper and the build runner as two containers from
it, and from nothing else. Four things about that have to hold, and they are
what is proven here:

* it REFUSES, by name, an image that is missing or is not the one the machine
  handed over — and it never fetches anything instead;
* it starts both services from that one image, with the project's own clone
  bound read-write and every setting handed in BY NAME, never by value;
* a second start REFUSES, so a sandbox can never end up with two supervisors
  and two sets of containers (the pile-up that cost a day on 2026-09-11);
* the STOP WORD stops and removes both containers and exits 0 ONLY when both
  are really gone — which is what the host-side sandbox service's own stop
  requires of it, because out there ending the client ends nothing in here.

HOW, without a sandbox. The script's whole contact with the world is one
Docker client. These tests put a stand-in on PATH that records every call and
answers as told, so what is checked is exactly what the bootstrap would have
asked a real engine to do. **No sandbox, image, container, engine or service of
the estate is touched by anything in this file.**

Nothing here names a language, a test runner, a package manager or any
project's layout: the bootstrap is the factory's, the factory is agnostic, and
the throwaway project below is an empty folder with a deploy/ in it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

import forge.cli.deploy_templates as templates

#: The bootstrap under test, exactly as Forge ships it into a repository.
BOOTSTRAP = Path(templates.__file__).resolve().parent / "sandbox-runner.sh"

#: The throwaway release the stand-in engine pretends to hold.
IMAGE = "a-throwaway-release:for-this-test"
LAYERS = [
    "sha256:1111111111111111111111111111111111111111111111111111111111111111",
    "sha256:2222222222222222222222222222222222222222222222222222222222222222",
]
VERSION = "2026.09.24-throwaway"
MANIFEST = "3333333333333333333333333333333333333333333333333333333333333333"
#: What each of the two kinds of engine calls this image. They differ ON
#: PURPOSE: a machine's own engine keeps images the old way and answers with
#: the digest of the image's CONFIG, a sandbox's engine keeps them the
#: containerd way and answers with the digest of its MANIFEST. Asking each for
#: "the id" gives two answers for the same image, which is why the identity
#: below is what crosses between them and an id is only ever used locally.
ENGINE_ID = "sha256:4444444444444444444444444444444444444444444444444444444444444444"
ENGINE_ID_THE_OTHER_WAY = (
    "sha256:5555555555555555555555555555555555555555555555555555555555555555"
)

#: The image a moved tag would point at instead.
ANOTHER_IMAGE_ID = (
    "sha256:6666666666666666666666666666666666666666666666666666666666666666"
)


def _the_identity_format(script: Path) -> str:
    """The question the bootstrap asks an engine, taken out of the script.

    A test can then ask the stand-in engine the very same question, in the very
    same words, and work out the answer for itself — without ever copying what
    the bootstrap made of it.
    """
    body = script.read_text().split("IMAGE_IDENTITY_DOCUMENT_FORMAT='", 1)[1]
    return body.split("'", 1)[0]


IDENTITY_FORMAT = _the_identity_format(BOOTSTRAP)


def an_image(**how) -> dict:
    """One image in the stand-in engine, as a plain record.

    The defaults are the reviewed release. A test changes one thing about it
    and asks what the bootstrap makes of the result.
    """
    image = {
        "id_classic": ENGINE_ID,
        "id_containerd": ENGINE_ID_THE_OTHER_WAY,
        "architecture": "a-throwaway-architecture",
        "os": "a-throwaway-operating-system",
        "layers": list(LAYERS),
        "env": ["A_SETTING_BAKED_INTO_THE_IMAGE=as-reviewed"],
        "entrypoint": ["the-entry-point-it-was-reviewed-with"],
        "cmd": ["the-command-it-was-reviewed-with"],
        "user": "1234:5678",
        "workdir": "/a/working/directory",
        "labels": {
            "com.guardkit.release.version": VERSION,
            "com.guardkit.release.manifest.sha256": MANIFEST,
        },
        "ports": ["8124/tcp"],
        "volumes": ["/a/declared/volume"],
        "stopsignal": "SIGTERM",
    }
    image.update(how)
    return image


def an_engine(style: str = "classic", **how) -> dict:
    """The whole of a stand-in engine's image table.

    ``move_tag_to`` names the image every tag moves onto, and
    ``move_tag_when`` says after WHICH question of the bootstrap's it moves —
    which is the whole of the stage 4f reviewer's first finding, because the
    bootstrap asks the engine four questions in a row and a tag that moves
    between two of them used to make the checks pass on one image while another
    was the one started. The moments have the names the bootstrap's own
    questions have:

    * ``after-the-id``                   — the one lookup that uses the name
    * ``after-the-identity-document``    — the default, and what stage 4f had
    * ``after-the-release-version-label``
    * ``after-the-manifest-label``
    * ``when-the-test-says-so``          — the test writes the marker itself,
      which is how a tag is moved after everything has started and before the
      supervisor repairs a container

    ``and_it_forgets_what_no_name_points_at`` makes the engine let go of an
    image the moment the last tag leaves it, which is what a containerd store
    does — so the id the bootstrap resolved is suddenly not in there at all.
    """
    engine = {
        "style": style,
        "images": {"the-reviewed-release": an_image()},
        "tags": {IMAGE: "the-reviewed-release"},
        "move_tag_to": None,
        "move_tag_when": "after-the-identity-document",
        "and_it_forgets_what_no_name_points_at": False,
    }
    engine.update(how)
    return engine


#: Where the stand-in engine records that the tag has moved. A test writes it
#: itself when the moment it wants is not one of the engine's own questions.
THE_TAG_HAS_MOVED = "the-tag-has-moved"


#: A stand-in Docker client: one small engine in a file. It records every call,
#: one line each, keeps a tiny record of which containers exist and which are
#: running, and answers ``image inspect`` out of an image table the test wrote.
#:
#: WHAT IT MODELS, AND WHAT IT DOES NOT (stage 4f, 24 September 2026). It
#: models the two kinds of engine and their two ways of naming an image, a tag
#: moved onto another image after it has been inspected, an engine that will
#: not answer at all, and an image whose configuration was changed while its
#: layers stayed as they were. It runs nothing: no real engine, image or
#: container is touched by anything in this file, and these are not claims
#: about a real engine substituting a real image.
#:
#: Settings a test uses to make it behave badly: STANDIN_NO_IMAGE (this engine
#: holds nothing), STANDIN_RM_REFUSES (this container will not go),
#: STANDIN_PS_FAILS_FROM (the numbered listing from which this engine stops
#: answering at all — which is not the same as answering "nothing there") and
#: STANDIN_ANSWERS_WITH_HALF_A_DOCUMENT (it renders only the layers part of
#: the identity document, which is what the stage 4d reviewer's own stand-in
#: engine does).
#:
#: For the engine claim and the disposable sweep (13 October 2026) it also
#: keeps container labels, answers label-filtered listings, ``create`` (one
#: container per name, from an image it holds), ``container inspect`` of one
#: label, and ``network``/``volume`` ``ls``/``rm``. STANDIN_INSPECT_FAILS makes
#: that inspect go unanswered and STANDIN_INSPECT_WARNS adds a warning on its
#: error output; STANDIN_CREATE_WAITS_FOR names a file a ``create`` waits for
#: before it does anything, so a test can pause a stop just before it takes the
#: claim. STANDIN_RM_REFUSES_WHILE and STANDIN_PS_ALL_FAILS_WHILE name files
#: that switch a refusing removal, or silent ``ps -a`` listings, on and off.
#:
#: STANDIN_EXIT_STATUS (13 October 2026) is the exit status a container that
#: dies at once is left with: 1 unless a test says otherwise. Under ``--init``
#: the build runner ends a stop with 143, not 0 (see test_sandbox_runner_init).
STANDIN_DOCKER = '''#!/usr/bin/env python3
import json, os, pathlib, sys, time

calls = pathlib.Path(os.environ["STANDIN_CALLS"])
state = pathlib.Path(os.environ["STANDIN_STATE"])
state.mkdir(parents=True, exist_ok=True)
argv = sys.argv[1:]
with calls.open("a") as handle:
    handle.write(" ".join(argv) + "\\n")

table = json.loads(pathlib.Path(os.environ["STANDIN_TABLE"]).read_text())
style = table.get("style", "classic")
the_tag_has_moved = state / "the-tag-has-moved"


def image_id(key):
    return table["images"][key]["id_" + style]


def the_tag_moved():
    the_tag_has_moved.write_text("the tag names another image now\\n")


def resolve(reference):
    """What a name means to this engine RIGHT NOW: an image, or nothing."""
    tags = dict(table["tags"])
    moved = bool(table.get("move_tag_to")) and the_tag_has_moved.exists()
    if moved:
        for tag in list(tags):
            tags[tag] = table["move_tag_to"]
    if reference in tags:
        return tags[reference]
    for key in table["images"]:
        if reference == image_id(key):
            # A containerd store lets an image go when the last name leaves
            # it, so an id resolved a moment ago can be nothing at all now.
            if (moved and table.get("and_it_forgets_what_no_name_points_at")
                    and key not in tags.values()):
                return None
            return key
    return None


def written(value):
    """One value, the way an engine's own JSON encoder writes it.

    Compact, map keys in key order, every control character an escape — and
    the three characters Go's encoder always escapes, escaped, so this stands
    in for what `{{json}}` really does rather than for what is convenient.
    """
    text = json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    for character in "<>&":
        # chr(92) is the backslash; writing one here would be read as an
        # escape by the outer file that carries this script.
        text = text.replace(character, chr(92) + "u%04x" % ord(character))
    return text


def identity_document(key):
    """Exactly the fields the bootstrap's format string asks this engine for.

    One header line, then one line of JSON with the fields in the order the
    format string names them. An array keeps its brackets and a value keeps
    its own newlines as escapes, which is the whole of version 2.
    """
    image = table["images"][key]
    fields = [
        ("architecture", image["architecture"]),
        ("os", image["os"]),
        ("layers", list(image["layers"])),
        ("env", list(image["env"])),
        ("entrypoint", list(image["entrypoint"])),
        ("cmd", list(image["cmd"])),
        ("user", image["user"]),
        ("workdir", image["workdir"]),
        ("labels", dict(image["labels"])),
        ("ports", dict((one, {}) for one in image["ports"])),
        ("volumes", dict((one, {}) for one in image["volumes"])),
        ("stopsignal", image["stopsignal"]),
    ]
    body = "{" + ",".join('"%s":%s' % (name, written(value))
                          for name, value in fields) + "}"
    return "forge-image-identity/2\\n" + body


def named(arguments):
    """The container names in a --filter name=^X$ list, in order."""
    found = []
    for index, word in enumerate(arguments):
        if word == "--filter" and index + 1 < len(arguments):
            value = arguments[index + 1]
            if value.startswith("name="):
                found.append(value[len("name="):].strip("^$"))
    return found


def running(name):
    return (state / (name + ".running")).exists()


def exists(name):
    return (state / name).exists()


def labels_of(name):
    kept = state / (name + ".labels")
    return json.loads(kept.read_text()) if kept.exists() else {}


def label_rules(arguments):
    rules = []
    for index, word in enumerate(arguments):
        if word in ("--filter", "-f") and index + 1 < len(arguments):
            value = arguments[index + 1]
            if value.startswith("label="):
                rules.append(value[len("label="):].partition("="))
    return rules


def labelled(labels, rules):
    return all(key in labels and (not sep or labels[key] == wanted)
               for key, sep, wanted in rules)


def resources():
    kept = state / "resources.json"
    if kept.exists():
        return json.loads(kept.read_text())
    return {"network": {}, "volume": {}}


verb = argv[0] if argv else ""

# THE ENGINE CLAIM'S EMPTY IMAGE (18 October 2026): made by ``import`` of an
# empty archive and kept apart from the release images, so the questions
# about those stay as they were. STANDIN_IMPORT_FAILS makes the import fail.
CLAIM_IMAGE = "forge-sandbox-claim:empty"
claim_image = state / "claim-image"

if verb == "import":
    if os.environ.get("STANDIN_IMPORT_FAILS"):
        print("Error: an import refusal (a stand-in, on purpose)", file=sys.stderr)
        sys.exit(1)
    assert argv[-2:] == ["-", CLAIM_IMAGE], argv
    archive = sys.stdin.buffer.read()
    assert archive and not archive.strip(b"\\0"), "an empty archive, nothing in it"
    with claim_image.open("a") as handle:
        handle.write("imported\\n")
    print("sha256:an-empty-image")
    sys.exit(0)

if verb == "image" and argv[1:2] == ["inspect"] and argv[-1] == CLAIM_IMAGE:
    if claim_image.exists():
        print("sha256:an-empty-image")
        sys.exit(0)
    print("Error: No such image: " + argv[-1], file=sys.stderr)
    sys.exit(1)

if verb == "image" and len(argv) > 1 and argv[1] == "inspect":
    fmt = ""
    for index, word in enumerate(argv):
        if word == "--format" and index + 1 < len(argv):
            fmt = argv[index + 1]
    # WHICH OF THE BOOTSTRAP'S FOUR QUESTIONS THIS IS. The tag moves after the
    # one the table names, so a test can put the move in any of the gaps.
    if "forge-image-identity/2" in fmt:
        question = "the-identity-document"
    elif "release.version" in fmt:
        question = "the-release-version-label"
    elif "manifest.sha256" in fmt:
        question = "the-manifest-label"
    elif ".Id" in fmt:
        question = "the-id"
    else:
        question = "something-else"
    # EVERY QUESTION ABOUT AN IMAGE, AND WHAT IT WAS ASKED ABOUT. The whole of
    # the stage 4f reviewer's first finding is which reference each of these
    # names, so they are written down one per line before anything is answered.
    with (state / "what-was-inspected.jsonl").open("a") as handle:
        handle.write(json.dumps(
            {"question": question, "reference": argv[-1]}) + "\\n")
    if os.environ.get("STANDIN_NO_IMAGE"):
        print("Error: No such image: " + argv[-1], file=sys.stderr)
        sys.exit(1)
    key = resolve(argv[-1])
    if key is None:
        print("Error: No such image: " + argv[-1], file=sys.stderr)
        sys.exit(1)
    if question == "the-identity-document":
        if os.environ.get("STANDIN_ANSWERS_WITH_HALF_A_DOCUMENT"):
            # An engine that rendered only the part it understood.
            for one in table["images"][key]["layers"]:
                print("layer " + one)
            sys.exit(0)
        print(identity_document(key))
    elif question == "the-release-version-label":
        print(table["images"][key]["labels"].get("com.guardkit.release.version", ""))
    elif question == "the-manifest-label":
        print(table["images"][key]["labels"].get("com.guardkit.release.manifest.sha256", ""))
    elif question == "the-id":
        print(image_id(key))
    if table.get("move_tag_to") and (
        (table.get("move_tag_when") or "after-the-identity-document")
        == "after-" + question
    ):
        the_tag_moved()
    sys.exit(0)

if verb == "ps":
    counter = state / "listings"
    with counter.open("a") as handle:
        handle.write("one\\n")
    so_far = len(counter.read_text().splitlines())
    fails_from = int(os.environ.get("STANDIN_PS_FAILS_FROM") or 10 ** 6)
    if so_far >= fails_from:
        print("Cannot connect to the Docker daemon (a stand-in, on purpose)",
              file=sys.stderr)
        sys.exit(1)
    silent_while = os.environ.get("STANDIN_PS_ALL_FAILS_WHILE", "")
    if "-a" in argv and silent_while and pathlib.Path(silent_while).exists():
        print("Cannot connect to the Docker daemon (a stand-in, on purpose)",
              file=sys.stderr)
        sys.exit(1)
    all_of_them = "-a" in argv or "--all" in argv
    rules = label_rules(argv)
    if rules and not named(argv):
        for kept in sorted(state.glob("*.labels")):
            name = kept.name[:-len(".labels")]
            if (exists(name) and (all_of_them or running(name))
                    and labelled(labels_of(name), rules)):
                print(name)
        sys.exit(0)
    for name in named(argv):
        if exists(name) and (all_of_them or running(name)):
            print("an-id-for-" + name)
    sys.exit(0)

if verb == "stop":
    for name in argv[1:]:
        if name.startswith("-") or name.isdigit():
            continue
        (state / (name + ".running")).unlink(missing_ok=True)
    sys.exit(0)

if verb == "rm":
    for name in argv[1:]:
        if name.startswith("-"):
            continue
        refuses_while = os.environ.get("STANDIN_RM_REFUSES_WHILE", "")
        if name == os.environ.get("STANDIN_RM_REFUSES", "") and (
                not refuses_while or pathlib.Path(refuses_while).exists()):
            sys.exit(1)
        (state / name).unlink(missing_ok=True)
        (state / (name + ".running")).unlink(missing_ok=True)
        (state / (name + ".labels")).unlink(missing_ok=True)
    sys.exit(0)

if verb == "create":
    gate = os.environ.get("STANDIN_CREATE_WAITS_FOR", "")
    for _ in range(600):
        if not gate or pathlib.Path(gate).exists():
            break
        time.sleep(0.1)
    name, labels = "", {}
    for index, word in enumerate(argv[:-1]):
        if word == "--name":
            name = argv[index + 1]
        elif word == "--label":
            key, _, value = argv[index + 1].partition("=")
            labels[key] = value
    if argv[-1] == CLAIM_IMAGE:
        if not claim_image.exists():
            print("Error: No such image: " + argv[-1], file=sys.stderr)
            sys.exit(125)
    elif os.environ.get("STANDIN_NO_IMAGE") or resolve(argv[-1]) is None:
        print("Error: No such image: " + argv[-1], file=sys.stderr)
        sys.exit(125)
    if exists(name):
        # One container per name: this is what makes the claim atomic.
        print("Error: Conflict. The container name /" + name + " is already in use",
              file=sys.stderr)
        sys.exit(125)
    (state / name).write_text("made\\n")
    (state / (name + ".labels")).write_text(json.dumps(labels))
    print("an-id-for-" + name)
    sys.exit(0)

if verb == "container" and argv[1:2] == ["inspect"]:
    if os.environ.get("STANDIN_INSPECT_FAILS"):
        print("Cannot connect to the Docker daemon (a stand-in, on purpose)",
              file=sys.stderr)
        sys.exit(1)
    if not exists(argv[-1]):
        print("Error: No such container: " + argv[-1], file=sys.stderr)
        sys.exit(1)
    if os.environ.get("STANDIN_INSPECT_WARNS"):
        print("WARNING: a stand-in warning, on purpose", file=sys.stderr)
    fmt = argv[argv.index("--format") + 1] if "--format" in argv else ""
    key = fmt.split('"')[1] if fmt.count('"') >= 2 else ""
    print(labels_of(argv[-1]).get(key, ""))
    sys.exit(0)

if verb in ("network", "volume") and len(argv) > 1:
    everything = resources()
    kept = everything.setdefault(verb, {})
    if argv[1] in ("ls", "list"):
        rules = label_rules(argv)
        for name, labels in kept.items():
            if labelled(labels, rules):
                print(name)
        sys.exit(0)
    if argv[1] in ("rm", "remove"):
        for name in argv[2:]:
            if not name.startswith("-"):
                kept.pop(name, None)
        (state / "resources.json").write_text(json.dumps(everything))
        sys.exit(0)

if verb == "run":
    name = ""
    for index, word in enumerate(argv):
        if word == "--name" and index + 1 < len(argv):
            name = argv[index + 1]
    reference = ""
    for word in argv:
        if word != name and resolve(word) is not None:
            reference = word
            break
    if not reference:
        # Nothing this engine holds was named, so nothing runs — which is what
        # a start from an image that has gone looks like from out here.
        print("Error: No such image", file=sys.stderr)
        sys.exit(125)
    with (state / "what-was-started.jsonl").open("a") as handle:
        handle.write(json.dumps({
            "container": name,
            "reference": reference,
            "resolved": image_id(resolve(reference)) if reference else None,
        }) + "\\n")
    (state / name).write_text("made\\n")
    (state / (name + ".running")).write_text("up\\n")
    once = state / (name + ".died-once")
    dies_once = name == os.environ.get("STANDIN_DIES_ONCE", "") and not once.exists()
    if dies_once:
        once.write_text("it died the first time it was started\\n")
    if dies_once or name == os.environ.get("STANDIN_DIES_AT_ONCE", ""):
        # Made, and gone a moment later, as a service whose port is taken is.
        (state / (name + ".running")).unlink(missing_ok=True)
        lines = ["start-up line %d of %s" % (n, name) for n in range(1, 31)]
        lines.append("x" * 1000)
        lines.append("OSError: [Errno 98] Address already in use")
        (state / (name + ".logs")).write_text("\\n".join(lines) + "\\n")
        (state / (name + ".exitcode")).write_text(
            os.environ.get("STANDIN_EXIT_STATUS", "1") + "\\n"
        )
    print("an-id-for-" + name)
    sys.exit(0)

if verb == "logs":
    tail = None
    if "--tail" in argv:
        tail = int(argv[argv.index("--tail") + 1])
    kept = state / (argv[-1] + ".logs")
    lines = kept.read_text().splitlines() if kept.exists() else []
    if tail is not None:
        lines = lines[-tail:]
    for line in lines:
        print(line)
    sys.exit(0)

if verb == "inspect":
    kept = state / (argv[-1] + ".exitcode")
    print(kept.read_text().strip() if kept.exists() else "0")
    sys.exit(0)

sys.exit(0)
'''


def _write_the_engine(sandbox, engine: dict) -> Path:
    """Put an image table where the stand-in client will read it."""
    path = sandbox["table"]
    path.write_text(json.dumps(engine, indent=2))
    sandbox["engine"] = engine
    return path


def _the_identity_the_other_engine_recorded(sandbox, engine: dict, reference=IMAGE):
    """What the OTHER kind of engine says this image is, hashed.

    This is what the machine outside records and hands in: it asks its own
    engine the same question, in the same words, and hashes the answer the way
    both scripts do — carriage returns out, exactly one newline at the end. The
    bootstrap under test then asks an engine of the other kind. Same image,
    same document, same hash: that is the whole claim, and every test in this
    file leans on it because this is where the setting comes from.
    """
    other = dict(engine)
    other["style"] = "containerd" if engine.get("style", "classic") == "classic" else "classic"
    elsewhere = sandbox["project"].parent / "the-other-engine"
    elsewhere.mkdir(exist_ok=True)
    table = elsewhere / "table.json"
    table.write_text(json.dumps(other, indent=2))
    answer = subprocess.run(
        [str(sandbox["client"]), "image", "inspect", "--format", IDENTITY_FORMAT, reference],
        env={
            "PATH": os.environ["PATH"],
            "STANDIN_CALLS": str(elsewhere / "calls"),
            "STANDIN_STATE": str(elsewhere / "engine"),
            "STANDIN_TABLE": str(table),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert answer.returncode == 0, answer.stderr
    document = _only_the_line_endings(answer.stdout).rstrip("\n")
    assert document, "the other engine said nothing about the image"
    return hashlib.sha256((document + "\n").encode()).hexdigest()


def _only_the_line_endings(text: str) -> str:
    """What both scripts do with carriage returns, and no more than that.

    Stage 4g: a carriage return that is part of a configuration VALUE is
    written by the engine's JSON encoder as two characters, so the only
    literal ones in a rendered document are the line endings a transport put
    there. Those are what comes out; nothing else is touched.
    """
    return text.replace("\r\n", "\n").rstrip("\r")


def _the_document_the_engine_renders(sandbox, reference=IMAGE):
    """The identity document itself, as this sandbox's stand-in engine says it."""
    answer = subprocess.run(
        [str(sandbox["client"]), "image", "inspect", "--format", IDENTITY_FORMAT,
         reference],
        env=_settings(sandbox),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert answer.returncode == 0, answer.stderr
    return _only_the_line_endings(answer.stdout)


@pytest.fixture()
def sandbox(tmp_path):
    """A throwaway stand-in for the inside of a sandbox.

    A project folder with the bootstrap in its ``deploy/``, a home of its own
    for the bootstrap's lock and process record, and a stand-in Docker client
    holding one image: the reviewed release.
    """
    project = tmp_path / "a-throwaway-project"
    (project / "deploy").mkdir(parents=True)
    shutil.copy2(BOOTSTRAP, project / "deploy" / "sandbox-runner.sh")
    (project / "deploy" / "sandbox-runner.sh").chmod(0o755)

    client = tmp_path / "docker-standin"
    client.write_text(STANDIN_DOCKER)
    client.chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    # The sandbox's own settings file, which every start needs since release
    # -3 (item 4). A test about it takes it away or names another.
    settings = tmp_path / "sandbox-settings" / "forge.yaml"
    settings.parent.mkdir()
    settings.write_text("planning: {}\n")
    made = {
        "settings_file": settings,
        "project": project,
        "script": project / "deploy" / "sandbox-runner.sh",
        "client": client,
        "home": home,
        "calls": tmp_path / "calls",
        "state": tmp_path / "engine",
        "table": tmp_path / "image-table.json",
    }
    _write_the_engine(made, an_engine())
    made["identity"] = _the_identity_the_other_engine_recorded(made, made["engine"])
    return made


#: The identity the throwaway project declares for its builds.
PROJECT_AUTHOR_NAME = "A Throwaway Project"
PROJECT_AUTHOR_EMAIL = "throwaway-project@example.invalid"


def _settings(sandbox, **extra):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(sandbox["home"]),
        "SANDBOX_DOCKER": str(sandbox["client"]),
        "STANDIN_CALLS": str(sandbox["calls"]),
        "STANDIN_STATE": str(sandbox["state"]),
        "STANDIN_TABLE": str(sandbox["table"]),
        "FORGE_IMAGE": IMAGE,
        # Recorded by the OTHER kind of engine; checked here against this one.
        "FORGE_IMAGE_IDENTITY": sandbox["identity"],
        "SANDBOX_RUNNER_RESTART_SECONDS": "1",
        # No start-up settling wait unless a test is about it (2 October 2026).
        "SANDBOX_RUNNER_SETTLE_SECONDS": "0",
        # The project's declared git identity, which every start needs since
        # 2 October 2026 (item 6). A test about it takes these away or changes them.
        "GIT_AUTHOR_NAME": PROJECT_AUTHOR_NAME,
        "GIT_AUTHOR_EMAIL": PROJECT_AUTHOR_EMAIL,
        "FORGE_CONFIG_PATH": str(sandbox["settings_file"]),
    }
    env.update(extra)
    return {name: value for name, value in env.items() if value is not None}


def _run(sandbox, *arguments, **extra):
    return subprocess.run(
        ["bash", str(sandbox["script"]), *arguments],
        env=_settings(sandbox, **extra),
        capture_output=True,
        text=True,
        timeout=60,
    )


def _what_was_started(sandbox):
    """Every container start the engine saw: the name, and what it resolved."""
    ledger = sandbox["state"] / "what-was-started.jsonl"
    if not ledger.exists():
        return []
    return [json.loads(line) for line in ledger.read_text().splitlines() if line]


def _calls(sandbox):
    path = sandbox["calls"]
    return path.read_text().splitlines() if path.exists() else []


def _what_was_inspected(sandbox):
    """Every question the bootstrap asked about an image, and about what."""
    ledger = sandbox["state"] / "what-was-inspected.jsonl"
    if not ledger.exists():
        return []
    return [json.loads(line) for line in ledger.read_text().splitlines() if line]


# ---------------------------------------------------------------------------
class TestItRefusesAnImageItCannotVouchFor:
    """No image, a different image, or nothing to check against: it refuses.

    And in every one of these cases it must FETCH NOTHING. There is no
    source-clone fallback in this path on purpose (design pass, section 5): a
    clone at the pinned commit is not the tested image.
    """

    def test_no_image_named_at_all(self, sandbox):
        result = _run(sandbox, FORGE_IMAGE="")
        assert result.returncode == 2
        assert "FORGE_IMAGE is not set" in result.stdout
        assert "no source fallback" in result.stdout

    def test_nothing_to_check_the_image_against(self, sandbox):
        result = _run(sandbox, FORGE_IMAGE_IDENTITY="")
        assert result.returncode == 2
        assert "FORGE_IMAGE_IDENTITY is not set" in result.stdout

    def test_the_older_layers_only_setting_is_refused_by_name(self, sandbox):
        """A machine still carrying the stage 4d setting is told, not obeyed.

        FORGE_IMAGE_CONTENT_ID hashed the layer list alone, so an image could
        keep every layer and still have been reconfigured after it was
        reviewed. Falling back to it would be worse than refusing; being
        silent about it would be worse still.
        """
        result = _run(
            sandbox,
            FORGE_IMAGE_IDENTITY="",
            FORGE_IMAGE_CONTENT_ID="a-value-from-the-old-setting",
        )
        assert result.returncode == 2
        assert "FORGE_IMAGE_CONTENT_ID" in result.stdout
        assert "LAYERS alone" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_the_image_is_not_in_the_sandbox(self, sandbox):
        result = _run(sandbox, STANDIN_NO_IMAGE="1")
        assert result.returncode == 2
        assert "is not in this sandbox's own engine" in result.stdout
        assert "Hand it in first" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_a_different_image_under_the_same_name(self, sandbox):
        wrong = "0" * 64
        result = _run(sandbox, FORGE_IMAGE_IDENTITY=wrong)
        assert result.returncode == 2
        # The sentence names BOTH, so an operator can see which is which.
        assert wrong in result.stdout
        assert sandbox["identity"] in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_a_release_version_that_does_not_match(self, sandbox):
        result = _run(sandbox, FORGE_RELEASE_VERSION="some-other-release")
        assert result.returncode == 2
        assert "some-other-release" in result.stdout
        assert VERSION in result.stdout

    def test_a_manifest_hash_that_does_not_match(self, sandbox):
        result = _run(sandbox, FORGE_RELEASE_MANIFEST_SHA256="9" * 64)
        assert result.returncode == 2
        assert "9" * 64 in result.stdout

    def test_the_right_image_passes_and_starts_nothing_in_a_warm_up(self, sandbox):
        result = _run(
            sandbox,
            FORGE_RELEASE_VERSION=VERSION,
            FORGE_RELEASE_MANIFEST_SHA256=MANIFEST,
            SANDBOX_RUNNER_BOOTSTRAP_ONLY="1",
        )
        assert result.returncode == 0
        assert sandbox["identity"] in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))


# ---------------------------------------------------------------------------
class TestItStartsTwoContainersFromThatOneImage:
    """What it asks the engine for, and what it never asks for."""

    @pytest.fixture()
    def started(self, sandbox):
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(sandbox),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(100):
            if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                break
            time.sleep(0.1)
        try:
            yield process
        finally:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:  # pragma: no cover - a stuck test
                process.kill()

    def test_both_come_from_the_image_that_was_checked(self, sandbox, started):
        runs = [c for c in _calls(sandbox) if c.startswith("run ")]
        assert len(runs) == 2
        # BY THE ID THIS ENGINE HOLDS THE CHECKED IMAGE UNDER, never by the
        # tag: a tag is a name and a name can be moved (stage 4f).
        assert all(ENGINE_ID in call for call in runs)
        assert not any(IMAGE in call for call in runs)
        assert any("--name forge-sandbox-helper" in call for call in runs)
        assert any("--name forge-sandbox-runner" in call for call in runs)
        assert [one["resolved"] for one in _what_was_started(sandbox)] == [
            ENGINE_ID,
            ENGINE_ID,
        ]

    def test_both_containers_are_run_with_init(self, sandbox, started):
        """Both start behind Docker's own init process (13 October 2026), so the
        orphans their builds and commands leave are collected, not kept as
        zombies. ``--init`` is a Docker option: it comes before the image."""
        runs = [c for c in _calls(sandbox) if c.startswith("run ")]
        assert len(runs) == 2
        for call in runs:
            words = call.split()
            assert "--init" in words, call
            assert words.index("--init") < words.index(ENGINE_ID), call

    def test_the_two_ports_are_open_inside_the_sandbox(self, sandbox, started):
        runs = [c for c in _calls(sandbox) if c.startswith("run ")]
        helper = [c for c in runs if "--name forge-sandbox-helper" in c]
        runner = [c for c in runs if "--name forge-sandbox-runner" in c]
        assert len(helper) == 1 and len(runner) == 1
        # Both share the sandbox's own network (2 October 2026): each listens on
        # the sandbox's port itself, so there is nothing to publish.
        for call in (helper[0], runner[0]):
            assert "--network host" in call
            assert "--publish" not in call
        assert "--env FORGE_DEPLOY_SIDECAR_PORT=8125" in helper[0]
        assert "--env FORGE_DEPLOY_SIDECAR_HOST=0.0.0.0" in helper[0]
        assert "--host 0.0.0.0 --port 8124" in runner[0]

    def test_both_share_the_sandboxs_network(self, sandbox, started):
        """A project's own services are on the SANDBOX's loopback.

        2 October 2026. The runner, found by the independent check of the first
        template fix: api_test's suite starts Postgres with
        ``-p 127.0.0.1:<port>:5432`` and connects to ``localhost:<port>``. The
        helper, the next pass: api_test's deploy brings the product up on
        127.0.0.1:8901 and checks ``http://localhost:8901/health``. On
        Docker's default bridge that localhost is the container itself, and
        every connection was refused, for both.
        """
        runs = [c for c in _calls(sandbox) if c.startswith("run ")]
        helper = [c for c in runs if "--name forge-sandbox-helper" in c]
        runner = [c for c in runs if "--name forge-sandbox-runner" in c]
        assert "--network host" in runner[0]
        assert "--network host" in helper[0]

    def test_the_projects_own_clone_is_bound_read_write(self, sandbox, started):
        clone = str(sandbox["project"])
        runs = [c for c in _calls(sandbox) if c.startswith("run ")]
        assert all(f"--volume {clone}:{clone}:rw" in call for call in runs)

    def test_nothing_of_the_factorys_source_is_mounted_and_no_venv_is_made(
        self, sandbox, started
    ):
        runs = " || ".join(c for c in _calls(sandbox) if c.startswith("run "))
        for word in ("guardkit", "nats-core", "fleet-memory", "guardkitfactory"):
            assert word not in runs
        assert not (sandbox["home"] / ".forge-venv").exists()
        assert not (sandbox["home"] / ".forge-src").exists()
        assert "uv " not in " ".join(_calls(sandbox))

    def test_settings_cross_by_name_and_never_by_value(self, sandbox):
        secret = "a-value-that-must-never-be-written-down"
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(
                sandbox,
                FORGE_TARGET_OWNER_URL=secret,
                FACTORY_GATEWAY_ADDRESS=secret,
                FLEET_MEMORY_ENABLED="1",
                FLEET_MEMORY_MCP_URL=secret,
                FLEET_MEMORY_EMBED_URL=secret,
                FLEET_MEMORY_EMBED_MODEL="a-model",
                FLEET_MEMORY_EMBED_DIMS="768",
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
            runs = " || ".join(c for c in _calls(sandbox) if c.startswith("run "))
            for name in (
                "FORGE_TARGET_OWNER_URL",
                "FACTORY_GATEWAY_ADDRESS",
                # Both directions of a build's memory (Codex's stage 4b
                # sign-off, 25 September 2026): before this the list carried
                # none of these, so a build inside a sandbox read no project
                # memory and wrote no outcome, even when the machine had them.
                # Since 14 October 2026 both go through the memory door, and
                # the store's address and the bus settings are not handed in
                # at all (test_sandbox_keeps_no_factory_keys.py).
                "FLEET_MEMORY_ENABLED",
                "FLEET_MEMORY_MCP_URL",
                "FLEET_MEMORY_EMBED_URL",
                "FLEET_MEMORY_EMBED_MODEL",
                "FLEET_MEMORY_EMBED_DIMS",
            ):
                assert f"--env {name}" in runs, f"{name} was not handed to the containers"
            assert secret not in runs
        finally:
            process.terminate()
            output = process.communicate(timeout=30)[0]
        assert secret not in output

    def test_the_two_time_limits_reach_the_runner(self, sandbox):
        """The base time for one attempt, and the time for one task.

        3 October 2026: the machine's settings had set both since 18 September
        and the host side handed both into the sandbox, but this script's list
        left them out, so from 1 October every build ran on the build system's
        shorter defaults. They are handed in by name like everything else.
        """
        helper, runner = _the_two_starts(
            sandbox,
            GUARDKIT_SDK_TIMEOUT="1800",
            GUARDKIT_AUTOBUILD_TASK_TIMEOUT_FLOOR="7200",
        )
        for name in ("GUARDKIT_SDK_TIMEOUT", "GUARDKIT_AUTOBUILD_TASK_TIMEOUT_FLOOR"):
            assert f"--env {name}" in runner, f"{name} was not handed to the runner"
        # By name only: the values stay in the sandbox's own environment.
        assert "=1800" not in runner and "=7200" not in runner

    def test_the_build_systems_concurrency_settings_reach_the_runner(self, sandbox):
        """How many tasks at once, whether tasks touching one area wait, and
        the builder's model window and reply limit (3 October 2026, concurrent
        builds). Set on the machine, they reach the runner by name, like the
        two time limits."""
        names = {
            "GUARDKIT_MAX_PARALLEL_TASKS": "1",
            "GUARDKIT_WAVE_SAME_AREA": "serial",
            "GUARDKIT_PLAYER_MODEL_LIMITS": "a-model=2",
            "FORGE_MAX_CONCURRENT_BUILDS": "4",
        }
        _helper, runner = _the_two_starts(sandbox, **names)
        for name in names:
            assert f"--env {name}" in runner, f"{name} was not handed to the runner"

    def test_the_stamp_checks_model_settings_reach_the_helper(self, sandbox):
        """The model the plan's stamp check asks (5 October 2026). The helper
        runs that check, so it must be handed these by name from this
        script's own list, not only when a release adds them to the extra
        names. Left off, the check asked a retired model. Its own address is
        no longer one of them (14 October 2026): the check uses
        OPENAI_BASE_URL, the model door."""
        names = {
            "GUARDKIT_STAMP_MODEL": "flash-next-t06",
            "GUARDKIT_STAMP_MODEL_TIMEOUT_S": "60",
            "GUARDKIT_STAMP_MODEL_MAX_TOKENS": "8192",
        }
        helper, runner = _the_two_starts(sandbox, **names)
        for name in names:
            assert f"--env {name}" in helper, f"{name} was not handed to the helper"
            assert f"--env {name}" in runner, f"{name} was not handed to the runner"
        # By name only: the values stay in the sandbox's own environment.
        assert "flash-next-t06" not in helper and "flash-next-t06" not in runner

    def test_the_feature_checks_model_name_reaches_the_runner(self, sandbox):
        """The model group the product's whole-feature check calls (5 December
        2026). The build runs that check, so the runner must be handed the
        name, by name only, from this script's own list."""
        helper, runner = _the_two_starts(
            sandbox, GUARDKIT_FEATURE_CHECK_MODEL="product-check"
        )
        assert "--env GUARDKIT_FEATURE_CHECK_MODEL" in runner
        assert "product-check" not in helper and "product-check" not in runner

    def test_the_qa_verifiers_settings_reach_the_runner(self, sandbox):
        """The QA verifier's second opinion (5 October 2026): its switch and
        its two addresses reach both containers by name. The machine side
        already handed the addresses in; this script's list dropped them."""
        names = {
            "GUARDKIT_QAV_SHADOW": "1",
            "GUARDKIT_QAV_SHADOW_URL": "http://router:4000/v1",
            "GUARDKIT_QAV_PROBE_URL": "http://switchboard:9000",
        }
        helper, runner = _the_two_starts(sandbox, **names)
        for name in names:
            assert f"--env {name}" in runner, f"{name} was not handed to the runner"
            assert f"--env {name}" in helper, f"{name} was not handed to the helper"
        assert "router:4000" not in runner and "switchboard:9000" not in runner

    def test_the_release_identity_reaches_the_runner(self, sandbox):
        """Which release image a build ran in (13 October 2026): the identity
        this script has just checked the image against reaches both
        containers by name, so the build system can record it. Before, this
        list left it out and every build recorded "not set"."""
        helper, runner = _the_two_starts(sandbox)
        for call in (helper, runner):
            assert "--env FORGE_IMAGE_IDENTITY" in call
            # By name only: the value is never on a command line.
            assert sandbox["identity"] not in call
            assert "FORGE_IMAGE_IDENTITY=" not in call

    def test_the_runner_serves_as_many_builds_at_once_as_it_is_told(self, sandbox):
        """The runner is ``langgraph dev``, which runs ONE build at a time
        unless told otherwise. FORGE_MAX_CONCURRENT_BUILDS tells it."""
        _helper, runner = _the_two_starts(sandbox, FORGE_MAX_CONCURRENT_BUILDS="4")
        assert " dev " in runner
        assert "--n-jobs-per-worker 4" in runner

    def test_the_runner_turns_off_grpcs_fork_handlers(self, sandbox):
        """From langgraph-api 0.20 the runner's runtime works over gRPC, whose
        fork handlers crashed build processes at start (signal 11, 12 December
        2026). The runner is started with gRPC's own switch for them off."""
        _helper, runner = _the_two_starts(sandbox)
        assert "--env GRPC_ENABLE_FORK_SUPPORT=0" in runner

    def test_the_release_image_itself_turns_them_off(self):
        """A sandbox can start its runner from an old copy of this script,
        which is how two real builds were killed at start on 17 December
        2026; the release image's runtime stage sets the switch too."""
        text = (Path(__file__).resolve().parents[3] / "Dockerfile").read_text(
            encoding="utf-8"
        )
        runtime = text.split(" AS runtime", 1)[1]
        set_there = "\nENV GRPC_ENABLE_FORK_SUPPORT=0\n" in runtime
        assert set_there, "the runtime stage does not set GRPC_ENABLE_FORK_SUPPORT=0"

    def test_the_release_image_carries_this_script_beside_the_supervisor(self):
        """The cause, not only the one setting (17 December 2026): the
        supervisor puts the copy that sits beside it in the image in place
        inside the sandbox before every start, so the image has to carry this
        script there, under the name the supervisor looks for."""
        text = (Path(__file__).resolve().parents[3] / "Dockerfile").read_text(
            encoding="utf-8"
        )
        runtime = text.split(" AS runtime", 1)[1]
        assert (
            "\nCOPY deploy/compose/sandbox-runner/run.sh /opt/forge/sandbox-runner/run.sh\n"
            in runtime
        )
        assert (
            "\nCOPY src/forge/cli/deploy_templates/sandbox-runner.sh"
            " /opt/forge/sandbox-runner/sandbox-runner.sh\n" in runtime
        ), "the runtime stage does not put this script beside the supervisor"
        supervisor = (
            Path(__file__).resolve().parents[3]
            / "deploy" / "compose" / "sandbox-runner" / "run.sh"
        ).read_text(encoding="utf-8")
        assert (
            'RELEASE_START_SCRIPT="$(dirname -- "${BASH_SOURCE[0]}")/sandbox-runner.sh"'
            in supervisor
        )

    def test_unset_the_runner_serves_one_build_at_a_time_as_today(self, sandbox):
        _helper, runner = _the_two_starts(sandbox)
        assert "--n-jobs-per-worker 1" in runner

    @pytest.mark.parametrize("value", ["0", "-2", "four", "1.5", " 3"])
    def test_a_build_count_that_is_not_a_whole_number_is_refused(
        self, sandbox, value
    ):
        result = _run(sandbox, FORGE_MAX_CONCURRENT_BUILDS=value)
        assert result.returncode == 2, result.stdout
        assert "FORGE_MAX_CONCURRENT_BUILDS" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_a_project_can_name_settings_of_its_own(self, sandbox):
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(
                sandbox,
                SANDBOX_CONTAINER_ENV_NAMES="A_THING_THIS_PROJECT_NEEDS,ANOTHER_ONE",
                A_THING_THIS_PROJECT_NEEDS="something",
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
            runs = " || ".join(c for c in _calls(sandbox) if c.startswith("run "))
            assert "--env A_THING_THIS_PROJECT_NEEDS" in runs
            # One with nothing set is left out rather than handed in empty.
            assert "--env ANOTHER_ONE" not in runs
        finally:
            process.terminate()
            process.wait(timeout=30)

    def test_the_coordinators_record_is_never_handed_in(self, sandbox):
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(
                sandbox,
                SANDBOX_CONTAINER_ENV_NAMES="FORGE_DB_PATH",
                FORGE_DB_PATH="/somewhere/forge.db",
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
            runs = " || ".join(c for c in _calls(sandbox) if c.startswith("run "))
            assert "FORGE_DB_PATH" not in runs
            assert "/somewhere/forge.db" not in runs
        finally:
            process.terminate()
            process.wait(timeout=30)


# ---------------------------------------------------------------------------
class TestTheFoldersBothContainersShare:
    """Anything the two containers share has to be a folder of the sandbox's.

    The supervisor throws a container away and makes another one from the
    image whenever it dies, so a folder INSIDE a container is gone with it —
    and the other container never saw it in the first place. A build's
    per-build worktrees (the runner cuts them, the helper retires them) and its
    receipts (written during the build, read afterwards from outside both
    containers) are therefore made in the sandbox and bound into both at the
    same path. The stage 4d reviewer's first two findings, 24 September 2026.
    """

    @staticmethod
    def _runs_of_a_started_bootstrap(sandbox, **extra):
        """Start it, wait for both containers, return the two run calls."""
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(sandbox, **extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
            return [c for c in _calls(sandbox) if c.startswith("run ")]
        finally:
            process.terminate()
            process.wait(timeout=30)

    def test_the_named_folders_are_made_and_bound_into_both(self, sandbox, tmp_path):
        receipts = tmp_path / "a-receipts-root"
        worktrees = tmp_path / "a-worktree-base"
        runs = self._runs_of_a_started_bootstrap(
            sandbox,
            SANDBOX_RECEIPTS_PATH=str(receipts),
            FORGE_AUTOBUILD_WORKTREE_BASE=str(worktrees),
        )
        assert len(runs) == 2
        # Made before anything started — Docker would otherwise make the bind
        # source itself, owned by root, for a container that is not root.
        assert receipts.is_dir()
        assert worktrees.is_dir()
        for call in runs:
            assert f"--volume {receipts}:{receipts}:rw" in call
            assert f"--volume {worktrees}:{worktrees}:rw" in call
            # And both containers are TOLD where they are, by name.
            assert "--env FORGE_RECEIPTS_DIR" in call
            assert "--env FORGE_AUTOBUILD_WORKTREE_BASE" in call

    def test_with_no_setting_a_folder_of_the_sandbox_is_used_anyway(self, sandbox):
        # Unset, the factory's own defaults are folders inside the container.
        # The bootstrap names ones in the sandbox instead, so a replaced
        # container does not take a running build's work with it.
        runs = self._runs_of_a_started_bootstrap(sandbox)
        assert len(runs) == 2
        home = str(sandbox["home"])
        for call in runs:
            words = call.split()
            bound = [
                word for before, word in zip(words, words[1:]) if before == "--volume"
            ]
            # Three read-write folders of the sandbox's own home, each bound
            # at the same path it has in the sandbox: the receipts root, the
            # per-build worktree base and the deploy helper's executor notes.
            # (The runner also gets its graph declaration from in there,
            # read-only, at a path of its own — that one is not a folder the
            # two containers share.)
            shared = [
                word
                for word in bound
                if word.startswith(home) and word.endswith(":rw")
            ]
            assert len(shared) == 3, call
            for word in shared:
                inside, outside = word[: -len(":rw")].split(":", 1)
                assert inside == outside
            assert "--env FORGE_RECEIPTS_DIR" in call
            assert "--env FORGE_AUTOBUILD_WORKTREE_BASE" in call
            assert "--env FORGE_DEPLOY_NOTES_DIR" in call

    def test_a_worktree_base_that_cannot_be_made_is_refused_by_name(
        self, sandbox, tmp_path
    ):
        in_the_way = tmp_path / "this-is-a-file"
        in_the_way.write_text("not a folder\n")
        wanted = in_the_way / "under-a-file"
        result = _run(sandbox, FORGE_AUTOBUILD_WORKTREE_BASE=str(wanted))
        assert result.returncode == 2
        assert "FORGE_AUTOBUILD_WORKTREE_BASE" in result.stdout
        assert str(wanted) in result.stdout
        # Never handed in unbound: nothing was started at all.
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_the_helper_is_given_the_group_that_owns_the_engine_socket(
        self, sandbox, tmp_path
    ):
        """A bound socket a container's user cannot open is no socket at all.

        Found by running it, 24 September 2026: the socket was bound into the
        helper and every call answered "permission denied while trying to
        connect to the docker API". The socket is owner-and-group only and the
        container runs as a plain user who is in none of the sandbox's groups.
        """
        socket_path = tmp_path / "an-engine.sock"
        subprocess.run(
            [
                "python3",
                "-c",
                "import socket,sys\n"
                "s=socket.socket(socket.AF_UNIX)\n"
                "s.bind(sys.argv[1])\n",
                str(socket_path),
            ],
            check=True,
            timeout=30,
        )
        group = socket_path.stat().st_gid
        runs = self._runs_of_a_started_bootstrap(
            sandbox, SANDBOX_DOCKER_SOCKET=str(socket_path)
        )
        helper = [call for call in runs if "--name forge-sandbox-helper" in call]
        runner = [call for call in runs if "--name forge-sandbox-runner" in call]
        assert len(helper) == 1 and len(runner) == 1
        assert f"--volume {socket_path}:/var/run/docker.sock" in helper[0]
        assert f"--group-add {group}" in helper[0]

    def test_the_runner_is_given_the_same_engine_socket_and_group(
        self, sandbox, tmp_path
    ):
        """A project's own tests may need containers, and they run in the runner.

        2 October 2026, item 7, found on the live day (1 October 2026): the runner
        was started with no engine, api_test's test suite starts its database
        as a container, so no test could run and the build's checker verified
        nothing for an hour and a half. Until then this test asserted the
        opposite — that the runner was given no socket — which recorded what
        stage 4d did, not a reason for it; the reasoning for giving it now is
        written in the bootstrap beside the_engine_socket_for.
        """
        socket_path = tmp_path / "an-engine.sock"
        subprocess.run(
            [
                "python3",
                "-c",
                "import socket,sys\n"
                "s=socket.socket(socket.AF_UNIX)\n"
                "s.bind(sys.argv[1])\n",
                str(socket_path),
            ],
            check=True,
            timeout=30,
        )
        group = socket_path.stat().st_gid
        runs = self._runs_of_a_started_bootstrap(
            sandbox, SANDBOX_DOCKER_SOCKET=str(socket_path)
        )
        runner = [call for call in runs if "--name forge-sandbox-runner" in call]
        assert len(runner) == 1
        assert f"--volume {socket_path}:/var/run/docker.sock" in runner[0]
        assert f"--group-add {group}" in runner[0]

    def test_with_no_socket_in_the_sandbox_neither_is_given_one(
        self, sandbox, tmp_path
    ):
        runs = self._runs_of_a_started_bootstrap(
            sandbox, SANDBOX_DOCKER_SOCKET=str(tmp_path / "no-socket-here")
        )
        assert len(runs) == 2
        for call in runs:
            assert "docker.sock" not in call
            assert "--group-add" not in call

    def test_a_receipts_root_that_cannot_be_made_is_refused_by_name(
        self, sandbox, tmp_path
    ):
        in_the_way = tmp_path / "also-a-file"
        in_the_way.write_text("not a folder\n")
        wanted = in_the_way / "under-a-file"
        result = _run(sandbox, SANDBOX_RECEIPTS_PATH=str(wanted))
        assert result.returncode == 2
        assert "SANDBOX_RECEIPTS_PATH" in result.stdout
        assert str(wanted) in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_the_fallback_receipts_root_says_nothing_outside_is_looking(
        self, sandbox
    ):
        """Surviving a container is not the same as being where anyone reads.

        The stage 4e reviewer's rollout note, 24 September 2026: with nothing
        naming a receipts root, the bootstrap uses one of its own in the
        sandbox. That survives a container being replaced — which is all this
        stage was about — but it is a path nothing outside the sandbox knows,
        and a project whose receipts are read from outside has to name its own
        folder. Nothing does it for anyone, so the start log has to say so.
        """
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(sandbox),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
        finally:
            process.terminate()
            said = process.communicate(timeout=30)[0]
        assert "SANDBOX_RECEIPTS_PATH" in said
        assert "receipts_path" in said
        assert "nothing outside this sandbox is looking at it" in said


# ---------------------------------------------------------------------------
class TestTheHeaderNamesBothWorktreeFoldersInsideTheClone:
    """A list that names one of two sibling folders reads as if the other moved.

    Forge cuts per-build trees in two places inside a registered checkout:
    ``.guardkit/worktrees/<task or feature id>`` (autobuild) and
    ``.forge/worktrees/<build id>`` (the conductor,
    ``src/forge/cli/_conductor_worktree.py``). Both are under the project's
    clone, which IS the shared mount, so the mounting was right either way —
    but the header's list named only the first, which the stage 4e reviewer
    recorded on 24 September 2026. This holds the naming complete.
    """

    def test_both_are_named_under_the_clone(self):
        header = BOOTSTRAP.read_text().split("WHAT IT NEVER DOES", 1)[0]
        clause = header.split("the project's own clone", 1)[1].split(
            "the per-build git worktrees", 1
        )[0]
        assert ".guardkit/worktrees" in clause
        assert ".forge/worktrees" in clause

    def test_the_conductors_own_module_still_cuts_them_there(self):
        """If Forge moves that folder, this list is wrong and should fail."""
        conductor = (
            Path(templates.__file__).resolve().parents[1] / "_conductor_worktree.py"
        )
        assert ".forge/worktrees" in conductor.read_text()


# ---------------------------------------------------------------------------
class TestASecondStartRefuses:
    """One supervisor per checkout, or a sandbox ends up with two of everything."""

    def test_it_refuses_and_starts_nothing(self, sandbox):
        first = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(sandbox),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
            before = len([c for c in _calls(sandbox) if c.startswith("run ")])
            second = _run(sandbox)
            # EXIT 4, its own code with its own sentence (stage 4e). Anything
            # that reads a status rather than the words has to see a refusal
            # here, not a success.
            assert second.returncode == 4
            assert "refusing to start" in second.stdout
            assert "already running in this sandbox" in second.stdout
            assert len([c for c in _calls(sandbox) if c.startswith("run ")]) == before
        finally:
            first.terminate()
            first.wait(timeout=30)


# ---------------------------------------------------------------------------
class TestTheStopWord:
    """Exit 0 only when both containers are really gone."""

    def test_it_ends_both_and_exits_zero(self, sandbox):
        first = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(sandbox),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(100):
            if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                break
            time.sleep(0.1)
        stopped = _run(sandbox, "stop")
        assert stopped.returncode == 0
        assert "stopped:" in stopped.stdout
        assert not (sandbox["state"] / "forge-sandbox-helper").exists()
        assert not (sandbox["state"] / "forge-sandbox-runner").exists()
        first.wait(timeout=30)

    def test_a_stop_with_no_supervisor_still_ends_the_containers(self, sandbox):
        # A session that dropped leaves the containers running in there with
        # nothing watching them. The stop must still be the thing that ends
        # them, because the host side has no other word.
        sandbox["state"].mkdir(parents=True, exist_ok=True)
        for name in ("forge-sandbox-helper", "forge-sandbox-runner"):
            (sandbox["state"] / name).write_text("made\n")
            (sandbox["state"] / (name + ".running")).write_text("up\n")
        stopped = _run(sandbox, "stop")
        assert stopped.returncode == 0
        assert "no supervisor record" in stopped.stdout
        assert not (sandbox["state"] / "forge-sandbox-helper").exists()

    def test_a_container_that_will_not_go_is_a_non_zero_stop(self, sandbox):
        sandbox["state"].mkdir(parents=True, exist_ok=True)
        for name in ("forge-sandbox-helper", "forge-sandbox-runner"):
            (sandbox["state"] / name).write_text("made\n")
            (sandbox["state"] / (name + ".running")).write_text("up\n")
        stopped = _run(sandbox, "stop", STANDIN_RM_REFUSES="forge-sandbox-runner")
        assert stopped.returncode != 0
        assert "would not go" in stopped.stdout
        assert "stopped:" not in stopped.stdout

    def test_stopping_what_was_never_started_is_not_a_failure(self, sandbox):
        stopped = _run(sandbox, "stop")
        assert stopped.returncode == 0

    def test_an_unknown_word_is_refused_rather_than_guessed(self, sandbox):
        result = _run(sandbox, "restart-everything-please")
        assert result.returncode == 2
        assert "usage" in result.stdout


# ---------------------------------------------------------------------------
#: The one line of the runner's start that only the current template has (16
#: December 2026); the copies in the sandboxes on 17 December lacked it.
ONLY_THE_CURRENT_TEMPLATE_HAS = '    --env "GRPC_ENABLE_FORK_SUPPORT=0" \\\n'


def an_old_copy(template: bytes) -> bytes:
    """This script as it was before 16 December 2026: the same bytes without
    that one line. Made from the current template every time, so it never
    goes stale."""
    line = ONLY_THE_CURRENT_TEMPLATE_HAS.encode()
    assert template.count(line) == 1, "the template no longer has the line"
    return template.replace(line, b"")


class TestANewerCopyStopsWhatAnOlderCopyStarted:
    """The supervisor outside renames the release's copy onto this script's
    path before a start (17 December 2026). It does that only after a stop
    that worked, but the stop that follows is made by the NEW copy, so the new
    copy has to recognise, and stop, a supervisor that the old copy started.
    It does, because it finds its lock and its supervisor by path and not by
    contents; this is the proof."""

    def test_a_newer_copy_renamed_onto_the_path_stops_it(self, sandbox):
        script = sandbox["script"]
        script.write_bytes(an_old_copy(BOOTSTRAP.read_bytes()))
        script.chmod(0o755)
        first = subprocess.Popen(
            ["bash", str(script)],
            env=_settings(sandbox),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
            runs = [c for c in _calls(sandbox) if c.startswith("run ")]
            assert len(runs) == 2, runs
            assert not any("GRPC_ENABLE_FORK_SUPPORT" in c for c in runs), (
                "the old copy is not the old copy"
            )
            newer = script.with_name(script.name + ".forge-new.test")
            newer.write_bytes(BOOTSTRAP.read_bytes())
            newer.chmod(0o755)
            os.replace(newer, script)

            stopped = _run(sandbox, "stop")
            assert stopped.returncode == 0, stopped.stdout
            assert "stopped:" in stopped.stdout
            assert first.wait(timeout=30) is not None
        finally:
            if first.poll() is None:
                first.kill()
                first.wait(timeout=30)
        assert not (sandbox["state"] / "forge-sandbox-helper").exists()
        assert not (sandbox["state"] / "forge-sandbox-runner").exists()


# ---------------------------------------------------------------------------
def _the_supervisor_record(sandbox) -> Path:
    """Where the bootstrap keeps the number of the supervisor it started."""
    which = hashlib.sha256(str(sandbox["project"]).encode()).hexdigest()
    return sandbox["home"] / ".forge-runner" / which / "supervisor"


def _birth_time_of(pid: int) -> str:
    """What the system says about when a process was born: field 22."""
    statline = Path(f"/proc/{pid}/stat").read_text()
    return statline.split(") ", 1)[1].split()[19]


class TestAnUnreadableEngineIsNotAnEmptyEngine:
    """Codex's first finding, 24 September 2026, as the four cases it asked for.

    ``docker ps`` answering nothing and ``docker ps`` not answering at all look
    identical if the exit status is thrown away — and stage 4d threw it away.
    A stop then reported both containers gone while both were running, and the
    host-side service, which starts nothing on top of a stop that failed, was
    handed the successful stop its start gate requires.
    """

    def _two_containers_running(self, sandbox):
        sandbox["state"].mkdir(parents=True, exist_ok=True)
        for name in ("forge-sandbox-helper", "forge-sandbox-runner"):
            (sandbox["state"] / name).write_text("made\n")
            (sandbox["state"] / (name + ".running")).write_text("up\n")

    def _a_record_left_behind(self, sandbox):
        record = _the_supervisor_record(sandbox)
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text("999999999 0\n")
        return record

    def test_an_engine_that_will_not_answer_at_all_is_a_non_zero_stop(
        self, sandbox
    ):
        self._two_containers_running(sandbox)
        record = self._a_record_left_behind(sandbox)

        stopped = _run(sandbox, "stop", STANDIN_PS_FAILS_FROM="1")

        assert stopped.returncode == 5, stopped.stdout
        assert "stopped:" not in stopped.stdout
        assert "would not say what is running in it" in stopped.stdout
        # The plain reason, in the engine's own words, not a guess at it.
        assert "Cannot connect to the Docker daemon" in stopped.stdout
        # Both are still there, and the record is KEPT: it is what the next
        # stop needs to find the supervisor again.
        assert (sandbox["state"] / "forge-sandbox-helper.running").exists()
        assert (sandbox["state"] / "forge-sandbox-runner.running").exists()
        assert record.exists()

    def test_an_engine_that_stops_answering_during_the_confirmation(
        self, sandbox
    ):
        """The removal was asked for; whether it worked is now unknowable."""
        self._two_containers_running(sandbox)
        record = self._a_record_left_behind(sandbox)

        # The listings before and during the removal answer; the confirmation
        # afterwards does not.
        stopped = _run(sandbox, "stop", STANDIN_PS_FAILS_FROM="4")

        assert stopped.returncode == 5, stopped.stdout
        assert "stopped:" not in stopped.stdout
        assert "would not say whether they had" in stopped.stdout
        assert "A stop that cannot be seen to have worked is not a stop" in (
            stopped.stdout
        )
        assert record.exists()

    def test_an_engine_that_answers_and_holds_nothing_is_a_clean_stop(
        self, sandbox
    ):
        """The case that must NOT be confused with the two above."""
        stopped = _run(sandbox, "stop")
        assert stopped.returncode == 0
        assert "stopped:" in stopped.stdout

    def test_a_real_stop_of_two_real_containers_still_ends_zero(self, sandbox):
        self._two_containers_running(sandbox)
        record = self._a_record_left_behind(sandbox)

        stopped = _run(sandbox, "stop")

        assert stopped.returncode == 0, stopped.stdout
        assert "stopped:" in stopped.stdout
        assert not (sandbox["state"] / "forge-sandbox-helper").exists()
        assert not (sandbox["state"] / "forge-sandbox-runner").exists()
        # Nothing to recover from, so the record goes.
        assert not record.exists()

    def test_a_stop_after_the_runner_ended_with_143_still_ends_zero(self, sandbox):
        """Under ``--init`` the runner ends a stop with 143 (uvicorn raises the
        SIGTERM again after its clean shutdown, and tini reports it). A stop
        is confirmed by both containers being gone, never by that number."""
        self._two_containers_running(sandbox)
        (sandbox["state"] / "forge-sandbox-runner.exitcode").write_text("143\n")
        record = self._a_record_left_behind(sandbox)

        stopped = _run(sandbox, "stop")

        assert stopped.returncode == 0, stopped.stdout
        assert "stopped:" in stopped.stdout
        assert not (sandbox["state"] / "forge-sandbox-helper").exists()
        assert not (sandbox["state"] / "forge-sandbox-runner").exists()
        assert not record.exists()

    def test_the_supervisor_does_not_replace_a_container_it_cannot_see(
        self, sandbox
    ):
        """An engine that will not answer is not a container that died.

        Tearing one down and making another on the strength of a failed
        question would throw away a container that is very probably running
        perfectly well behind an engine that is merely busy or restarting.
        """
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(
                sandbox,
                # The listings before each start answer; every listing the
                # watch makes afterwards does not. Since 13 October 2026 the
                # runner's start asks a third ("has the old runner gone?"),
                # so the silence begins at the fourth, the sweep's own.
                STANDIN_PS_FAILS_FROM="4",
                SANDBOX_RUNNER_RESTART_SECONDS="0.2",
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
            time.sleep(2)
            assert len([c for c in _calls(sandbox) if c.startswith("run ")]) == 2
        finally:
            process.terminate()
            said = process.communicate(timeout=30)[0]
        assert "would not say whether the deploy helper is running" in said
        assert "nothing was changed" in said


class TestTheRecordMustNameThisCheckoutsSupervisor:
    """Codex's second finding: a number on its own is not an identity.

    A supervisor that died leaves its record behind, the sandbox goes on
    making processes, and sooner or later something unrelated is given that
    number. Stage 4d signalled whatever the record named.
    """

    def test_a_stale_record_does_not_signal_the_process_it_names(self, sandbox):
        """The process here is this test's own sleep and nothing else's."""
        unrelated = subprocess.Popen(["sleep", "60"])
        try:
            record = _the_supervisor_record(sandbox)
            record.parent.mkdir(parents=True, exist_ok=True)
            # Its number, and a birth time that is not its own.
            record.write_text(f"{unrelated.pid} 0\n")

            stopped = _run(sandbox, "stop")

            assert stopped.returncode == 0, stopped.stdout
            assert "is not a running supervisor of this checkout" in stopped.stdout
            assert "nothing was signalled" in stopped.stdout
            assert unrelated.poll() is None, (
                "an unrelated process was killed because a stale record "
                "happened to name its number"
            )
        finally:
            unrelated.kill()
            unrelated.wait(timeout=10)

    def test_a_process_of_the_right_age_that_is_not_this_bootstrap(
        self, sandbox
    ):
        """Both questions have to be answered, not just the first.

        This one's birth time is written down correctly — what it is not is
        this checkout's bootstrap.
        """
        unrelated = subprocess.Popen(["sleep", "60"])
        try:
            record = _the_supervisor_record(sandbox)
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(f"{unrelated.pid} {_birth_time_of(unrelated.pid)}\n")

            stopped = _run(sandbox, "stop")

            assert stopped.returncode == 0, stopped.stdout
            assert "is not a running supervisor of this checkout" in stopped.stdout
            assert unrelated.poll() is None
        finally:
            unrelated.kill()
            unrelated.wait(timeout=10)

    def test_a_matching_supervisor_that_will_not_go_is_not_a_stop(self, sandbox):
        """A live supervisor would make the containers again afterwards.

        So a stop that signalled one and did not see it go says so and ends
        non-zero, rather than removing containers that are about to come
        straight back and calling it a stop. The stand-in here is a process of
        this test's own that runs under this bootstrap's name and ignores the
        signal — which is what a wedged supervisor looks like from outside.
        """
        deaf = subprocess.Popen(
            # The trailing `:` keeps this a shell running the name it was
            # given: without it bash hands its own place straight to `sleep`
            # and the process is no longer running this bootstrap at all.
            ["bash", "-c", "trap '' TERM; sleep 60; :", str(sandbox["script"])]
        )
        try:
            record = _the_supervisor_record(sandbox)
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(f"{deaf.pid} {_birth_time_of(deaf.pid)}\n")
            sandbox["state"].mkdir(parents=True, exist_ok=True)
            for name in ("forge-sandbox-helper", "forge-sandbox-runner"):
                (sandbox["state"] / name).write_text("made\n")

            # A second of patience here, where the shipped default is thirty:
            # a supervisor removes both containers on its way out and Docker
            # gives each one ten seconds to go, so the default has to cover an
            # ordinary shutdown (found by running it in a sandbox, 24
            # September 2026).
            stopped = _run(
                sandbox, "stop", SANDBOX_RUNNER_STOP_PATIENCE_SECONDS="1"
            )

            assert stopped.returncode == 5, stopped.stdout
            assert "stopped:" not in stopped.stdout
            assert "1 seconds later it is still running" in stopped.stdout
            assert "makes the two containers again" in stopped.stdout
            # Nothing was removed on top of a supervisor that would remake it.
            assert (sandbox["state"] / "forge-sandbox-helper").exists()
            assert record.exists()
        finally:
            deaf.kill()
            deaf.wait(timeout=10)

    def test_the_default_patience_covers_two_container_stops(self):
        """Thirty seconds, because twenty of them are an ordinary shutdown."""
        script = BOOTSTRAP.read_text()
        assert 'SANDBOX_RUNNER_STOP_PATIENCE_SECONDS:-30' in script

    def test_the_record_it_writes_is_its_own_birth_time(self, sandbox):
        """Not the wall clock, which any later process can be made to match."""
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(sandbox),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            record = _the_supervisor_record(sandbox)
            for _ in range(100):
                if record.exists():
                    break
                time.sleep(0.1)
            owner, born = record.read_text().split()
            assert int(owner) == process.pid
            assert born == _birth_time_of(process.pid)
        finally:
            process.terminate()
            process.wait(timeout=30)


class TestTheImageIsCheckedByWhatItIsAndNotByItsLayers:
    """Codex's third finding: layers are the filesystem, not the image.

    The OCI image configuration specification keeps runtime configuration —
    environment, entry point, command, user, working directory, labels — apart
    from the layers on purpose. Two images with the same filesystem and two
    copied labels can do entirely different things.
    """

    def _an_engine_holding(self, sandbox, image, key="the-image-in-the-sandbox"):
        engine = an_engine(images={key: image}, tags={IMAGE: key})
        _write_the_engine(sandbox, engine)
        return engine

    def test_the_same_layers_with_a_changed_configuration_are_refused(
        self, sandbox
    ):
        """The reviewer's drive A, as a positive assertion."""
        recorded_when_it_was_reviewed = sandbox["identity"]
        self._an_engine_holding(
            sandbox,
            an_image(env=["A_SETTING_BAKED_INTO_THE_IMAGE=changed-after-review"]),
        )

        result = _run(
            sandbox,
            FORGE_IMAGE_IDENTITY=recorded_when_it_was_reviewed,
            FORGE_RELEASE_VERSION=VERSION,
            FORGE_RELEASE_MANIFEST_SHA256=MANIFEST,
        )

        assert result.returncode == 2, result.stdout
        assert recorded_when_it_was_reviewed in result.stdout
        assert "runtime configuration" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_a_changed_entry_point_alone_is_refused(self, sandbox):
        """Same layers, same labels, same environment; one word different."""
        recorded = sandbox["identity"]
        self._an_engine_holding(
            sandbox, an_image(entrypoint=["something-else-entirely"])
        )
        result = _run(sandbox, FORGE_IMAGE_IDENTITY=recorded)
        assert result.returncode == 2
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_half_an_answer_is_refused_rather_than_hashed(self, sandbox):
        """A hash of half the truth compares perfectly well with another one.

        Found on 24 September 2026 by running the stage 4d reviewer's own
        stand-in engine against the fixed script: that engine answers the
        identity question with the layer list alone, and a script that simply
        hashed whatever came back would have been comparing layer lists again
        without anybody noticing. The document's first line is a fixed word,
        so an answer that is not the whole document is refused.
        """
        result = _run(sandbox, STANDIN_ANSWERS_WITH_HALF_A_DOCUMENT="1")
        assert result.returncode == 2
        assert "did not begin" in result.stdout or "does not begin" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_a_changed_platform_alone_is_refused(self, sandbox):
        recorded = sandbox["identity"]
        self._an_engine_holding(
            sandbox, an_image(architecture="a-different-architecture")
        )
        result = _run(sandbox, FORGE_IMAGE_IDENTITY=recorded)
        assert result.returncode == 2
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    @pytest.mark.parametrize("style", ["classic", "containerd"])
    def test_the_unchanged_image_passes_on_either_kind_of_engine(
        self, sandbox, style
    ):
        """The point of the identity: it crosses, and the id does not.

        The setting is worked out on an engine of one kind and checked on an
        engine of the other. The two disagree about what to CALL the image —
        one answers with the digest of its config, the other with the digest
        of its manifest — and agree about what the image IS.
        """
        engine = an_engine(style=style)
        _write_the_engine(sandbox, engine)
        recorded_elsewhere = _the_identity_the_other_engine_recorded(sandbox, engine)

        result = _run(
            sandbox,
            FORGE_IMAGE_IDENTITY=recorded_elsewhere,
            FORGE_RELEASE_VERSION=VERSION,
            FORGE_RELEASE_MANIFEST_SHA256=MANIFEST,
            SANDBOX_RUNNER_BOOTSTRAP_ONLY="1",
        )

        assert result.returncode == 0, result.stdout
        assert recorded_elsewhere in result.stdout
        # And the local name really is the other one of the two.
        assert (
            ENGINE_ID if style == "classic" else ENGINE_ID_THE_OTHER_WAY
        ) in result.stdout

    def test_the_two_kinds_of_engine_name_the_same_image_differently(
        self, sandbox
    ):
        """If they ever agreed, the test above would be proving nothing."""
        assert ENGINE_ID != ENGINE_ID_THE_OTHER_WAY
        one = _the_identity_the_other_engine_recorded(sandbox, an_engine("classic"))
        other = _the_identity_the_other_engine_recorded(
            sandbox, an_engine("containerd")
        )
        assert one == other

    def test_a_tag_moved_after_the_check_cannot_select_another_image(
        self, sandbox
    ):
        """The reviewer's drive B, as a positive assertion.

        The engine here moves the tag onto another image the moment the
        bootstrap has finished inspecting it — the race a registry push, or
        anything else that retags, would give you. Both containers must still
        be made from the image that was checked.
        """
        engine = an_engine(
            images={
                "the-reviewed-release": an_image(),
                "the-replacement": an_image(
                    id_classic=ANOTHER_IMAGE_ID,
                    id_containerd=ANOTHER_IMAGE_ID,
                    env=["A_SETTING_BAKED_INTO_THE_IMAGE=not-the-reviewed-one"],
                ),
            },
            tags={IMAGE: "the-reviewed-release"},
            move_tag_to="the-replacement",
        )
        _write_the_engine(sandbox, engine)

        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(
                sandbox,
                FORGE_IMAGE_IDENTITY=_the_identity_the_other_engine_recorded(
                    sandbox, engine
                ),
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len(_what_was_started(sandbox)) >= 2:
                    break
                time.sleep(0.1)
            started = _what_was_started(sandbox)
        finally:
            process.terminate()
            process.wait(timeout=30)

        assert len(started) == 2, started
        for one in started:
            assert one["reference"] == ENGINE_ID, (
                "a container was started by a name that can be moved: "
                f"{one}"
            )
            assert one["resolved"] == ENGINE_ID
            assert one["resolved"] != ANOTHER_IMAGE_ID


class TestTheDeployHelpersNotesOutliveItsContainer:
    """Codex's fourth item: the executor's notes are durable state too.

    The helper writes one note per deployment target before it runs anything —
    the target, the build, the counter it was granted, the process group it
    started. A note is what stops a helper that has just been replaced coming
    back to an empty slot while the deploy command it started is still
    running. The factory's own default puts them inside the container, and the
    supervisor in here throws containers away.
    """

    def test_a_named_folder_is_made_and_bound_into_both_with_its_name(
        self, sandbox, tmp_path
    ):
        notes = tmp_path / "where-the-notes-go"
        runs = TestTheFoldersBothContainersShare._runs_of_a_started_bootstrap(
            sandbox, FORGE_DEPLOY_NOTES_DIR=str(notes)
        )
        assert len(runs) == 2
        assert notes.is_dir(), (
            "made before anything started, by this script's own user: Docker "
            "would otherwise make the bind source itself, owned by root"
        )
        for call in runs:
            assert f"--volume {notes}:{notes}:rw" in call
            assert "--env FORGE_DEPLOY_NOTES_DIR" in call

    def test_the_helpers_own_start_line_carries_both(self, sandbox, tmp_path):
        """Said of the helper alone, because the helper is what writes them."""
        notes = tmp_path / "where-the-notes-go"
        runs = TestTheFoldersBothContainersShare._runs_of_a_started_bootstrap(
            sandbox, FORGE_DEPLOY_NOTES_DIR=str(notes)
        )
        helper = [call for call in runs if "--name forge-sandbox-helper" in call]
        assert len(helper) == 1
        assert f"--volume {notes}:{notes}:rw" in helper[0]
        assert "--env FORGE_DEPLOY_NOTES_DIR" in helper[0]

    def test_with_no_setting_a_folder_of_the_sandbox_is_used(self, sandbox):
        """Unset, the factory's own default is a folder inside the container."""
        runs = TestTheFoldersBothContainersShare._runs_of_a_started_bootstrap(
            sandbox
        )
        assert len(runs) == 2
        home = str(sandbox["home"])
        for call in runs:
            assert "--env FORGE_DEPLOY_NOTES_DIR" in call
            bound = [
                word
                for before, word in zip(call.split(), call.split()[1:])
                if before == "--volume"
            ]
            notes = [
                word
                for word in bound
                if word.startswith(home) and "deploy-executor-notes" in word
            ]
            assert len(notes) == 1, call
            inside, outside = notes[0][: -len(":rw")].split(":", 1)
            assert inside == outside

    def test_the_start_log_says_where_the_notes_went(self, sandbox):
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(sandbox),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
        finally:
            process.terminate()
            said = process.communicate(timeout=30)[0]
        assert "no folder was named for the deploy helper's executor notes" in said
        assert "the deploy helper's executor notes" in said

    def test_a_notes_folder_that_cannot_be_made_is_refused_by_name(
        self, sandbox, tmp_path
    ):
        in_the_way = tmp_path / "this-one-is-a-file"
        in_the_way.write_text("not a folder\n")
        wanted = in_the_way / "under-a-file"

        result = _run(sandbox, FORGE_DEPLOY_NOTES_DIR=str(wanted))

        assert result.returncode == 2
        assert "FORGE_DEPLOY_NOTES_DIR" in result.stdout
        assert str(wanted) in result.stdout
        # Never handed in with nothing bound under it.
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_the_header_says_where_the_notes_live(self):
        header = BOOTSTRAP.read_text().split("WHAT IT NEVER DOES", 1)[0]
        assert "FORGE_DEPLOY_NOTES_DIR" in header
        assert "executor notes" in header


class TestTheTwoScriptsAskTheEnginesTheSameQuestion:
    """One document, two scripts, or the check means nothing.

    The machine outside records the identity with
    ``deploy/estate/hand-release-image-to-sandbox.sh`` and the bootstrap in
    here checks it. If the two ever ask for different fields, or the same
    fields in a different order, every hand-in would end in a refusal nobody
    could explain.
    """

    HAND_IN = (
        Path(__file__).resolve().parents[3]
        / "deploy"
        / "estate"
        / "hand-release-image-to-sandbox.sh"
    )

    def test_both_carry_the_same_format_string(self):
        assert self.HAND_IN.exists(), self.HAND_IN
        assert _the_identity_format(self.HAND_IN) == IDENTITY_FORMAT

    def test_the_document_covers_configuration_platform_and_filesystem(self):
        for wanted in (
            ".Architecture",
            ".Os",
            ".RootFS.Layers",
            ".Config.Env",
            ".Config.Entrypoint",
            ".Config.Cmd",
            ".Config.User",
            ".Config.WorkingDir",
            ".Config.Labels",
            ".Config.ExposedPorts",
            ".Config.Volumes",
            ".Config.StopSignal",
        ):
            assert wanted in IDENTITY_FORMAT, wanted
        # Nothing the engine says ABOUT the image rather than reads FROM it.
        for unwanted in ("{{.Id}}", "RepoDigests", "RepoTags", "{{.Created}}"):
            assert unwanted not in IDENTITY_FORMAT, unwanted

    def test_every_field_goes_through_the_engines_json_encoder(self):
        """Stage 4g: nothing is written into the document raw any more.

        A field rendered raw is a field whose value can look like the end of
        itself, which is the whole of the reviewer's second finding. So every
        one of the twelve is inside a ``{{json ...}}``, and the document says
        which version of itself it is.
        """
        assert IDENTITY_FORMAT.startswith("forge-image-identity/2\n")
        assert IDENTITY_FORMAT.count("{{json ") == 12
        for field in (
            ".Architecture",
            ".Os",
            ".RootFS.Layers",
            ".Config.Env",
            ".Config.Entrypoint",
            ".Config.Cmd",
            ".Config.User",
            ".Config.WorkingDir",
            ".Config.Labels",
            ".Config.ExposedPorts",
            ".Config.Volumes",
            ".Config.StopSignal",
        ):
            assert "{{json %s}}" % field in IDENTITY_FORMAT, field
        # And the body is ONE line, so a transport's line endings are the only
        # carriage returns that can be in it.
        assert len(IDENTITY_FORMAT.splitlines()) == 2


class TestTheNameIsTurnedIntoAnImageOnceAndThenNotUsed:
    """The stage 4f reviewer's first finding, 25 September 2026.

    Stage 4f started and repaired the containers from the id, which cannot be
    moved — but read the id by the tag, then read the identity BY THE TAG
    AGAIN, and then both release labels by the tag again after that. Move the
    tag in any of those gaps and every check passes on one image while another
    is the one that runs. The reviewer moved it in the first gap and watched
    both containers, and a later repair, come up from the unreviewed image.

    So: the name is resolved once, and every question and every start after it
    is about that image by its id. Each test below moves the tag in one of the
    gaps, and each one ends the way the reviewer asked — the expected image
    running, or a refusal before anything ran.
    """

    def _two_images(self, sandbox, tag_names, moves_to, when, **how):
        engine = an_engine(
            images={
                "the-reviewed-release": an_image(),
                "the-unreviewed-image": an_image(
                    id_classic=ANOTHER_IMAGE_ID,
                    id_containerd=ANOTHER_IMAGE_ID,
                    env=["A_SETTING_BAKED_INTO_THE_IMAGE=never-reviewed"],
                ),
            },
            tags={IMAGE: tag_names},
            move_tag_to=moves_to,
            move_tag_when=when,
            **how,
        )
        _write_the_engine(sandbox, engine)
        return engine

    @staticmethod
    def _the_reviewed_identity(sandbox):
        """What the machine outside recorded, off the reviewed image alone."""
        apart = an_engine(
            images={"the-reviewed-release": an_image()},
            tags={IMAGE: "the-reviewed-release"},
            move_tag_to=None,
        )
        return _the_identity_the_other_engine_recorded(sandbox, apart)

    def test_the_tag_moves_between_the_id_and_the_identity_and_it_refuses(
        self, sandbox
    ):
        """The reviewer's own drive, as the refusal it must now be.

        The tag names the unreviewed image when the id is read, and the
        reviewed one by the time the identity is asked for. Stage 4f passed
        every check on the reviewed image and started the unreviewed one.
        """
        recorded = self._the_reviewed_identity(sandbox)
        self._two_images(
            sandbox,
            tag_names="the-unreviewed-image",
            moves_to="the-reviewed-release",
            when="after-the-id",
        )

        result = _run(sandbox, FORGE_IMAGE_IDENTITY=recorded)

        assert result.returncode == 2, result.stdout
        assert recorded in result.stdout
        assert ANOTHER_IMAGE_ID in result.stdout
        assert not _what_was_started(sandbox)
        # And the identity was asked of the id, not of the name.
        asked = _what_was_inspected(sandbox)
        assert [one["question"] for one in asked][:2] == [
            "the-id",
            "the-identity-document",
        ]
        assert asked[1]["reference"] == ANOTHER_IMAGE_ID

    def test_the_tag_moves_between_the_id_and_the_identity_and_the_right_one_runs(
        self, sandbox
    ):
        """The same gap, the other way round: the expected image runs.

        The tag names the reviewed image when the id is read and the
        unreviewed one a moment later. Nothing may notice, because nothing
        asks the name again.
        """
        recorded = self._the_reviewed_identity(sandbox)
        self._two_images(
            sandbox,
            tag_names="the-reviewed-release",
            moves_to="the-unreviewed-image",
            when="after-the-id",
        )

        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(
                sandbox,
                FORGE_IMAGE_IDENTITY=recorded,
                FORGE_RELEASE_VERSION=VERSION,
                FORGE_RELEASE_MANIFEST_SHA256=MANIFEST,
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len(_what_was_started(sandbox)) >= 2:
                    break
                time.sleep(0.1)
            started = _what_was_started(sandbox)
        finally:
            process.terminate()
            process.wait(timeout=30)

        assert len(started) == 2, started
        for one in started:
            assert one["reference"] == ENGINE_ID
            assert one["resolved"] == ENGINE_ID
        # Every question after the first one was about the id.
        asked = _what_was_inspected(sandbox)
        assert asked[0] == {"question": "the-id", "reference": IMAGE}
        assert all(one["reference"] == ENGINE_ID for one in asked[1:]), asked
        assert len(asked) == 4, asked

    def test_the_tag_moves_between_the_identity_and_the_label_checks(
        self, sandbox
    ):
        """The gap stage 4f left open behind the one the reviewer drove.

        The replacement carries different release labels, so a label check
        that asked the name again would refuse a perfectly good image — or,
        with the labels the other way round, wave a bad one through.
        """
        engine = an_engine(
            images={
                "the-reviewed-release": an_image(),
                "the-unreviewed-image": an_image(
                    id_classic=ANOTHER_IMAGE_ID,
                    id_containerd=ANOTHER_IMAGE_ID,
                    labels={
                        "com.guardkit.release.version": "a-release-nobody-asked-for",
                        "com.guardkit.release.manifest.sha256": "8" * 64,
                    },
                ),
            },
            tags={IMAGE: "the-reviewed-release"},
            move_tag_to="the-unreviewed-image",
            move_tag_when="after-the-identity-document",
        )
        _write_the_engine(sandbox, engine)

        result = _run(
            sandbox,
            FORGE_IMAGE_IDENTITY=self._the_reviewed_identity(sandbox),
            FORGE_RELEASE_VERSION=VERSION,
            FORGE_RELEASE_MANIFEST_SHA256=MANIFEST,
            SANDBOX_RUNNER_BOOTSTRAP_ONLY="1",
        )

        assert result.returncode == 0, result.stdout
        assert "a-release-nobody-asked-for" not in result.stdout
        asked = _what_was_inspected(sandbox)
        assert [one["question"] for one in asked] == [
            "the-id",
            "the-identity-document",
            "the-release-version-label",
            "the-manifest-label",
        ]
        assert all(one["reference"] == ENGINE_ID for one in asked[1:]), asked

    def test_the_tag_moves_before_a_repair(self, sandbox):
        """A supervisor's repair is a start, and starts are from the id.

        Everything is checked and both containers are up; only then does the
        tag move. The helper is then taken out from under the supervisor, and
        what it makes in its place must be the image that was checked.
        """
        recorded = self._the_reviewed_identity(sandbox)
        self._two_images(
            sandbox,
            tag_names="the-reviewed-release",
            moves_to="the-unreviewed-image",
            when="when-the-test-says-so",
        )

        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(
                sandbox,
                FORGE_IMAGE_IDENTITY=recorded,
                SANDBOX_RUNNER_RESTART_SECONDS="0.2",
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len(_what_was_started(sandbox)) >= 2:
                    break
                time.sleep(0.1)
            assert len(_what_was_started(sandbox)) == 2
            # The tag moves now: after every check, before the repair.
            (sandbox["state"] / THE_TAG_HAS_MOVED).write_text("moved\n")
            (sandbox["state"] / "forge-sandbox-helper").unlink(missing_ok=True)
            (sandbox["state"] / "forge-sandbox-helper.running").unlink(
                missing_ok=True
            )
            for _ in range(100):
                if len(_what_was_started(sandbox)) >= 3:
                    break
                time.sleep(0.1)
            started = _what_was_started(sandbox)
        finally:
            process.terminate()
            process.wait(timeout=30)

        assert len(started) == 3, started
        assert started[2]["container"] == "forge-sandbox-helper"
        for one in started:
            assert one["reference"] == ENGINE_ID, one
            assert one["resolved"] == ENGINE_ID, one

    def test_an_id_the_engine_no_longer_holds_is_refused_by_its_id(
        self, sandbox
    ):
        """No second look at the name — and the refusal says which image.

        A containerd store lets an image go when the last name leaves it, so
        the id the bootstrap resolved can be nothing at all a moment later.
        Asking the name again would hand back the replacement, which is the
        one thing this must never do.
        """
        recorded = self._the_reviewed_identity(sandbox)
        self._two_images(
            sandbox,
            tag_names="the-reviewed-release",
            moves_to="the-unreviewed-image",
            when="after-the-id",
            and_it_forgets_what_no_name_points_at=True,
        )

        result = _run(sandbox, FORGE_IMAGE_IDENTITY=recorded)

        assert result.returncode == 2, result.stdout
        assert ENGINE_ID in result.stdout
        assert "No such image" in result.stdout
        assert "not asked again" in result.stdout
        assert not _what_was_started(sandbox)
        # It asked about the id, and it did not go back to the name.
        asked = _what_was_inspected(sandbox)
        assert [one["reference"] for one in asked] == [IMAGE, ENGINE_ID]


class TestTwoDifferentConfigurationsAreTwoDifferentIdentities:
    """The stage 4f reviewer's second finding, 25 September 2026.

    Version 1 of the identity document wrote each value out raw, one per line.
    So a value with a newline in it read as two values, and two values read as
    one value with a newline in it, and the two hashed the same. The reviewer
    built both images and watched the second accepted as the first.

    Every test here is the same shape: the machine outside records the
    identity of the image it reviewed, this sandbox holds an image whose
    configuration differs ONLY in where the boundaries are, and the bootstrap
    has to refuse it and start nothing.
    """

    def _recorded_elsewhere(self, sandbox, reviewed):
        apart = an_engine(
            images={"the-reviewed-release": reviewed},
            tags={IMAGE: "the-reviewed-release"},
            move_tag_to=None,
        )
        return _the_identity_the_other_engine_recorded(sandbox, apart)

    def _it_refuses(self, sandbox, reviewed, changed):
        recorded = self._recorded_elsewhere(sandbox, reviewed)
        _write_the_engine(
            sandbox,
            an_engine(
                images={"the-image-in-the-sandbox": changed},
                tags={IMAGE: "the-image-in-the-sandbox"},
                move_tag_to=None,
            ),
        )
        result = _run(sandbox, FORGE_IMAGE_IDENTITY=recorded)
        assert result.returncode == 2, result.stdout
        assert recorded in result.stdout
        assert not _what_was_started(sandbox)
        return result

    def test_the_reviewers_own_pair_of_environments(self, sandbox):
        """One variable with a newline in it, or two variables. Not the same.

        These are the reviewer's exact two arrays. Under version 1 both came
        out as the two lines `env MODE=reviewed` and `env FEATURE=off`.
        """
        reviewed = an_image(env=["MODE=reviewed\nenv FEATURE=off"])
        changed = an_image(env=["MODE=reviewed", "FEATURE=off"])
        self._it_refuses(sandbox, reviewed, changed)

    def test_the_reviewers_own_pair_renders_two_different_documents(
        self, sandbox
    ):
        """And the documents themselves differ, which is the actual fix.

        A refusal could come from anywhere; this looks at the two documents.
        """
        reviewed = an_image(env=["MODE=reviewed\nenv FEATURE=off"])
        changed = an_image(
            id_classic=ANOTHER_IMAGE_ID,
            id_containerd=ANOTHER_IMAGE_ID,
            env=["MODE=reviewed", "FEATURE=off"],
        )
        _write_the_engine(
            sandbox,
            an_engine(
                images={"one": reviewed, "other": changed},
                tags={IMAGE: "one"},
                move_tag_to=None,
            ),
        )
        one = _the_document_the_engine_renders(sandbox, ENGINE_ID)
        other = _the_document_the_engine_renders(sandbox, ANOTHER_IMAGE_ID)
        assert one != other
        # The newline is written down as an escape rather than acted on, so
        # both documents are the same two lines long.
        assert len(one.splitlines()) == 2 and len(other.splitlines()) == 2
        assert "MODE=reviewed\\nenv FEATURE=off" in one
        assert '["MODE=reviewed","FEATURE=off"]' in other

    def test_a_carriage_return_inside_a_value(self, sandbox):
        """Version 1 deleted these outright, on both sides, before hashing."""
        reviewed = an_image(env=["A_SETTING_BAKED_INTO_THE_IMAGE=as\rreviewed"])
        changed = an_image(env=["A_SETTING_BAKED_INTO_THE_IMAGE=asreviewed"])
        self._it_refuses(sandbox, reviewed, changed)

    def test_a_carriage_return_survives_the_trip_when_nothing_changed(
        self, sandbox
    ):
        """And it is not lost on the way: the same image still passes.

        Taking the carriage returns out of a value was the other half of the
        finding. An image whose configuration really does hold one has to
        cross from one engine to the other and still be itself.
        """
        with_one = an_image(env=["A_SETTING_BAKED_INTO_THE_IMAGE=as\rreviewed"])
        engine = an_engine(
            images={"the-reviewed-release": with_one},
            tags={IMAGE: "the-reviewed-release"},
            move_tag_to=None,
        )
        _write_the_engine(sandbox, engine)
        recorded = _the_identity_the_other_engine_recorded(sandbox, engine)

        result = _run(
            sandbox,
            FORGE_IMAGE_IDENTITY=recorded,
            SANDBOX_RUNNER_BOOTSTRAP_ONLY="1",
        )

        assert result.returncode == 0, result.stdout
        assert recorded in result.stdout

    def test_a_label_whose_value_runs_over_a_line(self, sandbox):
        """One label with a newline in it, or two labels."""
        reviewed = an_image(
            labels={
                "com.guardkit.release.version": VERSION,
                "com.guardkit.release.manifest.sha256": MANIFEST,
                "a.note": "one\nlabel a.other=two",
            }
        )
        changed = an_image(
            labels={
                "com.guardkit.release.version": VERSION,
                "com.guardkit.release.manifest.sha256": MANIFEST,
                "a.note": "one",
                "a.other": "two",
            }
        )
        self._it_refuses(sandbox, reviewed, changed)

    def test_an_argument_that_runs_over_a_line(self, sandbox):
        """One argument with a newline in it, or two arguments.

        The command is what the container actually does, so this is the pair
        that matters most: `sh -c "a; b"` as one word or as two.
        """
        reviewed = an_image(cmd=["the-command-it-was-reviewed-with\ncmd --and-more"])
        changed = an_image(cmd=["the-command-it-was-reviewed-with", "--and-more"])
        self._it_refuses(sandbox, reviewed, changed)

    def test_an_empty_list_and_a_list_with_an_empty_thing_in_it(self, sandbox):
        """Array boundaries, at the edge: no arguments, or one empty one."""
        reviewed = an_image(entrypoint=[])
        changed = an_image(entrypoint=[""])
        self._it_refuses(sandbox, reviewed, changed)

    def test_nothing_at_all_and_an_empty_list_are_the_same_image(self, sandbox):
        """The one thing that IS normalised, and why.

        One engine answers `null` for an image with no entry point and the
        other `[]`. That is the same image, and the `{{if}}` in the format
        string is there to say so. Nothing else is normalised.
        """
        engine = an_engine(
            images={"the-reviewed-release": an_image(entrypoint=[])},
            tags={IMAGE: "the-reviewed-release"},
            move_tag_to=None,
        )
        _write_the_engine(sandbox, engine)
        recorded = _the_identity_the_other_engine_recorded(sandbox, engine)
        assert "[]" in _the_document_the_engine_renders(sandbox)

        result = _run(
            sandbox,
            FORGE_IMAGE_IDENTITY=recorded,
            SANDBOX_RUNNER_BOOTSTRAP_ONLY="1",
        )
        assert result.returncode == 0, result.stdout

    def test_the_unchanged_image_still_passes(self, sandbox):
        """The case every one of these has to be told apart from."""
        result = _run(
            sandbox,
            FORGE_RELEASE_VERSION=VERSION,
            FORGE_RELEASE_MANIFEST_SHA256=MANIFEST,
            SANDBOX_RUNNER_BOOTSTRAP_ONLY="1",
        )
        assert result.returncode == 0, result.stdout
        assert sandbox["identity"] in result.stdout


# ---------------------------------------------------------------------------
def _the_two_starts(sandbox, **extra):
    """Start the bootstrap, wait for both containers, return the helper's and
    the runner's start lines (in that order), then stop it again."""
    runs = TestTheFoldersBothContainersShare._runs_of_a_started_bootstrap(
        sandbox, **extra
    )
    helper = [call for call in runs if "--name forge-sandbox-helper" in call]
    runner = [call for call in runs if "--name forge-sandbox-runner" in call]
    assert len(helper) == 1 and len(runner) == 1, runs
    return helper[0], runner[0]


class TestTheSettingsFileIsShared:
    """The file FORGE_CONFIG_PATH names reaches both containers, or nothing starts.

    2 October 2026, item 4, found on the live day (1 October 2026): the live
    sandbox carried FORGE_CONFIG_PATH from its creation, the bootstrap handed
    both containers that NAME, and neither container had the FILE — so the
    deploy helper could not find the project it was asked about. Every
    offline test passed, because none of them asked whether a path handed in
    by name had anything under it.
    """

    def test_the_named_file_is_bound_read_only_into_both(self, sandbox, tmp_path):
        settings = tmp_path / "another-settings-folder" / "forge.yaml"
        settings.parent.mkdir()
        settings.write_text("planning: {}\n")
        helper, runner = _the_two_starts(sandbox, FORGE_CONFIG_PATH=str(settings))
        for call in (helper, runner):
            # The same path inside as in the sandbox, and read-only: neither
            # service writes its own settings.
            assert f"--volume {settings}:{settings}:ro" in call
            assert "--env FORGE_CONFIG_PATH" in call

    def test_a_named_file_that_is_not_there_is_refused_by_name(
        self, sandbox, tmp_path
    ):
        missing = tmp_path / "nowhere" / "forge.yaml"
        result = _run(sandbox, FORGE_CONFIG_PATH=str(missing))
        assert result.returncode == 2, result.stdout
        assert "FORGE_CONFIG_PATH" in result.stdout
        assert str(missing) in result.stdout
        # Never handed in with nothing under it: nothing was started at all.
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
    def test_a_named_file_this_user_cannot_read_is_refused(self, sandbox, tmp_path):
        unreadable = tmp_path / "forge.yaml"
        unreadable.write_text("planning: {}\n")
        unreadable.chmod(0)
        try:
            result = _run(sandbox, FORGE_CONFIG_PATH=str(unreadable))
        finally:
            unreadable.chmod(0o600)
        assert result.returncode == 2, result.stdout
        assert "FORGE_CONFIG_PATH" in result.stdout
        assert "cannot read" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_a_path_that_is_not_full_is_refused(self, sandbox):
        result = _run(sandbox, FORGE_CONFIG_PATH="relative/forge.yaml")
        assert result.returncode == 2, result.stdout
        assert "FORGE_CONFIG_PATH" in result.stdout
        assert "not a full path" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_the_contents_are_never_printed(self, sandbox, tmp_path):
        settings = tmp_path / "forge.yaml"
        settings.write_text("a-value-that-must-never-be-written-down: 1\n")
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(sandbox, FORGE_CONFIG_PATH=str(settings)),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
        finally:
            process.terminate()
            said = process.communicate(timeout=30)[0]
        assert "a-value-that-must-never-be-written-down" not in said
        assert "a-value-that-must-never-be-written-down" not in " ".join(
            _calls(sandbox)
        )

    def test_unset_is_refused(self, sandbox):
        """No settings file named at all is a refusal, not a quiet default.

        The independent check of the first 2 October 2026 template: with the
        setting unset the bootstrap started both containers, and the helper
        then could not find the project it was asked about.
        """
        result = _run(sandbox, FORGE_CONFIG_PATH=None)
        assert result.returncode == 2, result.stdout
        assert "FORGE_CONFIG_PATH is not set" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))


# ---------------------------------------------------------------------------
class TestTheGitObjectsTheCloneBorrowsAreShared:
    """A clone that borrows its history must be able to read it in both containers.

    2 October 2026, item 5, found on the live day (1 October 2026): a sandbox made
    with ``sbx create --clone`` borrows every git object from the checkout it
    was made from, mounted read-only in the sandbox, and says so in
    ``.git/objects/info/alternates``. The clone was bound into both
    containers and the folder it borrows from was not, so git inside them
    answered "unable to normalize alternate object path". The stand-in here
    is only the alternates file and the folders it names: what is checked is
    which folders the bootstrap binds, read-only and at the same path.
    """

    @staticmethod
    def _borrowing(project: Path, *lines: str) -> Path:
        info = project / ".git" / "objects" / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "alternates").write_text("".join(line + "\n" for line in lines))
        return info / "alternates"

    def test_the_borrowed_folder_is_bound_read_only_into_both(
        self, sandbox, tmp_path
    ):
        source = tmp_path / "run" / "sandbox" / "source" / ".git" / "objects"
        source.mkdir(parents=True)
        self._borrowing(sandbox["project"], str(source))
        helper, runner = _the_two_starts(sandbox)
        for call in (helper, runner):
            assert f"--volume {source}:{source}:ro" in call

    def test_a_relative_line_is_taken_from_the_objects_folder(
        self, sandbox, tmp_path
    ):
        source = tmp_path / "elsewhere" / "objects"
        source.mkdir(parents=True)
        objects = sandbox["project"] / ".git" / "objects"
        self._borrowing(sandbox["project"], os.path.relpath(source, objects))
        helper, runner = _the_two_starts(sandbox)
        for call in (helper, runner):
            assert f"--volume {source}:{source}:ro" in call

    def test_a_chain_is_followed_and_comments_are_skipped(self, sandbox, tmp_path):
        first = tmp_path / "first" / "objects"
        second = tmp_path / "second" / "objects"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        (first / "info").mkdir()
        (first / "info" / "alternates").write_text(f"# a comment\n\n{second}\n")
        self._borrowing(sandbox["project"], "# borrowed by sbx", str(first))
        helper, runner = _the_two_starts(sandbox)
        for call in (helper, runner):
            assert f"--volume {first}:{first}:ro" in call
            assert f"--volume {second}:{second}:ro" in call
            assert "# a comment" not in call

    def test_a_borrowed_folder_that_is_not_there_is_refused(
        self, sandbox, tmp_path
    ):
        missing = tmp_path / "run" / "sandbox" / "source" / ".git" / "objects"
        self._borrowing(sandbox["project"], str(missing))
        result = _run(sandbox)
        assert result.returncode == 2, result.stdout
        assert str(missing) in result.stdout
        assert "alternates" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_a_clone_whose_git_folder_is_elsewhere(self, sandbox, tmp_path):
        """A .git FILE (a separated git folder) is followed to its objects."""
        gitdir = tmp_path / "separate-git-folder"
        source = tmp_path / "borrowed" / "objects"
        source.mkdir(parents=True)
        (gitdir / "objects" / "info").mkdir(parents=True)
        (gitdir / "objects" / "info" / "alternates").write_text(f"{source}\n")
        (sandbox["project"] / ".git").write_text(f"gitdir: {gitdir}\n")
        helper, runner = _the_two_starts(sandbox)
        for call in (helper, runner):
            assert f"--volume {source}:{source}:ro" in call

    def test_a_self_contained_clone_binds_nothing_more(self, sandbox):
        (sandbox["project"] / ".git" / "objects" / "info").mkdir(parents=True)
        helper, runner = _the_two_starts(sandbox)
        for call in (helper, runner):
            words = call.split()
            read_only = [
                word
                for before, word in zip(words, words[1:])
                if before == "--volume" and word.endswith(":ro")
            ]
            # The runner's own graph declaration, the project's git identity
            # (2 October 2026, item 6) and the sandbox's settings file (item 4) are
            # the only read-only files either of them is given when nothing is
            # borrowed.
            settings = str(sandbox["settings_file"])
            assert all(
                "langgraph.json" in word
                or word.endswith(":/etc/gitconfig:ro")
                or word == f"{settings}:{settings}:ro"
                for word in read_only
            ), read_only


# ---------------------------------------------------------------------------
def _the_identity_file(call: str) -> Path:
    """The sandbox file a start line binds as the container's /etc/gitconfig."""
    words = call.split()
    for before, word in zip(words, words[1:]):
        if before == "--volume" and word.endswith(":/etc/gitconfig:ro"):
            return Path(word[: -len(":/etc/gitconfig:ro")])
    raise AssertionError(f"no git identity bound in: {call}")


class TestTheProjectsGitIdentityReachesGitWhateverItsEnvironment:
    """Both containers' git commits as the project, even launched with a short list.

    2 October 2026, item 6, found on the live day (1 October 2026): a build's first
    checkpoint commit failed inside the runner with "Author identity unknown",
    although GIT_AUTHOR_NAME and the rest had been handed in. The runner
    launches the build system with a short NAMED list of settings
    (forge/launch_environment.py), and no GIT_ name is on it. So the identity
    is a file git reads as its system settings, whatever the environment.
    """

    def test_it_is_bound_read_only_into_both_as_the_system_settings(self, sandbox):
        helper, runner = _the_two_starts(sandbox)
        assert _the_identity_file(helper) == _the_identity_file(runner)
        identity = _the_identity_file(helper)
        answer = subprocess.run(
            ["git", "config", "--file", str(identity), "--get", "user.email"],
            capture_output=True, text=True, timeout=30, check=True,
        )
        assert answer.stdout.strip() == PROJECT_AUTHOR_EMAIL

    def test_a_commit_with_an_emptied_environment_uses_it(self, sandbox, tmp_path):
        """What GuardKit's checkpoint does, with nothing of the GIT_ names left.

        ``env -i`` keeps none of the caller's settings; GIT_CONFIG_SYSTEM
        stands in for the mount (a test cannot write /etc/gitconfig), and the
        HOME given has no settings of its own, so the identity can only have
        come from the file the bootstrap wrote.
        """
        name = 'A "Quoted" Project; with # and \\ in it'
        email = "quoted-project@example.invalid"
        helper, _runner = _the_two_starts(
            sandbox, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email
        )
        identity = _the_identity_file(helper)
        repository = tmp_path / "a-repository"
        empty_home = tmp_path / "a-home-with-no-git-settings"
        empty_home.mkdir()
        clean = [
            "env", "-i",
            f"PATH={os.environ['PATH']}",
            f"HOME={empty_home}",
            f"GIT_CONFIG_SYSTEM={identity}",
            "GIT_CONFIG_GLOBAL=/dev/null",
        ]
        subprocess.run([*clean, "git", "init", "-q", str(repository)], check=True, timeout=30)
        made = subprocess.run(
            [*clean, "git", "-C", str(repository), "commit", "-q", "--allow-empty",
             "-m", "a checkpoint"],
            capture_output=True, text=True, timeout=30,
        )
        assert made.returncode == 0, made.stderr
        who = subprocess.run(
            [*clean, "git", "-C", str(repository), "log", "-1",
             "--format=%an|%ae|%cn|%ce"],
            capture_output=True, text=True, timeout=30, check=True,
        )
        assert who.stdout.strip() == f"{name}|{email}|{name}|{email}"

    def test_a_committer_named_separately_is_kept_apart(self, sandbox):
        helper, _runner = _the_two_starts(
            sandbox,
            GIT_COMMITTER_NAME="The Factory",
            GIT_COMMITTER_EMAIL="factory@example.invalid",
        )
        identity = _the_identity_file(helper)

        def read(key):
            return subprocess.run(
                ["git", "config", "--file", str(identity), "--get", key],
                capture_output=True, text=True, timeout=30, check=True,
            ).stdout.strip()

        assert read("user.email") == PROJECT_AUTHOR_EMAIL
        assert read("committer.email") == "factory@example.invalid"
        assert read("committer.name") == "The Factory"

    @pytest.mark.parametrize("missing", ["GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"])
    def test_no_declared_identity_is_refused(self, sandbox, missing):
        result = _run(sandbox, **{missing: None})
        assert result.returncode == 2, result.stdout
        assert "GIT_AUTHOR_NAME" in result.stdout
        assert "GIT_AUTHOR_EMAIL" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_a_line_break_in_the_identity_is_refused(self, sandbox):
        result = _run(sandbox, GIT_AUTHOR_NAME="two\nlines")
        assert result.returncode == 2, result.stdout
        assert "GIT_AUTHOR_NAME" in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_the_identity_is_never_printed(self, sandbox):
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(sandbox),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(100):
                if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
                    break
                time.sleep(0.1)
        finally:
            process.terminate()
            said = process.communicate(timeout=30)[0]
        assert PROJECT_AUTHOR_EMAIL not in said
        assert PROJECT_AUTHOR_EMAIL not in " ".join(_calls(sandbox))


# ---------------------------------------------------------------------------
class TestTheRunnersEngineIsRecordedAsAKnownRisk:
    """The note beside the runner's socket says what it really gives away.

    The independent check of the first 2 October 2026 template found the note
    claimed the runner "can already change what the helper will run" through
    the shared clone. It cannot: the helper reads its deploy settings at the
    recorded commit. What the socket really adds is the power to stop or
    replace the project's deployment in the same engine without the merge
    word, and the note has to say so.
    """

    NOTE = BOOTSTRAP.read_text().split("What the socket gives the runner", 1)[1].split(
        "ENGINE_SOCKET_ARGUMENTS=()", 1
    )[0]

    def test_the_overstated_claim_is_gone(self):
        flat = " ".join(self.NOTE.replace("#", " ").split())
        assert "can already change what the helper will run" not in flat

    def test_it_names_the_deployment_risk_and_the_merge_word(self):
        flat = " ".join(self.NOTE.replace("#", " ").split())
        assert "STOP OR REPLACE THE PROJECT'S OWN DEPLOYMENT" in flat
        assert "without the merge word" in flat
        assert "recorded commit" in flat or "commit the work was recorded" in flat

    def test_it_says_it_is_a_known_risk_and_what_it_restores(self):
        flat = " ".join(self.NOTE.replace("#", " ").split())
        assert "KNOWN RISK" in flat
        assert "plan of record" in flat
        assert "before stage 4d" in flat
        assert "docker group" in flat
        assert "the boundary the factory relies on is the SANDBOX" in flat


# ---------------------------------------------------------------------------
class TestAFreshInstallForwardsWhatTheBootstrapNeeds:
    """Both example env files hand in the names the 2 October 2026 bootstrap needs.

    The bootstrap now refuses to start without a settings file and a declared
    git identity. Those arrive only if the host side forwards their NAMES
    (SANDBOX_ENV_NAMES); on 1 October they were added to the live machine by
    hand. A fresh install starts from these two files, which must agree.
    """

    NEEDED = {
        "FORGE_CONFIG_PATH",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    }

    @staticmethod
    def _names(relative: str) -> set[str]:
        root = Path(templates.__file__).resolve().parents[4]
        for line in (root / relative).read_text().splitlines():
            if line.startswith("SANDBOX_ENV_NAMES="):
                return set(line.split("=", 1)[1].split())
        raise AssertionError(f"no SANDBOX_ENV_NAMES in {relative}")

    @pytest.mark.parametrize(
        "relative", ["deploy/estate/.env.example", "deploy/compose/.env.example"]
    )
    def test_the_names_are_forwarded(self, relative):
        assert self.NEEDED <= self._names(relative)

    @pytest.mark.parametrize(
        "relative", ["deploy/estate/.env.example", "deploy/compose/.env.example"]
    )
    def test_how_much_runs_at_once_is_forwarded(self, relative):
        """3 October 2026, concurrent builds: set on the machine, these reach
        the sandbox, and from there the runner and the build."""
        assert {
            "FORGE_MAX_CONCURRENT_BUILDS",
            "GUARDKIT_MAX_PARALLEL_TASKS",
            "GUARDKIT_WAVE_SAME_AREA",
            "GUARDKIT_PLAYER_MODEL_LIMITS",
        } <= self._names(relative)

    @pytest.mark.parametrize(
        "relative", ["deploy/estate/.env.example", "deploy/compose/.env.example"]
    )
    def test_the_stamp_checks_model_settings_are_forwarded(self, relative):
        """5 October 2026: set on the machine, these reach the sandbox, and
        from there the helper that runs the plan's stamp check. An estate set
        up from these files would otherwise never hand the model's name in,
        and the check would not ask the model it was told to. Its own
        address is not forwarded (14 October 2026): the check uses
        OPENAI_BASE_URL, the model door, so nothing can send it round the
        door."""
        assert {
            "GUARDKIT_STAMP_MODEL",
            "GUARDKIT_STAMP_MODEL_TIMEOUT_S",
            "GUARDKIT_STAMP_MODEL_MAX_TOKENS",
        } <= self._names(relative)
        assert "GUARDKIT_STAMP_MODEL_URL" not in self._names(relative)

    @pytest.mark.parametrize(
        "relative", ["deploy/estate/.env.example", "deploy/compose/.env.example"]
    )
    def test_the_feature_checks_model_name_is_forwarded(self, relative):
        """5 December 2026: set on the machine, the model group the product's
        whole-feature check calls reaches the sandbox, and from there the
        runner and the build. Left off, the check silently keeps the
        builder's own model."""
        assert "GUARDKIT_FEATURE_CHECK_MODEL" in self._names(relative)

    @pytest.mark.parametrize(
        "relative", ["deploy/estate/.env.example", "deploy/compose/.env.example"]
    )
    def test_the_qa_verifiers_settings_are_forwarded(self, relative):
        """5 October 2026: the QA verifier's switch and its two addresses."""
        assert {
            "GUARDKIT_QAV_SHADOW",
            "GUARDKIT_QAV_SHADOW_URL",
            "GUARDKIT_QAV_PROBE_URL",
        } <= self._names(relative)

    def test_the_two_files_still_agree(self):
        assert self._names("deploy/estate/.env.example") == self._names(
            "deploy/compose/.env.example"
        )


# ---------------------------------------------------------------------------
def _a_chain_of_borrowing(tmp_path: Path, project: Path, files: int) -> list[Path]:
    """The clone's own alternates file, then ``files - 1`` more, one per store.

    The clone's file is at depth 0 (git's own count). Returns the stores in
    order; store i is named by the alternates file at depth i.
    """
    stores = [tmp_path / f"store-{i}" / "objects" for i in range(files)]
    for store in stores:
        (store / "info").mkdir(parents=True)
    info = project / ".git" / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "alternates").write_text(f"{stores[0]}\n")
    for here, there in zip(stores, stores[1:]):
        (here / "info" / "alternates").write_text(f"{there}\n")
    return stores


class TestTheChainIsFollowedExactlyAsDeepAsGitFollowsIt:
    """git reads alternates files at depths 0 to 5 and ignores a seventh.

    The independent check of the first 2 October 2026 template found the
    bootstrap counted the clone's own file as depth 1, so it refused a chain
    git itself reads. In git's source (object-file.c, link_alt_odb_entries)
    the repository's own file is depth 0 and ``if (depth > 5)`` stops it.
    """

    def test_six_files_in_a_chain_are_followed_and_every_store_is_bound(
        self, sandbox, tmp_path
    ):
        stores = _a_chain_of_borrowing(tmp_path, sandbox["project"], 6)
        helper, runner = _the_two_starts(sandbox)
        for call in (helper, runner):
            for store in stores:
                assert f"--volume {store}:{store}:ro" in call

    def test_a_seventh_file_is_refused(self, sandbox, tmp_path):
        stores = _a_chain_of_borrowing(tmp_path, sandbox["project"], 7)
        # Store 6 is named by the depth-6 file, which git ignores.
        (stores[-1] / "info" / "alternates").write_text("")
        result = _run(sandbox)
        assert result.returncode == 2, result.stdout
        assert "more than six alternates files" in result.stdout
        assert str(stores[5] / "info" / "alternates") in result.stdout
        assert not any(line.startswith("run ") for line in _calls(sandbox))

    def test_git_itself_still_stops_at_the_same_place(self, tmp_path):
        """The measurement the bootstrap's limit rests on, repeated with real git.

        A clone borrowing through a chain of bare stores reaches the store
        named by the depth-5 file and not the one named by the depth-6 file.
        If a git ever counts differently, this fails and the limit above has
        to follow it.
        """
        def git(*arguments, **how):
            return subprocess.run(
                ["git", *arguments], capture_output=True, text=True, timeout=30, **how
            )

        stores = [tmp_path / f"s{i}.git" for i in range(7)]
        for store in stores:
            assert git("init", "-q", "--bare", str(store)).returncode == 0
        clone = tmp_path / "clone"
        assert git("init", "-q", str(clone)).returncode == 0
        (clone / ".git" / "objects" / "info" / "alternates").write_text(
            f"{stores[0] / 'objects'}\n"
        )
        for here, there in zip(stores, stores[1:]):
            (here / "objects" / "info" / "alternates").write_text(
                f"{there / 'objects'}\n"
            )

        def only_in(store: Path) -> str:
            made = git(
                f"--git-dir={store}", "hash-object", "-w", "--stdin",
                input=f"only in {store.name}\n",
            )
            return made.stdout.strip()

        depth_five = only_in(stores[5])
        depth_six = only_in(stores[6])
        assert git("-C", str(clone), "cat-file", "-e", depth_five).returncode == 0
        assert git("-C", str(clone), "cat-file", "-e", depth_six).returncode != 0


# ---------------------------------------------------------------------------
class TestAContainerThatDiesSaysWhy:
    """A service that cannot start says so, plainly, before it is replaced.

    2 October 2026, the re-check of the network change: on the sandbox's own
    network a service whose port is already taken exits within moments. The
    start-up still printed "both containers are up", and the supervisor's only
    word was "is no longer running; starting it again" every few seconds — it
    removed the container, and with it the one log that said why.
    """

    @staticmethod
    def _run_until(sandbox, condition, **extra):
        process = subprocess.Popen(
            ["bash", str(sandbox["script"])],
            env=_settings(sandbox, **extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(200):
                if condition():
                    break
                time.sleep(0.1)
        finally:
            process.terminate()
            said = process.communicate(timeout=60)[0]
        return said

    @staticmethod
    def _calls_starting(sandbox, verb, name):
        return [
            c for c in _calls(sandbox)
            if c.startswith(verb + " ") and f"{name}" in c.split()
            or (c.startswith(verb + " ") and f"--name {name}" in c)
        ]

    def test_one_that_dies_at_start_is_named_with_its_last_lines(self, sandbox):
        said = self._run_until(
            sandbox,
            lambda: len(self._calls_starting(sandbox, "logs", "forge-sandbox-runner")) >= 2,
            STANDIN_DIES_AT_ONCE="forge-sandbox-runner",
            SANDBOX_RUNNER_SETTLE_SECONDS="1",
        )
        assert "both containers are up" not in said
        not_up = [line for line in said.splitlines() if "NOT both up" in line]
        assert not_up and "forge-sandbox-runner" in not_up[0]
        assert "Address already in use" in said
        assert "(forge-sandbox-runner) stopped with exit status 1" in said
        # Bounded: the last twenty lines only, and no long line printed whole.
        assert "start-up line 10 of forge-sandbox-runner" not in said
        assert "start-up line 30 of forge-sandbox-runner" in said
        assert "x" * 401 not in said
        # Never the environment: only its output and its exit status are asked.
        inspected = [c for c in _calls(sandbox) if c.startswith("inspect ")]
        assert inspected and all("{{.State.ExitCode}}" in c for c in inspected)

    def test_the_supervisor_says_why_before_it_replaces_one(self, sandbox):
        said = self._run_until(
            sandbox,
            lambda: len(self._calls_starting(sandbox, "run", "forge-sandbox-runner")) >= 3,
            STANDIN_DIES_AT_ONCE="forge-sandbox-runner",
        )
        calls = _calls(sandbox)
        runs = [i for i, c in enumerate(calls) if c.startswith("run ") and "--name forge-sandbox-runner" in c]
        reads = [i for i, c in enumerate(calls) if c.startswith("logs ") and c.endswith(" forge-sandbox-runner")]
        assert len(runs) >= 3, calls
        # Between every start of the dead runner and the next one, its output
        # was read: nothing was thrown away unread.
        for this, following in zip(runs, runs[1:]):
            assert any(this < r < following for r in reads), calls
        assert said.count("Address already in use") >= 2
        assert "the build runner is no longer running" in said

    def test_a_runner_that_ended_with_143_is_reported_and_replaced_like_any_other(
        self, sandbox
    ):
        """143 is the runner's status after a SIGTERM under ``--init`` (13
        October 2026). The supervisor only prints a status; it restarts on
        "not running", so 143 is reported and replaced exactly as 1 is."""
        said = self._run_until(
            sandbox,
            lambda: len(self._calls_starting(sandbox, "run", "forge-sandbox-runner")) >= 2,
            STANDIN_DIES_AT_ONCE="forge-sandbox-runner",
            STANDIN_EXIT_STATUS="143",
        )
        assert "(forge-sandbox-runner) stopped with exit status 143" in said
        assert "the build runner is no longer running; starting it again" in said
        assert len(self._calls_starting(sandbox, "run", "forge-sandbox-runner")) >= 2

    @staticmethod
    def _a_listener(answers: dict[str, str]):
        """A small HTTP server on a free loopback port: route -> body, else 404."""
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - the library's name
                body = answers.get(self.path)
                self.send_response(200 if body is not None else 404)
                self.end_headers()
                self.wfile.write((body or "<html>not this</html>").encode())

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def test_both_up_is_said_only_when_both_answer_as_themselves(self, sandbox):
        helper = self._a_listener({"/healthz": '{"status": "healthy"}'})
        runner = self._a_listener({"/ok": '{"ok":true}'})
        try:
            said = self._run_until(
                sandbox,
                lambda: len([c for c in _calls(sandbox) if c.startswith("ps ")]) >= 8,
                SANDBOX_RUNNER_SETTLE_SECONDS="2",
                SANDBOX_RUNNER_BIND="127.0.0.1",
                SANDBOX_SIDECAR_PORT=str(helper.server_address[1]),
                SANDBOX_RUNNER_PORT=str(runner.server_address[1]),
            )
        finally:
            helper.shutdown()
            runner.shutdown()
        assert "both containers are up" in said
        assert "each as itself" in said
        assert "NOT both up" not in said

    def test_a_port_something_else_has_is_named_not_called_up(self, sandbox):
        """What the real sandbox showed: the runner kept running, never listened,
        and whatever had its port answered in its place."""
        helper = self._a_listener({"/healthz": '{"status": "healthy"}'})
        squatter = self._a_listener({})
        try:
            def the_supervisor_has_begun():
                # The start-up's verdict is printed before the supervisor's
                # first look round, so one listing after the RUNNER's output
                # was read means the verdict has been said. (13 October 2026:
                # under load a slow `ps` let the helper's one-second settle
                # run out first, so the first `logs` read was the helper's
                # and this fired early; reproduced on cbd1fc48 with a 1.2 s
                # per-ps stand-in delay. Hence the runner's own read, and
                # five seconds to settle.)
                calls = _calls(sandbox)
                reads = [
                    i for i, c in enumerate(calls)
                    if c.startswith("logs ") and c.split()[-1] == "forge-sandbox-runner"
                ]
                return bool(reads) and any(
                    c.startswith("ps ") for c in calls[reads[0] + 1:]
                )

            said = self._run_until(
                sandbox,
                the_supervisor_has_begun,
                SANDBOX_RUNNER_SETTLE_SECONDS="5",
                SANDBOX_RUNNER_BIND="127.0.0.1",
                SANDBOX_SIDECAR_PORT=str(helper.server_address[1]),
                SANDBOX_RUNNER_PORT=str(squatter.server_address[1]),
            )
        finally:
            helper.shutdown()
            squatter.shutdown()
        assert "both containers are up" not in said
        assert "(forge-sandbox-runner) is running but" in said
        assert "does not answer as it" in said
        assert "404" in said
        assert "Something else in this sandbox has that port" in said
        not_up = [line for line in said.splitlines() if "NOT both up" in line]
        assert not_up and "forge-sandbox-runner" in not_up[0]
        assert "forge-sandbox-helper" not in not_up[0]

    @staticmethod
    def _a_silent_listener():
        """A loopback port that takes every connection and never says a word."""
        import socket
        import threading

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(16)
        held = []

        def accept_and_hold():
            while True:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                held.append(connection)

        threading.Thread(target=accept_and_hold, daemon=True).start()
        return server, held

    def test_a_port_that_takes_the_connection_and_says_nothing_is_reported_in_time(
        self, sandbox
    ):
        """Codex round 2: the wait counted its one-second pauses and not the
        three-second probes, so a silent port stretched the bound fourfold."""
        helper = self._a_listener({"/healthz": '{"status": "healthy"}'})
        silent, held = self._a_silent_listener()
        settle = 6
        started = time.monotonic()
        try:
            def the_verdict_is_out():
                calls = _calls(sandbox)
                reads = [i for i, c in enumerate(calls)
                         if c.startswith("logs ") and c.endswith(" forge-sandbox-runner")]
                return bool(reads) and any(c.startswith("ps ") for c in calls[reads[0] + 1:])

            said = self._run_until(
                sandbox,
                the_verdict_is_out,
                SANDBOX_RUNNER_SETTLE_SECONDS=str(settle),
                SANDBOX_RUNNER_BIND="127.0.0.1",
                SANDBOX_SIDECAR_PORT=str(helper.server_address[1]),
                SANDBOX_RUNNER_PORT=str(silent.getsockname()[1]),
            )
            elapsed = time.monotonic() - started
        finally:
            helper.shutdown()
            silent.close()
            for connection in held:
                connection.close()
        # The bound, with room for the bootstrap's own start and one second of
        # the clock's granularity; counted pauses made this about four times it.
        assert elapsed < settle + 6, elapsed
        assert "takes the connection and sends nothing back" in said
        not_up = [line for line in said.splitlines() if "NOT both up" in line]
        assert not_up and "forge-sandbox-runner" in not_up[0]

    def test_a_restart_into_a_silent_port_holds_up_the_other_no_longer_than_the_bound(
        self, sandbox
    ):
        """The supervisor still looks at the other container, within the bound.

        The runner dies once at start-up and is made again by the supervisor,
        this time into a port that takes connections and answers nothing. The
        check of the remade runner may hold up the next look at the helper for
        at most the bound, once.
        """
        helper = self._a_listener({"/healthz": '{"status": "healthy"}'})
        silent, held = self._a_silent_listener()
        settle = 4
        seen = {}
        try:
            def the_helper_is_looked_at_after_the_remake():
                calls = _calls(sandbox)
                runs = [i for i, c in enumerate(calls)
                        if c.startswith("run ") and "--name forge-sandbox-runner" in c]
                if len(runs) < 2:
                    return False
                seen.setdefault("remade", time.monotonic())
                after = calls[runs[1] + 1:]
                if any(c.startswith("ps ") and "forge-sandbox-helper" in c
                       and "-a" not in c.split() for c in after):
                    seen.setdefault("helper-looked-at", time.monotonic())
                    return True
                return False

            said = self._run_until(
                sandbox,
                the_helper_is_looked_at_after_the_remake,
                STANDIN_DIES_ONCE="forge-sandbox-runner",
                SANDBOX_RUNNER_SETTLE_SECONDS=str(settle),
                SANDBOX_RUNNER_BIND="127.0.0.1",
                SANDBOX_SIDECAR_PORT=str(helper.server_address[1]),
                SANDBOX_RUNNER_PORT=str(silent.getsockname()[1]),
            )
        finally:
            helper.shutdown()
            silent.close()
            for connection in held:
                connection.close()
        assert "helper-looked-at" in seen, said
        assert seen["helper-looked-at"] - seen["remade"] < settle + 3, seen
        assert "takes the connection and sends nothing back" in said

    def test_the_note_no_longer_says_a_clash_fails_loudly(self):
        flat = " ".join(BOOTSTRAP.read_text().replace("#", " ").split())
        assert "the start fails loudly rather than quietly" not in flat
        assert (
            "can take a factory port while the helper or the runner is being restarted"
            in flat
        )


# ---------------------------------------------------------------------------
# The start-up sweep removes every build's disposable fixtures on the engine.
# So it runs only once this checkout's old runner is confirmed gone, and only
# one checkout may use the engine: each takes an atomic claim (a container
# created under one fixed name, never started) before it stops or removes
# anything (follow-up fixes design, 13 October 2026, section 2).
# ---------------------------------------------------------------------------

FIXTURE_OWNER = "guardkit.fixture.owner"
CLAIM_NAME = "forge-sandbox-engine-owner"
CLAIM_LABEL = "forge.sandbox.engine.owner"
CLAIM_IMAGE = "forge-sandbox-claim:empty"

#: The run.sh service that wraps the bootstrap: it runs `stop` and only then
#: the start, through the sandbox door.
SERVICE = Path(__file__).resolve().parents[3] / "deploy" / "compose" / "sandbox-runner" / "run.sh"

#: A stand-in sandbox door: runs what it is asked to run, here.
DOOR = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${DOOR_LOG}"
shift 2
exec "$@"
"""


def _checkout_hash(sandbox) -> str:
    return hashlib.sha256(str(sandbox["project"]).encode()).hexdigest()


def _a_container(sandbox, name, labels=None, *, running=True):
    sandbox["state"].mkdir(parents=True, exist_ok=True)
    (sandbox["state"] / name).write_text("made\n")
    if running:
        (sandbox["state"] / (name + ".running")).write_text("up\n")
    if labels is not None:
        (sandbox["state"] / (name + ".labels")).write_text(json.dumps(labels))


def _the_claim_is_held_by(sandbox, holder: str):
    _a_container(sandbox, CLAIM_NAME, {CLAIM_LABEL: holder}, running=False)


def _who_holds_the_claim(sandbox):
    kept = sandbox["state"] / (CLAIM_NAME + ".labels")
    return json.loads(kept.read_text()).get(CLAIM_LABEL) if kept.exists() else None


def _resources(sandbox) -> dict:
    kept = sandbox["state"] / "resources.json"
    return json.loads(kept.read_text()) if kept.exists() else {"network": {}, "volume": {}}


def _a_fixture_stack(sandbox, build="build-still-running", *, running=True) -> str:
    """A build's compose stack: a container, its network and an unattached volume."""
    labels = {FIXTURE_OWNER: build}
    _a_container(sandbox, f"{build}-db-1", labels, running=running)
    made = _resources(sandbox)
    made["network"][f"{build}_default"] = dict(labels)
    made["volume"][f"{build}_data"] = dict(labels)
    (sandbox["state"] / "resources.json").write_text(json.dumps(made))
    return build


def _the_fixture_stack_is_intact(sandbox, build):
    assert (sandbox["state"] / f"{build}-db-1").exists()
    left = _resources(sandbox)
    assert f"{build}_default" in left["network"]
    assert f"{build}_data" in left["volume"]


def _the_fixture_stack_is_gone(sandbox, build):
    assert not (sandbox["state"] / f"{build}-db-1").exists()
    left = _resources(sandbox)
    assert f"{build}_default" not in left["network"]
    assert f"{build}_data" not in left["volume"]


def _nothing_keyed_on_the_fixture_label(calls):
    keyed = [c for c in calls if FIXTURE_OWNER in c]
    assert keyed == [], keyed


def _no_stop_or_rm(calls):
    removing = [
        c for c in calls
        if c.split(" ", 1)[0] in ("stop", "rm")
        or c.startswith(("container stop", "container rm", "network rm", "volume rm"))
    ]
    assert removing == [], removing


def _no_run(calls):
    assert [c for c in calls if c.startswith("run ")] == []


def _helper_and_runner_running(sandbox, prefix="forge-sandbox"):
    for name in (f"{prefix}-helper", f"{prefix}-runner"):
        assert (sandbox["state"] / name).exists(), name
        assert (sandbox["state"] / (name + ".running")).exists(), name


def _another_checkout(sandbox, name="another-checkout"):
    """A second checkout in the same sandbox, on the same engine."""
    project = sandbox["project"].parent / name
    (project / "deploy").mkdir(parents=True)
    shutil.copy2(sandbox["script"], project / "deploy" / "sandbox-runner.sh")
    return {
        **sandbox,
        "project": project,
        "script": project / "deploy" / "sandbox-runner.sh",
        "calls": sandbox["project"].parent / f"calls-of-{name}",
    }


def _in_background(sandbox, *arguments, **extra):
    return subprocess.Popen(
        ["bash", str(sandbox["script"]), *arguments],
        env=_settings(sandbox, **extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _both_runs(sandbox):
    for _ in range(150):
        if len([c for c in _calls(sandbox) if c.startswith("run ")]) >= 2:
            return True
        time.sleep(0.1)
    return False


def _end(process):
    process.terminate()
    try:
        return process.communicate(timeout=30)[0]
    except subprocess.TimeoutExpired:  # pragma: no cover - a stuck test
        process.kill()
        return process.communicate(timeout=10)[0]


def _start_expecting_it_to_end(sandbox, seconds=15, **extra):
    """(exit status, output); the status is None when it was still running."""
    process = _in_background(sandbox, **extra)
    try:
        said = process.communicate(timeout=seconds)[0]
    except subprocess.TimeoutExpired:
        return None, _end(process)
    return process.returncode, said


class TestTheSweepWaitsForTheOldRunnerToBeGone:
    def test_a_leftover_runner_that_will_not_go_stops_the_start(self, sandbox):
        _a_container(sandbox, "forge-sandbox-runner", running=False)
        build = _a_fixture_stack(sandbox)
        status, said = _start_expecting_it_to_end(
            sandbox, STANDIN_RM_REFUSES="forge-sandbox-runner"
        )
        assert status == 2, said
        assert "is still there after it was asked to go" in said
        assert "no leftover fixture was removed" in said
        _nothing_keyed_on_the_fixture_label(_calls(sandbox))
        assert not [c for c in _calls(sandbox)
                    if c.startswith("run ") and "forge-sandbox-runner" in c]
        _the_fixture_stack_is_intact(sandbox, build)

    def test_an_engine_silent_before_the_existence_question_stops_the_start(
        self, sandbox
    ):
        build = _a_fixture_stack(sandbox)
        # Listing 1 is the helper's removal check, 2 the runner's; from the
        # third, which is "has the old runner gone?", the engine is silent.
        status, said = _start_expecting_it_to_end(sandbox, STANDIN_PS_FAILS_FROM="3")
        assert status == 2, said
        assert "would not say whether the old build runner" in said
        _nothing_keyed_on_the_fixture_label(_calls(sandbox))
        _the_fixture_stack_is_intact(sandbox, build)

    def test_control_once_the_runner_is_gone_the_sweep_runs_before_its_run(
        self, sandbox
    ):
        build = _a_fixture_stack(sandbox, "build-abandoned", running=False)
        process = _in_background(sandbox)
        try:
            assert _both_runs(sandbox)
            calls = _calls(sandbox)
            asked = [i for i, c in enumerate(calls)
                     if c == "ps -a --filter name=^forge-sandbox-runner$ --format {{.ID}}"]
            sweep = next(i for i, c in enumerate(calls)
                         if c.startswith("ps ") and f"label={FIXTURE_OWNER}" in c)
            runner = next(i for i, c in enumerate(calls)
                          if c.startswith("run ") and "--name forge-sandbox-runner" in c)
            assert asked and asked[-1] < sweep < runner
            _the_fixture_stack_is_gone(sandbox, build)
        finally:
            _end(process)


class TestOneCheckoutPerEngine:
    def test_another_checkout_holds_the_claim(self, sandbox):
        _the_claim_is_held_by(sandbox, "a" * 64)
        build = _a_fixture_stack(sandbox)
        status, said = _start_expecting_it_to_end(sandbox)
        assert status == 2, said
        assert "a" * 64 in said
        assert _checkout_hash(sandbox) in said
        assert f"remove the container {CLAIM_NAME}" in said
        calls = _calls(sandbox)
        _no_run(calls)
        _no_stop_or_rm(calls)
        _nothing_keyed_on_the_fixture_label(calls)
        _the_fixture_stack_is_intact(sandbox, build)
        assert _who_holds_the_claim(sandbox) == "a" * 64

    def test_a_second_checkout_with_the_same_prefix_touches_nothing(self, sandbox):
        first = _in_background(sandbox)
        try:
            assert _both_runs(sandbox)
            build = _a_fixture_stack(sandbox)
            second = _another_checkout(sandbox)
            status, said = _start_expecting_it_to_end(second)
            assert status == 2, said
            assert _checkout_hash(sandbox) in said
            calls = _calls(second)
            _no_run(calls)
            _no_stop_or_rm(calls)
            _nothing_keyed_on_the_fixture_label(calls)
            _helper_and_runner_running(sandbox)
            _the_fixture_stack_is_intact(sandbox, build)
            assert _who_holds_the_claim(sandbox) == _checkout_hash(sandbox)
        finally:
            _end(first)

    def test_overlapping_starts_the_second_never_starts_anything(self, sandbox):
        first = _in_background(sandbox)
        try:
            assert _both_runs(sandbox)
            second = _another_checkout(sandbox)
            status, said = _start_expecting_it_to_end(
                second, SANDBOX_CONTAINER_PREFIX="another-prefix"
            )
            assert status == 2, said
            _no_run(_calls(second))
            assert not (sandbox["state"] / "another-prefix-runner").exists()
        finally:
            _end(first)

    def test_a_runner_with_no_release_label_does_not_change_the_answer(
        self, sandbox
    ):
        _a_container(sandbox, "another-prefix-runner")
        _the_claim_is_held_by(sandbox, "b" * 64)
        status, said = _start_expecting_it_to_end(sandbox)
        assert status == 2, said
        assert "b" * 64 in said
        _no_run(_calls(sandbox))
        assert (sandbox["state"] / "another-prefix-runner.running").exists()

    def test_this_checkouts_own_claim_lets_the_start_go_ahead_and_sweep(
        self, sandbox
    ):
        _the_claim_is_held_by(sandbox, _checkout_hash(sandbox))
        build = _a_fixture_stack(sandbox, "build-abandoned", running=False)
        process = _in_background(sandbox)
        try:
            assert _both_runs(sandbox)
            calls = _calls(sandbox)
            assert any(c.startswith("create ") for c in calls)
            assert any(c.startswith("container inspect ") for c in calls)
            _the_fixture_stack_is_gone(sandbox, build)
        finally:
            _end(process)
        assert _who_holds_the_claim(sandbox) == _checkout_hash(sandbox)

    def test_an_engine_that_will_not_say_who_holds_the_claim(self, sandbox):
        _the_claim_is_held_by(sandbox, _checkout_hash(sandbox))
        build = _a_fixture_stack(sandbox)
        status, said = _start_expecting_it_to_end(sandbox, STANDIN_INSPECT_FAILS="1")
        assert status == 2, said
        assert "would not say who holds it" in said
        calls = _calls(sandbox)
        _no_run(calls)
        _no_stop_or_rm(calls)
        _nothing_keyed_on_the_fixture_label(calls)
        _the_fixture_stack_is_intact(sandbox, build)

    def test_a_warning_beside_this_checkouts_own_claim_is_not_a_refusal(
        self, sandbox
    ):
        _the_claim_is_held_by(sandbox, _checkout_hash(sandbox))
        process = _in_background(sandbox, STANDIN_INSPECT_WARNS="1")
        try:
            assert _both_runs(sandbox)
        finally:
            said = _end(process)
        assert "held by another checkout" not in said

    def test_an_image_refusal_before_the_claim_removes_nothing(self, sandbox):
        # Another same-prefix checkout's containers are on the engine.
        _a_container(sandbox, "forge-sandbox-helper")
        _a_container(sandbox, "forge-sandbox-runner")
        status, said = _start_expecting_it_to_end(sandbox, FORGE_IMAGE_IDENTITY="0" * 64)
        assert status == 2, said
        _no_stop_or_rm(_calls(sandbox))
        _helper_and_runner_running(sandbox)
        assert _who_holds_the_claim(sandbox) is None


class TestTheStopTakesTheClaimToo:
    def test_a_stop_with_no_claim_takes_it_then_removes_the_old_containers(
        self, sandbox
    ):
        """The rollout case: an older runner of this checkout, no claim yet."""
        _a_container(sandbox, "forge-sandbox-helper")
        _a_container(sandbox, "forge-sandbox-runner")
        stopped = _run(sandbox, "stop")
        assert stopped.returncode == 0, stopped.stdout
        assert _who_holds_the_claim(sandbox) == _checkout_hash(sandbox)
        assert not (sandbox["state"] / "forge-sandbox-helper").exists()
        assert not (sandbox["state"] / "forge-sandbox-runner").exists()
        calls = _calls(sandbox)
        claim = next(i for i, c in enumerate(calls) if c.startswith("create "))
        first_removal = next(i for i, c in enumerate(calls)
                             if c.split(" ", 1)[0] in ("stop", "rm"))
        assert claim < first_removal

    def test_a_claim_image_the_engine_will_not_make_is_named_with_its_words(
        self, sandbox
    ):
        _a_container(sandbox, "forge-sandbox-helper")
        stopped = _run(sandbox, "stop", STANDIN_IMPORT_FAILS="1")
        assert stopped.returncode == 5, stopped.stdout
        assert f"could not create the engine claim from {CLAIM_IMAGE}" in stopped.stdout
        assert "an import refusal" in stopped.stdout
        _no_stop_or_rm(_calls(sandbox))
        assert (sandbox["state"] / "forge-sandbox-helper").exists()
        assert _who_holds_the_claim(sandbox) is None

    def test_the_claim_no_longer_needs_the_release_image(self, sandbox):
        """A stop takes the claim from the empty image, release image or not."""
        _a_container(sandbox, "forge-sandbox-helper")
        stopped = _run(sandbox, "stop", STANDIN_NO_IMAGE="1")
        assert stopped.returncode == 0, stopped.stdout
        assert _who_holds_the_claim(sandbox) == _checkout_hash(sandbox)


    def test_a_stop_by_another_checkout_removes_nothing(self, sandbox):
        first = _in_background(sandbox)
        try:
            assert _both_runs(sandbox)
            second = _another_checkout(sandbox)
            stopped = _run(second, "stop")
            assert stopped.returncode != 0, stopped.stdout
            assert "Nothing was stopped or removed" in stopped.stdout
            _no_stop_or_rm(_calls(second))
            _helper_and_runner_running(sandbox)
        finally:
            _end(first)

    def test_the_service_stop_then_start_for_a_second_checkout(self, sandbox):
        """run.sh runs `stop` first; it fails, so the start is never reached."""
        first = _in_background(sandbox)
        door_dir = Path(tempfile.mkdtemp(prefix="sbxdoor-"))
        socket_dir = door_dir / "client" / "state" / "sandboxes" / "sandboxes" / "sandboxd"
        socket_dir.mkdir(parents=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(socket_dir / "sandboxd.sock"))
        service = None
        try:
            assert _both_runs(sandbox)
            build = _a_fixture_stack(sandbox)
            second = _another_checkout(sandbox)
            door = door_dir / "sbx"
            door.write_text(DOOR)
            door.chmod(0o755)
            env = _settings(second)
            env.update({
                "SANDBOX_CLIENT": str(door),
                "SANDBOX_NAME": "a-throwaway-sandbox",
                "SANDBOX_BOOTSTRAP": str(second["script"]),
                "SANDBOX_STOP_TIMEOUT_SECONDS": "30",
                "SANDBOX_STOP_ATTEMPTS": "2",
                "SANDBOX_STOP_RETRY_SECONDS": "0.2",
                "SANDBOX_RESTART_SECONDS": "0.2",
                "SANDBOXES_STORAGE_ROOT": str(door_dir / "client"),
                "DOOR_LOG": str(door_dir / "door.log"),
            })
            service = subprocess.Popen(
                ["bash", str(SERVICE)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            said = service.communicate(timeout=90)[0]
            assert service.returncode == 3, said
            door_calls = (door_dir / "door.log").read_text().splitlines()
            assert door_calls and all(line.endswith(" stop") for line in door_calls), door_calls
            calls = _calls(second)
            _no_run(calls)
            _no_stop_or_rm(calls)
            _helper_and_runner_running(sandbox)
            _the_fixture_stack_is_intact(sandbox, build)
        finally:
            if service is not None and service.poll() is None:
                os.killpg(service.pid, 9)
                service.wait(timeout=10)
            listener.close()
            _end(first)
            shutil.rmtree(door_dir, ignore_errors=True)

    def test_the_first_start_race(self, sandbox):
        """B's stop pauses just before it takes the claim; A starts; B resumes."""
        second = _another_checkout(sandbox)
        gate = sandbox["project"].parent / "let-the-create-go"
        stopping = _in_background(second, "stop", STANDIN_CREATE_WAITS_FOR=str(gate))
        first = None
        try:
            for _ in range(100):
                if any(c.startswith("create ") for c in _calls(second)):
                    break
                if stopping.poll() is not None:
                    break
                time.sleep(0.1)
            first = _in_background(sandbox)
            assert _both_runs(sandbox)
            assert _who_holds_the_claim(sandbox) == _checkout_hash(sandbox)
            gate.write_text("go\n")
            said = stopping.communicate(timeout=60)[0]
            assert stopping.returncode != 0, said
            assert _checkout_hash(sandbox) in said
            _no_stop_or_rm(_calls(second))
            _helper_and_runner_running(sandbox)
        finally:
            gate.write_text("go\n")
            if stopping.poll() is None:
                _end(stopping)
            if first is not None:
                _end(first)


class TestTheClaimPinsNoRelease:
    """S1 window fixes, 18 October 2026: a claim made from the release image
    kept that image in the engine for good. The claim is made from an empty
    image of its own, made once by import (never pulled)."""

    def test_the_claim_is_created_from_the_empty_image(self, sandbox):
        process = _in_background(sandbox)
        try:
            assert _both_runs(sandbox)
        finally:
            _end(process)
        calls = _calls(sandbox)
        made = [c for c in calls if c.startswith("create ") and f"--name {CLAIM_NAME}" in c]
        assert made and all(c.endswith(f"--entrypoint true {CLAIM_IMAGE}") for c in made)
        assert f"--label {CLAIM_LABEL}={_checkout_hash(sandbox)}" in made[0]
        assert not [c for c in calls if c.startswith("create ") and IMAGE in c]
        assert [c for c in calls if c == f"import - {CLAIM_IMAGE}"]
        assert not [c for c in calls if c.startswith("pull ")]
        assert _who_holds_the_claim(sandbox) == _checkout_hash(sandbox)

    def test_the_empty_image_is_made_only_once(self, sandbox):
        for _ in range(3):
            stopped = _run(sandbox, "stop")
            assert stopped.returncode == 0, stopped.stdout
        assert [c for c in _calls(sandbox) if c.startswith("import ")] == [f"import - {CLAIM_IMAGE}"]
        assert (sandbox["state"] / "claim-image").read_text().splitlines() == ["imported"]

    def test_an_earlier_claim_made_from_a_release_image_is_still_confirmed(self, sandbox):
        """Made before this change: confirmed by its label, never replaced here."""
        _the_claim_is_held_by(sandbox, _checkout_hash(sandbox))
        (sandbox["state"] / (CLAIM_NAME + ".image")).write_text(IMAGE + "\n")
        process = _in_background(sandbox)
        try:
            assert _both_runs(sandbox)
        finally:
            _end(process)
        calls = _calls(sandbox)
        assert not [c for c in calls if c.startswith(("rm ", "stop ")) and CLAIM_NAME in c]
        assert (sandbox["state"] / (CLAIM_NAME + ".image")).read_text() == IMAGE + "\n"
        assert _who_holds_the_claim(sandbox) == _checkout_hash(sandbox)

    def test_another_checkouts_claim_is_still_refused(self, sandbox):
        _the_claim_is_held_by(sandbox, "c" * 64)
        stopped = _run(sandbox, "stop")
        assert stopped.returncode == 5, stopped.stdout
        assert "held by another checkout" in stopped.stdout and "c" * 64 in stopped.stdout
        _no_stop_or_rm(_calls(sandbox))
        assert _who_holds_the_claim(sandbox) == "c" * 64


class TestTheSupervisorWaitsForTheOldRunnerToBeGone:
    """Mid-run: a runner found not gone is logged and retried, never swept over."""

    @pytest.mark.parametrize(
        "how, said",
        [
            ("still-there", "is still there after it was asked to go"),
            ("engine-silent", "would not say whether the old build runner"),
        ],
    )
    def test_it_is_retried_and_nothing_is_swept_until_it_is_gone(
        self, sandbox, how, said
    ):
        switch = sandbox["project"].parent / "not-gone-yet"
        log = sandbox["project"].parent / "supervisor.log"
        with log.open("w") as out:
            process = subprocess.Popen(
                ["bash", str(sandbox["script"])],
                env=_settings(
                    sandbox,
                    SANDBOX_RUNNER_RESTART_SECONDS="0.2",
                    STANDIN_RM_REFUSES="forge-sandbox-runner" if how == "still-there" else None,
                    STANDIN_RM_REFUSES_WHILE=str(switch) if how == "still-there" else None,
                    STANDIN_PS_ALL_FAILS_WHILE=str(switch) if how == "engine-silent" else None,
                ),
                stdout=out,
                stderr=subprocess.STDOUT,
                text=True,
            )
        try:
            assert _both_runs(sandbox)
            build = _a_fixture_stack(sandbox)
            switch.write_text("on\n")
            before = len(_calls(sandbox))
            # The runner dies; the supervisor finds it on its next round.
            (sandbox["state"] / "forge-sandbox-runner.running").unlink()
            for _ in range(150):
                if log.read_text().count("tried again in") >= 2:
                    break
                time.sleep(0.1)
            text = log.read_text()
            assert text.count("tried again in") >= 2, text
            assert said in text
            assert process.poll() is None, text
            _nothing_keyed_on_the_fixture_label(_calls(sandbox)[before:])
            _the_fixture_stack_is_intact(sandbox, build)
            # Once it is confirmed gone, the sweep runs and the runner returns.
            switch.unlink()
            for _ in range(150):
                if not (sandbox["state"] / f"{build}-db-1").exists() and (
                    sandbox["state"] / "forge-sandbox-runner.running"
                ).exists():
                    break
                time.sleep(0.1)
            _the_fixture_stack_is_gone(sandbox, build)
            assert (sandbox["state"] / "forge-sandbox-runner.running").exists()
        finally:
            switch.unlink(missing_ok=True)
            process.terminate()
            process.wait(timeout=30)
