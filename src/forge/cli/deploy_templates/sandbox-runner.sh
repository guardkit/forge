#!/usr/bin/env bash
#
# The sandbox runner bootstrap — the one script that runs INSIDE a repository's
# Docker Sandbox to bring up the factory's two services for that repository:
# the deploy helper (the deploy sidecar) and the build runner. The host-side
# sandbox service (forge/deploy/compose/compose.sandbox-runner.yaml and its
# sandbox-runner/run.sh) holds it open with
#
#     sbx exec <sandbox> [env NAME=VALUE ...] deploy/sandbox-runner.sh
#
# and stops it again through the same door with the word `stop` on the end.
# Those two lines are the whole contract with the host side; nothing else out
# there knows anything about what is in here.
#
# THIS FILE IS SHARED. It is the same bytes in every repository and holds no
# value belonging to any one of them, and none belonging to any machine. Every
# setting is a NAME read from the environment the host side handed in.
#
# WHAT CHANGED, AND WHY (24 September 2026, stage 4d of the containerisation
# rollout gate). Until now this script copied the factory's own code out of
# read-only mounts of five checkouts on the machine outside, built a virtual
# environment inside the sandbox from them, installed five packages into it and
# ran the two services out of that. None of those five checkouts exists on a
# clean machine, so the factory could not be brought up anywhere else, and what
# ran inside the sandbox was whatever those checkouts happened to be at rather
# than a tested release. Rich, 23 September: *"Why are we still using systemd
# after I asked for containerisation to allow easy deployment both locally and
# to the cloud?"*
#
# So: **the factory inside a sandbox now runs from the release image and
# nothing else.** The sandbox has its own Docker engine. The release image is
# already in it — pulled at its pinned digest where the sandbox can pull, or
# saved on the machine that has it and loaded in (forge/deploy/estate/
# hand-release-image-to-sandbox.sh) — and this script checks it is the image it
# was told to expect before it runs anything from it. There is no source-clone
# fallback and no virtual environment: a clone at the pinned commit is not the
# tested image, and the whole point of the gate is that the tested image is what
# runs, everywhere. See section 5 of
# ai-transition/docs/factory-containerisation-design-pass-2026-09-23.md,
# "How the pinned copy of the factory reaches the sandbox".
#
# WHAT IT DOES, IN ORDER:
#   1. Reads its settings from the sandbox's own environment — names only; it
#      never reads anyone's shell, home directory or settings file.
#   2. TURNS THE TAG INTO AN IMAGE ONCE, AND NEVER USES THE TAG AGAIN. It asks
#      the sandbox's own engine which image the name FORGE_IMAGE stands for,
#      and from that moment on every question and every start is about THAT
#      IMAGE, by the id this engine holds it under — the identity document,
#      both release labels, both containers and every repair the supervisor
#      makes later. It asks what that image IS — the platform it was built for,
#      the filesystem it is made of and the runtime configuration it carries —
#      hashes that one document, and refuses, by name, unless the hash is the
#      one the machine that handed the image over recorded. Where the release
#      version and the manifest hash are named too, their labels on the image
#      must match as well. A tag is a name that can be moved onto another image
#      between one question and the next; an id cannot, and an id this engine
#      no longer holds is a refusal and never a second look at the name. A
#      missing or different image is a refusal with a plain sentence, never a
#      fetch of anything.
#   3. MAKES THE FOLDERS THE TWO CONTAINERS SHARE, in the sandbox's own
#      filesystem, and refuses by name if one cannot be made (see the table
#      below).
#   4. Starts the deploy helper and the build runner as TWO CONTAINERS from
#      that one image, each with its own start command, the project's own clone
#      bound read-write at the path it already lives at, the shared folders
#      bound into BOTH at the same path, and the factory's settings passed in
#      BY NAME. Both containers share the sandbox's own network, so the two
#      ports the host side expects are listened on directly, on every
#      interface in here, and the sandbox's own publish rule forwards them out
#      as it already does.
#   5. Supervises them: one supervisor (a lock, so a second start refuses with
#      exit 4), and a container that dies is started again after a short pause.
#   6. `stop` ends the supervisor it can prove is this script's, then stops and
#      removes both containers, and exits 0 only when it has SEEN that both are
#      really gone. That is what the host side's stop requires: out there the
#      client is ended, which ends NOTHING in here, so the stop word is the
#      only thing that does.
#
# WHAT IT EXITS WITH. 0 after a clean stop, or after a warm-up that only
# checked the image. 2 when it refused at the door — no image named, an image
# it cannot vouch for, no Docker client, a shared folder it cannot make, no
# settings file named or one that is not there, a borrowed git objects folder that
# is not there, no git identity declared for the project, an unknown word. 4 when a supervisor of this checkout is ALREADY running in
# this sandbox and this start was therefore refused: nothing was started, and
# the non-zero status is there so anything reading a status rather than the
# words sees a refusal and not a success. 1 when the containers would not go.
# 5 when the stop COULD NOT BE ESTABLISHED — this sandbox's engine would not
# answer, or the supervisor would not exit — which is not the same as a stop
# that failed and is very much not the same as a stop that worked; either way
# the work in here may still be running, the supervisor record is LEFT WHERE IT
# IS so the next stop can pick up from it, and the host side (which starts
# nothing on top of a stop that did not work) is told so plainly.
#
# THE FOLDERS THE TWO CONTAINERS SHARE, AND WHY EACH ONE IS OR IS NOT ONE
# (24 September 2026, stage 4e, from the stage 4d reviewer's first two
# findings). A container is thrown away and made again by the supervisor here
# whenever it dies, so ANYTHING the two containers must both see, or that must
# outlive one container, has to be a folder of the SANDBOX's own filesystem
# bound into both at the same path. Anything else is container-local and dies
# with the container, which for some things is exactly right. Every path Forge
# writes that a later stage of a build reads, and the decision for each:
#
#   the project's own clone, and everything a build writes under it — the
#   build's branch, a build's inner worktrees (.guardkit/worktrees/<task or
#   feature id>), the conductor's own per-build tree (.forge/worktrees/<build
#   id>, cut by src/forge/cli/_conductor_worktree.py and acted on afterwards
#   by the deploy helper), a fix journey's gate evidence (qa/gates/evidence)
#       SHARED MOUNT, read-write, at the path the clone already lives at. It
#       was the only one before this stage. BOTH worktree folders named above
#       are INSIDE the clone, so that one mount already carries both and the
#       answer for them was right before this line was written — the second
#       name is here because a list that names one and not the other reads as
#       though the other were somewhere else (the stage 4e reviewer asked for
#       it, 24 September 2026).
#
#   the per-build git worktrees, FORGE_AUTOBUILD_WORKTREE_BASE
#       SHARED MOUNT. The build runner materialises <base>/<build id> as a
#       worktree of the branch being built, and the deploy helper inspects and
#       retires that same path on the same build's later stages. Two
#       containers, one folder — and the supervisor's own repair (throw the
#       container away, make another from the image) would otherwise delete a
#       running build's working copy. Unset, the factory's own default is a
#       folder inside the container, so this script names one in the sandbox
#       rather than hand a container-local path to two containers.
#
#   the receipts root, FORGE_RECEIPTS_DIR (or SANDBOX_RECEIPTS_PATH, which is
#   what the project's profile calls the same folder)
#       SHARED MOUNT. Receipts are a build's durable record: written by the
#       runner while it works, read afterwards from outside both containers
#       through the sandbox's own path. They must outlive a container, and the
#       factory's own default puts them inside one.
#       AND WHERE NOTHING NAMES IT, READ THIS (stage 4e review, 24 September
#       2026). With no setting, this script uses a folder of its own state in
#       the sandbox. That survives a container being replaced, which is all
#       this stage was about — but it is a path NOTHING OUTSIDE the sandbox
#       knows, so a project whose receipts are read from outside (through the
#       folder its own deploy profile calls receipts_path) has to name that
#       folder here, in that project's own .env, as SANDBOX_RECEIPTS_PATH.
#       Nothing does it for you, and the start log says so when it falls back.
#
#   the deploy helper's executor notes, FORGE_DEPLOY_NOTES_DIR
#       SHARED MOUNT (stage 4f, 24 September 2026, the stage 4d reviewer's
#       fourth item). The deploy helper writes one note per deployment target
#       before it runs anything: the target, the build, the deployment counter
#       it was granted, the process group it started and when. A note is what
#       stops a helper that came back finding an empty slot while the deploy
#       command it forgot about is still running. The factory's own default
#       for them is a folder inside the container (see
#       src/forge/deploy_sidecar/service.py, DEPLOY_NOTES_DEFAULT), and a
#       container in here is thrown away and made again by the supervisor
#       below — so without this the notes go with it and the next helper
#       starts blind. The folder is made in the sandbox, handed to both
#       containers by name and bound into both at the same path; the helper is
#       its only writer, and the runner is given the same folder rather than
#       the NAME with nothing under it, which is the one outcome this table
#       exists to prevent.
#
#   the build runner's launch declaration (its graph config, written below)
#       THE SANDBOX'S OWN FILESYSTEM, bound read-only into the runner alone.
#       Written fresh at every start, so it can never drift from this file.
#
#   the factory's settings file, FORGE_CONFIG_PATH
#       SHARED MOUNT, READ-ONLY, at the path the setting names (1 October
#       2026, 2 October 2026, found on the live day). Until then this script handed
#       both containers the NAME and never the FILE: the deploy helper was told
#       to read its settings from a path that existed in the sandbox and not in
#       its container, so it could not resolve the project it was asked about
#       (it finds a repository through planning.target_repo_paths in that
#       file). A sandbox that names a settings file now has that very file in
#       both containers, at the same path, read-only — neither service writes
#       its settings, and a container that could would be changing what the
#       next one reads. UNSET is a refusal too (the independent check of the
#       first 2 October 2026 template): with no settings file the helper cannot
#       find the project it is asked about at all, so a sandbox started
#       without one only fails later and less clearly. Set and missing, or set
#       and unreadable, is a refusal naming the setting: a name with nothing
#       under it is the outcome this table exists to prevent. WHERE THE FILE
#       COMES FROM: the project's setup puts it in the sandbox, as a file whose
#       repository paths are the paths INSIDE the sandbox (the coordinator's
#       own settings name its own paths, which are not these), and names it in
#       FORGE_CONFIG_PATH. deploy/estate/rollout-sandbox refuses to install
#       this script into a sandbox that does not have it. This script only
#       checks it is there and shares it.
#
#   the git objects the project's clone BORROWS (.git/objects/info/alternates)
#       SHARED MOUNT, READ-ONLY, at the path the alternates file names (1
#       October 2026, 2 October 2026, found on the live day). A sandbox made with
#       `sbx create --clone` does not copy the project's history: its clone
#       borrows every object from the checkout the sandbox was made from,
#       which sbx mounts read-only at /run/sandbox/source, and says so in one
#       line of .git/objects/info/alternates. The clone is bound into both
#       containers; the folder it borrows from was not, so inside them every
#       git command that needed an old object failed with "unable to normalize
#       alternate object path". So the folders that file names (and any they
#       name in turn, as far as git itself follows) are bound read-only into
#       both, at the same path, before anything starts; a borrowed folder that
#       is not in this sandbox is a refusal, because git is already broken in
#       here without it.
#       WHY A MOUNT AND NOT A SELF-CONTAINED CLONE. The other cure — copy every
#       borrowed object into the clone (`git repack -a -d`, as was done by hand
#       on 1 October) — changes the project's repository, which this script
#       never does; it copies the project's whole history onto a sandbox disk
#       that is already the tightest thing in here; and it is one-way. The
#       mount changes nothing, costs nothing, is read-only (git never writes to
#       a store it borrows from), and leaves the clone exactly as sbx made it.
#       A clone that is already self-contained has no alternates file, and
#       then nothing is bound.
#
#   the git identity a build commits as (written below, from GIT_AUTHOR_NAME,
#   GIT_AUTHOR_EMAIL and, when they differ, GIT_COMMITTER_NAME and
#   GIT_COMMITTER_EMAIL)
#       THE SANDBOX'S OWN FILESYSTEM, bound read-only into BOTH containers as
#       their git's SYSTEM settings file, /etc/gitconfig (1 October 2026,
#       2 October 2026, found on the live day). The build's first checkpoint
#       commit failed inside the runner with "Author identity unknown ...
#       unable to auto-detect email address (got 'forge@<container>.(none)')",
#       although the four GIT_ names had been handed in. They never reached
#       git: the runner launches the build system with a short named list of
#       settings (forge/launch_environment.py, LAUNCH_SETTINGS), no GIT_ name
#       is on it, and everything the build system runs git with inherits that
#       list. So the identity is put where git looks whatever its environment
#       says:
#         - NOT a GIT_ setting, nor GIT_CONFIG_GLOBAL — those are settings, and
#           the named list drops them exactly as it dropped these;
#         - NOT ~/.gitconfig — HOME inside a container is whatever the image
#           says the container's user's home is, and a user the image does not
#           know (SANDBOX_CONTAINER_USER can name any) gets / instead;
#         - /etc/gitconfig, which git reads for every user, from every folder,
#           under any environment the factory launches with (only
#           GIT_CONFIG_NOSYSTEM switches it off, and nothing here sets it).
#           The release image ships no file there (checked on 2026.09.28-2),
#           so this replaces nothing; an image that one day ships one would
#           have it covered by this, and this note is where to look.
#       The identity is the PROJECT's: the names above, as the host side hands
#       them in from the project's own settings. Never this sandbox's or the
#       machine's own git settings, which say who set the machine up, not who
#       the project's builds commit as. None declared is a refusal: a build
#       that cannot commit fails an hour in, and the identity a container
#       would make up for itself is not anybody's. Written fresh at every
#       start, so it can never drift from the settings it came from.
#
#   this script's lock and process record
#       NEITHER. They belong to the bootstrap, which is not in a container at
#       all, and nothing in a container reads them.
#
#   planning worktrees (forge-planning-worktrees under the temporary folder)
#       CONTAINER-LOCAL, and right to be. One planning operation makes one and
#       removes it again before it returns; no later stage reads it.
#
#   the coordinator's record (FORGE_DB_PATH, ~/.forge/forge.db)
#       NEITHER, and never: it stays with the coordinator, out on the machine,
#       and nothing in this sandbox opens it (rule 72).
#
#   the coordinator's evidence folder (/var/lib/forge-evidence)
#       NOT HERE AT ALL. That is where the coordinator's own container, out on
#       the machine, sees the machine's receipts folder (bound from
#       FORGE_RECEIPTS_HOST_DIR since 3 October 2026), and it is what
#       FORGE_RECEIPTS_DIR names there. Inside a sandbox the receipts root
#       above is that folder.
#
# WHAT IT NEVER DOES. It never mounts a checkout of the factory's code, makes a
# virtual environment, installs a package or fetches source. It never opens the
# coordinator's record (rule 72: the record stays with the coordinator and the
# coordinator is its only writer) — FORGE_DB_PATH is never handed to either
# container, even if a mount or a setting carried it. It never prints a
# setting's value, only whether the setting is there. It names no language, no
# test runner, no package manager and no project's layout: the factory is
# agnostic, and a project's own toolchain is the project's business.
#
# SETTINGS, all read from the sandbox's environment. The host-side service
# forwards the NAMES the project's own .env lists (SANDBOX_ENV_NAMES); what is
# not set arrives unset and is reported as unset.
#
#   REQUIRED — the image, and proof it is the right one:
#     FORGE_IMAGE            the release image, by the tag it has IN HERE. The
#                            tag is used ONCE, to find the image; nothing is
#                            ever started from it (see below)
#     FORGE_IMAGE_IDENTITY   the sha256 of that image's IDENTITY DOCUMENT, as
#                            the machine that handed the image over recorded
#                            it. This script builds the same document from the
#                            image in this sandbox and compares the two
#
#   WHAT THE IDENTITY DOCUMENT IS, AND WHY THE LAYER LIST WAS NOT ENOUGH (24
#   September 2026, stage 4f, the stage 4d reviewer's third finding). An image
#   is three things, and the OCI image configuration specification keeps them
#   apart on purpose: THE PLATFORM it was built for, THE FILESYSTEM it is made
#   of (its layer list), and THE RUNTIME CONFIGURATION it carries — the
#   environment, the entry point, the command, the user, the working directory,
#   the labels, the ports, the volumes and the stop signal. Stage 4d compared
#   the layer list alone, so an image with the very same filesystem and the
#   very same release labels, but an environment value changed after the review,
#   was accepted as the reviewed image. It is not: what a container does is
#   mostly its configuration.
#
#   So what is compared is ALL THREE, as one document. Each side asks its own
#   engine for those fields, in one fixed order, and hashes the result:
#
#       docker image inspect --format "<the document below>" <the image>
#           | sha256sum
#
#   AND THE FIELDS ARE WRITTEN DOWN UNAMBIGUOUSLY (25 September 2026, stage 4g,
#   the stage 4f reviewer's second finding). The first version of the document
#   wrote each value out raw, one per line, so a value with a newline in it read
#   as two values and two values read as one value with a newline in it. The
#   reviewer built an image whose single environment variable contained a
#   newline, and an image with two ordinary variables, and both rendered the
#   same two lines and hashed the same. Version 2 writes the fields as one line
#   of JSON through the engine's own encoder: a newline inside a value comes out
#   as the two characters \ and r or \ and n, an array keeps its brackets, and
#   nothing in a value can any longer look like the end of it. The long note
#   beside IMAGE_IDENTITY_DOCUMENT_FORMAT below says what that relies on.
#
#   WHY THAT IS PORTABLE. The two engines do not agree on what an image's "id"
#   IS: this machine's engine keeps images the old way and reports the digest of
#   the image's CONFIG, a sandbox's engine keeps them the containerd way and
#   reports the digest of the image's MANIFEST. Ask each for "the id" and the
#   same bytes come back under two names — they did, first time, on 24
#   September. But the fields above are not the engine's opinion of the image;
#   they are the image's own OCI configuration and its rootfs, which travel
#   with it, and both engines report them identically because they are reading
#   the same object. Same image, same document, same hash, on either engine.
#
#   WHY IT IS IMMUTABLE. Every line of the document is content, not a pointer:
#   there is no tag, no repository, no id, no date and nothing of any machine in
#   it. Change a layer, an environment value, the entry point, the user, a label
#   or the platform and the hash changes; and nothing anyone can do to a
#   REGISTRY or to a tag can change what this hash covers, because a tag is not
#   in it. An image cannot be edited in place either: changing any of this
#   produces a new image, which is exactly what the new hash says.
#
#   WHAT IS DELIBERATELY LEFT OUT. The architecture VARIANT (the two image
#   stores do not fill it in the same way — one says "v8" where the other says
#   nothing — and a build for another platform has different layers anyway, so
#   the platform is pinned regardless); and everything the engine says ABOUT the
#   image rather than reads FROM it: its id, its repository tags and digests,
#   when it was created, its history and its size. A health check is not part of
#   the OCI configuration and both containers here are started with none.
#
#   THE SAME DOCUMENT IS BUILT ON THE OTHER SIDE, by the script that hands the
#   image in (forge/deploy/estate/hand-release-image-to-sandbox.sh), which
#   prints the hash to put in the machine's env file — and by the same script's
#   already-present path, which makes every one of these checks before it says
#   there is nothing to carry. Where the estate pulls from a registry instead,
#   nothing here changes.
#
#   REQUIRED — the sandbox's own settings file (2 October 2026, 1 October 2026):
#     FORGE_CONFIG_PATH      a file IN this sandbox, generated at install time,
#                            whose repository paths are this sandbox's own.
#                            Shared read-only with both containers; unset,
#                            missing or unreadable is a refusal
#
#   REQUIRED — the project's git identity (2 October 2026, 1 October 2026):
#     GIT_AUTHOR_NAME, GIT_AUTHOR_EMAIL
#                            who the project's builds commit as. Written into
#                            the file both containers' git reads as its system
#                            settings (see the table above for why it is a
#                            file and not a setting). Not handed in is a
#                            refusal: this sandbox's own git identity is never
#                            used in its place
#     GIT_COMMITTER_NAME, GIT_COMMITTER_EMAIL
#                            optional; the author when not named
#
#   CHECKED WHEN SET (and recommended):
#     FORGE_RELEASE_VERSION  must equal the image's com.guardkit.release.version
#     FORGE_RELEASE_MANIFEST_SHA256
#                            must equal com.guardkit.release.manifest.sha256
#
#   THE TWO SERVICES:
#     SANDBOX_RUNNER_BIND    the address both services listen on INSIDE the
#                            sandbox (default 0.0.0.0 — the sandbox's own
#                            publish rule is what limits who can reach them).
#                            Both share the sandbox's own network since
#                            2 October 2026, so each listens there directly
#     SANDBOX_SIDECAR_PORT   the helper's port inside the sandbox (8125)
#     SANDBOX_RUNNER_PORT    the runner's port inside the sandbox (8124)
#     SANDBOX_RUNNER_RESTART_SECONDS
#                            the pause before a container that died is started
#                            again (default 5)
#     SANDBOX_RUNNER_SETTLE_SECONDS
#                            how long a newly started service is given to
#                            answer as itself on its own port (the helper's
#                            /healthz, the runner's /ok) before it is said not
#                            to be up (default 60, an upper bound); one that
#                            died, or that is running while something else has
#                            its port, is named with its last lines
#     SANDBOX_RUNNER_STOP_PATIENCE_SECONDS
#                            how long a stop waits for the supervisor it
#                            signalled to go before it calls it stuck (default
#                            30). A supervisor removes both containers on its
#                            way out and each removal may take the ten seconds
#                            Docker gives a container, so twenty seconds of
#                            that is an ordinary shutdown, not a fault
#     SANDBOX_CONTAINER_PREFIX
#                            what the two containers are called in here
#                            (default forge-sandbox → -helper and -runner)
#     SANDBOX_CONTAINER_USER the user the two containers run as, as uid:gid
#                            (default: whoever runs this script, so the
#                            project's own files keep their owner)
#     SANDBOX_RECEIPTS_PATH  the receipts root inside the sandbox, which is
#                            what a project's profile calls this folder. It is
#                            MADE here if it is not there, bound read-write
#                            into BOTH containers at the same path, and handed
#                            to them as FORGE_RECEIPTS_DIR unless that is set
#                            already. A folder that cannot be made is a refusal
#                            naming the setting, never a name handed in with
#                            nothing bound under it
#     FORGE_RECEIPTS_DIR     the same folder said the factory's own way. Set,
#                            it wins over SANDBOX_RECEIPTS_PATH; unset, this
#                            script names a folder in the sandbox's own state
#                            rather than let receipts land inside a container
#                            and die with it — a folder that outlives a
#                            container but that nothing OUTSIDE this sandbox
#                            is looking at, so a project read from outside
#                            must name its own (see the receipts root above)
#     FORGE_AUTOBUILD_WORKTREE_BASE
#                            where a build's per-build worktrees are cut. Made
#                            here, bound read-write into BOTH containers at the
#                            same path, and refused by name if it cannot be
#                            made — the runner writes them and the helper reads
#                            and retires them, so one folder has to be both
#                            containers' folder. Unset, this script names one
#                            in the sandbox's own state, because the factory's
#                            own default is a folder inside the container and
#                            the supervisor throws containers away
#     FORGE_DEPLOY_NOTES_DIR
#                            where the deploy helper writes its executor notes
#                            — one per deployment target, saying what it is
#                            running and under which counter. Made here, bound
#                            read-write into both containers at the same path,
#                            handed to them by name, and refused by name if it
#                            cannot be made. Unset, this script names one in the
#                            sandbox's own state: the factory's own default is a
#                            folder inside the container, and a helper that is
#                            thrown away and made again would come back with no
#                            note of a deploy command that is still running
#     SANDBOX_DOCKER         the Docker client in here (default docker)
#     SANDBOX_DOCKER_SOCKET  THE SANDBOX'S OWN engine socket (default
#                            /var/run/docker.sock), bound into BOTH containers:
#                            the helper so a project's own deploy can run in
#                            here, which is what the helper is for, and (since
#                            2 October 2026, 1 October 2026) the runner so a
#                            project's own tests can start the services they
#                            need. Each is also given the GROUP that owns that
#                            socket in this sandbox, because a bound socket a
#                            container's user cannot open is no socket at all.
#                            Nothing of the machine outside is ever bound in.
#                            Why the runner has it, and what that gives away,
#                            is written beside the_engine_socket_for below
#     SANDBOX_CONTAINER_ENV_NAMES
#                            extra setting names, space or comma separated, to
#                            hand to both containers on top of the factory's
#                            own list below. A project whose services need a
#                            setting of their own names it here, in its own
#                            .env, and nothing in this file changes
#     SANDBOX_RUNNER_BOOTSTRAP_ONLY
#                            set to 1 to check the image and stop without
#                            starting anything — a warm-up, and what the tests
#                            drive
#
#   The factory's own settings, handed to both containers BY NAME (never by
#   value): FORGE_TARGET_OWNER_URL — where the coordinator's read-only answer
#   is, which the helper asks what commit a build was recorded as starting from
#   and who holds a deployment target; unset, it cannot ask, and refuses a
#   request naming a commit rather than believing it. FACTORY_GATEWAY_ADDRESS —
#   the one machine address every route across the sandbox boundary goes
#   through. And the rest of the list below.
#
#   NO FACTORY KEY IS HANDED IN (14 October 2026). Nothing on that list is a
#   credential: model calls go through the model door on the gateway, which
#   adds the key itself, and memory goes through the memory door, which needs
#   none. This script refuses to start, by name and never by value, if it is
#   asked to hand in anything that looks like one (see "nothing
#   credential-shaped crosses in" below).
#
# SAFETY. In the build lane this script is proven against a stand-in `docker`
# program on PATH that records every call and answers as told; no sandbox,
# image, container or service of the estate is touched by any test.
set -euo pipefail

# --- anchor to the repository root ------------------------------------------
# Inside the sandbox the factory's clone of the repository sits at the same
# path as the checkout on the host, and this file sits in its deploy/ folder.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

log() { printf '[sandbox-runner.sh] %s\n' "$*"; }

# --- step 1: the settings ---------------------------------------------------
DOCKER="${SANDBOX_DOCKER:-docker}"
IMAGE="${FORGE_IMAGE:-}"
EXPECTED_IDENTITY="${FORGE_IMAGE_IDENTITY:-}"
EXPECTED_VERSION="${FORGE_RELEASE_VERSION:-}"
EXPECTED_MANIFEST="${FORGE_RELEASE_MANIFEST_SHA256:-}"
BIND="${SANDBOX_RUNNER_BIND:-0.0.0.0}"
SIDECAR_PORT="${SANDBOX_SIDECAR_PORT:-8125}"
RUNNER_PORT="${SANDBOX_RUNNER_PORT:-8124}"
RESTART_SECONDS="${SANDBOX_RUNNER_RESTART_SECONDS:-5}"
# HOW LONG A STOP WAITS FOR THE SUPERVISOR IT SIGNALLED, and why it is this
# long (found by running it in a sandbox, 24 September 2026). The supervisor's
# own ending is not instant: it removes both containers on its way out, and
# `docker stop` gives a container ten seconds to go before it insists. Two
# containers is therefore twenty seconds of perfectly ordinary shutdown, and a
# stop that gave up at ten would call a supervisor that was doing exactly as it
# was told one that would not go — and the host side, which starts nothing on
# top of a stop that failed, would leave a project's factory down over it. Keep
# this comfortably below the host side's own stop timeout
# (SANDBOX_STOP_TIMEOUT_SECONDS out there, 45 seconds by default).
STOP_PATIENCE_SECONDS="${SANDBOX_RUNNER_STOP_PATIENCE_SECONDS:-30}"
# HOW LONG A NEWLY STARTED SERVICE IS GIVEN TO ANSWER AS ITSELF before it is
# called not up (2 October 2026, after the re-check of the network change). It is
# an upper bound: the wait ends the moment the service answers. Sixty seconds
# is well over both services' start-up on a sandbox (a few seconds each).
# The bound is WALL-CLOCK time, every probe included (Codex round 2: the first
# version counted only its one-second pauses, so a port that took connections
# and never answered stretched sixty seconds to about four minutes). The wait
# can overrun it only by the one question to this sandbox's engine that may
# already be under way when the time runs out.
SETTLE_SECONDS="${SANDBOX_RUNNER_SETTLE_SECONDS:-60}"
#: How much of a dead container's own output is printed before it is removed.
LAST_WORDS_LINES=20
PREFIX="${SANDBOX_CONTAINER_PREFIX:-forge-sandbox}"
HELPER_NAME="${PREFIX}-helper"
RUNNER_NAME="${PREFIX}-runner"
DOCKER_SOCKET="${SANDBOX_DOCKER_SOCKET:-/var/run/docker.sock}"
EXTRA_ENV_NAMES="${SANDBOX_CONTAINER_ENV_NAMES:-}"

# The process record and the lock belong to this exact checkout, so a sandbox
# holding two of them cannot confuse one for the other.
SCRIPT_PATH="${SCRIPT_DIR}/$(basename "${BASH_SOURCE[0]}")"
STATE_ROOT="${HOME}/.forge-runner/$(printf '%s' "${REPO_ROOT}" | sha256sum | cut -d' ' -f1)"
PID_FILE="${STATE_ROOT}/supervisor"

# THE IDENTITY DOCUMENT: what this script asks the engine an image IS. The long
# version is at the top of this file. Short version: the platform, the
# filesystem's layer list and the whole of the runtime configuration — the
# image's own OCI configuration, which both kinds of engine report identically,
# and none of it a name, a pointer or a date. Hashed, it is what is compared
# with FORGE_IMAGE_IDENTITY.
#
# VERSION 2, AND WHY VERSION 1 HAD TO GO (stage 4g, 25 September 2026, the
# stage 4f reviewer's second finding). Version 1 wrote each value out raw, one
# per line, with nothing marking where a value ended and the next one began. So
# these two environments — which are not the same environment —
#
#     ["MODE=reviewed\nenv FEATURE=off"]      one variable, with a newline in it
#     ["MODE=reviewed", "FEATURE=off"]        two variables
#
# both came out as the two lines `env MODE=reviewed` and `env FEATURE=off`, and
# hashed the same. The reviewer built both images and watched the second one
# accepted as the first. That was an ambiguous way of writing the fields down,
# not a broken hash.
#
# So the whole of the document below the header line is ONE LINE OF JSON, built
# by the engine's own JSON encoder ({{json}}), which escapes every newline,
# carriage return and tab inside a value and keeps the brackets round an array.
# A value can no longer look like the end of itself. What this relies on, and
# nothing else: that encoder writes a map's keys in key order (so the labels,
# the ports and the volumes come out in a fixed order), and it writes control
# characters as escapes (so the rendered document holds no literal control
# character of its own except the one newline after the header line — which is
# what makes stripping the carriage returns a transport adds safe, and it is
# only ever the ones at the ends of lines that are stripped).
#
# The `{{if}}` round each list and map is there because the two engines differ
# on nothing-at-all: one answers `null` for an image with no entry point and
# the other `[]`, and those are the same image. Empty is written `[]` and `{}`
# either way. Nothing else is normalised: string contents cross exactly as the
# image holds them.
IMAGE_IDENTITY_DOCUMENT_FORMAT='forge-image-identity/2
{"architecture":{{json .Architecture}},"os":{{json .Os}},"layers":{{if .RootFS.Layers}}{{json .RootFS.Layers}}{{else}}[]{{end}},"env":{{if .Config.Env}}{{json .Config.Env}}{{else}}[]{{end}},"entrypoint":{{if .Config.Entrypoint}}{{json .Config.Entrypoint}}{{else}}[]{{end}},"cmd":{{if .Config.Cmd}}{{json .Config.Cmd}}{{else}}[]{{end}},"user":{{json .Config.User}},"workdir":{{json .Config.WorkingDir}},"labels":{{if .Config.Labels}}{{json .Config.Labels}}{{else}}{}{{end}},"ports":{{if .Config.ExposedPorts}}{{json .Config.ExposedPorts}}{{else}}{}{{end}},"volumes":{{if .Config.Volumes}}{{json .Config.Volumes}}{{else}}{}{{end}},"stopsignal":{{json .Config.StopSignal}}}'

#: The first line of a whole identity document, and the only part of it that is
#: fixed text. Both this script and the script that hands the image in refuse
#: an answer that does not begin with it: a hash of half a document compares
#: perfectly well against another hash of half a document.
IDENTITY_DOCUMENT_HEADER='forge-image-identity/2'

# CARRIAGE RETURNS ARE LINE ENDINGS HERE, NEVER PART OF A VALUE (stage 4g).
# An answer that came through a sandbox client can arrive with CRLF line
# endings. Version 1 deleted every carriage return in the answer, which also
# deleted real ones out of the middle of configuration values — the reviewer's
# point. In version 2 a real carriage return inside a value is written by the
# JSON encoder as the two characters \ and r, so the only carriage returns that
# can be in the rendered document are the ones transport put at the ends of
# lines. Those, and only those, are what this takes out.
only_the_line_endings() {
  local text="$1"
  text="${text//$'\r'$'\n'/$'\n'}"
  printf '%s' "${text%$'\r'}"
}

# THE BUILD RUNNER'S GRAPH DECLARATION, and why it is written here. The runner
# is `langgraph dev`, and that wants a config FILE naming the graph to serve.
# In the repository that file is forge.langgraph.json and it says `"." ` — the
# checkout it sits in. There is no checkout in the release image and there is
# not going to be one: the factory's code is INSTALLED in the image, so the
# graph is named by its module path instead. The file is written into this
# script's own state folder inside the sandbox and bound into the runner
# read-only. It holds no path and no value belonging to any machine, and no
# project's anything: it is the factory's own launch declaration, four lines
# long, and it is here so that the runner needs nothing of the outside world.
RUNNER_GRAPH_CONFIG='{
    "dependencies": ["forge"],
    "graphs": {
        "autobuild_runner": "forge.subagents.autobuild_runner:graph"
    }
}'
RUNNER_CONFIG_FILE="${STATE_ROOT}/langgraph.json"
RUNNER_CONFIG_IN_CONTAINER="/opt/forge/runner/langgraph.json"

# THE FACTORY'S OWN SETTING NAMES, handed to both containers by name. Nothing
# here belongs to a target project: a project that needs a setting of its own
# names it in SANDBOX_CONTAINER_ENV_NAMES, in its own .env.
FACTORY_ENV_NAMES=(
  FORGE_TARGET_OWNER_URL
  FORGE_CONFIG_PATH
  FORGE_RECEIPTS_DIR
  # Both containers are told where the per-build worktrees are, because both
  # of them work on them: the runner cuts them, the helper inspects and
  # retires them. Before stage 4e this name reached the bootstrap and stopped
  # here, so the two containers each used the factory's own default — a folder
  # inside themselves, and a different one each.
  FORGE_AUTOBUILD_WORKTREE_BASE
  # The deploy helper's executor notes. Named here AND bound as a folder of
  # this sandbox below (stage 4f): a helper that is replaced must come back to
  # the notes it wrote, or it cannot tell an old deploy command that is still
  # running from an empty slot.
  FORGE_DEPLOY_NOTES_DIR
  FACTORY_GATEWAY_ADDRESS
  FORGE_GUARDKIT_PATH
  GUARDKIT_HARNESS
  # HOW LONG ONE ATTEMPT AT A TASK, AND ONE TASK, MAY TAKE (3 October 2026).
  # The machine's settings have set both since 18 September, and the host side
  # hands both into this sandbox, but this list left them out — so from the
  # move to containers on 1 October every build ran on the build system's own
  # defaults (1,200 and 3,000 seconds) instead. The runner's own supervision
  # reads the second one too, so the two stay in step. They are the build
  # system's own settings, not a project's, so they belong on this list rather
  # than in a project's SANDBOX_CONTAINER_ENV_NAMES.
  GUARDKIT_SDK_TIMEOUT
  GUARDKIT_AUTOBUILD_TASK_TIMEOUT_FLOOR
  # HOW MUCH RUNS AT ONCE (3 October 2026, concurrent builds). The first three
  # are the build system's own: how many of one build's tasks run at once,
  # whether tasks touching one area wait for each other, and the builder's
  # model window and reply limit (guardkitfactory's JSON, read for the builder
  # only). Unset keeps the build system's defaults. The last is the factory's:
  # how many builds the runner serves at once (see start_runner). All four
  # are the factory's settings, not a project's.
  GUARDKIT_MAX_PARALLEL_TASKS
  GUARDKIT_WAVE_SAME_AREA
  GUARDKIT_PLAYER_MODEL_LIMITS
  FORGE_MAX_CONCURRENT_BUILDS
  # FREE SPACE FOR CONCURRENT BUILDS (4 October 2026): the floor that must
  # stay free after a build starts, and the small amount each running build
  # reserves (default one gibibyte). The factory's settings, not a project's.
  FORGE_AUTOBUILD_MIN_AVAILABLE_BYTES
  FORGE_AUTOBUILD_PER_BUILD_RESERVE_BYTES
  # THE MODEL THE PLAN'S STAMP CHECK ASKS (5 October 2026). The helper runs
  # the build system's stamp check at the end of planning; it reads these.
  # Left off, the check asked the build system's built-in default, a retired
  # model whose load ran the machine's GPU out of memory. The build system's
  # settings, not a project's, so they belong here rather than in a project's
  # SANDBOX_CONTAINER_ENV_NAMES.
  # GUARDKIT_STAMP_MODEL_URL IS NOT HANDED IN (14 October 2026). The check
  # prefers it over OPENAI_BASE_URL, so a value left pointing at the model
  # router itself would go round the model door. Without it the check uses
  # OPENAI_BASE_URL, the one model address in here, which is the door.
  # The token count's name contains TOKEN, so it is the one name the refusal
  # below excuses, and only while its value is a plain number.
  GUARDKIT_STAMP_MODEL
  GUARDKIT_STAMP_MODEL_TIMEOUT_S
  GUARDKIT_STAMP_MODEL_MAX_TOKENS
  # THE MODEL THE WHOLE-FEATURE CHECK CALLS (5 December 2026). The build
  # system hands the product's final check this model group's name with the
  # model door's address; unset, it hands the builder's own model. A name,
  # not a credential.
  GUARDKIT_FEATURE_CHECK_MODEL
  # THE QA VERIFIER'S SECOND OPINION (5 October 2026). The build system's
  # on/off switch for it and its two addresses. It only records an opinion
  # beside each Coach verdict and never stops a build. The machine side
  # already handed the two addresses into this sandbox; this list left them
  # out, so inside the runner the calls went to "localhost" and were recorded
  # absent.
  GUARDKIT_QAV_SHADOW
  GUARDKIT_QAV_SHADOW_URL
  GUARDKIT_QAV_PROBE_URL
  # THREE MORE OF THE BUILD SYSTEM'S OWN (1 November 2026). The host side
  # hands the first two into this sandbox, and the third was set in every
  # sandbox by release 2026.10.29-2, but neither this list nor Forge's launch
  # list (LAUNCH_SETTINGS) passed them on, so no build ever saw them: the
  # extra host names the local-models-only fence accepts, the keep-debugging-
  # output switch, and the build reviewer's repair-turn switch (0 is off).
  # A test now holds every GUARDKIT_ name here to the launch list.
  GUARDKIT_LOCAL_SEAT_HOSTS
  GUARDKIT_AUTOBUILD_PRESERVE_DEBUG
  GUARDKIT_REVIEW_REPAIR_TURN
  # WHICH RELEASE IMAGE THE BUILD RAN IN (13 October 2026). The identity this
  # script has just checked the running image against, above, so it names the
  # image actually in use. The build system records it beside each build;
  # this list left it out, so every build said "not set". By name only, like
  # everything here.
  FORGE_IMAGE_IDENTITY
  FORGE_SIDECAR_IN_SANDBOX
  # THE MODEL ADDRESS, and no model key (14 October 2026). OPENAI_BASE_URL is
  # the model door on the gateway, which replaces whatever key a caller sends
  # with its own. Both containers are given a fixed placeholder for the key
  # instead (start_helper and start_runner below): the model clients need
  # some value to start, and this one is the same in every release.
  OPENAI_BASE_URL
  # THE WEB DOOR (12 December 2026): web search and public pages for the
  # agents, at the gateway address. The door holds the search key; this is
  # only its address. Unset, the agents have no web tools, as before.
  FACTORY_WEB_DOOR_URL
  # THE FACTORY'S MEMORY, both directions (Codex's stage 4b sign-off, 25
  # September 2026: this list forwarded none of these, so a build inside a
  # sandbox neither read project memory nor wrote an outcome). The build
  # system defaults memory to OFF without the first.
  # SINCE 14 OCTOBER 2026 BOTH DIRECTIONS GO THROUGH THE MEMORY DOOR,
  # FLEET_MEMORY_MCP_URL, the memory service at the gateway address, which
  # needs no key. The store's address, the memory bus address and the build
  # account's bus password are no longer handed in: each carried a password,
  # and anything in these containers can be read by the code a build runs.
  # The embedding settings are plain addresses and names.
  FLEET_MEMORY_ENABLED
  FLEET_MEMORY_MCP_URL
  FLEET_MEMORY_EMBED_URL
  FLEET_MEMORY_EMBED_MODEL
  FLEET_MEMORY_EMBED_DIMS
  # THE PLANNER IMAGE (28 October 2026). The helper starts one container from
  # it for each planning step (POST /planning-step); unset, it answers that
  # the planner image is not configured. The second is passed on to that
  # container when set: it turns the plan writer's thinking on.
  FORGE_PLANNER_IMAGE
  SPECIALIST_AGENT_WRITER_THINKING
  # How many days the helper keeps each planning step's request and answer
  # under the receipts folder's planning/ (1 November 2026; unset, 14).
  FORGE_PLANNING_RECORDS_DAYS
)

# NOTHING CREDENTIAL-SHAPED CROSSES IN (14 October 2026). Every process in the
# two containers runs as one user, and both hold this sandbox's engine socket,
# so the code a build runs can read every setting either container is given:
# from another process, or with `docker inspect`. So nothing that could serve
# as a key is handed in at all, and a start that is asked to hand one in is
# refused, by the setting's NAME and never its value. The rules:
#   - a name containing one of Forge's own credential words
#     (RESERVED_CREDENTIAL_WORDS in src/forge/launch_environment.py), or DSN;
#   - a name with KEY as a whole word in it (A_SERVICE_KEY, KEY_FILE);
#   - a value that is an address with any user information in it, an address
#     whose query or fragment names a credential, or a password pair (with =
#     or :), including the same written with escapes: every percent-escape
#     is decoded, however many times over (up to five), and a value whose
#     encoding cannot be read safely is refused too.
# ONE EXACT NAME IS EXCUSED, and no pattern is: the stamp check's token count,
# whose name contains TOKEN. It may cross only as a plain number; anything
# else in it (a letter, a space, nothing at all) refuses the start too.
# A project whose own tests need a secret is a separate question; the answer
# will be a door outside the sandbox, never a value handed in.
CREDENTIAL_WORDS=(TOKEN SECRET PASSWORD PASSWD API_KEY APIKEY CREDENTIAL PRIVATE_KEY DSN)
# Words that make a name a credential only as a whole word between
# underscores: KEY in A_SERVICE_KEY, KEY_FILE or MY_KEY_ID, but not in
# KEYBOARD_LAYOUT or MONKEY_COUNT.
CREDENTIAL_WHOLE_WORDS=(KEY)
CREDENTIAL_SHAPED_BUT_ALLOWED=(GUARDKIT_STAMP_MODEL_MAX_TOKENS)
# The shapes of a value that carries a credential, matched on the value in
# lower case, and again once escapes are undone (every percent-escape,
# decoded again and again until it stops changing, JSON's \/, and a backslash
# used for a slash, as in http:\\someone@host), so an encoded copy is caught
# too:
#   an address with any user information in it, a user alone or a user and a
#   password (scheme://someone@ or scheme://someone:secret@);
#   an address whose query names a credential (?access_token=, &api_key=,
#   ;pwd=, ?auth=);
#   an address whose fragment, after #, holds user information or names a
#   credential (#access_token=);
#   a password pair anywhere, with = or : (password=, pwd: x, "passwd":).
USER_IN_AN_ADDRESS='[a-z][a-z0-9+.-]*://[^/?#[:space:]]*@'
CREDENTIAL_IN_A_QUERY='://[^?#[:space:]]*[?]([^#[:space:]]*[&;])?[^=&;#[:space:]]*(pass|pwd|token|secret|key|auth)[^=&;#[:space:]]*='
CREDENTIAL_IN_A_FRAGMENT='://[^#[:space:]]*#[^[:space:]]*(@|(pass|pwd|token|secret|key|auth)[^=&;[:space:]]*=)'
PASSWORD_PAIR="(^|[^a-z0-9])(password|passwd|pwd)[\"']?[[:space:]]*[=:]"

# A value as a reader of it would see it, put in UNESCAPED: every %XX escape
# decoded, one level a round, until a round changes nothing (at most five
# rounds), so an escape-spelt word (%74oken) and a value encoded twice are
# caught; then JSON's \/ and a backslash used for a slash turned into
# slashes; then folded to lower case. It fails, and the value is refused
# rather than judged half-read, when a % is not followed by two hex digits,
# when an escape is a NUL byte, or when the value is still encoded after
# five rounds. Used only to judge a value, never printed. The C locale makes
# it work byte by byte.
UNESCAPED=""
the_value_unescaped() {
  local LC_ALL=C value="$1" rest decoded hex char round escaped_slash='\/' backslash='\'
  UNESCAPED=""
  for round in 1 2 3 4 5 6; do
    [[ "${value}" == *%* ]] || break
    ((round <= 5)) || return 1
    rest="${value}"
    decoded=""
    while [[ "${rest}" == *%* ]]; do
      decoded+="${rest%%\%*}"
      rest="${rest#*%}"
      [[ "${rest}" =~ ^[0-9A-Fa-f]{2} ]] || return 1
      hex="${rest:0:2}"
      [[ "${hex}" != "00" ]] || return 1
      printf -v char "\\x${hex}"
      decoded+="${char}"
      rest="${rest:2}"
    done
    value="${decoded}${rest}"
  done
  value="${value//"${escaped_slash}"/\/}"
  value="${value//"${backslash}"/\/}"
  UNESCAPED="${value,,}"
}

# Prints why one named setting may not be handed in, or nothing when it may.
# Arguments: the entry, the name of the list it came from, and its position
# in that list. It reads the value only to judge it, and never prints it; an
# entry that is not a setting name is named by its list and position only,
# because its text may be a value written into the list by mistake.
why_this_setting_may_not_cross() {
  local name="$1" list="$2" position="$3" word allowed value seen
  if [[ ! "${name}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    printf 'an entry in %s is not a setting name (position %s)' "${list}" "${position}"
    return 0
  fi
  for allowed in "${CREDENTIAL_SHAPED_BUT_ALLOWED[@]}"; do
    if [[ "${name}" == "${allowed}" ]]; then
      if [[ -n "${!name+set}" && ! "${!name}" =~ ^[0-9]+$ ]]; then
        printf '%s (it may be handed in only as a plain number)' "${name}"
      fi
      return 0
    fi
  done
  for word in "${CREDENTIAL_WORDS[@]}"; do
    if [[ "${name^^}" == *"${word}"* ]]; then
      printf '%s (its name says it is a credential)' "${name}"
      return 0
    fi
  done
  for word in "${CREDENTIAL_WHOLE_WORDS[@]}"; do
    if [[ "_${name^^}_" == *"_${word}_"* ]]; then
      printf '%s (its name says it is a credential)' "${name}"
      return 0
    fi
  done
  value="${!name:-}"
  [[ -n "${value}" ]] || return 0
  if ! the_value_unescaped "${value}"; then
    printf '%s (its value is percent-encoded in a way that cannot be read safely)' "${name}"
    return 0
  fi
  for seen in "${value,,}" "${UNESCAPED}"; do
    if [[ "${seen}" =~ ${USER_IN_AN_ADDRESS} ]]; then
      printf '%s (its value is an address with a user or a password in it)' "${name}"
      return 0
    fi
    if [[ "${seen}" =~ ${CREDENTIAL_IN_A_QUERY} ]]; then
      printf '%s (its value is an address whose query carries a credential)' "${name}"
      return 0
    fi
    if [[ "${seen}" =~ ${CREDENTIAL_IN_A_FRAGMENT} ]]; then
      printf '%s (its value is an address whose fragment carries a credential)' "${name}"
      return 0
    fi
    if [[ "${seen}" =~ ${PASSWORD_PAIR} ]]; then
      printf '%s (its value carries a password pair)' "${name}"
      return 0
    fi
  done
  return 0
}

# --- the containers ---------------------------------------------------------
#
# ASKING THE ENGINE A QUESTION IT MIGHT NOT ANSWER (stage 4f, 24 September 2026,
# the stage 4d reviewer's first finding). Until this pass "is that container
# there?" turned the engine's answer into a yes or a no and threw away whether
# there had been an answer at all — so an engine that could not be reached said
# exactly what an empty engine says, and `stop` reported both containers gone
# while both were running. An unreadable engine is not an empty engine. So the
# three answers are kept apart everywhere below:
#
#   0  yes, it is there          (the engine answered, and named it)
#   1  no, it is not there       (the engine answered, and named nothing)
#   2  THE ENGINE WOULD NOT SAY  (the query itself failed)
#
# and WHY_THE_ENGINE_WOULD_NOT_SAY holds what it said, so the sentence a person
# reads names the real trouble instead of guessing at it.
WHY_THE_ENGINE_WOULD_NOT_SAY=""

ask_the_engine_about() {
  local name="$1" scope="$2" listed=""
  if [[ "${scope}" == "whatever-state" ]]; then
    if ! listed="$("${DOCKER}" ps -a --filter "name=^${name}$" --format '{{.ID}}' 2>&1)"; then
      WHY_THE_ENGINE_WOULD_NOT_SAY="${listed}"
      return 2
    fi
  else
    if ! listed="$("${DOCKER}" ps --filter "name=^${name}$" --format '{{.ID}}' 2>&1)"; then
      WHY_THE_ENGINE_WOULD_NOT_SAY="${listed}"
      return 2
    fi
  fi
  [[ -n "${listed}" ]]
}

# Is a container of this name there at all, whatever state it is in?
container_exists() {
  ask_the_engine_about "$1" whatever-state
}

# Is it running right now?
container_running() {
  ask_the_engine_about "$1" running-now
}

# Stop it and remove it. Never a failure on its own: a container that was never
# there is already in the state this asks for. An engine that would not say
# whether it is there is asked to remove it anyway — asking costs nothing, and
# the answer that matters is the confirmation afterwards, which is where a
# silent engine becomes a non-zero stop.
remove_container() {
  local name="$1" answer=0
  container_exists "${name}" || answer=$?
  if ((answer == 1)); then
    return 0
  fi
  "${DOCKER}" stop -t 10 "${name}" >/dev/null 2>&1 || true
  "${DOCKER}" rm -f "${name}" >/dev/null 2>&1 || true
}

remove_both_containers() {
  remove_container "${HELPER_NAME}"
  remove_container "${RUNNER_NAME}"
}

# Both gone, said as an exit status. This is what the host side's stop needs to
# be told the truth about, and it has the same three answers as the question it
# is built on: 0 both gone, 1 at least one still there, 2 the engine would not
# say and therefore NOBODY KNOWS.
both_containers_are_gone() {
  local name answer
  for name in "${HELPER_NAME}" "${RUNNER_NAME}"; do
    answer=0
    container_exists "${name}" || answer=$?
    if ((answer == 2)); then
      return 2
    fi
    if ((answer == 0)); then
      return 1
    fi
  done
  return 0
}

# --- whose process is that? --------------------------------------------------
# A PROCESS RECORD NAMES A NUMBER, AND NUMBERS COME ROUND AGAIN (stage 4f, 24
# September 2026, the stage 4d reviewer's second finding). A supervisor that
# died leaves its record behind; the sandbox goes on making processes; sooner or
# later something unrelated is given that number. Stage 4d signalled whatever
# the record named, and the reviewer's drive had it kill an innocent process and
# report a clean stop. The template before it did this properly and the rewrite
# dropped it; this is that check, restored, and it asks two things of the
# process before ANY signal goes anywhere near it:
#
#   IS IT THE SAME PROCESS?  Its birth time, from the system's own record of it,
#       must equal the birth time written down when the record was made. A
#       number that came round again belongs to a process born later, so this
#       tells the two apart — and nothing a later process can do to itself can
#       make it look born when the original was.
#   IS IT THIS BOOTSTRAP?    One of its arguments, resolved from its own working
#       directory, must be THIS script. A process of the right age that is not
#       running this file is not this checkout's supervisor either.
#
# Neither question reads anything of the process beyond those two public facts:
# no environment, no arguments' values, nothing of anybody's.
process_birth_time() {
  local statline
  [[ -r "/proc/$1/stat" ]] || return 1
  statline="$(cat "/proc/$1/stat")" || return 1
  # Drop the number and the name first: a process's name can hold spaces and
  # brackets, and the field after the closing bracket is a fixed list. Birth
  # time is field 22 of the whole line, which is field 20 of what is left.
  printf '%s\n' "${statline##*) }" | awk '{print $20}'
}

it_is_this_checkouts_supervisor() {
  local pid="$1" born="$2" argument
  [[ "${pid}" =~ ^[0-9]+$ && "${pid}" != "$$" ]] || return 1
  [[ -n "${born}" ]] || return 1
  [[ "$(process_birth_time "${pid}")" == "${born}" ]] || return 1
  while IFS= read -r -d '' argument; do
    [[ "${argument}" == */* ]] || continue
    if [[ "$(realpath -m "/proc/${pid}/cwd/${argument}" 2>/dev/null)" == "${SCRIPT_PATH}" ||
          "${argument}" == "${SCRIPT_PATH}" ]]; then
      return 0
    fi
  done < "/proc/${pid}/cmdline"
  return 1
}

# --- the stop word, handled before anything else ----------------------------
# The host side stops this the same way it started it, and it may be stopping
# a supervisor that is no longer there (a session that dropped, a sandbox that
# was asleep). So the stop never depends on the supervisor: it ends the
# supervisor if it can prove there is one, then ends the two containers itself,
# and reports on the CONTAINERS, which are the work.
#
# WHAT IT REFUSES TO CALL A STOP. A supervisor that was signalled and did not go
# (it would make the containers again the moment they were removed), and an
# engine that would not say whether the containers are gone. Both end 5, both
# leave the record where it is, and both say which of the two happened.
stop_everything() {
  local owner="" born="" waited=0 gone=0
  if [[ -r "${PID_FILE}" ]]; then
    read -r owner born < "${PID_FILE}" || true
    if it_is_this_checkouts_supervisor "${owner}" "${born}"; then
      log "asking the supervisor ${owner} to stop"
      kill -TERM "${owner}" 2>/dev/null || true
      while ((waited < STOP_PATIENCE_SECONDS * 10)) &&
            it_is_this_checkouts_supervisor "${owner}" "${born}"; do
        sleep 0.1
        waited=$((waited + 1))
      done
      if it_is_this_checkouts_supervisor "${owner}" "${born}"; then
        log "FATAL: the supervisor ${owner} of this checkout was asked to stop, and ${STOP_PATIENCE_SECONDS} seconds later it is still running. It makes the two containers again whenever they are gone, so removing them now would achieve nothing and reporting a stop would be untrue. The record is left where it is. Nothing may be started in this sandbox until this supervisor has gone."
        return 5
      fi
    else
      log "the supervisor record names ${owner:-nothing}, which is not a running supervisor of this checkout (a process that has gone, or its number given to something else since); nothing was signalled, and the two containers are stopped directly"
    fi
  else
    log "no supervisor record; stopping the two containers directly"
  fi

  # BEFORE removing anything: if the engine cannot be asked, nothing that
  # follows can be established either, and saying so here names the real
  # trouble rather than a container that "would not go".
  both_containers_are_gone || gone=$?
  if ((gone == 2)); then
    log "FATAL: this sandbox's own engine would not say what is running in it, so nothing here can be established: ${WHY_THE_ENGINE_WOULD_NOT_SAY}. The factory's two containers may still be running. The supervisor record is left where it is so the next stop picks up from it, and nothing may be started on top of this."
    return 5
  fi

  remove_both_containers

  gone=0
  both_containers_are_gone || gone=$?
  if ((gone == 2)); then
    log "FATAL: the factory's two containers were asked to go, and then this sandbox's own engine would not say whether they had: ${WHY_THE_ENGINE_WOULD_NOT_SAY}. A stop that cannot be seen to have worked is not a stop. The supervisor record is left where it is, and nothing may be started on top of this."
    return 5
  fi
  if ((gone == 0)); then
    rm -f "${PID_FILE}"
    log "stopped: neither ${HELPER_NAME} nor ${RUNNER_NAME} is in this sandbox's engine any more"
    return 0
  fi
  log "FATAL: the factory's containers would not go. Still in this sandbox's engine: $("${DOCKER}" ps -a --filter "name=^${HELPER_NAME}$" --filter "name=^${RUNNER_NAME}$" --format '{{.Names}} ({{.Status}})' 2>/dev/null | tr '\n' ' ')"
  return 1
}

# --- one checkout per engine -------------------------------------------------
# THE ENGINE CLAIM (13 October 2026). The start-up sweep removes every build's
# fixtures on this engine, and with the default prefix two checkouts share
# container names, so only one checkout may use the engine. Its claim is a
# container that is created and never started, under one fixed name, labelled
# with this checkout's state hash. The engine allows one container per name,
# so taking it is atomic. Both the stop and the start take or confirm it before
# they stop or remove anything. This script never removes it.
#
# IT IS MADE FROM AN EMPTY IMAGE OF ITS OWN (S1 window fixes, 18 October
# 2026). A claim made from a release image kept that image in the engine for
# good (a container pins its image), so no old release could ever be removed
# from a sandbox. The claim's image, forge-sandbox-claim:empty, holds nothing:
# it is made once in this engine by `docker import` of an empty archive (no
# pull, no network) and kept. A claim made earlier from a release image is
# still confirmed by its label, as before; to let that release image go,
# replace the claim while the sandbox is idle (remove it and create it again
# from the empty image under the same label).
ENGINE_CLAIM_NAME="forge-sandbox-engine-owner"
ENGINE_CLAIM_LABEL="forge.sandbox.engine.owner"
ENGINE_CLAIM_IMAGE="forge-sandbox-claim:empty"
CHECKOUT_HASH="${STATE_ROOT##*/}"
CLAIM_REFUSAL=""
# The claim's empty image, made only when this engine does not hold it yet.
# What the engine said when it would not make it is left in CLAIM_IMAGE_SAID.
CLAIM_IMAGE_SAID=""
make_the_claim_image() {
  CLAIM_IMAGE_SAID=""
  if "${DOCKER}" image inspect --format '{{.Id}}' "${ENGINE_CLAIM_IMAGE}" >/dev/null 2>&1; then
    return 0
  fi
  log "making the engine claim's empty image ${ENGINE_CLAIM_IMAGE} in this sandbox's engine (once; nothing is pulled)"
  CLAIM_IMAGE_SAID="$(head -c 10240 /dev/zero | "${DOCKER}" import - "${ENGINE_CLAIM_IMAGE}" 2>&1 >/dev/null)" &&
    CLAIM_IMAGE_SAID="" && return 0
  [[ -n "${CLAIM_IMAGE_SAID}" ]] || CLAIM_IMAGE_SAID="docker import failed and said nothing"
  return 1
}
take_or_confirm_the_engine_claim() {
  local holder="" said="" complaint=""
  if make_the_claim_image &&
     said="$("${DOCKER}" create --name "${ENGINE_CLAIM_NAME}" \
       --label "${ENGINE_CLAIM_LABEL}=${CHECKOUT_HASH}" \
       --pull never --entrypoint true "${ENGINE_CLAIM_IMAGE}" 2>&1 >/dev/null)"; then
    log "this checkout (${CHECKOUT_HASH}) now holds this sandbox's engine: ${ENGINE_CLAIM_NAME}"
    return 0
  fi
  [[ -z "${CLAIM_IMAGE_SAID}" ]] || said="${CLAIM_IMAGE_SAID}"
  # The label is read from the answer alone; a warning on the side is not it.
  complaint="$(mktemp)"
  if ! holder="$("${DOCKER}" container inspect --format "{{index .Config.Labels \"${ENGINE_CLAIM_LABEL}\"}}" "${ENGINE_CLAIM_NAME}" 2>"${complaint}")"; then
    CLAIM_REFUSAL="this checkout could not create the engine claim from ${ENGINE_CLAIM_IMAGE}: $(printf '%s' "${said}" | tr '\n' ' ' | cut -c1-300). And the engine would not say who holds it: $(tr '\n' ' ' < "${complaint}" | cut -c1-300)"
    rm -f "${complaint}"
    return 1
  fi
  rm -f "${complaint}"
  holder="$(only_the_line_endings "${holder}")"
  if [[ "${holder}" == "${CHECKOUT_HASH}" ]]; then
    return 0
  fi
  CLAIM_REFUSAL="this sandbox's engine is held by another checkout (state hash ${holder:-not recorded}; this one is ${CHECKOUT_HASH}), and only one checkout may use an engine. If that checkout no longer exists, remove the container ${ENGINE_CLAIM_NAME} to release the engine."
  return 1
}

case "${1:-start}" in
  stop)
    if ! take_or_confirm_the_engine_claim; then
      log "FATAL: ${CLAIM_REFUSAL} Nothing was stopped or removed."
      exit 5
    fi
    stop_everything
    exit $?
    ;;
  start) ;;
  *) log "usage: $0 [start|stop]"; exit 2 ;;
esac

# --- nothing credential-shaped is handed in, checked before anything --------
# The rule is written beside FACTORY_ENV_NAMES above. It is checked here, at
# the door, before the lock, the image or the engine is touched, so a refused
# start has started, stopped and removed nothing. A stop is never refused: it
# hands nothing in, and it must always be able to take the containers down.
REFUSED_SETTINGS=()
position=0
for name in "${FACTORY_ENV_NAMES[@]}"; do
  position=$((position + 1))
  reason="$(why_this_setting_may_not_cross "${name}" "this script's FACTORY_ENV_NAMES" "${position}")"
  if [[ -n "${reason}" ]]; then
    REFUSED_SETTINGS+=("${reason}")
  fi
done
position=0
for name in ${EXTRA_ENV_NAMES//,/ }; do
  position=$((position + 1))
  reason="$(why_this_setting_may_not_cross "${name}" "SANDBOX_CONTAINER_ENV_NAMES" "${position}")"
  if [[ -n "${reason}" ]]; then
    REFUSED_SETTINGS+=("${reason}")
  fi
done
if ((${#REFUSED_SETTINGS[@]})); then
  joined="$(printf '%s, ' "${REFUSED_SETTINGS[@]}")"
  log "FATAL: refusing to start, because no key belongs in this sandbox and these settings would hand one to both containers: ${joined%, }. Take them off the list that names them (the factory's own list in this script, or SANDBOX_CONTAINER_ENV_NAMES); the model door and the memory door on the gateway hold the factory's keys outside the sandbox. Nothing was started."
  exit 2
fi

# --- one supervisor, and only one -------------------------------------------
mkdir -p "${STATE_ROOT}"
exec 9>"${STATE_ROOT}/lock"
if ! flock -n 9; then
  # EXIT 4, NOT 0 (stage 4e, the stage 4d reviewer's third finding). Refusing
  # is the right thing to do here and nothing was started — but "refusing to
  # start" and a status of 0 read oddly together, and anything that checks the
  # status instead of the words would call this a success. The host-side
  # service stops before it starts, so on the ordinary path the lock is free
  # and this cannot happen; when it does, it is a refusal and says so both
  # ways. Nothing has been started at this point and the cleanup trap is not
  # set yet, so exiting here takes nothing down with it.
  log "refusing to start: a supervisor of this checkout is already running in this sandbox, and a second one would leave two sets of the factory's containers behind. Nothing was started."
  exit 4
fi
# THE RECORD: this process's number and the time the SYSTEM says it was born —
# not the wall clock, which any later process could be made to agree with, and
# not the number alone, which comes round again. A stop reads both back and
# proves the process it is about to signal is this one (see above). Stage 4f,
# 24 September 2026: stage 4d wrote the wall clock here and never read it.
printf '%s %s\n' "$$" "$(process_birth_time $$)" > "${PID_FILE}.tmp"
mv "${PID_FILE}.tmp" "${PID_FILE}"

STOPPING=0
# Containers are removed on the way out only once this checkout holds the
# engine claim (below). Before that they may be another checkout's.
ENGINE_CLAIM_HELD=0
cleanup() {
  if ((ENGINE_CLAIM_HELD == 1)); then
    remove_both_containers
  fi
  rm -f "${PID_FILE}"
}
trap cleanup EXIT
trap 'STOPPING=1; log "asked to stop; stopping both containers"; exit 0' TERM INT

# A sleep a signal can cut short.
nap() {
  sleep "$1" &
  wait $! 2>/dev/null || true
}

# --- step 2: the release image, checked before anything runs from it --------
refuse() {
  log "FATAL: $*"
  exit 2
}

# ONE QUESTION TO THE ENGINE ABOUT ONE IMAGE, with the three answers kept apart
# the way they are for the containers above: what it said, why it would not say
# it, and whether it answered at all. An engine that will not answer is NOT an
# image with an empty field, and telling the two apart is the difference between
# refusing and taking a hash of nothing. The answer and the complaint go to
# separate places on purpose, so a refusal can quote the engine's own words
# without any of them ever reaching the document that gets hashed.
WHAT_THE_ENGINE_SAID=""
ask_the_engine_about_the_image() {
  local reference="$1" format="$2" complaint="${STATE_ROOT}/what-the-engine-said"
  WHAT_THE_ENGINE_SAID=""
  WHY_THE_ENGINE_WOULD_NOT_SAY=""
  if ! WHAT_THE_ENGINE_SAID="$("${DOCKER}" image inspect --format "${format}" "${reference}" 2>"${complaint}")"; then
    WHY_THE_ENGINE_WOULD_NOT_SAY="$(tr '\n' ' ' < "${complaint}" 2>/dev/null || true)"
    rm -f "${complaint}"
    return 1
  fi
  rm -f "${complaint}"
  return 0
}

if [[ -z "${IMAGE}" ]]; then
  refuse "FORGE_IMAGE is not set. This sandbox runs the factory from the release image and from nothing else, and it has not been told which image that is. There is no source fallback on purpose: a clone at the pinned commit is not the tested image. Refusing to start."
fi
if [[ -z "${EXPECTED_IDENTITY}" ]]; then
  if [[ -n "${FORGE_IMAGE_CONTENT_ID:-}" ]]; then
    refuse "FORGE_IMAGE_IDENTITY is not set, and FORGE_IMAGE_CONTENT_ID is. That older setting was a hash of the image's LAYERS alone, and an image can keep every layer and still have had its environment, its entry point or its user changed after it was reviewed — which is a different image. This sandbox now checks the image's whole identity: its platform, its layers AND its runtime configuration. Hand the image in again with forge/deploy/estate/hand-release-image-to-sandbox.sh, which prints the value to put under FORGE_IMAGE_IDENTITY. Refusing to start."
  fi
  refuse "FORGE_IMAGE_IDENTITY is not set. The machine that handed the image over records what that image IS — its platform, its filesystem and its runtime configuration, hashed as one — and this sandbox refuses to run an image it cannot check against that. Refusing to start."
fi
if ! command -v "${DOCKER}" >/dev/null 2>&1; then
  refuse "there is no Docker client at '${DOCKER}' in this sandbox. The factory's two services run as containers in the sandbox's OWN engine; without a client there is nothing to run them with. Refusing to start."
fi

# THE NAME IS TURNED INTO AN IMAGE ONCE, AND THEN NEVER USED AGAIN (stage 4g,
# 25 September 2026, the stage 4f reviewer's first finding). Stage 4f started
# and repaired the containers from the id — an immutable reference — but asked
# the engine for the identity document, and for both release labels, BY THE TAG
# again, after it had read the id. Move the tag in the gap between those two
# questions and every check passes on the reviewed image while both containers,
# and every repair afterwards, run the unreviewed one: immutable references,
# the wrong ones. The reviewer did exactly that and watched it happen.
#
# So the tag is resolved here, once. Everything below — the identity document,
# both release labels, both starts and every repair — asks about THAT IMAGE, by
# the id this engine holds it under. Nothing asks about the name again, and if
# this engine stops holding that id (a containerd store lets an image go when
# the last name leaves it) this refuses and says so: there is no falling back
# to the name, because by then the name is a name for something else.
ENGINE_IMAGE_ID=""
if ask_the_engine_about_the_image "${IMAGE}" '{{.Id}}'; then
  ENGINE_IMAGE_ID="$(only_the_line_endings "${WHAT_THE_ENGINE_SAID}")"
fi
if [[ -z "${ENGINE_IMAGE_ID}" ]]; then
  refuse "the release image ${IMAGE} is not in this sandbox's own engine${WHY_THE_ENGINE_WOULD_NOT_SAY:+ — this engine said: ${WHY_THE_ENGINE_WOULD_NOT_SAY}}. Hand it in first (save it on the machine that has it and load it in here, or pull it at its pinned digest where this sandbox can pull) — forge/deploy/estate/hand-release-image-to-sandbox.sh does that and checks it. Nothing is fetched from here. Refusing to start."
fi
IMAGE_REFERENCE="${ENGINE_IMAGE_ID}"

# THE IDENTITY, BUILT HERE AND COMPARED. The document is the engine's own
# answer about THAT IMAGE, with the carriage returns a transport put at the
# ends of lines taken out and exactly one newline at the end, on both sides, so
# the two hashes are of the same bytes however the answer travelled. An empty
# answer is refused rather than hashed: the hash of nothing is a perfectly
# good-looking hash.
if ! ask_the_engine_about_the_image "${IMAGE_REFERENCE}" "${IMAGE_IDENTITY_DOCUMENT_FORMAT}"; then
  refuse "this sandbox's own engine will not say what the image it holds as ${IMAGE_REFERENCE} — which is what the name ${IMAGE} meant a moment ago — is made of and how it is configured${WHY_THE_ENGINE_WOULD_NOT_SAY:+: ${WHY_THE_ENGINE_WOULD_NOT_SAY}}. The name is not asked again on purpose: a name can have been moved onto another image since, and an image this engine has let go is not one to run the factory from. Refusing to start."
fi
IDENTITY_DOCUMENT="$(only_the_line_endings "${WHAT_THE_ENGINE_SAID}")"
if [[ -z "${IDENTITY_DOCUMENT}" ]]; then
  refuse "this sandbox's own engine would not say what the image it holds as ${IMAGE_REFERENCE} (the name ${IMAGE} meant it) is made of and how it is configured, so there is nothing to check against the identity the machine recorded. Refusing to start."
fi
# AND IT HAS TO BE THE WHOLE DOCUMENT. The first line of the document is a
# fixed word, so an answer that does not begin with it is not an identity
# document: an engine that rendered only part of what was asked for, or
# answered something else entirely, would otherwise have a hash taken of
# whatever it did say — and a hash of half the truth compares perfectly well
# against another hash of half the truth (found on 24 September 2026, hashing
# the stage 4d reviewer's own stand-in engine, which answers with the layer
# list alone).
if [[ "${IDENTITY_DOCUMENT%%$'\n'*}" != "${IDENTITY_DOCUMENT_HEADER}" ]]; then
  refuse "this sandbox's own engine did not answer with an identity document for the image it holds as ${IMAGE_REFERENCE}: what came back does not begin with the line an identity document begins with, so it is not the whole of what was asked for and nothing can be concluded by hashing it. Refusing to start."
fi
ACTUAL_IDENTITY="$(printf '%s\n' "${IDENTITY_DOCUMENT}" | sha256sum | cut -d' ' -f1)"
if [[ "${ACTUAL_IDENTITY}" != "${EXPECTED_IDENTITY}" ]]; then
  refuse "the image called ${IMAGE} in this sandbox is not the one the machine handed over. It expected an image whose platform, layers and runtime configuration hash to ${EXPECTED_IDENTITY}, and this engine holds one (as ${IMAGE_REFERENCE}) that hashes to ${ACTUAL_IDENTITY}. That covers the environment, the entry point, the command, the user, the working directory, the labels, the ports and the volumes as well as the filesystem, so the same layers under a changed configuration land here too — and rightly: it would not be the image that was tested. Hand the release image in again. Refusing to start."
fi

if [[ -n "${EXPECTED_VERSION}" ]]; then
  if ! ask_the_engine_about_the_image "${IMAGE_REFERENCE}" '{{index .Config.Labels "com.guardkit.release.version"}}'; then
    refuse "this sandbox's own engine will not say what release the image it holds as ${IMAGE_REFERENCE} — the image whose identity was just checked — says it is${WHY_THE_ENGINE_WOULD_NOT_SAY:+: ${WHY_THE_ENGINE_WOULD_NOT_SAY}}. The name ${IMAGE} is not asked again; a name can have been moved since the check. Refusing to start."
  fi
  ACTUAL_VERSION="$(only_the_line_endings "${WHAT_THE_ENGINE_SAID}")"
  if [[ "${ACTUAL_VERSION}" != "${EXPECTED_VERSION}" ]]; then
    refuse "the image ${IMAGE} says it is release '${ACTUAL_VERSION:-nothing at all}' and this sandbox was told to expect '${EXPECTED_VERSION}'. Refusing to start."
  fi
fi
if [[ -n "${EXPECTED_MANIFEST}" ]]; then
  if ! ask_the_engine_about_the_image "${IMAGE_REFERENCE}" '{{index .Config.Labels "com.guardkit.release.manifest.sha256"}}'; then
    refuse "this sandbox's own engine will not say what manifest the image it holds as ${IMAGE_REFERENCE} — the image whose identity was just checked — was built from${WHY_THE_ENGINE_WOULD_NOT_SAY:+: ${WHY_THE_ENGINE_WOULD_NOT_SAY}}. The name ${IMAGE} is not asked again; a name can have been moved since the check. Refusing to start."
  fi
  ACTUAL_MANIFEST="$(only_the_line_endings "${WHAT_THE_ENGINE_SAID}")"
  if [[ "${ACTUAL_MANIFEST}" != "${EXPECTED_MANIFEST}" ]]; then
    refuse "the image ${IMAGE} was built from a manifest with hash '${ACTUAL_MANIFEST:-none recorded}' and this sandbox was told to expect '${EXPECTED_MANIFEST}'. Refusing to start."
  fi
fi

# FROM HERE ON, THE TAG IS NOT USED (stage 4f, and from the first question
# about the image in stage 4g). Everything below starts and repairs containers
# from the id this engine holds the CHECKED image under. A tag is a name, and a
# name can be moved onto another image a moment after it was inspected — the
# stage 4d reviewer moved one and watched both containers start from the
# replacement. An id is the image itself: whatever happens to the tag
# afterwards, this is the image that was checked, for the first start and for
# every repair the supervisor makes later.
log "release image ${IMAGE} checked: identity ${ACTUAL_IDENTITY} (its platform, its layers and its runtime configuration), and this engine holds it as ${ENGINE_IMAGE_ID}${EXPECTED_VERSION:+, release ${EXPECTED_VERSION}}"
log "everything below is started from ${IMAGE_REFERENCE}, not from the tag ${IMAGE}: a tag can be moved onto another image after it has been checked"
log "repo_root=${REPO_ROOT} helper=${HELPER_NAME}:${SIDECAR_PORT} runner=${RUNNER_NAME}:${RUNNER_PORT}"

if [[ "${SANDBOX_RUNNER_BOOTSTRAP_ONLY:-}" == "1" ]]; then
  log "bootstrap only: the release image is the one expected; not starting the two containers"
  trap - EXIT
  rm -f "${PID_FILE}"
  exit 0
fi

if ! take_or_confirm_the_engine_claim; then
  refuse "${CLAIM_REFUSAL} Nothing was started, stopped or removed. Refusing to start."
fi
ENGINE_CLAIM_HELD=1

# --- step 3: the folders the two containers share ---------------------------
# Each one is a folder of THIS SANDBOX's own filesystem, made here before
# anything starts and bound into BOTH containers at the same path. The table
# at the top of this file says which folders these are and why every other
# path Forge writes is not one.
#
# MADE HERE, AND BY THIS SCRIPT'S OWN USER, which is also the user the two
# containers run as unless SANDBOX_CONTAINER_USER says otherwise — so the
# folder the containers are given is a folder they can write. Docker would
# make a missing bind source itself, owned by root, which is the one outcome
# that looks fine and then fails on the first write.
#
# A FOLDER THAT CANNOT BE MADE IS A REFUSAL NAMING THE SETTING. The thing not
# to do is hand the name to both containers with nothing bound under it: the
# setting would then point at a path that exists separately inside each
# container, which is believable and wrong, and a build's work would be lost
# the first time the supervisor replaced a container.
share_a_folder() {
  local what="$1" path="$2"
  if ! mkdir -p "${path}" 2>/dev/null; then
    refuse "${what} names ${path}, and this sandbox cannot make that folder. It is bound into both of the factory's containers, so there is nowhere for a build's work to go and nothing is started. Name a folder this sandbox's own user can make, or leave the setting out and one under ${STATE_ROOT} is used. Refusing to start."
  fi
  if [[ ! -w "${path}" ]]; then
    refuse "${what} names ${path}, and this sandbox's own user cannot write it. Both of the factory's containers are given that folder to work in. Refusing to start."
  fi
  MOUNTS+=(--volume "${path}:${path}:rw")
}

# A FILE OR FOLDER OF THIS SANDBOX'S THAT BOTH CONTAINERS READ AND NEITHER
# WRITES, bound read-only at the path it already has in here, so a setting or
# a file that names that path means the same thing inside a container as it
# does in the sandbox. A path with a colon in it cannot be said to Docker's
# --volume at all (the colon is its separator), so it is refused by name
# rather than handed over to be misread as two paths.
share_read_only() {
  local what="$1" path="$2"
  if [[ "${path}" == *:* ]]; then
    refuse "${what} names ${path}, which has a colon in it, and a path with a colon cannot be bound into a container (Docker reads the colon as the end of the path). Name a path without one. Refusing to start."
  fi
  MOUNTS+=(--volume "${path}:${path}:ro")
}

# The receipts root. Whichever name the machine used for it wins, and the
# factory's own name is what crosses into the containers.
RECEIPTS_ROOT="${FORGE_RECEIPTS_DIR:-${SANDBOX_RECEIPTS_PATH:-}}"
RECEIPTS_SETTING="FORGE_RECEIPTS_DIR"
if [[ -z "${FORGE_RECEIPTS_DIR:-}" && -n "${SANDBOX_RECEIPTS_PATH:-}" ]]; then
  RECEIPTS_SETTING="SANDBOX_RECEIPTS_PATH"
fi
if [[ -z "${RECEIPTS_ROOT}" ]]; then
  RECEIPTS_ROOT="${STATE_ROOT}/receipts"
  RECEIPTS_SETTING="the receipts root (no setting named one, so this script did)"
  log "no receipts root was named, so this sandbox's own ${RECEIPTS_ROOT} is used: the factory's own default is a folder inside a container, and a container here is thrown away and made again"
  log "that folder outlives a container, but nothing outside this sandbox is looking at it: if this project's receipts are read from outside, set SANDBOX_RECEIPTS_PATH in the project's own .env to the folder its deploy profile calls receipts_path"
fi
export FORGE_RECEIPTS_DIR="${RECEIPTS_ROOT}"

# The per-build worktree base.
WORKTREE_BASE="${FORGE_AUTOBUILD_WORKTREE_BASE:-}"
WORKTREE_SETTING="FORGE_AUTOBUILD_WORKTREE_BASE"
if [[ -z "${WORKTREE_BASE}" ]]; then
  WORKTREE_BASE="${STATE_ROOT}/autobuild-worktrees"
  WORKTREE_SETTING="the per-build worktree base (no setting named one, so this script did)"
  log "no per-build worktree base was named, so this sandbox's own ${WORKTREE_BASE} is used: the factory's own default is a folder inside a container, invisible to the other one and destroyed when the supervisor replaces it"
fi
export FORGE_AUTOBUILD_WORKTREE_BASE="${WORKTREE_BASE}"

# The deploy helper's executor notes (stage 4f, the stage 4d reviewer's fourth
# item). The factory's own default for them is a folder inside the container,
# and the supervisor below replaces containers, so a helper that was replaced
# would come back with no note of the deploy command it had started and no way
# to tell that from nothing running at all.
NOTES_ROOT="${FORGE_DEPLOY_NOTES_DIR:-}"
NOTES_SETTING="FORGE_DEPLOY_NOTES_DIR"
if [[ -z "${NOTES_ROOT}" ]]; then
  NOTES_ROOT="${STATE_ROOT}/deploy-executor-notes"
  NOTES_SETTING="the deploy helper's notes folder (no setting named one, so this script did)"
  log "no folder was named for the deploy helper's executor notes, so this sandbox's own ${NOTES_ROOT} is used: the factory's own default is a folder inside the container, and a helper that is replaced would lose the note of a deploy command that is still running"
fi
export FORGE_DEPLOY_NOTES_DIR="${NOTES_ROOT}"

# THE MOUNTS, and there are these kinds and no more: the project's own clone,
# the three shared folders above, the factory's settings file that
# FORGE_CONFIG_PATH names (read-only, below), the folders the clone
# borrows its git objects from (read-only, below), the project's git identity
# (read-only, as /etc/gitconfig, below), and the sandbox's own engine socket
# (both containers', added at each one's start). Every one of them is in
# this sandbox. Nothing of the machine outside is bound into anything here —
# no checkout of the factory's code, no home folder, no settings file of the
# machine's. (The one FORGE_CONFIG_PATH names is a file IN this sandbox, and
# the borrowed objects are the PROJECT's own history, which sbx already put in
# the sandbox read-only when it was made.) That is the change stage 4d was.
MOUNTS=(--volume "${REPO_ROOT}:${REPO_ROOT}:rw")
share_a_folder "${RECEIPTS_SETTING}" "${RECEIPTS_ROOT}"
share_a_folder "${WORKTREE_SETTING}" "${WORKTREE_BASE}"
share_a_folder "${NOTES_SETTING}" "${NOTES_ROOT}"
log "folders shared by both containers: ${REPO_ROOT} (the project's clone), ${RECEIPTS_ROOT} (receipts), ${WORKTREE_BASE} (a build's worktrees), ${NOTES_ROOT} (the deploy helper's executor notes)"

# THE FACTORY'S SETTINGS FILE (1 October 2026, 2 October 2026). The table at the
# top says why: both containers were handed the name FORGE_CONFIG_PATH and
# neither was given the file, so the helper could not find the project it was
# asked about. The file itself is bound now, read-only, at the path the name
# says. The checks are made here, before anything starts, and from this
# script's own user — which is the containers' user too unless
# SANDBOX_CONTAINER_USER says otherwise. Only whether the file is there and
# readable is asked: its contents are never read or printed here.
CONFIG_PATH="${FORGE_CONFIG_PATH:-}"
if [[ -z "${CONFIG_PATH}" ]]; then
  refuse "FORGE_CONFIG_PATH is not set. Both of the factory's containers read their settings from the file it names, and the deploy helper finds the project it works on through it, so neither can do its job without one. Name the sandbox's own settings file (the one installed into this sandbox, whose repository paths are the paths inside it) in the settings the host side hands this sandbox. Refusing to start."
fi
if [[ -n "${CONFIG_PATH}" ]]; then
  if [[ "${CONFIG_PATH}" != /* ]]; then
    refuse "FORGE_CONFIG_PATH names '${CONFIG_PATH}', which is not a full path. Both of the factory's containers are given that file at the path the setting names, so it has to be one path that means the same thing in this sandbox and in them. Name it from the root (/...). Refusing to start."
  fi
  if [[ ! -f "${CONFIG_PATH}" ]]; then
    refuse "FORGE_CONFIG_PATH names ${CONFIG_PATH}, and there is no such file in this sandbox. Both of the factory's containers are told to read their settings from there, and the deploy helper finds the project it works on through it, so starting them without it would leave them pointing at nothing. Put the sandbox's settings file there (its repository paths must be the paths inside this sandbox). Refusing to start."
  fi
  if [[ ! -r "${CONFIG_PATH}" ]]; then
    refuse "FORGE_CONFIG_PATH names ${CONFIG_PATH}, and this sandbox's own user cannot read it. Both of the factory's containers run as that user and are told to read their settings from there. Refusing to start."
  fi
  share_read_only "FORGE_CONFIG_PATH" "${CONFIG_PATH}"
  log "the factory's settings file named by FORGE_CONFIG_PATH is shared with both containers, read-only, at the same path"
fi

# HOW MANY BUILDS THE RUNNER SERVES AT ONCE (3 October 2026, concurrent
# builds). The runner is `langgraph dev`, which runs ONE build at a time and
# queues the rest unless it is told a number of job slots. That number is
# FORGE_MAX_CONCURRENT_BUILDS, set to the same value as the factory's
# pipeline.max_concurrent_builds; unset is one, exactly as before. It is also
# what keeps a stopped build's slot held until its processes are gone, so a
# value that is not a whole number of at least one is refused here, before
# anything starts, rather than handed to the server to guess at.
RUNNER_JOB_SLOTS="${FORGE_MAX_CONCURRENT_BUILDS:-1}"
if [[ ! "${RUNNER_JOB_SLOTS}" =~ ^[1-9][0-9]*$ ]]; then
  refuse "FORGE_MAX_CONCURRENT_BUILDS is '${RUNNER_JOB_SLOTS}', which is not a whole number of at least 1. It is how many builds this sandbox's runner works on at once; leave it unset for one at a time. Refusing to start."
fi
log "the build runner will work on up to ${RUNNER_JOB_SLOTS} build(s) at once (FORGE_MAX_CONCURRENT_BUILDS)"

# THE GIT OBJECTS THE CLONE BORROWS (1 October 2026, 2 October 2026). The table at
# the top says why. This reads the clone's own alternates file the way git
# does — one folder per line, blank lines and lines starting with # ignored, a
# relative line taken from the objects folder that holds the file, and the
# borrowed folder's own alternates followed in turn, exactly as deep as git
# itself follows them — and binds every folder it names, read-only, into both
# containers at the same path. A folder already inside the clone is already
# shared and is not bound twice. Nothing in the clone is changed. Only the
# alternates file is read; no object is.
#
# HOW DEEP GIT GOES, counted the way git counts it (corrected after the
# independent check of the first 2 October 2026 template, which counted from 1 and
# so refused one level too early). In git's own source (object-file.c, the
# function link_alt_odb_entries) the repository's own alternates file is read
# at depth 0, each borrowed folder's file one deeper, and a file read deeper
# than 5 is ignored with "ignoring alternate object stores, nesting too deep"
# — the line is `if (depth > 5)`. So six files in a chain are followed (depths
# 0 to 5) and a seventh is not. Measured with git 2.43 on 1 October 2026: a
# clone reached the store named by the depth-5 file and not the one named by
# the depth-6 file, and a test below repeats that measurement against whatever
# git it runs with. Here the clone's own file is depth 0 and a file at depth 6
# or beyond is a refusal: git in this sandbox cannot read what it names either.
the_clones_git_folder() {
  local dotgit="${REPO_ROOT}/.git" pointer="" common=""
  # A clone whose .git is a FILE (a linked worktree, or a separated git folder)
  # keeps its objects where that file points, and a linked worktree's objects
  # are in the common folder its commondir names.
  if [[ -f "${dotgit}" ]]; then
    IFS= read -r pointer < "${dotgit}" || true
    pointer="${pointer%$'\r'}"
    pointer="${pointer#gitdir: }"
    [[ "${pointer}" == /* ]] || pointer="${REPO_ROOT}/${pointer}"
    dotgit="${pointer}"
    if [[ -r "${dotgit}/commondir" ]]; then
      IFS= read -r common < "${dotgit}/commondir" || true
      common="${common%$'\r'}"
      [[ "${common}" == /* ]] || common="${dotgit}/${common}"
      dotgit="${common}"
    fi
  fi
  printf '%s' "${dotgit}"
}

BORROWED_OBJECTS=()
follow_the_alternates() {
  local objects="$1" depth="$2" list="$1/info/alternates" line="" target="" seen=""
  [[ -f "${list}" ]] || return 0
  if ((depth > 5)); then
    refuse "the project's clone borrows git objects through more than six alternates files in a chain (the seventh is ${list}), which is deeper than git itself will follow, so git in this sandbox cannot read what that file names either. Make the clone self-contained or shorten the chain. Refusing to start."
  fi
  if [[ ! -r "${list}" ]]; then
    refuse "the project's clone has an alternates file at ${list} that this sandbox's own user cannot read, so nothing here can tell which folders its git objects are borrowed from. Refusing to start."
  fi
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%$'\r'}"
    [[ -z "${line}" || "${line}" == \#* ]] && continue
    if [[ "${line}" == \"* ]]; then
      refuse "${list} names a borrowed git objects folder in quotes (${line}); this script reads only plain paths, and will not guess what a quoted one means. Refusing to start."
    fi
    [[ "${line}" == /* ]] || line="${objects}/${line}"
    target="$(realpath -m "${line}")"
    if [[ ! -d "${target}" || ! -r "${target}" || ! -x "${target}" ]]; then
      refuse "the project's clone borrows its git objects from ${target} (its ${list} says so), and that folder is not readable in this sandbox. Git cannot read this clone's history without it, here or in either of the factory's containers. Refusing to start."
    fi
    for seen in ${BORROWED_OBJECTS[@]+"${BORROWED_OBJECTS[@]}"}; do
      [[ "${seen}" == "${target}" ]] && continue 2
    done
    BORROWED_OBJECTS+=("${target}")
    if [[ "${target}/" != "${REPO_ROOT}/"* ]]; then
      share_read_only "the project's clone's alternates file (${list})" "${target}"
    fi
    follow_the_alternates "${target}" $((depth + 1))
  done < "${list}"
}

follow_the_alternates "$(the_clones_git_folder)/objects" 0
if ((${#BORROWED_OBJECTS[@]} > 0)); then
  log "the project's clone borrows git objects from ${BORROWED_OBJECTS[*]}; each is shared with both containers, read-only, at the same path"
fi

# THE GIT IDENTITY BOTH CONTAINERS COMMIT AS (1 October 2026, 2 October 2026). The
# table at the top says why it is a file mounted as /etc/gitconfig and not a
# setting. The values are the project's, as handed in by name; they are written
# into the file and never into a log line. A committer not named separately is
# the author, which is what git itself does with one identity.
AUTHOR_NAME="${GIT_AUTHOR_NAME:-}"
AUTHOR_EMAIL="${GIT_AUTHOR_EMAIL:-}"
COMMITTER_NAME="${GIT_COMMITTER_NAME:-${AUTHOR_NAME}}"
COMMITTER_EMAIL="${GIT_COMMITTER_EMAIL:-${AUTHOR_EMAIL}}"
if [[ -z "${AUTHOR_NAME}" || -z "${AUTHOR_EMAIL}" ]]; then
  refuse "no git identity was declared for this project: GIT_AUTHOR_NAME and GIT_AUTHOR_EMAIL must both be handed in (GIT_COMMITTER_NAME and GIT_COMMITTER_EMAIL too, if the committer is someone else). A build commits its work as it goes, and inside the factory's containers git has no identity of its own, so every build would fail at its first commit. Name the project's identity in the settings the host side hands this sandbox (SANDBOX_ENV_NAMES). This sandbox's own git settings are not used on purpose: they say who set the machine up. Refusing to start."
fi
for name in GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL; do
  if [[ "${!name:-}" =~ [[:cntrl:]] ]]; then
    refuse "${name} has a control character in it (a line break or a tab, for instance), which no git identity can hold and which would break the settings file it is written into. Refusing to start."
  fi
done

# A value written the way git's own settings files quote one: inside double
# quotes, with a backslash or a double quote escaped, so a name with a #, a ;
# or a quote in it is read back exactly as it was handed in.
git_settings_value() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  printf '"%s"' "${value}"
}

GIT_IDENTITY_FILE="${STATE_ROOT}/gitconfig"
GIT_IDENTITY_IN_CONTAINER="/etc/gitconfig"
{
  printf '# Written by deploy/sandbox-runner.sh at every start, from the project'"'"'s\n'
  printf '# declared identity (GIT_AUTHOR_*, GIT_COMMITTER_*). Bound read-only into\n'
  printf '# the factory'"'"'s two containers as %s. Do not edit: it is\n' "${GIT_IDENTITY_IN_CONTAINER}"
  printf '# replaced at the next start.\n'
  printf '[user]\n\tname = %s\n\temail = %s\n' \
    "$(git_settings_value "${AUTHOR_NAME}")" "$(git_settings_value "${AUTHOR_EMAIL}")"
  printf '[committer]\n\tname = %s\n\temail = %s\n' \
    "$(git_settings_value "${COMMITTER_NAME}")" "$(git_settings_value "${COMMITTER_EMAIL}")"
} > "${GIT_IDENTITY_FILE}.tmp"
# Readable by the containers' user whoever SANDBOX_CONTAINER_USER names: an
# identity is not a secret, and a file git cannot read is no identity at all.
chmod 0644 "${GIT_IDENTITY_FILE}.tmp"
mv "${GIT_IDENTITY_FILE}.tmp" "${GIT_IDENTITY_FILE}"
MOUNTS+=(--volume "${GIT_IDENTITY_FILE}:${GIT_IDENTITY_IN_CONTAINER}:ro")
log "the project's declared git identity is given to both containers as their git's system settings (${GIT_IDENTITY_IN_CONTAINER}, read-only), which git reads whatever environment a build is launched with"

# --- step 4: the settings the two containers are given, BY NAME -------------
# `--env NAME` hands the value this script's own environment holds under that
# name to the container without that value ever appearing in this file, in a
# log line or on a command line. A name with nothing set is left out, and said
# to be unset.
# This helper is the one INSIDE a repository's sandbox, and it says so: the
# deploy stage sends it the repository's own deploy script rather than the host
# wrapper, which calls the sandbox client and cannot run from in here.
export FORGE_SIDECAR_IN_SANDBOX=1

ENV_ARGUMENTS=()
FORWARDED=()
SKIPPED=()
for name in "${FACTORY_ENV_NAMES[@]}" ${EXTRA_ENV_NAMES//,/ }; do
  # The coordinator's record is never opened from in here (rule 72), whatever
  # a setting or a mount may have carried in.
  if [[ "${name}" == "FORGE_DB_PATH" ]]; then
    log "FORGE_DB_PATH was named as a setting to hand in; leaving it out — the record stays with the coordinator and nothing in this sandbox opens it (rule 72)"
    continue
  fi
  if [[ -n "${!name:-}" ]]; then
    ENV_ARGUMENTS+=(--env "${name}")
    FORWARDED+=("${name}")
  else
    SKIPPED+=("${name}")
  fi
done
log "settings handed to the two containers (names only): ${FORWARDED[*]:-none}"
log "settings named but not set here: ${SKIPPED[*]:-none}"

# THE MODEL KEY BOTH CONTAINERS ARE GIVEN, which is not a key (14 October
# 2026). The model clients in both containers will not start without some
# value, and the model door on the gateway replaces whatever a caller sends
# with the factory's own key, which never enters this sandbox. So both are
# given this fixed text, the same in every release, AFTER the named settings so
# that it is the value they see whatever this script's own environment holds
# (the sandbox client sets a placeholder of its own there).
MODEL_KEY_PLACEHOLDER="no-key-the-model-door-adds-it"
log "both containers are given the fixed model key placeholder ${MODEL_KEY_PLACEHOLDER}; the model door adds the real key outside this sandbox"

# BOTH CONTAINERS ARE THE FACTORY (19 October 2026). GuardKit's frontier-model
# fence and its handed-memory-name rule apply when GUARDKIT_FACTORY_LAUNCH is
# set. Every launch the factory makes sets it, and the release image sets it
# too; it is set here as well, after the named settings so that nothing handed
# in can clear it, so a GuardKit started in either container is fenced even by
# a path that forgot. A fixed text, not a secret. A project's own programs are
# started with an environment built from nothing and never see it.
FACTORY_LAUNCH_SETTING="GUARDKIT_FACTORY_LAUNCH=1"
log "both containers are marked as the factory's (${FACTORY_LAUNCH_SETTING}), so GuardKit's fence applies to anything started in them"

CONTAINER_USER="${SANDBOX_CONTAINER_USER:-$(id -u):$(id -g)}"
if [[ -n "${SANDBOX_CONTAINER_USER:-}" ]]; then
  log "the two containers run as ${CONTAINER_USER}, which this sandbox was told to use; the shared folders above were made by this script's own user, so that user and this one have to be able to write the same folders"
fi

# NO INHERITED HEALTH PROBE on either container. The release image carries one
# of its own and it is the COORDINATOR's: it curls a coordinator's /healthz on
# the coordinator's port. Neither of these two services is that, so the
# inherited probe marks both unhealthy for ever, from the first minute, while
# they are doing their job perfectly (seen on 24 September 2026, and the same
# thing the host-side sandbox service met in stage 3). Each service has a
# health route of its own — the helper's /healthz and the runner's /ok — and
# what asks them is the estate's own check, from outside the sandbox, which is
# where the question "is this project's factory answering" belongs.

# The runner's graph declaration, written fresh at every start so it can never
# drift from this file.
printf '%s\n' "${RUNNER_GRAPH_CONFIG}" > "${RUNNER_CONFIG_FILE}"

# THE SANDBOX'S OWN ENGINE, FOR BOTH CONTAINERS (the runner since 1 October
# 2026, 2 October 2026). Worked out afresh at every start, because a container the
# supervisor makes again should get whatever socket and group the sandbox has
# now. Fills ENGINE_SOCKET_ARGUMENTS for the container named.
#
# WHAT IS GIVEN. THE SANDBOX'S OWN engine socket, never the machine's: nothing
# of the machine outside is bound into anything here. AND THE GROUP THAT OWNS
# IT. Binding the socket is not enough: it is owner-and-group only, and the
# container runs as a plain user who is in none of this sandbox's groups.
# Without the group the socket is there, the client is there, and every call
# answers "permission denied while trying to connect to the docker API" —
# which is what happened the first time this was run, 24 September 2026. The
# group added is whichever group owns the socket in this sandbox, read from
# the socket itself; nothing else about the container changes.
#
# WHY THE RUNNER HAS IT TOO, AND WHAT THAT GIVES AWAY. Until 2 October 2026 only
# the deploy helper was given the engine: its job is to run a project's own
# deploy, and a deploy ordinarily brings containers up in here. The runner was
# given none — not as a recorded security decision (no note anywhere gives
# one; stage 4d simply listed the helper's need), and before stage 4d both
# services ran as plain processes of the sandbox's own user, which could reach
# this engine. On 1 October that gap stopped the first real feature: the
# runner is where a build runs the project's own checks, api_test's test suite
# starts its database as a container, and with no engine no test could run —
# the build ran for an hour and a half and its checker verified nothing. A
# factory that cannot run a project's own tests cannot build it, and which
# projects' tests need containers is the project's business, not this file's.
#
# What the socket gives the runner, said plainly (rewritten after the
# independent check of the first 2 October 2026 template, which found the first
# version of this note overstated the case). The socket is control of THIS
# SANDBOX's engine, which is as good as being this sandbox's administrator.
# Code a build runs — the project's tests, and the model-written code they
# exercise — can start a container that mounts any folder of the sandbox, can
# stop, replace or look inside the helper, and can STOP OR REPLACE THE
# PROJECT'S OWN DEPLOYMENT running in this same engine, without the merge word
# that is the only thing meant to change it. Before this, the runner could not
# do that: the helper reads the deploy settings it acts on at the commit the
# work was recorded as starting from, not from the shared working copy, so the
# runner's write access to the clone did not reach the deployment. The socket
# does.
#
# It is accepted, as a KNOWN RISK that the coordinator records in the plan of
# record, for these reasons and no others:
#   - it restores the position before stage 4d, when the runner ran as the
#     sandbox's own user, who is in the sandbox's docker group (checked on a
#     real sandbox on 1 October 2026: uid 1000, groups include docker) and
#     could do all of the above;
#   - the boundary the factory relies on is the SANDBOX — its own kernel, its
#     own engine, its own network allow-list — and not the wall between these
#     two containers. The socket reaches nothing outside: not the machine's
#     engine, not the sandbox daemon's socket, and a container started through
#     it is still inside this sandbox and under its network rules;
#   - without it a project whose tests need containers cannot be built at all.
# The same goes for the network the two containers share (below): on the
# sandbox's own network the build's code can also reach anything listening on
# the sandbox's loopback, the product's own published ports included — which,
# again, the sandbox's own user always could.
# What the socket NO LONGER gives (14 October 2026): any factory key. Nothing
# either container is given, and nothing this script holds, is a credential
# any more (see "nothing credential-shaped crosses in" above), so reading
# every container's settings through the socket finds no key to take.
# What would change this: a sandbox shared by more than one project, or a
# deployment in here that must be protected from the build. The way to close
# the deployment risk is to take the deployment out of the build's engine, not
# to take the engine away from the tests.
ENGINE_SOCKET_ARGUMENTS=()
the_engine_socket_for() {
  local who="$1" socket_group=""
  ENGINE_SOCKET_ARGUMENTS=()
  if [[ ! -S "${DOCKER_SOCKET}" ]]; then
    log "note: there is no engine socket at ${DOCKER_SOCKET} in this sandbox, so ${who} is started without one; a project whose deploy or tests run containers will say so when it runs"
    return 0
  fi
  ENGINE_SOCKET_ARGUMENTS=(--volume "${DOCKER_SOCKET}:/var/run/docker.sock")
  socket_group="$(stat -c '%g' "${DOCKER_SOCKET}" 2>/dev/null || true)"
  if [[ -n "${socket_group}" && "${socket_group}" =~ ^[0-9]+$ ]]; then
    ENGINE_SOCKET_ARGUMENTS+=(--group-add "${socket_group}")
    log "${who} is given this sandbox's engine socket and group ${socket_group}, the group that owns it; without the group the socket would be bound and unusable"
  else
    log "note: the group owning ${DOCKER_SOCKET} could not be read, so ${who} is started without it; anything it runs that needs containers will say permission denied if the container's user cannot reach the socket"
  fi
}

# BOTH CONTAINERS SHARE THE SANDBOX'S OWN NETWORK (2 October 2026, 1 October 2026;
# the runner after the independent check of the first 2 October 2026 template, the
# helper in the next pass, for the same reason). Giving the two containers the
# engine (above) was not enough on its own. A project starts its services the
# ordinary way — publishing them on 127.0.0.1 of the engine's host, which in
# here is the SANDBOX — and then looks for them on localhost:
#   - api_test's test suite, run by the RUNNER, starts Postgres with
#     `docker run -p 127.0.0.1:<port>:5432` and connects to localhost:<port>;
#   - api_test's deploy, run by the HELPER, brings the product up published on
#     127.0.0.1:8901 and then checks http://localhost:8901/health, and so do
#     its live gates.
# On Docker's default bridge "localhost" inside a container is that container
# itself, so the database and the product were up and every connection to them
# was refused (reproduced on a real sandbox for both). So both containers are
# started on the sandbox's own network (`--network host`, which in here means
# THIS SANDBOX's network, never the machine's): localhost in them is the
# sandbox's localhost, which is where every suite and deploy that ran in a
# sandbox before stage 4d was written to look, because that is where the two
# services used to run.
#
# WHAT ELSE THAT CHANGES, AND WHY IT IS ALL RIGHT. On the host network there is
# nothing to publish: each service listens on ${BIND} of the sandbox ITSELF, at
# its own port (the helper ${SIDECAR_PORT}, the runner ${RUNNER_PORT}) — the
# same sandbox ports the old --publish rules forwarded to — so the sandbox's
# own publish rule reaches them exactly as before and nothing outside changes:
# the coordinator still comes in through the gateway and that rule. (Docker
# ignores --publish on the host network, with a warning, so none is passed.)
# The two ports must therefore be free in the sandbox: they differ from each
# other, and a project that publishes one of them for itself would now collide.
# A collision does NOT stop the start by itself: `docker run` succeeds, and
# then the service either exits with "Address already in use" or — the runner,
# seen on a real sandbox — keeps running without ever listening, while what
# took the port answers in its place. So the start-up, and the supervisor after
# every restart, waits for each service to answer as itself on its own health
# route before saying it is up, and says plainly which one did not and why;
# and the supervisor prints a dead container's last lines before it removes it
# and starts another (see say_why_it_stopped and wait_until_it_answers). It also means code a build runs can take a factory port
# while the helper or the runner is being restarted — one more thing that code
# can do inside the engine-socket risk accepted above, not a new kind of risk. Nothing in the factory reaches
# either service by a bridge address: the helper never calls the runner nor the
# runner the helper, and the helper's one outward call (FORGE_TARGET_OWNER_URL)
# goes to the gateway address, which the sandbox routes the same way from its
# own network as from a bridge. Nothing here uses host.docker.internal. The
# network allow-list is the sandbox's, and applies to both as to everything in
# here.
#
# AN INIT PROCESS IN FRONT OF EACH (13 October 2026). Both containers are
# run with --init, so Docker's own docker-init (tini) is PID 1 and collects
# the orphaned processes builds and commands leave behind: as PID 1 the helper
# and the runner never did, and on 13 October the runner held 106 zombies out
# of 111 processes. Tini passes signals on to the one process it starts. The
# helper's stop is kept exactly as it was: as PID 1 with no SIGTERM handler,
# the kernel dropped the SIGTERM `docker stop` sends, so a stop waited its ten
# seconds and ended in SIGKILL (exit status 137), and the commands it had
# started, each in a session of its own, received nothing. Its program
# therefore installs a do-nothing SIGTERM handler before anything else, which
# reproduces that under tini. A handler and not SIG_IGN: an ignored signal
# stays ignored across exec, so every command the helper starts would ignore
# the SIGTERM of its own polite stop of them; a handled one is reset to the
# default in the new program. The runner keeps its own clean shutdown on
# SIGTERM (uvicorn's); the one difference is that it now ends with status 143,
# where as PID 1 it ended with about 0, and nothing acts on that status (it is only logged).
start_helper() {
  log "starting the deploy helper from ${IMAGE_REFERENCE} on this sandbox's own network, ${BIND}:${SIDECAR_PORT}"
  # The helper's job is to run a project's own vetted deploy and merge
  # scripts, and a project's deploy ordinarily brings containers up in here.
  the_engine_socket_for "the deploy helper"
  "${DOCKER}" run --detach \
    --name "${HELPER_NAME}" \
    --user "${CONTAINER_USER}" \
    --no-healthcheck \
    --init \
    --network host \
    --env "FORGE_DEPLOY_SIDECAR_PORT=${SIDECAR_PORT}" \
    --env "FORGE_DEPLOY_SIDECAR_HOST=${BIND}" \
    ${ENV_ARGUMENTS[@]+"${ENV_ARGUMENTS[@]}"} \
    --env "OPENAI_API_KEY=${MODEL_KEY_PLACEHOLDER}" \
    --env "${FACTORY_LAUNCH_SETTING}" \
    "${MOUNTS[@]}" \
    ${ENGINE_SOCKET_ARGUMENTS[@]+"${ENGINE_SOCKET_ARGUMENTS[@]}"} \
    --workdir "${REPO_ROOT}" \
    --entrypoint python \
    "${IMAGE_REFERENCE}" \
    -c 'import os, signal; signal.signal(signal.SIGTERM, lambda signum, frame: None); from forge.deploy_sidecar.service import serve; serve(host=os.environ["FORGE_DEPLOY_SIDECAR_HOST"], port=int(os.environ["FORGE_DEPLOY_SIDECAR_PORT"]))' \
    >/dev/null
}

# FIXTURE CONTAINERS LEFT BY A RUNNER THAT IS GONE (3 October 2026). A runner
# restart kills every process inside it, but the containers a build's tests
# started live on this sandbox's engine and carry on. They carry GuardKit's
# fixture label, and before a runner starts no build can be running, so every
# one of them is removed here. Never anything without that label.
# Their compose networks and volumes carry the same label and go too, after the
# containers (13 October 2026). One still in use is left and said, not forced.
remove_leftover_fixtures() {
  local ids="" kind=""
  ids="$("${DOCKER}" ps --all --quiet --filter "label=guardkit.fixture.owner" 2>/dev/null | tr -d '\r' || true)"
  if [[ -n "${ids}" ]]; then
    log "removing $(printf '%s\n' "${ids}" | wc -l | tr -d ' ') fixture container(s) a build left behind before this runner starts"
    # shellcheck disable=SC2086 # one id per word, by construction
    "${DOCKER}" rm --force ${ids} >/dev/null 2>&1 || log "note: not every leftover fixture container could be removed"
  fi
  for kind in network volume; do
    ids="$("${DOCKER}" "${kind}" ls --quiet --filter "label=guardkit.fixture.owner" 2>/dev/null | tr -d '\r' || true)"
    if [[ -n "${ids}" ]]; then
      log "removing $(printf '%s\n' "${ids}" | wc -l | tr -d ' ') fixture ${kind}(s) a build left behind"
      # shellcheck disable=SC2086 # one id per word, by construction
      "${DOCKER}" "${kind}" rm ${ids} >/dev/null 2>&1 || log "note: not every leftover fixture ${kind} could be removed (one still in use is left)"
    fi
  done
}

# GRPC_ENABLE_FORK_SUPPORT=0 (12 December 2026, the Deep Agents upgrade): from
# langgraph-api 0.20 the runner's own runtime works over gRPC, and gRPC's fork
# handlers crashed a child process between fork and exec when other threads were
# inside gRPC. Measured on that runner, 200 starts each: 24 to 55 plain starts and
# 75 to 98 starts shaped like a build launch died of signal 11; with this setting,
# 0. The runner's children exec at once and use no gRPC, so they need no fork
# support. gRPC's own documented switch, set for this container only.
start_runner() {
  remove_leftover_fixtures
  log "starting the build runner from ${IMAGE_REFERENCE} on this sandbox's own network, ${BIND}:${RUNNER_PORT}"
  # The runner is where a build runs the project's own checks, and a project's
  # test suite may start its services as containers (see above for why the
  # runner is given the engine, and what that gives away, and why both
  # containers share the sandbox's own network).
  the_engine_socket_for "the build runner"
  "${DOCKER}" run --detach \
    --name "${RUNNER_NAME}" \
    --user "${CONTAINER_USER}" \
    --no-healthcheck \
    --init \
    --network host \
    ${ENV_ARGUMENTS[@]+"${ENV_ARGUMENTS[@]}"} \
    --env "OPENAI_API_KEY=${MODEL_KEY_PLACEHOLDER}" \
    --env "${FACTORY_LAUNCH_SETTING}" \
    --env "GRPC_ENABLE_FORK_SUPPORT=0" \
    "${MOUNTS[@]}" \
    ${ENGINE_SOCKET_ARGUMENTS[@]+"${ENGINE_SOCKET_ARGUMENTS[@]}"} \
    --volume "${RUNNER_CONFIG_FILE}:${RUNNER_CONFIG_IN_CONTAINER}:ro" \
    --workdir "${REPO_ROOT}" \
    --entrypoint langgraph \
    "${IMAGE_REFERENCE}" \
    dev \
    --config "${RUNNER_CONFIG_IN_CONTAINER}" \
    --host "${BIND}" \
    --port "${RUNNER_PORT}" \
    --n-jobs-per-worker "${RUNNER_JOB_SLOTS}" \
    --no-browser \
    --no-reload \
    --allow-blocking \
    >/dev/null
}

# Start one, whatever state it is in: a container left behind by an earlier
# supervisor is removed first, so what runs is always freshly made from the
# checked image.
# WHY A CONTAINER STOPPED, said before it is removed (2 October 2026, after the
# re-check of the network change). The supervisor removes a dead container
# before it makes another, and with it the only record of why it died: until
# this, a port taken by something else showed up as nothing but "is no longer
# running; starting it again" every few seconds, for ever. So its exit status
# and the last few lines of its OWN OUTPUT (what the service printed, as
# `docker logs` keeps it — never `docker inspect` of its environment, so no
# setting's value is ever asked for here) are printed first, bounded in lines
# and in line length.
say_why_it_stopped() {
  local what="$1" name="$2" still="${3:-}" status="" words=""
  if [[ -z "${still}" ]]; then
    status="$("${DOCKER}" inspect --format '{{.State.ExitCode}}' "${name}" 2>/dev/null | tr -d '\r' | tail -1 || true)"
    [[ "${status}" =~ ^-?[0-9]+$ ]] || status=""
  fi
  if words="$("${DOCKER}" logs --tail "${LAST_WORDS_LINES}" "${name}" 2>&1)"; then
    if [[ -n "${still}" ]]; then
      log "${what} (${name}): the last of its own output so far:"
    else
      log "${what} (${name}) stopped${status:+ with exit status ${status}}; the last of its own output, before it is removed:"
    fi
    printf '%s\n' "${words}" | tail -n "${LAST_WORDS_LINES}" | cut -c1-400 | sed 's/^/[sandbox-runner.sh]     | /'
  else
    log "${what} (${name}) stopped${status:+ with exit status ${status}}, and this sandbox's engine would not give its output: $(printf '%s' "${words}" | tr '\n' ' ' | cut -c1-300)"
  fi
}

ensure_helper() {
  remove_container "${HELPER_NAME}"
  start_helper
}
# THE RUNNER IS MADE AGAIN ONLY ONCE THE OLD ONE IS CONFIRMED GONE (13 October
# 2026). Every build runs inside it, and start_runner's sweep removes every
# build's fixtures, so a runner that would not go, or an engine that will not
# say, means nothing is swept and nothing is started; RUNNER_NOT_GONE then
# says which. (Called as a plain command, so `set -e` still covers the start.)
RUNNER_NOT_GONE=""
ensure_runner() {
  local answer=0
  RUNNER_NOT_GONE=""
  remove_container "${RUNNER_NAME}"
  container_exists "${RUNNER_NAME}" || answer=$?
  if ((answer == 1)); then
    start_runner
  elif ((answer == 0)); then
    RUNNER_NOT_GONE="the old build runner ${RUNNER_NAME} is still there after it was asked to go"
  else
    RUNNER_NOT_GONE="this sandbox's own engine would not say whether the old build runner ${RUNNER_NAME} has gone (${WHY_THE_ENGINE_WOULD_NOT_SAY})"
  fi
}

ensure_helper
ensure_runner
if [[ -n "${RUNNER_NOT_GONE}" ]]; then
  refuse "${RUNNER_NOT_GONE}. Its builds may still be running, so no leftover fixture was removed and no runner was started. Refusing to start."
fi

# "BOTH CONTAINERS ARE UP" ONLY WHEN THEY ARE (2 October 2026, after the re-check of
# the network change). `docker run --detach` succeeds as soon as a container is
# made, so this line used to be printed over a service that had already failed.
# And a running container is not proof either: on a real sandbox, with the
# runner's port already taken, the runner's container stayed RUNNING for good —
# its server simply never listened — while whatever had the port answered in
# its place (1 October 2026). So each service must ANSWER AS ITSELF on its own
# port, on its own health route — the helper's /healthz, the runner's /ok, the
# same routes the estate's own check asks from outside — within
# SETTLE_SECONDS. One that died is named with its last lines; one that is
# running but does not answer as itself is named too, with what (if anything)
# answers on its port instead.
#
# The question is asked with bash's own /dev/tcp and nothing else, so it needs
# no program the sandbox might not have. It asks the sandbox's own address,
# because both services share the sandbox's network.
#
# Each probe is given at most PROBE_SECONDS, and never more than the wait has
# left (the caller says how long that is), so a port that takes the connection
# and then says nothing costs the wait real seconds that are counted, not free
# ones. Such a port is reported as exactly that.
answers_as_itself() {
  local port="$1" route="$2" expected="$3" allowed="$4" host="${BIND}" reply="" outcome=0
  [[ "${host}" == "0.0.0.0" || "${host}" == "::" || -z "${host}" ]] && host="127.0.0.1"
  reply="$(timeout "${allowed}" bash -c 'exec 3<>"/dev/tcp/$0/$1" || exit 1; printf "GET %s HTTP/1.0\r\nHost: %s\r\n\r\n" "$2" "$0" >&3; head -c 4096 <&3' "${host}" "${port}" "${route}" 2>/dev/null)" || outcome=$?
  WHAT_ANSWERED="$(printf '%s' "${reply}" | head -1 | tr -d '\r' | cut -c1-120)"
  if [[ -z "${WHAT_ANSWERED}" && "${outcome}" == 124 ]]; then
    WHAT_ANSWERED="(something takes the connection and sends nothing back within ${allowed}s)"
  fi
  [[ -n "${reply}" && "${reply}" == *"${expected}"* ]]
}
PROBE_SECONDS=3

# WAIT FOR ONE SERVICE: 0 it answers as itself, 1 its container died (and why
# has been said), 3 it is running and does not answer as itself (said, with
# what answers instead), 2 the engine would not say. Gives up when
# SETTLE_SECONDS of wall-clock time have passed, probes included; returns as
# soon as it knows.
WHAT_ANSWERED=""
seconds_now() { date +%s; }
wait_until_it_answers() {
  local what="$1" name="$2" port="$3" route="$4" expected="$5" answer=0
  local deadline=$(( $(seconds_now) + SETTLE_SECONDS )) left=0 allowed=0
  WHAT_ANSWERED=""
  while :; do
    answer=0
    container_running "${name}" || answer=$?
    if ((answer == 1)); then
      say_why_it_stopped "${what}" "${name}"
      return 1
    fi
    left=$(( deadline - $(seconds_now) ))
    if ((answer == 0 && left > 0)); then
      allowed=$(( left < PROBE_SECONDS ? left : PROBE_SECONDS ))
      if answers_as_itself "${port}" "${route}" "${expected}" "${allowed}"; then
        return 0
      fi
    fi
    left=$(( deadline - $(seconds_now) ))
    if ((left <= 0)); then
      if ((answer == 2)); then
        log "this sandbox's own engine would not say whether ${what} (${name}) is running (${WHY_THE_ENGINE_WOULD_NOT_SAY})"
        return 2
      fi
      if [[ -n "${WHAT_ANSWERED}" ]]; then
        log "${what} (${name}) is running but, ${SETTLE_SECONDS}s after it was started, port ${port} does not answer as it: ${route} there says '${WHAT_ANSWERED}'. Something else in this sandbox has that port, so the factory cannot be reached through it. Free the port and stop and start the factory again."
      else
        log "${what} (${name}) is running but, ${SETTLE_SECONDS}s after it was started, nothing answers on port ${port} yet."
      fi
      say_why_it_stopped "${what}" "${name}" still-running
      return 3
    fi
    nap 1
  done
}

confirm_the_helper() {
  wait_until_it_answers "the deploy helper" "${HELPER_NAME}" "${SIDECAR_PORT}" /healthz '"healthy"'
}
confirm_the_runner() {
  wait_until_it_answers "the build runner" "${RUNNER_NAME}" "${RUNNER_PORT}" /ok '"ok":true'
}

helper_answer=0
confirm_the_helper || helper_answer=$?
runner_answer=0
confirm_the_runner || runner_answer=$?
if ((helper_answer == 0 && runner_answer == 0)); then
  log "both containers are up from ${IMAGE_REFERENCE}: ${HELPER_NAME} answers on ${SIDECAR_PORT} and ${RUNNER_NAME} on ${RUNNER_PORT}, each as itself"
else
  not_up=()
  ((helper_answer != 0)) && not_up+=("${HELPER_NAME}")
  ((runner_answer != 0)) && not_up+=("${RUNNER_NAME}")
  log "NOT both up: ${not_up[*]} did not come up answering as itself (the reason is above). A container that died is started again every ${RESTART_SECONDS}s, with its last lines printed each time; one that is running on a port something else has is not, because it has not died — that needs the port freed."
fi

# --- step 4: one supervisor, watching the two containers --------------------
# A container that dies is made again from the same checked image after a short
# pause. Docker's own restart policy is deliberately not used for this: the
# host side has to be able to end everything with one word, and a restart
# policy would bring a container back after that word had been given.
#
# AND AN ENGINE THAT WILL NOT ANSWER IS NOT A CONTAINER THAT DIED (stage 4f).
# When the question itself fails, this says so and waits for the next round
# rather than tearing down and remaking a container that is very probably
# running perfectly well behind an engine that is merely busy or restarting.
watch_one() {
  local what="$1" name="$2" answer=0
  container_running "${name}" || answer=$?
  if ((answer == 2)); then
    log "this sandbox's own engine would not say whether ${what} is running (${WHY_THE_ENGINE_WOULD_NOT_SAY}); nothing was changed, and it is asked again in ${RESTART_SECONDS}s"
    return 0
  fi
  if ((answer == 1)); then
    say_why_it_stopped "${what}" "${name}"
    log "${what} is no longer running; starting it again from ${IMAGE_REFERENCE}, the image that was checked"
    return 1
  fi
  return 0
}

while ((STOPPING == 0)); do
  nap "${RESTART_SECONDS}"
  ((STOPPING == 1)) && break
  # A container made again is checked the same way as at the start, so a
  # port taken while it was down is said plainly rather than found later.
  # That check holds up the look at the OTHER container for at most
  # SETTLE_SECONDS, once per restart, and only when the one made again comes
  # up running without answering as itself: one that answers ends the wait at
  # once, one that dies again ends it within a second, and one that stays up
  # not answering is never restarted again (it has not died), so the delay
  # cannot repeat round after round.
  watch_one "the deploy helper" "${HELPER_NAME}" || { ensure_helper; confirm_the_helper || true; }
  ((STOPPING == 1)) && break
  watch_one "the build runner" "${RUNNER_NAME}" || {
    ensure_runner
    if [[ -z "${RUNNER_NOT_GONE}" ]]; then
      confirm_the_runner || true
    else
      log "${RUNNER_NOT_GONE}; nothing was swept or started, and it is tried again in ${RESTART_SECONDS}s"
    fi
  }
done
