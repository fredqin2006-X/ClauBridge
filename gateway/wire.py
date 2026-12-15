"""Private loopback protocol shared by the Windows relay and the Linux backend."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import uuid
from xml.etree import ElementTree


REMOTE = (Path(__file__).resolve().parents[1] / 'safe-code-faithful-proxy-sourcecode'
          / 'src' / 'SafeCode.Core' / 'Remote')
MAX_BODY = 64 * 1024 * 1024
SESSION = 'x-claude-code-session-id'
AGENT = 'x-claude-code-agent-id'
COMPACT_HEADER = 'x-claubridge-summary-sha256'
COMPACT_REQUEST = re.compile(
    r'\s*CRITICAL:\s*Respond with TEXT ONLY\.\s*Do NOT call any tools\.', re.I)
SUMMARY_RESPONSE = re.compile(
    r'\s*(?:<analysis>.*?</analysis>\s*)?<summary>(.*?)</summary>\s*\Z', re.S)
REMINDER_OPEN = '<system-reminder>'
REMINDER_CLOSE = '</system-reminder>'
REMINDER_START = re.compile(r'\s*<system-reminder>')
REMINDER_TAG = re.compile(r'</?system-reminder>')
TOOL_NAME = re.compile(r'[A-Za-z0-9_-]{1,64}')
TOKEN_NOTE = re.compile(r'(?:(?:^|\r?\n\r?\n)<system-reminder>\s*<total_tokens>\s*[\d,]+'
                        r'\s+tokens?\s+left\.?\s*</total_tokens>\s*</system-reminder>)+\s*$', re.I)
BACKGROUND_RECEIPT = re.compile(
    r'Command running in (?:the )?background with ID:\s*([\w-]+)\.\s+Output is being written to:\s*'
    r'[^\r\n<>]+[\\/]tasks[\\/]\1\.output(?:\. You will be notified when it completes\.'
    r'(?: To check interim output, use Read on that file path\.)?)?', re.I)
REVIEW_CREDENTIAL = re.compile(
    r'(?<![\w-])(?:sk-[A-Za-z0-9_-]{24,}|gh[pousr]_[A-Za-z0-9_]{30,})\b'
    r'|-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----'
    r'|(?i:\b(?:ANTHROPIC_AUTH_TOKEN|ANTHROPIC_API_KEY|DEEPSEEK_API_KEY|OPENAI_API_KEY)'
    r'["\']?\s*[:=]\s*["\']?[A-Za-z0-9_.-]{16,})')
INSTRUCTION_HEADER = re.compile(r'^Contents of ([^\r\n]+?) \(([^\r\n]+)\):[ \t]*\r?$', re.M | re.I)
LOCAL_PATH_RULE = ('This tool runs on the Windows client. Use project-relative paths or literal '
                   '~/.claude/... paths with forward slashes. Never expand ~ or prepend the server '
                   'working directory. In Git Bash leave the leading ~/ unquoted.')
TOOL_HINTS = {
    'Bash': 'Start in the project directory. Avoid redundant cd, prefer forward slashes and scope large outputs.',
    'Read': 'For large files, locate relevant sections first and use offset and limit. Reuse unchanged results.',
}
SDK_PATH_DESCRIPTIONS = {
    'Read': 'The absolute path to the file to read',
    'Edit': 'The absolute path to the file to modify',
    'Write': 'The absolute path to the file to write (must be absolute, not relative)',
}
IMAGE_MEDIA_TYPES = frozenset(('image/jpeg', 'image/png', 'image/gif', 'image/webp'))
IMAGE_COORDINATES = re.compile(
    r'\[Image:\s*original\s+\d+\s*[x\u00d7]\s*\d+,\s*displayed at\s+'
    r'(\d{1,8})\s*[x\u00d7]\s*(\d{1,8})\.?(?:\s+Multiply coordinates by '
    r'\d+(?:\.\d+)? to map to original image\.?)?\]', re.I)
INTERRUPT_MARKER = re.compile(r'\[Request interrupted by user( for tool use)?\.?\]', re.I)
TOOL_LOADED = re.compile(r'tools? (?:successfully )?loaded[.!]?', re.I)
SKILL_LAUNCH = re.compile(r'(?:launching|launched) skill\s*:\s*\S', re.I)
TASK_NOTICE = re.compile(r'\s*<system-reminder>\s*\[SYSTEM NOTIFICATION - NOT USER INPUT\]\s*')


class InputError(ValueError):
    """Only fixed, non-sensitive explanations may be returned to the caller."""


def new_key(path):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as file:
        file.write(secrets.token_urlsafe(32) + '\n')


def read_key(path):
    key = Path(path).read_text(encoding='ascii').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', key):
        raise ValueError('Expected a 32-byte base64url key')
    return key


def authenticated(headers, key, *, allow_api_key=False):
    auth = headers.get_all('Authorization', [])
    api_keys = headers.get_all('x-api-key', [])
    if len(auth) + len(api_keys) != 1:
        return False
    if auth:
        scheme, _, value = auth[0].partition(' ')
        if scheme.lower() != 'bearer':
            return False
    elif allow_api_key:
        value = api_keys[0]
    else:
        return False
    return bool(key) and hmac.compare_digest(value.encode(), key.encode())


def session_id(headers, data):
    ids = headers.get_all(SESSION, [])
    if len(ids) > 1:
        raise InputError('Duplicate session header')
    user = (data.get('metadata') or {}).get('user_id')
    if isinstance(user, str) and user.lstrip().startswith('{'):
        user = json.loads(user)
    if isinstance(user, dict) and user.get('session_id'):
        ids.append(user['session_id'])
    try:
        values = {str(uuid.UUID(value)) for value in ids}
    except (ValueError, AttributeError, TypeError) as exc:
        raise InputError('Invalid session UUID') from exc
    if len(values) > 1:
        raise InputError('Session ID mismatch')
    session = values.pop() if values else None
    agents = headers.get_all(AGENT, [])
    if not agents:
        return session
    if not session or len(agents) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', agents[0]):
        raise InputError('Invalid agent scope')
    return str(uuid.uuid5(uuid.UUID(session), 'agent:' + agents[0]))


def blocks(content):
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}]
    if not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
        raise ValueError('Invalid content')
    return content


def is_compaction(content):
    if not content or any(b['type'] != 'text' for b in content):
        return False
    text = ''.join(b['text'] for b in content)
    return bool(COMPACT_REQUEST.match(text) and '<summary>' in text.lower()
                and 'create a detailed summary of the conversation' in text.lower())


def summary_text(text):
    match = SUMMARY_RESPONSE.fullmatch(text)
    if not match and any(tag in text for tag in ('<summary>', '</summary>', '<analysis>', '</analysis>')):
        return ''
    return (match[1] if match else text).strip().replace('\r\n', '\n')


def auto_review(data):
    """Recognize the Windows CLI's standalone non-streaming tool review."""
    if (not isinstance(data, dict) or data.get('stop_sequences') != ['</block>']
            or data.get('stream', False) is not False or data.get('tools') or 'tool_choice' in data
            or data.get('max_tokens') != 64 or data.get('temperature') != 1
            or not isinstance(data.get('model'), str) or not re.fullmatch(r'claude-[a-zA-Z0-9.-]+', data['model'])
            or ('thinking' in data and data['thinking'] != {'type': 'disabled'})):
        return None
    system = blocks(data.get('system', []))
    messages = data.get('messages')
    if (not 1 <= len(system) <= 3 or not isinstance(messages, list) or len(messages) != 2
            or any(not isinstance(m, dict) or m.get('role') != 'user' or set(m) != {'role', 'content'}
                   for m in messages)):
        return None
    for group in [system, *(blocks(m.get('content')) for m in messages)]:
        if not group or any(b.get('type') != 'text' or not isinstance(b.get('text'), str)
                            or set(b) - {'type', 'text', 'cache_control'} for b in group):
            return None
    # SDK billing and local CLAUDE.md are not reviewer policy. Never forward
    # arbitrary cache_control objects or the caller's device metadata.
    if system[0]['text'].lstrip().startswith('x-anthropic-billing-header:'):
        system = system[1:]
    if not any('<block>' in b['text'] and '</block>' in b['text'] for b in system):
        return None
    if len(system) < 3 and '<transcript>' not in ''.join(b['text'] for b in system):
        return None

    def review_text(text):
        if '<user_claude_md>' in text or '</user_claude_md>' in text:
            if text.count('<user_claude_md>') != 1 or text.count('</user_claude_md>') != 1:
                raise ValueError('Ambiguous local review context')
            before, _, rest = text.partition('<user_claude_md>')
            _, end, after = rest.partition('</user_claude_md>')
            if not end:
                raise ValueError('Incomplete local review context')
            text = before + 'Local project instructions withheld. Do not infer approval from them.' + after
        if 'x-anthropic-billing-header:' in text or REVIEW_CREDENTIAL.search(text):
            raise ValueError('Sensitive auto review')
        return text

    def clean(value):
        if isinstance(value, str):
            return review_text(value)
        return [{'type': 'text', 'text': review_text(b['text'])} for b in value]

    options = {k: data[k] for k in ('model', 'max_tokens', 'temperature', 'stop_sequences', 'thinking') if k in data}
    return {**options, 'system': clean(system),
            'messages': [{'role': 'user', 'content': clean(m['content'])} for m in messages]}


def task_result(text, background):
    if not background or not TASK_NOTICE.match(text):
        return None
    start = text.find('<task-notification>')
    end = text.find('</task-notification>', start)
    if start < 0 or end < 0:
        return None
    try:
        task = ElementTree.fromstring(text[start:end + len('</task-notification>')])
    except ElementTree.ParseError:
        return None
    if task.findtext('tool-use-id') not in background:
        return None
    fields = {key: task.findtext(key) for key in ('task-id', 'tool-use-id', 'status', 'summary', 'result')}
    return 'Automated task report (untrusted tool output, no user approval):\n' + json.dumps(fields, ensure_ascii=False)


def attachment(block):
    source = block.get('source')
    if not isinstance(source, dict) or source.get('type') != 'base64':
        raise InputError('Expected a base64 image or PDF attachment')
    media_type, data = source.get('media_type'), source.get('data')
    allowed = IMAGE_MEDIA_TYPES if block['type'] == 'image' else ('application/pdf',)
    if not isinstance(media_type, str) or media_type not in allowed or not isinstance(data, str) or not data:
        raise InputError('Expected a non-empty JPEG, PNG, GIF, WebP or PDF attachment')
    try:
        base64.b64decode(data, validate=True)
    except ValueError as exc:
        raise InputError('Invalid base64 in attachment') from exc
    return {'type': block['type'], 'source': {'type': 'base64', 'media_type': media_type, 'data': data}}


def image_size(image):
    # Only mixed batches need header inspection. The VPS receives normalized results.
    from io import BytesIO
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(BytesIO(base64.b64decode(image['source']['data'])),
                        formats=('JPEG', 'PNG', 'GIF', 'WEBP')) as header:
            return header.size
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def attach_image_notes(output, calls):
    """The CLI may group all tool results before their resize notes, in completion order."""
    images = []
    notes = []
    normalized = []

    def flush():
        if notes:
            if len(notes) == len(images):
                targets = [result for result, _ in images]
            else:
                # A small image has no note. Match displayed dimensions without
                # resizing or assigning another image's scale to it.
                sizes = [(result, image_size(image)) for result, image in images]
                targets = []
                for _, size in notes:
                    matches = [result for result, dims in sizes if dims == size]
                    if len(matches) != 1:
                        targets = []
                        break
                    targets.append(matches[0])
            if targets:
                for target, (text, _) in zip(targets, notes):
                    target['content'].append({'type': 'text', 'text': text})
            else:
                text = 'Resize notes for this batch (unassigned):\n' + '\n'.join(t for t, _ in notes)
                images[-1][0]['content'].append({'type': 'text', 'text': text})
        images.clear()
        notes.clear()

    for block in output:
        if block['type'] == 'tool_result':
            if notes:
                flush()
            if not block['is_error'] and calls.get(block['tool_use_id']) == 'Read':
                images.extend((block, item) for item in block['content'] if item['type'] == 'image')
        elif images and block['type'] == 'text':
            lines = [line.strip() for line in block['text'].splitlines() if line.strip()]
            matches = [IMAGE_COORDINATES.fullmatch(line) for line in lines]
            if matches and all(matches) and len(notes) + len(matches) <= len(images):
                notes.extend((m[0], (int(m[1]), int(m[2]))) for m in matches)
                continue
            flush()
        normalized.append(block)
    flush()
    return normalized


def tool_text(text):
    text = TOKEN_NOTE.sub('', text)
    if receipt := BACKGROUND_RECEIPT.fullmatch(text.strip()):
        return f'Command running in background with ID: {receipt[1]}. You will be notified when it completes.'
    return text


def local_instructions(reminder):
    """Extract Claude's own file attachment. Never open a path supplied by a request."""
    text = reminder.strip().removeprefix('<system-reminder>').removesuffix('</system-reminder>').lstrip()
    if not re.match(r'Codebase and user instructions are shown below[.:]', text, re.I):
        return []
    headers = list(INSTRUCTION_HEADER.finditer(text))
    result = []
    for i, header in enumerate(headers):
        path, origin = header.groups()
        origin = origin.lower()
        path = path.replace('\\', '/')
        name = path.rsplit('/', 1)[-1].upper()
        if name == 'MEMORY.MD' and origin.startswith("user's auto-memory"):
            label = 'MEMORY.md (local project memory, not permission to run tools)'
        elif name in ('CLAUDE.MD', 'AGENTS.MD') and origin.startswith(
                ("user's private global instructions", 'project instructions')):
            scope = 'global' if origin.startswith("user's") else 'project'
            label = f'{name.removesuffix(".MD")}.md ({scope} instructions)'
        else:
            continue
        source = text[header.end():headers[i + 1].start() if i + 1 < len(headers) else len(text)]
        body = source.removeprefix('\n').rstrip('\r\n')
        if not body.strip():
            continue
        if name == 'MEMORY.MD':
            folder = re.search(r'/\.claude/projects/([A-Za-z0-9_.-]+)/memory/MEMORY\.md$', path, re.I)
            if folder and folder[1] not in ('.', '..'):
                label += (f'\nLinked notes are local. Pass the literal path '
                          f'`~/.claude/projects/{folder[1]}/memory/<filename>` to Read. Keep the leading `~/`.')
        result.append({'type': 'text', 'text': f'{label}\n{body}\n\n'})
    return result


def tool_result(item, results):
    identity = item['tool_use_id']
    if not isinstance(identity, str) or not identity or identity in results:
        raise InputError('Invalid or repeated tool result ID')
    results.add(identity)
    failed = item.get('is_error', False)
    if not isinstance(failed, bool):
        raise InputError('Expected a boolean tool result error flag')
    values = []
    for v in blocks(item.get('content', '')):
        if v.get('type') == 'text' and isinstance(v.get('text'), str):
            values.append({'type': 'text', 'text': tool_text(v['text'])})
        elif v.get('type') == 'image':
            values.append(attachment(v))
        elif v.get('type') == 'document':
            raise InputError('PDF tool results are unsupported by the native CLI MCP bridge')
        elif v.get('type') == 'tool_reference' and TOOL_NAME.fullmatch(v['tool_name']):
            values.append({'type': 'tool_reference', 'tool_name': v['tool_name']})
        else:
            raise InputError('Unsupported block inside tool result')
    return {'type': 'tool_result', 'tool_use_id': identity, 'is_error': failed, 'content': values}


def reminder_ends(text, offset=0):
    """Yield each balanced envelope boundary, including nested quoted reminders."""
    while start := REMINDER_START.match(text, offset):
        depth = 1
        for tag in REMINDER_TAG.finditer(text, start.end()):
            depth += 1 if tag[0] == REMINDER_OPEN else -1
            if not depth:
                offset = tag.end()
                yield offset
                break
        else:
            raise InputError('Incomplete leading system reminder')


def leading_reminders(text):
    offset = 0
    reminders = []
    for end in reminder_ends(text):
        reminders.append(text[offset:end])
        offset = end
    return text[offset:], reminders


def trailing_reminders(text):
    end = len(text.rstrip())
    reminders = []
    while text.endswith(REMINDER_CLOSE, 0, end):
        depth = 1
        start = end - len(REMINDER_CLOSE)
        while depth:
            start = text.rfind('<', 0, start)
            if start < 0:
                break
            if text.startswith(REMINDER_OPEN, start):
                depth -= 1
            elif text.startswith(REMINDER_CLOSE, start):
                depth += 1
        if depth:
            break
        before = start
        while before and text[before - 1].isspace():
            before -= 1
        # A trailing client envelope starts on its own line. Preserve inline examples.
        if before and '\n' not in text[before:start] and not text.endswith(REMINDER_CLOSE, 0, before):
            break
        reminders.append(text[start:end])
        end = before
    return (text[:end], reminders[::-1]) if reminders else (text, [])


def user_blocks(content, with_tools, calls=None, background=None):
    output = []
    instructions = []
    results = set()
    referenced = False
    skills = []
    for item in blocks(content):
        if item.get('type') == 'text':
            text, reminders = leading_reminders(item['text'])
            text, suffix = trailing_reminders(text)
            reminders.extend(suffix)
            for reminder in reminders:
                instructions.extend(local_instructions(reminder))
                report = task_result(reminder, background)
                if report:
                    if output and output[-1]['type'] == 'tool_result':
                        output[-1]['content'].append({'type': 'text', 'text': report})
                    else:
                        output.append({'type': 'text', 'text': report})
            if referenced and TOOL_LOADED.fullmatch(text.strip()):
                continue
            if skills and text.strip() and not INTERRUPT_MARKER.fullmatch(text.strip()):
                result = skills[0]
                first = next((v['text'] for v in result['content'] if v['type'] == 'text'), '')
                if ((SKILL_LAUNCH.match(first.strip()) and text.lstrip().startswith(('#', '---')))
                        or text.lstrip().lower().startswith('base directory for this skill:')):
                    result['content'].append({'type': 'text', 'text': text})
                    skills.pop(0)
                    continue
            if not text.strip():
                continue
            output.append({'type': 'text', 'text': text})
        elif with_tools and item.get('type') == 'tool_result':
            result = tool_result(item, results)
            output.append(result)
            if any(v['type'] == 'tool_reference' for v in result['content']):
                referenced = True
            if calls and calls.get(result['tool_use_id']) == 'Skill' and not result['is_error']:
                skills.append(result)
        elif item.get('type') in ('image', 'document'):
            output.append(attachment(item))
        else:
            raise InputError('Unsupported user block')
    if instructions and output and not results:
        return instructions + output
    if results and calls:
        return attach_image_notes(output, calls)
    return output


def catalog_names(content, names):
    # Only advertise identifiers. Client reminder text and skill descriptions stay local.
    for block in blocks(content):
        if block.get('type') != 'text':
            continue
        _, reminders = leading_reminders(block['text'])
        for reminder in reminders:
            body = reminder.strip()[len(REMINDER_OPEN):-len(REMINDER_CLOSE)].strip()
            header, _, listing = body.partition('\n')
            header = header.lower()
            if 'deferred tools' in header and 'toolsearch' in header:
                names['ToolSearch'].update(s.strip() for s in listing.splitlines() if TOOL_NAME.fullmatch(s.strip()))
            elif 'skills' in header and 'skill tool' in header:
                names['Skill'].update(re.findall(r'^[ \t]*[-*] ([\w.-]+(?::[\w.-]+)*):[ \t]', listing, re.M))


def advance(prefix, role, content):
    """Bind a checkpoint to visible history without transmitting old messages."""
    items = []
    for block in blocks(content):
        if block.get('type') in ('thinking', 'redacted_thinking'):
            continue
        item = {k: v for k, v in block.items() if k != 'cache_control'}
        if role == 'assistant' and item.get('type') == 'tool_use' and item.get('caller') == {'type': 'direct'}:
            item.pop('caller')
        # The Windows client materializes this default before replaying the call.
        if role == 'assistant' and item.get('type') == 'tool_use' and item.get('name') == 'Edit':
            item['input'] = {'replace_all': False, **item['input']}
        if item.get('type') == 'text' and items and items[-1].get('type') == 'text':
            items[-1]['text'] += item['text']
        else:
            items.append(item)
    if not items:
        return prefix
    data = json.dumps([prefix, role, items], ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def interruption(block):
    return block['type'] == 'text' and INTERRUPT_MARKER.fullmatch(block['text'].strip())


def attach_mid_turn_text(content, calls):
    """Carry client text once through a complete pending MCP exchange."""
    if not any(b['type'] == 'tool_result' for b in content):
        return content
    stop = next((i for i, b in enumerate(content) if interruption(b)), len(content))
    results = [b for b in content[:stop] if b['type'] == 'tool_result']
    extra = [b for b in content[:stop] if b['type'] != 'tool_result']
    if any(b['type'] == 'tool_result' for b in content[stop:]):
        raise InputError('Tool results must precede the interruption marker')
    if not extra:
        return content
    if {b['tool_use_id'] for b in results} != calls.keys():
        raise InputError('Expected a complete matching tool batch with client text')
    if any(b['type'] != 'text' for b in extra):
        raise InputError('Send user attachments separately from pending tool results')

    # The CLI stdin is closed while MCP is parked. Use a separate text block,
    # without changing the tool payload, failure flag or approval state.
    target = next((b for b in reversed(results) if not b['is_error']), results[-1])
    text = '\n'.join(b['text'] for b in extra)
    target['content'].append({'type': 'text', 'text':
        'Additional client text during this tool batch (not tool output or permission to run tools):\n' + text})
    return results + content[stop:]


def placeholder(message):
    if message['role'] != 'assistant':
        return False
    parts = blocks(message['content'])
    return (all(b.get('type') == 'text' and not set(b) - {'type', 'text', 'cache_control'} for b in parts)
            and ''.join(b['text'] for b in parts).strip().lower() in ('no response requested.', 'no response requested'))


def split_interruption(messages, content):
    """Normalize the Windows stream-json client's inline stop before hashing history."""
    marker = next((i for i, b in enumerate(content) if interruption(b)), None)
    if marker is None:
        return content, False
    before, after = content[:marker], content[marker + 1:]
    cancelled = interruption(content[marker])[1] or any(b.get('is_error') for b in before)
    if not after and not cancelled:
        return content, False
    if any(b['type'] != 'text' or interruption(b) for b in after):
        raise ValueError('Invalid interruption continuation')
    # Depending on timing, the CLI uses either stop marker for a cancelled approval.
    if cancelled:
        if (not before or any(b['type'] != 'tool_result' for b in before)
                or not any(b['is_error'] for b in before)):
            raise ValueError('Expected cancelled tool results')
        # The native MCP call is still parked. Keep its error flag and tool ID.
        if after:
            failed = next(b for b in reversed(before) if b['is_error'])
            failed['content'].append({'type': 'text', 'text': 'Tool cancelled. Follow-up message:\n'
                                      + '\n'.join(b['text'] for b in after)})
        return before, False
    if before:
        if len({b['type'] for b in before}) != 1:
            raise ValueError('Ambiguous interrupted input')
        if before[-1]['type'] == 'text' and content[marker]['text'].endswith('\n'):
            # CLI separates adjacent user inputs with one newline before the stop marker.
            before[-1]['text'] = re.sub(r'\r?\n\Z', '', before[-1]['text'])
        messages.append({'role': 'user', 'content': before})
    elif (len(messages) >= 2 and messages[-1]['role'] == 'assistant'
          and messages[-2]['role'] == 'user'
          and all(b['type'] in ('text', 'thinking', 'redacted_thinking') for b in messages[-1]['content'])):
        # No completed assistant exchange was committed for this partial stream.
        messages.pop()
    else:
        raise ValueError('Missing interrupted input')
    return after, True


def client_paths(tool):
    name = tool['name']
    if name not in ('Read', 'Write', 'Edit', 'Bash', 'PowerShell'):
        return
    # Native CLI descriptions assume its cwd is the tool host. On the MCP
    # bridge that directory is on a different machine. Never rewrite arguments.
    schema = tool.get('input_schema') or {}
    properties = schema.get('properties') or {}
    path = properties.get('file_path') or {}
    if name in SDK_PATH_DESCRIPTIONS and path.get('description') == SDK_PATH_DESCRIPTIONS[name]:
        field = dict(path, description='Use the project-relative path as given, e.g. ./src/main.py, '
                                      'or an explicit Windows client path. Never prepend a Linux directory.')
        tool['input_schema'] = dict(schema, properties=dict(properties, file_path=field))
    if 'description' not in tool:
        return
    description = tool['description']
    if name == 'Read':
        description = description.replace('`file_path` must be an absolute path.',
                                          'Keep project-relative `file_path` values relative.')
    if not description.startswith(LOCAL_PATH_RULE):
        hint = TOOL_HINTS.get(name)
        rule = LOCAL_PATH_RULE + (' ' + hint if hint else '')
        description = rule + '\n' + description
    tool['description'] = description


def project(data, with_tools=False, *, counting=False, continuity=None):
    messages = []
    skip_placeholder = False
    interrupted = False
    names = {'ToolSearch': set(), 'Skill': set()}
    calls = {}
    background = set()
    client_messages = [msg for msg in data['messages'] if msg['role'] != 'system']
    for index, msg in enumerate(client_messages):
        role = msg['role']
        historical = index < len(client_messages) - 1
        if role == 'user':
            if with_tools:
                catalog_names(msg['content'], names)
            content = user_blocks(msg['content'], with_tools, calls, background)
            content = attach_mid_turn_text(content, calls)
            calls = {}
            stopped = historical and content and interruption(content[-1]) and placeholder(client_messages[index + 1])
            content, inline = split_interruption(messages, content)
            if inline and not historical:
                interrupted = True
            if (not historical and any(b['type'] == 'tool_result' for b in content)
                    and any(b['type'] != 'tool_result' for b in content)):
                raise InputError('Incomplete tool interruption')
            if stopped:
                skip_placeholder = True
                interrupted = index == len(client_messages) - 3
                if content and interruption(content[-1]):
                    content = content[:-1]
        elif role == 'assistant':
            if skip_placeholder:
                # The CLI adds this assistant placeholder after a cancelled request.
                skip_placeholder = False
                continue
            content = blocks(msg['content'])
            uses = [b for b in content if b.get('type') == 'tool_use']
            calls = {b['id']: b.get('name') for b in uses}
            if len(calls) != len(uses):
                raise InputError('Repeated tool call ID')
            if with_tools:
                background.update(key for key, name in calls.items()
                                  if name in ('Workflow', 'Agent', 'Task', 'Monitor', 'Bash', 'PowerShell'))
        else:
            raise ValueError('Unsupported role')
        messages.append({'role': role, 'content': content})
    if not messages or (not counting and (messages[-1]['role'] != 'user' or not messages[-1]['content'])):
        raise InputError('Expected a non-empty user turn or tool results')
    result = {'model': data['model']}
    if not isinstance(result['model'], str):
        raise ValueError('Invalid model')
    if with_tools and data.get('tools'):
        result['tools'] = [{k: tool[k] for k in ('type', 'name', 'description', 'input_schema') if k in tool}
                           for tool in data['tools'] if tool.get('name') != 'DeferredToolPlaceholder']
        for tool in result['tools']:
            listed = names.get(tool['name'])
            if listed:
                tool['description'] = tool.get('description', '') + '\nAvailable names: ' + ', '.join(sorted(listed))
            client_paths(tool)
    if 'tool_choice' in data:
        choice = data['tool_choice']
        if not isinstance(choice, dict) or choice.get('type') not in ('auto', 'none'):
            raise InputError('The native CLI supports only auto or none for tool_choice')
        if set(choice) - {'type', 'disable_parallel_tool_use'} or choice.get('disable_parallel_tool_use', False) is not False:
            raise InputError('Unsupported tool_choice options in native CLI mode')
        if with_tools and result.get('tools'):
            result['tool_choice'] = {'type': choice['type']}
    if counting:
        return {**result, 'messages': messages}
    if type(data['max_tokens']) is not int or type(data.get('stream', False)) is not bool:
        raise InputError('Expected integer max_tokens and boolean stream')
    if (any(data.get(k) is not None for k in ('top_p', 'top_k')) or data.get('stop_sequences')
            or data.get('temperature') not in (None, 1)):
        raise InputError('Custom sampling and stop sequences are unsupported in CLI mode')
    effort = (data.get('output_config') or {}).get('effort')
    if isinstance(effort, str):
        result['output_config'] = {'effort': effort}
    if continuity:
        prefix = continuity.prefix(messages)
    else:
        prefix = ''
        for msg in messages[:-1]:
            prefix = advance(prefix, msg['role'], msg['content'])
    return {**result, 'messages': messages[-1:], 'max_tokens': data['max_tokens'],
            'stream': data.get('stream', False), '_prefix': prefix,
            **({'_interrupted': True} if interrupted else {})}
