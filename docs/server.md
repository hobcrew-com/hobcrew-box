# What runs on the server

How the installation is put together, and what can be changed about it.

It has two parts:

- **this repository** – the same for every installation, contains nothing
  personal,
- **the `instance/` directory** – the settings and encrypted secrets of one
  installation, and anything else only that installation runs: containers of
  its own, checks, the way alerts are delivered (see
  [Your own additions](#your-own-additions)). It is not part of this
  repository; a template and description are in
  [`instance.example/`](../instance.example/README.md).

## What runs

Three containers. The first two use the `host` network mode:

| Container | Image | What it does | Where it listens |
| --- | --- | --- | --- |
| `hermes` | `ghcr.io/hobcrew-com/hobcrew-box:<version>`, or `hermes-agent-local` built from the `Dockerfile` | gateway: agent, cron, sessions, Bots; plus the Webapp and dashboard | Webapp `127.0.0.1:9120`, dashboard `127.0.0.1:9119` |
| `hermes-caddy` | `caddy:2.11` | TLS and reverse proxy | `80`, `443` |
| `hermes-searxng` | `searxng/searxng` (version in `compose.yaml`) | web search for the agent | `127.0.0.1:8888` |

- The **Webapp** runs at `https://<HERMES_DOMAIN>` behind a login with
  the user name and password chosen during setup.
- The **Dashboard** (administration) is not exposed. Access it through an SSH
  tunnel:

  ```bash
  ssh -L 9119:127.0.0.1:9119 <server>
  ```

  and then <http://127.0.0.1:9119>.

The containers are started by the systemd unit `hermes-docker.service` with
`docker compose up`. The `hermes` container has `restart: on-failure:5`, so
Docker brings it back up after a crash.

## Data

All state is in `HERMES_DATA_DIR`. The image is stateless.

| Path in the data directory | Contents | In the `hermes` container |
| --- | --- | --- |
| `.hermes` | config, sessions, cron, skills, profiles, `state.db` | `/opt/data` and `/home/hermes/.hermes` |
| `projects` | projects | `/home/hermes/projects` |
| `.config/himalaya` | mail settings (the passwords are in the secrets) | `/opt/data/.config/himalaya` |
| `.local/bin` | the agent's helper scripts, e.g. an SSH wrapper for git | `/home/hermes/.local/bin` |
| `backups` | backups | not mounted |

Outside the data directory:

- the repository including `instance/`
- the server's private key
- the Docker volumes `hermes_caddy-data` and `hermes_caddy-config` –
  certificates; if lost, they are issued again
- a certificate of your own, if any, in `instance/tls/` (its key is not in
  the instance repository; see [Installation](installation.md#a-certificate-of-your-own))

Three things that are not obvious at first sight:

- Cron jobs and skills refer to the absolute paths `/home/hermes/...`. Inside
  the container these paths therefore stay the same wherever `HERMES_DATA_DIR`
  is. The `write_file` and `patch` tools may write only into the directories in
  `HERMES_WRITE_SAFE_ROOT`. The image allows only `/opt/data`, which is why
  `compose.yaml` also adds mounts under `/home/hermes/...`. A new writable
  mount has to be added there as well.
- The home directory of the tools in the container is `/opt/data`
  (`terminal.home_mode: real` in `config.yaml`; set by `install.sh`).
  The value in `config.yaml` takes precedence over the `TERMINAL_HOME_MODE`
  variable from `compose.yaml`. With the default `auto`, scripts in the
  container would get `HOME=/opt/data/home` and would not find
  `~/.config/himalaya`. The path `~/.hermes/...` works thanks to the symlink
  `.hermes/.hermes -> .`, created by `install.sh`. It also follows that
  `~/.ssh` = `.hermes/.ssh`; `install.sh` carries `known_hosts` over there from
  the original installation.
- Both Docker and `hermes-docker.service` wait for the data disk to be mounted.
  When the disk is missing, Docker does not start at all. This is intentional:
  otherwise the containers would come up over empty directories.

## Files

| File | Purpose |
| --- | --- |
| `get.sh` | one-command installation: starts the installer; with `--terminal` does the steps itself |
| `installer/` | the installer: an HTTPS API (`server.py`), its page (`index.html`), the steps it runs (`steps.sh`); `sums.sh` writes their checksums into `get.sh` |
| `setup.sh` | first-installation wizard |
| `lib/ui.sh` | what the wizard shows: progress lines, menus (used by `setup.sh` and `pair.sh`) |
| `pair.sh` | QR code that signs the mobile app in; sets a new Webapp password |
| `install.sh` | installation and deployment of changes |
| `compose.yaml` | definition of the containers |
| `Dockerfile` | the official Hermes image + `sops`, `age`, `uv` and `himalaya`; also carries the files in this table |
| `docker/extract.sh` | extracts the files from the image onto the server (`hobcrew-box-extract`) |
| `release.env` | only for an installation from the image: which image is running |
| `.github/workflows/image.yml` | image build and check, release on a `v*` tag |
| `docker/secrets-entrypoint.sh` | on start, decrypts the secrets into the environment and into in-memory files |
| `instance.example/` | template of the `instance/` directory |
| `sops.sh` | `sops` from Docker, for editing secrets without an installation |
| `caddy/Caddyfile` | domain → Webapp |
| `skin/default.yaml` | CSS for the Webapp on touch screens; see [Look of the Webapp](#look-of-the-webapp) |
| `backup/hermes-backup.sh` | daily backup |
| `check.sh` | health check of the whole solution |
| `monitor/hermes-monitor.sh` | periodic check and alerts |
| `deploy/hermes-deploy.sh` | automatic deployment of new commits |
| `server/` | systemd unit templates; installed by `install.sh` |
| `docs/` | this documentation |

## Your own additions

What only your installation needs does not belong in this repository. Put it
in `instance/`; these four places are picked up when they exist:

| In `instance/` | What it does |
| --- | --- |
| `compose.yaml` | more containers, or changes to the ones here. `install.sh` links it as `compose.override.yaml`, which Compose merges into `compose.yaml`. Paths are relative to the repository directory; variables come from `instance/.env`. Apply with `./install.sh --restart`. |
| `check.d/*.sh` | one more line in `./check.sh` per script, named after the file: it passes when the script exits 0, and the last line the script printed is shown when it fails. The scripts get `REPO_DIR` and `DATA_DIR`. |
| `notify.sh` | delivery of alerts. Must be executable; gets the message as its only argument. Called by the monitor and by the automatic deployment. |
| `BACKUP_EXTRA_PATHS` in `.env` | paths inside the data directory to add to the backup, for example the state of your own container. |

A messenger daemon the gateway talks to is a typical case: its container goes
into `instance/compose.yaml`, a check that it answers into `instance/check.d/`,
its data into `BACKUP_EXTRA_PATHS`, and `instance/notify.sh` can send the
alerts through it. Create the directory for its data yourself, owned by
`HERMES_UID`; Docker would create a missing one as root.

Everything in `instance/` runs as root on the server, like this repository.

## Monitoring

`hermes-monitor.timer` runs `check.sh` every 10 minutes, and immediately after
a failed backup. When the result changes, it writes that to the journal
(`journalctl -u hermes-monitor`): one message when something breaks, and one
when everything is fine again.

To be told somewhere else, add `instance/notify.sh` (see
[Your own additions](#your-own-additions)). Whatever that script uses, it runs
on this server: when the whole server is down, nothing arrives; only an
external check of the public address covers that (UptimeRobot and the like).

### Optional HTTPS metrics

Reporting starts when you enter both the collector's HTTPS address and key
under **Server reports** in the browser installer. For terminal installations,
pass `SETUP_METRICS_URL` and `SETUP_METRICS_KEY` to `get.sh --terminal`
or to `./install.sh --no-build`. The latter
configures the timer without restarting the web stack. The installer stores
the key in the root-only file `/etc/hobcrew/metrics.json`.

Each POST uses `Authorization: Bearer <key>` and the JSON body
`{"measurement": {...}}`. The measurement contains UTC `measuredAt`,
`cpuPercent` (or null until a full interval is available), and `ram`,
`systemDisk`, and `dataDisk`. Each capacity has `totalBytes` and
`availableBytes`. A separate data filesystem is reported when present.
The timer runs every five minutes.

To stop reporting, disable the timer with
`systemctl disable --now hobcrew-metrics.timer` and remove the metrics
configuration file. The local health check continues to run.

## Updates of the system

`update.sh` updates HobCrew Box and Hermes. The system under the containers
(Ubuntu or Debian, the kernel, Docker) is another matter, and HobCrew Box
leaves it alone unless `instance/.env` has `HOST_AUTO_UPDATES=true` (the
setup asks; `SETUP_HOST_UPDATES=yes` answers in advance). With it,
`./install.sh` sets up the system's own `unattended-upgrades`:

| What | How |
| --- | --- |
| Security updates of the distribution | as the distribution configured them, every night |
| Docker Engine, containerd, the compose plugin | from Docker's apt repository, in the same run; the stack restarts when Docker does |
| A new kernel, or anything else that needs a reboot | the server reboots right after the run; the stack starts again by itself |
| Old kernels and packages nothing needs any more | removed |

The run starts between 04:15 and 04:30 UTC: after the backup (02:30 UTC) and
before the morning's cron jobs. A night when `update.sh` or a deployment is
at work is skipped. A reboot takes the Webapp and the agent down for a minute
or two; a job running at that moment is cut off, as with any restart.

`./check.sh` fails, and the monitor reports it, when the nightly run failed,
its log (`unattended-upgrades.log`) shows an error in the last run (a package
that did not install: apt's own service still ends successfully then), no run
happened for two days, or a reboot has been waiting for more than two days. What a run did:

```bash
journalctl -u apt-daily-upgrade -n 50
```

```bash
tail -n 50 /var/log/unattended-upgrades/unattended-upgrades.log
```

Not updated by this: a new release of the distribution (`do-release-upgrade`),
and packages from repositories other than the distribution's security updates
and Docker's. Systems without apt keep their own arrangement.

Removing the line from `instance/.env` and running `./install.sh` takes the
three files away again (`/etc/apt/apt.conf.d/52hobcrew-box-updates` and the
`hobcrew-box.conf` drop-ins of `apt-daily-upgrade.timer` and
`apt-daily-upgrade.service`); the system then updates as it did before.

## Web and browser

The agent has two ways to the web, and they are set separately in
`config.yaml`:

- **`web_search` and `web_extract`** go through a backend. Here that is
  `hobcrew-box`, which does both on this server; see below. Another backend can
  be chosen for either half. Some only search (`brave-free`, `ddgs`,
  `searxng`) and cannot read a page; reading needs one that also extracts
  (`hobcrew-box`, `firecrawl`, `tavily`, `keenable`, `exa`, `parallel`):

  ```bash
  docker exec -u 1000:1000 -e HOME=/opt/data hermes hermes config set web.search_backend brave-free
  ```

  The keys of such a backend (`BRAVE_SEARCH_API_KEY`, `TAVILY_API_KEY`, …)
  belong in `secrets/hermes.enc.yaml`; see [Secrets](secrets.md#secrets).
- **The browser** is the Chromium that the Hermes image ships; nothing else
  has to be installed. `install.sh` sets `browser.cloud_provider: local`
  unless a provider is already chosen, and enables the `browser` and
  `terminal` toolsets for cron jobs (the browser tool is offered only together
  with the terminal). A cron job that lists its own `enabled_toolsets` has to
  name both. Other platforms are set with
  `hermes tools enable browser --platform <name>`.

### Search and reading on this server

Searching and reading pages need no account, and no outside service sees
what the agent looks up or reads. The image adds a web backend of its own,
`hobcrew-box` ([`plugins/hobcrew_box`](../plugins/hobcrew_box/provider.py)), and
`install.sh` sets `web.backend: hobcrew-box` in `config.yaml`, which makes it
the backend for both halves. `web.search_backend` and `web.extract_backend`
take precedence over `web.backend` and are not touched, so a different choice
for one half goes there.

- **Search** goes to the SearXNG in the container `hermes-searxng`
  (`SEARXNG_URL` in `compose.yaml`). SearXNG asks several search engines at
  once and merges their results; which ones is set in
  [`searxng/settings.yml`](../searxng/settings.yml). Search engines often
  refuse requests from data centres, and which ones do depends on the
  server's address: an engine that refuses is skipped for that search, and
  the others answer. To see which engines answer from this server:

  ```bash
  curl -s 'http://127.0.0.1:8888/search?format=json&q=test' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(sorted({e for r in d["results"] for e in r["engines"]}), d["unresponsive_engines"])'
  ```

  Wikipedia, Wikidata and OpenStreetMap answer only clients that name a
  contact, and stay off until `SEARXNG_CONTACT_URL` in `instance/.env` gives
  one (a web page or `mailto:` address of whoever runs this server; the
  engines send it along with every request). SearXNG's API has no
  authentication, which is why it listens on loopback only; it keeps
  nothing worth backing up.
- **Reading** happens in the agent's own container: the page is fetched from
  here and turned into markdown, HTML with trafilatura (or markdownify, for
  pages that are not one article: price lists, front pages, indexes), PDF
  with pypdf. Requests to private and internal addresses are refused, also
  after a redirect. What it cannot do is run JavaScript: a page that builds
  its text in the browser, or a site that turns away readers that are not
  browsers (Cloudflare's "Just a moment..."), comes back with an error that
  points the agent to the browser.

When every page of a `web_extract` fails, Hermes tries the free tiers of
public services once more (`web.keyless_rescue`, on by default); `false`
keeps every request on this server:

```bash
docker exec -u 1000:1000 -e HOME=/opt/data hermes hermes config set web.keyless_rescue false
```

The backend is part of the image. An installation that runs an older
published image (`HOBCREW_BOX_IMAGE` in `instance/.env`) with this checkout
keeps its `web.backend`; with no Firecrawl on the server any more, Hermes
then searches and reads through the free tiers of public services until the
image is updated.

`check.sh` watches the SearXNG container and its health address, but does
not search, so as not to ask outside engines every few minutes. Earlier
versions ran a Firecrawl for this, in five containers and with about 2 GB of
memory; `install.sh` removes what is left of it.

The browser is slower and costs more tokens than `web_extract`; it is for
pages that need JavaScript or a sign-in.

## A screen for a bot (Bot Desktop)

A bot can have a desktop of its own, with a browser that keeps its profile
between runs. You watch it in the Webapp and can take the keyboard and mouse
over, for example to sign in to a site that wants a person; the session then
stays in the bot's browser profile, and cron jobs of that bot use it.

The image has what this needs (Xvnc, Xfce, Chromium); nothing is installed on
the server. In the Webapp: **Bots**, right-click a bot, **Open Screen**,
**Start screen**, then **Take over** and, when done, **Hand back**. From a
shell:

```bash
docker exec -u 1000:1000 -e HOME=/opt/data hermes hermes computer-use screen status
```

- A screen starts when the local headed browser needs it, or when someone
  opens it manually. It stops after 30 minutes without use
  (`bot_desktop.idle_stop_minutes`). With a browser open it takes 1 to 1.5 GB
  of memory, and Hermes does not start one while less than
  `bot_desktop.min_free_memory_mb` is free ("Not enough free memory for a
  desktop"). Hermes' own default is 1536; this image lowers it to 400
  (`Dockerfile`), because a server with 4 GB never has 1.5 GB free. That
  holds for every bot, also one created later, unless its `config.yaml`
  names a limit. With so little, a second screen at the same time runs from
  swap and is slow. To change it for one bot:

  ```bash
  docker exec -u 1000:1000 -e HOME=/opt/data hermes hermes -p <bot> config set bot_desktop.min_free_memory_mb 768
  ```
- No port is opened. The picture goes over the Webapp's own connection, behind
  its sign-in; Xvnc listens on a socket in the data directory only.
- The bot's desktop state and browser profile are in `bot-desktop/` in the
  data directory, and so in the backup.

### Sign in to an existing MCP server

For an HTTPS server using browser OAuth, the bot can call
`hobcrew_browser_handoff` with `mcp_server` set to the configured server name
and a short `reason`. Share only the link returned for that request. Each
new link replaces the previous one for this profile and server. The link
expires in ten minutes. Signing in to the crew and choosing **Continue to
sign in** starts the Webapp's normal authorization flow in your browser.

The [mobile](images/mcp-confirmation-mobile.png) and
[desktop](images/mcp-confirmation-desktop.png) confirmation pages acknowledge
that Hermes received your permission. The connection may still be in progress.
Use **Back to Hobs** on a device with the app installed, or close the tab
and return to your chat. If the link has expired, ask the bot for a new one.

Behind a proxy, set `HOBCREW_HANDOFF_PUBLIC_ORIGIN` to the public HTTPS
origin. By default the Webapp then receives the provider's response at
`/api/mcp/oauth/callback/<URL-encoded server name>`. Explicit OAuth redirect
URIs still take precedence. Check those registrations after a hostname or
server name change. Remove any fixed sign-in links from bot instructions.

### One-time browser handoff

When a site needs a person to sign in, the bot opens the page and asks for
help. Open the link in the chat, sign in to the crew's Webapp if prompted,
and choose **Take over browser**. After signing in to the site, choose
**Return control**. The bot keeps the browser's sign-in. The viewer
disconnects and the same link cannot be used again. An unopened link expires
after ten minutes. If the connection drops, ask the bot for a new link.

In a connected chat the bot can wait for the handoff and continue. For a
scheduled run or a channel that only delivers a final reply, the link is in
that reply. Tell the bot to continue after handing control back.

The Compose setup uses the crew's existing HTTPS Webapp for this feature.
If a reverse proxy publishes the Webapp under a different HTTPS address,
set `HOBCREW_HANDOFF_PUBLIC_ORIGIN` in `instance/.env` to the address users
open. The proxy must preserve the Webapp's existing Origin checks for
requests from that address.
The viewer shows the bot's desktop, including its local Chromium. Profiles
that explicitly set `browser.headed: false` or `bot_desktop.auto_start: false`
can keep those settings. For handoff, enable the headed local browser and
start the screen before opening the website. Cloud browsers, externally
attached browsers and local profiles shared across bots are outside this
flow. Each crew needs its own authenticated Webapp. Bots within the same
crew still share a system account.

Run the tests using the Docker image you built:

```bash
docker run --rm --network none --user hermes --workdir /opt/hermes \
  --mount "type=bind,source=$PWD/tests,target=/test,readonly" \
  -e PYTHONPATH=/opt/hermes --entrypoint /opt/hermes/.venv/bin/python \
  hobcrew-browser-handoff:verify -m unittest discover -s /test -v
```


## Look of the Webapp

The Webapp is Hermes Desktop in a browser, and many of its controls are sized
for a mouse. `skin/default.yaml` makes them larger on a phone or tablet:
buttons, the entries of the left panel and of menus, form fields, the status
bar and the text of a conversation. `install.sh` copies it to
`<data>/.hermes/skins/default.yaml`; Hermes puts the `customCSS` of that file
into the page, and the Webapp picks a change up on the next page load.

- All rules sit in one media query for touch screens; with a mouse nothing
  changes.
- The skin is named `default`, so it keeps the colours of Hermes and applies
  without any setting. It applies while the Webapp uses its default theme; a
  different theme chosen in the Webapp's settings does not carry it.
- To change the look, edit `skin/default.yaml` and deploy. Only CSS is
  possible, up to 32 KiB.
- To keep a `default.yaml` of your own on the server, remove its first line
  (`# hobcrew-box: managed …`); `install.sh` then leaves the file alone.
- The selectors follow the Webapp of the pinned Hermes version. After
  [upgrading Hermes](installation.md#releasing-a-new-version), open the Webapp on a phone
  and check that the controls are still large.

## Disk maintenance

On a dedicated Box host, `hobcrew-maintenance.timer` runs after 15 minutes
and then every six hours, with up to five minutes of jitter. To request a check
manually, run `systemctl start hobcrew-maintenance.service`. Inspect the journal
with `journalctl -u hobcrew-maintenance`. Exit status 75 means the check yielded
to an update, deployment or backup. A backup waits for a running cleanup.

The highest usage on the system, Docker, containerd and data filesystems sets
the policy. At 70% the service prunes unused Docker build cache older than
48 hours. At 80% it prunes all unused build cache and runs `apt-get clean`.
These caches are host-wide. Image removal depends only on the filesystem
holding Docker images (including the containerd store when enabled). If it
is still at least 85% full or has less than 3 GiB free, the service can
remove unused Box releases older than the installed version. Both the timer
and updater require full stable version tags such as `1.10.0`, a matching
version label and a registry digest from the same repository. They keep
custom tags, newer releases, the update target and images used by running
or stopped containers. Git builds remain under deployment control.
The service never removes volumes, user files or backups. The last report in `/var/lib/hobcrew-maintenance/last.json`
records the UTC time, net bytes freed, final peak usage and cleanup errors.
Concurrent disk activity can affect the byte count.

`update.sh` checks before pulling, after pulling and before applying the
release. An uncached target requires a 9 GiB reserve on the image filesystem.
Below that reserve the updater tries the full cache cleanup first. All checked
filesystems must retain at least 3 GiB free and stay below 85% usage. If the
check fails, the current stack keeps running. These checks apply once the
new updater is installed. The existing monitor reports system and data disk
pressure at 85% and identifies it as critical at 90%.

Installation sets a host-wide journald target of 300M for persistent and
runtime logs through `/etc/systemd/journald.conf.d/60-hobcrew.conf`. Each
Box Compose service rotates three 20m log files.
