"""Prepare the two shared upstream scripts for a faithful-only deployment."""
import ast


def prepare(source, filename):
    # Preserve the rest of each module verbatim, including embedded shell programs.
    lines = source.splitlines(keepends=True)
    changes = []
    for node in ast.walk(ast.parse(source, filename)):
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name == 'USER_FILES':
                script = prepare(ast.literal_eval(node.value), 'user_files.py')
                changes.append((node, f'USER_FILES = {script!r}\n'))
            elif name == 'API_FILES':
                files = ast.literal_eval(node.value) - {'codex_bridge.zip'}
                changes.append((node, f'API_FILES = set({sorted(files)!r})\n'))
            elif name in ('CODEX_BRIDGE_SOURCE_HASH', 'DESKTOP_LAUNCHER'):
                changes.append((node, ''))
        elif isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            if any(isinstance(v, ast.Constant) and v.value == 'codex_bridge' for v in node.test.comparators):
                changes.append((node, ''))
        elif isinstance(node, ast.FunctionDef) and node.name == 'codex_bridge':
            changes.append((node, ''))
        elif isinstance(node, ast.FunctionDef) and node.name == 'gateway_install_files':
            changes.append((node, "def gateway_install_files(options, folder):\n"
                                  "    raise RuntimeError('此版本仅支持部署忠实代理。')\n"))
        elif isinstance(node, ast.ClassDef) and node.name == 'Channel':
            changes.append((node, "class Channel:\n"
                                  "    def __init__(self, *args, **kwargs):\n"
                                  "        raise GatewayError('此服务仅支持忠实代理。', 503)\n"))
    for node, replacement in sorted(changes, key=lambda item: item[0].lineno, reverse=True):
        lines[node.lineno - 1:node.end_lineno] = [replacement]
    result = ''.join(lines)
    compile(result, filename, 'exec')
    if 'codex' in result.lower():
        raise ValueError(f'Unexpected bridge reference in {filename}')
    return result


def stage(remote, build):
    for name in ('agent.py', 'desktop_gateway.py'):
        source = (remote / name).read_text(encoding='utf-8-sig')
        (build / name).write_bytes(prepare(source, name).encode())
