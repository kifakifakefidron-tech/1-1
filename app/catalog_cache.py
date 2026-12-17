"""Shared, short-lived read snapshots for the web catalog."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time

from . import db, offers

try:
    import fcntl
except ImportError:  # Windows development uses the same process-local cache.
    fcntl = None

TTL = 15
FIRST_PAGE_SIZE = 32
FIRST_PAGE_QUERY = f"deal=sale&sort=new&page=1&size={FIRST_PAGE_SIZE}&group_offers=1"
_MAX_BYTES = 16 * 1024 * 1024


def first_page(conn):
    from . import hooks, search

    now = int(time.time())
    query = search.Query(deal="sale", size=FIRST_PAGE_SIZE)
    data = search.search(conn, query, now, False, group_offers=True, read=read)
    hooks.annotate(conn, data["items"])
    data["now"] = now
    return data


_LOADERS = (offers.groups, offers.archived_publications, offers.repeat_publications, first_page)
_locks = {load: threading.Lock() for load in _LOADERS}
_memory = {}
log = logging.getLogger(__name__)


def directory() -> Path | None:
    setting = os.environ.get("CATALOG_CACHE_DIR")
    if fcntl is None or not setting:
        return None
    path = Path(setting)
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
        if not path.is_dir() or path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None
    except OSError:
        return None
    return path


@contextmanager
def _locked(path, *, blocking=True):
    try:
        handle = path.open("a")
    except OSError:
        yield False
        return
    with handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except OSError:
            yield False
            return
        yield True


def _pack(load, data):
    if load is first_page:
        return data
    if load is offers.groups:
        return [group for lid, group in data.items() if group[0]["id"] == lid]
    return list(data.items())


def _unpack(load, rows):
    if load is first_page:
        return rows
    if load is not offers.groups:
        return {lid: tuple(publication) for lid, publication in rows}
    result = {}
    for rows_in_group in rows:
        group = tuple(rows_in_group)
        result.update(dict.fromkeys((row["id"] for row in group), group))
    return result


def _get(path, revision, load, max_age):
    try:
        meta = path.stat()
        if meta.st_size > _MAX_BYTES or time.time() - meta.st_mtime >= max_age:
            return None
        version, completed, payload = json.loads(path.read_bytes())
        if version == revision and 0 <= time.monotonic() - completed < max_age:
            return revision, completed, _unpack(load, payload)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def _put(path, load, entry):
    revision, completed, data = entry
    payload = json.dumps((revision, completed, _pack(load, data)), ensure_ascii=False, separators=(",", ":")).encode()
    if len(payload) > _MAX_BYTES:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".catalog-", delete=False) as out:
        pending = Path(out.name)
    try:
        pending.write_bytes(payload)
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def _read_file(path, revision, load, conn, max_age):
    if hit := _get(path, revision, load, max_age):
        return hit
    with _locked(path.with_suffix(".lock")) as held:
        if held and (hit := _get(path, revision, load, max_age)):
            return hit
        value = load(conn)
        hit = revision, time.monotonic(), value
        if held:
            try:
                _put(path, load, hit)
            except (OSError, ValueError, TypeError):
                log.debug("Could not write the catalog snapshot", exc_info=True)
        return hit


def _identity(conn):
    if conn.in_transaction:
        return None
    name = next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")
    if not name:
        return None
    version = db.get_state(conn, "cache_ver", "0")
    return name, f"{name}|{version}"


def _path(cache_dir, name, load):
    digest = sha256(name.encode()).hexdigest()[:16]
    return cache_dir / f"{digest}-{load.__name__}.json"


def prepared_first_page(conn):
    """Use a ready snapshot without waiting for a calculation in the HTML handler."""
    identity = _identity(conn)
    if identity is None:
        return None
    name, revision = identity
    hit = _memory.get(first_page)
    if hit and hit[0] == revision and time.monotonic() - hit[1] < TTL:
        return hit[2]
    cache_dir = directory()
    hit = _get(_path(cache_dir, name, first_page), revision, first_page, TTL) if cache_dir else None
    return hit[2] if hit else None


def read(conn, load, *, max_age=TTL):
    identity = _identity(conn) if load in _locks else None
    if identity is None:
        return load(conn)
    name, revision = identity
    hit = _memory.get(load)
    if hit and hit[0] == revision and time.monotonic() - hit[1] < max_age:
        return hit[2]
    with _locks[load]:
        hit = _memory.get(load)
        if hit and hit[0] == revision and time.monotonic() - hit[1] < max_age:
            return hit[2]
        cache_dir = directory()
        if cache_dir is None:
            value = load(conn)
            hit = revision, time.monotonic(), value
        else:
            hit = _read_file(_path(cache_dir, name, load), revision, load, conn, max_age)
        _memory[load] = hit
        return hit[2]


def warm(stop: threading.Event) -> None:
    """One web process refreshes the shared catalog before its 15-second expiry."""
    path = directory()
    if path is None:
        return
    while not stop.is_set():
        with _locked(path / "refresh.lock", blocking=False) as leader:
            while leader and not stop.is_set():
                try:
                    conn = db.get()
                    for load in _LOADERS:
                        read(conn, load, max_age=11)
                except Exception:
                    log.debug("Could not refresh the catalog snapshots", exc_info=True)
                stop.wait(2)
        stop.wait(5)
