"""The ticket's DVT project folders, mirrored from the project share into a persistent cache.

A file of a DVT project folder of the DSS ticket being triaged (DSS_TICKET_DVTS, set by the
trial) is downloaded whatever its size, once, and reused while the index says it did not change:
:func:`fetch` for one file, :func:`fetch_folder` for a folder, :func:`download` for the
`cerb_download` tool. Everything is read-only towards the share: the downloads are HTTP GETs
through the project index (:func:`dss.cerb._get`). Other paths keep :func:`dss.cerb.local_copy`'s
temporary copies and size limit.

The cache is DSS_PROJECT_CACHE (default DEFAULT_CACHE_ROOT), laid out like the share:
`<client>\\<project>\\...`. A project folder not used for KEEP_S is deleted, judged by the
`.last_used` file in it. Each triage runs its tools in its own process, so a file being
downloaded has a `<name>.lock` file that other processes wait for.
"""

import contextlib
import ntpath
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from dss import cerb

DEFAULT_CACHE_ROOT = 'F:/dss-bot-cache'
KEEP_S = 7 * 24 * 3600  # a project folder not used for this long is deleted
MIN_FREE_BYTES = 500 * 2**30  # a download that would leave less free space is refused
DEADLINE_S = 600  # a folder download starts no new file after this; a lock this old is stale
PART_BYTES = 64 * 2**20  # a bigger file is fetched in HTTP range parts of this size
STREAMS = 4  # parts of one file fetched at once
PART_TRIES = 3
FILES_AT_ONCE = 1  # the index's disk is fastest read one file at a time (77 MB/s, 26 MB/s at 4)
WAIT_POLL_S = 1.0
MAX_FOLDER_FILES = 20_000  # entries of a folder listing
MAX_REPORTED = 100  # left and failed files named in a folder download's answer
USED_MARKER = '.last_used'
PROJECT_NAME = re.compile(r'DVT0*(\d+)(?:_|$)', re.IGNORECASE)
NOT_IN_SCOPE = (
	'{path} is not in a DVT project folder of this ticket (DVT {dvts}) on the project share'
)


def in_scope(path: str) -> bool:
	"""Whether *path* is a file inside a DVT project folder of this ticket (DSS_TICKET_DVTS)."""
	found = _project_parts(path)
	return found is not None and len(found[1]) >= 3


def fetch(path: str) -> Path:
	"""The cached local copy of the file at *path* on the share, downloaded first when it is not
	there or the index says it changed. ValueError when *path* is out of scope."""
	return fetch_counted(path)[0]


def fetch_counted(path: str) -> tuple[Path, int]:
	""":func:`fetch`, with the bytes downloaded (0 when the cached copy was fresh)."""
	found = _project_parts(path)
	if found is None or len(found[1]) < 3:
		raise ValueError(NOT_IN_SCOPE.format(path=path, dvts=_dvts_text()))
	inside = found[0]
	entry = cerb._entry(inside)
	if entry is not None and entry['type'] == 'folder':
		raise ValueError(f'{path} is a folder: cerb_download downloads folders')
	modified = None if entry is None else cerb._changed(entry)
	_touch_used(_project_dir(inside))
	_prune()
	size = _ensure(inside, modified)
	return _cached(inside), size or 0


def fetch_folder(folder: str, pattern: str = '') -> dict:
	"""Download the files of *folder*, a project folder of this ticket or a folder inside one,
	that are not cached and fresh, FILES_AT_ONCE at a time, starting no new file after
	DEADLINE_S. *pattern* keeps only the files whose path inside *folder* contains it, ignoring
	case.

	Returns `local_root`, the number of `files`, how many were `downloaded` and `reused`, the
	`bytes_downloaded`, the files `left` because of the deadline and the `failed` ones with
	their message (paths inside *folder*; at most MAX_REPORTED of each, `lists_cut` then), and
	`listing_cut` when the folder holds more than MAX_FOLDER_FILES entries.
	"""
	found = _project_parts(folder)
	if found is None:
		raise ValueError(NOT_IN_SCOPE.format(path=folder, dvts=_dvts_text()))
	inside = found[0]
	_touch_used(_project_dir(inside))
	_prune()
	hits = cerb._search(f'"{inside}\\"', count=MAX_FOLDER_FILES + 1)
	listing_cut = len(hits) > MAX_FOLDER_FILES
	base = cerb._key(inside)
	wanted = []
	for hit in hits[:MAX_FOLDER_FILES]:
		if hit['type'] != 'file':
			continue
		where = cerb._key(hit['path'])
		if where != base and not where.startswith(base + '\\'):
			continue
		full = ntpath.join(hit['path'], hit['name'])
		try:
			cerb._inside_index(full)
		except ValueError:  # a replay's refused path
			continue
		relative = full[len(inside) + 1 :]
		if pattern.lower() in relative.lower():
			wanted.append((relative, full, cerb._changed(hit)))
	started = time.monotonic()

	def one(item: tuple) -> tuple[str, int]:
		if time.monotonic() - started >= DEADLINE_S:
			return 'left', 0
		_relative, full, modified = item
		size = _ensure(full, modified)
		if size is None:
			return 'reused', 0
		return 'downloaded', size

	downloaded = reused = bytes_downloaded = 0
	left: list[str] = []
	failed: dict[str, str] = {}
	with ThreadPoolExecutor(FILES_AT_ONCE) as pool:
		futures = {}
		for item in wanted:
			futures[pool.submit(one, item)] = item[0]
		for future, relative in futures.items():
			try:
				state, size = future.result()
			except Exception as error:  # noqa: BLE001 - one failed file does not stop the others
				failed[relative] = f'{type(error).__name__}: {error}'
				continue
			if state == 'left':
				left.append(relative)
			elif state == 'reused':
				reused += 1
			else:
				downloaded += 1
				bytes_downloaded += size
	cut = len(left) > MAX_REPORTED or len(failed) > MAX_REPORTED
	return {
		'local_root': str(_cached(inside)),
		'files': len(wanted),
		'downloaded': downloaded,
		'reused': reused,
		'bytes_downloaded': bytes_downloaded,
		'left': left[:MAX_REPORTED],
		'failed': dict(list(failed.items())[:MAX_REPORTED]),
		'lists_cut': cut,
		'listing_cut': listing_cut,
	}


def download(path: str, pattern: str = '') -> dict:
	"""What the `cerb_download` tool does: :func:`fetch_folder` for a project folder or a folder
	in one, else :func:`fetch` for a file, answered with its local path and size."""
	found = _project_parts(path)
	if found is None:
		raise ValueError(NOT_IN_SCOPE.format(path=path, dvts=_dvts_text()))
	entry = cerb._entry(found[0])
	if len(found[1]) == 2 or (entry is not None and entry['type'] == 'folder'):
		return fetch_folder(path, pattern)
	local = fetch(path)
	return {'local_path': str(local), 'size': local.stat().st_size}


def _ticket_dvts() -> set[int]:
	"""The DVT numbers of the ticket being triaged, from DSS_TICKET_DVTS (comma-separated)."""
	numbers = set()
	for text in os.environ.get('DSS_TICKET_DVTS', '').split(','):
		if text.strip().isdigit():
			numbers.add(int(text))
	return numbers


def _dvts_text() -> str:
	return ', '.join(str(number) for number in sorted(_ticket_dvts())) or 'none set'


def _project_parts(path: str) -> tuple[str, list[str]] | None:
	"""*path* normalised and its parts under the index root (client, project folder, ...), when
	it is inside a project folder of this ticket's DVTs; None when it is not. Paths the index
	refuses (outside the share, or refused in a replay) are not in scope."""
	wanted = _ticket_dvts()
	if not wanted:
		return None
	try:
		inside = cerb._inside_index(path)
	except ValueError:
		return None
	parts = inside[len(cerb._index_root()) + 1 :].split('\\')
	if len(parts) < 2:
		return None
	named = PROJECT_NAME.match(parts[1])
	if named is None or int(named[1]) not in wanted:
		return None
	return inside, parts


def _cache_root() -> Path:
	return Path(cerb._setting('DSS_PROJECT_CACHE', DEFAULT_CACHE_ROOT))


def _parts(inside: str) -> list[str]:
	"""The parts of the share path *inside* under the index root: client, project folder, ..."""
	return inside[len(cerb._index_root()) + 1 :].split('\\')


def _cached(inside: str) -> Path:
	"""Where the share path *inside* is cached."""
	return Path(_cache_root(), *_parts(inside))


def _project_dir(inside: str) -> Path:
	"""The cached folder of the project that holds the share path *inside*."""
	return Path(_cache_root(), *_parts(inside)[:2])


def _touch_used(project: Path) -> None:
	"""Mark the cached *project* folder as used now."""
	project.mkdir(parents=True, exist_ok=True)
	(project / USED_MARKER).touch()


def _prune() -> None:
	"""Delete the cached project folders not used for KEEP_S, and the client folders they leave
	empty. Only folders with a `.last_used` file inside the cache root go."""
	root = _cache_root()
	if not root.is_dir():
		return
	expired = time.time() - KEEP_S
	base = root.resolve()
	for client in root.iterdir():
		if not client.is_dir():
			continue
		removed = False
		for project in client.iterdir():
			marker = project / USED_MARKER
			if not marker.is_file() or marker.stat().st_mtime >= expired:
				continue
			if base in project.resolve().parents:
				shutil.rmtree(project, ignore_errors=True)
				removed = True
		if removed:
			with contextlib.suppress(OSError):  # not empty: another file is in it
				client.rmdir()


def _fresh(file: Path, modified) -> bool:
	"""Whether the cached *file* is the share's file as of *modified*, the index's change time:
	the same time to the second. Without a time, a copy made in the last COPY_FRESH_S."""
	try:
		made = file.stat().st_mtime
	except FileNotFoundError:
		return False
	if modified is None:
		return time.time() - made < cerb.COPY_FRESH_S
	return abs(made - modified.timestamp()) < 1


def _ensure(inside: str, modified) -> int | None:
	"""Make the cached copy of the share file *inside* fresh. The bytes downloaded, or None when
	the copy was fresh already (or another process made it fresh while this one waited for its
	lock)."""
	file = _cached(inside)
	_touch_used(_project_dir(inside))
	if _fresh(file, modified):
		return None
	file.parent.mkdir(parents=True, exist_ok=True)
	lock = file.with_name(file.name + '.lock')
	while not _take(lock):
		_wait_for(lock)
		if _fresh(file, modified):
			return None
	try:
		if _fresh(file, modified):
			return None
		size = _download(inside, file, lock)
		if modified is not None:
			os.utime(file, (modified.timestamp(), modified.timestamp()))
		_touch_used(_project_dir(inside))
		return size
	finally:
		lock.unlink(missing_ok=True)


def _take(lock: Path) -> bool:
	"""Create *lock*; False when another process holds it."""
	try:
		os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
	except FileExistsError:
		return False
	return True


def _wait_for(lock: Path) -> None:
	"""Return when *lock* is gone; a lock older than DEADLINE_S is stale and is removed."""
	while True:
		try:
			age = time.time() - lock.stat().st_mtime
		except FileNotFoundError:
			return
		if age > DEADLINE_S:
			lock.unlink(missing_ok=True)
			return
		time.sleep(WAIT_POLL_S)


def _download(inside: str, file: Path, lock: Path) -> int:
	"""GET the share file *inside* into *file*: in range parts when it is over PART_BYTES, else
	in one request. The holder's *lock* is touched as parts arrive, so it never looks stale."""
	url_path = cerb._url_path(inside)
	total = _length(url_path)
	free = shutil.disk_usage(file.parent).free
	if free - (total or 0) < MIN_FREE_BYTES:
		raise RuntimeError(
			f'not downloading {ntpath.basename(inside)}: it would leave less than '
			f'{MIN_FREE_BYTES // 2**30} GB free on the drive of {_cache_root()}'
		)
	partial = file.with_name(file.name + '.partial')
	try:
		if total is not None and total > PART_BYTES:
			_download_parts(url_path, partial, total, lock)
		else:
			with partial.open('wb') as out:
				cerb._get(url_path, sink=out.write)
		partial.replace(file)
	finally:
		partial.unlink(missing_ok=True)
	return file.stat().st_size


def _length(url_path: str) -> int | None:
	"""The size of the share file at *url_path*, from the first byte's range answer (the
	index's own `size` is often stale); None when the index does not serve ranges."""
	headers: dict[str, str] = {}
	try:
		cerb._get(url_path, part=(0, 0), headers=headers)
	except cerb.NoRanges:
		return None
	total = headers.get('content-range', '').rpartition('/')[2]
	if not total.isdigit():
		return None
	return int(total)


def _download_parts(url_path: str, partial: Path, total: int, lock: Path) -> None:
	"""Fetch *total* bytes in range parts, STREAMS at a time, each written at its offset."""
	with partial.open('wb') as out:
		out.truncate(total)
	with ThreadPoolExecutor(STREAMS) as pool:
		futures = []
		for start in range(0, total, PART_BYTES):
			futures.append(
				pool.submit(_part, url_path, partial, start, min(start + PART_BYTES, total) - 1)
			)
		try:
			for future in as_completed(futures):
				future.result()
				os.utime(lock)
		except BaseException:
			for future in futures:
				future.cancel()
			raise


def _part(url_path: str, partial: Path, start: int, end: int) -> None:
	"""Fetch bytes *start* to *end* of the file into *partial* at *start*, up to PART_TRIES times."""
	for attempt in range(PART_TRIES):
		written = 0
		with partial.open('r+b') as out:
			out.seek(start)

			def write(chunk: bytes) -> None:
				nonlocal written
				out.write(chunk)
				written += len(chunk)

			try:
				cerb._get(url_path, part=(start, end), sink=write)
			except RuntimeError:
				if attempt == PART_TRIES - 1:
					raise
				continue
		if written == end - start + 1:
			return
		if attempt == PART_TRIES - 1:
			raise RuntimeError(f'the project index gave {written} of the {end - start + 1} bytes')
