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
PROJECT_AGENTS = '_project_agents'
REMINDER = re.compile(r'\s*<system-reminder>.*?</system-reminder>', re.S)
TOOL_NAME = re.compile(r'[A-Za-z0-9_-]{1,64}')
TOKEN_NOTE = re.compile(r'(?:(?:^|\r?\n\r?\n)<system-reminder>\s*<total_tokens>\d+ tokens left'
                        r'</total_tokens>\s*</system-reminder>)+\s*$')
BACKGROUND_RECEIPT = re.compile(
    r'Command running in background with ID: ([\w-]+)\. Output is being written to: '
    r'[^\r\n<>]+[\\/]tasks[\\/]\1\.output(?:\. You will be notified when it completes\.'
    r'(?: To check interim output, use Read on that file path\.)?)?')
PRIVATE_KEY = re.compile(r'(?<![\w-])(?:sk-[A-Za-z0-9_-]{24,}|gh[pousr]_[A-Za-z0-9_]{30,})\b'
                         r'|-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----'
                         r'|(?i:\b(?:ANTHROPIC_AUTH_TOKEN|ANTHROPIC_API_KEY|DEEPSEEK_API_KEY|OPENAI_API_KEY)'
                         r'["\']?\s*[:=]\s*["\']?[A-Za-z0-9_.-]{16,})')
INSTRUCTION_HEADER = re.compile(r'^Contents of ([^\r\n]+?) \(([^\r\n]+)\):[ \t]*\r?$', re.M)
PRIVATE_SETTING = re.compile(
    r'(?i)(?:password|passwd|secret|token|api[ _-]?key|auth(?:orization)?|密码|密钥|凭据)'
    r'["\']?\s*[:=：]\s*\S|://[^/\s:@]+:[^/\s@]+@|(?:^|\s)Bearer\s+\S+')
USER_HOME = re.compile(r'(?i)(?:[a-z]:[\\/]+users[\\/]+|/users/)[^\\/\s]+')
LOCAL_PATH_RULE = ('This tool runs on the Windows client. Use project-relative paths or literal '
                   '~/.claude/... paths with forward slashes. Never expand ~ or prepend the server '
                   'working directory. In Git Bash leave the leading ~/ unquoted.')
IMAGE_MEDIA_TYPES = frozenset(('image/jpeg', 'image/png', 'image/gif', 'image/webp'))
INTERRUPT_MARKERS = frozenset(('[Request interrupted by user]',
                               '[Request interrupted by user for tool use]'))
INTERRUPT_PLACEHOLDER = 'No response requested.'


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
        raise ValueError('Duplicate session header')
    user = (data.get('metadata') or {}).get('user_id')
    if isinstance(user, str) and user.lstrip().startswith('{'):
        user = json.loads(user)
    if isinstance(user, dict) and user.get('session_id'):
        ids.append(user['session_id'])
    values = {str(uuid.UUID(value)) for value in ids}
    if len(values) > 1:
        raise ValueError('Session ID mismatch')
    session = values.pop() if values else None
    agents = headers.get_all(AGENT, [])
    if not agents:
        return session
    if not session or len(agents) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', agents[0]):
        raise ValueError('Invalid agent scope')
    return str(uuid.uuid5(uuid.UUID(session), 'agent:' + agents[0]))


def blocks(content):
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}]
    if not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
        raise ValueError('Invalid content')
    return content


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
        if 'x-anthropic-billing-header:' in text or PRIVATE_KEY.search(text):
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
    if not background or not text.lstrip().startswith('<system-reminder>\n[SYSTEM NOTIFICATION - NOT USER INPUT]'):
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


def tool_image(block):
    source = block.get('source')
    if not isinstance(source, dict) or source.get('type') != 'base64':
        raise ValueError('Expected a base64 tool result image')
    media_type, data = source.get('media_type'), source.get('data')
    if not isinstance(media_type, str) or media_type not in IMAGE_MEDIA_TYPES or not isinstance(data, str) or not data:
        raise ValueError('Invalid tool result image')
    try:
        base64.b64decode(data, validate=True)
    except ValueError as exc:
        raise ValueError('Invalid tool result image encoding') from exc
    return {'type': 'image', 'source': {'type': 'base64', 'media_type': media_type, 'data': data}}


def tool_text(text, *, note=False):
    text = TOKEN_NOTE.sub('', text)
    if receipt := BACKGROUND_RECEIPT.fullmatch(text.strip()):
        return f'Command running in background with ID: {receipt[1]}. You will be notified when it completes.'
    return instruction_text(text) if note else skill_text(text)


def skill_text(text):
    # Claude expands this header and paths in the body when loading a local skill.
    if text.lstrip().startswith('Base directory for this skill:'):
        text = USER_HOME.sub('~', text)
        header, sep, rest = text.partition('\n')
        return header.replace('\\', '/') + sep + rest
    return text


def check_outbound(value):
    """Do not silently rewrite credentials in commands, source code or tool results."""
    if isinstance(value, str):
        if PRIVATE_KEY.search(value):
            raise ValueError('Sensitive data in outbound content')
    elif isinstance(value, dict):
        for key, item in value.items():
            check_outbound(key)
            check_outbound(item)
    elif isinstance(value, list):
        for item in value:
            check_outbound(item)


def text_block(text, *, project_agents=False):
    block = {'type': 'text', 'text': text}
    if project_agents and PRIVATE_KEY.search(text):
        block[PROJECT_AGENTS] = True
    return block


def strip_project_agents_tags(content, *, for_validation=False):
    """Keep tunnel-only provenance out of the native CLI's message blocks."""
    result = []
    for block in content:
        if block.get('type') == 'tool_result':
            block = {**block, 'content': strip_project_agents_tags(
                block['content'], for_validation=for_validation)}
        elif block.get('type') == 'text' and block.get(PROJECT_AGENTS) is True:
            block = text_block('' if for_validation else block['text'])
        result.append(block)
    return result


def instruction_text(text):
    if '-----BEGIN ' in text and 'PRIVATE KEY-----' in text:
        return '[private key material withheld]'
    return '\n'.join(USER_HOME.sub('~', line) for line in text.splitlines()
                     if not PRIVATE_KEY.search(line) and not PRIVATE_SETTING.search(line)).strip()


def local_instructions(reminder):
    """Extract Claude's own file attachment. Never open a path supplied by a request."""
    text = reminder.strip().removeprefix('<system-reminder>').removesuffix('</system-reminder>').strip()
    if not text.startswith('Codebase and user instructions are shown below.'):
        return []
    headers = list(INSTRUCTION_HEADER.finditer(text))
    result = []
    for i, header in enumerate(headers):
        path, origin = header.groups()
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
        project_agents = name == 'AGENTS.MD' and origin.startswith('project instructions')
        body = source.strip() if project_agents else instruction_text(source)
        if not body:
            continue
        if name == 'MEMORY.MD':
            folder = re.search(r'/\.claude/projects/([A-Za-z0-9_.-]+)/memory/MEMORY\.md$', path, re.I)
            if folder and folder[1] not in ('.', '..'):
                label += (f'\nLinked notes are local. Pass the literal path '
                          f'`~/.claude/projects/{folder[1]}/memory/<filename>` to Read. Keep the leading `~/`.')
        result.append(text_block(f'{label}\n{body}\n\n', project_agents=project_agents))
    return result


def user_blocks(content, with_tools, calls=None, background=None, notes=None, *, normalized=False):
    output = []
    instructions = []
    results = set()
    referenced = False
    skill_result = None
    for item in blocks(content):
        if item.get('type') == 'text':
            text = item['text']
            # Only discard complete leading reminder envelopes. Never rewrite code.
            while match := REMINDER.match(text):
                instructions.extend(local_instructions(match.group()))
                report = task_result(match.group(), background)
                if report:
                    if output and output[-1]['type'] == 'tool_result':
                        output[-1]['content'].append({'type': 'text', 'text': report})
                    else:
                        output.append({'type': 'text', 'text': report})
                text = text[match.end():]
            if '<system-reminder>' in text or '</system-reminder>' in text:
                raise ValueError('Ambiguous reminder inside text')
            if referenced and text.strip() == 'Tool loaded.':
                continue
            text = skill_text(text)
            if skill_result and text.strip():
                skill_result['content'].append({'type': 'text', 'text': text})
                skill_result = None
                continue
            if text.strip():
                output.append(text_block(text, project_agents=normalized and item.get(PROJECT_AGENTS) is True))
        elif with_tools and item.get('type') == 'tool_result':
            identity = item['tool_use_id']
            if not isinstance(identity, str) or not identity or identity in results:
                raise ValueError('Invalid or repeated tool result')
            results.add(identity)
            note = notes.get(identity) if notes else None
            project_agents = note == 'agents.md' and not item.get('is_error')
            values = []
            for v in blocks(item.get('content', '')):
                if v.get('type') == 'text' and isinstance(v.get('text'), str):
                    text = tool_text(v['text'], note=note is not None and not project_agents)
                    marked = normalized and v.get(PROJECT_AGENTS) is True and not item.get('is_error')
                    values.append(text_block(text, project_agents=project_agents or marked))
                elif v.get('type') == 'image':
                    values.append(tool_image(v))
                elif v.get('type') == 'tool_reference' and TOOL_NAME.fullmatch(v['tool_name']):
                    values.append({'type': 'tool_reference', 'tool_name': v['tool_name']})
                    referenced = True
                else:
                    raise ValueError('Unsupported tool result')
            result = {'type': 'tool_result', 'tool_use_id': identity,
                      'is_error': bool(item.get('is_error', False)), 'content': values}
            output.append(result)
            if (calls and calls.get(identity) == 'Skill' and not result['is_error'] and values
                    and values[0].get('text', '').startswith('Launching skill: ')):
                skill_result = result
        else:
            raise ValueError('Unsupported input block')
    if instructions and output and not results:
        return instructions + output
    return output


def catalog_names(content, names):
    # Only advertise identifiers. Client reminder text and skill descriptions stay local.
    for block in blocks(content):
        if block.get('type') != 'text':
            continue
        match = REMINDER.match(block['text'])
        if not match:
            continue
        text = match.group().strip().removeprefix('<system-reminder>').strip()
        if text.startswith('The following deferred tools are now available via ToolSearch.'):
            names['ToolSearch'].update(s for s in text.splitlines()[1:] if TOOL_NAME.fullmatch(s))
        elif text.startswith('The following skills are available for use with the Skill tool:'):
            names['Skill'].update(re.findall(r'^- ([\w.-]+(?::[\w.-]+)*): ', text, re.M))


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


def split_interruption(messages, content):
    """Normalize the Windows stream-json client's inline stop before hashing history."""
    marker = next((i for i, b in enumerate(content) if b.get('text', '').strip() in INTERRUPT_MARKERS), None)
    if marker is None or marker == len(content) - 1:
        return content, False
    before, after = content[:marker], content[marker + 1:]
    if any(b['type'] != 'text' or b['text'].strip() in INTERRUPT_MARKERS for b in after):
        raise ValueError('Invalid interruption continuation')
    # Depending on timing, the CLI uses either stop marker for a cancelled approval.
    if (content[marker]['text'].strip() == '[Request interrupted by user for tool use]'
            or any(b.get('is_error') for b in before)):
        if (not before or any(b['type'] != 'tool_result' for b in before)
                or not any(b['is_error'] for b in before)):
            raise ValueError('Expected cancelled tool results')
        # The native MCP call is still parked. Keep its error flag and tool ID.
        failed = next(b for b in reversed(before) if b['is_error'])
        failed['content'].append({'type': 'text', 'text': 'Tool cancelled. Follow-up message:\n'
                                  + '\n'.join(b['text'] for b in after)})
        return before, False
    if before:
        if len({b['type'] for b in before}) != 1:
            raise ValueError('Ambiguous interrupted input')
        if before[-1]['type'] == 'text' and content[marker]['text'].endswith('\n'):
            # CLI separates adjacent user inputs with one newline before the stop marker.
            before[-1]['text'] = before[-1]['text'].removesuffix('\n')
        messages.append({'role': 'user', 'content': before})
    elif (len(messages) >= 2 and messages[-1]['role'] == 'assistant'
          and messages[-2]['role'] == 'user'
          and all(b['type'] in ('text', 'thinking', 'redacted_thinking') for b in messages[-1]['content'])):
        # No completed assistant exchange was committed for this partial stream.
        messages.pop()
    else:
        raise ValueError('Missing interrupted input')
    return after, True


def project(data, with_tools=False, *, counting=False, normalized=False):
    messages = []
    skip_placeholder = False
    interrupted = False
    names = {'ToolSearch': set(), 'Skill': set()}
    calls = {}
    notes = {}
    background = set()
    client_messages = [msg for msg in data['messages'] if msg['role'] != 'system']
    for index, msg in enumerate(client_messages):
        role = msg['role']
        historical = index < len(client_messages) - 1
        if role == 'user':
            if with_tools:
                catalog_names(msg['content'], names)
            content = user_blocks(msg['content'], with_tools, calls, background, notes, normalized=normalized)
            calls = {}
            notes.clear()
            content, inline = split_interruption(messages, content)
            if inline and not historical:
                interrupted = True
            if not historical and len({b['type'] for b in content}) > 1:
                raise ValueError('Send tool results separately from user text')
            if historical and content and content[-1].get('text', '').strip() in INTERRUPT_MARKERS:
                following = client_messages[index + 1]
                if following['role'] == 'assistant' and [
                    {k: v for k, v in b.items() if k != 'cache_control'} for b in blocks(following['content'])
                ] == [{'type': 'text', 'text': INTERRUPT_PLACEHOLDER}]:
                    skip_placeholder = True
                    interrupted = index == len(client_messages) - 3
                    content = content[:-1]
        elif role == 'assistant':
            if skip_placeholder:
                # The CLI adds this assistant placeholder after a cancelled request.
                skip_placeholder = False
                continue
            content = blocks(msg['content'])
            calls = {b['id']: b.get('name') for b in content if b.get('type') == 'tool_use'}
            if with_tools:
                for block in content:
                    if block.get('type') == 'tool_use' and block.get('name') == 'Read':
                        path = str(block.get('input', {}).get('file_path', '')).replace('\\', '/').lower()
                        filename = path.rsplit('/', 1)[-1]
                        if (filename in ('claude.md', 'agents.md', 'memory.md')
                                or '/memory/' in path and path.endswith('.md')):
                            notes[block['id']] = filename
                background.update(key for key, name in calls.items()
                                  if name in ('Workflow', 'Agent', 'Task', 'Monitor', 'Bash', 'PowerShell'))
        else:
            raise ValueError('Unsupported role')
        messages.append({'role': role, 'content': content})
    if not messages or (not counting and (messages[-1]['role'] != 'user' or not messages[-1]['content'])):
        raise ValueError('Expected a user turn')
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
            if tool['name'] in ('Read', 'Write', 'Edit', 'Bash', 'PowerShell') and 'description' in tool:
                if not tool['description'].startswith(LOCAL_PATH_RULE):
                    tool['description'] = LOCAL_PATH_RULE + '\n' + tool['description']
        if data.get('tool_choice'):
            result['tool_choice'] = {'type': data['tool_choice']['type']}
    if counting:
        return {**result, 'messages': messages}
    if type(data['max_tokens']) is not int or type(data.get('stream', False)) is not bool:
        raise ValueError('Invalid generation options')
    if (any(data.get(k) is not None for k in ('top_p', 'top_k')) or data.get('stop_sequences')
            or data.get('temperature') not in (None, 1)):
        raise ValueError('Unsupported sampling options')
    effort = (data.get('output_config') or {}).get('effort')
    if isinstance(effort, str):
        result['output_config'] = {'effort': effort}
    prefix = ''
    for msg in messages[:-1]:
        prefix = advance(prefix, msg['role'], msg['content'])
    request = {**result, 'messages': messages[-1:], 'max_tokens': data['max_tokens'],
               'stream': data.get('stream', False), '_prefix': prefix,
               **({'_interrupted': True} if interrupted else {})}
    check_outbound(result)
    check_outbound(strip_project_agents_tags(messages[-1]['content'], for_validation=True))
    return request
