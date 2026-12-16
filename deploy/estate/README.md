# The estate bundle — the only thing a new machine clones

*Written 24 September 2026, stage 4a of the containerisation rollout gate.*

This folder starts the factory's own services on a clean machine — a laptop or
a cloud machine — from one set of files and one env file. It carries no
machine's address, no home path and no checkout. One service, the model door,
runs on the host's network, and *The model door* below says why; the Git door,
when its profile is switched on, does the same for the same reason (*The Git
door*), and so does the web door (*The web door*); nothing else does.

## Supported first start and publisher host policy

Use the complete estate only. Choose these values once; paths must be absolute,
the project must be explicit, and this release supports only the local rootful
Docker socket. Context, TLS, remote and rootless selections refuse.

```bash
export FACTORY_ESTATE_DIR=/absolute/release/deploy/estate
export FACTORY_ESTATE_ENV=/absolute/operator/estate.env
export FACTORY_ESTATE_PROJECT=chosen-project
export DOCKER_HOST=unix:///var/run/docker.sock
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH
"$FACTORY_ESTATE_DIR/publisher-host-policy" describe --project "$FACTORY_ESTATE_PROJECT"
# Put its FORGE_PUBLISHER_BRIDGE value in FACTORY_ESTATE_ENV and complete the
# existing public settings, volumes, secrets and immutable image prerequisites.
sudo "$FACTORY_ESTATE_DIR/publisher-host-policy" install --docker-host "$DOCKER_HOST" --env-file "$FACTORY_ESTATE_ENV" --project "$FACTORY_ESTATE_PROJECT"
sudo /usr/local/libexec/forge-publisher-host-policy verify --docker-host "$DOCKER_HOST" --env-file "$FACTORY_ESTATE_ENV" --project "$FACTORY_ESTATE_PROJECT"
sops exec-env "$NATS_SECRETS_FILE" '"$FACTORY_ESTATE_DIR/estate-check" host --env-file "$FACTORY_ESTATE_ENV" --project "$FACTORY_ESTATE_PROJECT"'
```

For local bus mode, after that successful preflight, use exactly:

```bash
sops exec-env "$NATS_SECRETS_FILE" 'docker compose --env-file "$FACTORY_ESTATE_ENV" --project-name "$FACTORY_ESTATE_PROJECT" -f "$FACTORY_ESTATE_DIR/compose.yaml" up -d'
```

For external bus mode, preserve the existing BUS_MODE, COMPOSE_FILE and profile
contract and use exactly:

```bash
sops exec-env "$NATS_SECRETS_FILE" 'docker compose --env-file "$FACTORY_ESTATE_ENV" --project-name "$FACTORY_ESTATE_PROJECT" -f "$FACTORY_ESTATE_DIR/compose.yaml" -f "$FACTORY_ESTATE_DIR/compose.external-bus.yaml" up -d'
```

Sandbox participation remains the COMPOSE_PROFILES choice in that same env.
These generic commands are clean-install walks. The signed cutover keeps its
existing named service groups and admissions closed until its receipt and
marker gates pass.

The helper owns one inet OUTPUT table for the derived stable bridge and TCP
8711. Its first ordered rule returns conntrack reply traffic, preserving
publisher-initiated Git replies; its second counts and drops all other matching
host output. It owns no FORWARD rule and no general firewall configuration.
Persistent install writes a root-owned static binding and makes the owned target
docker.service require its oneshot loader before Docker starts. A loader failure
can therefore prevent that daemon and its containers from starting. The loader
never queries Docker, and install or verify never cycles Docker, nftables or a
loader unit. The explicitly authorised fixture-only --runtime-only form records
boot NOT CHECKED and creates no Docker dependency.

Before project removal, remove its publisher container, network and autostarting
definition, then run publisher-host-policy remove with the same endpoint and
project. Removal first clears only that project's Docker dependency, proves the
reverse requirement is gone, and removes only its table and config. It retains
a second project and the shared installed helper and unit template.

The measured defect was an ordinary UID 1000 host request reaching TCP 8711.
The host policy closes that path. Actual nft syntax/kernel install, host traffic,
publisher Git egress, sandbox/LAN origin matrix, restart, daemon and machine boot
qualification remain rollout gates after source review.

**Forge owns it because Forge is the factory's coordinator.** The estate is
what the coordinator needs around it in order to work, so the list of those
parts belongs with the coordinator, in the same repository and at the same
release. As the estate grows to the memory service and the Slack front door,
those do **not** get copied in here: each of them has a compose file in its own
repository, and this file composes that one, exactly as it composes Forge's own
two today. One description of each service, in the repository that owns it.

## What is here

| File | What it is |
|---|---|
| `compose.yaml` | composes Forge's two compose files and adds the bus, the one-shot that provisions it, the one-shot that says the bus is ready, the memory service's two containers, the model door, the Slack front door with its bus gateway, and the watch that says whether that door is really carrying traffic |
| `web-door.py` | the web door: web search and public pages for the factory's agents, standard-library Python, bound read-only into the stock Python image. Behind the `web-door` profile |
| `model-door.cfg` | the model door's settings: where it listens, the key it puts on every call, and the model router it passes calls to. Bound read-only into the door |
| `compose.external-bus.yaml` | the overlay for **external bus mode** — the estate started against a bus that is already running and belongs to somebody else. *Whose bus is it* below says when |
| `.env.example` | every setting name the whole estate needs, with no machine's values. Copy to `.env` |
| `estate-pins.conf` | what the estate's own two images are built from, and the digests of the stock HAProxy image the model door runs as it is and of the stock Python image the web door runs. Part of the release, never edited per machine. Not named `.env`, because this repository ignores the whole `.env` family as a secrets fence and these are pins, not secrets |
| `build-estate-images.sh` | builds those two images, and fills the volume holding the bus's own config, from the bus repository at its pinned commit |
| `provisioner/Dockerfile` | the small tool image the estate's own scripts run in: the NATS project's tool image plus `bash`, carrying the read-only bus comparison and the gateway watch |
| `provisioner/compare-bus-with-definitions.sh` | that comparison. It reads a bus's own monitoring route and the pinned definitions and compares them field by field. It never writes to a bus |
| `provisioner/gateway-watch.sh` | the gateway watch — the named replacement for the retired host alarm. Reads the bus, the gateway's heartbeat and the gateway container's log, reports each separately, and tells somebody once when one of them is not right. It restarts nothing |
| `estate-check` | the checks, one sentence per item |
| `factory-hello` | asks the coordinator what it can reach, with the address it used |

`settings.example.yaml` — the coordinator's own settings file — is **Forge's**,
in `../compose/`, and is referenced from here rather than copied.

## Walk (a): a clean local machine

1. **Install Docker**, with **Docker Compose 5.0.0 or later** (the factory's
   machine runs v5.2.0), and `sbx` if this machine will look after a
   project's sandbox. `compose.yaml` includes Forge's own compose file and
   adds to its coordinator service; every Compose 2.x release refuses that
   with "services.coordinator conflicts with imported resource" (checked on
   27 October 2026 with 2.38.2, 2.39.4 and 2.40.3).
2. **Clone this bundle.** No product repository is cloned: the factory's code
   is in the release images, and a project's code lives in its own sandbox.
3. **Build the estate's own two images and fill the bus's volume:**
   `./build-estate-images.sh`. It fetches the bus repository from GitHub at the
   commit `estate-pins.conf` pins, builds the bus from **the bus repository's
   own Dockerfile**, builds the one-shot, and puts the bus's config and
   provisioning scripts into a volume. The five release images (`forge`,
   `forge-publisher`, `fleet-memory-mcp`, `fleet-memory-relay` and `jarvis`) come from
   `../../scripts/build-release-image.sh` or from a registry.
4. **`cp .env.example .env`** and fill in the lines marked CHANGE THIS: the
   factory gateway address, the two sandbox ports, and the paths of the secret
   files. Put the secret files where it says — **and put them there before
   `up`**: a path that does not exist when a container starts is created by
   Docker as an empty folder owned by root, in the wrong place, and the service
   then refuses a folder where it wanted a file. Two reviews met this on
   25 September 2026 with the publisher's two paths under `/etc/factory/`.
5. **Put the coordinator's settings file on the settings volume.** Copy
   `../compose/settings.example.yaml`, fill in the project's `org/name` and its
   sandbox's name, and put it on the `forge-settings` volume as `forge.yaml`.
   Nothing writes that volume at run time; it is mounted read-only.
6. **Install and verify the publisher host policy, then run host preflight**,
   using the absolute env, explicit project and local Docker endpoint in the
   supported first-start sequence above. It exits non-zero if any item is unmet.
7. **Start the complete estate** with the exact local-bus command above.

   On a machine that looks after a project's sandbox, **change the env file's
   profiles line to `COMPOSE_PROFILES=local-bus,sandbox`** — do not pass
   `--profile sandbox` on the command line. Checked on Compose v5.2.0 on
   26 September 2026: `--profile` **replaces** the env file's profiles rather
   than adding to them, so `--profile sandbox` in local mode takes the bus and
   the provisioner out of the project. It fails loudly rather than quietly —
   Compose refuses the project outright, because `bus-ready` then names a
   service that is not there — but the line to change is the env file's.
8. **`./estate-check services`** — from an ordinary shell. Reading a running
   estate needs no password: the passwords reach the bus as files, so the
   bundle renders without them, and the one thing this check asks the bus
   itself goes over the bus's own monitoring route, which takes no credential.
9. **`./factory-hello`** — also from an ordinary shell. One line each for the
   bus, the answer service, the publisher and the two addresses into a
   project's sandbox, with the address it used on every line.

**Which of the four need a secret:** the start does, and the host check does
because it checks the values are there. The last two do not. Before 24
September's review all four did, because eight password names were interpolated
into the compose file with `:?` and every command that had to render it refused
in a clean shell — a reviewer ran steps 8 and 9 exactly as written against a
completely healthy estate and was told the coordinator was not running and the
bus was not in the estate. Both were. Neither tool could tell "this would not
render" from "that service is down"; both now say which, in those words.

## How the bus's passwords travel, and why no log has one in it

The bus has nine account passwords (the ninth, `DASHBOARD_APPROVE_NATS_PASSWORD`,
since 19 October 2026). They live encrypted in one file, they are
never in any file in this bundle, and `sops exec-env` puts them into the
environment of the `docker compose` command as a child process. From there:

- **each one goes to the bus as a file** under `/run/secrets`, and a four-line
  wrapper puts them into the environment of the bus's own entrypoint *process*.
  They are not in the container's declared environment, where `docker inspect`
  shows them to anybody who can reach the Docker daemon. The bus repository's
  own compose file does put them there; this is the one thing the estate does
  differently from it, and the bus's entrypoint cannot tell;
- **the one-shot that provisions the bus never holds one.** Its address is a
  plain `nats://nats:4222` with no credential, and the provisioning account's
  password arrives as a file and is written into the `nats` client's own
  context file. That is what fixed the blocker this bundle's review found on 24
  September 2026: the bus repository's two provisioning scripts *print* the
  address they are given, so an address of the usual
  `nats://user:password@host` form put the password into the one-shot's
  container log at every start, on every machine, and container logs routinely
  leave a cloud box. Nothing was ever exposed — the bundle is not rolled out,
  and only throwaway passwords ever went through it. Anything either script
  prints is passed through a redaction step as well, which is a second line of
  defence and not the fix;
- **one is still in a container's environment**: the coordinator's
  `FORGE_NATS_URL`, which carries the `forge` account's password because
  Forge's own code reads its bus address from that one setting. That is Forge's
  code to change, not this bundle's, and it is listed with the rollout
  preconditions below.

### The dashboard's answer password

Since 19 October 2026 the factory dashboard can answer Forge's cards (design:
factory-dashboard `docs/architecture/approvals-from-the-dashboard-2026-10-19.md`).
It posts each answer as its own bus account, `dashboard_approve`, which may
publish only on `agents.approval.forge.*.response` and may subscribe to nothing
(a plain publish and flush needs no subscription, and `_INBOX.>` would be every
client's replies). Its password is the ninth of the bus's account passwords, under
the name `DASHBOARD_APPROVE_NATS_PASSWORD` in the same encrypted file, and the
bus is handed it as a file exactly like the other eight.

The dashboard is not part of this estate (its compose file lives in the
factory-dashboard repository), so it never reads the bus's secret. It keeps
**its own copy as a file**, by this convention:

- **Where:** `dashboard_approve_nats_password` in the dashboard's config folder,
  `${FACTORY_DASH_CONFIG_DIR:-$HOME/.config/factory-dashboard}`, beside its
  `accounts.yaml` and `session_secret`. The board already mounts that folder
  read-only at `/config`, so inside the board the file is
  `/config/dashboard_approve_nats_password`, and the dashboard's own setting
  names that path. Mode `0600`, owned by the account the dashboard runs as:
  the step below writes a fresh `mktemp` file (always `0600`) and renames it
  over the old copy, so a stale `0644` file cannot keep its mode.
- **How it is written:** from the encrypted file, by a shell builtin inside
  `sops exec-env`, so the value is never on a command line and never printed:

  ```bash
  sops exec-env "$NATS_SECRETS_FILE" 'umask 077; d="${FACTORY_DASH_CONFIG_DIR:-$HOME/.config/factory-dashboard}"; t=$(mktemp "$d/.dashboard_approve_nats_password.XXXXXX") && printf %s "$DASHBOARD_APPROVE_NATS_PASSWORD" > "$t" && mv -f "$t" "$d/dashboard_approve_nats_password"'
  ```

- **When it changes:** the bus repository's `scripts/rotate-nats-password.sh
  --account DASHBOARD_APPROVE` prints this same step after the bus has been
  restarted with the new value; then the dashboard's board is restarted, unless
  the dashboard reads the file at each send.
- **Nothing in this estate needs the file.** Without it only the dashboard's
  answers stop; the bus and every other service carry on.

**Release order when the bus gains a password** (as it did here):

1. **Add the new key to the encrypted file first** (`DASHBOARD_APPROVE_NATS_PASSWORD`
   in `$NATS_SECRETS_FILE`, and in the bus repository's own broker file if that
   broker is the one running). An extra variable is harmless to the old image.
2. **Then move the bus pin and rebuild, and recreate the bus, as one step**: in
   local-bus mode, `BUS_REPOSITORY_COMMIT` in `estate-pins.conf`, then
   `./build-estate-images.sh` (the image and the `bus-source` volume come from
   the same pin), then the start command, in an idle window. For a bus run from
   the bus repository's own checkout: pull, `up -d --build --force-recreate nats`.
3. **Never `git pull` on its own** in a bus checkout. That compose file mounts
   `./config/accounts` from the checkout while the entrypoint's password list is
   built into the image, so an old image with the new template refuses to start
   at its next restart or reboot.

## Memory — what the factory remembers

**What it is.** The factory's memory across sessions and across builds: what was
decided, what a build found, what was said about a repository last week. Without
it every session starts from nothing.

**Two containers, because it does two things.**

- **`memory`** answers questions over MCP. It is the memory repository's
  resident service, and **its caller is a Claude session**, from outside the
  estate. Inside the estate it is reached at the service name `memory`; a
  project's sandbox is a separate small machine and reaches it at the factory
  gateway address, which is why it is the third and last published port here;
- **`memory-relay`** listens on the bus and writes what it hears into the store.
  It **publishes nothing** — nothing calls it — and it keeps one small file of
  its own, in its own volume, saying when it started and when it last wrote
  something. That file is the only sign of life it gives, because a clean write
  is completely silent: the memory flywheel once went dark for a month and
  nothing said so.

**The coordinator has a memory of its own, and it is NOT the service above.**
Forge reads the factory's memory itself, at gate time, **straight out of the
store** — it does not ask the `memory` service, and no Forge code reads
`FLEET_MEMORY_URL` at all. So there are two paths to memory here: a Claude
session's, through the service, and the coordinator's, through the database.
They use the same store and nothing else in common.

That matters because of what happens when the coordinator is not told about it.
Forge reads five names (`FLEET_MEMORY_ENABLED`, `FLEET_MEMORY_PG_DSN`,
`FLEET_MEMORY_EMBED_URL`, `FLEET_MEMORY_EMBED_MODEL`,
`FLEET_MEMORY_EMBED_DIMS`), and with them unset it does not refuse: it logs one
line — `memory: OFF` — gives the gate an empty reader, and carries on answering
its health route perfectly. **Until 25 September 2026 this bundle set none of
them**, so an estate brought up from it had a memory service answering, every
check passing, and a coordinator remembering nothing. Replacing the live
coordinator with it would have turned the factory's memory off and said nothing
— which is this file's own sentence about the flywheel going dark for a month,
happening again.

So now: `.env` **has to say** `FLEET_MEMORY_ENABLED=true` or `false` (there is
no default, and the coordinator refuses to start on anything else), the store's
address reaches the coordinator as the same **file** the two memory containers
get, the three embedding lines are the same three values, and **`estate-check
services` item 8c-forge** reads the coordinator's own memory line out of its own
log. Item 8c — the service answering — never was evidence that anything in the
estate used memory, and it is not now; 8c-forge is.

**What changed on 25 September 2026.** Both of them ran on the **host's own
network**, and the relay bound a folder under a home directory
(`~/.local/state/fleet-memory`). The design's inventory row says what that was:
habit. They now sit on the `factory` network like everything else, the relay's
folder is the named volume `memory-state` with the relay as its one writer, and
the marker's path inside the container is a setting rather than a guess.

**Its database is outside this estate.** It is a Postgres with pgvector, on
another machine, and this bundle reaches it at an **address** — one it never
writes down, because that address carries the store's password in it. The
address arrives the way the bus's account passwords do, from a child process,
and compose hands it to the two containers as a **file**; a small wrapper puts
it into the environment of each service's own process and nowhere else. It is in
no file here, no image, no container's declared environment and nothing either
service prints. **Where that database should live is an open question the design
has not answered** — it is not in the estate, it is not in the two walks, and a
clean machine reaches the existing one or is given one of its own. That is the
largest thing still outstanding about memory.

**What is deliberately not here:** the database above, and the **embedding
service** (the model that turns text into the numbers the store searches on).
Both are addresses in `.env`. The embedding service is a model seat, and model
seats are out of this gate by the same rule as the others: the GPU is where the
GPU is, and on another machine it is a line in the env file.

**Two things about the two memory images, said here rather than left to be
found.**

- **They are built on a newer Python than the ones running today.** A release
  refuses a Dockerfile that pins no base digest, so the memory repository's two
  Dockerfiles gained the release's one base digest on 25 September 2026 — and
  that digest is **Python 3.14.4**, where the images running today were built
  from a floating `python:3.12-slim` and are on **3.12.13**. That is a
  two-minor-version jump, and it arrives for anybody who rebuilds fleet-memory
  from its own compose file as well. It was tested, not assumed: the package
  installs, both entry modules import, and a real message went end to end on
  3.14. But it is a change of its own and should not be read as only a pin.
- **They run as an ordinary user, uid 1000, not root** (fleet-memory ee7c2777,
  16 October 2026), and `/var/lib/fleet-memory` is made in the relay's image owned
  by that user, because Docker fills a fresh named volume from what the image has
  at that path, ownership included. `../../scripts/verify-fleet-memory-image.sh`
  checks it in every release build. A volume written while the relay ran as root
  needs one ownership change, with the relay stopped, before the first start of
  the new image; the release runbook carries the step.

## The model door

**What it is.** `model-door` is how a project's sandbox reaches the model
router without holding a key (14 October 2026). Anything a build runs in the
sandbox can read whatever the sandbox's containers are given, so they are given
no model key at all: their `OPENAI_API_KEY` is the fixed placeholder
`no-key-the-model-door-adds-it`. The door is a stock HAProxy at the gateway
address. It replaces whatever key a caller sends with its own and passes the
call to the model router on this machine's loopback. Its settings are
`model-door.cfg`.

**What it needs.**

- `SANDBOX_MODEL_KEY`, a model-router key minted for the door alone. It is a
  secret: keep it in the estate's encrypted secrets file and start the estate
  the supported way (above), so it reaches Compose only as a value in the
  command's environment. Compose hands it to the door as a file under
  `/run/secrets`, and the door's entry shell puts it into HAProxy's own process.
  It is in no file in this bundle and in no declared setting, so `docker
  inspect` does not show it. The door refuses to start if the file is missing,
  blank, or has spaces or line breaks in it.
- `MODEL_DOOR_PORT` in the env file (31823 in the example). The door listens on
  `FACTORY_GATEWAY_ADDRESS` and that port only: `compose.yaml` builds the
  address from the two, and the entry shell parses it and refuses anything but
  one specific IPv4 or IPv6 address and port (every spelling of "every
  address", such as `0`, `0.0.0.0` or `[::]`, included).
- `FACTORY_MODEL_DOOR_IMAGE`, the pinned HAProxy image, which must agree with
  `estate-pins.conf`.

**Why it is on the host's network.** The model router listens on this machine,
and a guard refuses Docker's bridges on its port, so the door reaches it on the
loopback, which only the host's network has. The door publishes nothing. The
machine's own guard must admit only the sandbox's machine to `MODEL_DOOR_PORT`,
as it does for the answer service's and the memory service's ports.

**How it is hardened.** It runs as the image's own unprivileged user with every
capability dropped and no way to gain one. It is not marked read-only, because
Compose will not hand a secret read from the environment to a read-only
service; that user can write only in `/tmp` and `/var/tmp`, and HAProxy writes
nothing.

**In a sandbox,** `OPENAI_BASE_URL` and `GUARDKIT_QAV_SHADOW_URL` are
`http://<gateway address>:<MODEL_DOOR_PORT>`, and the sandbox's network list
must allow that address and port.

## The Git door

**What it is.** `git-door` is how a project's sandbox reads a **private**
GitHub repository without holding a credential (17 October 2026; design
"Building production features from a signed-off prototype", section 2.8). The
sandbox fetches every project itself and is given no GitHub credential, so on
its own it can read public repositories only. The door is the same stock
HAProxy as the model door, at the gateway address. It allows exactly git's two
read requests, `GET /<owner>/<name>.git/info/refs?service=git-upload-pack` and
`POST /<owner>/<name>.git/git-upload-pack`, and only for repositories on its
allow-list. Everything else gets 403, a push (`git-receive-pack`) included. It
drops whatever credential a caller sent, adds its own read-only token, and
passes the request to `github.com:443` with the certificate and the name
checked. Its settings are `git-door.cfg`. It is **off** until `git-door` is
added to `COMPOSE_PROFILES` in the env file.

**Its two inputs.**

- `GIT_DOOR_TOKEN`, a fine-grained GitHub token: owner `guardkit`, Contents and
  Metadata read-only (either all repositories, with the allow-list limiting what
  is read, or only the named ones). It is a secret: keep it in the estate's
  encrypted secrets (fleet-secrets) and start the estate the supported way, so
  `factory-up.sh` passes it to Compose only as a value in the command's
  environment through `sops exec-env`, exactly as `SANDBOX_MODEL_KEY` is.
  Compose hands it to the door as a file under `/run/secrets`; the entry shell
  builds the Basic header from it for HAProxy's own process. It is in no file
  in this bundle and in no declared setting, and the door refuses to start if
  it is missing, blank, or has spaces or line breaks in it.
- The allow-list: the file `GIT_DOOR_REPOS_FILE` names (in the example
  `/etc/factory/git-door.repos`), one `<port>/<owner>/<name>` per line, blank
  lines and `#` comments left out. It names private repositories, so it is a
  file of the machine, never in this bundle. It is bound read-only. The door
  refuses to start without it, with a line of any other shape, with a port it
  does not listen on, with one repository listed for two ports, or with no
  repository on it.

**One port per sandbox** (design "One sandbox per project", 17 October 2026).
Each project's sandbox reaches the door on a port of its own, 31830 + its slot
number (`forge.config.sandbox_slots`), and the door looks each request up by
the port it arrived on, so a repository listed as `31831/<owner>/<name>` is
read through port 31831 and refused on every other port. `GIT_DOOR_PORTS` is
the comma-separated list of those ports (`31831` in the example); the door
listens on `FACTORY_GATEWAY_ADDRESS` and each of them only, every one parsed as
the model door's port is. The single `GIT_DOOR_PORT` of before is still read
when `GIT_DOOR_PORTS` is unset; the allow-list's lines take the port in either
case. The shared sandbox from before, `api-test-deploy`, has no port on the
door, so it can never read a private repository. `FACTORY_GIT_DOOR_IMAGE` is
the same pinned image as the model door's, held to `estate-pins.conf`.

**The live steps, each with the owner's word, none done by this bundle.**

1. Make the token in the browser and store it in fleet-secrets as
   `GIT_DOOR_TOKEN`, without printing it; `factory-up.sh` then passes it in.
2. Write the allow-list file and set `GIT_DOOR_PORTS` and `GIT_DOOR_REPOS_FILE`
   in the env file; add `git-door` to `COMPOSE_PROFILES`.
3. This machine's guard admits only the sandbox's machine to each of
   `GIT_DOOR_PORTS`, as it does for `MODEL_DOOR_PORT`.
4. Each sandbox's `sbx` network rules allow `<gateway address>:<its own
   port>` and no other door port: `rollout-sandbox` adds that one rule, beside
   the model door's, whenever `GIT_DOOR_PORT` is set in the env file it is
   given for that sandbox (and refuses a port that is another door's); with it
   unset, the rollout is as before. A slot sandbox's own env file sets
   `GIT_DOOR_PORT=31830+k` and `FLEET_MEMORY_SANDBOX_PORT=31850+k` for its slot
   *k*, and is never this estate's env file (whose `GIT_DOOR_PORTS` and
   `FLEET_MEMORY_SANDBOX_PORT` name the doors for every sandbox and for the
   shared one).
5. The sandbox's entry in the coordinator's `forge.yaml` names its door as
   `planning.sandboxes.<owner>/<name>.git_door: http://<gateway address>:<its
   port>/`, written as the address itself (`forge register-repo --slot <k>`
   writes it). The single `planning.git_door` is for an
   estate with one sandbox, and is left unset once any sandbox has its own.
6. The same entry, in the coordinator's and the sandbox's settings, names the
   sandbox's own review-preview ports, `preview_ports: [8950+10k, 8951+10k]`
   (slot 5's are 9001 and 9002: no preview takes a service's port, and 9000 is
   the embedder's)
   (`register-repo --slot <k>` writes them; running it again adds them to an
   entry registered before 18 October 2026 and changes nothing else). They
   replace the published ports in the project's deploy profile, which cannot
   know its sandbox: preview slot *i* uses the *i*-th port with the profile's
   own internal port, there are as many slots as the smaller of the two
   counts, and the card's link is `https://<review_preview.public_host>:<port>`.
   A sandbox of its own whose entry names none is refused with a plain reason.
   The shared sandbox names none and keeps its profiles' ports, except a port
   another sandbox names. Whatever serves `public_host` must forward each
   slot's two preview ports to the sandbox machine's loopback, as it does the
   shared sandbox's 8950 and 8951.

**Adding a repository.** In this order, because register-repo reads the
repository through the door and stops if the door refuses it:

1. Add the line `<31830 + k>/<owner>/<name>` to the allow-list file, add the
   port to `GIT_DOOR_PORTS` if it is not there, and restart the door
   (`docker compose ... up -d git-door`).
2. Register it into its own sandbox with
   `forge register-repo <owner>/<name> --github https://github.com/<owner>/<name>
   --slot <k> --sandbox-clone <its workspace clone> --via-git-door --publish
   --publish-credential-name <its deploy key>` (add `--sandbox-ssh <host>` when
   the sandboxes are on another machine). The Forge image carries no ssh
   client, so run register-repo / unregister-repo with `--sandbox-ssh` from a
   checkout of the same commit on the coordinator machine, not inside the
   image. The sandbox is named after the
   project, and its receipts folder is
   `/var/lib/forge-project-receipts/<sandbox name>` in the coordinator unless
   `--receipts-root` says otherwise. The project's fetch address is recorded as
   `<its sandbox's git_door><owner>/<name>.git`, and the sandbox's read goes
   through the door. The check clone on this machine reads the repository with
   the route's own deploy key, so a private repository needs that key.

**What it does not do.** Product code in the sandbox can read any repository on
the allow-list through the door, as it can use the model door. That is why the
factory is meant to publish only to private repositories (the publisher's
`private_only` setting, off until the owner says so), so nothing read through
the door can be pushed to a public one.

## The model the nightly security check asks

The coordinator's nightly security sweep (off unless `security_sweep.enabled`
is true in its settings) has the factory's own model sort the secret and code
findings it makes. The coordinator is given three names from the env file, and
the sweep hands them to GuardKit's own model client as arguments:

| Env file and coordinator | Example |
| --- | --- |
| `FORGE_SWEEP_MODEL_URL` | `http://<gateway address>:4100/v1` |
| `FORGE_SWEEP_MODEL` | `qwen3.8-flash-next-autoround` |
| `FORGE_SWEEP_MODEL_EXTRA_BODY` | `{"chat_template_kwargs":{"enable_thinking":false}}` (optional) |

The address is the feature router at the gateway address, which the
coordinator can reach and which needs no key. It is not the model door above:
that door is the sandbox's way out and is firewalled from the coordinator on
purpose. Empty means not configured: nothing is asked (nothing falls back to
`OPENAI_BASE_URL`), the findings wait to be sorted, and the sweep's Slack line
says so. GuardKit's own `GUARDKIT_STAMP_MODEL*` names are deliberately not set
on the coordinator: they would also switch on the plan's stamp check there.

## The sandbox's memory door

Anything a build runs in the sandbox can reach the memory service, so since
15 October 2026 the sandbox has its own narrow door: a second port of the same
`memory` service (8006 inside, `FLEET_MEMORY_SANDBOX_PORT` at the gateway
address, 31824 in the example). It offers the two searches and a write that
takes only build outcomes which replace nothing, and never on the factory's or
its agents' own shelves (a fixed list in the memory repository). The full door
at `FLEET_MEMORY_PORT` is for this machine's own tools. The machine's guard
must admit only the sandbox's machine to `FLEET_MEMORY_SANDBOX_PORT`, and no
longer admit it to `FLEET_MEMORY_PORT`. In a sandbox, `FLEET_MEMORY_MCP_URL` is
`http://<gateway address>:<FLEET_MEMORY_SANDBOX_PORT>/mcp`.

## The web door

**What it is.** `web-door` gives the factory's agents (the planner, the
builder and the end review) web search and public page reading without a
search key in any sandbox (12 December 2026). It is `web-door.py`, beside this
file: standard-library Python run in the stock Python image, at the gateway
address. It asks the search provider with its own key and returns only titles,
addresses and snippets; it reads one public page at a time as plain text, and
refuses private, loopback and factory addresses, other ports than 80 and 443,
and anything that is not text. The script's header says the whole contract.

**What it needs.**

- `web-door` added to `COMPOSE_PROFILES` in the env file. It is off until then,
  as the Git door is.
- `WEB_DOOR_PORT` in the env file (31826 in the example), one port shared by
  every sandbox, like the model door's. The door listens on
  `FACTORY_GATEWAY_ADDRESS` and that port only, and refuses every spelling of
  "every address".
- `FACTORY_WEB_DOOR_IMAGE`, the pinned Python image, which must agree with
  `estate-pins.conf`.
- Optionally the search key, `WEB_DOOR_SEARCH_KEY`. It is a secret: keep it in
  the estate's encrypted secrets file and pass it in the way `SANDBOX_MODEL_KEY`
  is, so Compose hands it to the door as a file under `/run/secrets` and
  `docker inspect` does not show it. The env file must still define the name
  (the example's `WEB_DOOR_SEARCH_KEY=` line), or Compose refuses to start the
  door. Without a key the door still reads pages and answers every search with
  "search is not configured".

**The machine's guard** must admit only the sandbox's machine to
`WEB_DOOR_PORT`, as it does for the model door's port.

**In a sandbox,** `FACTORY_WEB_DOOR_URL` is
`http://<gateway address>:<WEB_DOOR_PORT>`, and the sandbox's network list
allows that address and port: a project's own sandbox always gets the fixed
31826 rule, and the shared sandbox gets it when its env file names
`WEB_DOOR_PORT`. Leave `FACTORY_WEB_DOOR_URL` empty while the profile is off.

**What it does not do.** It cannot tell an agent from other code: anything in
a sandbox, the product's own code and its packages included, can use it, as
they can use the model door. So it allows at most `WEB_DOOR_SEARCHES_PER_DAY`
searches a UTC day (300 when empty), and it logs every request, with the page
address or search words asked for, to its own output (`docker compose logs
web-door`). It runs as `nobody`, with every capability dropped and no way to
gain one; it is not marked read-only, for the model door's reason.

## The Slack front door, and the bus gateway

**What they are.** `front-door` is where Rich approves a spec, taps a build
gate and says merge — it serves the two graphs the jarvis repository declares.
`bus-gateway` carries that traffic onto the bus and the factory's answers back.
They are **two start commands over one image**, the same shape the coordinator
and the answer service already have, and they replace the two host units
`jarvis-frontdoor` and `jarvis-serve-nats`, which ran a checkout's virtual
environment against a settings file under a home directory.

**Neither publishes a port, and that is not an oversight.** Slack pushes
nothing to this estate. The reply path is **socket mode**: the front door dials
*out* to Slack over a WebSocket. So there is no inbound route to open, no
public address to arrange, and no tunnel — none of which would be true of a
service that receives Slack events over HTTP, which is why this is written down
rather than left to be inferred. What the front door does serve is its own
health route, on the `factory` network, which is what `estate-check services`
item 8h asks.

**The two Slack credentials are files.** A bot token (it posts and edits
messages) and an app-level token (it opens that WebSocket), both passed in from
a child process the way the bus's passwords are, handed to each service as a
file under `/run/secrets`, and put into the process's own environment by the
wrapper. Neither is in any file in this bundle, in the image, in either
container's declared environment, or in anything either service prints. The bus
password travels the same way; the bus address in `.env` is a plain service
name and the wrapper refuses one that carries a credential.

**Both services are given both tokens**, because both live host units have both
today. Whether both *should* run the Slack reply path is a question for this
front door's owner — it is not this bundle's to decide quietly, and it is not
changed here.

**The front door's saved threads survive being replaced** — added 26 September
2026, because until then they did not. A review drove the release image itself: a
thread created through the front door's API was still there after *stopping and
starting* the same container, and **gone — 404 — from a replacement container
built from the identical image**. Rich's approvals and merge words live in those
threads, and replacing a container is the ordinary way this estate takes a new
release, so that was a build's worth of conversation lost at every upgrade,
silently.

So `front-door` has a volume of its own, `front-door-state`, and the **front door
is its only writer** — the gateway keeps no files and mounts nothing. Three
things about it are worth knowing rather than finding out:

- **it is mounted at `/app/.langgraph_api`, which is not a tidy choice.** The
  development server writes its threads, runs and checkpoints under the
  *relative* path `.langgraph_api` in its working directory, and there is no
  setting or flag for anywhere else; the working directory has to stay `/app`
  because `langgraph.json` names its two graphs as `./src` paths. The volume
  therefore goes where the server already writes, rather than the code moving to
  suit the volume;
- **a fresh volume is writable with nobody chowning anything.** Docker fills a
  new named volume from what the *image* has at the mount point, ownership
  included, so the jarvis image creates that directory owned by the user it runs
  as. A jarvis image built **before 26 September 2026 does not**, and a fresh
  volume on one of those comes up root-owned — the front door would answer its
  health route and then lose every approval. The wrapper refuses to start on
  that, by name, rather than letting it happen quietly;
- **`docker compose down -v` deletes it**, the same as the bus's store and the
  relay's marker. That is a run's storage going, and it means those threads go
  with it.

What this does **not** cover: the routing-history **traces** both jarvis services
write under `/home/jarvis/.jarvis/traces`. They are diagnostic offload, nothing
reads them back, and both services discard them when their container goes. Giving
each service its own volume for them is a small change and a separate decision;
it is written down here rather than left unsaid, because the review that found
the threads found these as well.

### The open item: it is a development server

`langgraph dev` is the langgraph CLI's **development** server. It is what the
live host unit has always started, and it is what this image runs. Putting it
in a container changes *where* the front door runs, not *what* runs — and
inventing a serving layer the jarvis repository does not have would be a much
larger thing, done quietly, in the middle of a packaging pass.

The production path that CLI offers is `langgraph up`, which runs a
**closed-source API server image requiring a licence key**. No licence is baked
into this image and none is read. So:

- **what should serve these graphs in production is open**, and belongs to the
  front door's owner: a licence for that server, or a small server of the
  repository's own that runs the compiled graphs;
- **nothing about it is hidden.** The image's own Dockerfile says it, this page
  says it, and the commit that made the image says it.

One consequence already taken, in the jarvis repository: `langgraph-cli` was
declared only under `dev`, so installing the thing that serves the front door
also installed pytest, ruff and mypy. It is now named on its own as
`front-door`, and the image carries no test or lint tooling.

### Is the door actually carrying traffic — the gateway watch

Added 26 September 2026 (build item E3 of the rollout design). A host timer on
this machine, `jarvis-serve-nats-watchdog.timer`, fired every fifteen minutes,
asked systemd whether the gateway's user unit was active, and posted to Slack
when it was not. The gateway is a container now, so that question has no answer —
and after the rollout that unit is meant to be **inactive for good**, so the old
alarm would have told Rich his factory was dead every quarter of an hour. It is
retired. `gateway-watch` is its named replacement, and it asks the right question
of the right thing.

**It reports three things separately and never one word,** because the gateway
holds *two* things open — a bus connection and a Slack Socket Mode websocket —
and either can die without the other:

| What | How it is established | What it can say |
|---|---|---|
| **bus connection** | the bus's own monitoring route (`connz?auth=1&subs=1`), asked from inside the estate. A connection is the gateway's only when **all three** hold: the account, the **client name** the gateway sends for itself, and the subscription `agents.command.jarvis` | `ok` / `lost` / `unknown` |
| **Slack session** | the small file the gateway writes — its Socket Mode state and when it last said anything — read from the gateway's own volume, mounted read-only | `ok` / `lost` / `unknown` |
| **recent activity** | the gateway container's log, against the retired alarm's own six-hour silence backstop | `ok` / `stalled` / `unknown` |

**Why a name exists at all.** This bundle gives the front door and the bus
gateway the **same bus account**, deliberately. So "the bus holds a connection
from the jarvis account" is *true while the gateway is stopped and the front door
is running* — a dead door reported healthy, with no hostile client and nothing
misconfigured. `FACTORY_INSTANCE` in the env file is what makes them
`front-door-<word>` and `bus-gateway-<word>`; the bus records the name a client
sends for itself and reports it, and that is how the two are told apart. **Item
8i of `estate-check services` now asks the same three things**, for the same
reason: two opinions about "is the door up" inside one estate is worse than none.

**An unknown is never healthy.** An unreadable route, an absent heartbeat, a log
it could not read — each is reported as an unknown, and each makes the run
unhappy, because a component nobody can see is what let a stopped door look fine
in the first place.

**How it is run every fifteen minutes.** A compose file has no timer, so this had
to be decided rather than assumed: it is a **loop in the container**, with
`restart: unless-stopped` behind it, and not a host unit — a host unit is exactly
the machine-shaped thing this rollout exists to remove, and a cloud machine has
nobody to install one. Turn it on by adding `watch` to `COMPOSE_PROFILES`; look
once by hand with

```
docker compose --env-file .env --profile watch run --rm gateway-watch --once
```

A machine that would rather use its own cron can call that line on a schedule and
leave the profile off. **The profile goes on after a rollout window, not during
one:** during a rollout the door is down on purpose.

**What it is given, and what that costs.** The bus's monitoring route (which
takes no credential), the gateway's heartbeat volume (read-only), and **the
Docker socket** — because reading a container's log means asking the engine and
there is no other way to ask. It is mounted read-only, but that stops writes to
the socket *file*, not requests through it: a process holding this socket can
create and remove anything the engine manages, so the watch container holds
engine control for as long as it runs (the E3 review, 26 September 2026, created
and removed a volume through it from inside). That is a real privilege, named
here rather than hidden; narrowing it to "container logs only" needs a socket
proxy and is the honest next step, not in this bundle. A machine that will not
grant it gets `unknown` for that one component and never a false `ok`. The watch restarts nothing, writes nothing
to the bus, and the only secret it touches is the Slack token it posts its own
alarm with, which arrives as a file like every other.

**It tells somebody through the retired alarm's own notifier**, with the retired
alarm's own two setting names (`JARVIS_SLACK_BOT_TOKEN` and
`JARVIS_WATCHDOG_ALERT_CHANNEL_ID`, falling back to `JARVIS_SLACK_CHANNEL_ID`),
so nothing new has to be configured and Rich's alarms keep arriving where they
always did. One message per unhappy run, naming which component and why — never
"a unit is inactive". A rehearsal sets `GATEWAY_WATCH_NOTIFIER=file` and the
message is written to a file instead: **no rehearsal ever posts to the real
workspace.**

**Where the gateway's heartbeat lives.** `gateway-state`, a small volume of the
gateway's own, mounted at `/var/lib/jarvis`, with the gateway as its one writer
and the watch as its one read-only reader. It is **not** in the rollout's list of
state to carry across: it starts empty and is written fresh on every start, so
there is nothing in it a cutover has to move or could lose. A fresh volume is
writable with nobody chowning anything, for the same reason the front door's is —
the jarvis image creates that directory owned by the user it runs as, from 26
September 2026. An older image leaves it root-owned, the gateway then writes
nothing, and the watch reports the Slack session as `unknown`, which is the honest
answer.

### What is not here

- **The Slack workspace itself.** The app, its scopes, the channel and who is
  in it are outside this bundle entirely. Nothing here creates or configures
  them, and no check in this bundle touches that workspace: item 8h proves the
  server is up and its graphs loaded, not that Slack answers.
- **Public reachability.** There is none to arrange, because nothing inbound is
  expected — see above. If this front door ever moves to receiving events over
  HTTP, a public address or a tunnel becomes the machine's business and a new
  published port, with its own per-route rule, becomes this bundle's.

## The Linear door (18 October 2026)

An optional service, `linear-door`, that lets the factory take work from a Linear team: an issue moved to Todo
becomes a sentence, issues sharing a `mission: <name>` label become a mission, and the factory's cards and progress
are written back to the issues as comments (design: ai-transition `docs/designs/linear-front-door-2026-10-18.md`).
It only makes outgoing calls to Linear; nothing is exposed.

- **Off unless asked for.** It carries the `linear` profile. To include it, **add** `linear` to the env file's
  `COMPOSE_PROFILES` line rather than passing `--profile` (which replaces the env file's profiles, see the top of
  `compose.yaml`): local bus `COMPOSE_PROFILES=local-bus,linear`, or `local-bus,sandbox,linear` on a machine that
  looks after a sandbox; external bus `COMPOSE_PROFILES=linear` (that mode otherwise leaves it empty), or
  `sandbox,linear`. Without it, nothing about the estate changes. It joins the `factory` network, and the
  retained bus's network in external mode.
- **Its key** comes from the child process's environment as `LINEAR_API_KEY`, the same way the Slack tokens do,
  and is handed to the service as a file. On this estate it is kept in fleet-secrets
  `slack-jarvis/linear.enc.env`, so that file joins the others the start reads. The env file defines `LINEAR_API_KEY=` **empty**
  (see `.env.example`), and the start's own environment, which carries the real key, takes precedence over it. So
  with the profile on: key present, the door gets it as a file; key absent, the door starts with no key file,
  logs one line and exits cleanly, and `restart: on-failure` leaves it stopped. (Without that empty line, an
  absent key would stop Compose creating this one container.) Checked with Compose v5.2.0 on a throwaway project,
  18 October 2026: undefined, empty-in-env-file, and set-in-process-over-empty-env-file.
- **Its settings**, in the env file: `JARVIS_LINEAR_TEAM` (the team's key, for example `FAC`, or its exact name),
  `JARVIS_LINEAR_DEFAULT_REPO`, and `JARVIS_LINEAR_APPROVERS` (`<linear user id>=<identity>,...`: who may answer a
  card from Linear, and the identity the answer carries). Optionally `JARVIS_LINEAR_OWNER_IDENTITY`, the identity a
  Linear request is filed for; empty means the Slack planning originator. With no team or key the door logs one
  line and exits,
  and `restart: on-failure` leaves it stopped.
- **What it reads:** Forge's record, read-only (the same mount as the answer service), Forge's settings read-only
  (only the registered repositories, so each gets a Linear project), and its own small state volume
  `linear-door-state`. It is not given the Slack tokens.
- **The dashboard's figures (optional, 18 October 2026):** for the project update it posts to Linear after each
  merge, the door reads the dashboard's `project-summaries.json`. Set `FACTORY_DASHBOARD_DATA_DIR` in the env file
  to the dashboard's data folder (the folder is mounted read-only) and add
  `-f "$FACTORY_ESTATE_DIR/compose.linear-dashboard.yaml"` **after** the existing `-f` files of the start command
  above (the explicit `-f` list replaces `COMPOSE_FILE`, so the overlay must be in it). Local bus:

  ```bash
  sops exec-env "$NATS_SECRETS_FILE" 'docker compose --env-file "$FACTORY_ESTATE_ENV" --project-name "$FACTORY_ESTATE_PROJECT" -f "$FACTORY_ESTATE_DIR/compose.yaml" -f "$FACTORY_ESTATE_DIR/compose.linear-dashboard.yaml" up -d'
  ```

  External bus:

  ```bash
  sops exec-env "$NATS_SECRETS_FILE" 'docker compose --env-file "$FACTORY_ESTATE_ENV" --project-name "$FACTORY_ESTATE_PROJECT" -f "$FACTORY_ESTATE_DIR/compose.yaml" -f "$FACTORY_ESTATE_DIR/compose.external-bus.yaml" -f "$FACTORY_ESTATE_DIR/compose.linear-dashboard.yaml" up -d'
  ```

  Without the overlay, the updates say cost, open issues and health are not available from the dashboard.

## Walk (b): a cloud machine

**The same nine steps, the same bundle, the same images.** Only `.env` differs,
in three places:

1. **the addresses** — the model seats, and anything still on the first
   machine;
2. **storage** — if that machine's data disk is mounted somewhere of its own;
3. **the sandbox** — either a sandbox daemon on that machine (the same as
   local, and recommended first, because it is the same code path) or Docker's
   hosted sandbox service.

If a step in walk (b) has no counterpart in walk (a), the design has failed and
should be changed rather than documented around.

## Why the bus is provisioned before the coordinator starts

A bus that is merely running is not enough. The coordinator needs the bus's
`agent-registry` key-value bucket and its `PIPELINE` stream to register at all;
without them it restarts in a loop whose first message is a programmer's error.
The live bus was provisioned by hand months ago, so nobody met this until a
reviewer brought the bundle up against a bare bus on 24 September 2026.

So it is a line in the file rather than a sentence somebody has to remember:
`nats-provision` runs the **bus repository's own** provisioning scripts, from
the same pinned commit as the bus's config, and the coordinator waits for it to
finish **successfully** before it starts. The scripts are safe on every start —
each bucket and stream is checked, then created or updated — so this costs a
few seconds at every start and nothing else.

Two things worth knowing about them, met on 24 September 2026:

- the two scripts overlap. `provision-kv.sh` creates the four buckets with
  their settings, and `provision-streams.sh` then provisions the same four
  again from its own list, which has only a name and a time-to-live. For the
  two buckets that have a time-to-live it tries an update the broker refuses,
  and prints `[ERROR] KV pipeline-state — failed to update bucket`. The buckets
  are correct — the first script made them — and the one-shot still exits 0, by
  the scripts' own design. It is the bus repository's to fix, not the
  factory's;
- **because those scripts exit 0 whatever they print**, "the one-shot
  succeeded" is not evidence that the bus is provisioned. That is why
  `estate-check services` asks the **bus itself** what it holds and compares
  that with the bus repository's own definitions.

## Whose bus is it — local and external bus mode

*Added 26 September 2026, build item E1 of the rollout design.*

**Local bus mode** is what this bundle has always done: it starts its own bus
and provisions its storage. It is the clean-machine path, the cloud path, and
what every earlier proof used. Nothing about it has changed.

**External bus mode** is for a bus that is **already running and belongs to
somebody else**. There are two situations, and they are the same shape:

* the first rollout on this machine, where the live bus is **kept** while the
  record moves. It holds every reader's position and every message still
  waiting, and moving the record and swapping the bus in one window is two
  irreversible moves at once;
* a cloud machine joining a bus it did not start.

**One line in the env file decides, and three carry it:**

```
BUS_MODE=external
COMPOSE_PROFILES=
COMPOSE_FILE=compose.yaml:compose.external-bus.yaml
BUS_EXTERNAL_NETWORK=<the network that bus is already on>
```

Compose reads `COMPOSE_FILE` and `COMPOSE_PROFILES` from the env, while the
supported commands above still name the exact ordered estate files explicitly.
`estate-check host` **refuses** (item 7b) if `BUS_MODE` and those settings
disagree, because a half-set mode is the one state that could start a second bus
beside the one being kept.

**What external mode does NOT do**, and must never be made to do:

* **it never provisions.** The mutating one-shot is behind the `local-bus`
  profile, so in external mode it is not in the project at all — not for `up`,
  not for `restart`, not for anybody typing `docker compose run`;
* **it never mutates the bus in any other way.** It joins the bus's network as
  one that **already exists**, so `docker compose down` leaves the network
  exactly where it was, and it removes nothing and recreates nothing;
* **it never writes to the bus's storage.** What it does instead is **read**:
  `bus-ready` asks the bus's own monitoring route — which takes no credential —
  and compares the answer, **field by field**, with the definitions this release
  pins on the read-only `bus-source` volume. Anything missing, different or
  unreadable **refuses**, names the stream or bucket and the field, prints what
  the definitions say and what the bus says, and **updates nothing**. The
  coordinator then never starts. A difference between a running bus and the
  pinned definitions is settled before a rollout, not during one.

**Why the comparison is not the provisioning scripts' preview mode**, which was
the first idea: for a stream or bucket that already exists those scripts print
`Would check/update` and return **before comparing a single field**
(`streams/provision-streams.sh:146-152`, `kv/provision-kv.sh:134-141`). A clean
preview is not evidence of a matching bus, and its wording is not evidence of a
mismatched one.

**The two sides are spelt differently**, which is why this is a script rather
than a diff: the definitions say `work` and `7d` and the bus answers
`workqueue` and `604800000000000`; a bucket is a stream called `KV_<bucket>`
whose `max_msgs_per_subject` is the bucket's history and whose `max_msg_size` is
its maximum value size. Only the fields the definitions **name** are compared: a
field the bus reports and the definitions do not pin has nothing to be compared
against, and inventing an expectation for it here would be this repository
pinning the bus's storage, which belongs to the bus's repository.

**`bus-ready` is the one bus dependency, in both modes.** Until today four
services waited on the provisioner finishing. That is the right wait in local
mode and an impossible one in external mode, where the provisioner is not in the
project — and Compose does not shrug at that: **a service that depends on a
service whose profile is off makes Compose refuse the whole project.** So the
dependency is replaced rather than weakened. In local mode `bus-ready` waits for
the provisioner and then for the bus's health route, which means exactly what
the old line meant; in external mode it waits for the health route and makes the
comparison.

**In external mode the estate's own checks find the bus by address.** Items 8,
8b and 8i are asked at `BUS_MONITORING_ADDRESS` from inside the estate, never by
this project's own `docker compose ps -q nats` — which in external mode would
find nothing every time, and report a perfectly healthy bus as absent.

## The two checks

`estate-check host` — before anything starts. Eight items: the machine
qualifies for a sandbox at all; Docker; the sandbox tool and its daemon; the
release images; the volumes and the disk; the secret files (present or missing,
never a value, and readable by nobody but their owner); every setting name the
composed files require having a value; and (item 7b) that `BUS_MODE` and the
compose profiles and files in force say the same thing.

`estate-check services` — after. The bus answers; its buckets and streams
exist, asked of the bus itself over its own monitoring route rather than taken
from the one-shot's exit code; the coordinator's own health route; the answer
service answering for a build nobody wrote down; and the publisher answering
the coordinator **and refusing the answer service**.

It also asks the memory service at the address `.env` gives, and asks the memory
relay for its progress marker — the relay answers nobody over a network, so
"has it written the file it writes when it starts" is the honest question.

And it asks the **coordinator** whether its own memory is on (item 8c-forge),
by reading the line Forge writes about itself at every boot: `memory: ON`,
`memory: OFF` or `memory: DEGRADED`, and there is no fourth answer. This is a
different question from "does the memory service answer", because the
coordinator reads the store and not the service; see *Memory* above for why
that distinction cost this bundle a silent failure until 25 September 2026.

**One of its items asks nothing here, and says so.** The model seat is in the
design's item 8 and is not in this bundle, so with no address in `.env` it
prints *not checked here* and counts as **not passed**, exactly as item 9 does.
A run that reported it as a pass would be saying it had asked something it never
asked. Give it an address and the check asks it. (The memory service was in the
same position until 25 September 2026, when it joined the bundle.)

**What it does not prove about the routes.** Section 7 of the design asks this
check to prove every permitted direction and **every forbidden** one —
including from the local network and from unwanted factory or sandbox callers —
and to repeat them after a restart. It proves one forbidden direction: the
answer service cannot reach the publisher. It makes no probe from the local
network and it does not repeat anything after a restart. That is recorded with
the rollout preconditions below, and it is a gap in the **check**, not only in
the firewall rule.

**Item 9 has run once, on release `2026.09.28-1`.** The design's ninth item is
the answer service reached **from inside a sandbox**, at the factory gateway
address the sandbox's own profile allows. It is the check that proves that
route, and without it a project's deploy helper refuses every deploy that names
a commit. The probe takes the sandbox's name from `.env` and asks from in there;
on a machine with no sandbox of that name it prints *not checked here*, with
the reason, and **counts as NOT PASSED**. The whole run then exits non-zero.
It passed for real in the BEFORE rehearsal on 28 September 2026:
`estate-check --pre-resume`, at 06:45 UTC and again at 06:48 UTC after a
restart, asked from inside the throwaway sandbox that was running release image
`forge:2026.09.28-1` (the operator's recorded `estate-check --pre-resume`
receipts from that rehearsal). It has not run on `2026.09.28-2`.

## The closed-door check — `estate-check --pre-resume`

*Added 26 September 2026, build item E2 of the rollout design.*

A rollout has a phase where the two things that can bring work in — the Slack
front door and the bus gateway — are **deliberately stopped**, and everything
that can be checked with the door shut is checked with the door shut. The
ordinary `services` check cannot serve that phase: there, a stopped front door
is the failure. Here a **running** one is, and it is named. The same fact, read
opposite ways.

**Run it from a shell that can reach the user's service manager.** The item that
proves the legacy front-door units stopped asks both the user manager and the
system manager, and a manager it cannot reach is *unknown*, which refuses — it
is never read as "not on this machine" (that reading passed the closed door
with both live units running, on 26 September 2026, when there was no session
bus). So from `sudo`, a cron job, a unit, or a non-login `ssh` the check will
refuse every time the env file names any legacy unit at all (the user manager is
asked whatever is named); run it from the operator's own login shell, or export
`XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS` first.
This is the check being honest, not the check being broken.

**One account, chosen once.** A bus has several accounts (the live one has eight),
and a stream name is unique only within one. Everything here that reads the bus —
the start-up comparison, the storage-provisioned item and the closed-door
waiting counts — chooses the same account by the same rule: the one named in
`BUS_STREAMS_ACCOUNT` in the env file, else the single account holding any
stream by a pinned name; two such accounts, or none, is *unknown* and refuses,
naming the setting. On a bus with more than one account holding such streams,
set `BUS_STREAMS_ACCOUNT` before the first external-mode run, or it will stop at
the first of those three with that sentence — correct, and avoidable.

**What it checks, in order:**

1. **item 10 — the door really is shut.** No front-door container and no
   bus-gateway container in this estate; the legacy host units inactive, if they
   are on this machine at all (read-only, with `systemctl show`); and nothing
   waiting and nothing unconfirmed on the bus's two durable readers, read from
   the bus's own monitoring route. **If that route cannot be read, this fails**
   — "could not be read" is not "nought";
2. **item 10b — what is running is the release this rollout is FOR.** The image
   the rollout names — `--for-image`, or `FORGE_IMAGE` in the env file, which is
   the line the estate was started from — is resolved to an image **id** on this
   machine and compared with the image id the coordinator is really running. A
   difference names both sides and refuses, so no record is written at all. An
   identity that could not be read — a tag that is not on this machine, a
   container whose image cannot be read — refuses in the same way. *Added 26
   September 2026 after a review: the first version wrote the named release and
   the running image id into the same record and never compared them, so a
   record could name a release the estate was not running and be accepted;*
3. **every other service item**, including the retained bus by address and item
   9, the answer service reached from inside a sandbox;
4. **items 8h and 8i are reported as NOT CHECKED**, with the sentence saying
   they ask a producer and are checked after the door opens. Never as passed and
   never as failed.

**What it leaves behind, and why.** The rollout's resume step is the point of no
return, and it must not be taken on an exit code somebody saw an hour ago on a
different estate. So this writes `pre-resume.json` into `ROLLOUT_STATE_DIR` — the
same folder the rollout's own records live in — carrying the estate's compose
project name, the coordinator's image **id** and the release it was named by,
the bus mode, the retained bus's identity, the time, and **every item's verdict
in its own words**.

**Three verdicts, and only one may be acted on:**

| Verdict | What it means |
|---|---|
| `passed` | every item asked something and passed, and the only items not checked are the two that ask a producer |
| `passed-with-items-not-checked` | nothing failed, but an item could not be asked on this machine — item 9 with no sandbox is the one that happens. The record is written and says which, the run is NOT PASSED, and reading it back **refuses** it. An unknown stays an unknown all the way through |
| *(no record)* | something failed. **No record is written, and any record already there is INVALIDATED** — renamed to `pre-resume.json.invalidated` — because a check that has just failed must never leave an earlier pass sitting where the resume step reads |

**`estate-check --read-pre-resume`** is the only way that record may be used,
and it refuses by name for six reasons: there is no record or it cannot be
read; it is not a pass; it was written for a different estate; it names a
different coordinator image than the one running now; it was written about a
different **release** than this rollout is for, or the name it gives that
release now points at a different image, or the record disagrees with itself
about the two; or it is older than the coordinator's own start or older than
`ROLLOUT_PRE_RESUME_MAX_AGE_S`.

The release check is the one that was missing. Comparing the recorded image id
with the running image id alone is the same number twice whenever the record was
written here, so the record's own **name** for the release is resolved again
when it is read — which is also how a tag moved onto a different image since the
record was written is caught.

**The two durable readers are named in the env file**, not in the check:
`ROLLOUT_BUS_CONSUMERS`. They are `forge-serve` and `forge-serve-planning` — and
**`forge-serve`, not `forge-consumer`**, which is the name the rollout design
used. `forge-consumer` is the durable in `src/forge/adapters/nats/
pipeline_consumer.py`; what the coordinator actually runs is `forge serve`,
whose durable is `DEFAULT_DURABLE_NAME = "forge-serve"`
(`src/forge/cli/_serve_config.py:55`). A tool that read the waiting count for
`forge-consumer` would be reading a reader that is not there — which is why a
reader the bus does not hold is a **refusal** here and never a nought.

## When publication is on

Publication (the merge word sending the joined commit to the project's remote,
then deploying) is on only when the coordinator's `publication.enabled` setting
is true **and** three things hold, asked again at every merge word:

- `publication.builds_may_run_inside_the_coordinator` is false;
- `publication.publisher_credential_file` names the publisher's credential
  file, and no other coordinator, runner or sandbox setting names it. When
  `publication.publisher_route_keys_dir` records the folder the publisher's
  per-route keys are mounted from (`FORGE_PUBLISHER_ROUTE_KEYS_DIR`), no such
  setting may name that folder or any path inside it either. `estate-check`
  item 6b compares that setting with the env file's folder; it is a comparison
  of two settings, and item 6's owner and mode checks are not isolation;
- the publisher passed its self-check: its credential file, and each route's
  own key, is a regular file owned by the publisher's UID with no group or
  other access (a route key is also never a link, never empty, and still the
  file read at start), and it has
  exactly one network interface besides loopback. The publisher will not
  start without this, and its health route runs the check again on every
  request and says `"self_check": "passed"` only then. The coordinator asks
  that route; a publisher that does not answer keeps publication off, and the
  merge word says why.

What the self-check does **not** prove. Several estate containers and the host
login share UID 1000, so "owned by the publisher's UID" is not "readable by the
publisher only". One interface does not say which network it is or who else is
on it. Network membership and reachability are checked by
`publisher-host-policy verify` and by `estate-check` items 7c and 8g, but
publication does not depend on them. The sandbox's git export that the
publisher reads from is unauthenticated: anything that can reach the gateway
address can read it.

What the removed `estate-check --publication-facts` checked and nothing now
checks before publishing: whether a sandbox can reach the coordinator's
settings or the ledger; whether any other container mounts the credential
file; which containers are on the publisher's network and whether a sandbox
can reach the publisher; and that those answers were fresh.

## Preparing and operating the rollout tools

The six `rollout-*` commands are host operator tools for this estate. Their
source revision is separate from the immutable application images they run.
Keep the reviewed tool revision, exact image IDs, private inputs and receipts
together. The host policy helper's revision for these tools is `18d8f51`.
Source acceptance does not authorize a live rollout: complete the
required throwaway rehearsal and obtain the owner's rollout approval first.

| Command | Responsibility |
|---|---|
| `rollout-quiesce` | Close admissions, observe quiet readers and work, stop writers, and resume only after the recorded checks. |
| `rollout-snapshot` | Back up the explicitly named stopped ledger and record its state and previous coordinator runtime. |
| `rollout-settings` | Produce separate validated public env, container settings and receipt files, with planning disabled. |
| `rollout-load-volumes` | Load the five state volumes and verify the actual coordinator, answer service and publisher read the same marked ledger. |
| `rollout-sandbox` | Replace the named sandbox's legacy runner lifecycle, verify preserved disk state and install the release template and routes. |
| `rollout-back` | Restore the old authority before resume, or preserve current state and use compatible forward recovery after resume. |

Every command supports `--plan`. A plan creates no helper container or output
artifact; observations that need execution remain unknown. It is not a passed
runtime check. Use each command's `--help`: settings takes individual input and
output paths, while the other commands take a JSON inventory. Snapshot, load,
quiesce and recovery also take the exact dated snapshot directory. Pass the env
file and Compose project explicitly and consistently.

`rollout-settings` makes permission migration choices explicit. Use
`--add-evidence-permission` only when the old settings have no permission for
`/var/lib/forge-evidence`: the command then proves on the host that
`--evidence-source-path` is a real, non-symlink directory beneath one effective
previous-runtime bind and that no recorded mount shadows it. Repeat
`--retire-permission OLD` once for every exact obsolete permission to remove.
Unknown, repeated, noncanonical, registration-covering and evidence-covering
choices refuse the operation. Registered project permissions, including a
permission on a parent of registered paths, become only the deduplicated current
registered container paths; no permission on the whole projects root is added.
The receipt records the choices, host source identities, exact aliases and each
registration's before/after permission coverage.

A synthetic invocation showing the interface is:

```console
deploy/estate/rollout-settings \
  --env-file /srv/synthetic-rollout/estate.env \
  --env-output /srv/synthetic-rollout/prepared.env \
  --settings-input /srv/synthetic-rollout/forge.yaml \
  --settings-output /srv/synthetic-rollout/prepared-forge.yaml \
  --compose-file deploy/estate/compose.yaml \
  --project synthetic-rollout \
  --previous-runtime /srv/synthetic-rollout/previous-runtime.json \
  --receipt /srv/synthetic-rollout/settings-receipt.json \
  --evidence-source-path /srv/synthetic-state/receipts \
  --add-evidence-permission \
  --retire-permission /home/synthetic-forge-runtime \
  --retire-permission /home/synthetic-owner/Projects/synthetic-forge \
  --secret-env-file /srv/synthetic-rollout/private.env \
  --ack-registration-drift synthetic/project
```

If the input allowlist instead contains the exact evidence source entry, omit
`--add-evidence-permission`; the existing exact-entry replacement contract is
used. Always pass every actual drift acknowledgement and retirement explicitly.

Keep original and prepared inventories distinct. They name the same project,
Docker context, immutable runtime image, old ledger, snapshot root, nine legacy
units, three old containers and five distinct state volumes. The prepared
inventory selects the separately rendered settings and env paths. The quiesce
section names both phases and a private close receipt outside the future
snapshot; recovery names private reconstruction env files for all three old
roles. Sandbox inventory additionally names its existing clone, producer profile,
runner/keeper units, disk witnesses and evidence paths. The original folders and
values files are inputs, not locations for generated rollout reports.

Use private explicit secret inputs where the command supports them. They add
names; they must not override public or earlier names. Never commit their values,
conversation state or raw application responses. A saved-thread source must be
the directory whose **contents** belong at `/app/.langgraph_api`; verify the
copied files and retrieve an existing thread through the normal API.

The execution sequence is:

1. With original inputs, run quiesce `--close`, `--settle`, then `--final`.
   The final phase calls the complete sandbox `--stop-legacy` replacement before
   stopping the remaining legacy writers; it is not a stop-only shortcut. The
   retired alarm's timer and service are stopped and masked. No session may
   submit new work during this window.
2. Take the snapshot, render separate settings/env outputs, then load the five
   volumes using the prepared inventory. Bring up the closed estate with planning
   disabled and producers stopped. Run load `--verify-containers` against the
   three actual readers, `estate-check --pre-resume` for the intended image, and
   all required sandbox, memory, retained-state and route checks.
3. With prepared inputs, quiesce `--resume` revalidates its evidence and writes
   both durable resume markers **before** enabling planning or producers. It then
   waits, for at most 180 s, until the recreated coordinator and the opened front
   door and bus gateway are ready (recorded as the `readiness-wait` stage), runs
   the full `estate-check services`, `factory-hello`, and finally the Compose
   `gateway-watch` profile. The new watch has no host timer or service.

Prepared-state final verification also requires proof that the current ledger,
WAL and shared-memory inodes have no open holder. The tool first verifies the
project's ordinary local named volume, then runs its pinned helper as the exact
ledger owner with no network, no capabilities, a read-only root and the ledger
mounted read-only. The helper immediately takes Linux write leases on every
present owned inode, checks the complete file set and identities, and releases
all leases. It does not inspect any process or process namespace. Unsupported
filesystems, permissions, identity changes, lease breaks and uncertain cleanup
all refuse the operation. A racing new open can be blocked briefly while these
leases are held, and opening against a pre-existing lease can notify that lease
holder even though the helper uses nonblocking opens. Establish this narrow
kernel behavior in the intended environment before rehearsal; a quiet database
or empty Docker volume filter is insufficient.

The two recovery modes preserve different authorities. Before resume,
`rollout-back --before-resume` requires both markers absent, unchanged recorded
work, a valid snapshot and a quiescent current estate. It recreates the saved old
runtimes by immutable image ID, retires the five new volumes and restores the old
ledger. `rollout-quiesce --reopen` is available only for a verified old authority;
the retired alarm remains masked. A partial destructive recovery stays stopped
for explicit reconciliation; do not interpret a receipt alone as proof that
recovery completed.

Once either marker exists, preserve it. A missing partner, unreadable marker or
disagreement is a refusal, never permission to restore. With matching markers,
`rollout-back --after-resume` keeps the current volumes, settings and sandbox
routes. Without a candidate it leaves the estate stopped and writes a
reconciliation record. A candidate requires an immutable image ID and explicit
configuration changing only that image; its schema and actual publication and
leftover-worker recovery must pass the built-in H6 probe against a throwaway copy
of the current ledger. The probe's container runs with Docker's `--init`, so a
candidate whose deploy executor still counts uncollected zombies sees the old
command's orphans collected; the engine must provide docker-init, and the H6
diagnostic's `h6-create` command and `init` field record it. The old folder is
not a recovery source after resume.
A failed post-resume check follows this current-state recovery path too.

## What is deliberately not here yet

- **The model seats**, including the embedding service memory uses. They are
  addresses in `.env`; the GPU is where the GPU is.
- **The memory store's own database.** Memory is here; its Postgres is not, and
  where it should live is an open question of the design (above).
- **Nothing in the estate can *send* memory yet.** The relay consumes
  `memory.episode.>` on the bus, and the only account allowed to publish there
  is `guardkit`, the identity a *build* runs under. The coordinator is given
  neither `FLEET_MEMORY_NATS_URL` nor `GUARDKIT_NATS_PASSWORD`, and it only
  forwards names it has, so a build launched from this estate writes nothing —
  silently. The live machine is the same (`ops/forge-prod-recreate.sh` gives
  the coordinator the same five names). Proven on 25 September 2026: a message
  published as `guardkit` went the whole way into the store; as `fleet-memory`
  the broker refused it, by design. So on a fresh machine the relay sits
  correct and silent until a build is handed that credential. A build in a
  project's sandbox is not handed it either, since 14 October 2026: no key
  enters the sandbox, and a build there writes memory through the memory
  service at the gateway address instead (`FLEET_MEMORY_MCP_URL`). Related: the
  coordinator reads the priors on a build's approval card from that build's own
  memory name only, and only when the build's repository was granted that name
  at registration (`memory_projects` in its `planning.sandboxes` entry, which
  `register-repo --slot` writes). There is no default name: a build without a
  recorded name, or of a repository with no grant, reads no priors (design "One
  sandbox per project", section 2.4a, 18 October 2026; the old `guardkit`
  default and `FORGE_MEMORY_PROJECT` are gone).
- **Nothing in the estate calls the memory *service*.** The coordinator reads
  the store directly and no Forge code reads `FLEET_MEMORY_URL` at all, so the
  service's only caller is a Claude session over MCP, from outside. The service
  is not pointless — that session is a real consumer, and it is why the service
  is published at the gateway address — but `estate-check` item 8c is a check of
  the service and not of the estate using memory. Item 8c-forge is the one that
  asks the coordinator. If the two ever want to be one thing, that is Forge's
  own work: the reader in `src/forge/adapters/fleet_memory/priors.py` would have
  to go through MCP instead of through the store.
- **The memory service's compose description lives here rather than in the
  memory repository.** The design says each service's compose file belongs to
  the repository that owns the service, and the estate composes it in — which is
  what it does for Forge's own two. Memory's two services are described in this
  bundle's own `compose.yaml` instead, because the work that added them was
  allowed to change the memory repository only where its Dockerfiles could not
  otherwise be built. Moving them into `fleet-memory/deploy/compose/` and
  including that file is a small change of its own, and until it is made there
  are two descriptions of those containers: the memory repository's own
  host-network ones, which are what runs today, and these.
- **The front door** (the Slack side) and the bus gateway — jarvis's own
  compose file, a later rollout row.
- **The sandboxes themselves.** Making one is still an attended step. The
  sandbox service in `../compose/compose.sandbox-runner.yaml` holds an existing
  one awake and runs the project's own bootstrap inside it; it is behind the
  `sandbox` profile here so that a machine without one starts nothing. (Compose
  fills in every setting name **before** it looks at profiles, so
  `SANDBOX_NAME` still needs a value even where the service never starts.)
- **The project bootstrap refresh.** Forge's own bootstrap template now runs
  the factory inside a sandbox from the release image and from nothing else
  (`../../src/forge/cli/deploy_templates/sandbox-runner.sh`, 24 September 2026),
  and `hand-release-image-to-sandbox.sh` beside this file carries the image in
  and checks what arrived. What is still outstanding is the **rollout step**:
  each project's own copy of that bootstrap has to be replaced with the new
  template, and its `deploy/profile.yaml` has to publish its service ports
  on the sandbox publication address and allow the factory gateway's
  answer-service address. That
  is the project's own file and a gate of its own.

## Carrying the release image into a sandbox

    ./hand-release-image-to-sandbox.sh <sandbox name> <release version>

A sandbox is a small machine of its own with its own Docker engine, and the
factory's two services for a project run in there as containers from the tested
release image. This saves the image on this machine, loads it inside through
the sandbox client, reads it back from in there and **refuses** unless what
arrived is made of the same layers and carries the same release labels. It
prints the four settings the sandbox's bootstrap then needs.

When the estate has a registry (open question 1 of the design pass), this
script is replaced by a `docker pull` at the pinned digest inside the sandbox.
The check does not change: it is the same comparison, on the same fingerprint,
and the bootstrap inside the sandbox makes it again before it runs anything.

**Why a fingerprint of the layers and not "the image id".** The two engines do
not agree on what an image's id is — this machine's reports the image's config,
a sandbox's reports its manifest — so the same bytes carried across come back
under a different name. What both report identically is the list of layers the
filesystem is made of, so that list, hashed, is what is compared.

## The rollout preconditions this bundle does not meet

Recorded here so nothing reads as finished that is not, from the build plan and
the design:

1. **Item 9 has not run on `2026.09.28-2`** — the route from inside a sandbox
   to the answer service. It passed in the BEFORE rehearsal on `2026.09.28-1`
   (above).
2. **The per-route access policy is not enforced, and the check is weaker than
   the design asks.** The design requires each published port to name its
   listener, its destination port and its allowed source, and to refuse every
   other caller including the local network, with the negative probes made and
   repeated after a restart. Two things are outstanding, not one: **the rule**
   — this bundle publishes two ports and establishes no such policy, so the
   factory gateway address must be a **private** address of the machine until
   it does; and **the check** — `estate-check services` proves one forbidden
   direction, makes no probe from the local network, and repeats nothing after
   a restart.
3. **Whether image IDs meet the digest requirement is open until reviewed.**
   Section 3's item 4 and the rollout table both say the bundle supplies the
   tested image *by digest* and records the digest it replaces. `.env.example`
   names release tags, `estate-check` item 4 looks for those tags, and its own
   sentence says so. The rollout tools do not trust those tags: they bind
   immutable local image IDs, `RUNTIME` for the coordinator and answer service
   and `PUBLISHER_RUNTIME` for the publisher in `rollout_support.py`, and refuse
   when `FORGE_IMAGE`, the rendered services or the running containers name any
   other image, or when the release tag no longer resolves to it. In the
   sandbox, `FORGE_IMAGE_IDENTITY` is a hash of the image's platform, layers and
   runtime configuration, which the bootstrap checks again.
   A local image ID is not a registry digest. Whether this satisfies the digest
   requirement is a reviewer's decision, and it is recorded as open until that
   review. (The bus's base image *is* pinned by digest in `estate-pins.conf`.)
4. **The model seat has not been asked for real** — it is not in the bundle, so
   that part of the design's item 8 counts as not passed (above). The memory
   service and its relay joined the bundle on 25 September 2026 and are asked
   for real.
5. **api_test's bootstrap has not been refreshed** from Forge's template.
6. **Recovery after a sandbox-daemon restart is unproven** — the daemon is
   shared with live sandboxes, so it needs the owner present.
7. **The two-machine acceptance has not been run**: the same images on a clean
   local machine and on a cloud machine, both digest lists identical.
8. **The coordinator's bus password is still in its container environment.**
   Every other password in the estate now travels as a file; the coordinator's
   `FORGE_NATS_URL` carries one because Forge's code reads its bus address from
   that single setting. Changing that is Forge's own work, not this bundle's.
9. **The replacement release still needs qualification and rehearsal proof.**
   Release `2026.09.26-3` already carries the Jarvis serving and state-directory
   fix at `4efff4f`; its exact front-door image passed the serving check during
   preparation. The earlier claim that it predates that fix was stale.
   The normal published-source build of `2026.09.28-2` completed successfully
   from Forge `7bef3033f868ffeea8e480f0d29a2a4dc192aa88`. Its receipt binds manifest
   SHA-256 `805f9f4cd87004080d03b758694c6b1805d9f580a35959158ab72014bd1f7672`,
   records all five image roles, and reports a two-term sweep with no exceptions.
   The operator constants now name the immutable Forge coordinator and publisher
   image IDs recorded by that receipt. These are build facts only: source and
   package checks remain evidence for their separately measured scopes, and the
   replacement images still need qualification and both fresh throwaway
   rehearsals before rollout readiness can be claimed.
10. **Codex's sign-off, and the owner's go.** Nothing here is rollout approval.

## Why the bus's image is not in the release manifest

`../../release/manifest.yaml` is where a release's images belong, and the bus's
is not there. Two things used to keep every release image inside one
repository: **one** build-context root, and **one** base image digest that
every Dockerfile of the release must start FROM.

The first of those is gone. On 25 September 2026 an image entry gained a
`context:`, naming which of the manifest's own repositories it is built from,
so the memory service and its relay are release images built from the memory
repository's clone at the memory repository's pin. The second still stands, and
it is what keeps the bus out: the bus starts FROM a NATS base, not the Python
one, and a release with two bases is two supply chains under one name. Giving
the manifest per-image bases is a change to what a release *means* — every
image's labels say which base the release pins — and it deserves a pass of its
own.

So the bus's pin still lives in `estate-pins.conf`, its images are tagged with
the **same release version** as the release images, and a test holds all six
image lines in `.env.example` to the manifest's version. The estate still moves
as one release and nothing here is unpinned — but the bus's pin is advanced by
hand, in a second file, and that is the cost of leaving it out.

## Bring it down

```
docker compose --env-file .env down          # keeps the volumes
docker compose --env-file .env down -v       # and removes them — the record with them
```

`down -v` removes the record. On a real machine that is never what you want.
It does **not** remove the volume holding the bus's own config, which belongs
to the release rather than to the run; `docker volume rm` removes that, the
same as removing an image.

## One more thing worth knowing

**Compose prefers the shell's own environment over `--env-file`.** If your
shell exports one of the names in `.env` — a `FORGE_NATS_URL` from an old
habit, say — that value is what gets used and `.env` is silently ignored for
it. That is also exactly how the bus's passwords reach the estate, which is why
it is worth understanding rather than working around. Bring the estate up from
a clean shell.


Policy installation and replacement require the owned publisher to be stopped;
the helper refuses a running publisher and never stops it automatically. Docker
qualification requires readable active Docker iptables chains, iptables 1.8 using
`nf_tables`, and nftables 1.0. It refuses the newer Docker native nftables backend,
legacy iptables, conflicting backend evidence, and unreadable kernel state. This
qualification also works before this project's network has been created, using
Docker's existing filter chains. Repeating the static boot loader verifies an
already exact owned table without replacing it. A runtime-only binding cannot be
silently downgraded from an existing persistent installation.


Both persistent and runtime-only installation place the exact verifier at the
root-owned `/usr/local/libexec/forge-publisher-host-policy`. Runtime gates use
that installed path through the existing operator privilege mechanism; they do
not require a sudo grant to an operator-writable checkout. Runtime-only mode
installs no Docker boot dependency. Effective Compose settings mounts and running
settings identities must match the validated listener on port 8711. Persistent
installation refuses systemd aliases, instance overrides and applicable drop-ins
that could change the loader, and reads back Docker's requirement and ordering.
