#!/usr/bin/env bash
#
# THE SANDBOX RUNNER — the container that replaces the two host units
# forge-sandbox-keeper@ and forge-sandbox-runner@ for one project's sandbox.
# Written 24 September 2026, stage 3 of the containerisation rollout gate.
#
# WHAT IT DOES, and it is only these three things:
#
#   1. KEEPS THE SANDBOX AWAKE. A sandbox stops itself about thirty seconds
#      after its last session ends, so this holds one session open doing
#      nothing (what the keeper unit did with `sleep infinity`). The held
#      process is given a distinctive name so this service can end its own
#      hold and nobody else's.
#   2. STARTS THE PROJECT'S OWN BOOTSTRAP INSIDE THE SANDBOX, the way the
#      runner unit did: one session, running the command the project declares,
#      with the settings it needs handed in on the front of the line. This
#      service knows none of those settings by name: it forwards the NAMES
#      listed in SANDBOX_ENV_NAMES and never prints a value. It looks at a
#      value only to refuse one that carries a password (see "nothing
#      credential-shaped is handed into the sandbox" below).
#
#      When that command is the factory's own start script, the release's copy
#      of it, which sits beside this file in the image, is put in place inside
#      the sandbox first, before every start (see "the release's own start
#      script" below). A project's own start command is never touched.
#   3. ON STOP, ENDS THE WORK INSIDE. This is the heart of it. The client runs
#      out here and all the work runs in there, so ending the client ends
#      NOTHING: the bootstrap keeps running inside the sandbox and keeps
#      supervising its services. That is written out at length in the unit this
#      replaces (forge/ops/systemd/forge-sandbox-runner@.service, "WHY
#      ExecStop"), and it cost a whole day of a build serving a mixture of old
#      and new code on 2026-09-11, when four supervisors had piled up inside
#      one sandbox. So a stop signal here goes back through the SAME door the
#      start went through and asks the project's own bootstrap to stop itself —
#      and WAITS for it. Docker's stop grace period has to be long enough for
#      that; the compose file sets it.
#
#      The same stop runs before every restart of the bootstrap session, for
#      the same reason systemd runs ExecStop before every automatic restart: a
#      session that merely dropped has left its supervisor running in there,
#      and starting a second one is how the pile-up happens.
#
#      AND THE STOP HAS TO HAVE WORKED. A stop that ends nonzero, or does not
#      finish inside its timeout, means the work in there may still be running.
#      So nothing is ever started on top of it: the stop is tried a few times,
#      and if it still will not work this service starts nothing and exits
#      non-zero, rather than adding a second supervisor or reporting a clean
#      stop it did not achieve. It is also the reason the stop is made with
#      exactly the settings the start was made with: a bootstrap that picks
#      out its own process record, or its target, from one of those settings
#      would otherwise be asked to stop something else, or nothing at all.
#
# WHAT IT IS NOT. It is not a deploy, it never creates, removes or reconfigures
# a sandbox, and it knows nothing about the project inside it — no language, no
# test runner, no package manager, no layout. It runs one command the project
# declares and stops it again.
#
# WHY THIS ONE CONTAINER TOUCHES THE HOST. Everything else in this bundle talks
# over a declared network to another container. This service talks to the
# SANDBOX DAEMON, which makes the sandboxes and therefore is the host. It is
# given exactly one thing of the host's: that daemon's socket, and the static
# client binary that speaks to it. It publishes no port, joins no network, and
# binds no folder of anybody's. See README.md, "The one service that touches
# the host".
#
# SETTINGS, all names, all from the environment the container was started with:
#
#   SANDBOX_NAME            REQUIRED. The sandbox this service looks after, by
#                           the name the project declares.
#   SANDBOX_BOOTSTRAP       REQUIRED. The command to run inside the sandbox —
#                           the project's own bootstrap, as it is invoked
#                           today.
#   SANDBOX_BOOTSTRAP_STOP_ARGUMENT
#                           The word that bootstrap takes to stop itself
#                           (default: stop). Nothing else about stopping is
#                           known out here: no process names, no ports. If the
#                           bootstrap does not take that word, do not run this
#                           service against it — see README.md.
#   SANDBOX_ENV_NAMES       The names, space or comma separated, to hand to the
#                           bootstrap. Each name that has a value in this
#                           container's environment is passed through with it;
#                           a name with nothing set is left out, and the
#                           bootstrap reports it unset. Values are never logged.
#   SANDBOX_CLIENT          The sandbox client binary (default /usr/bin/sbx).
#   SANDBOX_CLIENT_ARGUMENTS
#                           Anything the client needs before the verb, e.g. a
#                           flag pinning it to the local daemon. Empty by
#                           default.
#   SANDBOX_RESTART_SECONDS The pause before a dropped session is opened again
#                           (default 5).
#   SANDBOX_STOP_TIMEOUT_SECONDS
#                           How long the stop inside the sandbox is given
#                           before it is abandoned (default 45). Keep the
#                           compose file's stop_grace_period comfortably above
#                           it.
#   SANDBOX_STOP_ATTEMPTS   How many times a stop that failed is tried again
#                           before this service gives up (default 3). Keep
#                           attempts times (timeout + pause) below the compose
#                           file's stop_grace_period as well.
#   SANDBOX_STOP_RETRY_SECONDS
#                           The pause between those tries (default 5).
#   SANDBOXES_STORAGE_ROOT  The client's own writable state folder, and the
#                           folder under which it looks for the daemon's
#                           socket at state/sandboxes/sandboxes/sandboxd/
#                           sandboxd.sock. Put it anywhere else and the client
#                           quietly decides it is talking to a hosted service
#                           and complains about authentication.
#   SANDBOX_RECEIPTS_MOUNT  The project's receipts folder, mounted again
#                           before each bootstrap start when a restart has
#                           lost it. Unset: not looked at.
#   SANDBOX_RELEASE_IMAGE   The release image that must be in the sandbox's
#                           own engine before the bootstrap starts. Unset: not
#                           looked at. Never imported here.
#   SANDBOX_NOT_READY_WAIT_SECONDS
#                           How long a refusal of those two waits before it
#                           exits (default 300), so the restart policy does not
#                           call the sandbox client in a tight loop. A stop
#                           signal ends the wait.
#
# EXIT. 0 after a clean stop. 2 when a required setting is missing, or when
# SANDBOX_ENV_NAMES would hand something credential-shaped into the sandbox —
# said in one sentence, at the door, rather than started half-configured. 3 when the
# work inside would not stop: nothing was started on top of it, nothing claims
# to have stopped, and the container comes back under its restart policy to try
# the same stop again.

set -uo pipefail

log() { printf '[sandbox-runner] %s\n' "$*"; }

CLIENT="${SANDBOX_CLIENT:-/usr/bin/sbx}"
NAME="${SANDBOX_NAME:-}"
BOOTSTRAP="${SANDBOX_BOOTSTRAP:-}"
STOP_ARGUMENT="${SANDBOX_BOOTSTRAP_STOP_ARGUMENT:-stop}"
RESTART_SECONDS="${SANDBOX_RESTART_SECONDS:-5}"
STOP_TIMEOUT_SECONDS="${SANDBOX_STOP_TIMEOUT_SECONDS:-45}"
STOP_ATTEMPTS="${SANDBOX_STOP_ATTEMPTS:-3}"
STOP_RETRY_SECONDS="${SANDBOX_STOP_RETRY_SECONDS:-5}"

# The name the held session runs under inside the sandbox, so that this
# service can end its own hold and nothing else. It is not a setting: nobody
# outside this file needs to know it, and two copies of this file looking
# after the same sandbox would be a mistake either way.
KEEPER_HOLD_NAME="forge-sandbox-keeper-hold"

if [[ -z "${NAME}" ]]; then
  log "FATAL: SANDBOX_NAME is not set. This service looks after one sandbox, named by the project it belongs to. Refusing to start."
  exit 2
fi
if [[ -z "${BOOTSTRAP}" ]]; then
  log "FATAL: SANDBOX_BOOTSTRAP is not set. This service runs the command the project declares inside its sandbox, and it has not been told what that command is. Refusing to start."
  exit 2
fi
if [[ ! -x "${CLIENT}" ]]; then
  log "FATAL: the sandbox client is not at ${CLIENT}. It is bound into this container read-only from the machine; see the compose file. Refusing to start."
  exit 2
fi

# The client's own state folder, and the socket under it, are the two things
# learned the hard way (the probe of 24 September 2026). Say plainly which is
# wrong rather than letting the client fall back to a hosted service and
# complain about authentication.
STORAGE_ROOT="${SANDBOXES_STORAGE_ROOT:-}"
if [[ -z "${STORAGE_ROOT}" ]]; then
  log "FATAL: SANDBOXES_STORAGE_ROOT is not set. The client needs a writable folder of its own. Refusing to start."
  exit 2
fi
SOCKET="${STORAGE_ROOT}/state/sandboxes/sandboxes/sandboxd/sandboxd.sock"
if [[ ! -w "${STORAGE_ROOT}" ]]; then
  log "FATAL: ${STORAGE_ROOT} is not writable by this container's user. A fresh volume belongs to root until it is handed over; see README.md. Refusing to start."
  exit 2
fi
if [[ ! -S "${SOCKET}" ]]; then
  log "FATAL: the sandbox daemon's socket is not at ${SOCKET}. The client looks for it at exactly that path under its storage root; anywhere else and it decides it is talking to a hosted service. Refusing to start."
  exit 2
fi

# The client call, once: everything below reaches the sandbox through this.
# SANDBOX_CLIENT_ARGUMENTS is deliberately word-split — it is a list of flags.
# shellcheck disable=SC2206
CLIENT_CALL=("${CLIENT}" ${SANDBOX_CLIENT_ARGUMENTS:-} exec "${NAME}")

# NOTHING CREDENTIAL-SHAPED IS HANDED INTO THE SANDBOX (14 October 2026).
# Whatever crosses here ends up in the settings of the bootstrap's own process
# inside the sandbox, and from there in both factory containers, where the code
# a build runs can read it. The factory's keys stay outside: model calls go
# through the model door on the gateway and memory through the memory door.
# So a name in SANDBOX_ENV_NAMES that looks like a credential stops the start
# here, before the sandbox client is called at all, with one sentence naming
# each setting and never a value. The same rule, word for word, is in the
# bootstrap inside the sandbox (src/forge/cli/deploy_templates/
# sandbox-runner.sh):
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

NAMES_TO_HAND_IN="${SANDBOX_ENV_NAMES:-}"
REFUSED_SETTINGS=()
position=0
for name in ${NAMES_TO_HAND_IN//,/ }; do
  position=$((position + 1))
  reason="$(why_this_setting_may_not_cross "${name}" "SANDBOX_ENV_NAMES" "${position}")"
  if [[ -n "${reason}" ]]; then
    REFUSED_SETTINGS+=("${reason}")
  fi
done
if ((${#REFUSED_SETTINGS[@]})); then
  joined="$(printf '%s, ' "${REFUSED_SETTINGS[@]}")"
  log "FATAL: refusing to start, because no key belongs in the sandbox and SANDBOX_ENV_NAMES would hand these settings in: ${joined%, }. Take them off SANDBOX_ENV_NAMES; the model door and the memory door on the gateway hold the factory's keys outside the sandbox. Nothing was started inside ${NAME}."
  exit 2
fi

# The settings handed to the bootstrap: the NAMES the project declares, each
# with whatever this container's environment has under it. A name with nothing
# set is left out, so the bootstrap's own "setting X: unset" line stays true.
# No value is ever printed here.
ENV_PREFIX=()
FORWARDED=()
SKIPPED=()
for name in ${NAMES_TO_HAND_IN//,/ }; do
  if [[ -n "${!name:-}" ]]; then
    ENV_PREFIX+=("${name}=${!name}")
    FORWARDED+=("${name}")
  else
    SKIPPED+=("${name}")
  fi
done
if ((${#ENV_PREFIX[@]})); then
  ENV_PREFIX=(env "${ENV_PREFIX[@]}")
fi

# THE ONE WAY THE PROJECT'S BOOTSTRAP IS REACHED, built once and used by both
# the start and the stop, so the two cannot drift apart. The stop therefore
# carries exactly the settings the start carried: a bootstrap that finds its own
# process record, or its target, through one of those settings is asked to stop
# the thing it was asked to start, and not something else. It stays an array all
# the way to the client, so a value with spaces in it arrives as one value.
BOOTSTRAP_CALL=("${CLIENT_CALL[@]}" "${ENV_PREFIX[@]}" "${BOOTSTRAP}")

log "sandbox=${NAME} bootstrap=${BOOTSTRAP} client=${CLIENT}"
log "settings handed in (names only): ${FORWARDED[*]:-none}"
log "settings named but not set here: ${SKIPPED[*]:-none}"

STOPPING=0
KEEPER_PID=""
BOOTSTRAP_PID=""

# A sleep a signal can cut short: a plain `sleep` would hold the trap until it
# finished, and a stop is not something to keep anybody waiting for.
nap() {
  local seconds="$1"
  sleep "${seconds}" &
  wait $! 2>/dev/null
}

start_keeper() {
  log "holding the sandbox awake"
  "${CLIENT_CALL[@]}" bash -c "exec -a ${KEEPER_HOLD_NAME} sleep infinity" &
  KEEPER_PID=$!
}

# THE RELEASE'S OWN START SCRIPT (17 December 2026). The factory's start
# script lives inside the sandbox as a copy in the project's clone, at
# deploy/sandbox-runner.sh, and nothing in a release used to refresh that
# copy: on 17 December every sandbox was still running the 20 October one, and
# a setting added to the template the day before reached no runner, so two
# real builds were killed as they started. This file comes from the release
# image, the release's template sits beside it there (the Dockerfile puts it
# there), and this service already has the only door into the sandbox. So
# before every start, which only ever follows a stop that worked, the
# release's copy is put at the path SANDBOX_BOOTSTRAP names.
#
# ONLY THE FACTORY'S OWN FILE, by the rule Forge already uses for it
# (src/forge/factory_files.py, is_shipped_script): SANDBOX_BOOTSTRAP must name
# deploy/sandbox-runner.sh (as it is, or as the end of a longer path), and the
# file there must be absent or carry the factory's header line in its first
# five lines. A project that names any other start command is never written
# to, and a file at that path without the header is the project's own; both
# are left as they are, and the log says so.
#
# NEVER A HALF-WRITTEN SCRIPT. The bytes go in through the client's standard
# input to a NEW file beside the path, which is made executable and has its
# sha256 worked out inside the sandbox; only when that matches the image's
# copy is it renamed onto the path. A rename gives the path a new file, so a
# copy that is somehow still running keeps reading its own bytes, and the
# start script still recognises its own supervisor afterwards, because it
# does that by path and not by contents. A copy that already matches is left
# as it is: renaming identical bytes would change nothing but the file.
#
# AND NEVER A REFUSAL. A failed write, a copy that arrives cut short or
# changed, a tool missing inside, or a session that drops or does not answer
# within SANDBOX_STOP_TIMEOUT_SECONDS: the new file is removed, the log says
# why, and the copy already there is started, as it was before this existed.
# The placement carries no setting, so it has no value to print.
RELEASE_START_SCRIPT="$(dirname -- "${BASH_SOURCE[0]}")/sandbox-runner.sh"
# The header line, word for word as SHIPPED_SCRIPTS in src/forge/factory_files.py
# holds it for sandbox-runner.sh; a test holds the two together.
FACTORY_START_SCRIPT_HEADER="# The sandbox runner bootstrap — the one script that runs INSIDE a repository's"
# The same client call with standard input passed through (-i), as the
# one-off installer deploy/estate/rollout-sandbox sends a file in.
# shellcheck disable=SC2206
PLACE_CALL=("${CLIENT}" ${SANDBOX_CLIENT_ARGUMENTS:-} exec -i "${NAME}")
# What runs inside the sandbox, in the working directory the start runs in, so
# a relative path means the same file to both. It always answers one line,
# which is all that is read back: "placed <the old copy's sha256, or absent>",
# "already", "project-own", or "not-placed <why>".
IFS= read -r -d '' PLACE_INSIDE <<'INSIDE' || true
path=$1; want=$2; header=$3
new="$path.forge-new.$$"
trap 'rm -f -- "$new"' EXIT
trap 'exit 1' HUP INT TERM PIPE
for tool in cat head sed grep sha256sum chmod mv rm; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    cat >/dev/null 2>&1; echo "not-placed the sandbox has no $tool"; exit 0
  fi
done
old=absent
if [ -L "$path" ]; then
  cat >/dev/null; echo "not-placed $path is a link, which is never replaced"; exit 0
fi
if [ -e "$path" ]; then
  if ! head -n 5 -- "$path" 2>/dev/null | sed 's/[[:space:]]*$//' | grep -qxF -- "$header"; then
    cat >/dev/null; echo "project-own"; exit 0
  fi
  old=$(sha256sum < "$path") || { cat >/dev/null; echo "not-placed the copy there could not be read"; exit 0; }
  old=${old%% *}
  if [ "$old" = "$want" ]; then cat >/dev/null; echo "already"; exit 0; fi
fi
case $path in */*) folder=${path%/*} ;; *) folder=. ;; esac
if [ ! -d "$folder" ]; then
  cat >/dev/null; echo "not-placed the folder $folder is not there"; exit 0
fi
cat > "$new" || { echo "not-placed the new copy could not be written"; exit 0; }
chmod 0755 "$new" || { echo "not-placed the new copy could not be made executable"; exit 0; }
got=$(sha256sum < "$new") || { echo "not-placed the new copy could not be read back"; exit 0; }
got=${got%% *}
if [ "$got" != "$want" ]; then
  echo "not-placed the copy that arrived has sha256 $got, not the release's (cut short or changed on the way)"; exit 0
fi
mv -f -- "$new" "$path" || { echo "not-placed the new copy could not be renamed onto $path"; exit 0; }
echo "placed $old"
INSIDE

put_the_release_start_script_in_place() {
  local want answer rc=0
  if [[ "${BOOTSTRAP}" != "deploy/sandbox-runner.sh" && "${BOOTSTRAP}" != */deploy/sandbox-runner.sh ]]; then
    log "${BOOTSTRAP} is the project's own start command, not the factory's start script; it is left as it is"
    return 0
  fi
  if [[ ! -r "${RELEASE_START_SCRIPT}" ]] ||
     ! want="$(sha256sum < "${RELEASE_START_SCRIPT}")"; then
    log "this image has no readable copy of the release's start script at ${RELEASE_START_SCRIPT}; nothing was placed, and the copy already inside ${NAME} is started"
    return 0
  fi
  want="${want%% *}"
  answer="$(timeout "${STOP_TIMEOUT_SECONDS}" "${PLACE_CALL[@]}" \
    sh -c "${PLACE_INSIDE}" forge-place "${BOOTSTRAP}" "${want}" \
    "${FACTORY_START_SCRIPT_HEADER}" < "${RELEASE_START_SCRIPT}" 2>/dev/null)" || rc=$?
  answer="${answer##*$'\n'}"
  case "${answer}" in
    "placed absent")
      log "placed the release's start script at ${BOOTSTRAP} inside ${NAME} (sha256 ${want}); there was none there before" ;;
    "placed "*)
      log "placed the release's start script at ${BOOTSTRAP} inside ${NAME} (sha256 ${want}), in place of the copy that was there (sha256 ${answer#placed })" ;;
    already)
      log "the start script at ${BOOTSTRAP} inside ${NAME} is already the release's (sha256 ${want}); nothing to place" ;;
    project-own)
      log "the file at ${BOOTSTRAP} inside ${NAME} does not carry the factory's header, so it is the project's own start script; it is left as it is" ;;
    "not-placed "*)
      log "the release's start script (sha256 ${want}) was NOT placed inside ${NAME}: ${answer#not-placed }; the copy already there is started instead" ;;
    *)
      log "the release's start script (sha256 ${want}) was NOT placed inside ${NAME}: the placement gave no answer (it ended ${rc}; 124 means it did not finish within ${STOP_TIMEOUT_SECONDS}s); the copy already there is started instead" ;;
  esac
  return 0
}

start_bootstrap() {
  put_the_release_start_script_in_place
  log "starting the project's bootstrap inside the sandbox"
  "${BOOTSTRAP_CALL[@]}" &
  BOOTSTRAP_PID=$!
}

# The stop that is the point of this service: through the same door, with the
# same settings, asking the project's own bootstrap to stop itself, and waited
# for. Returns what the stop returned; 124 is the timeout.
stop_the_work_inside() {
  local rc=0
  log "asking the bootstrap inside ${NAME} to stop, and waiting for it"
  timeout "${STOP_TIMEOUT_SECONDS}" \
    "${BOOTSTRAP_CALL[@]}" "${STOP_ARGUMENT}" || rc=$?
  if ((rc == 124)); then
    log "the stop inside ${NAME} did not finish within ${STOP_TIMEOUT_SECONDS}s; abandoning it (the work may still be running in there)"
  elif ((rc != 0)); then
    log "the stop inside ${NAME} ended ${rc} (the door may be shut: sandbox removed, or the daemon out of reach)"
  else
    log "the work inside ${NAME} has stopped"
  fi
  return "${rc}"
}

# NOTHING IS STARTED ON TOP OF WORK THAT MAY STILL BE RUNNING. Every route to a
# bootstrap start goes through this, and so does the shutdown. A stop that ends
# nonzero or times out is tried again, a bounded number of times with a pause;
# only a stop that really worked lets anything else happen.
require_the_work_inside_to_stop() {
  local attempt=1
  while :; do
    if stop_the_work_inside; then
      return 0
    fi
    if ((attempt >= STOP_ATTEMPTS)); then
      log "the stop inside ${NAME} has now failed ${attempt} time(s)"
      return 1
    fi
    attempt=$((attempt + 1))
    log "trying the stop inside ${NAME} again in ${STOP_RETRY_SECONDS}s (try ${attempt} of ${STOP_ATTEMPTS})"
    nap "${STOP_RETRY_SECONDS}"
  done
}

# The client sessions this container is holding open. Ending them ends NOTHING
# inside the sandbox — that is the whole premise of this file — but it lets this
# process go.
end_the_local_sessions() {
  local pid
  for pid in "${BOOTSTRAP_PID}" "${KEEPER_PID}"; do
    [[ -n "${pid}" ]] && kill "${pid}" 2>/dev/null
  done
  wait 2>/dev/null
  return 0
}

# WHAT HAPPENS TO THE HOLD WHEN THE STOP WILL NOT WORK: it is LEFT IN PLACE, on
# purpose, and that is the only case in which this service leaves it. Releasing
# it would let the sandbox fall asleep about thirty seconds later and cut the
# work off mid-flight without it ever having been asked to stop — the abrupt
# ending this whole file exists to avoid — and it would leave the machine
# looking tidy while the problem was still in there. Left alone, the sandbox
# stays awake, what is running in it can be looked at and stopped properly, and
# the next container's stop does not have to wake the sandbox first. The hold
# runs under one fixed name, so the next release of it ends it and any second
# copy of it together.
#
# The container's restart policy brings this service back, and the first thing
# it does is the same stop again — which is why the sentence below says so.
give_up_because_the_stop_failed() {
  end_the_local_sessions
  log "this service's hold on ${NAME} is being left in place on purpose, so the sandbox stays awake and the work in there can be stopped properly instead of being cut off when the sandbox falls asleep"
  log "FATAL: the work inside ${NAME} would not stop after ${STOP_ATTEMPTS} tries and may still be running in there, so this service has started nothing on top of it and is exiting non-zero rather than reporting a stop it did not achieve; the container's restart policy will bring it back and it will try the same stop again before it starts anything, and if it keeps failing, look inside ${NAME} and stop the project's bootstrap by hand."
  exit 3
}

# End this service's own hold, and only its own: the held process runs under a
# name nothing else uses. Nothing to kill is the ordinary case, not a failure.
release_the_hold() {
  timeout "${STOP_TIMEOUT_SECONDS}" \
    "${CLIENT_CALL[@]}" pkill -f "^${KEEPER_HOLD_NAME}" >/dev/null 2>&1
  log "released this service's hold on ${NAME}"
}

# BEFORE EVERY BOOTSTRAP START: THE SANDBOX MUST BE READY FOR IT (17 October
# 2026, one sandbox per project). Two things do not come back by themselves
# when a sandbox restarts, and the bootstrap cannot fix either from inside:
#
#   SANDBOX_RECEIPTS_MOUNT  the project's own receipts folder, by its path on
#                           the machine, which is also its path inside. It is a
#                           runtime mount (`sbx mount`), which a sandbox keeps a
#                           record of but does not make again after a restart.
#                           When it is not a mount point inside, it is mounted
#                           again here, and checked.
#   SANDBOX_RELEASE_IMAGE   the release image the bootstrap runs, by the name it
#                           has inside the sandbox's own engine. When it is not
#                           there, nothing is started: this service has no
#                           network and no machine engine, so it never imports
#                           an image. The release hands it in, on the machine,
#                           with deploy/estate/hand-release-image-to-sandbox.sh.
#
# Both are off when unset, which is how a supervisor written before them keeps
# working exactly as it did. A refusal exits 2 with one sentence, after ending
# this service's own sessions; the stop just before it has already worked, so
# nothing is left running inside.
SANDBOX_NOT_READY=""
the_sandbox_is_ready_for_the_bootstrap() {
  local receipts="${SANDBOX_RECEIPTS_MOUNT:-}" image="${SANDBOX_RELEASE_IMAGE:-}"
  SANDBOX_NOT_READY=""
  if [[ -n "${receipts}" ]]; then
    if [[ "${receipts}" != /* || "${receipts}" == *"/../"* || "${receipts}" == *"/.." ]]; then
      SANDBOX_NOT_READY="SANDBOX_RECEIPTS_MOUNT must be the receipts folder's absolute path on this machine (it is the same path inside ${NAME}), and it is not"
      return 1
    fi
    if "${CLIENT_CALL[@]}" mountpoint -q "${receipts}" >/dev/null 2>&1; then
      log "the receipts folder ${receipts} is mounted inside ${NAME}"
    else
      log "the receipts folder ${receipts} is not mounted inside ${NAME} (a restart does not bring it back); mounting it again"
      # shellcheck disable=SC2086
      if ! "${CLIENT}" ${SANDBOX_CLIENT_ARGUMENTS:-} mount "${NAME}" "${receipts}" >/dev/null 2>&1 ||
         ! "${CLIENT_CALL[@]}" mountpoint -q "${receipts}" >/dev/null 2>&1; then
        SANDBOX_NOT_READY="the receipts folder ${receipts} could not be mounted inside ${NAME}, and the bootstrap would refuse without it. Check that the folder exists on this machine, then mount it by hand with: sbx mount ${NAME} ${receipts}"
        return 1
      fi
      log "the receipts folder ${receipts} is mounted inside ${NAME} again"
    fi
  fi
  if [[ -n "${image}" ]]; then
    if [[ -n "${FORGE_IMAGE:-}" && "${FORGE_IMAGE}" != "${image}" ]]; then
      SANDBOX_NOT_READY="SANDBOX_RELEASE_IMAGE names ${image}, but the bootstrap would be handed FORGE_IMAGE=${FORGE_IMAGE}. They must name the same release image. Fix the supervisor's settings"
      return 1
    fi
    if ! "${CLIENT_CALL[@]}" docker image inspect --format '{{.Id}}' "${image}" >/dev/null 2>&1; then
      SANDBOX_NOT_READY="the release image ${image} is not in the sandbox ${NAME}'s own Docker engine, or that engine did not answer. This service never imports an image. Hand it in on the machine with deploy/estate/hand-release-image-to-sandbox.sh ${NAME}, then restart this service"
      return 1
    fi
    log "the release image ${image} is in ${NAME}'s own engine"
  fi
  return 0
}

# THE REFUSAL WAITS BEFORE IT EXITS. Under the restart policy every exit
# comes straight back and asks the sandbox client again, and a client asked
# over and over in a tight loop is what crashed the machine's sign-in keyring
# before (no sandbox client calls in a fast loop). So the refusal waits,
# without calling anything, for SANDBOX_NOT_READY_WAIT_SECONDS (default 300),
# and a stop signal cuts the wait short.
NOT_READY_WAIT_SECONDS="${SANDBOX_NOT_READY_WAIT_SECONDS:-300}"
refuse_because_the_sandbox_is_not_ready() {
  if [[ -n "${KEEPER_PID}" ]]; then
    release_the_hold
  fi
  end_the_local_sessions
  log "FATAL: ${SANDBOX_NOT_READY}. Nothing was started inside ${NAME}."
  if [[ ! "${NOT_READY_WAIT_SECONDS}" =~ ^[0-9]+$ ]]; then
    NOT_READY_WAIT_SECONDS=300
  fi
  if ((STOPPING == 0 && NOT_READY_WAIT_SECONDS > 0)); then
    log "waiting ${NOT_READY_WAIT_SECONDS}s before exiting, so the restart policy does not ask the sandbox client again straight away; a stop ends the wait"
    # One second at a time, so a stop that arrives at any moment (even just
    # before a wait begins) ends the wait within a second, and no sleep of
    # this service is left behind holding its output open.
    local waited=0
    while ((STOPPING == 0 && waited < NOT_READY_WAIT_SECONDS)); do
      nap 1
      waited=$((waited + 1))
    done
  fi
  if ((STOPPING == 1)); then
    log "asked to stop while refusing; nothing was started"
    log "stopped"
    exit 0
  fi
  exit 2
}

on_stop_signal() {
  if ((STOPPING == 1)); then return; fi
  STOPPING=1
  log "asked to stop"
}
trap on_stop_signal TERM INT

# ONCE, BEFORE THE FIRST START: ask whatever is already running inside to stop.
# The unit this replaces got this for free, because systemd runs ExecStop even
# when the client was killed; a container gets no such courtesy. So a container
# that died without stopping — killed, or the machine went down — and is started
# again would otherwise start a SECOND supervisor beside the one still running
# inside (the second review of 24 September 2026 produced exactly that against
# a bootstrap with no lock of its own). Nothing running inside is the ordinary
# case, and the bootstrap's stop says so and exits; that is not a failure. A
# stop that will not work IS one, and then nothing starts.
require_the_work_inside_to_stop || give_up_because_the_stop_failed
# A stop signal that arrived WHILE that first stop was being retried means
# nothing should start at all: the same guard the two later routes have (the
# third review of 24 September 2026 caught this one starting a project's whole
# stack only to tear it straight down again, inside the grace period).
if ((STOPPING == 1)); then
  log "asked to stop before anything was started; nothing to do"
  log "stopped"
  exit 0
fi
the_sandbox_is_ready_for_the_bootstrap || refuse_because_the_sandbox_is_not_ready
start_keeper
start_bootstrap

while ((STOPPING == 0)); do
  died=""
  wait -n -p died "${KEEPER_PID}" "${BOOTSTRAP_PID}"
  rc=$?
  ((STOPPING == 1)) && break
  if [[ -z "${died}" ]]; then
    # A signal we handle, or nothing left to wait for. Round the loop.
    ((rc > 128)) && continue
    log "no session left to wait for; starting both again"
    nap "${RESTART_SECONDS}"
    ((STOPPING == 1)) && break
    # Both sessions are gone out here, which says nothing about what is still
    # running in there: the same stop, and it has to have worked.
    require_the_work_inside_to_stop || give_up_because_the_stop_failed
    ((STOPPING == 1)) && break
    the_sandbox_is_ready_for_the_bootstrap || refuse_because_the_sandbox_is_not_ready
    start_keeper
    start_bootstrap
    continue
  fi
  if [[ "${died}" == "${BOOTSTRAP_PID}" ]]; then
    log "the bootstrap session ended ${rc}"
    # A NON-ZERO STATUS HERE IS LOGGED AND HANDLED LIKE ANY OTHER ENDING, and
    # it cannot loop fast: the stop below has to work first, and then there is
    # the pause. From 24 September 2026 the shipped bootstrap answers 4 when it
    # refuses to start because a supervisor of that checkout is already running
    # in the sandbox — which on this path cannot happen, because the stop above
    # succeeded before anything was started and succeeds again before anything
    # is started here. If it ever does appear in these logs, the sandbox holds
    # a supervisor this service did not start and nothing more should be
    # started on top of it, which is exactly what happens below.
    #
    # Before opening another one: the session ending out here left the
    # supervisor running in there. Starting a second is the pile-up, so the
    # stop has to have worked before another one is opened.
    require_the_work_inside_to_stop || give_up_because_the_stop_failed
    ((STOPPING == 1)) && break
    nap "${RESTART_SECONDS}"
    ((STOPPING == 1)) && break
    the_sandbox_is_ready_for_the_bootstrap || refuse_because_the_sandbox_is_not_ready
    start_bootstrap
  elif [[ "${died}" == "${KEEPER_PID}" ]]; then
    # Only the hold is opened again here. The bootstrap's own session is still
    # up, so nothing is being started on top of it and no stop belongs here.
    log "the hold on ${NAME} ended ${rc}"
    ((STOPPING == 1)) && break
    nap "${RESTART_SECONDS}"
    ((STOPPING == 1)) && break
    start_keeper
  fi
done

# The stop, in order: end the work inside first, then let the sandbox sleep.
# If the work inside will not stop, this says so and exits non-zero: `docker
# compose stop` and `docker ps` then show the truth instead of a tidy 0, and
# the hold stays (see above) so the sandbox does not fall asleep on top of it.
require_the_work_inside_to_stop || give_up_because_the_stop_failed
release_the_hold
end_the_local_sessions
log "stopped"
exit 0
