#!/usr/bin/env python3
"""Claude Code hook: read the owner's writing references before writing prose to the library.

One script handles three hook events, chosen by ``hook_event_name`` on stdin:

``PostToolUse``  A required note counts as read for this session (and subagent)
                 when ``markdown-library get <ID>`` ran in Bash and printed its
                 frontmatter line ``id: <ID>``, when the Read tool read a Vault
                 file whole (no offset/limit) and showed that line, or when a
                 library MCP ``get_note(s)`` call asked for the ID.  The result
                 must be at least ``min_chars`` long per note, so a ``head`` or
                 a search hit does not count.
``PreToolUse``   A call that writes note bodies is denied, with a short reason
                 telling the model what to read, until every required note has
                 been read in this session.  Writes are: ``markdown-library``
                 ``create``/``import``/``replace``, ``edit``/``publish-article``/
                 ``prepare-work-review`` with ``--apply`` (an ``edit`` whose request
                 only renames is allowed), the library MCP tools ``create_note``/
                 ``replace_note``/``edit_note``, inline Python that writes through
                 ``markdown_library``, and Edit/Write on Markdown inside the Vault.
                 Moves, merges, archiving, navigation, checks, sync, tracker
                 summaries and other programs (such as chatgpt-pipeline, which
                 writes through its own Python process) are never blocked, nor
                 are calls with an explicit ``--vault`` pointing elsewhere.
``SessionStart`` (source ``compact``) and ``PostCompact`` forget the session's
                 reads, because the notes are no longer in context.

The configuration is a private JSON file given with ``--config``::

    {"vault": "/abs/vault",
     "required": [{"label": "我的写作偏好", "id": "<note id>"}, ...],
     "min_chars": 800,
     "read_command": "/abs/.venv/bin/markdown-library --vault /abs/vault get",
     "state_dir": "/tmp/library-write-guard-<uid>"}

Set ``LIBRARY_WRITE_GUARD=off`` in the environment Claude Code starts with to
disable the guard for a whole session (for example an automated batch).  The
hook fails open: a missing config, unreadable state, an event without a session
or unexpected input never blocks a tool call.  It is a reminder for cooperative agents, not a security
boundary.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time

WRITE_ALWAYS = {'create', 'import', 'replace'}
WRITE_WITH_APPLY = {'edit', 'publish-article', 'prepare-work-review'}
MCP_WRITES = ('create_note', 'replace_note', 'edit_note')
MCP_READS = ('get_note', 'get_notes')
FILE_TOOLS = {'Edit', 'Write', 'MultiEdit', 'NotebookEdit'}
SHELLS = {'bash', 'sh', 'zsh', 'dash'}
WRAPPERS = {'env', 'command', 'exec', 'time', 'nice', 'nohup', 'sudo', 'timeout', 'stdbuf'}
WRAPPER_VALUES = {'env': {'-u', '--unset', '-C', '--chdir', '-S'}, 'timeout': {'-s', '--signal', '-k'},
                  'nice': {'-n'}, 'stdbuf': {'-i', '-o', '-e'}, 'sudo': {'-u', '-g', '-C'}}

SEPARATORS = {';', ';;', '&&', '||', '|', '|&', '&', '(', ')', '$', '`'}
_ASSIGN = re.compile(r'(?<![\w$])([A-Za-z_][A-Za-z0-9_]*)=([\'"]?)[^\n;&|]*?markdown-library')
_FUNCTION = re.compile(r'(?<![\w$])([A-Za-z_][A-Za-z0-9_]*)\s*\(\)\s*\{[^}]*?markdown-library')
_HEREDOC_START = re.compile(r'<<-?\s*([\'"]?)([A-Za-z_][A-Za-z0-9_]*)\1')
_ENV_ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=')
# Inline Python that writes through the package (itself against the library rules).  ``str.replace``
# is common in read-only snippets, so ``.replace(`` only counts with the library's expected_hash.
_PY_WRITE = re.compile(r'markdown_library[\s\S]*(?:\.(?:create|import_note)\s*\(|\b(?:edit_note|publish_article)\s*\('
                       r'|\.replace\([^)]*expected_hash)')


def _load_config(path):
    try:
        config = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    required = [item for item in config.get('required', [])
                if isinstance(item, dict) and isinstance(item.get('id'), str) and item['id']]
    if not required:
        return None
    vault = config.get('vault')
    return {'vault': str(Path(vault).resolve()) if isinstance(vault, str) and vault else None,
            'required': required,
            'min_chars': int(config.get('min_chars', 800)),
            'read_command': config.get('read_command') if isinstance(config.get('read_command'), str) else None,
            'state_dir': config.get('state_dir') or f'/tmp/library-write-guard-{os.getuid()}'}


class StateError(Exception):
    """The session's state exists but cannot be read; the guard then stays out of the way."""


def _state_file(config, event):
    session = event.get('session_id')
    if not session:
        return None
    agent = str(event.get('agent_id') or 'main')
    key = hashlib.sha256(f'{session}\0{agent}'.encode()).hexdigest()[:32]
    return Path(config['state_dir']) / f'{key}.json'


@contextlib.contextmanager
def _locked(path):
    """Serialise read-modify-write of one session's state (parallel tool calls, compaction)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path.with_suffix('.lock'), 'a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _read_state(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise StateError(str(error)) from error
    if not isinstance(data, dict):
        raise StateError('state is not an object')
    return data


def _write_state(path, data):
    temporary = path.with_suffix(f'.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    os.replace(temporary, path)


# --- Shell commands -----------------------------------------------------------

def _expand_aliases(command):
    names = {match.group(1) for match in _ASSIGN.finditer(command)}
    names |= {match.group(1) for match in _FUNCTION.finditer(command)}
    for name in names:
        command = re.sub(rf'"?\$(?:\{{{name}\}}|{name}(?![A-Za-z0-9_]))"?', ' markdown-library ', command)
        command = re.sub(rf'(?:^|(?<=[;&|({{`\n]))(\s*){name}(?=\s)', r'\1markdown-library', command, flags=re.M)
    return command


def _lines_with_heredocs(command):
    """(line, [heredoc bodies started on that line]) with continuation lines joined."""
    lines = command.replace('\\\n', ' ').split('\n')
    result, index = [], 0
    while index < len(lines):
        line, bodies = lines[index], []
        index += 1
        for match in _HEREDOC_START.finditer(line):
            body = []
            while index < len(lines) and lines[index].strip() != match.group(2):
                body.append(lines[index])
                index += 1
            index += 1  # the terminator
            bodies.append('\n'.join(body))
        result.append((line, bodies))
    return result


def _segments(line):
    """Simple commands of one shell line as token lists; quotes are respected, operators split."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = '#'
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = line.split()
    segments, current = [], []
    for token in tokens:
        if token in SEPARATORS:
            segments.append(current)
            current = []
        else:
            current.append(token)
    segments.append(current)
    return [segment for segment in segments if segment]


def _library_arguments(tokens):
    """Arguments after the markdown-library program when the segment runs it, else None."""
    index = 0
    while index < len(tokens) and _ENV_ASSIGNMENT.match(tokens[index]):
        index += 1
    while index < len(tokens) and tokens[index].rsplit('/', 1)[-1] in WRAPPERS:
        with_value = WRAPPER_VALUES.get(tokens[index].rsplit('/', 1)[-1], set())
        index += 1
        while index < len(tokens) and (tokens[index].startswith('-') or _ENV_ASSIGNMENT.match(tokens[index])
                                       or re.fullmatch(r'\d+(?:\.\d+)?[smhd]?', tokens[index])):
            index += 2 if tokens[index] in with_value else 1
    if index >= len(tokens):
        return None
    program = tokens[index].rsplit('/', 1)[-1]
    rest = tokens[index + 1:]
    if program == 'uv' and rest[:1] == ['run']:
        rest = [token for token in rest[1:]]
        while rest and rest[0].startswith('-'):
            rest = rest[1:]
        if not rest:
            return None
        program, rest = rest[0].rsplit('/', 1)[-1], rest[1:]
    if program == 'markdown-library':
        return rest
    if re.fullmatch(r'python[0-9.]*', program):
        while rest and rest[0].startswith('-') and rest[0] not in ('-m', '-c'):
            rest = rest[1:]
        if rest[:1] == ['-m'] and len(rest) > 1 and rest[1].split('.')[0] == 'markdown_library':
            return rest[2:]
        if rest[:1] == ['-c'] and len(rest) > 1 and 'markdown_library.cli' in rest[1]:
            return rest[2:]
        if rest and rest[0].endswith('library.py') and 'markdown-library' in rest[0]:
            return rest[1:]
    return None


def _inner_shell(tokens):
    """The command string of ``bash -c '...'`` (and -lc, sh, zsh), else None."""
    for index, token in enumerate(tokens):
        if token.rsplit('/', 1)[-1] in SHELLS:
            for position in range(index + 1, len(tokens) - 1):
                flag = tokens[position]
                if not flag.startswith('-'):
                    break
                if 'c' in flag[1:] and not flag.startswith('--'):
                    return tokens[position + 1]
        elif not (_ENV_ASSIGNMENT.match(token) or token.rsplit('/', 1)[-1] in WRAPPERS):
            return None
    return None


def _request_body(arguments, tokens, heredocs, cwd):
    """The JSON request of an ``edit`` call when it can be seen: a file, a ``<`` file or a heredoc."""
    value = None
    for position, token in enumerate(arguments):
        if token == '--request' and position + 1 < len(arguments):
            value = arguments[position + 1]
        elif token.startswith('--request='):
            value = token.split('=', 1)[1]
    if value is None:
        return None
    if value == '-':
        if heredocs:
            return heredocs[0]
        for position, token in enumerate(tokens):
            if token == '<' and position + 1 < len(tokens):
                value = tokens[position + 1]
                break
            if token.startswith('<') and not token.startswith('<<') and len(token) > 1:
                value = token[1:]
                break
        else:
            return None
    try:
        return (Path(cwd) / value).read_text(encoding='utf-8')
    except (OSError, ValueError):
        return None


def _rename_only(body):
    try:
        request = json.loads(body) if body is not None else None
    except ValueError:
        return False
    return isinstance(request, dict) and not request.get('edits') and isinstance(request.get('rename'), dict)


def library_calls(command, cwd='.', vault=None, depth=0):
    """(subcommand, arguments, tokens, heredocs, cwd) for each markdown-library run in a shell command.

    Calls aimed at another Vault (an explicit ``--vault`` that is not ``vault``) are left out.
    """
    if not isinstance(command, str) or depth > 3:
        return []
    if 'markdown-library' not in command and 'markdown_library' not in command:
        return []
    calls = []
    for line, line_heredocs in _lines_with_heredocs(_expand_aliases(command)):
        pending = list(line_heredocs)
        for tokens in _segments(line):
            heredocs = [pending.pop(0) for token in tokens if token in ('<<', '<<-') and pending]
            if tokens[:1] == ['cd'] and len(tokens) > 1:
                cwd = str(Path(cwd) / os.path.expanduser(tokens[1]))
                continue
            inner = _inner_shell(tokens)
            if inner is not None:
                calls += library_calls(inner, cwd, vault, depth + 1)
                continue
            arguments = _library_arguments(tokens)
            if arguments is None:
                continue
            index, target = 0, None
            while index < len(arguments) and arguments[index].startswith('-'):
                if arguments[index] in ('--help', '-h'):
                    index = len(arguments)
                    break
                if arguments[index] == '--vault' and index + 1 < len(arguments):
                    target = arguments[index + 1]
                    index += 2
                    continue
                if arguments[index].startswith('--vault='):
                    target = arguments[index].split('=', 1)[1]
                index += 1
            if index >= len(arguments):
                continue
            if vault and target and str((Path(cwd) / os.path.expanduser(target)).resolve()) != vault:
                continue
            calls.append((arguments[index], arguments[index + 1:], tokens, heredocs, cwd))
    return calls


def library_writes(command, cwd='.', vault=None):
    """Subcommands of markdown-library in one shell command that would write note bodies."""
    if not isinstance(command, str):
        return []
    found = ['python'] if 'markdown_library' in command and _PY_WRITE.search(command) else []
    for subcommand, arguments, tokens, heredocs, call_cwd in library_calls(command, cwd, vault):
        if '--schema' in arguments or '--help' in arguments or '-h' in arguments:
            continue
        if subcommand in WRITE_ALWAYS:
            found.append(subcommand)
        elif subcommand in WRITE_WITH_APPLY and '--apply' in arguments:
            if subcommand == 'edit' and _rename_only(_request_body(arguments, tokens, heredocs, call_cwd)):
                continue
            found.append(subcommand)
    return found


# --- What counts as reading -------------------------------------------------

def _text(response):
    return response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)


def reads_in(config, tool_name, tool_input, response, cwd='.'):
    """IDs of required notes this tool call returned in full."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    text = _text(response)
    ids = [item['id'] for item in config['required']]
    if tool_name == 'Bash':
        asked = set()
        for subcommand, arguments, *_ in library_calls(tool_input.get('command'), cwd, config['vault']):
            if subcommand == 'get':
                asked |= {note_id for note_id in ids if note_id in arguments}
        shown = [note_id for note_id in ids if note_id in asked and f'id: {note_id}' in text]
    elif tool_name == 'Read':
        if tool_input.get('offset') or tool_input.get('limit') or not config['vault']:
            return []
        try:
            Path(str(tool_input.get('file_path'))).resolve().relative_to(config['vault'])
        except (OSError, ValueError):
            return []
        shown = [note_id for note_id in ids if f'id: {note_id}' in text]
    elif tool_name.startswith('mcp__') and tool_name.rsplit('__', 1)[-1] in MCP_READS:
        asked = _text(tool_input)
        shown = [note_id for note_id in ids if note_id in asked and note_id in text]
    else:
        return []
    # Several notes in one result must all fit: a short excerpt is not the note.
    return shown if shown and len(text) >= config['min_chars'] * len(shown) else []


# --- What counts as writing prose -------------------------------------------

def tool_writes(config, tool_name, tool_input, cwd='.'):
    """A short description of the prose write this tool call would make, or None."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == 'Bash':
        writes = library_writes(tool_input.get('command'), cwd, config['vault'])
        return f"markdown-library {'/'.join(writes)}" if writes else None
    if tool_name.startswith('mcp__'):
        short = tool_name.rsplit('__', 1)[-1]
        if short in MCP_WRITES:
            if short == 'edit_note' and not tool_input.get('edits') and tool_input.get('rename'):
                return None
            return short
        return None
    if tool_name in FILE_TOOLS and config['vault']:
        target = tool_input.get('file_path') or tool_input.get('notebook_path')
        if not isinstance(target, str) or not target.endswith('.md'):
            return None
        try:
            relative = Path(cwd, target).resolve().relative_to(config['vault'])
        except (OSError, ValueError):
            return None
        if relative.parts and relative.parts[0].startswith('.'):
            return None
        return f'{tool_name} {relative}'
    return None


def _deny_reason(config, missing, write):
    read = config['read_command'] or f"markdown-library --vault {config['vault'] or '<vault>'} get"
    lines = [f'写库正文（{write}）前，本会话需要先读完写作参考，这次还缺：']
    for item in missing:
        lines.append(f"- {item.get('label', item['id'])}：{read} {item['id']}")
    lines.append('完整读过后再重试同一操作；按其中的偏好和已确认范文调整正文。移动、归档、导航、检查不受此限制。')
    return '\n'.join(lines)


def handle(config, event, environment=os.environ):
    """Return the hook's stdout JSON (or None) for one event. Never raises on odd input."""
    if environment.get('LIBRARY_WRITE_GUARD', '').lower() in ('off', '0', 'false', 'disabled'):
        return None
    name = event.get('hook_event_name')
    state_path = _state_file(config, event)
    if state_path is None:  # no session to remember reads for
        return None
    cwd = event.get('cwd') if isinstance(event.get('cwd'), str) else '.'
    if name == 'PostToolUse':
        found = reads_in(config, str(event.get('tool_name', '')), event.get('tool_input'),
                         event.get('tool_response'), cwd)
        if found:
            with _locked(state_path):
                try:
                    state = _read_state(state_path)
                except StateError:
                    state = {}
                read = state.setdefault('read', {})
                for note_id in found:
                    read[note_id] = time.time()
                _write_state(state_path, state)
        return None
    if name in ('SessionStart', 'PostCompact'):
        if name == 'PostCompact' or event.get('source') == 'compact':
            with _locked(state_path):
                try:
                    state_path.unlink()
                except FileNotFoundError:
                    pass
        return None
    if name != 'PreToolUse':
        return None
    write = tool_writes(config, str(event.get('tool_name', '')), event.get('tool_input'), cwd)
    if not write:
        return None
    try:
        read = _read_state(state_path).get('read', {})
    except StateError:
        return None
    missing = [item for item in config['required'] if item['id'] not in read]
    if not missing:
        return None
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                   'permissionDecisionReason': _deny_reason(config, missing, write)}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--config', required=True)
    arguments = parser.parse_args(argv)
    try:
        config = _load_config(arguments.config)
        event = json.loads(sys.stdin.read() or '{}')
        if config is None or not isinstance(event, dict):
            return 0
        output = handle(config, event)
    except Exception:  # fail open: a reminder must never break the session
        return 0
    if output is not None:
        print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
