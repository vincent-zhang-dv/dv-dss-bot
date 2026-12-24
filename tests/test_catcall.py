"""cerb_rerun_catcall: the input recipe, the work folder, the lock and the result's shape."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_mirror import INDEX_TIME, OTHER, PROJECT, ROOT, Share

from dss import catcall, cerb, mirror

CONFIG = PROJECT + r'\cerberus\deliv01\Ann_catcall_config.json'
SUMMARY = PROJECT + r'\Deliverables\deliv01\ACME Well 1_Defect Summary_2026-11-24.xlsx'
FILES = PROJECT + r'\DVCaliper_Files'
PROD_VERSION = '1.2.1.70'
RADIAL = ('radii', 'ovality', 'wall-loss', 'temperature', 'high-side-angle')
HEADER = (
	'Joint',
	'Depth\n(ft)',
	'Distance\nto UHC\n(ft)',
	'Joint\nLength\n(ft)',
	'Feature\nIdentifier',
	'Feature\nType',
	'Description',
	'Defect\nLength\n(in)',
	'Defect\nWidth\n(in)',
	'Max\nPenetration\n(in)',
	'Max\nWall Loss\n(%)',
	'Shape Class',
)


def saved_config(*runs: dict) -> bytes:
	"""A saved CatCall config, newest run first; each run is its `parameters`, plus `succeeded`."""
	saved = []
	for number, run in enumerate(runs):
		parameters = {key: value for key, value in run.items() if key != 'succeeded'}
		saved.append(
			{
				'run_uuid': f'run-{number}',
				'saved_at': f'2026-11-2{number}T10:00:00',
				'succeeded': run.get('succeeded'),
				'parameters': parameters,
			}
		)
	return json.dumps({'schema_version': 1, 'basename': 'Ann', 'runs': saved}).encode()


def add_calipers(share: Share, passname: str, types: tuple = RADIAL) -> None:
	for kind in types:
		share.add(f'{FILES}\\{passname}.{kind}.dvcaliper', b'x' * 10)


@pytest.fixture
def share(monkeypatch, tmp_path):
	"""A fake index with one DVT 1234 project that a default CatCall can run on, the cache and
	the work folder in the test's folder, and the prod Cerberus 1.2.1.70 unpacked."""
	fake = Share()
	monkeypatch.setenv('DV_PROJECT_INDEX_ROOT', ROOT)
	monkeypatch.setenv('DSS_PROJECT_CACHE', str(tmp_path / 'cache'))
	monkeypatch.setenv('DSS_RERUN_WORK', str(tmp_path / 'work'))
	monkeypatch.setenv('DSS_TICKET_DVTS', '1234')
	monkeypatch.setenv('DSS_CERB_PROD_CODE', str(tmp_path / 'prod'))
	monkeypatch.delenv('DSS_REPLAY_AT', raising=False)
	monkeypatch.setattr(cerb, '_get', fake.get)
	monkeypatch.setattr(cerb, '_wheel_version', lambda: PROD_VERSION)
	monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path / 'temp'))
	free = SimpleNamespace(total=10**15, used=0, free=10**15)
	monkeypatch.setattr(mirror.shutil, 'disk_usage', lambda path: free)
	unpacked = tmp_path / 'prod' / PROD_VERSION / 'cerberus'
	unpacked.mkdir(parents=True)
	(unpacked / '__init__.py').write_text('')
	fake.add(PROJECT + r'\DVT1234_client_info.xlsm', b'client info')
	fake.add(PROJECT + r'\Bookmarks\a.csv', b'a')
	fake.add(PROJECT + r'\Bookmarks\sub\b.csv', b'b')
	fake.add(PROJECT + r'\other.xlsx', b'not an input')
	fake.add(CONFIG, saved_config({'succeeded': True}))
	add_calipers(fake, 'PassA')
	add_calipers(fake, 'PassA', ('intensity', 'gain', 'thickness-thickness'))
	fake.add(f'{FILES}\\catproc_PassA.radii.dvcaliper', b'processed')
	fake.add(f'{FILES}\\catproc\\PassA.radii.dvcaliper', b'subfolder')
	fake.add(f'{FILES}\\Masks\\mask.dvcaliper', b'mask')
	fake.add(SUMMARY, b'summary')
	fake.add(OTHER + r'\cerberus\deliv01\Ann_catcall_config.json', saved_config({}))
	return fake


class Runner:
	"""A fake `run_in`: what the work folder held when the run started, and what it was asked."""

	def __init__(self, answer=None, error: Exception | None = None) -> None:
		self.answer = {'rows': 5, 'defects': 2} if answer is None else answer
		self.error = error
		self.calls: list[dict] = []
		self.tree: list[str] = []
		self.linked: list[int] = []
		self.work = Path()

	def __call__(self, app, module, func, **kwargs):
		assert (app, module, func) == ('cerb', 'dss.catcall', 'run')
		self.calls.append(kwargs)
		self.work = Path(kwargs['work'])
		self.tree = sorted(path.relative_to(self.work).as_posix() for path in self.work.rglob('*'))
		self.tree = [name for name in self.tree if (self.work / name).is_file()]
		self.linked = [(self.work / name).stat().st_nlink for name in self.tree]
		if self.error:
			raise self.error
		return self.answer


@pytest.fixture
def runner(monkeypatch):
	fake = Runner()
	monkeypatch.setattr(catcall, 'run_in', fake)
	return fake


def fetched(share: Share) -> set[str]:
	"""The names of the share files that were downloaded (not only listed)."""
	return {path[len(PROJECT) + 1 :] for path, _part in share.gets}


def test_a_default_catcall_downloads_only_the_client_info_bookmarks_config_and_radial_calipers(
	share, runner, tmp_path
):
	found = catcall.rerun(CONFIG)
	expected = [
		r'Bookmarks\a.csv',
		r'Bookmarks\sub\b.csv',
		r'DVCaliper_Files\PassA.high-side-angle.dvcaliper',
		r'DVCaliper_Files\PassA.ovality.dvcaliper',
		r'DVCaliper_Files\PassA.radii.dvcaliper',
		r'DVCaliper_Files\PassA.temperature.dvcaliper',
		r'DVCaliper_Files\PassA.wall-loss.dvcaliper',
		r'DVT1234_client_info.xlsm',
		r'cerberus\deliv01\Ann_catcall_config.json',
	]
	assert fetched(share) == set(expected)
	assert runner.tree == sorted(name.replace('\\', '/') for name in expected)
	assert set(runner.linked) == {2}  # a second name for the cached file, not a copy
	assert found['cerberus'] == PROD_VERSION
	assert found['downloaded_mb'] == round((11 + 1 + 1 + 5 * 10 + len(saved_config({}))) / 2**20, 1)
	assert found['rows'] == 5 and found['defects'] == 2 and 'seconds' in found
	call = runner.calls[0]
	assert call['config'] == r'cerberus\deliv01\Ann_catcall_config.json'
	assert call['timeout'] == catcall.RUN_TIMEOUT_S
	assert call['first_path'] == call['code'] == str(tmp_path / 'prod' / PROD_VERSION)
	assert runner.work.parent.parent == tmp_path / 'work' and runner.work.name.startswith('DVT1234')
	again = catcall.rerun(CONFIG)
	assert again['downloaded_mb'] == 0  # everything came from the cache


def test_the_flags_of_the_selected_run_pick_the_caliper_types(share, runner):
	share.add(
		CONFIG,
		saved_config(
			{
				'do_process_thickness': True,
				'do_process_intensity': True,
				'do_process_ovality': False,
			}
		),
	)
	found = catcall.rerun(CONFIG)
	assert 'error' not in found, found
	names = {name.removeprefix('DVCaliper_Files/') for name in runner.tree}
	assert {name for name in names if '/' not in name and name.endswith('.dvcaliper')} == {
		f'PassA.{kind}.dvcaliper'
		for kind in (
			'radii',
			'wall-loss',
			'temperature',
			'high-side-angle',
			'intensity',
			'gain',
			'thickness-thickness',
		)
	}
	share.add(CONFIG, saved_config({'thickness_only': True}), INDEX_TIME + timedelta(hours=1))
	assert 'error' not in catcall.rerun(CONFIG)
	names = {name for name in runner.tree if name.startswith('DVCaliper_Files/')}
	assert names == {
		'DVCaliper_Files/PassA.thickness-thickness.dvcaliper',
		'DVCaliper_Files/PassA.high-side-angle.dvcaliper',
	}


def test_the_wanted_types_follow_the_flags_defaults_and_validators():
	assert catcall._wanted_fields({}) == ['radii', 'ovality', 'wall_loss', 'temperature']
	assert catcall._wanted_fields({'do_process_radii': False}) == ['ovality', 'wall_loss']
	assert catcall._wanted_fields({'do_process_intensity': True})[-2:] == ['intensity', 'gain']
	assert catcall._wanted_fields({'thickness_only': True, 'do_process_radii': True}) == [
		'thickness'
	]
	assert catcall._wanted_fields({'do_process_speed_of_sound': True})[-1] == 'speed_of_sound'


def test_raw_calipers_are_told_from_catproc_outputs_and_the_radial_thickness_decoy():
	field = catcall._caliper_field
	assert field('Main.radii.dvcaliper') == 'radii'
	assert field('MAIN.Radii.supprange.dvcaliper') == 'radii'
	assert field('p.thickness-thickness.dvcaliper') == 'thickness'
	assert field('p_radial.thickness-thickness.dvcaliper') is None
	assert field('catproc_p.radii.dvcaliper') is None
	assert field('cerbproc_p.wall-loss.dvcaliper') is None
	assert field('p.speedOfSound.dvcaliper') == 'speed_of_sound'
	assert field('p.high-side-angle.dvcaliper') is None
	assert field('notes.txt') is None


def test_the_saved_run_is_the_newest_that_succeeded_else_the_newest(tmp_path):
	config = tmp_path / 'c.json'
	config.write_bytes(
		saved_config({'a': 1}, {'a': 2, 'succeeded': True}, {'a': 3, 'succeeded': True})
	)
	assert catcall._saved_parameters(config) == {'a': 2}
	config.write_bytes(saved_config({'a': 1}, {'a': 2, 'succeeded': False}))
	assert catcall._saved_parameters(config) == {'a': 1}
	config.write_text('{"runs": []}')
	with pytest.raises(catcall.Unusable, match='holds no saved run'):
		catcall._saved_parameters(config)
	config.write_text('not json')
	with pytest.raises(catcall.Unusable, match='not a CatCall config'):
		catcall._saved_parameters(config)


def test_inputs_changed_after_the_saved_run_are_named_but_not_the_config(monkeypatch):
	changed = {
		r'P\cerberus\deliv01\Ann_catcall_config.json': '2026-11-26T00:00:00+00:00',
		r'P\DVT1234_client_info.xlsm': '2026-11-26T00:00:00+00:00',
		r'P\Bookmarks\DVT1234_collars.csv': '2026-11-20T00:00:00+00:00',
	}
	monkeypatch.setattr(
		catcall.cerb, '_modified', lambda path: datetime.fromisoformat(changed[path])
	)
	inputs = [(path[2:], None) for path in changed]
	found = catcall._changed_since('P', inputs, '2026-11-25T10:32:27-07:00')
	assert found == [r'DVT1234_client_info.xlsm (changed 2026-11-26T00:00+00:00)']
	assert catcall._changed_since('P', inputs, None) == []


def test_a_named_saved_run_is_picked_by_the_start_of_its_time_or_id_and_the_runs_are_listed(
	tmp_path,
):
	config = tmp_path / 'c.json'
	config.write_bytes(saved_config({'a': 1, 'succeeded': True}, {'a': 2, 'succeeded': False}))
	assert catcall._saved_parameters(config, '2026-11-21') == {'a': 2}
	assert catcall._saved_parameters(config, 'run-1') == {'a': 2}
	with pytest.raises(catcall.Unusable, match="starts with '2026-12'"):
		catcall._saved_parameters(config, '2026-12')
	assert catcall._saved_runs(config) == [
		{'saved_at': '2026-11-20T10:00:00', 'succeeded': True, 'id': 'run-0'},
		{'saved_at': '2026-11-21T10:00:00', 'succeeded': False, 'id': 'run-1'},
	]


def test_several_passes_are_listed_until_one_is_named_and_main_wins(share, runner):
	add_calipers(share, 'MetaPass')
	found = catcall.rerun(CONFIG)
	assert found['passes'] == ['MetaPass', 'PassA']
	assert 'caliper_pass' in found['error'] and not runner.calls
	found = catcall.rerun(CONFIG, caliper_pass='Meta')
	assert 'error' not in found
	assert 'DVCaliper_Files/MetaPass.radii.dvcaliper' in runner.tree
	assert not [name for name in runner.tree if 'PassA' in name]
	share.add(f'{FILES}\\MAIN.radii.dvcaliper', b'x')
	share.add(f'{FILES}\\MAIN.high-side-angle.dvcaliper', b'x')
	assert catcall._pick_calipers(
		['MAIN.radii.dvcaliper', 'MAIN.high-side-angle.dvcaliper', 'PassA.radii.dvcaliper'],
		['radii'],
		'',
	) == ['MAIN.radii.dvcaliper', 'MAIN.high-side-angle.dvcaliper']


def test_a_missing_caliper_or_client_info_is_an_error_naming_it(share, runner):
	found = catcall.rerun(CONFIG, caliper_pass='Nothing')
	assert found['error'] == 'no raw radii caliper in DVCaliper_Files for the pass Nothing'
	del share.files[FILES + r'\PassA.high-side-angle.dvcaliper']
	assert (
		'high-side-angle.dvcaliper, which the radii caliper needs' in catcall.rerun(CONFIG)['error']
	)
	del share.files[PROJECT + r'\DVT1234_client_info.xlsm']
	assert 'no client_info workbook' in catcall.rerun(CONFIG)['error']
	assert not runner.calls


def test_a_config_or_summary_outside_the_tickets_project_is_refused(share, runner, monkeypatch):
	with pytest.raises(
		ValueError, match=r'not in a DVT project folder of this ticket \(DVT 1234\)'
	):
		catcall.rerun(OTHER + r'\cerberus\deliv01\Ann_catcall_config.json')
	with pytest.raises(ValueError, match='not a saved CatCall config'):
		catcall.rerun(PROJECT + r'\cerberus\deliv01\notes.txt')
	with pytest.raises(ValueError, match='not a saved CatCall config'):
		catcall.rerun(PROJECT + r'\deliv01\Ann_catcall_config.json')
	monkeypatch.setenv('DSS_TICKET_DVTS', '1234,5678')
	for other in (
		OTHER + r'\Deliverables\a_Defect Summary_x.xlsx',
		PROJECT + r'\other.xlsx',
		PROJECT + r'\Deliverables\Defect Summary.pdf',
	):
		with pytest.raises(ValueError, match=r'not a Defect Summary \.xlsx of the same project'):
			catcall.rerun(CONFIG, compare_with=other)
	assert not runner.calls and not fetched(share)


def test_without_a_ticket_dvt_nothing_is_in_scope(share, runner, monkeypatch):
	monkeypatch.delenv('DSS_TICKET_DVTS')
	with pytest.raises(ValueError, match='DVT none set'):
		catcall.rerun(CONFIG)


def test_the_work_folder_and_the_lock_are_gone_after_a_success_and_after_a_crash(
	share, runner, tmp_path
):
	catcall.rerun(CONFIG)
	assert list((tmp_path / 'work').iterdir()) == []
	assert runner.work.exists() is False
	cached = mirror._cached(CONFIG)
	assert cached.read_bytes() == saved_config({'succeeded': True})  # the cache is untouched
	runner.error = RuntimeError(
		'cerb: dss.catcall.run failed: ' + '\n'.join(f'line {n}' for n in range(60))
	)
	found = catcall.rerun(CONFIG)
	assert found['error'] == 'the Cerberus process failed without a result'
	assert found['traceback'].splitlines() == [f'line {n}' for n in range(20, 60)]
	assert list((tmp_path / 'work').iterdir()) == [] and cached.exists()
	runner.error = subprocess.TimeoutExpired('python', catcall.RUN_TIMEOUT_S)
	found = catcall.rerun(CONFIG)
	assert found['error'] == 'the re-run did not finish within 30 minutes'
	assert list((tmp_path / 'work').iterdir()) == []


def test_a_crash_cerberus_reports_is_the_answer(share, runner):
	runner.answer = {'error': 'ValueError: boom', 'traceback': 'File x\nValueError: boom'}
	found = catcall.rerun(CONFIG, 1, 2, SUMMARY)
	assert found['error'] == 'ValueError: boom' and found['cerberus'] == PROD_VERSION
	assert runner.calls[0]['compare'] == str(mirror._cached(SUMMARY))
	assert (runner.calls[0]['depth_from'], runner.calls[0]['depth_to']) == (1, 2)


def test_the_work_folder_may_not_be_the_project_cache(share, runner, monkeypatch, tmp_path):
	monkeypatch.setenv('DSS_RERUN_WORK', str(tmp_path / 'cache' / 'inside'))
	assert 'must not be the project cache' in catcall.rerun(CONFIG)['error']
	assert not runner.calls


def test_a_second_run_waits_for_the_first_and_a_stale_lock_is_taken_over(
	share, runner, monkeypatch, tmp_path
):
	monkeypatch.setattr(catcall, 'LOCK_POLL_S', 0.01)
	lock = tmp_path / 'work' / 'rerun.lock'
	lock.parent.mkdir()
	lock.touch()
	threading.Timer(0.3, lock.unlink).start()
	started = time.monotonic()
	found = catcall.rerun(CONFIG)
	assert 'error' not in found and time.monotonic() - started >= 0.25
	assert not lock.exists()
	lock.touch()
	monkeypatch.setattr(catcall, 'LOCK_WAIT_S', 0.05)
	assert 'another re-run held the machine' in catcall.rerun(CONFIG)['error']
	assert lock.exists()  # not ours to remove
	old = time.time() - catcall.RUN_TIMEOUT_S - 5
	os.utime(lock, (old, old))
	assert 'error' not in catcall.rerun(CONFIG) and not lock.exists()


def test_in_a_replay_the_release_of_that_time_runs_when_it_is_unpacked(
	share, runner, monkeypatch, tmp_path
):
	posted = datetime(2026, 11, 1, 12, 0).astimezone().timestamp()
	monkeypatch.setenv('DSS_REPLAY_AT', str(posted))
	monkeypatch.setenv('DSS_REPLAY_KEY', 'DSS-1')
	monkeypatch.setattr(cerb, 'prod_version', lambda: '1.2.0.5')
	with pytest.raises(ValueError, match=r'\(1\.2\.0\.5\) is not unpacked'):
		catcall.rerun(CONFIG)
	older = tmp_path / 'prod' / '1.2.0.5' / 'cerberus'
	older.mkdir(parents=True)
	(older / '__init__.py').write_text('')
	found = catcall.rerun(CONFIG)
	assert found['cerberus'] == '1.2.0.5' and 'error' not in found
	assert runner.calls[0]['first_path'] == str(tmp_path / 'prod' / '1.2.0.5')
	share.add(CONFIG, saved_config({}), INDEX_TIME.replace(month=12))
	assert 'changed_after_ticket' in catcall.rerun(CONFIG)  # the config as it is now


def test_without_the_prod_cerberus_a_rerun_is_refused(share, runner, monkeypatch):
	monkeypatch.delenv('DSS_CERB_PROD_CODE')
	with pytest.raises(ValueError, match='DSS_CERB_PROD_CODE is not set'):
		catcall.rerun(CONFIG)


def test_claude_calls_the_tool_and_a_refusal_reaches_it(share, runner, mcp_call):
	failed, text = mcp_call('cerb_rerun_catcall', {'config': CONFIG, 'caliper_pass': 'PassA'})
	assert not failed and json.loads(text)['rows'] == 5
	failed, text = mcp_call(
		'cerb_rerun_catcall', {'config': OTHER + r'\cerberus\d\a_catcall_config.json'}
	)
	assert failed and 'not in a DVT project folder of this ticket' in text


class Sheet:
	def __init__(self, rows: list[tuple]) -> None:
		self.rows = rows

	def reset_dimensions(self) -> None:
		pass

	def iter_rows(self, min_row, values_only):
		assert min_row == 1 and values_only
		return iter(self.rows)


@pytest.fixture
def workbooks(monkeypatch):
	"""openpyxl in the Cerberus venv, faked: `{file name: rows of its first sheet}`."""
	books: dict[str, list[tuple]] = {}

	def load_workbook(path, read_only, data_only):
		assert read_only and data_only
		return SimpleNamespace(worksheets=[Sheet(books[Path(path).name])], close=lambda: None)

	monkeypatch.setitem(sys.modules, 'openpyxl', SimpleNamespace(load_workbook=load_workbook))
	return books


def summary_rows(wall_loss: dict[int, float] | None = None, shift: float = 0) -> list[tuple]:
	"""A made-up Defect Summary (ACME, DVT1234): a collar and one defect for joints 1 to 3."""
	rows = [HEADER]
	for joint in (1, 2, 3):
		depth = 100.0 * joint + shift * (joint == 3)
		loss = (wall_loss or {}).get(joint, 10.0 + joint)
		rows.append(
			(
				joint,
				depth,
				0.0,
				40.0,
				f'C-{joint:03d}',
				'Collar',
				None,
				None,
				None,
				None,
				None,
				None,
			)
		)
		rows.append(
			(
				joint,
				depth + 5,
				5.0,
				40.0,
				f'D-{joint:03d}',
				'Defect',
				'x',
				1,
				1,
				0.01 * joint,
				loss,
				'Pit',
			)
		)
	return rows


def test_a_summary_is_read_by_its_column_names_whatever_their_place(workbooks):
	workbooks['a.xlsx'] = [
		(
			'Feature Type',
			'Max Wall Loss (%)',
			'Joint',
			'Depth (m)',
			'Feature Identifier',
			'Max\nPenetration\n(mm)',
		),
		('Defect', 12.5, 7.0, -1.5, 'D-1', 0.0123456789),
		(None, None, None, None, None, None),
		('Collar', float('nan'), '8A', 2, 'C-2'),
	]
	assert catcall.read_summary('a.xlsx') == [
		{
			'joint': 7,
			'depth': -1.5,
			'feature': 'D-1',
			'type': 'Defect',
			'max_penetration': 0.012346,
			'max_wall_loss_pct': 12.5,
		},
		{
			'joint': '8A',
			'depth': 2.0,
			'feature': 'C-2',
			'type': 'Collar',
			'max_penetration': None,
			'max_wall_loss_pct': None,
		},
	]
	workbooks['b.xlsx'] = [('Joint', 'Depth')]
	with pytest.raises(ValueError, match=r'b\.xlsx has no column feature identifier, feature type'):
		catcall.read_summary('b.xlsx')


def test_the_depth_window_gives_the_rows_in_range_cut_at_the_cap(workbooks, monkeypatch):
	workbooks['a.xlsx'] = summary_rows()
	rows = catcall.read_summary('a.xlsx')
	found = catcall.summarise(rows, 150, 310)
	assert (found['rows'], found['defects']) == (6, 3)
	assert [(row['joint'], row['type']) for row in found['window']] == [
		(2, 'Collar'),
		(2, 'Defect'),
		(3, 'Collar'),
		(3, 'Defect'),
	]
	assert found['window'][1] == {
		'joint': 2,
		'depth': 205.0,
		'feature': 'D-002',
		'type': 'Defect',
		'max_penetration': 0.02,
		'max_wall_loss_pct': 12.0,
	}
	assert 'window_total' not in found
	for none in ((0, 0), (300, 100)):
		assert 'window' not in catcall.summarise(rows, *none)
	monkeypatch.setattr(catcall, 'MAX_ROWS', 3)
	found = catcall.summarise(rows, 0, 1000)
	assert len(found['window']) == 3 and found['window_total'] == 6


def test_a_comparison_names_the_joints_whose_top_wall_loss_differs(workbooks, monkeypatch):
	workbooks['rerun.xlsx'] = summary_rows({2: 40.0})
	workbooks['analyst.xlsx'] = summary_rows({2: 25.0})
	rerun, analyst = catcall.read_summary('rerun.xlsx'), catcall.read_summary('analyst.xlsx')
	found = catcall.summarise(rerun, 0, 0, analyst)['compare']
	assert found == {
		'rows': {'rerun': 6, 'file': 6},
		'differing_joints': 1,
		'top_wall_loss_differs': [{'joint': 2, 'rerun': 40.0, 'file': 25.0}],
		'others_identical': True,
	}
	same = catcall.summarise(rerun, 0, 0, rerun)['compare']
	assert same['differing_joints'] == 0 and same['others_identical'] is True
	moved = summary_rows({2: 25.0}, shift=1.0)  # joint 3 sits a foot deeper
	workbooks['moved.xlsx'] = moved
	found = catcall.summarise(rerun, 0, 0, catcall.read_summary('moved.xlsx'))['compare']
	assert found['others_identical'] is False and found['top_wall_loss_differs'][0]['joint'] == 2
	identifiers = [(*row[:4], 'X', *row[5:]) for row in summary_rows({2: 40.0})[1:]]
	workbooks['renamed.xlsx'] = [HEADER, *identifiers]
	renamed = catcall.summarise(rerun, 0, 0, catcall.read_summary('renamed.xlsx'))['compare']
	assert renamed['others_identical'] is True  # feature identifiers are not compared
	workbooks['short.xlsx'] = summary_rows({2: 40.0})[:-2]
	short = catcall.summarise(rerun, 0, 0, catcall.read_summary('short.xlsx'))['compare']
	assert short['rows'] == {'rerun': 6, 'file': 4}
	assert short['top_wall_loss_differs'] == [{'joint': 3, 'rerun': 13.0, 'file': None}]
	monkeypatch.setattr(catcall, 'MAX_DIFFS', 1)
	workbooks['all.xlsx'] = summary_rows({1: 1.0, 2: 1.0, 3: 1.0})
	many = catcall.summarise(rerun, 0, 0, catcall.read_summary('all.xlsx'))['compare']
	assert many['differing_joints'] == 3 and len(many['top_wall_loss_differs']) == 1


def fake_analysis(files: dict[str, str] | None = None, error: Exception | None = None):
	"""A stand-in for `_analyse`: writes the Defect Summary workbooks a run would, or fails."""

	def analyse(project, config, code, saved_run=''):
		assert config.is_file() and project.is_dir()
		if error:
			raise error
		folder = project / 'Deliverables' / catcall.SCENE
		folder.mkdir(parents=True)
		for name in files or {}:
			(folder / name).write_text('')
		return SimpleNamespace(saved_at='2026-11-20T10:00:00', succeeded=True)

	return analyse


def test_run_summarises_the_workbook_the_analysis_wrote(workbooks, monkeypatch, tmp_path):
	work = tmp_path / 'proj'
	(work / 'cerberus' / 'deliv01').mkdir(parents=True)
	(work / 'cerberus' / 'deliv01' / 'Ann_catcall_config.json').write_text('{}')
	workbooks['ACME_Defect Summary_x.xlsx'] = summary_rows({2: 40.0})
	workbooks['ACME_Defect Summary WITH PHASE_x.xlsx'] = [HEADER]
	workbooks['theirs.xlsx'] = summary_rows({2: 25.0})
	monkeypatch.setattr(
		catcall,
		'_analyse',
		fake_analysis(
			{'ACME_Defect Summary_x.xlsx': '', 'ACME_Defect Summary WITH PHASE_x.xlsx': ''}
		),
	)
	config = r'cerberus\deliv01\Ann_catcall_config.json'
	found = catcall.run(str(work), config, str(tmp_path), 0, 0, str(tmp_path / 'theirs.xlsx'))
	assert found['rows'] == 6 and found['compare']['differing_joints'] == 1
	assert found['config_entry'] == {'saved_at': '2026-11-20T10:00:00', 'succeeded': True}
	json.dumps(found)


def test_run_returns_a_failure_as_an_error_with_the_end_of_its_traceback(monkeypatch, tmp_path):
	(tmp_path / 'cerberus').mkdir()
	(tmp_path / 'cerberus' / 'c.json').write_text('{}')

	monkeypatch.setattr(catcall, '_analyse', fake_analysis(error=ValueError('no valid entry')))
	found = catcall.run(str(tmp_path), r'cerberus\c.json', str(tmp_path))
	assert found['error'] == 'ValueError: no valid entry'
	assert found['traceback'].splitlines()[-1] == 'ValueError: no valid entry'
	rows = '\n'.join(f'row {number}' for number in range(60))
	long = fake_analysis(error=ValueError(rows))
	monkeypatch.setattr(catcall, '_analyse', long)
	assert (
		len(catcall.run(str(tmp_path), r'cerberus\c.json', str(tmp_path))['traceback'].splitlines())
		== 40
	)
	monkeypatch.setattr(catcall, '_analyse', fake_analysis())
	found = catcall.run(str(tmp_path), r'cerberus\c.json', str(tmp_path))
	assert 'wrote no Defect Summary' in found['error']
	assert 'FileNotFoundError' in catcall.run(str(tmp_path), r'cerberus\gone.json', '')['error']


def test_a_gpu_library_missing_here_is_not_taken_for_the_analysts_crash(monkeypatch, tmp_path):
	(tmp_path / 'c.json').write_text('{}')
	missing = RuntimeError('CuPy failed to load nvrtc64_130_0.dll: FileNotFoundError')
	monkeypatch.setattr(catcall, '_analyse', fake_analysis(error=missing))
	found = catcall.run(str(tmp_path), 'c.json', str(tmp_path))
	assert found['error'].startswith("the bot's PC lacks a GPU library")
	assert 'nvrtc64_130_0.dll' in found['error']


AUDIT_SCRIPT = """
import json, os, sys
from pathlib import Path
from dss import catcall

project = Path(sys.argv[1]).resolve()
(project / 'input.txt').write_text('in')
os.link(project / 'input.txt', project / 'linked.txt')
(project / 'plain.txt').write_text('plain')
catcall._restrict_writes(project)
found = {}


def attempt(name, action):
	try:
		action()
		found[name] = 'allowed'
	except PermissionError as error:
		found[name] = str(error)


attempt('inside', lambda: (project / 'plain.txt').write_text('changed'))
attempt('new', lambda: (project / 'new.txt').write_text('new'))
attempt('read', lambda: (project / 'plain.txt').read_text())
attempt('outside', lambda: Path(sys.argv[2]).write_text('x'))
attempt('linked', lambda: (project / 'linked.txt').write_text('x'))
attempt('remove outside', lambda: os.remove(sys.argv[2]))
attempt('share', lambda: open('\\\\\\\\nas\\\\projects\\\\a.txt'))
print(json.dumps(found))
"""


def test_the_audit_hook_rejects_writes_outside_the_work_folder_to_links_and_on_a_share(tmp_path):
	project = tmp_path / 'project'
	project.mkdir()
	outside = tmp_path / 'outside.txt'
	outside.write_text('keep')
	root = Path(__file__).parents[1]
	done = subprocess.run(
		[sys.executable, '-c', AUDIT_SCRIPT, str(project), str(outside)],
		cwd=root,
		env={**os.environ, 'PYTHONPATH': str(root)},
		capture_output=True,
		text=True,
		check=True,
	)
	found = json.loads(done.stdout.splitlines()[-1])
	assert found['inside'] == found['new'] == found['read'] == 'allowed'
	assert 'Write outside the work project' in found['outside']
	assert 'Write to a hard-linked input' in found['linked']
	assert 'Write outside the work project' in found['remove outside']
	assert 'Use local files' in found['share']
	assert outside.read_text() == 'keep'
