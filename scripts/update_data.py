#!/usr/bin/env python3
"""
Refresh the knowledge base from Hacker Public Radio's own published data.

1. Metadata: downloads HPR's canonical MySQL dump (hpr.sql) into ./cache,
   converts it to SQLite with the vendored mysql2sqlite (the same way HPR's
   own hpr_generator does), and regenerates hpr_metadata/*.json in the exact
   format already used by this repo (one compact JSON record per line).

2. Transcripts: for every released episode that has no hpr_transcripts/
   hprNNNN.txt yet, downloads HPR's official transcript and saves it with the
   same header used by earlier syncs. Official transcripts may be lower
   fidelity than the locally produced ones for older episodes, so an existing
   transcript is NEVER overwritten.

Safety properties:
  * Every file is written to a temporary file in the destination directory,
    fsync'd, then moved into place, so a partial file is never visible.
  * Transcripts are placed with a hard link, which fails if the destination
    already exists -- even if one appears while the script runs.
  * A transcript download is only kept if the server answered 200 with a
    text/plain body of plausible size that is complete (matches
    Content-Length), decodes as UTF-8 and doesn't look like an HTML/XML
    error page. 403/404 ("not published yet") is reported, not saved.
  * Metadata is not written if the new data would drop a noticeable number
    of existing records (override with --force).
  * --dry-run fetches and validates everything but writes nothing to
    hpr_metadata/ or hpr_transcripts/ (the cache directory is still used).

Requires only Python 3.8+ standard library plus `sed` and `awk`.
"""
import argparse
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
METADATA_DIR = os.path.join(REPO_ROOT, "hpr_metadata")
TRANSCRIPTS_DIR = os.path.join(REPO_ROOT, "hpr_transcripts")
DEFAULT_CACHE_DIR = os.path.join(REPO_ROOT, "cache")
MYSQL2SQLITE = os.path.join(REPO_ROOT, "scripts", "vendor", "mysql2sqlite")

HPR_SQL_URL = "https://www.hackerpublicradio.org/hpr.sql"
# Stable public entry point for episode files; it redirects to whatever
# storage backend HPR currently uses.
CCDN_BASE = "https://hub.hackerpublicradio.org/ccdn.php"

USER_AGENT = "hpr-knowledge-base-updater/1.0 (+https://hackerpublicradio.org)"
REQUEST_DELAY_SECONDS = 1.0       # politeness gap between requests to HPR
TRANSIENT_RETRIES = 2             # extra attempts on network errors / 5xx
MIN_SQL_BYTES = 1_000_000         # the real dump is ~20+ MB
MIN_TRANSCRIPT_BYTES = 200
MAX_RECORD_LOSS = 0.01            # refuse to write if >1% of records vanish

# json file -> (sqlite table, primary key, row filter)
METADATA_TABLES = {
    "episodes": ("eps", "id", "valid = 1"),
    "hosts": ("hosts", "hostid", None),
    "comments": ("comments", "id", None),
    "series": ("miniseries", "id", None),
}


class FetchError(Exception):
    """Network / server failure (worth retrying on a later run)."""


class NotAvailable(Exception):
    """The server definitively says the file is not there (403/404)."""


class Rejected(Exception):
    """A response arrived but its content failed validation."""


def log(msg):
    print(msg, flush=True)


# --------------------------------------------------------------------------
# HTTP

_last_request = 0.0


def http_get(url, timeout=60):
    """Return (bytes, headers). Raises NotAvailable for 403/404/410,
    FetchError for anything else that is not a complete 200 response."""
    global _last_request
    last_err = None
    for attempt in range(TRANSIENT_RETRIES + 1):
        wait = REQUEST_DELAY_SECONDS - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.status
                headers = resp.headers
                data = resp.read()
            if status != 200:
                raise FetchError(f"HTTP {status}")
            expected = headers.get("Content-Length")
            if expected is not None and expected.isdigit() and int(expected) != len(data):
                raise FetchError(f"incomplete body ({len(data)} of {expected} bytes)")
            return data, headers
        except urllib.error.HTTPError as e:
            if e.code in (403, 404, 410):
                raise NotAvailable(f"HTTP {e.code}") from None
            last_err = f"HTTP {e.code}"
            if e.code < 500:
                break  # other 4xx: retrying won't help
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last_err = str(getattr(e, "reason", e))
        except FetchError as e:
            last_err = str(e)
        if attempt < TRANSIENT_RETRIES:
            time.sleep(2 * (attempt + 1))
    raise FetchError(last_err or "unknown error")


def looks_like_markup(data):
    head = data[:1024].lstrip().lower()
    return head.startswith((b"<html", b"<!doctype", b"<?xml", b"<error")) or b"<html" in head


# --------------------------------------------------------------------------
# Atomic file helpers

def _default_mode():
    umask = os.umask(0)
    os.umask(umask)
    return 0o666 & ~umask


def _write_temp(directory, data, suffix, mode=None):
    """Write bytes to a hidden temp file in `directory` and fsync it. The
    name never ends in .txt/.json so loaders ignore it if it is left over.
    mkstemp creates files 0600, so set normal permissions explicitly."""
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=suffix)
    try:
        os.fchmod(fd, _default_mode() if mode is None else mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        _unlink_quiet(tmp)
        raise
    return tmp


def _unlink_quiet(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _fsync_dir(directory):
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_replace(path, data):
    """Atomically create or replace `path`."""
    directory = os.path.dirname(path)
    mode = os.stat(path).st_mode & 0o7777 if os.path.exists(path) else None
    tmp = _write_temp(directory, data, ".partial", mode)
    try:
        os.replace(tmp, path)
    except BaseException:
        _unlink_quiet(tmp)
        raise
    _fsync_dir(directory)


def atomic_create(path, data):
    """Atomically create `path`; raise FileExistsError rather than ever
    overwriting an existing file."""
    directory = os.path.dirname(path)
    tmp = _write_temp(directory, data, ".partial")
    try:
        os.link(tmp, path)  # fails with FileExistsError if path exists
    finally:
        _unlink_quiet(tmp)
    _fsync_dir(directory)


# --------------------------------------------------------------------------
# SQL dump -> SQLite

def fetch_sql_dump(cache_dir, max_age_hours, force):
    dest = os.path.join(cache_dir, "hpr.sql")
    if not force and os.path.exists(dest):
        age_h = (time.time() - os.path.getmtime(dest)) / 3600
        if age_h < max_age_hours:
            log(f"Using cached hpr.sql ({age_h:.1f}h old; --refresh-sql to re-download)")
            return dest
    log(f"Downloading {HPR_SQL_URL} ...")
    try:
        data, headers = http_get(HPR_SQL_URL, timeout=300)
    except NotAvailable as e:
        raise FetchError(f"hpr.sql not available: {e}") from None
    if len(data) < MIN_SQL_BYTES:
        raise Rejected(f"hpr.sql looks truncated ({len(data)} bytes)")
    if looks_like_markup(data) or b"CREATE TABLE `eps`" not in data:
        raise Rejected("hpr.sql does not look like the HPR MySQL dump")
    atomic_replace(dest, data)
    log(f"Saved hpr.sql ({len(data) / 1e6:.1f} MB)")
    return dest


def build_sqlite(cache_dir, sql_path):
    dest = os.path.join(cache_dir, "hpr.db")
    if os.path.exists(dest) and os.path.getmtime(dest) >= os.path.getmtime(sql_path):
        return dest
    log("Converting hpr.sql to SQLite ...")
    # Same preprocessing as hpr_generator's update-hpr.sh: drop the
    # DELIMITER-wrapped trigger definitions mysql2sqlite can't parse.
    with open(sql_path, "rb") as f:
        sed = subprocess.run(["sed", "/^DELIMITER ;;/,/^DELIMITER ;/d"],
                             stdin=f, capture_output=True, check=True)
    awk = subprocess.run(["awk", "-f", MYSQL2SQLITE, "/dev/stdin"],
                         input=sed.stdout, capture_output=True)
    if awk.returncode != 0:
        raise RuntimeError("mysql2sqlite failed: " + awk.stderr.decode(errors="replace")[:500])
    fd, tmp = tempfile.mkstemp(dir=cache_dir, prefix=".tmp-", suffix=".db")
    os.close(fd)
    try:
        conn = sqlite3.connect(tmp)
        try:
            # The sqlite3 CLI (used by hpr_generator, and to build the
            # existing JSON) strips the CR from CRLF line endings as it reads
            # its input line by line; do the same so text fields match.
            script = awk.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
            conn.executescript(script)
            conn.commit()
        finally:
            conn.close()
        os.replace(tmp, dest)
    except BaseException:
        _unlink_quiet(tmp)
        raise
    return dest


# --------------------------------------------------------------------------
# Metadata

def serialize_records(records):
    """Match the existing hpr_metadata format byte for byte: a JSON array
    with one compact record per line, raw UTF-8, trailing newline."""
    lines = [json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in records]
    return ("[" + ",\n".join(lines) + "]\n").encode("utf-8")


def build_metadata(db_path, force):
    """Return {name: (bytes, summary)} without writing anything."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    out = {}
    problems = []
    try:
        for name, (table, key, where) in METADATA_TABLES.items():
            path = os.path.join(METADATA_DIR, f"{name}.json")
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
            # Keep the existing field set and order. Fields no longer in the
            # dump (e.g. episodes.downloads) carry over their old value.
            fields = list(old[0].keys())
            old_by_key = {r[key]: r for r in old}
            sql = f"SELECT * FROM {table}" + (f" WHERE {where}" if where else "") + f" ORDER BY {key}"
            new = []
            for row in conn.execute(sql):
                row = dict(row)
                prev = old_by_key.get(row[key], {})
                new.append({f: row[f] if f in row else prev.get(f, 0) for f in fields})
            new_keys = {r[key] for r in new}
            added = new_keys - old_by_key.keys()
            removed = old_by_key.keys() - new_keys
            changed = sum(1 for r in new if r[key] in old_by_key and r != old_by_key[r[key]])
            summary = f"{name}: {len(old)} -> {len(new)} (+{len(added)} new, {changed} changed, -{len(removed)} removed)"
            if removed:
                summary += f" removed ids: {sorted(removed)[:10]}{' ...' if len(removed) > 10 else ''}"
            if len(removed) > max(5, len(old) * MAX_RECORD_LOSS):
                problems.append(f"{name}: {len(removed)} existing records would be removed")
            out[name] = (serialize_records(new), summary, bool(added or removed or changed))
    finally:
        conn.close()
    if problems and not force:
        raise Rejected("Refusing to write metadata (use --force to override):\n  " + "\n  ".join(problems))
    return out


def update_metadata(args):
    os.makedirs(args.cache_dir, exist_ok=True)
    sql_path = fetch_sql_dump(args.cache_dir, args.max_age_hours, args.refresh_sql)
    db_path = build_sqlite(args.cache_dir, sql_path)
    results = build_metadata(db_path, args.force)
    for name, (data, summary, dirty) in results.items():
        log("  " + summary)
    if args.dry_run:
        log("Dry run: metadata not written")
        return db_path
    for name, (data, summary, dirty) in results.items():
        if dirty:
            atomic_replace(os.path.join(METADATA_DIR, f"{name}.json"), data)
    log("Metadata written")
    return db_path


# --------------------------------------------------------------------------
# Transcripts

def episode_url(ep_id, ext):
    return f"{CCDN_BASE}?filename=/eps/hpr{ep_id:04d}/hpr{ep_id:04d}.{ext}"


def validate_transcript(ep_id, data, headers):
    ctype = (headers.get("Content-Type") or "").lower()
    if ctype and not ctype.startswith("text/plain"):
        raise Rejected(f"unexpected Content-Type {ctype!r}")
    if len(data) < MIN_TRANSCRIPT_BYTES:
        raise Rejected(f"too small ({len(data)} bytes)")
    if looks_like_markup(data):
        raise Rejected("looks like an HTML/XML error page")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise Rejected(f"not valid UTF-8 ({e})") from None
    if "\x00" in text:
        raise Rejected("contains NUL bytes")
    if "hacker public radio" not in text[:2000].lower():
        # Official transcripts open with the standard HPR intro; warn but
        # keep, since ASR output varies and other checks already passed.
        log(f"    note: hpr{ep_id:04d} transcript does not mention 'Hacker Public Radio' near the start")
    return text


def format_transcript(ep_id, title, text):
    title = " ".join((title or "").split())
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    header = (
        f"Episode: {ep_id}\n"
        f"Title: {title}\n"
        f"Source: {episode_url(ep_id, 'mp3')}\n"
        f"Transcribed: {stamp} (official HPR transcript)\n"
        f"\n---\n\n"
    )
    return (header + text).encode("utf-8")


def missing_transcript_episodes(db_path, args):
    today = datetime.date.today().isoformat()
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, title FROM eps WHERE valid = 1 AND date <= ? ORDER BY id", (today,)
        ).fetchall()
    finally:
        conn.close()
    existing = set(os.listdir(TRANSCRIPTS_DIR))
    todo = [(i, t) for i, t in rows
            if f"hpr{i:04d}.txt" not in existing
            and (args.from_episode is None or i >= args.from_episode)
            and (args.to_episode is None or i <= args.to_episode)]
    if args.limit:
        todo = todo[:args.limit]
    return todo


def update_transcripts(db_path, args):
    todo = missing_transcript_episodes(db_path, args)
    log(f"{len(todo)} released episode(s) without a transcript")
    stats = {"saved": 0, "unavailable": 0, "rejected": 0, "failed": 0, "exists": 0}
    for ep_id, title in todo:
        name = f"hpr{ep_id:04d}.txt"
        dest = os.path.join(TRANSCRIPTS_DIR, name)
        try:
            data, headers = http_get(episode_url(ep_id, "txt"))
            text = validate_transcript(ep_id, data, headers)
            content = format_transcript(ep_id, title, text)
            if args.dry_run:
                log(f"  {name}: OK ({len(data)} bytes) - dry run, not saved")
            else:
                atomic_create(dest, content)
                log(f"  {name}: saved ({len(data)} bytes)")
            stats["saved"] += 1
        except NotAvailable as e:
            log(f"  {name}: not published yet ({e})")
            stats["unavailable"] += 1
        except Rejected as e:
            log(f"  {name}: REJECTED, not saved: {e}")
            stats["rejected"] += 1
        except FileExistsError:
            log(f"  {name}: already exists, left untouched")
            stats["exists"] += 1
        except FetchError as e:
            log(f"  {name}: download failed ({e}); will retry on a later run")
            stats["failed"] += 1
        except OSError as e:
            log(f"  {name}: could not write ({e})")
            stats["failed"] += 1
    verb = "would save" if args.dry_run else "saved"
    log(f"Transcripts: {stats['saved']} {verb}, {stats['unavailable']} not yet published, "
        f"{stats['rejected']} rejected, {stats['failed']} failed, {stats['exists']} already present")
    return stats


# --------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip(),
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="fetch and validate, but write nothing to hpr_metadata/ or hpr_transcripts/")
    p.add_argument("--skip-metadata", action="store_true",
                   help="don't rewrite hpr_metadata/*.json (still uses the cached DB to find episodes)")
    p.add_argument("--skip-transcripts", action="store_true", help="don't download transcripts")
    p.add_argument("--refresh-sql", action="store_true", help="re-download hpr.sql even if the cache is fresh")
    p.add_argument("--max-age-hours", type=float, default=24,
                   help="re-use a cached hpr.sql younger than this (default 24)")
    p.add_argument("--cache-dir", default=DEFAULT_CACHE_DIR, help="where hpr.sql/hpr.db are kept")
    p.add_argument("--from", dest="from_episode", type=int, help="only transcripts for episodes >= N")
    p.add_argument("--to", dest="to_episode", type=int, help="only transcripts for episodes <= N")
    p.add_argument("--limit", type=int, help="download at most N transcripts")
    p.add_argument("--force", action="store_true",
                   help="write metadata even if many existing records would disappear")
    args = p.parse_args()

    try:
        if args.skip_metadata:
            os.makedirs(args.cache_dir, exist_ok=True)
            sql_path = fetch_sql_dump(args.cache_dir, args.max_age_hours, args.refresh_sql)
            db_path = build_sqlite(args.cache_dir, sql_path)
        else:
            db_path = update_metadata(args)
    except (FetchError, Rejected, RuntimeError, subprocess.CalledProcessError, sqlite3.Error, OSError) as e:
        log(f"ERROR updating metadata: {e}")
        log("Transcripts were not touched; check `git status hpr_metadata` for metadata state.")
        return 1

    if args.skip_transcripts:
        return 0
    stats = update_transcripts(db_path, args)
    return 2 if stats["failed"] or stats["rejected"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("Interrupted; any partially downloaded file was discarded.")
        sys.exit(130)
