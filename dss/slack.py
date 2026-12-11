"""DSS triage bot in Slack #data-dev-support: each new ticket is analysed for the developers.

When a support-request workflow posts "created DSS-…" in the channel, Claude triages the ticket as
a checked record (:func:`dss.record.trial`). The decision is posted to DSS_SLACK_POST_CHANNEL (the
developers' channel), else to the reviewer's DM (DSS_SLACK_REVIEWER), with the proof in a thread
under it. Nothing is ever posted in the watched channel. A post with a draft reply has an "Edit &
copy draft" button: a pop-up with the draft to edit and copy into the DSS thread, where the
developer posts it themselves. The triage starts TRIAGE_DELAY_S after the post, so the thread it
reads (`slack_thread`) holds the workflow's screenshot. The bot runs on the reviewer's PC under
their `claude` login (Socket Mode: no public URL). On start it also triages the tickets of the
last CATCH_UP_S that have no saved answer, because Slack does not resend events missed while the
bot was down.

	set DSS_SLACK_BOT_TOKEN=xoxb-...  DSS_SLACK_APP_TOKEN=xapp-...  DSS_SLACK_POST_CHANNEL=C0...
	python -m dss slack

Slack hands each event to one of an app's open connections, so only one bot may run per app.

Copied from dv-auto-setup-agent `assistant/slack.py` (commit b3f182e), triage part only.
"""

import functools
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from dss import record, runner
from dss.store import AnswerStore
from dss.triage import TIME_FORMAT, explain
from dss.worker import ROOT

CHANNEL = 'C0793LJ1KDM'  # #data-dev-support
TICKET = re.compile(r'created (DSS-\d+)')  # what the support-request workflows post
CREATOR = re.compile(r'<@([A-Z0-9]+)(\|[^>]*)?>\s*created DSS-')  # the analyst who asked
CATCH_UP_S = 24 * 3600  # on start, triage tickets posted this recently that were missed
# The workflow posts the analyst's screenshot within a second of the ticket; waiting longer would
# let the developers' own first answers into the thread the triage reads.
TRIAGE_DELAY_S = 15
SEEN_S = 600  # an event seen this recently is a redelivery; Slack resends unacknowledged events
MARKDOWN_CHARS = 12_000  # Slack's limit for the Markdown block of one message
ENV = ('DSS_SLACK_BOT_TOKEN', 'DSS_SLACK_APP_TOKEN')
LABEL = 'Draft by Claude'  # starts the post's footer, before what the triage cost
REVIEW_PAGE = 'https://claude.ai/artifact/E9iuWzrKfHo6iAxXLhvdwt'  # DSS Bot Review; #<key> opens it
REVIEW_TEXT = "Please review the bot's report"  # a button: a link would get its own preview
BUTTON_ACTION = 'open_link'  # a link button still sends its click to the app
COPY_TEXT = 'Edit & copy draft'
COPY_ACTION = 'edit_copy'
COPY_VIEW = 'copy_draft'  # the pop-up's callback id
MARKDOWN_LINK = re.compile(r'\[([^\]\n]*)\]\([^)\s]*\)')
DM_USERS_SETTING = 'DSS_SLACK_DM_USERS'  # comma-separated Slack user ids allowed to DM the bot
DM_LOG = ROOT / 'out' / 'dm_log.jsonl'  # one line per DM request; no message text
DM_ANSWER = Path(__file__).with_name('dm_answer.md')  # system prompt for a question about a ticket
DM_LABEL = 'DM triage · draft by Claude, for you only'
DM_REFUSAL = "DM commands are only for the bot's owners."
DM_SEARCH_S = 14 * 24 * 3600  # `triage` looks this far back in the watched channel for the post
DM_SEARCH_PAGES = 5  # history pages of 200 messages
DM_HISTORY_CHARS = 8000  # of the DM thread's earlier messages, newest kept, in a question's prompt
RECENT_ANSWERS = 5  # tickets `status` lists
DM_COMMAND = re.compile(r'(triage|replay)\s+(DSS-\d+)', re.IGNORECASE)
DM_QUESTION = re.compile(r'(DSS-\d+)(?::\s*|\s+)(.+)', re.IGNORECASE | re.DOTALL)
DM_HELP = """**DM commands**
- `status`: when the bot started, its commit, its channels and the last answered tickets
- `triage DSS-1234`: a fresh triage now with the ticket's whole Slack thread (shown only here)
- `replay DSS-1234`: the ticket as it stood when posted (shown only here)
- `DSS-1234 <question>`: a question about the ticket's newest saved analysis; follow-ups in the \
same thread keep the earlier messages
- `help`: this list"""
DM_PROMPT = """The developer asks about {key} (posted {posted}, local time).

The newest saved triage of {key}, as sent to the developers:

{dm}

{thread}

{history}Question: {question}"""

log = logging.getLogger(__name__)


class DMError(Exception):
	"""A DM command that cannot run; its message goes to the developer as it is."""


class Names:
	"""Slack markup as plain text, asking Slack for each user's display name once.

	*client* is a slack_sdk WebClient (faked in tests).
	"""

	def __init__(self, client) -> None:
		self.client = client
		self._names: dict[str, str] = {}

	def plain(self, text: str) -> str:
		"""Slack markup to plain text: user/channel mentions to names, links to their URLs."""
		text = re.sub(r'<@([A-Z0-9]+)>', lambda match: '@' + self.name(match[1]), text)
		text = re.sub(r'<#[A-Z0-9]+\|([^>]*)>', r'#\1', text)
		text = re.sub(r'<(https?://[^|>]+)\|([^>]+)>', r'\2 (\1)', text)
		text = re.sub(r'<(https?://[^>]+)>', r'\1', text)
		return text.replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&')

	def name(self, user: str) -> str:
		"""The display name of Slack user *user*, or the id itself when Slack cannot say."""
		if user not in self._names:
			try:
				profile = self.client.users_info(user=user)['user']
				self._names[user] = (
					profile.get('profile', {}).get('display_name')
					or profile.get('real_name')
					or profile.get('name')
					or user
				)
			except Exception:  # noqa: BLE001 - a missing name must not stop the triage
				return user
		return self._names[user]


class SlackDesk:
	"""Workflow posts in, analyses to *destination*: a channel or a member's DM, never the watched
	channel. *client* is a slack_sdk WebClient, *ask* is Claude (None: the record's own, see
	:func:`dss.record.trial`) and *sleep* is :func:`time.sleep` (all faked in tests); Bolt wiring is
	in :func:`build_app`.
	"""

	def __init__(
		self,
		client,
		destination: str,
		store: AnswerStore,
		channel: str = CHANNEL,
		ask=None,
		sleep=time.sleep,
	) -> None:
		if destination in (channel, CHANNEL):
			raise ValueError('analyses never go to #data-dev-support or the watched channel')
		self.client = client
		self.destination = destination
		self.store = store
		self.channel = channel
		self.ask = ask
		self.sleep = sleep
		self.names = Names(client)
		self.started = datetime.now()
		self.commit = git_commit()
		self._seen: dict[str, float] = {}  # event ts -> when it was first seen
		self._lock = threading.Lock()

	def on_message(self, event: dict) -> None:
		"""A new DSS ticket from a support-request workflow: triage it as a checked record and post
		the decision, with the proof in its thread, to the destination."""
		ticket = TICKET.search(event.get('text', ''))
		if not (event.get('bot_id') and ticket and event.get('channel') == self.channel):
			return
		channel, ts, key = event['channel'], event['ts'], ticket[1]
		if event.get('thread_ts', ts) != ts or self._repeat(ts):
			return
		wait = float(ts) + TRIAGE_DELAY_S - time.time()
		if wait > 0:
			self.sleep(wait)
		posted, link, post, analyst = self._context(channel, ts, event['text'])
		try:
			result = record.trial(
				key,
				posted,
				post,
				self.ask,
				thread_ts=ts,
				label=LABEL,
				ticket_link=link,
				analyst=analyst,
			)
		except Exception as error:  # noqa: BLE001 - the developers must hear about every failure
			self._post(f':warning: Could not triage [{key}]({link}): {explain(error)}')
			return
		saved = {'ticket': key, 'posted': posted, 'trial': result['file']}
		for name in ('problems', 'tokens', 'cost_usd', 'seconds', 'turns'):
			saved[name] = result[name]
		self.store.put(channel, ts, saved)
		review = (REVIEW_TEXT, f'{REVIEW_PAGE}#{key}')
		decision = self._post(result['dm'], button=review, copy=(key, draft(result)))
		self._post(result['thread'], thread_ts=decision)

	def _context(self, channel: str, ts: str, text: str) -> tuple[str, str, str, str]:
		"""What a trial of the workflow post *ts* needs: the ticket time, the post's link, the post
		as plain text and the analyst's Slack name ('' when Slack cannot say: the Jira reporter
		stands in)."""
		# Cerberus names telemetry logs by local start time; the triage compares against this
		posted = datetime.fromtimestamp(float(ts)).strftime(TIME_FORMAT)
		link = self._link(channel, ts)  # the headline's key; Slack shows the DSS post below
		analyst = ''
		creator = CREATOR.search(text)
		if creator and self.names.name(creator[1]) != creator[1]:
			analyst = self.names.name(creator[1])  # a name, not a mention, which would notify them
		return posted, link, self.names.plain(text), analyst

	def open_copy(self, body: dict) -> None:
		"""The "Edit & copy draft" click: the draft in a pop-up, to edit and copy; Slack buttons
		cannot write to the clipboard."""
		draft_reply = json.loads(body['actions'][0]['value'])
		how = 'Edit it here, then Ctrl+A and Ctrl+C, and paste it in the DSS thread yourself.'
		view = {
			'type': 'modal',
			'callback_id': COPY_VIEW,
			'title': {'type': 'plain_text', 'text': f'Draft reply · {draft_reply["ticket"]}'},
			'submit': {'type': 'plain_text', 'text': 'Done'},
			'close': {'type': 'plain_text', 'text': 'Cancel'},
			'blocks': [
				{
					'type': 'input',
					'block_id': 'reply',
					'label': {'type': 'plain_text', 'text': 'Reply to the analyst'},
					'element': {
						'type': 'plain_text_input',
						'action_id': 'text',
						'multiline': True,
						'initial_value': draft_reply['reply'],
					},
				},
				{'type': 'context', 'elements': [{'type': 'mrkdwn', 'text': how}]},
			],
		}
		self.client.views_open(trigger_id=body['trigger_id'], view=view)

	def catch_up(self) -> None:
		"""Triage tickets posted while the bot was down; Slack does not resend those events.

		Tickets older than CATCH_UP_S, and tickets already triaged, are left alone. A triage that
		failed saved no answer, so it is tried again.
		"""
		oldest = f'{time.time() - CATCH_UP_S:.6f}'
		history = self.client.conversations_history(channel=self.channel, oldest=oldest, limit=200)
		for event in reversed(history['messages']):  # Slack lists newest first
			if self.store.get(self.channel, event['ts']) is None:
				self.on_message({**event, 'channel': self.channel})

	def on_event(self, event: dict) -> None:
		"""A message event: a DM goes to :meth:`on_dm`, anything else to :meth:`on_message`."""
		if event.get('channel_type') == 'im':
			self.on_dm(event)
		else:
			self.on_message(event)

	def on_dm(self, event: dict) -> None:
		"""A command DMed to the bot by a user of DSS_SLACK_DM_USERS: the reply, and any result, go
		to that DM's thread and nowhere else. See :data:`DM_HELP` for the commands."""
		users = dm_users()
		if event.get('bot_id') or event.get('subtype') or not users:
			return
		channel, ts, user = event['channel'], event['ts'], event.get('user', '')
		if self._repeat(ts):
			return
		thread_ts = event.get('thread_ts', ts)
		if user not in users:
			self._reply(channel, thread_ts, DM_REFUSAL)
			self._log_dm(user, 'refused', '', None, 'refused')
			return
		kind, key, question = parse_dm(self.names.plain(event.get('text', '')))
		cost, outcome = None, 'ok'
		try:
			if kind == 'status':
				self._reply(channel, thread_ts, self._status())
			elif kind in ('help', 'unknown'):
				self._reply(channel, thread_ts, DM_HELP)
			else:
				self._reply(channel, thread_ts, f'Working on {key}…')
				if kind == 'triage':
					cost = self._dm_triage(channel, thread_ts, key)
				elif kind == 'replay':
					cost = self._dm_replay(channel, thread_ts, key)
				else:
					cost = self._dm_question(channel, thread_ts, ts, key, question)
		except Exception as error:  # noqa: BLE001 - the developer must hear about every failure
			outcome = f'error: {type(error).__name__}'
			message = str(error) if isinstance(error, DMError) else explain(error)
			self._reply(channel, thread_ts, f':warning: {key or kind}: {message}')
		self._log_dm(user, kind, key, cost, outcome)

	def _dm_triage(self, channel: str, thread_ts: str, key: str) -> float:
		"""A fresh trial of *key* with its whole Slack thread, replied in the DM thread; its cost.
		Nothing is saved in the answer store or posted to the destination."""
		found = self._find_post(key)
		if found is None:
			days = DM_SEARCH_S // 86400
			raise DMError(f'no "created {key}" post in the last {days} days; try `replay {key}`')
		ts = found['ts']
		posted, link, post, analyst = self._context(self.channel, ts, found['text'])
		result = record.trial(
			key,
			posted,
			post,
			self.ask,
			thread_ts=ts,
			label=DM_LABEL,
			ticket_link=link,
			analyst=analyst,
		)
		self._reply(channel, thread_ts, result['dm'])
		self._reply(channel, thread_ts, result['thread'])
		return result['cost_usd']

	def _dm_replay(self, channel: str, thread_ts: str, key: str) -> float:
		"""A replay of *key* as posted, replied in the DM thread; its cost. It runs as its own
		`python -m dss replay` process: a replay sets its cutoff in the environment, which the
		live triages of this process would otherwise inherit."""
		from dss.replay import REPLAY_DIR  # replay imports this module

		before = set(REPLAY_DIR.glob(f'*/{key}_*.json'))
		done = subprocess.run(
			[sys.executable, '-m', 'dss', 'replay', key, '--go'],
			cwd=ROOT,
			capture_output=True,
			text=True,
			encoding='utf-8',
			errors='replace',
			timeout=runner.TIMEOUT_S,
			check=False,
			env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
		)
		saved = sorted(set(REPLAY_DIR.glob(f'*/{key}_*.json')) - before)
		if not saved:
			said = (done.stderr or done.stdout).strip().splitlines()
			raise DMError(said[-1] if said else 'the replay gave no result')
		result = json.loads(saved[-1].read_text(encoding='utf-8'))
		if 'dm' not in result:
			raise DMError(f'the replay stopped: {result["stopped"]}')
		self._reply(channel, thread_ts, result['dm'])
		self._reply(channel, thread_ts, result['thread'])
		return result['cost_usd']

	def _dm_question(self, channel: str, thread_ts: str, ts: str, key: str, question: str) -> float:
		"""An answer to *question* about the newest saved trial of *key*, replied in the DM thread;
		its cost. The earlier messages of the DM thread go into the prompt."""
		saved = latest_trial(key)
		if saved is None:
			raise DMError(f'{key} has no saved analysis. Send `triage {key}` first.')
		prompt = DM_PROMPT.format(
			key=key,
			posted=saved.get('posted', ''),
			dm=saved['dm'],
			thread=saved['thread'],
			history=self._dm_history(channel, thread_ts, ts),
			question=question,
		)
		ask = self.ask
		if ask is None:
			ticket = {'dvt': None, **(saved.get('ticket') or {})}
			dvts = record.ticket_dvts(ticket, [], saved.get('post') or '')
			ask = functools.partial(
				runner.run_reply,
				system=DM_ANSWER.read_text(encoding='utf-8'),
				env={'DSS_TICKET_DVTS': dvts},
			)
		reply = ask(prompt)
		cost = reply.get('total_cost_usd') or 0.0
		self._reply(channel, thread_ts, f'{reply["result"]}\n\n_DM answer · ≈ ${cost:.2f}_')
		return cost

	def _dm_history(self, channel: str, thread_ts: str, ts: str) -> str:
		"""The DM thread's messages before the question *ts*, oldest first, as a prompt section
		holding at most DM_HISTORY_CHARS characters (the newest are kept); '' when there are none."""
		try:
			page = self.client.conversations_replies(channel=channel, ts=thread_ts, limit=200)
		except Exception:  # the answer does not need the thread
			log.exception('reading the DM thread failed')
			return ''
		lines: list[str] = []
		used = 0
		for message in reversed(page['messages']):
			text = message_text(message)
			if float(message['ts']) >= float(ts) or text.startswith('Working on '):
				continue
			speaker = 'Bot' if message.get('bot_id') else 'Developer'
			line = f'{speaker}: {text}'[:DM_HISTORY_CHARS]
			if used + len(line) > DM_HISTORY_CHARS:
				break
			lines.append(line)
			used += len(line)
		if not lines:
			return ''
		return 'Earlier in this DM thread:\n' + '\n\n'.join(reversed(lines)) + '\n\n'

	def _status(self) -> str:
		"""The bot's health: its start, commit, channels and the last RECENT_ANSWERS answers."""
		lines = [
			f'**DSS bot** · started {self.started:%Y-%m-%d %H:%M} · commit `{self.commit}`',
			f'Watching `{self.channel}`, analyses to `{self.destination}`.',
		]
		answers = self.store.recent(RECENT_ANSWERS)
		if not answers:
			return '\n'.join([*lines, 'No answered tickets yet.'])
		lines.append('Last answered:')
		for answer in answers:
			cost = answer.get('cost_usd')
			shown = '' if cost is None else f' · ${cost:.2f}'
			headline = f'{answer["ticket"]} · posted {answer["posted"]} · {trial_status(answer)}'
			lines.append(f'- {headline}{shown}')
		return '\n'.join(lines)

	def _find_post(self, key: str) -> dict | None:
		"""The workflow's "created <key>" post in the watched channel within DM_SEARCH_S; None when
		there is none."""
		options = {
			'channel': self.channel,
			'oldest': f'{time.time() - DM_SEARCH_S:.6f}',
			'limit': 200,
		}
		for _ in range(DM_SEARCH_PAGES):
			page = self.client.conversations_history(**options)
			for message in page['messages']:
				ticket = TICKET.search(message.get('text', ''))
				in_channel = message.get('thread_ts', message['ts']) == message['ts']
				if message.get('bot_id') and ticket and ticket[1] == key and in_channel:
					return message
			cursor = (page.get('response_metadata') or {}).get('next_cursor')
			if not cursor:
				break
			options['cursor'] = cursor
		return None

	def _reply(self, channel: str, thread_ts: str, text: str) -> str:
		"""*text* (Markdown) in the thread *thread_ts* of the DM *channel*; its ts."""
		return post(self.client, channel, text, thread_ts)

	def _log_dm(self, user: str, kind: str, key: str, cost: float | None, outcome: str) -> None:
		"""One line in DM_LOG: who, which command and ticket, its cost and how it ended."""
		row = {
			'time': datetime.now().isoformat(timespec='seconds'),
			'user': user,
			'kind': kind,
			'ticket': key,
			'cost_usd': cost,
			'result': outcome,
		}
		try:
			with self._lock:
				DM_LOG.parent.mkdir(parents=True, exist_ok=True)
				with DM_LOG.open('a', encoding='utf-8') as file:
					file.write(json.dumps(row) + '\n')
		except OSError:
			log.exception('writing the DM log failed')

	def _repeat(self, ts: str) -> bool:
		"""Whether the event *ts* was already seen within SEEN_S, i.e. Slack sent it again."""
		now = time.monotonic()
		with self._lock:
			recent = {}
			for seen_ts, seen_at in self._seen.items():
				if now - seen_at < SEEN_S:
					recent[seen_ts] = seen_at
			self._seen = recent
			if ts in self._seen:
				return True
			self._seen[ts] = now
		return False

	def _link(self, channel: str, ts: str) -> str:
		try:
			return self.client.chat_getPermalink(channel=channel, message_ts=ts)['permalink']
		except Exception:  # noqa: BLE001 - a link is a convenience
			return f'https://slack.com/archives/{channel}/p{ts.replace(".", "")}'

	def _post(
		self,
		text: str,
		thread_ts: str = '',
		button: tuple[str, str] | None = None,
		copy: tuple[str, str] | None = None,
	) -> str:
		"""*text* (Markdown) to the destination, in the thread *thread_ts* when given; its ts."""
		if self.destination in (self.channel, CHANNEL):  # checked at start too; never post there
			raise RuntimeError('analyses never go to #data-dev-support or the watched channel')
		return post(self.client, self.destination, text, thread_ts, button, copy)


def post(
	client,
	to: str,
	text: str,
	thread_ts: str = '',
	button: tuple[str, str] | None = None,
	copy: tuple[str, str] | None = None,
) -> str:
	"""*text* (Markdown) to the channel or DM *to*, in the thread *thread_ts* when given; its ts.

	Never to #data-dev-support or the watched channel. Slack previews the link to the DSS post and
	no Jira or GitHub link. unfurl_links stays at Slack's default: False hides the DSS post's
	preview too. *button* (label, url) adds a link button under the text; it gets no preview.
	*copy* (ticket, draft reply) adds the "Edit & copy draft" button when the draft is not empty;
	the button carries both, so its pop-up needs no saved file.
	"""
	if to in (watched_channel(), CHANNEL):
		raise RuntimeError('analyses never go to #data-dev-support or the watched channel')
	first = MARKDOWN_LINK.sub(r'\1', text.splitlines()[0]).replace('**', '')
	message = {
		'channel': to,
		'text': first[:300],  # for notifications
		'blocks': [{'type': 'markdown', 'text': text[:MARKDOWN_CHARS]}],
		'unfurl_media': False,
	}
	elements = []
	if button:
		label, url = button
		element = {'type': 'button', 'action_id': BUTTON_ACTION, 'url': url}
		element['text'] = {'type': 'plain_text', 'text': label}
		elements.append(element)
	if copy and copy[1]:
		ticket, reply = copy
		value = json.dumps(
			{'ticket': ticket, 'reply': reply}, ensure_ascii=False
		)  # under 2000 chars
		element = {'type': 'button', 'action_id': COPY_ACTION, 'value': value}
		element['text'] = {'type': 'plain_text', 'text': COPY_TEXT}
		elements.append(element)
	if elements:
		message['blocks'].append({'type': 'actions', 'elements': elements})
	if thread_ts:
		message['thread_ts'] = thread_ts
	return client.chat_postMessage(**message)['ts']


def dm_users() -> set[str]:
	"""The Slack user ids allowed to DM the bot (DSS_SLACK_DM_USERS); empty: DMs are ignored."""
	users = os.environ.get(DM_USERS_SETTING, '').split(',')
	return {user.strip() for user in users if user.strip()}


def parse_dm(text: str) -> tuple[str, str, str]:
	"""A DM's command kind (help, status, triage, replay, question or unknown), its ticket key
	and its question."""
	text = text.strip()
	if text.lower() in ('help', 'status'):
		return text.lower(), '', ''
	command = DM_COMMAND.fullmatch(text)
	if command:
		return command[1].lower(), command[2].upper(), ''
	question = DM_QUESTION.fullmatch(text)
	if question:
		return 'question', question[1].upper(), question[2].strip()
	return 'unknown', '', ''


def message_text(message: dict) -> str:
	"""A Slack message's full text: the Markdown blocks the bot posts hold more than its `text`."""
	blocks = [
		block['text'] for block in message.get('blocks', []) if block.get('type') == 'markdown'
	]
	return '\n'.join(blocks) or message.get('text', '')


def latest_trial(key: str) -> dict | None:
	"""The newest saved trial of *key* in record.TRIAL_DIR; None when there is none."""
	files = sorted(record.TRIAL_DIR.glob(f'{key}_*.json'))
	if not files:
		return None
	return json.loads(files[-1].read_text(encoding='utf-8'))


def trial_status(answer: dict) -> str:
	"""The status of the trial a saved answer points to: proved, ..., or why it has none."""
	try:
		saved = json.loads(Path(answer['trial']).read_text(encoding='utf-8'))
	except (OSError, ValueError, KeyError):
		return 'record not found'
	if saved.get('record') is None or saved.get('problems'):
		return 'failed the record check'
	return saved['record']['triage']['status']


def git_commit() -> str:
	"""The short commit the bot's repo is at, or 'unknown'."""
	try:
		done = subprocess.run(
			['git', 'rev-parse', '--short', 'HEAD'],
			cwd=ROOT,
			capture_output=True,
			encoding='utf-8',
			timeout=10,
			check=False,
		)
	except (OSError, subprocess.TimeoutExpired):
		return 'unknown'
	return done.stdout.strip() or 'unknown'


def draft(result: dict) -> str:
	"""The reply to the analyst in a trial *result*; '' when the record failed its checks or the
	replay stopped."""
	if result.get('problems') or not result.get('record'):
		return ''
	return result['record']['triage'].get('reply') or ''


def watched_channel() -> str:
	"""The channel to watch: DSS_SLACK_CHANNEL (a test channel), else #data-dev-support."""
	return os.environ.get('DSS_SLACK_CHANNEL') or CHANNEL


def destination() -> str:
	"""Where analyses go: DSS_SLACK_POST_CHANNEL (the developers' channel), else the reviewer's
	DM (DSS_SLACK_REVIEWER); empty when neither is set."""
	return os.environ.get('DSS_SLACK_POST_CHANNEL') or os.environ.get('DSS_SLACK_REVIEWER', '')


def build_app(store: AnswerStore, to: str):
	from slack_bolt import App

	app = App(token=os.environ['DSS_SLACK_BOT_TOKEN'])
	desk = SlackDesk(app.client, to, store, watched_channel())
	app.event('message')(lambda event: desk.on_event(event))
	app.action(BUTTON_ACTION)(lambda ack: ack())  # the button only opens its link

	@app.action(COPY_ACTION)
	def open_copy(ack, body):
		ack()
		desk.open_copy(body)

	app.view(COPY_VIEW)(lambda ack: ack())  # Done only closes the pop-up
	return app, desk


def main() -> None:
	from slack_bolt.adapter.socket_mode import SocketModeHandler

	logging.basicConfig(level=logging.INFO)
	missing = []
	for name in ENV:
		if not os.environ.get(name):
			missing.append(name)
	if not destination():
		missing.append('DSS_SLACK_POST_CHANNEL or DSS_SLACK_REVIEWER')
	if missing:
		raise SystemExit(
			f'Set {", ".join(missing)} first: the bot and app tokens of the Slack app, and where '
			'analyses go (a channel id, or your member id: profile > Copy member ID).'
		)
	if destination() in (watched_channel(), CHANNEL):
		raise SystemExit('DSS_SLACK_POST_CHANNEL is the watched channel; analyses never go there')
	log.info('triaging new tickets in %s, analyses to %s', watched_channel(), destination())
	app, desk = build_app(AnswerStore(ROOT / 'out' / 'answers'), destination())
	handler = SocketModeHandler(app, os.environ['DSS_SLACK_APP_TOKEN'])
	handler.connect()
	# live events are handled while the missed tickets are triaged
	threading.Thread(target=_catch_up_logged, args=(desk,), daemon=True).start()
	threading.Event().wait()


def _catch_up_logged(desk: SlackDesk) -> None:
	try:
		desk.catch_up()
	except Exception:  # a failed catch-up must not stop the live bot
		log.exception('catching up on missed DSS tickets failed')
