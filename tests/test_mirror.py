"""The project cache: files of the ticket's DVT project folders, downloaded whatever their size."""

import io
import json
import ntpath
import os
import tempfile
import threading
import time
import urllib.error
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from dss import cerb, mirror

ROOT = r'\\nas\projects'
PROJECT = ROOT + r'\ACME\DVT1234_2026-10_PE_Well'
OTHER = ROOT + r'\ACME\DVT5678_2026-10_PE_Well'
BIG = PROJECT + r'\DVCaliper_Files\pass1.dvcaliper'
INDEX_TIME = datetime(2026, 10, 20, 9, 30, 15, tzinfo=UTC)
HUGE_FREE = 10**15


class Share:
	"""A fake project index over {UNC path: bytes}, with the requests it got."""

	def __init__(self) -> None:
		self.files: dict[str, bytes] = {}
		self.times: dict[str, datetime | None] = {}
		self.gets: list[tuple[str, tuple | None]] = []  # file requests: path, range
		self.searches: list[str] = []
		self.ranges = True
		self.broken: set[str] = set()
		self.on_stream = None  # called with the path of each file streamed to a sink

	def add(self, path: str, data: bytes, when: datetime | None = INDEX_TIME) -> None:
		self.files[path] = data
		self.times[path] = when

	def get(self, url_path, into=None, part=None, sink=None, headers=None):
		if url_path.startswith('/?'):
			return self._search(url_path)
		path = '\\'.join(urllib.parse.unquote(piece) for piece in url_path[1:].split('/'))
		if path not in self.files:
			raise RuntimeError('no such file in the project index')
		if path in self.broken:
			raise RuntimeError('the project index answered 500 Server Error')
		data = self.files[path]
		self.gets.append((path, part))
		if part is not None:
			if not self.ranges:
				raise cerb.NoRanges('the project index does not serve parts of files')
			if headers is not None:
				headers['content-range'] = f'bytes {part[0]}-{part[1]}/{len(data)}'
			data = data[part[0] : part[1] + 1]
		if sink is not None:
			if part is None and self.on_stream:
				self.on_stream(path)
			for start in range(0, len(data), 4):
				sink(data[start : start + 4])
			return b''
		if into is not None:
			into.write_bytes(data)
			return b''
		if len(data) > cerb.MAX_FETCH_BYTES:
			raise cerb.TooBig('the file is over 0 MB, too big to read as text here')
		return data

	def _search(self, url_path: str) -> bytes:
		query = urllib.parse.parse_qs(url_path[2:])
		self.searches.append(query['search'][0])
		hits, folders = [], set()
		for path in self.files:
			hit = {'type': 'file', 'name': ntpath.basename(path), 'path': ntpath.dirname(path)}
			hit['size'] = '0'  # the index's size column is often stale
			when = self.times[path]
			if when is not None:
				hit['date_modified'] = str(
					int((when - cerb.FILETIME_START).total_seconds()) * 10**7
				)
			hits.append(hit)
			folder = ntpath.dirname(path)
			while cerb._key(folder) != cerb._key(ROOT):
				folders.add(folder)
				folder = ntpath.dirname(folder)
		for folder in sorted(folders):
			hits.append(
				{'type': 'folder', 'name': ntpath.basename(folder), 'path': ntpath.dirname(folder)}
			)
		return json.dumps({'results': hits[: int(query['count'][0])]}).encode()

	def file_gets(self, path: str = '') -> list[tuple]:
		return [get for get in self.gets if not path or get[0] == path]


@pytest.fixture
def share(monkeypatch, tmp_path):
	"""A fake index, a cache in the test's folder, and the ticket's DVT 1234."""
	fake = Share()
	monkeypatch.setenv('DV_PROJECT_INDEX_ROOT', ROOT)
	monkeypatch.setenv('DSS_PROJECT_CACHE', str(tmp_path / 'cache'))
	monkeypatch.setenv('DSS_TICKET_DVTS', '1234')
	monkeypatch.setattr(cerb, '_get', fake.get)
	monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path / 'temp'))
	free = SimpleNamespace(total=HUGE_FREE, used=0, free=HUGE_FREE)
	monkeypatch.setattr(mirror.shutil, 'disk_usage', lambda path: free)
	return fake


def cached(path: str) -> Path:
	return Path(os.environ['DSS_PROJECT_CACHE'], *path[len(ROOT) + 1 :].split('\\'))


def test_only_the_tickets_dvt_project_folders_are_in_scope(share, monkeypatch):
	monkeypatch.setenv('DSS_TICKET_DVTS', '5225, 4943,x,')
	for inside in (
		ROOT + r'\ACME\DVT04943_2026-10_WI_Well\a.txt',
		ROOT + r'\ACME\DVT4943_2026-10_WI_Well\sub\a.txt',
		ROOT + r'\ACME\dvt5225_2026\sub\a.txt',
		ROOT + r'\ACME\DVT00005225\a.txt',
	):
		assert mirror.in_scope(inside), inside
	for outside in (
		ROOT + r'\ACME\DVT52250_2026\a.txt',  # another DVT
		ROOT + r'\ACME\DVT4943X\a.txt',
		ROOT + r'\ACME\DVT1234_2026\a.txt',
		ROOT + r'\ACME\Deliverables\a.txt',
		ROOT + r'\ACME\DVT4943_2026',  # the folder, not a file in it
		ROOT + r'\DVT4943_2026\a.txt',  # not under a client folder
		r'\\nas\other\ACME\DVT4943_2026\a.txt',
		r'C:\ACME\DVT4943_2026\a.txt',
	):
		assert not mirror.in_scope(outside), outside
	monkeypatch.setenv('DSS_TICKET_DVTS', '')
	assert not mirror.in_scope(ROOT + r'\ACME\DVT4943_2026\a.txt')
	monkeypatch.delenv('DSS_TICKET_DVTS')
	assert not mirror.in_scope(ROOT + r'\ACME\DVT4943_2026\a.txt')


def test_a_file_of_another_project_keeps_the_temporary_copy_and_the_gigabyte_cap(share, tmp_path):
	path = OTHER + r'\Deliverables\report.pdf'
	share.add(path, b'report')
	with pytest.raises(ValueError, match='not in a DVT project folder of this ticket'):
		mirror.fetch(path)
	copy = cerb.local_copy(path)
	made = tmp_path / 'temp' / 'dv_project_index' / 'ACME' / 'DVT5678_2026-10_PE_Well'
	assert copy == made / 'Deliverables' / 'report.pdf'
	assert copy.read_bytes() == b'report'
	assert not (tmp_path / 'cache').exists()
	assert cerb._max_copy_bytes() == 1024 * 2**20


def test_a_big_file_comes_in_range_parts_written_at_their_offsets(share, monkeypatch):
	monkeypatch.setattr(mirror, 'PART_BYTES', 10)
	data = bytes(range(35))
	share.add(BIG, data)
	local = mirror.fetch(BIG)
	assert local == cached(BIG) and local.read_bytes() == data
	assert sorted(get[1] for get in share.file_gets(BIG)) == [
		(0, 0),  # the length
		(0, 9),
		(10, 19),
		(20, 29),
		(30, 34),
	]
	assert int(local.stat().st_mtime) == int(INDEX_TIME.timestamp())
	assert sorted(path.name for path in local.parent.iterdir()) == ['pass1.dvcaliper']
	assert (cached(PROJECT) / '.last_used').is_file()


def test_a_small_file_is_one_plain_get_and_a_server_without_ranges_gets_one_too(share, monkeypatch):
	small = PROJECT + r'\configs\a.json'
	share.add(small, b'{"a": 1}')
	assert mirror.fetch(small).read_bytes() == b'{"a": 1}'
	assert [get[1] for get in share.file_gets(small)] == [(0, 0), None]
	monkeypatch.setattr(mirror, 'PART_BYTES', 4)
	share.ranges = False
	share.add(BIG, bytes(range(20)))
	assert mirror.fetch(BIG).read_bytes() == bytes(range(20))
	assert [get[1] for get in share.file_gets(BIG)] == [(0, 0), None]


def test_the_cache_is_reused_until_the_index_says_the_file_changed(share):
	share.add(BIG, b'first')
	assert mirror.fetch(BIG).read_bytes() == b'first'
	gets = len(share.file_gets())
	assert mirror.fetch(BIG).read_bytes() == b'first'
	assert len(share.file_gets()) == gets  # not downloaded again
	share.add(BIG, b'second!', INDEX_TIME + timedelta(hours=1))
	assert mirror.fetch(BIG).read_bytes() == b'second!'
	assert int(cached(BIG).stat().st_mtime) == int((INDEX_TIME + timedelta(hours=1)).timestamp())


def test_without_an_index_time_a_copy_is_fresh_for_a_while(share):
	share.add(BIG, b'first', None)
	local = mirror.fetch(BIG)
	share.add(BIG, b'second', None)
	assert mirror.fetch(BIG).read_bytes() == b'first'
	stale = time.time() - cerb.COPY_FRESH_S - 1
	os.utime(local, (stale, stale))
	assert mirror.fetch(BIG).read_bytes() == b'second'


def test_a_project_unused_for_a_week_is_deleted_and_a_recent_one_kept(share):
	cache = Path(os.environ['DSS_PROJECT_CACHE'])
	old_time = time.time() - mirror.KEEP_S - 60
	recent_time = time.time() - mirror.KEEP_S + 3600
	for project, when in (
		('ACME/DVT9_old', old_time),
		('ACME/DVT8_recent', recent_time),
		('GONE/DVT7_old', old_time),
	):
		folder = cache / project
		folder.mkdir(parents=True)
		(folder / 'data.bin').write_bytes(b'x')
		(folder / '.last_used').touch()
		os.utime(folder / '.last_used', (when, when))
	(cache / 'ACME' / 'not ours').mkdir()  # no .last_used: never deleted
	share.add(BIG, b'x')
	mirror.fetch(BIG)
	assert not (cache / 'ACME' / 'DVT9_old').exists()
	assert not (cache / 'GONE').exists()  # the client folder it left empty goes too
	assert (cache / 'ACME' / 'DVT8_recent' / 'data.bin').exists()
	assert (cache / 'ACME' / 'not ours').exists()
	assert cached(BIG).exists()


def test_a_download_that_would_leave_too_little_space_is_refused(share, monkeypatch):
	share.add(BIG, bytes(100))
	free = SimpleNamespace(total=0, used=0, free=mirror.MIN_FREE_BYTES + 99)
	monkeypatch.setattr(mirror.shutil, 'disk_usage', lambda path: free)
	with pytest.raises(RuntimeError, match='would leave less than 500 GB free'):
		mirror.fetch(BIG)
	assert sorted(path.name for path in cached(BIG).parent.iterdir()) == []  # no lock left
	free.free += 1
	assert len(mirror.fetch(BIG).read_bytes()) == 100


def test_a_held_lock_makes_a_second_fetch_wait_and_then_reuse_the_file(share, monkeypatch):
	monkeypatch.setattr(mirror, 'WAIT_POLL_S', 0.01)
	share.add(BIG, b'from the other process')
	target = cached(BIG)
	target.parent.mkdir(parents=True)
	lock = target.with_name(target.name + '.lock')
	lock.touch()

	def other_process_finishes():
		target.write_bytes(b'from the other process')
		os.utime(target, (INDEX_TIME.timestamp(), INDEX_TIME.timestamp()))
		lock.unlink()

	timer = threading.Timer(0.2, other_process_finishes)
	timer.start()
	try:
		assert mirror.fetch(BIG).read_bytes() == b'from the other process'
	finally:
		timer.join()
	assert share.file_gets(BIG) == []  # nothing was downloaded here


def test_a_stale_lock_is_taken_over_and_our_own_is_removed(share, monkeypatch):
	monkeypatch.setattr(mirror, 'WAIT_POLL_S', 0.01)
	share.add(BIG, b'data')
	target = cached(BIG)
	target.parent.mkdir(parents=True)
	lock = target.with_name(target.name + '.lock')
	lock.touch()
	old = time.time() - mirror.DEADLINE_S - 5
	os.utime(lock, (old, old))
	assert mirror.fetch(BIG).read_bytes() == b'data'
	assert not lock.exists()
	share.add(BIG, b'again', INDEX_TIME + timedelta(days=1))
	share.broken.add(BIG)
	with pytest.raises(RuntimeError, match='500'):
		mirror.fetch(BIG)
	assert not lock.exists() and not target.with_name(target.name + '.partial').exists()


def folder_share(share) -> dict[str, bytes]:
	files = {
		PROJECT + r'\a.las': b'AAAA',
		PROJECT + r'\DVCaliper_Files\pass1.dvcaliper': b'BBBBBB',
		PROJECT + r'\DVCaliper_Files\notes.txt': b'CC',
		OTHER + r'\x.las': b'no',
	}
	for path, data in files.items():
		share.add(path, data)
	return files


def test_a_folder_download_says_what_it_did_and_reuses_what_is_cached(share):
	folder_share(share)
	found = mirror.fetch_folder(PROJECT)
	assert found == {
		'local_root': str(cached(PROJECT)),
		'files': 3,
		'downloaded': 3,
		'reused': 0,
		'bytes_downloaded': 12,
		'left': [],
		'failed': {},
		'lists_cut': False,
		'listing_cut': False,
	}
	assert (cached(PROJECT) / 'DVCaliper_Files' / 'pass1.dvcaliper').read_bytes() == b'BBBBBB'
	assert not cached(OTHER).exists()
	again = mirror.fetch_folder(PROJECT)
	assert (again['downloaded'], again['reused'], again['bytes_downloaded']) == (0, 3, 0)
	assert f'"{PROJECT}\\"' in share.searches


def test_a_folder_download_keeps_the_files_matching_the_pattern_and_names_paths_in_the_folder(
	share,
):
	folder_share(share)
	found = mirror.fetch_folder(PROJECT, 'CALIPER')
	assert found['files'] == 2 and found['downloaded'] == 2
	assert not (cached(PROJECT) / 'a.las').exists()
	inner = mirror.fetch_folder(PROJECT + r'\DVCaliper_Files', '.txt')
	assert (inner['files'], inner['local_root']) == (1, str(cached(PROJECT) / 'DVCaliper_Files'))
	assert (inner['downloaded'], inner['reused']) == (0, 1)


def test_a_folder_outside_the_tickets_projects_is_refused(share):
	folder_share(share)
	for folder in (OTHER, ROOT + r'\ACME', ROOT, r'\\nas\other\x'):
		with pytest.raises(ValueError, match='not in a DVT project folder of this ticket'):
			mirror.fetch_folder(folder)


def test_a_failed_file_is_named_and_the_others_still_come(share):
	folder_share(share)
	share.broken.add(PROJECT + r'\a.las')
	found = mirror.fetch_folder(PROJECT)
	assert found['downloaded'] == 2
	assert found['failed'] == {'a.las': 'RuntimeError: the project index answered 500 Server Error'}


def test_a_folder_download_stops_starting_files_at_the_deadline(share, monkeypatch):
	folder_share(share)
	now = [0.0]
	monkeypatch.setattr(mirror.time, 'monotonic', lambda: now[0])
	monkeypatch.setattr(mirror, 'FILES_AT_ONCE', 1)
	share.on_stream = lambda path: now.__setitem__(0, now[0] + 400)
	found = mirror.fetch_folder(PROJECT)
	assert found['downloaded'] == 2
	assert found['left'] == ['DVCaliper_Files\\notes.txt']
	monkeypatch.setattr(mirror, 'DEADLINE_S', 0)
	monkeypatch.setattr(mirror, 'MAX_REPORTED', 1)
	share.add(PROJECT + r'\more.txt', b'm')
	share.add(PROJECT + r'\most.txt', b'm')
	found = mirror.fetch_folder(PROJECT, '.txt')
	assert len(found['left']) == 1 and found['lists_cut'] and found['downloaded'] == 0


def test_a_folder_listing_over_the_cap_says_so(share, monkeypatch):
	folder_share(share)
	monkeypatch.setattr(mirror, 'MAX_FOLDER_FILES', 2)
	found = mirror.fetch_folder(PROJECT)
	assert found['listing_cut'] and found['files'] == 2


def test_a_text_file_over_the_memory_cap_is_read_from_the_cache_line_by_line(share, monkeypatch):
	monkeypatch.setattr(cerb, 'MAX_FETCH_BYTES', 50)
	lines = [f'line {number}' for number in range(1, 501)]
	text = PROJECT + r'\logs\big.las'
	share.add(text, ('\n'.join(lines) + '\n').encode())
	found = cerb.read_text(text, first_line=401)
	assert found == {
		'path': text,
		'first_line': 401,
		'total_lines': 500,
		'text': '\n'.join(lines[400:500]),
	}
	assert len(cerb.read_text(text)['text'].splitlines()) == cerb.MAX_TEXT_LINES
	binary = PROJECT + r'\logs\big.bin'
	share.add(binary, b'\0' * 100)
	with pytest.raises(ValueError, match='not a text file'):
		cerb.read_text(binary)
	outside = OTHER + r'\logs\big.las'
	share.add(outside, b'x' * 100)
	with pytest.raises(cerb.TooBig, match='too big to read'):
		cerb.read_text(outside)


def test_claude_downloads_a_file_or_a_folder_and_is_refused_elsewhere(share, mcp_call):
	folder_share(share)
	failed, text = mcp_call('cerb_download', {'path': PROJECT + r'\a.las'})
	assert not failed
	assert json.loads(text) == {'local_path': str(cached(PROJECT + r'\a.las')), 'size': 4}
	failed, text = mcp_call('cerb_download', {'path': PROJECT, 'pattern': 'notes'})
	found = json.loads(text)
	assert not failed and found['files'] == 1 and found['downloaded'] == 1
	failed, text = mcp_call('cerb_download', {'path': OTHER + r'\x.las'})
	assert failed and 'not in a DVT project folder of this ticket (DVT 1234)' in text


class Answer(io.BytesIO):
	"""The part of an HTTP response that cerb._get uses."""

	def __init__(self, data: bytes, status: int, headers: dict) -> None:
		super().__init__(data)
		self.status = status
		self.headers = SimpleNamespace(items=lambda: list(headers.items()))

	def __exit__(self, *details):
		return False


def test_get_hands_a_big_answer_to_a_sink_and_tells_when_ranges_are_not_served(monkeypatch):
	monkeypatch.setenv('DV_PROJECT_INDEX_USER', 'user')
	monkeypatch.setenv('DV_PROJECT_INDEX_PASSWORD', 'secret')
	monkeypatch.setattr(cerb, 'CHUNK_BYTES', 4)
	sent = []

	def serve(status, data=b'0123456789', headers=None, error=None):
		def urlopen(request, timeout):
			sent.append(request.get_header('Range'))
			if error:
				raise error
			return Answer(data, status, headers or {})

		monkeypatch.setattr(cerb.urllib.request, 'urlopen', urlopen)

	serve(206, b'0', {'Content-Range': 'bytes 0-0/12345'})
	found = {}
	assert cerb._get('/x', part=(0, 0), headers=found) == b'0'
	assert found['content-range'] == 'bytes 0-0/12345' and sent[-1] == 'bytes=0-0'
	serve(200)
	chunks = []
	cerb._get('/x', sink=chunks.append)
	assert chunks == [b'0123', b'4567', b'89'] and sent[-1] is None
	with pytest.raises(cerb.NoRanges):
		cerb._get('/x', part=(0, 0))
	empty = urllib.error.HTTPError('http://x', 416, 'Range Not Satisfiable', {}, None)
	serve(416, error=empty)
	with pytest.raises(cerb.NoRanges):
		cerb._get('/x', part=(0, 0))
	with pytest.raises(RuntimeError, match='answered 416'):
		cerb._get('/x')
