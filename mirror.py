#!/usr/bin/env python3
"""Mirror Obsidian desktop .deb releases into a flat apt repository.

Queries https://github.com/obsidianmd/obsidian-releases/releases, downloads the
newest .deb per architecture, verifies GitHub's SHA-256 digests, prunes old
versions (configurable), and regenerates:

    *.deb             downloaded packages (local cache; not committed to git)
    Packages          apt package index
    Packages.gz       gzipped apt package index
    Release           flat-repository metadata (unsigned)
    SHA256SUMS        checksums for the downloaded archives
    index.html        human-browsable directory listing
    latest.txt        newest mirrored version
    _redirects        Cloudflare redirects from .deb paths to upstream assets

The directory can be consumed locally with

    deb [trusted=yes] file:///path/to/dir ./

or over HTTP(S) with

    deb [trusted=yes] https://your.host/ ./

Requires Python 3.8+ and dpkg-deb (part of dpkg).
"""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

API_URL = "https://api.github.com/repos/obsidianmd/obsidian-releases/releases"
USER_AGENT = "obsidian-deb-mirror/1.0 (+https://github.com/obsidianmd/obsidian-releases)"
DEFAULT_DEST = "~/domains/obsidian-repo"
DEFAULT_PUBLIC_URL = "https://obsidian-repo.peterborough.dev/"

# obsidian_1.15.1_amd64.deb
DEB_RE = re.compile(
    r"^obsidian_(?P<version>[0-9][A-Za-z0-9.+~:-]*)_(?P<arch>amd64|arm64|armhf|i386)\.deb$"
)
KNOWN_ARCHES = ("amd64", "arm64", "armhf", "i386")


def log(message: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def die(message: str) -> None:
    log(f"error: {message}")
    raise SystemExit(1)


def human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{num} B"
        value /= 1024
    return f"{num} B"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def version_key(version: str) -> tuple:
    """Sort key roughly matching Debian version ordering for numeric versions."""
    parts = re.split(r"[.~+:-]", version)
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts)


def write_atomic(path: Path, data: bytes) -> None:
    temp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        temp.write_bytes(data)
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def acquire_lock(dest: Path):
    handle = open(dest / ".mirror.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        die(f"another mirror run is already active for {dest}")
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def fetch_releases(token: str | None, keep: int) -> list[dict]:
    per_page = min(max(keep * 3, 10), 100)
    url = f"{API_URL}?per_page={per_page}"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = json.load(response)
    except urllib.error.HTTPError as error:
        remaining = error.headers.get("x-ratelimit-remaining", "?")
        reset = error.headers.get("x-ratelimit-reset")
        detail = f"HTTP {error.code} (rate limit remaining: {remaining})"
        if reset and reset.isdigit():
            detail += f", resets at {datetime.fromtimestamp(int(reset), timezone.utc):%Y-%m-%d %H:%M UTC}"
        if error.code == 403 and remaining == "0":
            detail += "; set GITHUB_TOKEN to raise the limit"
        die(f"GitHub API request failed: {detail}")
    except urllib.error.URLError as error:
        die(f"cannot reach GitHub API: {error.reason}")

    if not isinstance(data, list):
        die("unexpected response from GitHub API")
    return data


def select_assets(
    releases: list[dict],
    arches: set[str] | None,
    keep: int,
    include_prerelease: bool,
) -> dict[str, list[tuple[dict, dict, str]]]:
    """Return arch -> [(release, asset, version)] newest first, at most `keep`."""
    picks: dict[str, list[tuple[dict, dict, str]]] = {}

    for release in releases:
        if release.get("draft"):
            continue
        if release.get("prerelease") and not include_prerelease:
            continue

        for asset in release.get("assets", []):
            if asset.get("state", "uploaded") != "uploaded":
                continue
            match = DEB_RE.match(asset.get("name", ""))
            if not match:
                continue

            arch = match.group("arch")
            if arches and arch not in arches:
                continue

            bucket = picks.setdefault(arch, [])
            if len(bucket) >= keep:
                continue
            if any(existing["name"] == asset["name"] for _, existing, _ in bucket):
                continue
            bucket.append((release, asset, match.group("version")))

    return {arch: items for arch, items in picks.items() if items}


def ensure_asset(asset: dict, dest: Path) -> tuple[Path, bool]:
    path = dest / asset["name"]
    wanted_size = int(asset["size"])
    digest = (asset.get("digest") or "").lower()
    expected = digest.split(":", 1)[1] if digest.startswith("sha256:") else None

    if path.is_file():
        if path.stat().st_size == wanted_size:
            if expected is None or sha256_file(path) == expected:
                log(f"{asset['name']}: already current")
                return path, False
            log(f"{asset['name']}: checksum mismatch on disk, downloading again")
        else:
            log(f"{asset['name']}: size mismatch on disk, downloading again")

    free = shutil.disk_usage(dest).free
    if free < wanted_size + (64 << 20):
        raise RuntimeError(
            f"not enough disk space for {asset['name']}: "
            f"{human_size(free)} free, need {human_size(wanted_size + (64 << 20))}"
        )

    temp = dest / f".{asset['name']}.part-{os.getpid()}"
    last_error: Exception | None = None

    for attempt in range(1, 4):
        try:
            log(f"{asset['name']}: downloading {human_size(wanted_size)} (attempt {attempt}/3)")
            request = urllib.request.Request(
                asset["browser_download_url"],
                headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream"},
            )
            digest_handle = hashlib.sha256()
            total = 0
            with urllib.request.urlopen(request, timeout=120) as response, open(temp, "wb") as out:
                while True:
                    chunk = response.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest_handle.update(chunk)
                    total += len(chunk)

            if total != wanted_size:
                raise RuntimeError(f"expected {wanted_size} bytes, received {total}")
            if expected is not None and digest_handle.hexdigest() != expected:
                raise RuntimeError("SHA-256 verification failed")

            os.replace(temp, path)
            log(f"{asset['name']}: saved, SHA-256 verified")
            return path, True
        except Exception as error:  # noqa: BLE001 - retry any download failure
            last_error = error
            log(f"{asset['name']}: attempt {attempt} failed: {error}")
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
            if attempt < 3:
                time.sleep(2 * attempt)

    raise RuntimeError(f"could not download {asset['name']}: {last_error}")


def prune(dest: Path, keep_names: set[str]) -> None:
    for path in sorted(dest.iterdir()):
        if path.is_symlink() or not path.is_file():
            continue
        if DEB_RE.match(path.name) and path.name not in keep_names:
            path.unlink()
            log(f"{path.name}: removed (no longer retained)")
    # Clean up partial downloads from interrupted runs.
    for path in dest.glob(".obsidian_*.deb.part-*"):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def control_fields(path: Path) -> str:
    if shutil.which("dpkg-deb") is None:
        raise RuntimeError("dpkg-deb not found; install dpkg to build the Packages index")
    result = subprocess.run(
        ["dpkg-deb", "--field", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"dpkg-deb could not read {path.name}: {result.stderr.strip()}")
    text = result.stdout.replace("\r\n", "\n").strip()
    if not text.startswith("Package:"):
        raise RuntimeError(f"unexpected control data in {path.name}")
    return text


def build_repo(
    dest: Path,
    names: list[str],
    published_by_name: dict[str, str],
    public_url: str,
    latest_version: str,
    latest_published: str,
    redirects: dict[str, str],
) -> dict[str, str]:
    hashes: dict[str, str] = {}
    entries: list[tuple[tuple, str, str]] = []

    for name in names:
        path = dest / name
        match = DEB_RE.match(name)
        if not match:
            continue
        try:
            fields = control_fields(path)
        except RuntimeError as error:
            log(f"warning: skipping {name}: {error}")
            continue
        digest = sha256_file(path)
        hashes[name] = digest
        entry = (
            f"{fields}\n"
            f"Filename: {name}\n"
            f"Size: {path.stat().st_size}\n"
            f"SHA256: {digest}\n"
        )
        entries.append((version_key(match.group("version")), match.group("arch"), entry))

    if not entries:
        raise RuntimeError("no valid .deb files available to index")

    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    packages = "\n".join(entry for _, _, entry in entries)
    packages_bytes = packages.encode("utf-8")
    packages_gz = gzip.compress(packages_bytes, compresslevel=9, mtime=0)

    architectures = sorted({arch for _, arch, _ in entries})
    base_url = public_url if public_url.endswith("/") else f"{public_url}/"
    try:
        release_dt = datetime.fromisoformat(latest_published.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        release_dt = datetime.now(timezone.utc)
    if release_dt.tzinfo is None:
        release_dt = release_dt.replace(tzinfo=timezone.utc)

    release = (
        "Origin: obsidian-deb-mirror\n"
        "Label: Obsidian (unofficial mirror)\n"
        "Suite: stable\n"
        "Codename: obsidian\n"
        f"Architectures: {' '.join(architectures)}\n"
        "Components: main\n"
        "Description: Unofficial flat mirror of Obsidian desktop .deb releases\n"
        f"Date: {format_datetime(release_dt, usegmt=True)}\n"
        "SHA256:\n"
        f" {hashlib.sha256(packages_bytes).hexdigest()} {len(packages_bytes)} Packages\n"
        f" {hashlib.sha256(packages_gz).hexdigest()} {len(packages_gz)} Packages.gz\n"
    )

    sums = "".join(f"{hashes[name]}  {name}\n" for name in sorted(hashes))
    redirect_lines = "".join(
        f"/{name} {redirects[name]} 302\n"
        for name in sorted(hashes)
        if name in redirects
    )
    source_list = (
        "# Obsidian apt repository (one-line format; keep the .list extension)\n"
        f"deb [trusted=yes] {base_url} ./\n"
    )
    source_deb822 = (
        "# Obsidian apt repository (deb822 format; keep the .sources extension)\n"
        "Types: deb\n"
        f"URIs: {base_url}\n"
        "Suites: ./\n"
        "Components:\n"
        "Trusted: yes\n"
    )

    write_atomic(dest / "Packages", packages_bytes)
    write_atomic(dest / "Packages.gz", packages_gz)
    write_atomic(dest / "Release", release.encode("utf-8"))
    write_atomic(dest / "SHA256SUMS", sums.encode("utf-8"))
    write_atomic(dest / "latest.txt", f"{latest_version}\n".encode("utf-8"))
    write_atomic(dest / "_redirects", redirect_lines.encode("utf-8"))
    write_atomic(dest / "obsidian.list", source_list.encode("utf-8"))
    write_atomic(dest / "obsidian.sources", source_deb822.encode("utf-8"))

    # Build rows newest first.
    index_rows = []
    for name in sorted(
        hashes,
        key=lambda n: (
            version_key(DEB_RE.match(n).group("version")),
            DEB_RE.match(n).group("arch"),
        ),
        reverse=True,
    ):
        path = dest / name
        match = DEB_RE.match(name)
        published = published_by_name.get(name, "")
        if published:
            try:
                published_date = datetime.fromisoformat(published.replace("Z", "+00:00")).strftime("%Y-%m-%d")
            except ValueError:
                published_date = published[:10]
        else:
            published_date = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).strftime("%Y-%m-%d")
        index_rows.append(
            "<tr>"
            f'<td><a href="{urllib.parse.quote(name)}">{html.escape(name)}</a></td>'
            f"<td>{html.escape(match.group('version'))}</td>"
            f"<td>{html.escape(match.group('arch'))}</td>"
            f"<td>{human_size(path.stat().st_size)}</td>"
            f"<td>{published_date}</td>"
            f"<td><code>{hashes[name]}</code></td>"
            "</tr>"
        )

    repo_files = ["Packages", "Packages.gz", "Release", "SHA256SUMS", "latest.txt"]
    repo_links = " ".join(
        f'<a href="{urllib.parse.quote(f)}">{html.escape(f)}</a>' for f in repo_files
    )
    file_url = dest.as_uri()

    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Obsidian .deb mirror</title>
<style>
:root {{ color-scheme: light dark; --fg:#1b1b1b; --muted:#5c5c5c; --bg:#fafafa; --card:#fff; --line:#e0e0e0; --accent:#6f43c0; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg:#e9e9e9; --muted:#9a9a9a; --bg:#161616; --card:#1e1e1e; --line:#333; --accent:#b79cff; }} }}
* {{ box-sizing: border-box; }}
body {{ font: 16px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; max-width: 64rem; margin: 2rem auto; padding: 0 1.25rem; color: var(--fg); background: var(--bg); }}
h1 {{ margin-bottom: .25rem; }}
a {{ color: var(--accent); }}
.muted {{ color: var(--muted); }}
table {{ width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--line); border-radius: .5rem; overflow: hidden; }}
th, td {{ text-align: left; padding: .6rem .75rem; border-bottom: 1px solid var(--line); vertical-align: top; }}
th {{ font-size: .8rem; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }}
tr:last-child td {{ border-bottom: 0; }}
code {{ font-size: .8em; word-break: break-all; }}
pre {{ background: var(--card); border: 1px solid var(--line); border-radius: .5rem; padding: 1rem; overflow-x: auto; }}
.note {{ border-left: 3px solid var(--accent); padding-left: .75rem; color: var(--muted); }}
</style>
</head>
<body>
<h1>Obsidian .deb mirror</h1>
<p class="muted">Latest version: <strong>{html.escape(latest_version)}</strong> &middot; upstream release {release_dt:%Y-%m-%d} &middot;
<a href="https://github.com/obsidianmd/obsidian-releases/releases">upstream releases</a></p>
<p class="note">Unofficial mirror of the Linux packages published by Obsidian. Not affiliated with Obsidian.md.
Only the newest <span id="count">{len(hashes)}</span> archive(s) are retained. Package downloads are
redirected to the original GitHub release assets.</p>

<h2>Installing with apt</h2>
<pre>echo "deb [trusted=yes] {html.escape(base_url)} ./" | sudo tee /etc/apt/sources.list.d/obsidian.list
sudo apt update
sudo apt install obsidian</pre>
<p class="muted">On this machine, the repository can also be used directly from disk:</p>
<pre>deb [trusted=yes] {html.escape(file_url)} ./</pre>

<h2>Ready-made source files</h2>
<p>Download <a href="obsidian.sources">obsidian.sources</a> (deb822 format) or
<a href="obsidian.list">obsidian.list</a> (one-line format), then copy <strong>one</strong>
into <code>/etc/apt/sources.list.d/</code>. The file extension must match the format:
a <code>.sources</code> file cannot contain a one-line <code>deb ...</code> entry.</p>

<h2>Packages</h2>
<table>
<thead><tr><th>File</th><th>Version</th><th>Arch</th><th>Size</th><th>Published</th><th>SHA-256</th></tr></thead>
<tbody>
{chr(10).join(index_rows)}
</tbody>
</table>

<h2>Repository metadata</h2>
<p>{repo_links}</p>
</body>
</html>
"""
    write_atomic(dest / "index.html", page.encode("utf-8"))
    return hashes


def update_symlinks(dest: Path, picks: dict[str, list[tuple[dict, dict, str]]]) -> None:
    wanted_arches = set(picks)
    for arch, items in picks.items():
        newest = max(items, key=lambda item: version_key(item[2]))[1]["name"]
        link = dest / f"obsidian_latest_{arch}.deb"
        if link.is_symlink() or link.exists():
            if not link.is_symlink():
                log(f"warning: not replacing non-symlink {link.name}")
                continue
            link.unlink()
        link.symlink_to(newest)

    for arch in KNOWN_ARCHES:
        if arch in wanted_arches:
            continue
        stale = dest / f"obsidian_latest_{arch}.deb"
        if stale.is_symlink():
            stale.unlink()


def write_state(dest: Path, payload: dict) -> None:
    write_atomic(
        dest / ".mirror-state.json",
        (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )


GITIGNORE_MARKER = "# obsidian-deb-mirror managed files"
GITIGNORE_BLOCK = f"""{GITIGNORE_MARKER}
# .deb archives exceed GitHub (100 MiB) and Cloudflare Workers (25 MiB) file
# limits. They stay local and are served via _redirects from the upstream assets.
.mirror.lock
.mirror-state.json
*.deb
*.part-*
"""


def ensure_gitignore(dest: Path) -> None:
    path = dest / ".gitignore"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if GITIGNORE_MARKER in text:
        return
    if text and not text.endswith("\n"):
        text += "\n"
    path.write_text(f"{text}\n{GITIGNORE_BLOCK}" if text else GITIGNORE_BLOCK, encoding="utf-8")
    log("git: added ignore rules for local .deb files and mirror state")


def git_run(dest: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    command = ["git", *args]
    log("git: " + " ".join(args))
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        result = subprocess.run(
            command,
            cwd=dest,
            capture_output=True,
            text=True,
            timeout=300,
            env=environment,
        )
    except FileNotFoundError:
        raise RuntimeError("git not found; install git or use --no-git")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {' '.join(args)} timed out")

    for stream in (result.stdout, result.stderr):
        for line in stream.splitlines():
            if line.strip():
                log(f"  {line}")

    if check and result.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed with exit code {result.returncode}")
    return result


def git_publish(dest: Path) -> None:
    """Commit changed index files and push, leaving large .debs untracked."""
    if not (dest / ".git").is_dir():
        log("git: no repository found, skipping commit/push")
        return

    ensure_gitignore(dest)

    tracked_debs = git_run(dest, ["ls-files", "--", "*.deb"], check=False).stdout.split()
    if tracked_debs:
        log(f"git: untracking {len(tracked_debs)} .deb file(s) (above hosting limits)")
        git_run(dest, ["rm", "--cached", "--", *tracked_debs])

    git_run(dest, ["add", "-A"])
    staged = git_run(dest, ["diff", "--cached", "--name-only"], check=False).stdout.strip()
    if staged:
        git_run(dest, ["commit", "-m", "updated to latest release"])
    else:
        log("git: no file changes to commit")

    remote = git_run(dest, ["remote", "get-url", "origin"], check=False)
    if remote.returncode != 0:
        log("git: no 'origin' remote, skipping push")
        return

    upstream = git_run(
        dest,
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        check=False,
    )
    if upstream.returncode == 0 and upstream.stdout.strip():
        count = git_run(dest, ["rev-list", "--count", "@{u}..HEAD"], check=False)
        ahead = int(count.stdout.strip() or 0) if count.returncode == 0 else 0
        if ahead == 0:
            log("git: nothing to push")
            return
        git_run(dest, ["push"])
    else:
        git_run(dest, ["push", "-u", "origin", "HEAD"])


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Mirror Obsidian .deb releases into a flat apt repository.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--dest",
        default=os.environ.get("OBSIDIAN_REPO_DIR", DEFAULT_DEST),
        help="directory to populate (created if missing)",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=1,
        metavar="N",
        help="number of recent versions to retain per architecture",
    )
    parser.add_argument(
        "--arch",
        action="append",
        choices=KNOWN_ARCHES,
        help="architecture to mirror (repeatable; default: all available)",
    )
    parser.add_argument(
        "--include-prerelease",
        action="store_true",
        help="also consider GitHub pre-releases",
    )
    parser.add_argument(
        "--public-url",
        default=DEFAULT_PUBLIC_URL,
        help="base URL shown in the generated apt instructions",
    )
    parser.add_argument(
        "--git",
        dest="git",
        action="store_true",
        default=None,
        help="commit and push changes (default: auto-detect a .git directory)",
    )
    parser.add_argument(
        "--no-git",
        dest="git",
        action="store_false",
        help="do not commit or push",
    )
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    dest = Path(args.dest).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)

    lock_handle = acquire_lock(dest)
    try:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        releases = fetch_releases(token, args.keep)
        picks = select_assets(
            releases,
            set(args.arch) if args.arch else None,
            args.keep,
            args.include_prerelease,
        )
        if not picks:
            die("no .deb assets found for the requested architectures/channel")

        for arch in sorted(picks):
            versions = ", ".join(version for _, _, version in picks[arch])
            log(f"{arch}: selected {versions}")

        published_by_name: dict[str, str] = {}
        keep_names: set[str] = set()
        total_new = 0
        latest_version = ""

        for arch in sorted(picks):
            for release, asset, version in picks[arch]:
                published_by_name[asset["name"]] = release.get("published_at") or ""
                keep_names.add(asset["name"])
                _, downloaded = ensure_asset(asset, dest)
                total_new += int(asset["size"]) if downloaded else 0
                if not latest_version or version_key(version) > version_key(latest_version):
                    latest_version = version

        prune(dest, keep_names)
        names = sorted(keep_names)

        all_items = [item for items in picks.values() for item in items]
        redirects = {asset["name"]: asset["browser_download_url"] for _, asset, _ in all_items}
        newest_item = max(all_items, key=lambda item: version_key(item[2]))
        latest_published = newest_item[0].get("published_at") or ""

        hashes = build_repo(
            dest,
            names,
            published_by_name,
            args.public_url,
            latest_version,
            latest_published,
            redirects,
        )
        update_symlinks(dest, picks)

        write_state(
            dest,
            {
                "last_run": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "latest_version": latest_version,
                "architectures": sorted(picks),
                "assets": {name: published_by_name.get(name, "") for name in names},
                "sha256": hashes,
            },
        )

        use_git = args.git if args.git is not None else (dest / ".git").is_dir()
        if use_git:
            git_publish(dest)
        else:
            log("git: disabled")

        releases_used = {
            release["tag_name"]: release.get("published_at", "")
            for arch in picks
            for release, _, _ in picks[arch]
        }
        log(
            f"done: {len(hashes)} package(s), latest {latest_version}, "
            f"{human_size(total_new)} downloaded"
        )
        log(f"repository: {dest}")
        if releases_used:
            log("upstream release(s): " + ", ".join(sorted(releases_used, key=lambda t: version_key(t.lstrip('v')), reverse=True)))
        return 0
    except KeyboardInterrupt:
        log("interrupted")
        return 130
    except Exception as error:  # noqa: BLE001 - top-level reporting
        log(f"error: {error}")
        return 1
    finally:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_UN)
            lock_handle.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
