"""Local continuity proofs. Only hashes and lengths survive the request."""
from collections import OrderedDict
from dataclasses import asdict, dataclass
import hashlib
import json
import re
import threading

import wire


MAX_CAPTURE = 4 * 1024 * 1024
is_compaction = wire.is_compaction
SSE_BOUNDARY = re.compile(rb'(?:\r\n|\n)(?:\r\n|\n)')
SUMMARY_LABEL = re.compile(r'\s*(?:Summary:\s*)?')
WORKDIR = re.compile(r'^[ \t-]*Primary working directory:[ \t]+([^\r\n]+)', re.M)
CD_PREFIX = re.compile(r'''^cd[ \t]+(?:"([^"$`]+)"|'([^']+)'|([^\s'"$`;&|]+))[ \t]+&&[ \t]+''')


class Conflict(ValueError):
    pass


def digest(text):
    return hashlib.sha256(text.encode()).digest()


@dataclass(frozen=True)
class Summary:
    size: int
    checksum: str
    prefix: str
    tail: tuple
    rules: str = None


@dataclass(frozen=True)
class Window:
    starts: tuple = ()
    last_input: str = ''
    summary: Summary = None
    aliases: tuple = ()


class Sessions:
    def __init__(self, storage=None):
        self.lock = threading.Lock()
        self.windows = OrderedDict()
        self.storage = storage

    def turn(self, key):
        with self.lock:
            previous = self.windows.get(key)
            if previous is None and self.storage and key:
                raw = self.storage.read_continuity(key)
                if raw:
                    try:
                        state = json.loads(raw)
                        summary = Summary(**state['summary']) if state['summary'] else None
                        previous = Window(tuple(state['starts']), state['last_input'], summary,
                                          tuple(dict(state.get('aliases', ())).items()))
                    except (TypeError, KeyError, ValueError):
                        pass
            return Turn(self, key, previous or Window())

    def save(self, key, window):
        with self.lock:
            self.windows[key] = window
            self.windows.move_to_end(key)
            if len(self.windows) > 256:
                self.windows.popitem(last=False)
            if self.storage:
                self.storage.save_continuity(key, json.dumps(asdict(window)))


def compact_body(text):
    text = text.lstrip()
    if not text.startswith('This session is being continued from a previous conversation'):
        return None
    head, marker, body = text.partition('\n\n')
    if not marker or 'ran out of context' not in head:
        return None
    return body.lstrip()


def summary_offsets(body):
    # A quoted reminder can be the first line of the summary itself.
    yield 0
    start = SUMMARY_LABEL.match(body).end()
    if start:
        yield start
    try:
        for end in wire.reminder_ends(body, start):
            yield SUMMARY_LABEL.match(body, end).end()
    except wire.InputError as exc:
        raise Conflict('Incomplete compacted context metadata') from exc


def fingerprint(msg):
    return wire.advance('', msg['role'], msg['content'])


def shell_path(path):
    if re.match(r'^[A-Za-z]:[/\\]', path):
        path = '/' + path[0].lower() + path[2:].replace('\\', '/')
    return path.rstrip('/') or '/'


def working_directory(data):
    systems = [data.get('system') or [], *(m['content'] for m in data['messages'] if m['role'] == 'system')]
    paths = {shell_path(p.strip()) for system in systems for b in wire.blocks(system)
             if b.get('type') == 'text' for p in WORKDIR.findall(b['text'])}
    if len(paths) == 1:
        path = paths.pop()
        if path.startswith('/'):
            return path


def replay_block(block, cwd):
    # Claude Code omits a redundant `cd <cwd> &&` from Bash inputs on replay.
    if (block.get('type') == 'tool_use' and block.get('name') == 'Bash'
            and isinstance(block.get('input'), dict)):
        args = block['input']
        command = args.get('command')
        match = isinstance(command, str) and CD_PREFIX.match(command)
        if match and shell_path(next(p for p in match.groups() if p)) == cwd:
            return {**block, 'input': {**args, 'command': command[match.end():]}}
    return block


class Turn:
    def __init__(self, sessions, key, previous):
        self.sessions, self.key, self.previous = sessions, key, previous
        self.seed = ''
        self.starts = []
        self.compaction = False
        self.tail = ()
        self.wrapper = False
        self.rules = ''
        self.restart = None
        self.cwd = None
        self.aliases = dict(previous.aliases)

    def unwrap(self, data, counting=False):
        if not counting:
            self.cwd = working_directory(data)
        messages = data['messages']
        index = next((i for i, m in enumerate(messages) if m['role'] != 'system'), None)
        if index is None or messages[index]['role'] != 'user':
            return data
        parts = wire.blocks(messages[index]['content'])
        instructions = []
        for offset, part in enumerate(parts):
            if part.get('type') != 'text':
                return data
            text, reminders = wire.leading_reminders(part['text'].replace('\r\n', '\n'))
            for reminder in reminders:
                instructions.extend(wire.local_instructions(reminder))
            if text.strip():
                break
        else:
            return data
        self.rules = wire.advance('', 'user', instructions)
        body = compact_body(text)
        if body is None:
            return data
        proof = self.previous.summary
        if counting:
            body = body[max(summary_offsets(body)):]
            return {**data, 'messages': [*messages[:index], dict(role='user', content=[
                dict(type='text', text=body), *parts[offset + 1:]]), *messages[index + 1:]]}
        if not proof:
            raise Conflict('No matching completed summary for this session and key')
        budget = wire.MAX_BODY
        for start in summary_offsets(body):
            end = start + proof.size
            if end > len(body) or budget < proof.size:
                raise Conflict('No matching completed summary for this session and key')
            if body[end:end + 1] not in ('', '\n'):
                continue
            # Bound total hashing when many look-alike metadata blocks precede a large summary.
            budget -= proof.size
            if digest(body[start:end]).hex() == proof.checksum:
                break
        else:
            raise Conflict('No matching completed summary for this session and key')
        self.seed = proof.prefix
        # A retained assistant/tool suffix must keep the original native session.
        rest = body[end:].lstrip()
        self.wrapper = bool(rest) and offset == len(parts) - 1
        remaining = [dict(type='text', text=rest)] if rest else []
        remaining.extend(parts[offset + 1:])
        if (proof.rules == self.rules and remaining and all(b['type'] == 'text' for b in remaining)):
            remaining = instructions + remaining
            if all(m['role'] == 'system' for m in messages[index + 1:]):
                self.restart = proof.checksum
        replacement = [dict(role='user', content=remaining)] if remaining else []
        return {**data, 'messages': [*messages[:index], *replacement, *messages[index + 1:]]}

    def without_repeated_tail(self, history):
        # Auto-compaction can retain verbatim messages after the summary. Match
        # the entire retained suffix, including tool IDs, before skipping it.
        if self.wrapper and len(history) > 1 and history[1]['role'] == 'assistant':
            tail = tuple(self.previous.summary.tail)
            actual = tuple(fingerprint(m) for m in history[1:1 + len(tail)])
            for n in range(len(actual), 0, -1):
                if actual[:n] == tail[-n:]:
                    return history[n + 1:]
        return history

    def advance(self, prefix, message):
        value = wire.advance(prefix, message['role'], message['content'])
        return self.aliases.get(value, value) if message['role'] == 'assistant' else value

    def prefix(self, messages):
        # Try a dropped prefix only if *all* retained messages up to the previous
        # input hash identically. The VPS still verifies the final assistant turn.
        history = self.without_repeated_tail(messages[:-1])
        self.compaction = is_compaction(messages[-1]['content'])
        if self.compaction:
            self.tail = tuple(fingerprint(m) for m in history[-64:])
        starts = self.previous.starts
        start = len(starts) + 1 - len(history)
        if (len(history) >= 2 and start >= 0 and history[0]['role'] == 'user'
                and history[-1]['role'] == 'assistant' and starts[start] and not self.seed):
            candidate = starts[start]
            for msg in history[:-1]:
                candidate = self.advance(candidate, msg)
            if candidate == self.previous.last_input:
                self.seed = starts[start]
        prefix = self.seed
        for msg in history:
            self.starts.append(prefix)
            prefix = self.advance(prefix, msg)
        self.starts.append(prefix)
        self.last_input = wire.advance(prefix, 'user', messages[-1]['content'])
        return prefix

    def completed(self, stop, text, blocks=()):
        if stop not in ('end_turn', 'tool_use', 'max_tokens', 'stop_sequence', 'refusal'):
            return
        if not self.compaction:
            if self.cwd and stop == 'tool_use' and blocks:
                replay = [replay_block(b, self.cwd) for b in blocks]
                if replay != list(blocks):
                    # Bind both forms to this exact prefix, entire assistant response and tool IDs.
                    alias = wire.advance(self.last_input, 'assistant', replay)
                    self.aliases[alias] = wire.advance(self.last_input, 'assistant', blocks)
            self.sessions.save(self.key, Window(tuple(self.starts[-128:]), self.last_input,
                                                self.previous.summary, tuple(self.aliases.items())[-128:]))
            return
        if stop != 'end_turn':
            return
        body = wire.summary_text(text)
        if body:
            prefix = wire.advance(self.last_input, 'assistant', text)
            proof = Summary(len(body), digest(body).hex(), prefix, self.tail, self.rules)
            self.sessions.save(self.key, Window(tuple(self.starts[-128:]), self.last_input, proof))


class Response:
    """Record a window only after a complete response has reached the client."""
    def __init__(self, turn, streaming):
        self.turn = turn
        self.streaming = streaming
        self.pending = bytearray()
        self.failed = False
        self.started = self.stopped = False
        self.stop = None
        self.text = []
        self.text_size = 0
        self.blocks = [] if turn.cwd and not turn.compaction else None
        self.fragments = []
        self.captured = 0
        self.open_index = None

    def capture(self, event, size):
        self.captured += size
        if self.captured > MAX_CAPTURE:
            self.blocks = None
            self.fragments.clear()
            return
        kind = event['type']
        if kind == 'content_block_start':
            if self.open_index is not None or event['index'] != len(self.blocks):
                raise ValueError('Unexpected content block')
            self.open_index = event['index']
            self.blocks.append(event['content_block'])
        elif self.open_index is None or event['index'] != self.open_index:
            raise ValueError('No matching content block')
        elif kind == 'content_block_delta':
            delta = event['delta']
            if delta['type'] in ('text_delta', 'input_json_delta'):
                text = delta['type'] == 'text_delta'
                if self.blocks[-1]['type'] != ('text' if text else 'tool_use'):
                    raise ValueError('Mismatched delta')
                self.fragments.append(delta['text'] if text else delta['partial_json'])
        elif kind == 'content_block_stop':
            self.open_index = None
            if not self.fragments:
                return
            block = self.blocks[-1]
            value = ''.join(self.fragments)
            self.fragments.clear()
            if block['type'] == 'tool_use':
                block['input'] = json.loads(value)
            elif block['type'] == 'text':
                block['text'] += value

    def event(self, frame):
        data = b'\n'.join(line[5:].removeprefix(b' ') for line in frame.splitlines() if line.startswith(b'data:'))
        if not data:
            return
        event = json.loads(data)
        kind = event['type']
        if kind == 'ping':
            return
        if kind == 'message_start' and not self.started:
            self.started = True
        elif kind == 'error' or not self.started or self.stopped or kind == 'message_start':
            self.failed = True
        elif self.blocks is not None and kind.startswith('content_block_'):
            self.capture(event, len(frame))
        elif kind == 'message_stop':
            if self.blocks is not None and self.open_index is not None:
                self.failed = True
            self.stopped = True
        elif kind == 'message_delta':
            self.stop = event['delta'].get('stop_reason') or self.stop
        elif kind in ('content_block_start', 'content_block_delta') and self.turn.compaction:
            block = event['content_block'] if kind == 'content_block_start' else event['delta']
            if block['type'] in ('text', 'text_delta'):
                text = block['text']
                self.text_size += len(text.encode())
                if self.text_size > MAX_CAPTURE:
                    self.failed = True
                elif text:
                    self.text.append(text)

    def receive(self, chunk):
        if self.failed:
            return
        offset = max(0, len(self.pending) - 3)
        self.pending.extend(chunk)
        try:
            if self.streaming:
                start = 0
                while boundary := SSE_BOUNDARY.search(self.pending, offset):
                    if boundary.start() - start > MAX_CAPTURE:
                        self.failed = True
                        break
                    self.event(self.pending[start:boundary.start()])
                    start = offset = boundary.end()
                del self.pending[:start]
            if len(self.pending) > MAX_CAPTURE:
                self.failed = True
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            self.failed = True
        if self.failed:
            self.pending.clear()
            self.text.clear()

    def finish(self):
        if self.failed:
            return
        try:
            if self.streaming:
                if self.stopped and not self.pending.strip():
                    self.turn.completed(self.stop, ''.join(self.text), self.blocks)
                return
            reply = json.loads(self.pending)
            if reply.get('type', 'message') != 'message' or not isinstance(reply['content'], list):
                return
            text = ''.join(b['text'] for b in reply['content'] if b['type'] == 'text') if self.turn.compaction else ''
            self.turn.completed(reply['stop_reason'], text, reply['content'])
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            return
