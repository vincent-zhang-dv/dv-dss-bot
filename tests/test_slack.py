"""Slack desk: workflow ticket post -> checked triage -> the developers' channel, with a fake Slack
client and a fake Claude."""

import json
import os
import re
import time
from types import SimpleNamespace

import pytest

from dss import code, record, replay, runner, slack
from dss.store import AnswerStore

CHANNEL, DEVELOPERS = slack.CHANNEL, 'CDEVELOPERS'
DM, OWNER = 'DDIRECT', 'UOWNER'
EXAMPLE = json.loads(record.SCHEMA_FILE.with_name('triage_record.example.json').read_text('utf-8'))
IN_ORDER = ('jira_get_issue', 'jira_search', 'code_log_s', 'code_read')


class FakeSlack:
	"""A slack_sdk WebClient stand-in that records calls; methods in *failing* raise."""

	def __init__(self, history=(), replies=()):
		self.calls, self.history, self.replies = [], list(history), list(replies)
		self.failing: set[str] = set()

	def __getattr__(self, method):
		def call(**kwargs):
			self.calls.append((method, kwargs))
			if method in self.failing:
				raise RuntimeError(f'{method} failed')
			if method == 'users_info':
				return {'user': {'profile': {'display_name': kwargs['user'].lower()}}}
			if method == 'conversations_history':
				return {'messages': self.history}
			if method == 'conversations_replies':
				return {'messages': self.replies}
			if method == 'chat_getPermalink':
				return {'permalink': 'https://slack/p1'}
			if method == 'chat_postMessage':  # the first message posted is 900.0
				return {'ok': True, 'ts': f'900.{len(self.sent(method)) - 1}'}
			return {'ok': True}

		call.__name__ = method
		return call

	def sent(self, method):
		calls = []
		for name, kwargs in self.calls:
			if name == method:
				calls.append(kwargs)
		return calls


class FakeClaude:
	"""Answers the example record, after the tool calls of a run that searched past issues."""

	def __init__(self, answer='', error=None):
		self.answer = answer or json.dumps({'triage': EXAMPLE['triage'], 'class': EXAMPLE['class']})
		self.error, self.prompts = error, []

	def __call__(self, prompt, trace=None):
		self.prompts.append(prompt)
		if self.error:
			raise self.error
		if trace is not None:
			lines = []
			for tool in IN_ORDER:
				lines.append(json.dumps({'tool': tool, 'arguments': {}, 'seconds': 0.1}) + '\n')
			trace.write_text(''.join(lines), encoding='utf-8')
		usage = {'input_tokens': 1000, 'output_tokens': 234}
		return {'result': self.answer, 'total_cost_usd': 0.02, 'usage': usage}


@pytest.fixture(autouse=True)
def ticket_facts(monkeypatch):
	"""What the record reads before Claude starts, faked: no Jira, index or telemetry."""

	def read_ahead(key, posted):
		ticket = {**EXAMPLE['dss_ticket'], 'key': key}
		ticket.pop('inputs')
		return ticket, [], []

	monkeypatch.setattr(record, 'read_ahead', read_ahead)
	monkeypatch.setattr(code, 'web_links', lambda text: {})
	for name in ('JIRA_URL', 'CONFLUENCE_URL', 'DSS_SLACK_POST_CHANNEL', 'DSS_SLACK_REVIEWER'):
		monkeypatch.delenv(name, raising=False)


def desk(tmp_path, claude=None, history=()):
	store = AnswerStore(tmp_path / 'answers')
	return slack.SlackDesk(FakeSlack(history), DEVELOPERS, store, ask=claude or FakeClaude())


def ticket(ts='1792523850.5', **extra):
	text = '<@UANA|ana> created DSS-1234\n*Client:* ACME\n*DVT*: 4321\n*Summary*: Plot is wrong'
	event = {'channel': CHANNEL, 'bot_id': 'BWORKFLOW', 'subtype': 'bot_message', 'ts': ts}
	return event | {'text': text, **extra}


def test_a_new_ticket_is_triaged_as_a_record_and_posted_to_the_developers(tmp_path):
	claude = FakeClaude()
	bot = desk(tmp_path, claude)
	bot.on_message(ticket())
	assert 'New ticket DSS-1234, posted 20' in claude.prompts[0]
	assert '`slack_thread("1792523850.5")`' in claude.prompts[0]  # Claude reads the thread
	assert '*Client:* ACME' in claude.prompts[0]  # the workflow's post goes along
	decision, proof = bot.client.sent('chat_postMessage')
	assert decision['channel'] == proof['channel'] == DEVELOPERS  # nothing in the DSS channel
	head = 'DSS-1234 · Input problem: casing ID differs from the tally · proved'
	assert decision['text'] == head  # the first line without its link, for notifications
	block, actions = decision['blocks']
	assert block['type'] == 'markdown'
	# the key links to the DSS post, which Slack shows below; no other link shows a preview
	assert block['text'].startswith(
		'**[DSS-1234](https://slack/p1) · Input problem: casing ID differs from the tally · proved**'
		'\n**Bot Summary:** '
	)
	# the analyst's Slack name, as text: a mention would notify them of the draft
	assert '\n**uana Todos:**\n1. Set the ID' in block['text'] and '<@UANA' not in block['text']
	assert '\n\n_Draft by Claude · 1,234 tokens · ≈ $0.02 · ' in block['text']
	assert block['text'].endswith(' s_')  # the footer ends the text
	# the review page is a button: Slack gives a link in the text its own preview
	button, copy = actions['elements']
	assert button['text']['text'] == "Please review the bot's report"
	assert button['url'] == 'https://claude.ai/artifact/E9iuWzrKfHo6iAxXLhvdwt#DSS-1234'
	assert copy['text']['text'] == 'Edit & copy draft'
	reply = {'ticket': 'DSS-1234', 'reply': EXAMPLE['triage']['reply']}
	assert json.loads(copy['value']) == reply  # the pop-up needs no saved file
	assert decision['unfurl_media'] is False and 'unfurl_links' not in decision
	assert proof['thread_ts'] == '900.0' and proof['blocks'][0]['text'].startswith('**Why:** ')
	assert len(proof['blocks']) == 1  # no button in the thread
	saved = bot.store.get(CHANNEL, '1792523850.5')
	assert saved['ticket'] == 'DSS-1234' and saved['tokens'] == 1234 and saved['problems'] == []
	assert saved['trial'].endswith('.json')


def test_a_record_that_fails_the_check_is_still_posted(tmp_path):
	bot = desk(tmp_path, FakeClaude(answer='I could not finish the triage.'))
	bot.on_message(ticket())
	decision, proof = bot.client.sent('chat_postMessage')
	assert decision['blocks'][0]['text'].startswith(
		'**[DSS-1234](https://slack/p1) · the trial answer failed the'
	)
	assert 'I could not finish the triage.' in proof['blocks'][0]['text']


def test_a_new_ticket_waits_for_the_workflows_screenshot(tmp_path):
	waits: list[float] = []
	claude = FakeClaude()
	bot = slack.SlackDesk(
		FakeSlack(), DEVELOPERS, AnswerStore(tmp_path), ask=claude, sleep=waits.append
	)
	bot.on_message(ticket(ts=f'{time.time() - 1:.6f}'))  # posted a second ago
	(waited,) = waits
	assert slack.TRIAGE_DELAY_S - 5 < waited <= slack.TRIAGE_DELAY_S
	assert len(claude.prompts) == 1
	bot.on_message(ticket(ts=f'{time.time() - slack.TRIAGE_DELAY_S - 1:.6f}'))  # caught up late
	assert len(waits) == 1 and len(claude.prompts) == 2


def test_only_new_workflow_tickets_are_triaged(tmp_path):
	claude = FakeClaude()
	bot = desk(tmp_path, claude)
	bot.on_message(ticket(bot_id=None, user='UANA'))  # a person typing the words
	bot.on_message(ticket(ts='2.0', thread_ts='1.0'))  # the workflow's reply in a thread
	bot.on_message(ticket(channel='COTHER'))
	bot.on_message(ticket())
	bot.on_message(ticket())  # Slack redelivers events
	assert len(claude.prompts) == 1


def test_mentions_become_names_and_slack_failures_fall_back(tmp_path):
	claude = FakeClaude()
	bot = desk(tmp_path, claude)
	bot.on_message(ticket(text='<@UANA> created DSS-1234 <https://acme.test/x|the doc>'))
	assert '@uana created DSS-1234 the doc (https://acme.test/x)' in claude.prompts[0]
	broken = desk(tmp_path / 'broken', claude)
	broken.client.failing = {'users_info', 'chat_getPermalink'}
	broken.on_message(ticket(ts='1792523851.5', text='<@UANA> created DSS-1235'))
	assert '@UANA created DSS-1235' in claude.prompts[1]
	decision, _ = broken.client.sent('chat_postMessage')
	assert '(https://slack.com/archives/C0793LJ1KDM/p17925238515)' in decision['blocks'][0]['text']


def test_catch_up_triages_missed_tickets_oldest_first_and_only_once(tmp_path):
	claude = FakeClaude(error=RuntimeError('claude is down'))
	missed = [  # Slack lists newest first and leaves the channel out
		ticket(ts='3.0', text='<@UANA|ana> created DSS-3'),
		{'ts': '2.0', 'user': 'UANA', 'text': 'thanks!'},
		ticket(ts='1.0', text='<@UANA|ana> created DSS-1'),
	]
	history = []
	for message in missed:
		without_channel = dict(message)
		without_channel.pop('channel', None)
		history.append(without_channel)
	bot = desk(tmp_path, claude, history=history)
	bot.catch_up()  # both fail and save no answer, so they stay due
	bot._seen.clear()  # a restart forgets the events it saw
	claude.error, claude.prompts = None, []
	bot.catch_up()
	asked = [re.findall(r'New ticket (DSS-\d+)', prompt)[0] for prompt in claude.prompts]
	assert asked == ['DSS-1', 'DSS-3']
	bot._seen.clear()
	bot.catch_up()
	assert len(claude.prompts) == 2  # already triaged


def test_a_failed_catch_up_is_logged_and_the_bot_keeps_running(tmp_path, caplog):
	bot = desk(tmp_path)
	bot.client.failing = {'conversations_history'}
	slack._catch_up_logged(bot)
	assert 'catching up on missed DSS tickets failed' in caplog.text


def test_triage_failure_reaches_the_developers(tmp_path):
	bot = desk(tmp_path, FakeClaude(error=RuntimeError('Invalid API key')))
	bot.on_message(ticket())
	(message,) = bot.client.sent('chat_postMessage')
	text = message['blocks'][0]['text']
	assert text.startswith(':warning: Could not triage [DSS-1234](https://slack/p1): Claude is not')
	assert message['channel'] == DEVELOPERS
	assert bot.store.get(CHANNEL, '1792523850.5') is None


def test_analyses_never_go_to_the_dss_channel(tmp_path, monkeypatch):
	store = AnswerStore(tmp_path)
	with pytest.raises(ValueError, match='never go to #data-dev-support'):
		slack.SlackDesk(FakeSlack(), CHANNEL, store)
	with pytest.raises(ValueError, match='never go to #data-dev-support or the watched channel'):
		slack.SlackDesk(FakeSlack(), 'CTEST', store, channel='CTEST')
	bot = desk(tmp_path)
	bot.destination = CHANNEL  # even if it were changed after the start
	with pytest.raises(RuntimeError, match='never go to #data-dev-support'):
		bot._post('x')
	assert bot.client.sent('chat_postMessage') == []
	for name, value in (('DSS_SLACK_BOT_TOKEN', 'xoxb-t'), ('DSS_SLACK_APP_TOKEN', 'xapp-t')):
		monkeypatch.setenv(name, value)
	monkeypatch.setenv('DSS_SLACK_POST_CHANNEL', CHANNEL)
	with pytest.raises(SystemExit, match='is the watched channel; analyses never go there'):
		slack.main()


def test_analyses_go_to_the_post_channel_else_the_reviewers_dm(monkeypatch):
	assert slack.destination() == ''
	monkeypatch.setenv('DSS_SLACK_REVIEWER', 'UREVIEWER')
	assert slack.destination() == 'UREVIEWER'
	monkeypatch.setenv('DSS_SLACK_POST_CHANNEL', DEVELOPERS)
	assert slack.destination() == DEVELOPERS


def test_bot_says_which_settings_to_set(monkeypatch):
	for name in slack.ENV:
		monkeypatch.delenv(name, raising=False)
	expected = (
		'Set DSS_SLACK_BOT_TOKEN, DSS_SLACK_APP_TOKEN, DSS_SLACK_POST_CHANNEL or '
		'DSS_SLACK_REVIEWER first'
	)
	with pytest.raises(SystemExit, match=expected):
		slack.main()


def test_bot_watches_the_test_channel_when_one_is_set(monkeypatch):
	monkeypatch.delenv('DSS_SLACK_CHANNEL', raising=False)
	assert slack.watched_channel() == CHANNEL
	monkeypatch.setenv('DSS_SLACK_CHANNEL', 'CTEST')
	assert slack.watched_channel() == 'CTEST'


def test_store_names_stay_inside_its_folder(tmp_path):
	store = AnswerStore(tmp_path)
	for channel, ts in (('..', '1.0'), (CHANNEL, '../1.0'), (CHANNEL, '1.0\\x')):
		with pytest.raises(ValueError, match='not a Slack channel'):
			store.get(channel, ts)


def test_edit_and_copy_opens_the_draft_in_a_pop_up(tmp_path):
	bot = desk(tmp_path)
	bot.on_message(ticket())
	button = bot.client.sent('chat_postMessage')[0]['blocks'][1]['elements'][1]
	os.remove(bot.store.get(CHANNEL, '1792523850.5')['trial'])  # the click needs no saved file
	bot.open_copy({'trigger_id': 'T1', 'actions': [button]})
	(opened,) = bot.client.sent('views_open')
	assert opened['trigger_id'] == 'T1'
	assert opened['view']['title']['text'] == 'Draft reply · DSS-1234'
	box = opened['view']['blocks'][0]['element']
	assert box['initial_value'] == EXAMPLE['triage']['reply'] and box['multiline']
	assert len(bot.client.sent('chat_postMessage')) == 2  # nothing posted for a copy


def test_a_post_without_a_checked_draft_has_no_copy_button(tmp_path):
	bot = desk(tmp_path, FakeClaude(answer='I could not finish the triage.'))
	bot.on_message(ticket())
	(review,) = bot.client.sent('chat_postMessage')[0]['blocks'][1]['elements']
	assert review['action_id'] == slack.BUTTON_ACTION


@pytest.fixture
def owners(monkeypatch):
	"""OWNER (and one more user) may DM the bot."""
	monkeypatch.setenv(slack.DM_USERS_SETTING, f' {OWNER}, UOTHER ,')


def dm(text, ts='1792600000.1', **extra):
	event = {'type': 'message', 'channel': DM, 'channel_type': 'im', 'user': OWNER, 'ts': ts}
	return event | {'text': text, **extra}


def save_trial(key='DSS-1234', stamp='2026-12-01_10-00-00', **extra):
	saved = {'key': key, 'posted': '2026-11-30_09-00-00', 'post': '*DVT*: 4321'}
	saved |= {'ticket': {'dvt': 1234}, 'dm': 'SAVED DM TEXT', 'thread': 'SAVED THREAD TEXT'}
	record.TRIAL_DIR.mkdir(parents=True, exist_ok=True)
	path = record.TRIAL_DIR / f'{key}_{stamp}.json'
	path.write_text(json.dumps({**saved, **extra}), encoding='utf-8')
	return path


def log_rows():
	return [json.loads(line) for line in slack.DM_LOG.read_text('utf-8').splitlines()]


def text_of(message):
	return message['blocks'][0]['text']


def test_a_dm_from_a_user_outside_the_list_is_refused_and_runs_nothing(tmp_path, owners):
	claude = FakeClaude()
	bot = desk(tmp_path, claude)
	bot.on_dm(dm('triage DSS-1234', user='USTRANGER'))
	(reply,) = bot.client.sent('chat_postMessage')
	assert reply['channel'] == DM and reply['thread_ts'] == '1792600000.1'
	assert text_of(reply) == "DM commands are only for the bot's owners."
	assert claude.prompts == [] and bot.client.sent('conversations_history') == []
	(row,) = log_rows()
	assert row['user'] == 'USTRANGER' and row['kind'] == 'refused' and row['result'] == 'refused'


def test_dms_are_ignored_when_no_user_is_allowed(tmp_path, monkeypatch):
	bot = desk(tmp_path)
	bot.on_dm(dm('help'))
	monkeypatch.setenv(slack.DM_USERS_SETTING, ' , ')
	bot.on_dm(dm('help', ts='1792600000.2'))
	assert bot.client.calls == [] and not slack.DM_LOG.exists()


def test_the_bots_own_dm_messages_edits_and_repeats_are_ignored(tmp_path, owners):
	bot = desk(tmp_path)
	bot.on_dm(dm('help', bot_id='BBOT'))
	bot.on_dm(dm('help', subtype='message_changed'))
	assert bot.client.calls == []
	bot.on_dm(dm('help'))
	bot.on_dm(dm('help'))  # Slack redelivers events
	assert len(bot.client.sent('chat_postMessage')) == 1


def test_help_and_unknown_text_list_the_commands(tmp_path, owners):
	bot = desk(tmp_path)
	bot.on_dm(dm('  HeLp  ', ts='1.1'))
	bot.on_dm(dm('what is the weather', ts='1.2', thread_ts='1.0'))
	bot.on_dm(dm('DSS-1234', ts='1.3'))  # a key without a question
	replies = bot.client.sent('chat_postMessage')
	assert [text_of(reply) for reply in replies] == [slack.DM_HELP] * 3
	assert {reply['channel'] for reply in replies} == {DM}
	assert [reply['thread_ts'] for reply in replies] == ['1.1', '1.0', '1.3']
	assert [row['kind'] for row in log_rows()] == ['help', 'unknown', 'unknown']


def test_commands_are_read_case_insensitively():
	assert slack.parse_dm(' Triage dss-12 ') == ('triage', 'DSS-12', '')
	assert slack.parse_dm('REPLAY DSS-12') == ('replay', 'DSS-12', '')
	assert slack.parse_dm('dss-12 why?') == ('question', 'DSS-12', 'why?')
	assert slack.parse_dm('DSS-12: why\nnot?') == ('question', 'DSS-12', 'why\nnot?')
	assert slack.parse_dm('status') == ('status', '', '')
	assert slack.parse_dm('triage DSS-12 now') == ('unknown', '', '')


def test_status_says_how_the_bot_runs_and_lists_the_last_answers(tmp_path, owners):
	bot = desk(tmp_path)
	for number in range(7):
		bot.store.put(CHANNEL, f'{number + 1}.0', {'ticket': f'DSS-{number}', 'posted': 'then'})
	bot.on_dm(dm('status'))
	(reply,) = bot.client.sent('chat_postMessage')
	text = text_of(reply)
	assert f'started {bot.started:%Y-%m-%d %H:%M} · commit `{bot.commit}`' in text
	assert f'Watching `{CHANNEL}`, analyses to `{DEVELOPERS}`' in text
	lines = [line for line in text.splitlines() if line.startswith('- ')]
	assert len(lines) == slack.RECENT_ANSWERS
	assert slack.trial_status({'trial': str(tmp_path / 'gone.json')}) == 'record not found'
	assert slack.trial_status({'trial': str(save_trial())}) == 'failed the record check'


def test_status_shows_the_trials_status_and_cost(tmp_path, owners):
	bot = desk(tmp_path)
	bot.on_message(ticket())
	bot.on_dm(dm('status'))
	text = text_of(bot.client.sent('chat_postMessage')[-1])
	assert '- DSS-1234 · posted 20' in text and ' · proved · $0.02' in text
	empty = desk(tmp_path / 'empty')
	assert 'No answered tickets yet.' in empty._status()


def test_triage_runs_a_fresh_trial_with_the_whole_thread_and_replies_in_the_dm(tmp_path, owners):
	claude = FakeClaude()
	other = ticket(ts='1792523000.1', text='<@UANA|ana> created DSS-99')
	bot = desk(tmp_path, claude, history=[other, ticket()])
	bot.on_dm(dm('triage dss-1234', thread_ts='1792599999.9'))
	working, decision, proof = bot.client.sent('chat_postMessage')
	assert text_of(working) == 'Working on DSS-1234…'
	assert {working['channel'], decision['channel'], proof['channel']} == {DM}
	assert {working['thread_ts'], decision['thread_ts'], proof['thread_ts']} == {'1792599999.9'}
	assert text_of(decision).startswith('**[DSS-1234](https://slack/p1) · ')
	assert '_DM triage · draft by Claude, for you only · 1,234 tokens' in text_of(decision)
	assert text_of(proof).startswith('**Why:** ')
	assert '`slack_thread("1792523850.5")`' in claude.prompts[0]  # the post's own thread
	assert 'created DSS-1234' in claude.prompts[0] and 'DSS-99' not in claude.prompts[0]
	assert bot.store.recent(10) == []  # not saved as an answer
	assert len(list(record.TRIAL_DIR.glob('DSS-1234_*.json'))) == 1
	(row,) = log_rows()
	assert set(row) == {'time', 'user', 'kind', 'ticket', 'cost_usd', 'result'}
	assert (row['kind'], row['ticket'], row['cost_usd'], row['result']) == (
		'triage',
		'DSS-1234',
		0.02,
		'ok',
	)


def test_triage_without_a_workflow_post_says_so(tmp_path, owners):
	claude = FakeClaude()
	bot = desk(tmp_path, claude)
	bot.on_dm(dm('triage DSS-1234'))
	_, failure = bot.client.sent('chat_postMessage')
	assert text_of(failure).startswith(':warning: DSS-1234: no "created DSS-1234" post')
	assert claude.prompts == []
	assert log_rows()[0]['result'] == 'error: DMError'


def test_a_failed_triage_is_reported_in_the_dm(tmp_path, owners):
	bot = desk(tmp_path, FakeClaude(error=RuntimeError('Invalid API key')), history=[ticket()])
	bot.on_dm(dm('triage DSS-1234'))
	failure = bot.client.sent('chat_postMessage')[-1]
	assert failure['channel'] == DM
	assert 'Claude is not logged in here' in text_of(failure)
	assert log_rows()[0]['cost_usd'] is None


def fake_replay_process(monkeypatch, tmp_path, saved: dict | None, said: str = ''):
	"""`python -m dss replay` faked: it writes *saved* where replay saves, and says *said*."""
	monkeypatch.setattr(replay, 'REPLAY_DIR', tmp_path / 'replay')
	asked = []

	def run(command, **options):
		asked.append(command)
		if saved is not None:
			folder = tmp_path / 'replay' / '2026-12-11'
			folder.mkdir(parents=True, exist_ok=True)
			(folder / 'DSS-1234_2026-12-11_10-00-00.json').write_text(json.dumps(saved))
		return SimpleNamespace(returncode=0, stdout='', stderr=said)

	monkeypatch.setattr(slack.subprocess, 'run', run)
	return asked


def test_replay_runs_as_its_own_process_and_replies_only_in_the_dm(tmp_path, owners, monkeypatch):
	saved = {'key': 'DSS-1234', 'dm': 'REPLAY DM', 'thread': 'REPLAY THREAD', 'cost_usd': 0.5}
	bot = desk(tmp_path)  # it asks git for its commit, which the fake below would catch
	asked = fake_replay_process(monkeypatch, tmp_path, saved)
	bot.on_dm(dm('replay DSS-1234'))
	assert asked[0][1:] == ['-m', 'dss', 'replay', 'DSS-1234', '--go']
	working, first, second = bot.client.sent('chat_postMessage')
	assert text_of(working) == 'Working on DSS-1234…'
	assert [text_of(first), text_of(second)] == ['REPLAY DM', 'REPLAY THREAD']
	assert {message['channel'] for message in (working, first, second)} == {DM}
	assert log_rows()[0]['cost_usd'] == 0.5


def test_a_replay_that_cannot_run_or_stopped_says_why(tmp_path, owners, monkeypatch):
	fake_replay_process(
		monkeypatch, tmp_path, None, said='note: x\nDSS-1234: cannot replay: no Jira'
	)
	bot = desk(tmp_path)
	bot.on_dm(dm('replay DSS-1234'))
	assert 'DSS-1234: cannot replay: no Jira' in text_of(bot.client.sent('chat_postMessage')[-1])
	fake_replay_process(monkeypatch, tmp_path, {'key': 'DSS-1234', 'stopped': 'over budget'})
	bot.on_dm(dm('replay DSS-1234', ts='1792600000.2'))
	assert 'the replay stopped: over budget' in text_of(bot.client.sent('chat_postMessage')[-1])


def test_a_question_goes_to_claude_with_the_record_and_the_dm_thread(tmp_path, owners, monkeypatch):
	save_trial(stamp='2026-11-01_10-00-00', dm='OLD DM TEXT')
	save_trial()
	asked = {}

	def fake_run_reply(prompt, **kwargs):
		asked.update(prompt=prompt, **kwargs)
		return {'result': 'It is the casing ID.', 'total_cost_usd': 0.034}

	monkeypatch.setattr(runner, 'run_reply', fake_run_reply)
	bot = slack.SlackDesk(FakeSlack(), DEVELOPERS, AnswerStore(tmp_path / 'answers'))  # real Claude
	earlier_answer = {'ts': '1.2', 'bot_id': 'BBOT', 'text': 'short'}
	earlier_answer['blocks'] = [{'type': 'markdown', 'text': 'EARLIER ANSWER'}]
	bot.client.replies = [
		{'ts': '1.0', 'user': OWNER, 'text': 'DSS-1234 what failed?'},
		{'ts': '1.1', 'bot_id': 'BBOT', 'text': 'Working on DSS-1234…'},
		earlier_answer,
		{'ts': '2.0', 'user': OWNER, 'text': 'DSS-1234: and the depth?'},
	]
	bot.on_dm(dm('DSS-1234: and the <@UANA> depth?', ts='2.0', thread_ts='1.0'))
	prompt = asked['prompt']
	assert (
		'SAVED DM TEXT' in prompt and 'SAVED THREAD TEXT' in prompt and 'OLD DM TEXT' not in prompt
	)
	assert 'Developer: DSS-1234 what failed?\n\nBot: EARLIER ANSWER' in prompt
	assert 'Working on' not in prompt and 'and the depth?' not in prompt
	assert prompt.endswith('Question: and the @uana depth?')
	assert asked['system'] == slack.DM_ANSWER.read_text(encoding='utf-8')
	assert asked['env'] == {'DSS_TICKET_DVTS': '1234,4321'}
	(replies_call,) = bot.client.sent('conversations_replies')
	assert replies_call['channel'] == DM and replies_call['ts'] == '1.0'
	working, answer = bot.client.sent('chat_postMessage')
	assert text_of(working) == 'Working on DSS-1234…'
	assert text_of(answer) == 'It is the casing ID.\n\n_DM answer · ≈ $0.03_'
	assert answer['channel'] == DM and answer['thread_ts'] == '1.0'
	assert log_rows()[0]['kind'] == 'question' and log_rows()[0]['cost_usd'] == 0.034


def test_an_old_dm_thread_is_cut_to_its_newest_messages(tmp_path, monkeypatch):
	monkeypatch.setattr(slack, 'DM_HISTORY_CHARS', 100)
	bot = desk(tmp_path)
	bot.client.replies = [
		{'ts': '1.0', 'user': OWNER, 'text': 'x' * 40},
		{'ts': '1.1', 'user': OWNER, 'text': 'y' * 40},
		{'ts': '1.2', 'user': OWNER, 'text': 'z' * 20},
	]
	history = bot._dm_history(DM, '1.0', '9.0')
	assert 'x' * 40 not in history and 'y' * 40 in history and 'z' * 20 in history
	assert history.index('y') < history.index('z')  # oldest first
	bot.client.failing = {'conversations_replies'}
	assert bot._dm_history(DM, '1.0', '9.0') == ''


def test_a_question_about_a_ticket_without_a_saved_analysis_suggests_triage(tmp_path, owners):
	claude = FakeClaude()
	bot = desk(tmp_path, claude)
	bot.on_dm(dm('DSS-1234 why?'))
	text = text_of(bot.client.sent('chat_postMessage')[-1])
	assert (
		text == ':warning: DSS-1234: DSS-1234 has no saved analysis. Send `triage DSS-1234` first.'
	)
	assert claude.prompts == []


def test_watched_channel_messages_still_go_to_the_ticket_handler(tmp_path, owners):
	claude = FakeClaude()
	bot = desk(tmp_path, claude)
	bot.on_event(ticket())
	assert len(claude.prompts) == 1 and bot.store.get(CHANNEL, '1792523850.5') is not None
	assert {message['channel'] for message in bot.client.sent('chat_postMessage')} == {DEVELOPERS}
	bot.on_message(ticket(channel=DM, channel_type='im', ts='1792600000.9'))  # never takes DMs
	bot.on_event(dm('help', ts='1792600000.8'))
	assert len(claude.prompts) == 1
	assert bot.client.sent('chat_postMessage')[-1]['channel'] == DM
