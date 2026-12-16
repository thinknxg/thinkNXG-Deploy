# thinkNXG

**thinkNXG & thinkNXG ERP Deployment Manager** — deploy, upgrade and maintain self-hosted thinkNXG Version 16 stacks from your desk.

<img src="thinknxg_deploy/public/images/thinkNXG-version-16.svg" alt="thinkNXG Version 16" height="24">

thinkNXG automates the full lifecycle of a self-hosted deployment: connecting a fresh server, building a Docker image with the framework and apps you choose, deploying the site behind Traefik, and later checking for updates, taking backups and upgrading with automatic rollback. Every step runs through Ansible and is logged.

Supported ecosystem: **thinkNXG, thinkNXG ERP, thinkNXG and Custom Apps.**

## Features

- **Framework versions** – thinkNXG Version 16 (default) and Version 15, each with its own recipe (Python, Node, base image, MariaDB, Redis, thinkNXG_docker reference). Versions are records (`App Version`), so new versions are configuration, not code.
- **Framework sources** – install on the official thinkNXG Framework or on [thinkNXG Framework](https://github.com/thinknxg/thinkNXG/tree/version-16), or register your own fork. A framework source replaces the framework; it is never installed as an extra app.
- **Apps from any Git host** – GitHub, GitLab, Bitbucket or self-hosted, any organisation, public or private, by branch or tag. Paste a web link such as `…/tree/version-16` and the branch is picked up.
- **Detected metadata** – package name, title, version, `required_apps`, thinkNXG requirement (`[tool.bench.thinkNXG-dependencies]`), Python and Node requirements and the exact commit are read from the repository (files are parsed, never executed).
- **Compatibility checks before every build and upgrade** – framework major version, Python version, each app's thinkNXG requirement, missing or circular dependencies, duplicate packages and non-thinkNXG repositories. Apps are installed in dependency order.
- **Reproducible images** – every build gets a unique tag, records the commit and version of every app, and can pin individual apps to a commit.
- **Updates and upgrades** – detect new commits on branches and newer release tags, upgrade single apps or the whole stack (including the framework), with a mandatory pre-flight check, backup, maintenance mode, migrate, health check and automatic rollback.
- **Operations** – server preparation (Docker, Compose, Traefik, Let's Encrypt), scheduled server health checks, start/stop/restart/remove, backups on demand, and an `Ansible Log` for every run.

## Concepts

| DocType | Purpose |
| --- | --- |
| `App Version` | A framework version and its build/runtime recipe (`version-16`, `version-15`). |
| `Apps` | An app or framework source: repository, default branch/tag, per-version refs, optional encrypted token, detected metadata. Category: Framework, thinkNXG Official, thinkNXG, Third Party or Custom. |
| `App Catalog Source` | A Git organisation, group or workspace whose thinkNXG apps are imported into the catalog automatically (seeded: `thinknxg` on GitHub). |
| `Custom Image` | Framework source + apps (+ refs/commits) built into a Docker image on a server. |
| `thinkNXG Site` | A deployed site: server, image, installed apps with commits and versions, update and backup state. |
| `Site Upgrade` | A coordinated upgrade of one site, with its compatibility report, backup and log. |
| `Imported Site` | A site found on a server that thinkNXG Deploy did not deploy, with its bench and apps. Listed for reference until it is migrated. |
| `Site Migration` | The move of an imported site onto a thinkNXG-managed stack: pre-check report, new site, backup, log, cut-over and roll back. |

The catalog seeded on install contains thinkNXG (`thinkNXG/thinkNXG`), thinkNXG Framework (`thinknxg/thinkNXG`, version-16) and thinkNXG ERP (`thinkNXG/thinkNXG ERP`). Seeding never overwrites records you have changed.

### All thinkNXG apps by default

The **thinkNXG** `App Catalog Source` (GitHub organisation [`thinknxg`](https://github.com/thinknxg)) is seeded and enabled on install. A background job lists every repository in the organisation and adds each one that contains a thinkNXG app to the catalog, in the *thinkNXG* category; it runs right after install and then daily, and **Sync Now** runs it on demand.

- Every repository is checked with git; repositories without a thinkNXG app (websites, mobile apps, infrastructure) are skipped and listed in the source's *Repositories* table with the reason.
- A repository with a `version-16` (or `version-15`) branch uses it for that framework version; otherwise its default branch is used and the compatibility check decides.
- A framework fork in the organisation (package `thinkNXG`) becomes a framework source; a repository already in the catalog is left as it is.
- Later syncs add new repositories and refresh detected metadata of apps imported earlier, but never change their name, branch, enabled flag or anything else you edited. Repositories removed from the organisation stay in the catalog.
- Forks are included and archived repositories are skipped; both are options, and *Exclude Repositories* takes names or patterns such as `*-demo`.
- Only public repositories are imported unless *Include Private Repositories* is set with a read-only access token; private apps can then be used by System Managers only, like any private source.

Add more sources for other organisations on GitHub (or GitHub Enterprise), GitLab groups, Gitea / Forgejo organisations or Bitbucket workspaces. An app from the organisation that provides the same package as another catalog entry (for example thinkNXG ERP and thinkNXG ERP, both `thinkNXG ERP`) is a separate source: choose one per site; the compatibility check refuses both together.

### Valid combinations

| Framework source | Apps | Result |
| --- | --- | --- |
| thinkNXG `version-16` | — | thinkNXG Framework only |
| thinkNXG `version-16` | thinkNXG ERP, custom apps | thinkNXG + thinkNXG ERP (+ custom) |
| thinkNXG `version-16` | — | thinkNXG Framework only |
| thinkNXG `version-16` | thinkNXG ERP, custom apps | thinkNXG Framework + thinkNXG ERP (+ custom) |

thinkNXG ERP and every other app are independent of the framework source; thinkNXG Framework is not a replacement for thinkNXG ERP.

## Prerequisites

- A bench running thinkNXG v15 or v16 with the `thinknxg_deploy` app installed. The app itself is compatible with thinkNXG `>=15,<17`.
- Ansible on the bench host. `ansible-core` is a declared dependency, so `bench get-app` installs it into the bench's virtualenv; workers find it there even when `env/bin` is not on PATH. On a bench where the app was added before this dependency existed, run `bench setup requirements` (or `./env/bin/pip install ansible-core`) and `bench restart`. Only `ansible.builtin` modules are used, so no Ansible collections are needed.
- `git` on the bench host (used for repository validation and update checks), and outbound HTTPS to the Git hosts' APIs (`api.github.com` for the default catalog source).
- A target VM or bare-metal host (Ubuntu 22.04 LTS or newer recommended) with SSH access and a `sudo`-capable user.
- Ports 22, 80 and 443 open on the target.
- A domain name for HTTPS (optional; a free `traefik.me` name is used otherwise).

Docker (with Compose and Buildx), Traefik and the other runtime dependencies are installed on the target during server preparation.

## Quick start

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app https://github.com/thinknxg/thinkNXG-Press --branch develop
bench --site your.site install-app thinknxg_deploy
bench restart
```

Open **/self-host** (or the **thinkNXG** workspace in the desk) and follow the steps:

1. **Server** – add the host and SSH user, verify the connection.
2. **Version & Apps** – choose the framework version and framework source, select apps (dependencies are selected for you), add custom apps, then **Check & Continue** to run the compatibility check.
3. **Domain** – optionally point your domain at the server.
4. **Deploy** – the server is prepared, the image is built, and the site is created and started.

Default login on the new site: `Administrator` and the generated password shown at the end of the deployment (also available on the `thinkNXG Site` record).

## Custom apps

Add a custom app from the installer (**Add Custom App or Framework Fork**) or as an `Apps` record in the desk.

- **Repository URL** – any `https://` or SSH Git URL (`git@host:owner/repo.git`, `ssh://git@host:2222/owner/repo.git`). Credentials inside URLs, `git://`, `file://`, `ext::` and other schemes are rejected. Hosts on private or loopback networks are blocked unless the site config sets `thinknxg_allow_private_git_hosts: 1`.
- **Branch or tag** – validated against git's reference rules; **Check Repository** lists the branches and tags it finds.
- **Private repositories** – supply an access token (and, if your host needs it, a username; defaults are `x-access-token` for GitHub, `oauth2` for GitLab, `x-token-auth` for Bitbucket). Tokens are stored in an encrypted Password field.
- **SSH deploy keys** – see below.
- **Per-version refs** – on the `Apps` record, the *Version References* table maps each framework version to the branch or tag to use.
- **Framework forks** – a repository providing the `thinkNXG` package is registered as a framework source and offered next to thinkNXG and thinkNXG.

Private sources can only be used by the user who added them and by System Managers. Deploy users can edit only the sources they created.

### SSH deploy keys

Enter an SSH repository URL to use a deploy key instead of a token. SSH sources are always private sources.

1. **Generate deploy key** creates an Ed25519 key. Add the public key shown as a **read-only deploy key** on the repository (GitHub: *Settings → Deploy keys*; GitLab: *Settings → Repository → Deploy keys*). You can paste an existing unencrypted key instead; keys protected by a passphrase are refused because builds run unattended.
2. **Fetch Host Keys** looks up the Git server's host keys with `ssh-keyscan` and shows their SHA256 fingerprints. Compare them with the ones your host publishes (for example GitHub's *SSH key fingerprints* page) before pinning them, or paste `known_hosts` lines yourself. Every later connection uses `StrictHostKeyChecking=yes` against these pinned keys only, so a changed or spoofed host key stops the clone.
3. **Check Repository** clones over SSH to confirm the key works and detect the app's metadata.

How keys are handled:

- The private key is encrypted with the site's encryption key, kept in a hidden field no role can read, and never returned to the browser; only the public key and fingerprint are shown. Keys generated in the installer wait in the cache, encrypted and bound to the user, for at most an hour until the app is added.
- On the controller, git runs ssh with only that key (`IdentitiesOnly`, no agent, no `~/.ssh/config`, no password prompts, no forwarding). The key and `known_hosts` are written with mode `0600` to a temporary directory that is deleted after each command.
- In image builds, every SSH source gets a build-only host alias with its own key, because GitHub and most hosts accept a deploy key for one repository only. Keys and host keys reach the build as the `ssh_bundle` BuildKit secret. The ssh configuration is created in `/tmp` and removed in the same build step, so no key reaches an image layer. `openssh-client` is added to the builder stage only when a source uses SSH. The build manifest records the real repository URL, not the alias.
- Private key blocks are masked in build logs, error messages and API responses.

The controller (the machine running this app) needs `openssh-client` (`ssh`, `ssh-keyscan`) for SSH sources.

## Importing existing sites

Servers that already run thinkNXG / Frappe benches can be added like any other server. On the `Server` form, **Import Existing Sites** scans the server over SSH (read only) and lists every bench it finds:

- **Docker** – one bench per Compose project (or stand-alone container), read from the running backend container. Stopped projects are listed as stopped.
- **Installed directly** (`bench init`) – benches under `/home`, `/opt`, `/srv`, `/root`, `/var/www` and `/usr/local`.

For each site it shows the apps installed on it (when the site's database is reachable) and, for every app on the bench, its version, branch, commit and repository; apps are linked to catalog entries when the repository or package matches. Credentials in repository URLs are removed, and no passwords or `site_config.json` values are read. Sites already deployed by thinkNXG Deploy are shown but cannot be imported again.

Pick the sites to import; each becomes an `Imported Site`. **Scan Again** (on the server dialog or any imported site) refreshes all imported sites of that server, and marks sites that are gone as *Not Found*. Imported sites are listed for reference only: thinkNXG Deploy does not back up, upgrade, restart or remove them. The server needs `python3`, and Docker scans need the SSH user to be able to run `docker` (the scan runs with `become`).

### Migrating an imported site to thinkNXG Deploy

An imported site can be moved onto a stack that thinkNXG Deploy builds and manages, so it gets backups, upgrades and restarts like any other site. Open the `Imported Site` and choose **Migrate to thinkNXG Deploy**. The dialog first checks the site and lists what blocks it and what is not carried over.

1. **Pre-check.** The apps installed on the site must each have a git repository and a known commit, and match an entry in the app catalog (add private apps to the catalog first). The framework version must be set up under *Framework Versions*. Apps on the bench but not installed on the site are left out.
2. **Prepare (no downtime).** An image is built from the exact commits the old site runs, a new `thinkNXG Site` is created for the same domain, and its stack is started with the web frontend held back, so the domain is not routed to it yet.
3. **Cut over (short downtime).** The old site goes into maintenance mode and is backed up (database, public and private files). The backup is restored into the new site, the old site's encryption key is carried over (so saved passwords and API secrets still work) and the site is migrated. User and File counts must match the old site, otherwise nothing is switched. Then the old site is stopped and the new frontend starts. If anything fails before that point, the old site is put back in service.
4. **Way back.** Nothing on the old site is deleted. **Roll Back to Old Site** stops the new site and starts the old one; changes made on the new site after the cut-over are not copied back.

Docker benches are stopped by stopping their Compose project's containers. Benches installed directly are stopped through their supervisor group when there is one; otherwise the log tells you to stop the services yourself (the site stays in maintenance mode). Not carried over: settings in the old `site_config.json` (except the encryption key), cron jobs and backups outside the bench, and files outside the site folder. After the move, sign in with the old site's users; the administrator password is the old one. The backup used stays on the server under `/home/<bench>/migration/<id>`.

## Updates, backups and upgrades

From **My Sites** (`/sites`) or the **Maintenance** menu on a `thinkNXG Site`:

- **Check for Updates** compares each installed commit with its branch, or lists newer release tags for tag-based installs.
- **Back Up Now** runs `bench backup --with-files` and copies the backup to `/home/<bench>/backups/<timestamp>` on the server.
- **Automated backups and restore** (Applications → Details → *Backups*): scheduled onsite and offsite (S3-compatible) backups per site, retention, downloads and restore with a safety backup. See [docs/backup-and-restore.md](docs/backup-and-restore.md).
- **Administrator password and HTTPS** (Applications → Details → *Maintenance* / *Domain*): change a site's Administrator password and provision, check and troubleshoot Let's Encrypt certificates without SSH. See [docs/admin-password-and-https.md](docs/admin-password-and-https.md).
- **Server resources** (Servers → Resources, Applications → *Maintenance*): find what uses the CPU, memory and disk, apply a resource profile to an application and free disk space. See [docs/server-resources.md](docs/server-resources.md).
- **Migrate** (Applications → Details → *Maintenance*, or `thinkNXG Site` → *Migrate Now*) runs `bench migrate` and clears the cache for a deployed site, for changes made outside an upgrade. It can take a backup first and restart the application containers (backend, workers, scheduler, websocket; never the database) afterwards. The site is in maintenance mode while it runs and is always switched back on, also on failure. It runs in the background; progress and errors show in the drawer and in Activity Logs.
- **Restart** restarts the site's containers (short downtime).
- **Upgrade** creates a `Site Upgrade`. Choose which apps to upgrade (others stay on their deployed commit), optionally include the framework, or move an app to another branch or tag. Then:
  1. **Checking** – target refs are resolved and the full compatibility check runs. Major version changes require *Allow Major Version Change* and a backup; downgrading a major version is refused.
  2. **Backing Up** – a full backup (on by default).
  3. **Building Image** – a new image with a new tag; the previous image stays on the server. With *Fast Build* (on by default) and the framework and version unchanged, the build starts from the site's current image and fetches, installs and compiles only the upgraded or added apps, usually a few minutes instead of a full rebuild. A full build runs instead for framework or version changes, after 5 fast builds in a row (to pick up base-image updates and keep images lean), or automatically whenever a fast build cannot be used; the reason is shown in the upgrade log.
  4. **Migrating** – maintenance mode on, containers switched to the new image, `bench migrate`, cache cleared, health check, maintenance mode off.
  5. On failure, the previous image is restored and the backup is restored (*Roll back on failure*). A completed upgrade can also be rolled back manually from the `Site Upgrade` form.

Upgrading without a backup is possible but must be chosen explicitly; such upgrades cannot be rolled back.

## Build pipeline

Images are built on the target server with `docker buildx` from a Containerfile shipped with this app (`thinknxg_deploy/utils/ansible/files/Containerfile`), using the build stages and resources of the configured [thinkNXG_docker](https://github.com/thinkNXG/thinkNXG_docker) reference (`main` for v16, `version-15` for v15).

- The base image tag comes from the version recipe, independently of the framework branch, so tags and forks build correctly.
- `apps.json` and the framework repository URL are passed as BuildKit secrets, so tokens never end up in image layers, build arguments or logs.
- After `bench init`, `stack_manifest.py` pins requested commits (reinstalling requirements and rebuilding assets when anything changed) and writes `/home/thinkNXG/thinkNXG-bench/thinknxg-build.json` with the repository, branch, commit and version of every app.

### Version recipes

| | Version 16 | Version 15 |
| --- | --- | --- |
| Python | 3.14 | 3.11 |
| Node | 24 | 20 |
| Base image | `thinkNXG/build:version-16`, `thinkNXG/base:version-16` | `thinkNXG/build:version-15`, `thinkNXG/base:version-15` |
| thinkNXG_docker | `main` | `version-15` |
| MariaDB | `mariadb:11.8` (`--innodb-snapshot-isolation=OFF`) | `mariadb:10.6` |
| Redis | `redis:8.6-alpine` | `redis:6.2-alpine` |
| Default prebuilt image | `thinkNXG/thinkNXG ERP:v16.63.0` | `thinkNXG/thinkNXG ERP:v15.76.0` |

These values come from the thinkNXG_docker v16 setup and can be changed per `App Version` record. Existing v15 sites keep their recipe; nothing is upgraded implicitly.

## Security

- Repository URLs, refs, app names, image names, domains and SSH parameters are validated before use.
- Git runs without a shell, with an isolated configuration, no credential helpers, hooks disabled and only the repository's own protocol (HTTPS or SSH) allowed; tokens are supplied through `GIT_ASKPASS`, never on the command line, and SSH uses a locked-down command with pinned host keys (see *SSH deploy keys*).
- Tokens, passwords and `apps.json` are redacted from Ansible logs, error messages and API responses. Secret files on the server are created with mode `0600` and deleted after the build. Ansible tasks that handle secrets use `no_log`.
- All API endpoints require a logged-in user and check document permissions; running arbitrary playbooks is no longer exposed as an API.
- Existing plaintext tokens are moved to encrypted storage by a patch.

## Dashboard and navigation

The portal is a responsive dashboard with a collapsible sidebar, a top bar (breadcrumbs, search, notifications, docs, theme switcher, profile menu) and light, dark and system themes. Search opens with `Ctrl K` (or `/`).

| Page | What it shows |
| --- | --- |
| `/dashboard` | Server, application and deployment counts, infrastructure overview, recent deployments (search, filter, sort, pagination) and an activity feed |
| `/servers`, `/server?name=…` | Servers with SSH status; a server page with overview, resources, applications and logs; prepare and scan actions |
| `/sites` | Applications as a table or cards, with a detail drawer (health, apps and versions, domain, deployment history, logs) and the upgrade controls |
| `/domains` | Domains of deployed applications, SSL state, an on-demand DNS check, and setup guidance |
| `/deployments` | Deploys, upgrades and image builds with their state; `?view=history` for the full history |
| `/health` | Docker, Compose and Traefik state per server and the state of its applications |
| `/log` | Activity logs with a terminal-style output viewer |
| `/ssh-keys`, `/settings` | The public key with copy-and-paste instructions; account, theme and (for System Managers) administration links |

Every figure comes from the records the app keeps. CPU, memory, disk and uptime are read over SSH only when you press **Measure now** on a server page (the `server_metrics.yml` playbook is read-only); until then those fields show a dash. The history chart plots measurements taken from your browser and does not interpolate between them. Rollback is offered only where it exists: an upgrade can roll back automatically on failure.

The design system lives in `public/css/ui.css` (tokens, components, dark theme) and `public/js/ui.js` (shell behaviour, no dependencies). Icons are an inline Lucide subset in `templates/macros/lucide.html`.

## Development

```bash
cd apps/thinknxg_deploy
pre-commit install
python -m pytest -q          # stack library, compose template, build script (no bench needed)
bench --site test_site run-tests --app thinknxg_deploy   # doctype tests
```

The framework-independent logic (URL and ref validation, metadata parsing, compatibility planning, redaction) lives in `thinknxg_deploy/stack/` and has no thinkNXG dependency.

CI (`.github/workflows/ci.yml`) runs the unit tests and an Ansible syntax check of every playbook, and installs the app on thinkNXG `version-16` and `version-15` benches to run the doctype tests. Linters run in `linter.yml`.

### Known limitations

- Building images and deploying requires a server with Docker; these paths are covered by Ansible syntax checks and unit tests of the template and build scripts, not by an end-to-end test in CI. Git over SSH (deploy key, pinned host key, per-source build aliases) is tested against a local `sshd`; `docker buildx` itself is not run in CI; use the checklist in [docs/testing-on-a-server.md](docs/testing-on-a-server.md) on a test server.
- `bench get-app` cannot clone a bare commit, so pinning works by building from a branch or tag and checking out the commit afterwards; the commit must be reachable from the remote.
- Backups and upgrades apply to sites deployed from a thinkNXG custom image.

## Trademarks

thinkNXG, thinkNXG Framework and thinkNXG ERP are trademarks of thinkNXG Technologies Pvt. Ltd. and are used here only to identify compatible software. The "thinkNXG Version 16" badge is a plain text label and does not use the thinkNXG logo.
## Support

- Issues and feature requests: <https://github.com/thinknxg/thinkNXG-Press/issues>
- Documentation: <https://docs.thinknxg.com/thinknxgframework>
- Community: <https://discuss.thinknxg.com>
- Sales: sales@kreatao.com

Share deployment logs only after checking them for secrets.

## License

MIT.

- [Deployment lifecycle: errors, resume, redeploy and timeline](docs/deployment-lifecycle.md)
