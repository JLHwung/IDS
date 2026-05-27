#!/usr/bin/env python3
"""
wayback_to_git.py

Fetches all Wayback Machine snapshots for a given URL and creates a git
repository where each snapshot is a commit, timestamped accordingly.

Usage:
    python wayback_to_git.py -u <URL> -n <committer-name> -e <committer-email> \
                              [-o <output-dir>] [-l <limit>] [-d]

Options:
    -u / --url      URL to archive (required)
    -n / --name     Git committer name (required)
    -e / --email    Git committer email (required)
    -o / --output   Output directory for the git repo (default: sanitised hostname)
    -l / --limit    Max number of snapshots to process (default: all)
    -d / --debug    Enable debug output

Dependencies (all stdlib except 'requests'):
    pip install requests
"""

import argparse
import logging
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
except ImportError:
    sys.exit("Missing dependency: run  pip install requests  then try again.")

# -- logging setup --

RESET  = "\033[0m"
BOLD   = "\033[1m"
RED    = "\033[0;31m"
GREEN  = "\033[0;32m"
YELLOW = "\033[1;33m"
CYAN   = "\033[0;36m"

class ColourFormatter(logging.Formatter):
    COLOURS = {
        logging.DEBUG:    BOLD,
        logging.INFO:     CYAN,
        logging.WARNING:  YELLOW,
        logging.ERROR:    RED,
        logging.CRITICAL: RED + BOLD,
    }
    LABELS = {
        logging.DEBUG:    "DEBUG",
        logging.INFO:     "INFO ",
        logging.WARNING:  "WARN ",
        logging.ERROR:    "ERROR",
        logging.CRITICAL: "CRIT ",
    }

    def format(self, record: logging.LogRecord) -> str:
        colour = self.COLOURS.get(record.levelno, RESET)
        label  = self.LABELS.get(record.levelno, "?????")
        msg    = super().format(record)
        return f"{colour}[{label}]{RESET}  {msg}"

def setup_logging(debug: bool) -> logging.Logger:
    logger = logging.getLogger("wayback_to_git")
    logger.setLevel(logging.DEBUG if debug else logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(ColourFormatter())
    logger.addHandler(handler)
    return logger

# -- HTTP session with retries --

def build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=5,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers["User-Agent"] = "wayback_to_git/1.0 (github.com)"
    return session

# -- CDX snapshot fetching --

CDX_API = "https://web.archive.org/cdx/search/cdx"

def fetch_snapshots(url: str, session: requests.Session, log: logging.Logger) -> list[str]:
    """Return a list of 14-digit Wayback timestamps for successful snapshots."""
    log.info(f"Querying Wayback CDX API for: {BOLD}{url}{RESET}")
    params = {
        "url":      url,
        "output":   "json",
        "fl":       "timestamp,statuscode",
        "collapse": "timestamp:14",  # one entry per second at most
        "limit":    "100000",
    }
    log.debug(f"CDX params: {params}")
    resp = session.get(CDX_API, params=params, timeout=60)
    resp.raise_for_status()

    data = resp.json()
    if len(data) <= 1:          # only the header row, or empty
        return []

    # data[0] is the header ['timestamp', 'statuscode']
    return [row[0] for row in data[1:] if row[1] == "200"]

# -- timestamp helpers --

def ts_to_datetime(ts: str) -> datetime:
    """Parse a 14-digit Wayback timestamp into an aware UTC datetime."""
    return datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)

def ts_to_iso8601(ts: str) -> str:
    """Return an ISO-8601 string suitable for GIT_AUTHOR_DATE."""
    dt = ts_to_datetime(ts)
    return dt.strftime("%Y-%m-%dT%H:%M:%S+0000")

# -- snapshot downloading --

WAYBACK_BASE = "https://web.archive.org/web"

def download_snapshot(
    ts: str,
    url: str,
    dest: Path,
    session: requests.Session,
    log: logging.Logger,
) -> bool:
    """
    Download the raw snapshot (id_ modifier = no Wayback toolbar) to *dest*.
    Returns True on success, False if the snapshot cannot be retrieved.
    """
    wayback_url = f"{WAYBACK_BASE}/{ts}id_/{url}"
    log.debug(f"Fetching: {wayback_url}")

    backoff = 10
    for attempt in range(1, 6):
        try:
            resp = session.get(wayback_url, timeout=60, stream=True)
            if resp.status_code == 200:
                with dest.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=65536):
                        fh.write(chunk)
                return dest.stat().st_size > 0
            if resp.status_code in (429, 503):
                log.warning(
                    f"Rate-limited (HTTP {resp.status_code}). "
                    f"Waiting {backoff}s before retry {attempt}/5…"
                )
                time.sleep(backoff)
                backoff = min(backoff * 2, 120)
            else:
                log.warning(f"HTTP {resp.status_code} on attempt {attempt}/5.")
                time.sleep(3)
        except requests.RequestException as exc:
            log.warning(f"Request error on attempt {attempt}/5: {exc}")
            time.sleep(3)

    return False

# -- git helpers --

def git(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """Run a git command inside *repo*, raising on failure."""
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )

def has_staged_changes(repo: Path) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repo), "diff", "--cached", "--quiet"],
        capture_output=True,
    )
    return result.returncode != 0   # non-zero → there are changes

def commit_snapshot(
    repo: Path,
    title: str,
    iso_ts: str,
    name: str,
    email: str,
    message: str | None = None,
) -> None:
    import os
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME":     "Andrew West",
        "GIT_AUTHOR_EMAIL":    "andrewcwest@gmail.com",
        "GIT_AUTHOR_DATE":     iso_ts,
        "GIT_COMMITTER_NAME":  name,
        "GIT_COMMITTER_EMAIL": email,
        "GIT_COMMITTER_DATE":  now_iso,
    }
    git(repo, "commit", "-q", "-m", title, "-m", message or "", env=env)

def extract_file_date(content: bytes) -> str | None:
    """
    Look for a comment like  # File Date: 2023-04-15  anywhere in the file.
    Returns ISO-8601 string or None.
    """
    patterns = [
        rb"#\s*(?:File\s+)?Date\s*:\s*(\d{4}-\d{2}-\d{2})",
    ]
    for p in patterns:
        m = re.search(p, content, re.IGNORECASE)
        if m:
            return m.group(1).decode() + "T00:00:00+0000"
    return None

# -- output directory name --

def derive_output_dir(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.netloc or parsed.path
    return re.sub(r"[^a-zA-Z0-9._-]", "_", host) or "wayback_repo"

# -- argument parsing --

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Build a git repository from Wayback Machine snapshots.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("-u", "--url",    required=True, help="URL to archive")
    p.add_argument("-n", "--name",   required=True, help="Git committer name")
    p.add_argument("-e", "--email",  required=True, help="Git committer email")
    p.add_argument("-o", "--output", default="",    help="Output directory (default: hostname)")
    p.add_argument("-l", "--limit",  type=int, default=0,
                   help="Max snapshots to process (default: all)")
    p.add_argument("-d", "--debug",  action="store_true", help="Enable debug output")
    return p.parse_args()

# -- main --

def main() -> None:
    args   = parse_args()
    log    = setup_logging(args.debug)
    session = build_session()

    # -- resolve output directory --
    output_dir = Path(args.output or derive_output_dir(args.url))

    # -- fetch snapshot list --
    try:
        timestamps = fetch_snapshots(args.url, session, log)
    except requests.RequestException as exc:
        log.error(f"Failed to reach Wayback CDX API: {exc}")
        sys.exit(1)

    if not timestamps:
        log.error(f"No snapshots found for '{args.url}'. The URL may not be archived.")
        sys.exit(1)

    total = len(timestamps)
    log.info(f"Found {BOLD}{total}{RESET} snapshot(s).")

    if args.limit and args.limit < total:
        log.warning(f"Limiting to {args.limit} snapshot(s) as requested.")
        timestamps = timestamps[: args.limit]
        total = args.limit

    # -- initialise git repo --
    if (output_dir / ".git").is_dir():
        log.warning(f"Repository '{output_dir}' already exists – reusing it.")
    else:
        log.info(f"Initialising git repository in '{output_dir}'…")
        output_dir.mkdir(parents=True, exist_ok=True)
        git(output_dir, "init", "-q")

    # -- process snapshots --
    committed = skipped = failed = 0

    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        for idx, ts in enumerate(timestamps, start=1):
            print(f"\n{BOLD}[{idx}/{total}]{RESET} Snapshot {ts}")

            # -- download --
            if not download_snapshot(ts, args.url, tmp_path, session, log):
                log.warning(f"Could not download snapshot {ts} – skipping.")
                failed += 1
                continue

            # -- detect content type → pick filename --
            content = tmp_path.read_bytes()
            snapshot_file = "IDS.TXT"

            (output_dir / snapshot_file).write_bytes(content)

            # -- stage --
            git(output_dir, "add", snapshot_file)

            # -- skip if nothing changed --
            if not has_staged_changes(output_dir):
                log.info("No changes vs. previous snapshot – skipping empty commit.")
                skipped += 1
                continue
            
            if not content.rstrip().endswith(b"# END"):
                log.info("Incomplete snapshot (missing '# END' marker) – skipping commit.")
                skipped += 1
                continue

            # -- extract author date from file content --
            iso_ts = extract_file_date(content) or ts_to_iso8601(ts)

            title = f"{iso_ts[:10]}"  # YYYY-MM-DD

            # -- commit --
            commit_snapshot(output_dir, title, iso_ts, args.name, args.email, message=f"Ref: https://web.archive.org/web/{ts}/{args.url}")
            print(f"{GREEN}[OK]   {RESET}  Committed: {title}")
            committed += 1

            time.sleep(1)   # be polite to the Wayback servers

    finally:
        tmp_path.unlink(missing_ok=True)

    # -- summary --
    print(f"\n{BOLD}{'═' * 42}{RESET}")
    print(f"{BOLD} Done!{RESET}")
    print(f"{BOLD}{'═' * 42}{RESET}")
    print(f"  Total snapshots : {total}")
    print(f"  {GREEN}Committed{RESET}       : {committed}")
    print(f"  {YELLOW}Skipped (empty){RESET} : {skipped}")
    print(f"  {RED}Failed{RESET}          : {failed}")
    print(f"  Repository      : {BOLD}{output_dir}{RESET}\n")

    if committed:
        log.info("Git log (latest 10 commits):")
        result = subprocess.run(
            ["git", "-C", str(output_dir), "log", "--oneline", "-10"],
            capture_output=True, text=True,
        )
        print(result.stdout)
    else:
        log.warning("No commits were made.")

if __name__ == "__main__":
    main()
