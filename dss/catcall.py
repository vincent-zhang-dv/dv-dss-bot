"""`cerb_rerun_catcall`: run an analyst's saved CatCall again, headless, with the prod Cerberus.

Bot side (:func:`rerun`): checks the config and the Defect Summary to compare are inside a DVT
project folder of this ticket, downloads only what a CatCall reads into the project cache
(:mod:`dss.mirror`): the client info, the Bookmarks, the config and the raw calipers its selected
run turns on. It hard-links them into a throwaway work folder (DSS_RERUN_WORK), runs
:func:`run` there in the Cerberus venv, one run at a time on this PC, and deletes the folder. The
share and the cache are never written to.

Cerberus side (:func:`run`, which the Cerberus venv imports: no bot-only package at the top): the
saved run's fields become IntegrityRunParameters as the CAT view reads them (cat_view.py,
cat_config_store.py and integrity_run_params.py of Cerberus 1.2.1.70), and the analysis runs on the
raw calipers. A Python audit hook rejects every write outside the work folder, to a hard-linked
input, and every file access on a network share.

The config does not hold what the CAT view keeps in memory: the caliper files (raw, picked here
from the flags that are on, one pass), the analyst's bookmark pass (all bookmarks are loaded), and
edits made after the export. Cerberus saves no build number in the config.
"""

import contextlib
import json
import math
import ntpath
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path, PureWindowsPath
from traceback import format_exc

from dss import cerb, cutoff, mirror
from dss.worker import run_in

DEFAULT_WORK_ROOT = 'F:/dss-bot-work'
RUN_TIMEOUT_S = 1800
LOCK_WAIT_S = 600  # then answer without a re-run: the triage itself ends at 30 min
LOCK_POLL_S = 2.0
MAX_ROWS = 60  # Defect Summary rows of the depth window
MAX_DIFFS = 20  # joints named whose top wall loss differs
TRACEBACK_LINES = 40
MAX_SAVED_RUNS = 10  # saved runs listed, newest first
MAX_LISTED = 5000
SCENE = 'rerun'
CONFIG_SUFFIX = '_catcall_config.json'
CLIENT_INFO = re.compile(r'.*client_info.*\.xls', re.IGNORECASE)
HIGH_SIDE = 'high-side-angle.dvcaliper'
PROCESSED = ('catproc', 'cerbproc')  # the analyst's catproc outputs, not raw calipers
MAIN_PREFIX = 'MAIN.'
# Raw caliper file endings per type, as Cerberus' RAW_CALIPER_SUFFIXES; the config flag that
# turns each on (gain follows intensity) and the flag's default when the run does not save it
CALIPER_SUFFIXES = {
	'radii': ('radii.dvcaliper', 'radii.supprange.dvcaliper'),
	'ovality': ('ovality.dvcaliper', 'ovality.supprange.dvcaliper'),
	'wall_loss': ('wall-loss.dvcaliper', 'wall-loss.supprange.dvcaliper'),
	'intensity': ('intensity.dvcaliper', 'intensity.supprange.dvcaliper'),
	'gain': ('gain.dvcaliper', 'gain.supprange.dvcaliper'),
	'thickness': ('thickness-thickness.dvcaliper', 'thickness-thickness.supprange.dvcaliper'),
	'temperature': ('temperature.dvcaliper', 'temperature.supprange.dvcaliper'),
	'speed_of_sound': ('speedOfSound.dvcaliper', 'speedOfSound.supprange.dvcaliper'),
}
DEFAULT_FLAGS = {
	'radii': True,
	'ovality': True,
	'wall_loss': True,
	'temperature': True,
	'thickness': False,
	'intensity': False,
	'speed_of_sound': False,
}
SUPPRESSIONS = ('suppress_radii', 'suppress_wall_loss', 'suppress_thickness', 'suppress_ovality')
SCRATCH_VARIABLES = ('TEMP', 'TMP', 'TMPDIR', 'MPLCONFIGDIR', 'NUMBA_CACHE_DIR', 'CUPY_CACHE_DIR')
GPU_LIBRARY = 'CuPy failed to load'  # CuPy's words for a CUDA library missing on this PC
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC
CHANGING_EVENTS = {'os.mkdir', 'os.remove', 'os.rmdir', 'os.chmod', 'os.utime'}
# Defect Summary columns by header text (units and line breaks dropped, lower case): the column
# positions move with the summary's mode
SUMMARY_COLUMNS = {
	'joint': 'joint',
	'depth': 'depth',
	'feature identifier': 'feature',
	'feature type': 'type',
	'max penetration': 'max_penetration',
	'max wall loss': 'max_wall_loss_pct',
}


class Unusable(Exception):
	"""The re-run cannot go ahead; the message, and any `extra` fields, are the tool's answer."""

	def __init__(self, message: str, **extra) -> None:
		super().__init__(message)
		self.extra = extra


def rerun(
	config: str,
	depth_from: float = 0,
	depth_to: float = 0,
	compare_with: str = '',
	caliper_pass: str = '',
	saved_run: str = '',
) -> dict:
	"""What the `cerb_rerun_catcall` tool does. Raises ValueError when *config* or *compare_with*
	is not in this ticket's DVT project folder, or the prod Cerberus of the time is not here;
	every other problem is an `error` in the answer."""
	started = time.monotonic()
	found = _project_file(config)
	parts = found[1]
	if len(parts) != 5 or parts[2].lower() != 'cerberus' or not parts[4].endswith(CONFIG_SUFFIX):
		raise ValueError(
			f'{config} is not a saved CatCall config: expected '
			rf'<project>\cerberus\<scene>\<login>{CONFIG_SUFFIX}'
		)
	if compare_with:
		other = _project_file(compare_with)[1]
		name = other[-1].lower().replace('_', ' ')
		same = [part.lower() for part in other[:2]] == [part.lower() for part in parts[:2]]
		if not same or not name.endswith('.xlsx') or 'defect summary' not in name:
			raise ValueError(f'{compare_with} is not a Defect Summary .xlsx of the same project')
	version, code = _cerberus()
	project = cerb._index_root() + '\\' + '\\'.join(parts[:2])
	result: dict = {'cerberus': version}
	try:
		inputs, size = _download(project, found[0], caliper_pass, saved_run)
		result['saved_runs'] = _saved_runs(inputs[0][1])
		other_path = ''
		if compare_with:
			local, more = mirror.fetch_counted(compare_with)
			other_path, size = str(local), size + more
		result['downloaded_mb'] = round(size / 2**20, 1)
		result.update(_run_linked(parts, inputs, code, depth_from, depth_to, other_path, saved_run))
		changed = _changed_since(project, inputs, result.get('config_entry', {}).get('saved_at'))
		if changed:
			result['inputs_changed_since_run'] = changed
	except Unusable as problem:
		result.update({'error': str(problem), **problem.extra})
	result['seconds'] = round(time.monotonic() - started)
	result = cerb.as_now(config, result)
	if compare_with:
		result = cerb.as_now(compare_with, result)
	return result


def run(
	work: str,
	config: str,
	code: str,
	depth_from: float = 0.0,
	depth_to: float = 0.0,
	compare: str = '',
	saved_run: str = '',
) -> dict:
	"""Run the saved CatCall *config* (a path inside the work project *work*) with the Cerberus
	in *code*, and summarise its Defect Summary (:func:`summarise`) against the workbook *compare*,
	when given.

	Runs in the Cerberus venv, through `cerb_rerun_catcall`. A failure is returned as `error` with
	the end of its `traceback`, not raised: a reproduced crash is a result.
	"""
	try:
		project = Path(work).resolve(strict=True)
		entry = _analyse(project, _inside(project, config), Path(code), saved_run)
		deliverables = project / 'Deliverables' / SCENE
		summaries = sorted(deliverables.glob('*Defect Summary*.xlsx'))
		files = [path for path in summaries if 'with phase' not in path.name.lower()]
		if not files:
			raise ValueError(
				'the run wrote no Defect Summary: the saved run does not export one '
				'(export_defect_summary is off), or it ended without one'
			)
		other = read_summary(compare) if compare else None
		found = summarise(read_summary(str(files[0])), depth_from, depth_to, other)
		found['config_entry'] = {'saved_at': entry.saved_at, 'succeeded': entry.succeeded}
		return found
	except Exception as error:  # noqa: BLE001 - any failure of the run is the answer
		trace = format_exc()
		problem = f'{type(error).__name__}: {error}'
		if GPU_LIBRARY in trace:
			problem = f"the bot's PC lacks a GPU library, which proves nothing here: {problem}"
		return {'error': problem, 'traceback': _tail(trace)}


def read_summary(path: str) -> list[dict]:
	"""The rows of the Defect Summary workbook at *path* (first sheet, header in row 1) with the
	columns of SUMMARY_COLUMNS. Runs in the Cerberus venv (openpyxl)."""
	from openpyxl import load_workbook

	book = load_workbook(path, read_only=True, data_only=True)
	try:
		sheet = book.worksheets[0]
		sheet.reset_dimensions()  # a stale size record would cut rows off
		lines = sheet.iter_rows(min_row=1, values_only=True)
		header = next(lines, ())
		places = {}
		for place, cell in enumerate(header):
			text = ' '.join(str(cell or '').partition('(')[0].split()).lower()
			if text in SUMMARY_COLUMNS and text not in places:
				places[text] = place
		missing = [name for name in SUMMARY_COLUMNS if name not in places]
		if missing:
			raise ValueError(f'{Path(path).name} has no column {", ".join(missing)} in row 1')
		rows = []
		for line in lines:
			row = {}
			for name, key in SUMMARY_COLUMNS.items():
				row[key] = line[places[name]] if places[name] < len(line) else None
			if row['joint'] is None and row['depth'] is None:
				continue
			rows.append(_clean(row))
		return rows
	finally:
		book.close()


def summarise(
	rows: list[dict], depth_from: float, depth_to: float, other: list[dict] | None = None
) -> dict:
	"""The re-run's Defect Summary *rows* as the model gets them: the row and defect counts; the
	rows between *depth_from* and *depth_to* when that is a range (at most MAX_ROWS, `window_total`
	says when more); and against the analyst's *other* rows, `compare`."""
	found = {'rows': len(rows), 'defects': len(_defects(rows))}
	if depth_to > depth_from:
		inside = []
		for row in rows:
			if row['depth'] is not None and depth_from <= row['depth'] <= depth_to:
				inside.append(row)
		found['window'] = inside[:MAX_ROWS]
		if len(inside) > MAX_ROWS:
			found['window_total'] = len(inside)
	if other is not None:
		found['compare'] = _compare(rows, other)
	return found


def _project_file(path: str) -> tuple[str, list[str]]:
	"""The normalised share path of the file *path* and its parts, when it is inside a DVT project
	folder of this ticket; ValueError when it is not."""
	found = mirror._project_parts(path)
	if found is None or len(found[1]) < 3:
		raise ValueError(mirror.NOT_IN_SCOPE.format(path=path, dvts=mirror._dvts_text()))
	return found


def _cerberus() -> tuple[str, str]:
	"""The prod Cerberus' version and code folder. In a replay, the version of that time, when its
	folder is unpacked here."""
	root = os.environ.get('DSS_CERB_PROD_CODE', '')
	if not root:
		raise ValueError('a re-run needs the prod Cerberus: DSS_CERB_PROD_CODE is not set here')
	version = cerb.prod_version()
	if cutoff.when() is None:
		return version, cerb.prod_code()
	folder = Path(root, version)
	if not (folder / 'cerberus' / '__init__.py').exists():
		raise ValueError(
			f'the prod Cerberus of that time ({version}) is not unpacked on this machine, so a '
			're-run would not be what the analyst ran'
		)
	return version, str(folder)


def _download(
	project: str, config: str, caliper_pass: str, saved_run: str
) -> tuple[list[tuple], int]:
	"""Download the inputs of the config at *config* into the cache: the config, the client info,
	the Bookmarks and the raw calipers its selected run needs. A list of (path relative to
	*project*, cached file), and the bytes downloaded."""
	inputs: list[tuple] = []
	size = 0

	def get(path: str) -> Path:
		nonlocal size
		local, made = mirror.fetch_counted(path)
		size += made
		inputs.append((path[len(project) + 1 :], local))
		return local

	fields = _wanted_fields(_saved_parameters(get(config), saved_run))
	root = _listing(project)
	infos = []
	for name in root:
		if CLIENT_INFO.match(name) and not name.startswith('~$'):
			infos.append(name)
	if not infos:
		raise Unusable(f'no client_info workbook in {project}')
	get(root[min(infos, key=str.lower)])
	for path in _listing(ntpath.join(project, 'Bookmarks'), deep=True).values():
		get(path)
	calipers = _listing(ntpath.join(project, 'DVCaliper_Files'))
	for name in _pick_calipers(list(calipers), fields, caliper_pass):
		get(calipers[name])
	return inputs, size


def _listing(folder: str, deep: bool = False) -> dict[str, str]:
	"""{name: share path} of the files directly in *folder*, or in it and below (the name is then
	its path inside *folder*), by one index search. Files a replay refuses are left out."""
	if deep:
		hits = cerb._search(f'"{folder}\\"', count=MAX_LISTED)
	else:
		hits = cerb._search(f'parent:"{folder}"', count=MAX_LISTED)
	base = cerb._key(folder)
	found = {}
	for hit in hits:
		if hit['type'] != 'file':
			continue
		where = cerb._key(hit['path'])
		if where != base and not (deep and where.startswith(base + '\\')):
			continue
		full = ntpath.join(hit['path'], hit['name'])
		try:
			cerb._inside_index(full)
		except ValueError:
			continue
		found[full[len(folder) + 1 :]] = full
	return found


def _saved_parameters(config: Path, saved_run: str = '') -> dict:
	"""The parameters of the saved run whose time or id starts with *saved_run*; without it,
	of the run Cerberus reloads by default: the newest that succeeded, else the
	newest (cat_config_store.default_uuid_for_basename)."""
	try:
		saved = json.loads(config.read_text(encoding='utf-8-sig'))
		runs = [run for run in saved['runs'] if isinstance(run.get('parameters'), dict)]
	except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
		raise Unusable(
			f'{config.name} is not a CatCall config Cerberus can read: {error}'
		) from error
	if not runs:
		raise Unusable(f'{config.name} holds no saved run')
	if saved_run:
		for run in runs:
			if _names_run(run.get('saved_at'), run.get('run_uuid'), saved_run):
				return run['parameters']
		raise Unusable(f'no saved run in {config.name} starts with {saved_run!r}')
	for run in runs:
		if run.get('succeeded'):
			return run['parameters']
	return runs[0]['parameters']


def _changed_since(project: str, inputs: list[tuple], saved_at) -> list[str]:
	"""The inputs, other than the config, that the index says changed after the saved run of
	*saved_at*: the re-run read them as they are now, not as that run did."""
	try:
		ran = datetime.fromisoformat(str(saved_at))
	except ValueError:
		return []
	changed = []
	for relative, _local in inputs[1:]:
		when = cerb._modified(project + '\\' + relative)
		if when is not None and when > ran:
			changed.append(f'{relative} (changed {when.isoformat(timespec="minutes")})')
	return changed


def _names_run(saved_at, run_uuid, saved_run: str) -> bool:
	"""Whether *saved_run* is the start of a saved run's time or id."""
	return str(saved_at or '').startswith(saved_run) or str(run_uuid or '').startswith(saved_run)


def _saved_runs(config: Path) -> list[dict]:
	"""The newest MAX_SAVED_RUNS saved runs of *config*: time, whether it succeeded, short id."""
	try:
		runs = json.loads(config.read_text(encoding='utf-8-sig'))['runs']
	except (OSError, ValueError, KeyError, TypeError):
		return []
	listed = []
	for run in runs[:MAX_SAVED_RUNS]:
		run_id = str(run.get('run_uuid') or '')[:8]
		listed.append(
			{'saved_at': run.get('saved_at'), 'succeeded': run.get('succeeded'), 'id': run_id}
		)
	return listed


def _wanted_fields(parameters: dict) -> list[str]:
	"""The caliper types a run with these *parameters* loads, as IntegrityRunParameters' flags
	and validators decide (a thickness-only run drops the radial types; no radii, no
	temperature)."""
	flags = {}
	for key, default in DEFAULT_FLAGS.items():
		flags[key] = bool(parameters.get(f'do_process_{key}', default))
	if parameters.get('thickness_only'):
		for key in flags:
			flags[key] = key == 'thickness'
	elif not flags['radii']:
		flags['temperature'] = False
	fields = [key for key, on in flags.items() if on]
	if flags['intensity']:
		fields.append('gain')
	return fields


def _caliper_field(name: str) -> str | None:
	"""The type of the raw caliper file *name*; None for a catproc output or another file
	(job_type_detector.classify_raw_caliper_filename)."""
	lower = name.lower()
	if lower.startswith(PROCESSED):
		return None
	for field, suffixes in CALIPER_SUFFIXES.items():
		for suffix in suffixes:
			if lower.endswith('.' + suffix.lower()):
				if field == 'thickness' and '_radial' in lower:
					return None
				return field
	return None


def _pass_of(name: str, field: str) -> str:
	"""*name* without the ending of its caliper *field*: the pass."""
	lower = name.lower()
	for suffix in CALIPER_SUFFIXES[field]:
		if lower.endswith('.' + suffix.lower()):
			return name[: -len(suffix) - 1]
	return name


def _pick_calipers(names: list[str], fields: list[str], caliper_pass: str) -> list[str]:
	"""The caliper files to load from *names*: one per type of *fields*, from the pass that
	*caliper_pass* starts, and the high-side file next to the radii and thickness. Several
	candidates for one type: the one named MAIN.*, else an error listing the passes."""
	by_field: dict[str, list[str]] = {}
	for name in names:
		field = _caliper_field(name)
		if field in fields and name.lower().startswith(caliper_pass.lower()):
			by_field.setdefault(field, []).append(name)
	lowered = {name.lower(): name for name in names}
	picked = []
	for field in fields:
		candidates = sorted(by_field.get(field, []))
		if not candidates:
			named = f' for the pass {caliper_pass}' if caliper_pass else ''
			raise Unusable(f'no raw {field} caliper in DVCaliper_Files{named}')
		if len(candidates) > 1:
			main = [name for name in candidates if name.upper().startswith(MAIN_PREFIX)]
			if len(main) != 1:
				passes = sorted({_pass_of(name, field) for name in candidates})
				raise Unusable(
					f'several passes have a raw {field} caliper: call again with caliper_pass',
					passes=passes,
				)
			candidates = main
		picked.append(candidates[0])
		if field in ('radii', 'thickness'):
			side = _pass_of(candidates[0], field) + '.' + HIGH_SIDE
			if side.lower() not in lowered:
				raise Unusable(
					f'{side}, which the {field} caliper needs, is not in DVCaliper_Files'
				)
			picked.append(lowered[side.lower()])
	return list(dict.fromkeys(picked))


def _run_linked(
	parts: list[str],
	inputs: list[tuple],
	code: str,
	depth_from: float,
	depth_to: float,
	compare: str,
	saved_run: str = '',
) -> dict:
	"""Hard-link *inputs* into a new work folder, run :func:`run` there while no other re-run
	does, and delete the folder. The answer, or `error` and `traceback` when the run failed."""
	root = Path(cerb._setting('DSS_RERUN_WORK', DEFAULT_WORK_ROOT))
	if mirror._cache_root().resolve() in (root.resolve(), *root.resolve().parents):
		raise Unusable('DSS_RERUN_WORK must not be the project cache or inside it')
	with _one_at_a_time(root):
		folder = root / uuid.uuid4().hex
		try:
			work = folder / parts[1]
			for relative, local in inputs:
				target = work / Path(*relative.split('\\'))
				target.parent.mkdir(parents=True, exist_ok=True)
				try:
					os.link(local, target)
				except OSError as error:
					raise Unusable(
						f'cannot hard-link the cached inputs into {root}: {error}; the work '
						'folder must be on the drive of the project cache'
					) from error
			config = '\\'.join(parts[2:])
			try:
				return run_in(
					'cerb',
					__name__,
					'run',
					timeout=RUN_TIMEOUT_S,
					first_path=code,
					work=str(work),
					config=config,
					code=code,
					depth_from=depth_from,
					depth_to=depth_to,
					compare=compare,
					saved_run=saved_run,
				)
			except subprocess.TimeoutExpired:
				return {
					'error': f'the re-run did not finish within {RUN_TIMEOUT_S // 60} minutes',
					'traceback': '',
				}
			except RuntimeError as error:
				return {
					'error': 'the Cerberus process failed without a result',
					'traceback': _tail(str(error)),
				}
		finally:
			shutil.rmtree(folder, ignore_errors=True)


@contextlib.contextmanager
def _one_at_a_time(root: Path):
	"""Hold `rerun.lock` in *root*, waiting up to LOCK_WAIT_S for another re-run, and treating a
	lock older than RUN_TIMEOUT_S as stale. Each triage runs in its own process."""
	root.mkdir(parents=True, exist_ok=True)
	lock = root / 'rerun.lock'
	began = time.monotonic()
	while True:
		try:
			os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
			break
		except FileExistsError:
			pass
		try:
			if time.time() - lock.stat().st_mtime > RUN_TIMEOUT_S:
				lock.unlink(missing_ok=True)
				continue
		except FileNotFoundError:
			continue
		if time.monotonic() - began > LOCK_WAIT_S:
			raise Unusable(
				f'another re-run held the machine for {LOCK_WAIT_S // 60} minutes: try again later'
			)
		time.sleep(LOCK_POLL_S)
	try:
		yield
	finally:
		lock.unlink(missing_ok=True)


def _clean(row: dict) -> dict:
	"""*row* with numbers rounded to 6 places (None for NaN), a whole joint number as an int,
	text stripped and empty cells None."""
	clean = {}
	for key, value in row.items():
		if isinstance(value, bool) or not isinstance(value, int | float):
			text = '' if value is None else str(value).strip()
			clean[key] = text or None
		elif math.isnan(value):
			clean[key] = None
		elif key == 'joint' and float(value).is_integer():
			clean[key] = int(value)
		else:
			clean[key] = round(float(value), 6)
	return clean


def _defects(rows: list[dict]) -> list[dict]:
	return [row for row in rows if row['type'] == 'Defect']


def _top_wall_loss(rows: list[dict]) -> dict:
	"""The highest max wall loss of the Defect rows of each joint."""
	tops: dict = {}
	for row in _defects(rows):
		loss = row['max_wall_loss_pct']
		if isinstance(loss, float) and (row['joint'] not in tops or loss > tops[row['joint']]):
			tops[row['joint']] = loss
	return tops


def _compare(rerun_rows: list[dict], file_rows: list[dict]) -> dict:
	"""The re-run's rows against the analyst's: the counts, the joints whose top wall loss
	differs, and whether every row outside those joints matches in depth, type, penetration and
	wall loss (feature identifiers are not compared)."""
	rerun_tops, file_tops = _top_wall_loss(rerun_rows), _top_wall_loss(file_rows)
	joints = list(rerun_tops)
	for joint in file_tops:
		if joint not in rerun_tops:
			joints.append(joint)
	differ = [joint for joint in joints if rerun_tops.get(joint) != file_tops.get(joint)]
	skipped = set(differ)
	rest = {}
	for name, rows in (('rerun', rerun_rows), ('file', file_rows)):
		rest[name] = [_signature(row) for row in rows if row['joint'] not in skipped]
	named = []
	for joint in differ[:MAX_DIFFS]:
		named.append({'joint': joint, 'rerun': rerun_tops.get(joint), 'file': file_tops.get(joint)})
	return {
		'rows': {'rerun': len(rerun_rows), 'file': len(file_rows)},
		'differing_joints': len(differ),
		'top_wall_loss_differs': named,
		'others_identical': rest['rerun'] == rest['file'],
	}


def _signature(row: dict) -> tuple:
	"""What :func:`_compare` matches rows on; the feature identifier is left out."""
	keys = ('joint', 'depth', 'type', 'max_penetration', 'max_wall_loss_pct')
	return tuple(row[key] for key in keys)


def _tail(text: str) -> str:
	"""The last TRACEBACK_LINES lines of *text*."""
	return '\n'.join(text.splitlines()[-TRACEBACK_LINES:])


def _inside(project: Path, value: str | Path) -> Path:
	"""The existing local file *value* (relative to *project*), which must resolve inside it."""
	path = Path(value)
	if str(path).startswith(('\\\\', '//')):
		raise ValueError(f'Expected a local path, got {value!r}')
	path = (project / path).resolve(strict=True)
	if not path.is_relative_to(project) or not path.drive or path.drive.startswith('\\'):
		raise ValueError(f'Path must resolve within {project}: {value!r}')
	return path


def _restrict_writes(project: Path) -> None:
	"""Reject, for the rest of this process, every write outside *project*, every write to a
	file with more than one link (the hard-linked inputs) and every file access on a network
	share."""

	def check(value) -> None:
		if value is None or isinstance(value, int):
			return
		path = Path(os.fsdecode(value)).resolve()
		if not path.is_relative_to(project):
			raise PermissionError(f'Write outside the work project: {path}')
		if path.is_file() and path.stat().st_nlink > 1:
			raise PermissionError(f'Write to a hard-linked input: {path}')

	def audit(event: str, values: tuple) -> None:
		if event == 'open':
			name, _mode, flags = values
			if isinstance(name, str | bytes) and Path(os.fsdecode(name)).drive.startswith(chr(92)):
				raise PermissionError('Use local files throughout the CatCall run')
			if flags & WRITE_FLAGS:
				check(name)
		elif event in CHANGING_EVENTS:
			check(values[0])
		elif event == 'os.rename':
			check(values[0])
			check(values[1])
		elif event == 'os.link':
			check(values[1])

	sys.addaudithook(audit)


def _analyse(project: Path, config: Path, code: Path, saved_run: str = ''):
	"""Run the integrity analysis of the saved run in *config* on the work *project* with the
	Cerberus in *code*. The selected run's entry."""
	sys.dont_write_bytecode = True
	os.environ.pop('CERBERUS_OUTPUT_DIR', None)
	_restrict_writes(project)
	scratch = project / '.rerun_temp' / SCENE
	scratch.mkdir(parents=True)
	for name in SCRATCH_VARIABLES:
		os.environ[name] = str(scratch)
	import cerberus
	from cerberus.modules.common.scene_data import SceneData
	from cerberus.modules.common.ticket import DHTicket

	if not Path(cerberus.__file__).resolve().is_relative_to(code.resolve()):
		raise RuntimeError(f'Expected the prod Cerberus from {code}')
	entry = _select_entry(config, saved_run)
	ticket = DHTicket(projdir=str(project), wellinfo=None)
	scene = ticket.create_scene(SCENE)
	data = SceneData(scene_name=scene.scene_name, projdir=scene.projdir)
	scene.get_bm_scene_data(data, pass_name=None)
	scene.get_ci_scene_data(data, ticket.client_info)
	params = _build_params(project, entry, ticket.wellinfo)
	calipers = _build_calipers(project, params)
	analysis = scene.create_analysis_instance(scene_data=data, analysis_type='integrity')
	import pythoncom

	pythoncom.CoInitialize()
	try:
		analysis.run_integrity_analysis(caliper_set=calipers, run_params=params)
	finally:
		pythoncom.CoUninitialize()
	return entry


def _select_entry(config: Path, saved_run: str = ''):
	"""The saved run of *config* whose time or id starts with *saved_run*; without it, the run
	Cerberus reloads by default from the saved config *config*: the newest that
	succeeded, else the newest valid one."""
	from cerberus.modules.integrity.cat_config_store import (
		_basename_from_path,
		_entries_from_file,
		default_uuid_for_basename,
	)

	entries = _entries_from_file(config)
	uuid_ = default_uuid_for_basename(entries, _basename_from_path(config))
	if saved_run:
		named = [item for item in entries if _names_run(item.saved_at, item.run_uuid, saved_run)]
		if not named:
			raise ValueError(f'No saved run in {config.name} starts with {saved_run!r}')
		uuid_ = named[0].run_uuid
	entry = next((candidate for candidate in entries if candidate.run_uuid == uuid_), None)
	if entry is None or not entry.is_valid:
		details = '; '.join(candidate.validation_error or '' for candidate in entries)
		raise ValueError(f'No valid CatCall entry selected in {config.name}. {details}')
	return entry


def _build_params(project: Path, entry, wellinfo: dict):
	"""The entry's IntegrityRunParameters, with the legacy input files found inside the project
	and the depth clip (saved in the entry's depth unit) in metres."""
	from cerberus.modules.utility.unit_conversion import UnitConverter

	values = entry.params.model_dump(mode='python')
	input_files = [values['punch_perfs_bms'], values['punch_breach_bms']]
	for field in SUPPRESSIONS:
		if values[field] is not None:
			input_files.append(values[field]['supp_range_bm'])
	for input_file in input_files:
		if input_file is None:
			continue
		saved = input_file['filepath']
		path = PureWindowsPath(saved)
		parts = [part.casefold() for part in path.parts]
		if project.name.casefold() in parts:
			relative = Path(*path.parts[parts.index(project.name.casefold()) + 1 :])
		elif not path.anchor:
			relative = Path(saved)
		else:
			raise ValueError(f'the saved run reads {saved}, which is outside the project')
		input_file['filepath'] = str(_inside(project, relative))
	converter = UnitConverter(
		client=str(wellinfo.get('customer', 'Default')),
		country=str(wellinfo.get('country', 'US')),
	)
	unit = entry.depth_unit or converter.get_client_units('depth')
	if values['depth_clip'] is not None:
		values['depth_clip'] = tuple(converter.convert_depth(list(values['depth_clip']), unit, 'm'))
	return type(entry.params).model_validate(values)


def _build_calipers(project: Path, params):
	"""The raw calipers in the work project's DVCaliper_Files that the run's flags turn on (one
	candidate each: the download took only those), with the high-side files."""
	from datetime import datetime

	from cerberus.app.views.wi_views.cat_view_constants import CALIPER_TYPE_MAP, RAW_FIELD_TO_ATTR
	from cerberus.modules.common.helpers.job_type_detector import (
		RAW_CALIPER_SUFFIXES,
		classify_raw_caliper_filename,
	)
	from cerberus.modules.common.scene_data import SceneRawCaliperData
	from cerberus.modules.integrity.caliper import CaliperInfo
	from cerberus.modules.utility.timezones import UTC_MINUS_7

	flags = {key: f'do_process_{key}' for key in DEFAULT_FLAGS}
	flags['gain'] = 'do_process_intensity'
	files = [path for path in (project / 'DVCaliper_Files').glob('*.dvcaliper') if path.is_file()]
	selected = {}
	for field, attr in RAW_FIELD_TO_ATTR.items():
		if not getattr(params, flags[field]):
			continue
		matches = [path for path in files if classify_raw_caliper_filename(path.name) == attr]
		if len(matches) != 1:
			names = [path.name for path in matches]
			raise ValueError(f'expected one raw {field} caliper, found {names}')
		selected[field] = matches[0]
	for field, source in (('highside_rad', 'radii'), ('highside_thk', 'thickness')):
		if source not in selected:
			continue
		path = selected[source]
		for suffix in RAW_CALIPER_SUFFIXES[RAW_FIELD_TO_ATTR[source]]:
			if path.name.lower().endswith(suffix.lower()):
				selected[field] = path.with_name(path.name[: -len(suffix)] + HIGH_SIDE)
				break
		if field not in selected:
			raise ValueError(f'Cannot derive {field} from {path.name}')
	if not selected:
		raise ValueError('No calipers selected')
	calipers = {}
	for field, path in selected.items():
		path = _inside(project, path)
		calipers[field] = CaliperInfo(
			caliper_type=CALIPER_TYPE_MAP[field],
			filepath=str(path),
			date_modified=datetime.now(tz=UTC_MINUS_7),
		)
	return SceneRawCaliperData(**calipers)
