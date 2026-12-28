# Ripe · Stage 1

Ripe is a self-hosted update tracker for Unraid, Docker containers and Home Assistant. It collects release notes, explains changes with quoted evidence, and recommends when an update has had enough time to settle. **It does not install updates.** Guided updates, backups, rollback, chat and automatic updates are later stages.

Ripe stores its SQLite database and cache in `/config`. Docker access is limited to container/image inspection. Home Assistant discovery reads `update.*` entities. Notifications are optional, disabled by default, and delivered through a Home Assistant script that you configure.

## Install or build

Every push to `main` that passes CI publishes `ghcr.io/crimson3076/unraid-ripe:latest` (plus a `sha-…` tag, and a
version tag for releases). The Unraid template uses that image, so Unraid's own update check picks up new builds.

To build locally instead:

```sh
docker build -t ripe:stage1 .
```

To update an existing Compose installation built from source, pull and rebuild using
the same private `.env` and appdata mount:

```sh
git pull --ff-only
docker compose --env-file .env -f deploy/compose.yaml up -d --build
```

The normal Docker build needs PyPI access. If the builder has no package-network access, [deploy/build-offline.sh](deploy/build-offline.sh) can download exact locked wheels on the host and install them offline in a temporary build context. It preserves TLS/checksum verification and currently requires Linux x86_64 with Python 3.12.

### Docker Compose

```sh
cp .env.example .env
# Configure integrations and optional LAN access in this local, ignored file.
docker compose --env-file .env -f deploy/compose.yaml up -d --build
```

Compose binds the WebUI to loopback by default. For LAN access, set `RIPE_BIND_IP` to a local interface address and add the hostname/IP used to open the UI to `RIPE_ALLOWED_HOSTS`. Configure `RIPE_APPDATA` and `DOCKER_GID` for the host. Inspect the resulting configuration before starting it.

### Unraid Docker tab

Copy [deploy/my-ripe.xml](deploy/my-ripe.xml) to `/boot/config/plugins/dockerMan/templates-user/my-ripe.xml`, then use **Docker → Add Container → ripe**. The template uses the published GHCR image; change Repository to `ripe:stage1` to run a local build. Review the appdata path, host bind, allowed hosts, socket group and integration settings before starting.

The template defaults to a loopback WebUI binding. For LAN access, change its publish address and WebUI URL, and include the chosen hostname/IP in the allowed-hosts setting. The container runs as UID 99/GID 100, the usual Unraid `nobody:users` identity. Give that user access to Ripe's appdata directory without changing ownership of unrelated or existing application data.

| Host data | Container path | Access |
|---|---|---|
| Ripe appdata directory | `/config` | Read/write, Ripe data only |
| `/var/run/docker.sock` | `/var/run/docker.sock` | Read-only mount; API allowlist in code |
| `/boot/config/plugins/dockerMan/templates-user` | `/host/templates` | Read-only, Unraid only |
| `/etc/unraid-version` | `/host/unraid-version` | Read-only, Unraid only |

A read-only socket mount does not make Docker's API read-only. Ripe separately allows only the container/image GET operations it needs. There are no pull, exec, restart, recreate or update routes. Check `stat -c '%g' /var/run/docker.sock` and use that supplementary group instead of enabling privileged mode.

The v1 WebUI has no login. Keep it on a trusted network; do not publish it directly through an internet-facing reverse proxy or tunnel. The container listens internally on all interfaces and relies on the configured host bind and firewall.

## Configure integrations

Configure Home Assistant directly in **Ripe Settings → Connect Home Assistant**.
Other configuration belongs in local environment variables, the Unraid template,
or Ripe's Settings database. Do not commit deployment-specific addresses,
recipients, tokens or app profiles.

| Variable | Purpose | Default |
|---|---|---|
| `HA_URL` | Legacy Home Assistant URL fallback; saved app connection takes precedence | Unset |
| `HA_TOKEN` | Legacy token fallback; prefer the private field in Ripe Settings | Unset |
| `OLLAMA_URL` | Local Ollama endpoint for private profile analysis | Unset |
| `LOCAL_MODEL` | Already installed Ollama model | `qwen3:8b` |
| `GITHUB_TOKEN` | Optional public-release API rate limit increase | Unset |
| `GEMINI_API_KEY` | Optional public changelog classification/second opinion | Unset |
| `GEMINI_MODEL` | Gemini model identifier | `gemini-2.5-flash` |
| `DASHBOARD_URL` | Dashboard URL included in notifications | `http://localhost:8087` |
| `TZ` | Initial scheduling timezone | `UTC` in Docker |
| `RIPE_CONFIG_DIR` | Private Ripe data directory | `/config` |
| `RIPE_ALLOWED_HOSTS` | Comma-separated UI hostnames/IPs without ports | Loopback names/addresses |
| `RIPE_UI_TOKEN` | Optional shared token. When set, Settings, logs, all connection/settings endpoints and every change require it (browser login prompt: any username, token as password). The dashboard and app pages stay readable. Basic/Bearer credentials are unencrypted over plain HTTP and failed attempts are not rate limited, so put a TLS reverse proxy in front if the LAN is not trusted. | Unset (no login) |

The Home Assistant token, GitHub token and Gemini API key can each be entered in
their own password field in Ripe Settings; the environment variables above remain
a fallback. Saved values are never returned to the browser: Settings shows only
"Set (from Settings)", "Set (from environment)" or "Not set".

- **Precedence:** a value saved in Settings overrides the environment variable;
  with nothing saved, the environment variable is used.
- **Blank submit:** an empty field keeps the current value and never copies an
  environment value into Settings.
- **Clear:** removes only that provider's saved value and restores the
  environment fallback immediately and after restart ("Not set" if there is none).
- **Test:** checks the currently effective credential. GitHub calls
  `/rate_limit` and shows the hourly core limit; Gemini lists models. A new value
  must be saved before it is tested.
- **Storage:** `/config/secrets/github.json` and `gemini.json` (0600, directory
  0700), separate from settings and profiles. Changes apply to the next poll
  without a restart.

A GitHub token needs no write permissions. Gemini is optional and falls back to
local classification on errors or rate limits.

### Home Assistant connection

Open **Settings → Connect Home Assistant**, enter its server URL and a long-lived
access token, then save. Create the token in your Home Assistant profile →
**Security → Long-lived access tokens**. **Test saved connection** checks the
read-only REST API; it does not run the household notification script. Saving
also requests another inventory check. If collection is already running, a new
check is queued afterward. The connection serves both update discovery and the
existing script notifications.

The token is stored separately from general settings and profiles in
`/config/secrets/home-assistant.json` (directory mode 0700, file mode 0600).
Back up this small private file alongside the SQLite database; never put it in
Git or a shared diagnostic export. Tokens loaded from this file are included in
the secret-redaction denylist for storage, logs, profiles and model payloads.

A blank token field keeps the current token. A changed server URL requires a
new token or removal of the old one. **Remove connection** disables the live
connection and persists that choice, so old environment credentials are not
silently reactivated after a restart. Existing `HA_URL`/`HA_TOKEN` deployments
continue working as a fallback until a connection is saved in the app. The
interface identifies that fallback. Demo mode cannot view, edit or test live
connection details. TLS/proxy redirects are not followed with the token.

### Unraid dashboard icon

New templates and rebuilt images use the glossy fruit icon. For an existing
container, copy its URL from Ripe Settings, edit the Unraid template in Advanced
View and replace **Icon URL**, then apply:

```text
https://raw.githubusercontent.com/Crimson3076/unraid-ripe/main/ripe/static/icon.png
```

The image also carries `net.unraid.docker.icon`. An older saved template label
can override it. Refresh the dashboard if Unraid still shows a cached icon.
The fruit also appears in Ripe's own sidebar and browser favicon.

Use an Ollama endpoint that you control on the local network. Ripe does not pull models. Select an already installed model, including a larger model if suitable for your hardware. A successful `/api/tags` request confirms model availability, not classification quality.

Set an IANA timezone and confirm it in Settings. Container timezone is not inherited automatically from the host. Saved Settings take precedence over initial environment defaults. Quiet hours start at **22:00–09:00**, and the weekly digest defaults to **Monday at 09:00**, in the configured timezone.

## Use Ripe

Open the WebUI, choose **Check for updates**, and review source errors. Missing versions, notes or analysis remain **Unknown**. A clearly labelled demo with isolated synthetic data is available for exploring the interface without integrations.

Each app has an editable tier, exposure, login status, dependencies, relevant non-secret config keys and upstream repository mapping. Provide only facts needed to judge changes. Entire configuration files are not required or mounted. Sensitive-looking keys and values are stripped before storage and again before local inference.

Pending release records show classifications, evidence quotes and source links. After an external update changes an app's detected installed version, releases at or below that version move into history. History records observed versions; it does not imply that Ripe performed an update.

### Waiting rules

- Infrastructure starts with a 21-day soak; other tiers start with 14 days. Each tier is configurable.
- A newer release resets the quiet soak. An older release that already completed its soak can remain a target; one superseded before finishing does not silently become ripe later.
- The optional patch exception uses a 3-day soak when the first release in the major/minor series is known to have passed the full soak. Missing lineage dates are not guessed.
- An applicable security fix can recommend the earliest pending version containing the fix before the newest version ripens. With multiple fixes, the target must contain all known applicable fixes. Installation remains the user's decision.
- Major version changes, database major changes, prereleases and latest-only images are shown independently of LLM classifications. A latest-only image offers only “latest” or “wait”.

Unknown applicability is treated conservatively. A “does not apply” conclusion requires an exact profile quote. Advisory IDs always make a line a security item; otherwise categories come from the model, never from keywords. Breaking-looking lines labelled as harmless, and model disagreements on a risk, are flagged for review.

### How release notes reach the model

1. **Prepared in code.** Each release's notes are split into numbered lines. Contributor lists, "Full Changelog"
   links, code blocks and PR/author suffixes are dropped. Dependency bumps (Dependabot, Renovate, `chore(deps)`)
   become "Under the hood", CI/test/style commits are skipped, and any line with a CVE or GHSA ID is a security
   item. None of that needs a model; a release made only of such lines makes no model call at all.
2. **Labelled, not written.** The remaining lines go to the model in small batches (default 8k context). It returns
   only `{id, category, short text, severity, notable}` per line, constrained by a JSON schema. Because a label
   points at a line id, every claim cites a real line of the notes; there is no free-form quoting to verify or drop.
   A line with explicit breaking wording (or under a "Breaking changes" / "Upgrade notes" heading) that comes back
   labelled as something harmless is flagged for review. Ordinary words like "must" or "required" are not.
3. **Built in code.** Tags, the security/breaking/migration lists, "Since your version" and "If you need to roll
   back" are all assembled from those labels when a page is opened. They never go stale and cost no model calls.
   Dependency manifest changes and image config changes are listed directly as facts.
4. **Checked against your setup, once per app.** One local call per app looks at every security, breaking and
   migration item in its pending releases with the app's sanitized profile. "Does not apply" and "might apply"
   need an exact quote from the profile; anything unclear stays "applies".
   Answers are saved per line, so later checks only ask about new lines, or about everything if the profile, model or
   prompt changed. An answer that cannot be verified is asked for three times, then the line stays "applies".

Labels are cached per release text, prompt and model, and shared by every app that tracks the same upstream.
Versioned prompts live in [ripe/prompts](ripe/prompts). Public-source labelling can use Ollama, Gemini or both
(second opinion: the riskier label wins per line, and a disagreement on a risk is flagged). Profile analysis always
uses local Ollama. Gemini receives only public release lines, the public app name and version.

**Sharing a GPU.** Settings → *Context window* (default 8192) and *Keep model loaded for* (Ollama `keep_alive`,
default `1m`) keep Ripe from holding VRAM other services need. Using the same model as Home Assistant avoids
model swaps; `0` unloads right after each call. Ripe can also point at a different Ollama host than the one
Home Assistant uses.

Logs include sanitized model output, prompt version, model/provider, input size, duration, retries and any
dropped or missing line ids.

### Detection limits

Ripe uses OCI source/version labels, then Unraid template project/support links, with manual mappings available. Public Docker Hub, GHCR and LinuxServer registry lookups are supported. Digest-to-version matching is bounded to 12 candidate tags; private registry authentication is not implemented. Incomplete tag listings do not establish latest-only status. Image change dates record when Ripe first observed a changed digest.

Exposure through reverse proxies/tunnels, application authentication, relevant config keys and dependencies remain editable profile facts. Ripe does not inspect arbitrary application files or proxy databases. Home Assistant full notes use its read-only WebSocket request where supported; some entities provide only summaries or omit dates. Missing dates prevent invented soak deadlines. Unraid notes come from the official `unraid/docs` repository. Unraid plugins are out of scope.

### Home Assistant notifications

Notifications start disabled. In Settings, configure a Home Assistant script entity, recipients, channel, timezone, quiet hours and a dashboard URL reachable by the recipients before enabling them. Ripe calls only the configured script, never `notify.mobile_app_*` directly.

The script must accept the fields `people` (list), `title`, `message`, `home_only` (false), `tag` and `channel`. For example, a locally configured `script.ripe_notifications` can translate this payload into the notification system used by the installation. Script names, recipients and channel names are user configuration, not built-in defaults.

Weekly digests summarize ripe, security and read-first counts plus the next ripening. New applicable security findings are queued immediately; quiet hours defer delivery. Test notifications honor quiet hours too. Mocked request success does not establish phone delivery; verify the configured script in the actual deployment.

## Develop and test

The optional settings interaction check uses Node and `jsdom@26.1.0`:
`RIPE_PYTHON=.venv/bin/python RIPE_JSDOM=/path/to/node_modules/jsdom node tests/test_settings_ui.cjs`.
It checks the private connection form, token clearing, general-settings isolation,
saved connection tests, disconnect behavior, icon URL copying and demo protection.

Python 3.12 or newer is required. Use the existing checkout; an isolated cloud task does not need a Git worktree.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --no-deps -r requirements-dev.lock
.venv/bin/python -m pytest
RIPE_CONFIG_DIR=/tmp/ripe-dev .venv/bin/python -m ripe
```

The development listener defaults to `127.0.0.1:8087`. A local request to `/health` checks HTTP readiness. Exercise the dashboard and representative detail pages as well; a healthy process does not prove integration connectivity.

Tests cover version ordering, patch ripeness, soak resets, security targets, read-only collectors, evidence, privacy and notifications. The RomM regression is a synthetic example: an obsolete `roms_folder` setting applies when present, while a CORS change does not apply when the profile explicitly excludes cross-origin clients. It does not contain a real installation's profile.

## Deployment acceptance checklist

1. Review mounts, file ownership, socket group, host binding and allowed hosts. Only Ripe appdata should be writable.
2. Poll once and compare representative Docker, Home Assistant and Unraid versions with their own interfaces. Resolve errors or retain explicit unknowns.
3. Check a completed local model call and its citations. If Gemini is enabled, verify provider logs and the local-only profile-analysis split.
4. Map unresolved upstream repositories and enter relevant non-secret profile facts.
5. Configure timezone and notifications, then confirm a test and the weekly digest outside quiet hours.
6. Confirm polling did not pull/tag images, create/restart containers, execute commands, install updates or modify host configuration. Ripe's database/cache and explicitly enabled notifications are expected writes.

Stage 1 contains no guided-update, backup, rollback, chat or auto-update machinery.

## Plain-English summaries

After labelling, Ripe makes one local model call per app that rewords everything since your version as a short summary:
before you update, security problems fixed, what was added, what was fixed and what changed. Each sentence must cite the
release lines it came from, and is dropped if it contains a number or setting those lines lack. The original lines stay
under "Full list in the developers' words". Summaries are cached until the changes or the model change, always use the
local model, and are skipped when it is unavailable; the labelled lines are shown instead.

## Automatic app profiles

On every scan Ripe fills in each untouched app profile from what Docker already exposes (GET-only): upstream repo
(OCI label, Unraid template, known mapping), exposure (port bindings), dependencies (env hosts, links, small shared
networks), tier, config context and, with one probe of the local web UI, whether the app has its own login. Each field
records its evidence; editing a field marks it as yours and it is never overwritten. Env values are read only for
`*_HOST`, `*_URL`, `*_PORT`, `*_VERSION` and `TZ`, never for names containing TOKEN/KEY/PASS/SECRET/AUTH. Profiles
go only to the local model, never to Gemini.

Optional, off by default (Settings → Internet exposure sources): mount an Nginx Proxy Manager `database.sqlite` or a
cloudflared `config.yml` read-only and enter its path; containers they forward to are marked internet-facing.
