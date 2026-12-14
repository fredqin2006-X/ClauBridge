"""Deployment and maintenance use a separate, interactive administrator session."""
import json
import re
import sys
import time

from PySide6.QtCore import Qt, QProcess, QTimer, QSettings
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFormLayout, QFrame, QGridLayout, QLineEdit,
    QMessageBox, QProgressBar, QScrollArea, QSpinBox, QWidget, QPlainTextEdit)
from controls import HERE, GREEN, MUTED, RED, box, button, icon, label, row, rule
from subscription import AUTH, WorkspaceRead


OPS = HERE / ('ops' if getattr(sys, 'frozen', False) else 'build/manager') / 'ClauBridgeManager.exe'
STEPS = {
    'account': ('user-round', '更新系统并设置工作用户', '系统软件包、工作账户与机器名称'),
    'localization': ('globe', '本地化设置', '地区、时区和系统语言'),
    'desktop': ('monitor', '安装虚拟桌面', 'XFCE 桌面与 xrdp 回环服务'),
    'chrome': ('chrome', '安装 Chrome', 'Google 官方软件源与桌面入口'),
    'input': ('keyboard', '安装中文输入法', 'Fcitx5 拼音与中文字体'),
    'claude': ('square-terminal', '安装 Claude Code', '官方原生程序、Git 与 tmux'),
    'ssh': ('shield-check', '配置 SSH 安全通道', '工作用户公钥、登录验证与持久终端'),
    'faithful': ('route', '部署忠实代理', '原生 CLI、MCP 工具回传与流式会话'),
}
REGIONS = {'us_la': '洛杉矶   /   America/Los_Angeles   /   en_US.UTF-8',
           'us_ny': '纽约   /   America/New_York   /   en_US.UTF-8',
           'jp': '东京   /   Asia/Tokyo   /   ja_JP.UTF-8',
           'sg': '新加坡   /   Asia/Singapore   /   en_SG.UTF-8',
           'gb': '伦敦   /   Europe/London   /   en_GB.UTF-8',
           'de': '柏林   /   Europe/Berlin   /   de_DE.UTF-8',
           'kr': '首尔   /   Asia/Seoul   /   ko_KR.UTF-8'}
SIZES = ['1024x768', '1280x800', '1366x768', '1600x900', '1920x1080', '2560x1440', '2560x1600']


def plan(selected, done):
    needed = set(selected)
    if 'faithful' in needed:
        needed.update(k for k in ('claude', 'ssh') if not done.get(k))
    if needed and not done.get('account'):
        needed.add('account')
    return [k for k in STEPS if k in needed]


def surface(layout):
    """A borderless scroll area that shows whatever lies beneath it, so no extra white sheet appears."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    content = QWidget()
    content.setObjectName('sheet')
    area.setWidget(content)
    area.viewport().setAutoFillBackground(False)
    content.setAutoFillBackground(False)
    layout.addWidget(area, 1)
    return content


def scroll(layout):
    result = box(surface(layout), gap=0)
    result.setContentsMargins(0, 0, 8, 0)
    return result


def field(caption, widget):
    column = box(gap=5)
    column.addWidget(label(caption, 'caption'))
    column.addWidget(widget)
    column.addStretch()
    return column


def edit(value='', secret=False, hint=''):
    field = QLineEdit(value)
    field.setPlaceholderText(hint)
    if secret:
        field.setEchoMode(QLineEdit.Password)
    return field


def spin(value, top):
    field = QSpinBox()
    field.setRange(1, top)
    field.setValue(value)
    return field


def form(parent, title, fields, submit='保存', description=''):
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.setMinimumWidth(460)
    layout = box(dlg, gap=16, margin=22)
    if description:
        layout.addWidget(label(description, 'sub', True))
    group = QFormLayout()
    group.setHorizontalSpacing(22)
    group.setVerticalSpacing(12)
    for caption, item in fields:
        group.addRow(caption, item)
    layout.addLayout(group)
    row(layout, None, button('取消', action=dlg.reject), button(submit, 'check', dlg.accept, 'main'))
    return dlg.exec()


class Management:
    def __init__(self, window):
        self.w = window
        self.process = QProcess(window)
        self.process.setProgram(str(OPS))
        self.process.setArguments(['--stdio'])
        self.process.readyReadStandardOutput.connect(self.read)
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(self.problem)
        self.pending = self.callback = None
        self.auto_pending = False
        self.info = {}
        self.draft = dict(workspace='workspace', hostname='', workPassword='', region='us_la', slots=2)
        active = window.profile
        self.previous = ((active['host'], 'root', active['port']) if active.get('kind') == 'vps'
                         else ('', 'root', 22))
        self.preferences = QSettings(str(window.store.path.parent / 'vps.ini'), QSettings.IniFormat)
        self.queue = []
        self.history = []
        self.status = ''
        self.failed = ''
        self.start = 0
        self.closing = False
        self.headers = []
        self.rows = {}
        self.actions = {}
        self.badges = {}
        self.custom = set()
        self.pill = None

    def connection(self, layout):
        """Administrator login, shown on the connection settings page. The only place to connect."""
        frame = QFrame()
        frame.setObjectName('card')
        body = box(frame, gap=14, margin=18)
        self.pill = label('', 'pill')
        self.summary = label('', 'small')
        row(body, label('服务器登录', 'section'), self.pill, None, self.summary, gap=10)
        saved = self.w.store.profile('vps-login')
        ip, login, number = (saved['host'], saved['user'], saved['port']) if saved else self.previous
        self.host, self.user = edit(ip, hint='IP 地址或域名'), edit(login, hint='root 或免密 sudo 用户')
        self.port, self.password = spin(number, 65535), edit(secret=True)
        self.remember = QCheckBox('在此电脑记住登录信息')
        self.remember.setChecked(saved is not None)
        self.auto_connect = QCheckBox('启动应用时自动连接 VPS')
        self.auto_connect.setToolTip('使用已记住的管理员登录信息，不切换网关转发目标')
        self.auto_connect.clicked.connect(self.save_auto_connect)
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(0, 3)
        grid.setColumnStretch(1, 2)
        grid.addLayout(field('服务器地址', self.host), 0, 0)
        grid.addLayout(field('SSH 端口', self.port), 0, 1)
        grid.addLayout(field('管理员', self.user), 1, 0)
        grid.addLayout(field('登录密码', self.password), 1, 1)
        body.addLayout(grid)
        for item in (self.host, self.user):
            item.textChanged.connect(self.password_hint)
        self.port.valueChanged.connect(self.password_hint)
        for item in (self.host, self.user, self.password):
            item.returnPressed.connect(self.connect)
        self.password_hint()
        self.connect_button = button('连接并检查', 'plug', self.connect, 'main')
        self.connect_button.setMinimumWidth(122)
        self.disconnect_button = button('断开连接', 'unplug', self.disconnect, 'soft')
        self.disconnect_button.setMinimumWidth(110)
        row(body, self.remember, None, self.disconnect_button, self.connect_button)
        self.connection_note = label('', 'small', True)
        body.addWidget(rule())
        body.addWidget(self.connection_note)
        layout.addWidget(frame)

    def endpoint(self):
        return self.host.text().strip(), self.user.text().strip(), self.port.value()

    def saved_login(self):
        saved = self.w.store.profile('vps-login')
        return saved, ((saved['host'], saved['user'], saved['port']) if saved else None)

    def password_hint(self):
        saved, endpoint = self.saved_login()
        same = self.endpoint() == endpoint
        self.password.setPlaceholderText('留空使用已保存密码' if same else 'SSH 登录密码')
        self.auto_connect.setEnabled(same)
        self.auto_connect.setChecked(same and saved.get('autoConnect') is True)

    def save_auto_connect(self, enabled):
        saved, endpoint = self.saved_login()
        if self.endpoint() == endpoint:
            saved['autoConnect'] = enabled
            self.w.store.save_vps_login(saved)
        self.password_hint()

    def focus_login(self):
        if self.pill is None or self.info:
            return
        empty = next((f for f in (self.host, self.user) if not f.text().strip()), None)
        (empty or (self.password if not self.saved_login()[0] else self.connect_button)).setFocus()

    def header(self, layout):
        text = label('', 'value')
        text.setMaximumWidth(460)
        log = button('', 'history', self.logs, 'icon', '操作记录')
        settings = button('连接设置', 'server', lambda: self.w.select(4), 'action')
        row(layout, text, None, settings, log)
        self.headers.append(text)

    def deployment(self, layout):
        layout.setSpacing(10)
        self.header(layout)
        frame = QFrame()
        frame.setObjectName('card')
        sheet = scroll(box(frame, gap=0, margin=6))
        layout.addWidget(frame, 1)
        for index, (key, (symbol, title, desc)) in enumerate(STEPS.items()):
            if index:
                sheet.addWidget(rule())
            mark = QCheckBox()
            mark.setAccessibleName('选择' + title)
            mark.setChecked(key not in ('desktop', 'chrome', 'input'))
            mark.toggled.connect(self.tick)
            image = label()
            image.setPixmap(icon(symbol, GREEN if key == 'faithful' else MUTED).pixmap(19, 19))
            name = label(title, 'step')
            hint = label(desc, 'small')
            names = box(gap=2)
            names.addWidget(name)
            names.addWidget(hint)
            message = label('', 'small')
            command = button('', 'play', lambda k=key: self.deploy(k), 'icon', '单独部署' + title)
            tools = box(vertical=False, gap=3)
            if key in ('account', 'localization', 'faithful'):
                tools.addWidget(button('', 'sliders-horizontal', lambda k=key: self.settings(k), 'icon', '自定义' + title))
            tools.addWidget(command)
            line = row(sheet, mark, image, names, None, message, tools, gap=14)
            line.setContentsMargins(10, 9, 4, 9)
            self.rows[key] = mark, hint, message, command, tools
        sheet.addStretch()
        self.bar = QProgressBar()
        self.bar.setRange(0, len(STEPS))
        self.bar.setTextVisible(False)
        self.bar.setFixedWidth(82)
        self.count = label('', 'value')
        self.choose = button('全选', action=self.all_steps, style='action')
        self.go = button('一键部署', 'cloud-upload', lambda: self.deploy(), 'main')
        self.go.setMinimumWidth(125)
        row(layout, self.bar, self.count, None, self.choose, self.go, gap=14)
        self.detail = label('', 'small', True)
        layout.addWidget(self.detail)

    def maintenance(self, layout):
        layout.setSpacing(10)
        self.header(layout)
        grid = QGridLayout(surface(layout))
        grid.setContentsMargins(0, 0, 10, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(14)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        groups = [
            ('远程访问', [
                ('rdp', 'monitor', '远程桌面', '图形桌面与回环连接',
                 [('打开桌面', 'rdp'), ('分辨率', 'resize'), ('连接凭据', 'account')]),
                ('terminal', 'square-terminal', 'SSH 终端', '持久会话与命令行',
                 [('连接终端', 'terminal')]),
                ('account', 'user-round', '工作账户', '工作用户的登录与密码',
                 [('查看账户', 'account'), ('修改', 'account.edit')])]),
            ('服务器服务', [
                ('faithful', 'route', '忠实代理', '转发服务、版本与运行状态',
                 [('接入网关', 'bind'), ('管理', 'service')]),
                ('ip', 'network', '出入口 IP', '公网出口、入口策略与开发代理',
                 [('更换 IP', 'ip.apply'), ('开发模式', 'socks')])])]
        line = 0
        for heading, entries in groups:
            grid.addWidget(label(heading, 'group'), line, 0, 1, 2)
            line += 1
            for index, (key, symbol, title, desc, actions) in enumerate(entries):
                card_ = self.panel(key, symbol, title, desc, actions)
                if index % 2 == 0 and index == len(entries) - 1:
                    grid.addWidget(card_, line + index // 2, 0, 1, 2)
                else:
                    grid.addWidget(card_, line + index // 2, index % 2)
            line += (len(entries) + 1) // 2
        grid.setRowStretch(line, 1)
        self.status_line = label('', 'small', True)
        layout.addWidget(rule())
        layout.addWidget(self.status_line)
        self.tick()

    def panel(self, key, symbol, title, desc, actions):
        frame = QFrame()
        frame.setObjectName('panel')
        body = box(frame, gap=13, margin=18)
        glyph = label()
        glyph.setPixmap(icon(symbol, GREEN).pixmap(26, 26))
        caption = box(gap=2)
        caption.addWidget(label(title, 'panelTitle'))
        caption.addWidget(label(desc, 'small'))
        state = label('', 'small')
        state.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.badges[key] = state
        row(body, glyph, caption, None, state, gap=12)
        commands = box(vertical=False, gap=9)
        for text, op in actions:
            item = button(text, action=lambda a=op: self.run(a), style='soft')
            item.setMinimumHeight(38)
            item.setMinimumWidth(104)
            self.actions.setdefault(op, []).append(item)
            commands.addWidget(item)
        commands.addStretch()
        body.addLayout(commands)
        return frame

    def all_steps(self):
        marks = [r[0] for r in self.rows.values()]
        check = not all(mark.isChecked() for mark in marks)
        for mark in marks:
            mark.setChecked(check)

    def tick_connection(self):
        if self.pill is None:
            return
        data = self.info
        busy = bool(self.pending)
        connecting = (self.pending or {}).get('op') == 'connect'
        state = 'on' if data else 'busy' if connecting else 'off'
        self.pill.setText({'on': '已连接', 'busy': '连接中', 'off': '未连接'}[state])
        if self.pill.property('state') != state:
            self.pill.setProperty('state', state)
            self.pill.style().unpolish(self.pill)
            self.pill.style().polish(self.pill)
        for item in (self.host, self.port, self.user, self.password, self.remember):
            item.setEnabled(not data and not busy)
        self.connect_button.setVisible(not data)
        self.connect_button.setEnabled(not busy)
        self.connect_button.setText('正在连接' if connecting else '连接并检查')
        self.disconnect_button.setVisible(bool(data))
        self.disconnect_button.setEnabled(not busy)
        server = data.get('server', {})
        summary = (f"{data['host']}:{data['port']}   ·   {server.get('osName', '')}" if data
                   else 'Ubuntu   ·   root 或免密 sudo')
        self.summary.setText(self.summary.fontMetrics().elidedText(summary, Qt.ElideRight, 380))
        self.summary.setToolTip(summary)
        self.connection_note.setText(self.activity() or (
            '已连接。可进入部署模式或维护模式；管理连接与当前网关转发相互独立。' if data else
            '部署模式和维护模式需要先连接服务器。首次连接时请与服务器控制台核对 SSH 指纹。'))

    def tick(self):
        self.tick_connection()
        if not self.badges:
            return
        data = self.info
        server = data.get('server', {})
        ready = server.get('statuses', {})
        busy = bool(self.pending)
        for header in self.headers:
            text = (f"{data['host']}:{data['port']}   ·   {server['osName']}" if data else
                    '服务器   ·   未连接')
            header.setText(header.fontMetrics().elidedText(text, Qt.ElideRight, 455))
            header.setToolTip(text)
        selected = [k for k, r in self.rows.items() if r[0].isChecked()]
        complete = sum(bool(ready.get(k)) for k in STEPS)
        self.count.setText(f'{complete} / {len(STEPS)} 已完成    ·    已选 {len(selected)} 项')
        self.bar.setValue(complete)
        self.choose.setText('取消全选' if len(selected) == len(STEPS) else '全选')
        self.choose.setEnabled(not busy)
        self.go.setEnabled(not busy and bool(selected))
        self.go.setText('部署中' if self.queue else '一键部署')
        active = (self.pending or {}).get('step')
        for k, (mark, hint, status, cmd, actions) in self.rows.items():
            done = ready.get(k)
            color, text = MUTED, '待部署' if data else '未检测'
            if done:
                color, text = GREEN, '已完成'
            if self.failed == k:
                color, text = RED, '失败'
            if k == active:
                color, text = GREEN, '部署中'
            status.setText(text)
            status.setStyleSheet('color:' + color)
            mark.setEnabled(not busy)
            for i in range(actions.count()):
                actions.itemAt(i).widget().setEnabled(not busy)
            remove = done and k == 'input'
            cmd.setIcon(icon('trash-2' if remove else 'refresh-cw' if done else 'play', RED if remove else GREEN))
            cmd.setToolTip(('卸载' if remove else '重新部署' if done else '单项部署') + ' · ' + STEPS[k][1])
            hint.setText({'account': self.draft['workspace'] + '   ·   ' + (self.draft['hostname'] or '自动生成机器名'),
                          'localization': REGIONS[self.draft['region']],
                          'faithful': f"原生 CLI   ·   MCP 工具回传   ·   {self.draft['slots']} 路并发"}.get(k, STEPS[k][2]))
        self.detail.setText(self.activity() or 'Ubuntu  ·  root 或免密 sudo  ·  部署后单独切换转发目标')
        self.status_line.setText(self.activity() or '管理连接与当前网关转发相互独立')
        for op, buttons in self.actions.items():
            for b in buttons:
                b.setEnabled(not busy and (bool(data) or op in ('keys',)))
        for b in self.actions['bind']:
            b.setEnabled(not busy and bool(ready.get('faithful') and ready.get('ssh')))
        badges = {'rdp': '已安装' if ready.get('desktop') else '未安装',
                  'terminal': '密钥就绪' if ready.get('ssh') else '未配置',
                  'account': server.get('username') or '未创建',
                  'faithful': '运行中' if ready.get('faithful') else '已停止' if data.get('faithful', {}).get('installed') else '未安装',
                  'ip': server.get('observedEgressIp') or '待检测'}
        for key, item in self.badges.items():
            value = badges.get(key, '') if data else ''
            item.setText(item.fontMetrics().elidedText(value, Qt.ElideRight, 153))
            item.setToolTip(value)

    def activity(self):
        if self.pending:
            return self.status + f'    ·    {int(time.monotonic() - self.start)} 秒'
        return self.status

    def record(self, text):
        self.status = text
        self.history = [*self.history[-99:], time.strftime('%H:%M:%S   ') + text]

    def logs(self):
        dlg = QDialog(self.w)
        dlg.setWindowTitle('本次管理操作')
        dlg.resize(560, 350)
        text = QPlainTextEdit('\n'.join(self.history) or '暂无记录')
        text.setReadOnly(True)
        box(dlg, margin=14).addWidget(text)
        dlg.exec()

    def confirm(self, msg):
        host = self.info.get('host', '')
        return QMessageBox.question(self.w, '确认操作' + (' · ' + host if host else ''), msg,
            QMessageBox.Ok | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Ok

    def disconnect(self):
        if self.info and not self.pending and self.confirm(
                '断开管理员连接将关闭远程桌面、挂载与本机控制。日常网关转发保持运行。'):
            self.call('disconnect', {}, lambda _: self.clear(), '正在断开管理连接')

    def connect(self, *, automatic=False):
        """Connect with the login entered on the connection settings page."""
        if self.info or self.pending or self.pill is None:
            return
        saved, saved_endpoint = self.saved_login()
        login_endpoint = self.endpoint()
        if automatic and (login_endpoint != saved_endpoint or not saved.get('autoConnect')
                          or not saved.get('password') or self.password.text()):
            return
        if not all(login_endpoint):
            self.focus_login()
            return self.w.message('请填写服务器地址和管理员用户名。')
        secret = self.password.text() or (saved['password'] if login_endpoint == saved_endpoint else '')
        if not secret:
            self.password.setFocus()
            return self.w.message('请输入 SSH 登录密码。')
        params = dict(host=login_endpoint[0], user=login_endpoint[1], port=login_endpoint[2], password=secret)
        keep_login = self.remember.isChecked()
        self.password.clear()
        self.auto_pending = automatic

        def connected(data):
            self.auto_pending = False
            self.previous = login_endpoint
            if keep_login and not automatic:
                self.w.store.save_vps_login(dict(params, autoConnect=True) if self.auto_connect.isChecked() else params)
            elif not keep_login and login_endpoint == saved_endpoint:
                self.w.store.save_vps_login(None)
            self.password_hint()
            if 'account' not in self.custom:
                self.draft.update(workspace=data['server']['username'] or 'workspace',
                                  hostname=data['server']['hostname'] if data['server']['username'] else '',
                                  workPassword='')
            if 'faithful' not in self.custom:
                self.draft['slots'] = data['faithful']['slots']
            if 'localization' not in self.custom:
                self.draft['region'] = next((k for k, v in REGIONS.items()
                    if data['server'].get('timezone') and data['server']['timezone'] in v), 'us_la')
            self.accept(data)
            jobs = data['server'].get('activeJobs')
            if jobs:
                self.call('resume', {'id': jobs[0]['jobId']}, self.accept, '正在跟进未完成的安装任务')
        self.call('connect', params, connected, '正在核验主机与开发环境')

    def accept(self, data):
        self.info = data
        self.failed = ''
        self.record('服务器状态已更新' + ('   ·   系统提示需重启' if data['server'].get('rebootRequired') else ''))
        self.tick()

    def clear(self):
        self.info = {}
        self.queue.clear()
        self.draft.update(workspace='workspace', hostname='', workPassword='', region='us_la', slots=2)
        self.custom.clear()
        self.failed = ''
        self.record('管理连接已断开')
        self.tick()
        self.w.leave_server_pages()

    def refresh(self):
        if not self.pending:
            if self.info:
                self.call('inspect', {}, self.accept, '正在检查服务器')
            else:
                self.w.require_connection('检查服务器')

    def call(self, op, params, callback, title):
        if self.pending:
            return
        self.pending = {'op': op, **params}
        self.callback = callback
        self.start = time.monotonic()
        self.record(title)
        self.tick()
        if self.process.state() == QProcess.NotRunning:
            self.process.start()
        self.process.write(json.dumps(self.pending, ensure_ascii=False).encode() + b'\n')

    def read(self):
        while self.process.canReadLine():
            try:
                reply = json.loads(bytes(self.process.readLine()))
            except ValueError:
                reply = {'error': '管理组件返回了无效响应。'}
            if 'progress' in reply:
                if self.pending:
                    self.record(reply['progress'])
                    self.tick()
                continue
            payload, callback = self.pending, self.callback
            self.pending = self.callback = None
            if not payload:
                continue
            if 'trust' in reply:
                host = reply['trust']
                if host.get('previousFingerprint'):
                    self.fail('主机指纹发生变化，已停止连接。请核对服务器身份。')
                elif self.auto_pending:
                    self.fail('请手动连接并核对 SSH 主机指纹。')
                elif self.confirm(f"首次连接 {host['host']}:{host['port']}\n请与服务器控制台核对 SSH 指纹。\n\n{host['fingerprint']}\n\n确认信任此主机并登录。"):
                    payload['trust'] = host['fingerprint']
                    self.call('connect', payload, callback, '正在连接已确认的主机')
                else:
                    self.clear()
                continue
            if not reply.get('ok'):
                self.fail(reply.get('error', '操作未完成。'))
                continue
            self.record('操作完成')
            callback(reply['value'])
            self.tick()

    def problem(self, error):
        if error == QProcess.FailedToStart:
            self.fail('管理组件启动失败，请检查临时目录的可用空间和程序执行权限。')

    def finished(self):
        self.clear()
        if self.pending and not self.closing:
            self.fail('管理进程已退出，请重新连接并检查远端任务。')
        self.tick()

    def fail(self, message):
        if self.closing:
            self.closing = False
            self.process.finished.disconnect(self.exit_after_cleanup)
        self.failed = self.queue[0] if self.queue else ''
        self.queue.clear()
        self.pending = self.callback = None
        self.record('操作失败   ·   ' + message[:54])
        self.tick()
        if not self.auto_pending:
            self.w.message(message)
        self.auto_pending = False

    def shutdown(self):
        if self.pending:
            self.w.message('管理任务仍在进行，请等待完成。')
            return False
        if self.process.state() == QProcess.NotRunning:
            return True
        if not self.closing:
            self.closing = True
            self.process.finished.connect(self.exit_after_cleanup)
            self.call('quit', {}, lambda _: None, '正在关闭管理组件')
        return False

    def exit_after_cleanup(self):
        QTimer.singleShot(0, self.w.quit)

    def settings(self, key):
        if key == 'account':
            user, name, password = edit(self.draft['workspace']), edit(self.draft['hostname'], hint='留空自动生成'), edit(
                self.draft['workPassword'], True, '新用户留空自动生成，已有用户留空保留')
            if not form(self.w, '工作用户', [('用户名', user), ('机器名', name), ('工作密码', password)]):
                return False
            if not re.fullmatch('[a-z][a-z0-9_-]{1,30}', user.text()) or (password.text() and len(password.text()) < 12):
                self.w.message('用户名须为 2 至 31 位小写字母、数字、短横线或下划线，以字母开头。自定义密码至少 12 位。')
                return False
            self.draft.update(workspace=user.text(), hostname=name.text().strip(), workPassword=password.text())
        elif key == 'localization':
            region = QComboBox()
            region.addItems(REGIONS.values())
            region.setCurrentIndex(list(REGIONS).index(self.draft['region']))
            if not form(self.w, '本地化设置', [('地区', region)]):
                return False
            self.draft['region'] = list(REGIONS)[region.currentIndex()]
        else:
            slots = spin(self.draft['slots'], 8)
            if not form(self.w, '忠实代理', [('并发会话上限', slots)], description=
                        '独立 VPS 使用工作用户的 Claude Code。模型授权由本人在 SSH 终端完成。仅通过 SSH 连接私有套接字。'):
                return False
            self.draft['slots'] = slots.value()
        self.custom.add(key)
        self.tick()
        return True

    def deploy(self, single=None):
        if self.pending:
            return
        if not self.info:
            return self.w.require_connection('部署')
        done = self.info['server']['statuses']
        selected = [single] if single else [k for k, r in self.rows.items()
                                            if r[0].isChecked() and (not done.get(k) or k in self.custom)]
        steps = plan(selected, done)
        if 'faithful' in steps and self.w.engine.active:
            return self.w.message('仍有请求正在处理，请在请求完成后更新服务。')
        if single == 'input' and done.get('input'):
            steps = ['input_remove']
        if not steps:
            return self.w.message('所选项目均已完成。单项操作可更新已安装的组件。')
        lines = [STEPS[k][1] if k in STEPS else '卸载中文输入法' for k in steps]
        if 'account' in steps:
            lines.append('工作用户 ' + self.draft['workspace'] + '，机器名 ' + (self.draft['hostname'] or '自动生成'))
        if 'localization' in steps:
            lines.append(REGIONS[self.draft['region']])
        if 'faithful' in steps:
            lines.append(f"并发上限 {self.draft['slots']}，将启动或重启独立服务")
        if not self.confirm('将在此 VPS 执行以下操作\n\n' + '\n'.join(lines) + '\n\n当前转发目标保持不变。'):
            return
        self.queue = steps
        self.next_step()

    def next_step(self):
        key = self.queue[0]
        title = STEPS[key][1] if key in STEPS else '卸载中文输入法'
        fields = {'account': ('workspace', 'hostname', 'workPassword'), 'localization': ('region',),
                  'faithful': ('slots',)}.get(key, ())
        def complete(data):
            self.info = data
            statuses = data['server']['statuses']
            if not (not statuses.get('input') if key == 'input_remove' else statuses.get(key)):
                return self.fail(title + '未通过状态检查，已暂停后续任务。')
            if key == 'account':
                self.draft.update(workPassword='', hostname=data['server']['hostname'])
            self.custom.discard(key)
            self.record(title + '已完成')
            self.failed = ''
            self.queue.pop(0)
            if self.queue:
                self.next_step()
            elif key == 'faithful':
                self.record('忠实代理已部署')
                def checked(result):
                    if self.info is not data or self.status != '忠实代理已部署':
                        return
                    if result.get('authorized') is False:
                        self.record('忠实代理已部署   ·   请在 VPS 终端完成 Claude 授权，再到维护模式接入网关')
                    elif result.get('authorized') is not True:
                        self.record('忠实代理已部署   ·   未能确认 Claude 授权状态')
                    self.tick()
                WorkspaceRead(self.w, self.workspace_profile(data), AUTH, checked)
        self.call('deploy', dict(step=key, confirmed=True, **{k: self.draft[k] for k in fields}),
                  complete, title + f'   ·   剩余 {len(self.queue)} 项')

    def run(self, op):
        if self.pending:
            return
        if op == 'keys':
            return self.w.open_keys()
        if not self.info:
            return self.w.require_connection('执行维护操作')
        server = self.info['server']
        if op == 'bind':
            if not self.info['faithful']['healthy'] or not self.info['key']:
                return self.w.message('请先部署忠实代理并验证 SSH 通道。')
            if self.confirm('转发将切换到此 VPS 上工作用户的 Claude Code。请确认已在 VPS 完成授权。'
                            '\n当前本机密钥继续有效，已有会话的远端检查点不会迁移。'):
                self.call('verify', {}, self.bind, '正在验证工作用户密钥')
            return
        if op == 'account.edit':
            if self.settings('account'):
                self.deploy('account')
            return
        if op == 'service':
            return self.service()
        if op == 'ip.apply':
            return self.network()
        if op == 'socks':
            return self.proxy()
        if op in ('rdp', 'resize'):
            size = QComboBox()
            size.addItems(SIZES)
            size.setCurrentText(self.preferences.value('resolution', '1280x800'))
            if op == 'resize' and not form(self.w, '远程桌面', [('分辨率', size)]):
                return
            if op == 'resize':
                self.preferences.setValue('resolution', size.currentText())
            width, height = map(int, size.currentText().split('x'))
            return self.call(op, dict(width=width, height=height), lambda _: None, '正在更新桌面连接')
        if op == 'terminal' and not server['statuses'].get('ssh'):
            return self.w.message('请先在部署模式中配置 SSH 安全通道。')
        if op == 'account':
            return self.call(op, {}, self.credentials, '正在读取账户信息')
        if op == 'terminal':
            return self.call(op, {}, lambda _: None, '正在连接 SSH 终端')

    @staticmethod
    def workspace_profile(data):
        return dict(kind='vps', host=data['host'], user=data['server']['username'],
                    port=data['port'], known=data['known'], key=data['key'], pin=data['fingerprint'])

    def bind(self, data):
        self.accept(data)
        if not data['faithful']['healthy'] or not data['key']:
            return self.w.message('目标服务未就绪，保留当前转发目标。')
        self.w.set_target(self.workspace_profile(data))

    def service(self):
        info = self.info['faithful']
        dlg = QDialog(self.w)
        dlg.setWindowTitle('忠实代理')
        dlg.setMinimumWidth(445)
        layout = box(dlg, gap=16, margin=22)
        row(layout, label('scfd-faithful.service', 'mono'), None, label(self.badges['faithful'].text(), 'good'))
        layout.addWidget(label("当前版本    " + (info['version'] or '尚未安装') + f"    ·    {info['slots']} 路并发", 'sub'))
        layout.addWidget(label("上一版本    " + (info['previous'] or '暂无'), 'sub'))
        def apply(action):
            dlg.accept()
            if action == 'update':
                if self.settings('faithful'):
                    self.deploy('faithful')
                return
            if self.w.engine.active:
                return self.w.message('仍有请求正在处理。')
            if self.confirm(f'将{titles[action]} VPS 端忠实代理，挂起的工具调用可能中断。'):
                self.call(action, dict(confirmed=True), self.accept, '正在' + titles[action] + '服务')
        titles = dict(start='启动', stop='停止', restart='重启', rollback='回滚')
        commands = []
        for op, symbol in [('start', 'play'), ('stop', 'square'), ('restart', 'refresh-cw'), ('rollback', 'history')]:
            b = button(titles[op], symbol, lambda k=op: apply(k))
            b.setEnabled(bool(info['previous'] if op == 'rollback' else info['installed']))
            commands.append(b)
        row(layout, *commands)
        row(layout, None, button('配置并部署', 'cloud-upload', lambda: apply('update'), 'main'))
        dlg.exec()

    def credentials(self, data):
        if not data.get('password'):
            reason = dict(needs_setup='请先打开网页创建 CloudCLI 账户。', account_exists='已有网页账户，未保存可查询的密码。',
                          unverified='保存的凭据未通过核验。')
            return self.w.message(reason.get(data.get('state'), '暂无可查询的账户。'))
        dlg = QDialog(self.w)
        dlg.setMinimumWidth(400)
        dlg.setWindowTitle('连接凭据')
        layout = box(dlg, gap=14, margin=22)
        for title, value in [('用户名', data.get('username', '')), ('密码', data['password'])]:
            field = edit(value, title == '密码')
            field.setReadOnly(True)
            row(layout, label(title, 'sub'), field, button('', 'copy', lambda s=value: self.w.copy(s, True),
                                                          'icon', '复制' + title))
        row(layout, None, button('关闭', action=dlg.accept))
        dlg.exec()

    def network(self):
        server = self.info['server']
        policy = server.get('ipPolicy') or {}
        ingress, egress = [QComboBox() for _ in range(2)]
        for item, current in [(ingress, policy.get('ingressIp', self.info['host'])),
                              (egress, policy.get('egressIp', server.get('observedEgressIp', '')))]:
            item.setEditable(True)
            item.addItems(server.get('assignedIps') or [])
            item.setCurrentText(current)
        incoming, outgoing = QCheckBox('锁定入口'), QCheckBox('锁定出口')
        incoming.setChecked(policy.get('lockIngress', False))
        outgoing.setChecked(policy.get('lockEgress', False))
        if form(self.w, '出入口 IP', [('入口 IP', ingress), ('', incoming), ('出口 IP', egress), ('', outgoing)],
                '验证并应用', '修改远端网络策略可能断开 SSH。请保留 VPS 控制台访问权限。'):
            settings = dict(ingressIp=ingress.currentText().strip(), egressIp=egress.currentText().strip(),
                            lockIngress=incoming.isChecked(), lockEgress=outgoing.isChecked(), sshPort=self.info['port'])
            self.call('ip.apply', dict(policy=settings, confirmed=True), self.accept, '正在验证并切换网络策略')

    def proxy(self):
        state = self.info['server'].get('socksEgress') or {}
        dlg = QDialog(self.w)
        dlg.setMinimumWidth(470)
        dlg.setWindowTitle('开发模式 · SOCKS5')
        layout = box(dlg, gap=14, margin=22)
        layout.addWidget(label(('已启用   ·   ' + (state.get('endpoint') or '')) if state.get('enabled') else '当前未启用', 'value'))
        address = edit(secret=True, hint='socks5://user:password@host:port')
        layout.addWidget(address)
        def execute(op):
            if op != 'disable' and not address.text().strip():
                return self.w.message('请输入代理地址。')
            if op != 'probe' and not self.confirm('将修改整台 VPS 的出口设置，可能中断当前连接。'):
                return
            dlg.accept()
            def result(data):
                if op == 'probe':
                    self.w.message(f"TCP   {data['tcp']}      UDP   {data['udp']}\n出口   {data.get('observedIp') or '未知'}")
                else:
                    self.accept(data)
            self.call('socks.' + op, dict(proxy=address.text().strip(), confirmed=True), result, '正在处理出口设置')
        row(layout, button('测试连接', action=lambda: execute('probe')), None,
            button('停用', action=lambda: execute('disable')), button('启用', 'plug', lambda: execute('enable'), 'main'))
        dlg.exec()
