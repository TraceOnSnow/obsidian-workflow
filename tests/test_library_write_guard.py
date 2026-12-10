"""Claude Code hook that asks for the writing references before prose is written to the library."""
import importlib.util
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PROJECT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT / 'scripts' / 'library-write-guard.py'
spec = importlib.util.spec_from_file_location('library_write_guard', SCRIPT)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

PREF = '11111111-2222-3333-4444-555555555555'
SAMPLES = '66666666-7777-8888-9999-000000000000'
VAULT = Path('/srv/vault')
ML = f'/srv/workflow/.venv/bin/markdown-library --vault {VAULT}'


class WriteGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.vault = VAULT
        self.config_path = root / 'guard.json'
        self.config_path.write_text(json.dumps({
            'vault': str(self.vault), 'min_chars': 200, 'state_dir': str(root / 'state'),
            'required': [{'label': '我的写作偏好', 'id': PREF}, {'label': '写作范文', 'id': SAMPLES}]}))
        self.config = guard._load_config(self.config_path)
        self.env = {}

    def event(self, name, session='s1', **fields):
        return {'hook_event_name': name, 'session_id': session, **fields}

    def pre(self, command=None, *, tool='Bash', tool_input=None, session='s1', **fields):
        tool_input = tool_input if tool_input is not None else {'command': command}
        return guard.handle(self.config, self.event('PreToolUse', session, tool_name=tool, tool_input=tool_input,
                                                    **fields), self.env)

    def read(self, note_id, *, session='s1', tool='Bash', **fields):
        body = f'---\nid: {note_id}\nkind: note\n---\n# 标题\n' + '正文。' * 100
        if tool == 'Bash':
            tool_input = {'command': f'{ML} get {note_id}'}
            response = {'stdout': json.dumps({'id': note_id, 'markdown': body}, ensure_ascii=False), 'stderr': ''}
        elif tool == 'Read':
            tool_input = {'file_path': str(VAULT / '10_个人记录' / 'a.md')}
            response = {'type': 'text', 'file': {'filePath': tool_input['file_path'], 'content': body}}
        else:
            tool_input = {'note_id': note_id}
            response = [{'type': 'text', 'text': json.dumps({'id': note_id, 'markdown': body}, ensure_ascii=False)}]
        guard.handle(self.config, self.event('PostToolUse', session, tool_name=tool, tool_input=tool_input,
                                             tool_response=response, **fields), self.env)

    def assertDenied(self, output, *missing):
        self.assertIsNotNone(output)
        decision = output['hookSpecificOutput']
        self.assertEqual((decision['hookEventName'], decision['permissionDecision']), ('PreToolUse', 'deny'))
        for note_id in missing:
            self.assertIn(note_id, decision['permissionDecisionReason'])

    def test_body_writes_are_blocked_until_both_references_are_read(self):
        command = f'{ML} replace {PREF} /tmp/new.md --expected-hash abc'
        self.assertDenied(self.pre(command), PREF, SAMPLES)
        self.read(PREF)
        output = self.pre(command)
        self.assertDenied(output, SAMPLES)
        self.assertNotIn(PREF, output['hookSpecificOutput']['permissionDecisionReason'])
        self.read(SAMPLES)
        self.assertIsNone(self.pre(command))

    def test_which_library_commands_count_as_prose_writes(self):
        writes = [
            f'{ML} create /tmp/a.md --title 标题',
            f'{ML} import - --title 标题 --source-id x < /tmp/a.md',
            f'cd /srv/workflow && {ML} edit {PREF} --request /tmp/missing.json --apply',
            f'{ML} publish-article --request - --apply < req.json',
            f'{ML} prepare-work-review {PREF} --expected-hash a --apply',
            f'ML="{ML}"; $ML create - --title x <<\'EOF\'\n正文\nEOF',
            'python skills/markdown-library/scripts/library.py --vault /srv/vault create /tmp/a.md --title t',
            '.venv/bin/python -m markdown_library --vault /srv/vault replace ID f --expected-hash h',
            'python -c "from markdown_library import Library; Library(v).create(text, title=t)"',
            f'{ML} \\\n  create /tmp/a.md --title t',
            f"bash -lc '{ML} create /tmp/a.md --title t'",
            f'env -u X timeout 60 {ML} replace ID f --expected-hash h 2>&1 | tail -3',
            f'echo start; ({ML} create a.md --title t)',
            'python -c "import sys;from markdown_library.cli import main;sys.exit(main())" --vault /srv/vault create a.md',
        ]
        for command in writes:
            with self.subTest(command=command):
                self.assertTrue(guard.library_writes(command, vault=str(VAULT)))
        reads_and_organizing = [
            f'{ML} get {PREF}',
            f'{ML} search --query 写作 --limit 20',
            f'{ML} check {PREF}',
            f'{ML} edit {PREF} --request /tmp/r.json',
            f'{ML} publish-article --draft {PREF}',
            f'{ML} publish-article --schema',
            f'{ML} organize --request - --apply --expected-token t',
            f'{ML} move --request /tmp/m.json --apply --expected-token t',
            f'{ML} merge --request /tmp/m.json --apply --expected-token t',
            f'{ML} navigation --scope 00_收件箱 --apply',
            f'{ML} tracker-summary {PREF} --apply',
            f'{ML} cover-source {PREF} --source s.json --apply --expected-token t',
            f'{ML} create --help',
            'cd /srv/chatgpt-pipeline && .venv/bin/chatgpt-pipeline handoff-import --vault /srv/vault',
            'grep -rn markdown-library docs/ | head',
            'python -c "from markdown_library import Library; print(Library(v).get(i)[\'markdown\'].replace(\'a\', \'b\'))"',
            'systemctl --user status markdown-library-http.service',
            f'echo {ML} create a.md --title t',
            f'{ML} --help create',
            '/srv/workflow/.venv/bin/markdown-library --vault /tmp/test-vault create a.md --title t',
            f"python3 -c \"print('markdown-library create; ok')\"",
        ]
        for command in reads_and_organizing:
            with self.subTest(command=command):
                self.assertEqual(guard.library_writes(command, vault=str(VAULT)), [])

    def test_rename_only_edit_is_allowed_but_text_edit_is_not(self):
        rename = Path(self.tmp.name) / 'rename.json'
        rename.write_text(json.dumps({'edits': [], 'rename': {'destination': '10_个人记录/新名字.md'}}))
        text = Path(self.tmp.name) / 'text.json'
        text.write_text(json.dumps({'edits': [{'old': '甲', 'new': '乙', 'count': 1}]}))
        self.assertIsNone(self.pre(f'{ML} edit {PREF} --request {rename} --apply'))
        self.assertDenied(self.pre(f'{ML} edit {PREF} --request {text} --apply'))
        heredoc = (f"{ML} edit {PREF} --request - --apply <<'JSON'\n"
                   + json.dumps({'edits': [], 'rename': {'destination': 'a/b.md'}}) + '\nJSON')
        self.assertIsNone(self.pre(heredoc))
        self.assertIsNone(self.pre(f'{ML} edit {PREF} --request - --apply < {rename}'))
        self.assertIsNone(self.pre(f'cd {self.tmp.name} && {ML} edit {PREF} --request rename.json --apply'))
        self.assertIsNone(self.pre(f'{ML} edit {PREF} --request rename.json --apply', cwd=self.tmp.name))
        # Two heredoc edits in one call: the second one's own request decides.
        self.assertDenied(self.pre(heredoc + '\n' + heredoc.replace(
            json.dumps({'edits': [], 'rename': {'destination': 'a/b.md'}}),
            json.dumps({'edits': [{'old': '甲', 'new': '乙'}]}))))
        heredoc_text = (f"{ML} edit {PREF} --request - --apply <<'JSON'\n"
                        + json.dumps({'edits': [{'old': 'a', 'new': 'b'}]}, ensure_ascii=False) + '\nJSON')
        self.assertDenied(self.pre(heredoc_text))

    def test_mcp_and_direct_file_writes(self):
        self.assertDenied(self.pre(tool='mcp__claude_ai_personal-library__replace_note',
                                   tool_input={'note_id': PREF, 'markdown': 'x', 'expected_hash': 'h'}))
        self.assertDenied(self.pre(tool='mcp__library__create_note', tool_input={'title': 't', 'markdown': 'x'}))
        self.assertIsNone(self.pre(tool='mcp__claude_ai_personal-library__move_note', tool_input={'note_id': PREF}))
        self.assertIsNone(self.pre(tool='mcp__claude_ai_personal-library__get_note', tool_input={'note_id': PREF}))
        note = VAULT / '00_收件箱' / 'a.md'
        self.assertDenied(self.pre(tool='Write', tool_input={'file_path': str(note), 'content': 'x'}))
        self.assertDenied(self.pre(tool='Edit', tool_input={'file_path': str(note), 'old_string': 'a',
                                                            'new_string': 'b'}))
        for outside in (VAULT / '.markdown-library' / 'state.md', VAULT / 'config' / 'rules.json',
                        Path(self.tmp.name) / 'elsewhere.md'):
            self.assertIsNone(self.pre(tool='Write', tool_input={'file_path': str(outside), 'content': 'x'}))

    def test_reads_are_recognised_from_any_tool_and_must_be_the_note_itself(self):
        command = f'{ML} create /tmp/a.md --title t'
        frontmatter = f'a.md:id: {PREF}\nb.md:id: {SAMPLES}\n' + 'c.md: 随笔\n' * 100
        for tool, tool_input, stdout in (
                # A search hit lists the id but is not the note.
                ('Bash', {'command': f'{ML} search --query 写作'}, json.dumps([{'id': PREF, 'summary': f'id: {PREF}' + '写' * 300}])),
                # Grep over the Vault shows both frontmatter lines and plenty of other text.
                ('Grep', {'pattern': 'id:'}, frontmatter),
                ('Bash', {'command': f'grep -rn "id:" {VAULT}'}, frontmatter),
                # Too short to be the note (for example `| head -3`).
                ('Bash', {'command': f'{ML} get {PREF} | head -3'}, f'---\nid: {PREF}\n'),
                # A partial Read.
                ('Read', {'file_path': str(VAULT / 'a.md'), 'limit': 5}, frontmatter)):
            guard.handle(self.config, self.event('PostToolUse', tool_name=tool, tool_input=tool_input,
                                                 tool_response={'stdout': stdout}), self.env)
        self.assertDenied(self.pre(command), PREF, SAMPLES)
        # The Read tool and an MCP get_note both return the file text.
        self.read(PREF, tool='Read')
        self.read(SAMPLES, tool='mcp__claude_ai_personal-library__get_note')
        self.assertIsNone(self.pre(command))

    def test_sessions_and_subagents_are_kept_apart_and_compaction_forgets(self):
        command = f'{ML} create /tmp/a.md --title t'
        self.read(PREF)
        self.read(SAMPLES)
        self.assertIsNone(self.pre(command))
        self.assertDenied(self.pre(command, session='other'))
        self.assertDenied(self.pre(command, agent_id='agent-1'))
        guard.handle(self.config, self.event('SessionStart', source='resume'), self.env)
        self.assertIsNone(self.pre(command))
        guard.handle(self.config, self.event('SessionStart', source='compact'), self.env)
        self.assertDenied(self.pre(command))
        self.read(PREF)
        self.read(SAMPLES)
        guard.handle(self.config, self.event('PostCompact', trigger='auto'), self.env)
        self.assertDenied(self.pre(command))

    def test_unreadable_state_and_missing_session_fail_open(self):
        command = f'{ML} create /tmp/a.md --title t'
        self.assertIsNone(guard.handle(self.config, {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash',
                                                     'tool_input': {'command': command}}, self.env))
        state = guard._state_file(self.config, self.event('PreToolUse'))
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text('{')
        self.assertIsNone(self.pre(command))
        self.read(PREF)  # a broken state file is replaced by a fresh one
        self.assertDenied(self.pre(command), SAMPLES)

    def test_environment_switch_disables_the_guard(self):
        self.env = {'LIBRARY_WRITE_GUARD': 'off'}
        self.assertIsNone(self.pre(f'{ML} create /tmp/a.md --title t'))

    def test_script_fails_open_and_prints_hook_json(self):
        def run(stdin, config=self.config_path):
            return subprocess.run([sys.executable, str(SCRIPT), '--config', str(config)], input=stdin,
                                  capture_output=True, text=True, timeout=30)
        event = json.dumps(self.event('PreToolUse', tool_name='Bash',
                                      tool_input={'command': f'{ML} create /tmp/a.md --title t'}))
        denied = run(event)
        self.assertEqual(denied.returncode, 0)
        self.assertEqual(json.loads(denied.stdout)['hookSpecificOutput']['permissionDecision'], 'deny')
        for stdin, config in ((event, Path(self.tmp.name) / 'missing.json'), ('not json', self.config_path),
                              ('[]', self.config_path)):
            result = run(stdin, config)
            self.assertEqual((result.returncode, result.stdout), (0, ''))
        with mock.patch.object(guard, 'handle', side_effect=RuntimeError('boom')), \
                mock.patch.object(sys, 'stdin', io.StringIO(event)), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(guard.main(['--config', str(self.config_path)]), 0)
        self.assertEqual(out.getvalue(), '')


if __name__ == '__main__':
    unittest.main()
