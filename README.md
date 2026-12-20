### Archived due to generic tool release

# Obsidian .deb mirror
100% Vibe Coded. This has had human review, but was written entirely by Deepseek 4.1 flash 1017.
The license for this is Creative Commons Zero license, v1.0 

A small, dependency-free Python tool that lists the Linux `.deb` packages from
[`obsidianmd/obsidian-releases`](https://github.com/obsidianmd/obsidian-releases/releases)
and generates a **flat apt repository** and a browsable directory index. It can also
commit and push the generated index to Git for deployment to Cloudflare
Workers/Pages. A 302 redirect points to the official release .deb

| Setting | Value |
| --- | --- |
| Repository directory | `~/domains/obsidian-repo` |
| Schedule | Daily at 04:17 (cron) |
| Versions retained | 1 (latest only) |
| Architectures | All available (currently `amd64`) |
| Git | Auto-detected; commit + push when files changed |

## How it fits together

The `.deb` is ~103 MiB, which is too large for both GitHub (100 MiB per-file
limit) and Cloudflare Workers/Pages static assets (25 MiB per-file limit).
Instead of committing the archive, the tool:

1. Keeps the verified `.deb` locally for `file://` installs.
2. Generates a small apt index (`Packages`, `Release`, etc.).
3. Generates `_redirects`, mapping each package path to the **original GitHub
   release asset** with an HTTP 302.
4. Commits and pushes only the small files.

Cloudflare serves the index from the Worker and redirects the actual download to
GitHub. `apt` follows redirects transparently, so clients see one repository.

## What it produces

| File | In Git | Purpose |
| --- | --- | --- |
| `obsidian_<version>_<arch>.deb` | no | Verified release archive (local cache) |
| `obsidian_latest_<arch>.deb` | no | Symlink to the newest archive |
| `latest.txt` | yes | Newest mirrored version |
| `Packages` | yes | apt package index (from each `.deb`'s control data) |
| `Packages.gz` | yes | Gzipped package index |
| `Release` | yes | Flat-repository metadata with checksums |
| `SHA256SUMS` | yes | Checksums for the archives |
| `_redirects` | yes | Cloudflare 302 rules to upstream `.deb` assets |
| `obsidian.list`, `obsidian.sources` | yes | Ready-to-copy apt source files (one-line / deb822) |
| `index.html` | yes | Human-friendly listing with install instructions |
| `.mirror.lock`, `.mirror-state.json` | no | Runtime lock/state, ignored by Git |

The repository itself is unsigned, so apt clients must mark it `[trusted=yes]`.
That is normal for a personal mirror; HTTPS still protects traffic.

## Requirements

- Python 3.8+ (standard library only)
- `dpkg-deb` (part of `dpkg`, present on any apt-based system)
- Network access to `api.github.com` and `github.com`
- About 110 MB of free disk space per retained version
- For Git publishing: `git` and a configured `origin` remote

## Quick start

```bash
cd obsidian-deb-mirror

# Sync once, then install a daily cron job (default)
./install.sh

# Or choose the destination / retention / time
./install.sh --dest ~/domains/obsidian-repo --keep 2 --time 05:30
```

`install.sh` runs a full sync **before** installing the schedule, so a failure
never leaves you with a half-configured timer.

### Run manually

```bash
./mirror.py --dest ~/domains/obsidian-repo

# Keep the two newest versions for downgrades
./mirror.py --dest ~/domains/obsidian-repo --keep 2

# Include GitHub pre-releases
./mirror.py --include-prerelease

# Only mirror amd64 (repeat --arch for more)
./mirror.py --arch amd64

# Update files without committing/pushing
./mirror.py --no-git
```

Options:

| Option | Default | Description |
| --- | --- | --- |
| `--dest DIR` | `~/domains/obsidian-repo` | Output directory (created if missing) |
| `--keep N` | `1` | Recent versions retained per architecture; older ones are pruned |
| `--arch ARCH` | all available | `amd64`, `arm64`, `armhf`, or `i386` (repeatable) |
| `--include-prerelease` | off | Consider GitHub pre-releases as well |
| `--public-url URL` | `https://obsidian-repo.peterborough.dev/` | URL shown in the generated instructions |
| `--git` / `--no-git` | auto | Force or disable commit/push (auto = if `DEST/.git` exists) |

Environment variables: `OBSIDIAN_REPO_DIR` (default destination),
`GITHUB_TOKEN`/`GH_TOKEN` (optional; raises the 60 requests/hour API limit).

## Git automation

When `DEST` is a Git repository (auto-detected), each successful sync:

1. Ensures a small ignore block exists for `*.deb`, `.mirror.lock`,
   `.mirror-state.json`, and partial downloads.
2. Untracks any `.deb` that was previously committed.
3. Runs `git add -A` (equivalent to `git add *` plus staging deletions, which is
   required when an old version is pruned).
4. Commits with the message `updated to latest release` **only if** files changed.
5. Runs `git push`. If a previous push failed, it retries even when there are no
   new file changes.

If nothing changed (no new Obsidian release), generated files are byte-for-byte
stable: `Release` uses the upstream publication date, and `index.html` has no
"generated at" timestamp. A no-op run therefore produces **no commit**.

Credentials use your normal Git configuration (`credential.helper`, SSH agent,
etc.). `GIT_TERMINAL_PROMPT=0` is set so cron cannot hang on an interactive
prompt; failures are logged and the run exits non-zero.

## Deploying to Cloudflare Workers/Pages

Commit and push the folder as usual; the Worker/Pages project builds from the
repository. The generated `_redirects` is picked up by Cloudflare's static asset
hosting (Pages and Workers static assets), not by GitHub Pages.

- The index files are small and deploy normally.
- A request for `/obsidian_1.15.1_amd64.deb` receives a `302` to
  `https://github.com/obsidianmd/obsidian-releases/releases/download/v1.15.1/obsidian_1.15.1_amd64.deb`.
- `apt` follows that redirect when downloading.

The second command should show `302` and a `location:` pointing at GitHub. If it
returns `404`, `_redirects` was not deployed (or you are not on Cloudflare).

Caveats:

- This is a **redirect**, not a full offline mirror: if upstream deletes the
  release asset, the download stops working. For a true mirror, host the `.deb`
  yourself or otherwise use object storage such as Cloudflare R2.
- GitHub's release assets allow files up to 2 GB and do not count against your
  repository size; bandwidth is provided by GitHub.
- Set `--public-url` if your Worker is reachable at a different base URL so the
  copy-paste apt instructions in `index.html` are correct.

## Using the repository

### From the deployed Worker/Pages site

```bash
echo "deb [trusted=yes] https:// --your url here-- / ./" \
  | sudo tee /etc/apt/sources.list.d/obsidian.list
sudo apt update
sudo apt install obsidian
```

### On this machine (no web server needed)

```bash
echo "deb [trusted=yes] file://$HOME/domains/obsidian-repo ./" \
  | sudo tee /etc/apt/sources.list.d/obsidian.list
sudo apt update
sudo apt install obsidian
```

Local installs use the real `.deb` on disk and ignore `_redirects`.

## Scheduling

The default install uses your user crontab because it keeps running when you
are logged out:

```
17 4 * * * /usr/bin/python3 ".../mirror.py" --dest "~/domains/obsidian-repo" --keep 1 >> ~/.local/state/obsidian-deb-mirror/cron.log 2>&1 # managed: obsidian-deb-mirror
```

Inspect or remove it with `crontab -e` (look for the `# managed:
obsidian-deb-mirror` marker) or `crontab -l | grep obsidian-deb-mirror`.

Alternatively use a systemd **user** timer:

```bash
./install.sh --mode systemd
systemctl --user list-timers obsidian-deb-mirror.timer
journalctl --user -u obsidian-deb-mirror.service
```

User timers stop when you log out unless lingering is enabled:

```bash
sudo loginctl enable-linger "$USER"
```

## How it behaves

- Talks to the GitHub REST API once per run and picks the newest non-draft
  release(s) that actually contain a `.deb`. Releases without a `.deb` are
  skipped.
- Downloads over HTTPS and verifies GitHub's published SHA-256 digest and size
  before atomically moving the file into place. A failed download aborts the
  run before the index is rebuilt, so the last good repository stays intact.
- Hashes existing files on each run; unchanged files are not downloaded again.
- Rebuilds `Packages` from each archive's real control metadata via `dpkg-deb`,
  not from assumptions about the filename.
- Writes `_redirects` entries for every retained archive, pointing at the exact
  upstream release asset URL.
- Prunes only files matching `obsidian_<version>_<arch>.deb` that are no longer
  retained.
- Uses an exclusive lock (`.mirror.lock`), so overlapping cron/manual runs
  cannot corrupt the repository.
- Logs git commands and their output alongside the sync log.

## Files

| File | Purpose |
| --- | --- |
| `mirror.py` | The mirror itself (sync, index, redirects, git) |
| `install.sh` | First sync + cron/systemd schedule installation |
| `nginx.conf.example` | Example virtual host for serving the directory directly |
| `README.md` | This document |
