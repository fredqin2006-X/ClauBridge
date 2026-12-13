"""ClauBridge desktop gateway, Qt tray and local administration."""
from pathlib import Path
import sys
import time
import winreg

from PySide6.QtCore import (Qt, QTimer, QSize, QRectF, QLockFile, QPropertyAnimation, QEasingCurve,
    QAbstractAnimation, Signal)
from PySide6.QtGui import (QColor, QFont, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QDialog, QFileDialog, QFormLayout,
    QFrame, QGraphicsOpacityEffect, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu,
    QMessageBox, QProgressBar, QPushButton, QSizePolicy, QSpinBox, QStackedWidget, QSystemTrayIcon,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget, QToolTip)

from engine import ADDRESS, Engine, PROFILE
from store import APP, DATA, Store, midnight, quota
from controls import GREEN, MUTED, RED, HERE, ICONS, icon, label, button, row, box, rule, stylesheet
from management import Management


RUN = r'Software\Microsoft\Windows\CurrentVersion\Run'
LEGACY_APP = 'SafeCodeGateway'
NAV = [('layout-dashboard', '网关总览'), ('chart-column', '用量统计'), ('key-round', 'API 密钥'),
       ('list-filter', '请求记录'), ('server', '服务器连接'),
       ('list-checks', '部署模式'), ('wrench', '维护模式')]


def logo():
    """Brand mark: two linked rings on a teal gradient tile — a bridge between client and model."""
    image = QPixmap(96, 96)
    image.fill(Qt.transparent)
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.Antialiasing)
        gradient = QLinearGradient(0, 0, 96, 96)
        gradient.setColorAt(0.0, QColor('#1ac2a4'))
        gradient.setColorAt(0.55, QColor('#0f9b8d'))
        gradient.setColorAt(1.0, QColor('#0a5f86'))
        painter.setPen(Qt.NoPen)
        painter.setBrush(gradient)
        painter.drawRoundedRect(0, 0, 96, 96, 25, 25)
        painter.setBrush(QColor(255, 255, 255, 26))
        painter.drawEllipse(QRectF(52, -30, 100, 100))
        painter.setBrush(Qt.NoBrush)
        pen = QPen(QColor('#ffffff'))
        pen.setWidth(9)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.translate(48, 48)
        painter.rotate(-45)
        painter.drawRoundedRect(QRectF(-31, -15, 38, 30), 15, 15)
        painter.drawRoundedRect(QRectF(-7, -15, 38, 30), 15, 15)
    return QIcon(image)


def table(headers, stretch=0, height=37):
    obj = QTableWidget(0, len(headers))
    obj.setHorizontalHeaderLabels(headers)
    obj.setShowGrid(False)
    obj.setFocusPolicy(Qt.NoFocus)
    obj.setSelectionBehavior(QTableWidget.SelectRows)
    obj.setEditTriggers(QTableWidget.NoEditTriggers)
    obj.verticalHeader().hide()
    obj.verticalHeader().setDefaultSectionSize(height)
    header = obj.horizontalHeader()
    header.setDefaultAlignment(Qt.AlignVCenter | Qt.AlignLeft)
    header.setSectionResizeMode(QHeaderView.ResizeToContents)
    header.setSectionResizeMode(stretch, QHeaderView.Stretch)
    header.setMinimumSectionSize(70)
    return obj


def cell(obj, i, j, value, color=None):
    it = QTableWidgetItem(str(value))
    if color:
        it.setForeground(QColor(color))
    obj.setItem(i, j, it)


def when(stamp, fmt='%m-%d %H:%M'):
    return time.strftime(fmt, time.localtime(stamp)) if stamp else '暂无'


def progress(style=''):
    bar = QProgressBar()
    bar.setObjectName(style)
    bar.setTextVisible(False)
    bar.setValue(0)
    return bar


def card(gap=10, margin=16):
    """A flat surface block used to group related content."""
    frame = QFrame()
    frame.setObjectName('card')
    return frame, box(frame, gap=gap, margin=margin)


def stat(title, color, symbol):
    frame = QFrame()
    frame.setObjectName('stat')
    frame.setStyleSheet(f'QFrame#stat {{ border-top: 3px solid {color}; }}')
    layout = box(frame, gap=5, margin=14)
    badge = QLabel()
    badge.setPixmap(icon(symbol, color).pixmap(17, 17))
    row(layout, label(title, 'statTitle'), None, badge)
    value = label('0', 'metric')
    layout.addWidget(value)
    return frame, value


class Segments(QWidget):
    """Inline segmented control. Replaces popup combos so nothing can render clipped."""

    currentIndexChanged = Signal(int)

    def __init__(self, items):
        super().__init__()
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(2)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        for index, text in enumerate(items):
            item = QPushButton(text)
            item.setObjectName('seg')
            item.setCheckable(True)
            item.setCursor(Qt.PointingHandCursor)
            if index == 0:
                item.setChecked(True)
            self.group.addButton(item, index)
            line.addWidget(item)
        self.group.idClicked.connect(self.currentIndexChanged)

    def currentIndex(self):
        return self.group.checkedId()


class Plot(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumSize(315, 100)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)
        self.data = []

    def load(self, since, width, count, rows):
        values = {i: (n, err) for i, n, err in rows}
        self.data = [(when(since+i*width, '%m-%d' if width == 86400 else '%H:%M'),
                      *values.get(i, (0, 0))) for i in range(count)]
        self.update()

    def mouseMoveEvent(self, event):
        index = int((event.position().x()-35)*len(self.data) / (self.width()-42))
        if 0 <= index < len(self.data):
            t, n, err = self.data[index]
            QToolTip.showText(event.globalPosition().toPoint(), f'{t}    {n} 次请求    {err} 次失败', self)

    def paintEvent(self, event):
        if not self.data:
            return
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setFont(QFont('Segoe UI', 9))
            h = self.height()-37
            dx = (self.width()-42)/len(self.data)
            top = max(4, (max(n for _, n, _ in self.data)+3)//4*4)
            for i in range(5):
                y = 10 + h*i/4
                p.setPen(QColor('#788994'))
                p.drawText(QRectF(0, y-10, 29, 20), Qt.AlignRight | Qt.AlignVCenter, str(top*(4-i)//4))
                p.setPen(QColor('#e9edef'))
                p.drawLine(35, int(y), self.width()-7, int(y))
            for i, (t, n, err) in enumerate(self.data):
                x = 35 + dx*(i+.5)
                w = min(32, dx*.68)
                for total, color in ((n, '#119783'), (err, '#ee9966')):
                    if total:
                        height = max(2, h*total/top)
                        p.setPen(Qt.NoPen)
                        p.setBrush(QColor(color))
                        p.drawRoundedRect(QRectF(x-w/2, 10+h-height, w, height), 2, 2)
                if i % max(1, round(len(self.data)/7)) == 0:
                    p.setPen(QColor('#657887'))
                    p.drawText(QRectF(x-23, h+14, 46, 20), Qt.AlignCenter, t)


class Window(QMainWindow):
    def __init__(self, store):
        super().__init__()
        self.store = store
        self.engine = Engine(store)
        self.profile = store.profile() or PROFILE.copy()
        self.setWindowTitle(APP)
        self.setWindowIcon(logo())
        self.resize(1060, 734)
        self.setMinimumSize(946, 655)
        canvas = QWidget()
        canvas.setObjectName('root')
        self.setCentralWidget(canvas)
        layout = box(canvas, False, 0)
        side = QFrame()
        side.setObjectName('rail')
        side.setFixedWidth(186)
        layout.addWidget(side)
        rail = box(side, gap=5, margin=14)
        rail.addSpacing(8)
        mark = label()
        mark.setPixmap(self.windowIcon().pixmap(34, 34))
        brand = box(gap=0)
        brand.addWidget(label(APP, 'brand'))
        brand.addWidget(label('忠实代理网关', 'small'))
        row(rail, mark, brand, None, gap=10)
        rail.addSpacing(28)
        self.nav = []
        for i, (name, title) in enumerate(NAV):
            if i == 5:
                rail.addSpacing(12)
                rail.addWidget(label('   服务器管理', 'small'))
                rail.addSpacing(2)
            b = button('  ' + title, name, lambda n=i: self.select(n), 'nav')
            b.setCheckable(True)
            b.setIconSize(QSize(18, 18))
            rail.addWidget(b)
            self.nav.append(b)
        rail.addStretch()
        self.state = label('', 'good')
        self.activity = label('', 'small')
        rail.addWidget(rule())
        rail.addSpacing(9)
        rail.addWidget(self.state)
        rail.addWidget(self.activity)
        rail.addSpacing(5)
        content = box(margin=22, gap=14)
        layout.addLayout(content, 1)
        self.title = label('', 'title')
        self.note = label('', 'small')
        self.start_stop = button('', action=self.toggle)
        self.start_stop.setMinimumWidth(103)
        self.start_stop.setMaximumWidth(122)
        self.start_stop.setFixedHeight(34)
        self.ops = Management(self)
        row(content, self.title, None, self.note, button('', 'refresh-cw', self.refresh, 'icon', '刷新数据'),
            self.start_stop, self.ops.link)
        self.alert = label('', 'warn', True)
        self.alert.hide()
        content.addWidget(self.alert)
        content.addWidget(rule())
        self.pages = QStackedWidget()
        content.addWidget(self.pages, 1)
        for render in (self.home, self.usage, self.keys, self.logs, self.settings,
                       self.ops.deployment, self.ops.maintenance):
            panel = QWidget()
            self.pages.addWidget(panel)
            render(box(panel, gap=14))
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        menu = QMenu(self)
        menu.addAction('打开 ' + APP, self.restore)
        self.tray_action = menu.addAction('启动网关', self.toggle)
        menu.addAction('管理 API 密钥', self.open_keys)
        menu.addSeparator()
        menu.addAction('退出网关', self.quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.tray_click)
        self.tray.show()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(1500)
        self.engine.start()
        # Always land on the server connection page first. Keep the saved login,
        # optionally connect automatically, and never offer in-app server switching.
        self.select(4)
        if self.profile.get('auto_login') and (self.profile.get('password') or self.profile.get('key')):
            QTimer.singleShot(450, self.auto_connect)

    def auto_connect(self):
        if self.running() or not (self.profile.get('password') or self.profile.get('key')):
            return
        self.engine.start()
        self.select(0)

    def home(self, layout):
        self.upstream = label('', 'value')
        strip, top = card(gap=8, margin=16)
        row(top, label('本机地址', 'sub'), label(ADDRESS, 'mono'),
            button('', 'copy', lambda: self.copy(ADDRESS), 'icon', '复制网关地址'), None,
            label('上游', 'small'), self.upstream)
        layout.addWidget(strip)
        body = box(vertical=False, gap=16)
        server_frame, server = card(gap=9, margin=16)
        self.host = label('', 'value')
        self.ssh = label('', 'small')
        row(server, label('远程服务器', 'section'), None, self.ssh)
        self.host.setTextInteractionFlags(Qt.TextSelectableByMouse)
        server.addWidget(self.host)
        self.system = label('', 'small')
        server.addWidget(self.system)
        self.mem, self.disk = progress(), progress('blue')
        self.mem_text, self.disk_text = label('', 'small'), label('', 'small')
        for title, text, bar in [('内存', self.mem_text, self.mem), ('磁盘', self.disk_text, self.disk)]:
            row(server, label(title, 'sub'), None, text)
            server.addWidget(bar)
        self.services = label('', 'small', True)
        server.addWidget(self.services)
        server.addStretch()
        quick_frame, quick = card(gap=10, margin=16)
        quick.addWidget(label('快捷操作', 'section'))
        quick.addWidget(self.tile('用量统计', 'chart-column', 'Token、请求趋势与订阅额度', lambda: self.select(1)))
        quick.addWidget(self.tile('签发密钥', 'key-round', '为客户端创建本机访问密钥', self.edit_key))
        quick.addWidget(self.tile('请求记录', 'list-filter', '查看最近 50 次消息请求', lambda: self.select(3)))
        quick.addWidget(self.tile('维护模式', 'wrench', '远程桌面、终端与服务器服务', lambda: self.select(6)))
        quick.addStretch()
        body.addWidget(server_frame, 3)
        body.addWidget(quick_frame, 2)
        layout.addLayout(body, 4)
        row(layout, label('最近请求', 'section'), None,
            button('更多记录', action=lambda: self.select(3), style='action'))
        self.recent = self.log_table()
        self.recent.setMinimumHeight(95)
        layout.addWidget(self.recent, 3)

    @staticmethod
    def tile(title, symbol, detail, action):
        button_ = QPushButton('  ' + title + '\n  ' + detail)
        button_.setObjectName('tile')
        button_.setCursor(Qt.PointingHandCursor)
        button_.setIcon(icon(symbol, GREEN))
        button_.setIconSize(QSize(22, 22))
        button_.setMinimumHeight(62)
        button_.clicked.connect(lambda: action())
        return button_

    def usage(self, layout):
        stats = box(vertical=False, gap=14)
        self.numbers = []
        for title, color, symbol in [('今日请求', '#0f8f76', 'list-filter'),
                                     ('请求成功率', '#3d7bf2', 'check-check'),
                                     ('输入 Token', '#7a6cf0', 'arrow-down'),
                                     ('输出 Token', '#d98324', 'arrow-up')]:
            frame, value = stat(title, color, symbol)
            stats.addWidget(frame, 1)
            self.numbers.append(value)
        layout.addLayout(stats)
        body = box(vertical=False, gap=16)
        chart_frame, chart = card(gap=10, margin=16)
        self.range = Segments(['1 小时', '24 小时', '7 天'])
        self.range.currentIndexChanged.connect(self.tick)
        row(chart, label('请求趋势', 'section'), None, self.range)
        self.plot = Plot()
        chart.addWidget(self.plot, 1)
        quota_frame, quota = card(gap=9, margin=16)
        row(quota, label('Claude 订阅额度', 'section'), None,
            button('选择快照', 'folder-open', self.pick_quota, 'action'))
        self.source = label('', 'small', True)
        quota.addWidget(self.source)
        self.quotas = []
        for text in ('5 小时窗口', '7 天窗口'):
            info, bar = label('', 'small'), progress()
            row(quota, label(text, 'value'), None, info)
            quota.addWidget(bar)
            self.quotas.append((info, bar))
        quota.addStretch()
        body.addWidget(chart_frame, 3)
        body.addWidget(quota_frame, 2)
        layout.addLayout(body, 4)
        table_frame, tbody = card(gap=8, margin=10)
        row(tbody, label('网关用量', 'section'), None, label('本机时间 · 缓存单列', 'small'))
        self.usage_table = table(['统计窗口', '请求', '成功', '输入', '输出', '缓存 Token', '平均耗时'], height=34)
        self.usage_table.setMinimumHeight(150)
        tbody.addWidget(self.usage_table, 1)
        layout.addWidget(table_frame, 3)
        budget_frame, budget = card(gap=6, margin=14)
        row(budget, label('本地每日请求上限', 'section'), None,
            button('管理密钥', 'key-round', self.open_keys, 'action'))
        self.budgets = label('', 'sub', True)
        budget.addWidget(self.budgets)
        layout.addWidget(budget_frame)

    def keys(self, layout):
        row(layout, label(ADDRESS, 'mono'), button('', 'copy', lambda: self.copy(ADDRESS), 'icon', '复制网关地址'),
            None, button('签发密钥', 'plus', self.edit_key, 'main'))
        frame, body = card(gap=8, margin=10)
        self.key_table = table(['名称', '密钥', '状态', '今日 / 上限', '上次使用', '操作'], height=48)
        body.addWidget(self.key_table)
        layout.addWidget(frame)
        layout.addWidget(label('本机回环访问 · 每日按系统时间 00:00 重置 · 密钥仅供同一用户使用', 'small'))
        self.key_state = None

    def log_table(self):
        return table(['时间', '密钥名称', 'HTTP', '输入', '输出', '缓存', '耗时'], 1)

    def logs(self, layout):
        self.filter = Segments(['全部', '成功', '失败'])
        self.filter.currentIndexChanged.connect(self.tick)
        row(layout, label('最近 50 次消息请求', 'sub'), None, self.filter)
        frame, body = card(gap=8, margin=10)
        self.history = self.log_table()
        body.addWidget(self.history)
        layout.addWidget(frame)
        layout.addWidget(label('仅保留统计信息，未保存消息和工具内容。', 'small'))

    def settings(self, layout):
        self.target = label('', 'value')
        current, top = card(gap=8, margin=16)
        row(top, label('当前服务器', 'section'), None, self.target)
        layout.addWidget(current)
        form_frame, body = card(gap=13, margin=18)
        body.addWidget(label('登录信息', 'section'))
        nas = self.store.profile('nas') or PROFILE
        form = QFormLayout()
        form.setHorizontalSpacing(24)
        form.setVerticalSpacing(13)
        self.hostname = QLineEdit(nas['host'])
        self.username = QLineEdit(nas['user'])
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(nas['port'])
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.password.setPlaceholderText('留空保留当前密码' if nas.get('password') else 'SSH 密码')
        for title, widget in [('服务器地址', self.hostname), ('SSH 端口', self.port),
                              ('用户名', self.username), ('密码', self.password)]:
            widget.setMaximumWidth(560)
            form.addRow(title, widget)
        body.addLayout(form)
        self.auto_login = QCheckBox('启动时自动连接（记住登录信息）')
        self.auto_login.setChecked(bool(nas.get('auto_login')))
        body.addWidget(self.auto_login)
        row(body, button('保存并连接', 'plug', self.configure, 'main'), None)
        layout.addWidget(form_frame)
        windows, body = card(gap=9, margin=16)
        body.addWidget(label('Windows', 'section'))
        self.auto = QCheckBox('登录 Windows 时启动并收入托盘')
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN) as registry:
                for name in (APP, LEGACY_APP):
                    try:
                        self.auto.setChecked(bool(winreg.QueryValueEx(registry, name)[0]))
                        break
                    except FileNotFoundError:
                        continue
        except OSError:
            pass
        self.auto.toggled.connect(self.autorun)
        body.addWidget(self.auto)
        self.login_note = label('登录信息由 Windows DPAPI 加密保存在本机。服务器在启动时确定；'
                                '网关运行期间不能更换，请先停止网关再修改。', 'small', True)
        body.addWidget(self.login_note)
        layout.addWidget(windows)
        layout.addStretch()

    def configure(self):
        nas = self.store.profile('nas') or PROFILE
        profile = dict(nas, host=self.hostname.text().strip(), port=self.port.value(),
                       user=self.username.text().strip(), password=self.password.text() or nas['password'],
                       auto_login=self.auto_login.isChecked())
        changed = any(profile[k] != nas[k] for k in ('host', 'port', 'user'))
        if not all(profile[k] for k in ('host', 'user', 'password')) or (changed and not self.password.text()):
            return self.message('请填写地址、用户名和密码。变更主机或用户时需重新输入密码。')
        self.set_target(profile)

    def set_target(self, profile):
        if self.engine.active:
            return self.message('仍有请求正在处理，请在请求完成后保存。')
        self.store.save(profile)
        self.profile = profile
        self.password.clear()
        self.password.setPlaceholderText('留空保留当前密码')
        self.engine.halt()
        self.reconnect()
        self.select(0)

    def reconnect(self):
        if self.running():
            QTimer.singleShot(250, self.reconnect)
        else:
            self.engine.start()

    def autorun(self, enabled):
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN) as registry:
                if enabled:
                    cmd = f'"{sys.executable}"'
                    if not getattr(sys, 'frozen', False):
                        cmd += f' "{Path(__file__).resolve()}"'
                    winreg.SetValueEx(registry, APP, 0, winreg.REG_SZ, cmd + ' --tray')
                for name in ((LEGACY_APP,) if enabled else (APP, LEGACY_APP)):
                    try:
                        winreg.DeleteValue(registry, name)
                    except FileNotFoundError:
                        pass
        except OSError:
            self.auto.blockSignals(True)
            self.auto.setChecked(not enabled)
            self.auto.blockSignals(False)
            self.message('无法更新 Windows 登录启动设置')

    def pick_quota(self):
        path = QFileDialog.getOpenFileName(self, 'Safe Code 订阅额度快照', '', 'JSON (*.json)')[0]
        if path:
            if not self.local_quota(path):
                return self.message('没有可读取的 Safe Code 额度数据')
            self.profile['snapshot'] = path
            self.store.save(self.profile)
            self.tick()

    @staticmethod
    def local_quota(path):
        try:
            if path and Path(path).is_file() and Path(path).stat().st_size < 65536:
                return quota(Path(path).read_bytes())
        except OSError:
            pass
        return {}

    def edit_key(self, key=None):
        dialog = QDialog(self)
        dialog.setWindowTitle('编辑密钥' if key else '签发密钥')
        dialog.setMinimumWidth(400)
        layout = box(dialog, margin=22)
        name = QLineEdit(key['name'] if key else '')
        name.setMaxLength(35)
        name.setPlaceholderText('应用或设备名称')
        limit = QSpinBox()
        limit.setRange(0, 10000000)
        limit.setSpecialValueText('不限')
        limit.setValue(key['daily'] if key else 0)
        layout.addWidget(label('密钥名称', 'value'))
        layout.addWidget(name)
        layout.addWidget(label('每日请求上限', 'value'))
        layout.addWidget(limit)
        layout.addSpacing(9)
        confirm = button('保存' if key else '签发并复制', 'check', dialog.accept, 'main')
        confirm.setEnabled(bool(name.text().strip()))
        name.textChanged.connect(lambda s: confirm.setEnabled(bool(s.strip())))
        row(layout, None, button('取消', action=dialog.reject), confirm)
        if dialog.exec():
            if key:
                self.store.change(key['id'], name.text(), limit.value(), key['enabled'])
            else:
                self.copy(self.store.issue(name.text(), limit.value()), True)
            self.tick()

    def key_action(self, key, action):
        kid = key['id']
        if action == 'copy':
            self.copy(self.store.secret(kid), True)
        elif action == 'pencil':
            self.edit_key(key)
        elif action == 'trash-2':
            if QMessageBox.warning(self, '撤销密钥', f'永久撤销 “{key["name"]}” 后，使用它的客户端将无法继续请求。'
                                   '\n该操作无法撤销。', QMessageBox.Ok | QMessageBox.Cancel,
                                   QMessageBox.Cancel) == QMessageBox.Ok:
                self.store.revoke(kid)
        else:
            self.store.change(kid, key['name'], key['daily'], not key['enabled'])
        self.tick()

    def copy(self, text, secret=False):
        if not text:
            return
        clip = QApplication.clipboard()
        clip.setText(text)
        self.note.setText('密钥已复制 · 30 秒后清除' if secret else '地址已复制')
        if secret:
            QTimer.singleShot(30000, lambda: clip.clear() if clip.text() == text else None)
        QTimer.singleShot(3200, self.note.clear)

    def load_keys(self, keys):
        state = [tuple(k) for k in keys]
        if self.key_state == state:
            return
        self.key_state = state
        obj = self.key_table
        obj.setRowCount(0)
        obj.setRowCount(len(keys))
        for i, key in enumerate(keys):
            status = '已撤销' if key['revoked'] else '启用' if key['enabled'] else '已停用'
            cell(obj, i, 0, key['name'])
            cell(obj, i, 1, key['hint'], MUTED)
            cell(obj, i, 2, status, GREEN if key['enabled'] else MUTED)
            cell(obj, i, 3, f'{key["used"]} / {key["daily"] or "不限"}')
            cell(obj, i, 4, when(key['last']))
            if key['revoked']:
                continue
            actions = QWidget()
            controls = box(actions, False, 3)
            toggle = ('pause', '停用') if key['enabled'] else ('play', '启用')
            for action, tip in [('copy', '复制密钥'), ('pencil', '编辑'), toggle, ('trash-2', '永久撤销')]:
                controls.addWidget(button('', action, lambda k=key, a=action: self.key_action(k, a), 'icon', tip))
            obj.setCellWidget(i, 5, actions)

    def update_usage(self):
        local = self.local_quota(self.profile.get('snapshot'))
        windows = local or self.engine.stats.get('quota', {})
        if windows:
            self.source.setText(('本地文件' if local else 'NAS 快照') + '  ·  '
                                + when(next(iter(windows.values()))[2], '%Y-%m-%d %H:%M:%S'))
        else:
            self.source.setText('暂无 Claude 订阅额度快照。')
        for (info, bar), key in zip(self.quotas, ('five_hour', 'seven_day')):
            if key in windows:
                used, reset, _, stale = windows[key]
                info.setText(('快照已过期  ·  ' if stale else '') + f'已用 {used:g}%  ·  重置 {when(reset)}')
                bar.setValue(round(used))
                bar.show()
            else:
                bar.hide()
                info.setText('无数据')
        self.usage_table.setRowCount(3)
        for i, (period, since) in enumerate([('今天', midnight()), ('近 5 小时', time.time()-18000),
                                             ('近 7 天', time.time()-604800)]):
            t = self.store.metrics(since, 3600)[0]
            for j, value in enumerate([period, t['n'], t['ok'], f"{t['i']:,}", f"{t['o']:,}",
                                       f"{t['c']:,}", f"{t['ms']/1000:.2f} s"]):
                cell(self.usage_table, i, j, value)
        keys = [k for k in self.store.keys() if k['enabled']]
        self.budgets.setText('   ·   '.join(f'{k["name"]}  {k["used"]} / {k["daily"] or "不限"}'
                                           for k in keys[:4]) or '没有启用的密钥')

    def tick(self):
        engine = self.engine
        state = engine.status
        self.state.setText('  ●  ' + state)
        self.state.setStyleSheet('color: ' + (GREEN if state == '运行中' else '#a26522'))
        self.activity.setText(f'   {engine.active} 个请求处理中')
        self.tray.setToolTip(APP + ' · ' + state)
        page = self.pages.currentIndex()
        self.alert.setText(engine.detail)
        self.alert.setVisible(bool(engine.detail) and page < 5)
        self.start_stop.setVisible(page < 5)
        self.ops.link.setVisible(page >= 5)
        if page >= 5:
            self.ops.tick()
            return
        vps = self.profile.get('kind') == 'vps'
        self.upstream.setText('Claude Code' if vps else 'DeepSeek')
        name = self.profile['host']
        self.target.setText(self.target.fontMetrics().elidedText(name, Qt.ElideMiddle, 286))
        self.target.setToolTip(name)
        locked = self.running()
        for widget in (self.hostname, self.username, self.port, self.password, self.auto_login):
            widget.setEnabled(not locked)
        running = self.running()
        text = '停止网关' if running else '启动网关'
        self.tray_action.setText(text)
        self.start_stop.setText(text)
        self.start_stop.setObjectName('soft' if running else 'main')
        self.start_stop.setIcon(icon('square' if running else 'play', GREEN if running else 'white'))
        self.start_stop.style().unpolish(self.start_stop)
        self.start_stop.style().polish(self.start_stop)
        if page == 2:
            return self.load_keys(self.store.keys())
        if page == 1:
            totals = self.store.metrics(midnight(), 3600)[0]
            success = f'{100*totals["ok"]/totals["n"]:.1f}%' if totals['n'] else '--'
            for item, value in zip(self.numbers, (f'{totals["n"]:,}', success,
                                                  f'{totals["i"]:,}', f'{totals["o"]:,}')):
                item.setText(value)
            step, count = [(120, 30), (3600, 24), (86400, 7)][self.range.currentIndex()]
            end = midnight() if step == 86400 else int(time.time())//step*step
            start = end-(count-1)*step
            self.plot.load(start, step, count, self.store.metrics(start, step)[1])
            return self.update_usage()
        if page == 4:
            return
        totals, _, recent = self.store.metrics(midnight(), 3600)
        if page == 0:
            self.update_server(engine.stats)
            obj = self.recent
        else:
            obj = self.history
            if self.filter.currentIndex():
                recent = [r for r in recent if (200 <= r['code'] < 300) == (self.filter.currentIndex() == 1)]
        obj.setRowCount(len(recent))
        for i, r in enumerate(recent):
            code = r['code']
            values = [when(r['at'], '%m-%d %H:%M:%S'), r['name'], code or '处理中',
                      r['input'], r['output'], r['cache'], f"{r['ms']/1000:.2f} s"]
            for j, v in enumerate(values):
                cell(obj, i, j, v, (GREEN if code == 200 else RED) if j == 2 else None)

    def update_server(self, stats):
        address = f"{self.profile['host']}:{self.profile['port']}"
        self.host.setText(self.host.fontMetrics().elidedText(address, Qt.ElideMiddle, 260))
        self.host.setToolTip(address)
        if not stats:
            self.system.setText('暂无服务器数据')
            for item in (self.mem_text, self.disk_text, self.ssh, self.services):
                item.clear()
            self.mem.setValue(0)
            self.disk.setValue(0)
            return
        self.ssh.setText(f"SSH  {stats['ping']} ms")
        self.system.setText(f"{stats['kernel']}  ·  {stats['cores']} 核  ·  负载 {stats['load']}")
        for t, b, size, free, scale in [(self.mem_text, self.mem, stats['mem'], stats['free'], 1024**2),
                                        (self.disk_text, self.disk, stats['disk'], stats['available'], 1024**3)]:
            t.setText(f'{(size-free)/scale:.1f} / {size/scale:.1f} GiB')
            b.setValue(round(100*(size-free)/size))
        self.services.setText('     '.join(k + ('  正常' if v == 'healthy' else '  异常')
                                          for k, v in stats['health'].items()))

    def refresh(self):
        if self.pages.currentIndex() >= 5:
            return self.ops.refresh()
        self.engine.refresh.set()
        self.tick()

    def select(self, n):
        self.title.setText('配置开发环境' if n == 5 else NAV[n][1])
        for i, b in enumerate(self.nav):
            b.setChecked(n == i)
            b.setIcon(icon(NAV[i][0], GREEN if i == n else MUTED))
        previous = self.pages.currentIndex()
        self.pages.setCurrentIndex(n)
        if n != previous:
            self.fade_in(self.pages.widget(n))
        self.tick()

    def fade_in(self, page):
        effect = getattr(page, '_fade', None)
        if effect is None:
            effect = QGraphicsOpacityEffect(page)
            effect.setOpacity(1.0)
            page.setGraphicsEffect(effect)
            page._fade = effect
        animation = QPropertyAnimation(effect, b'opacity', self)
        animation.setDuration(170)
        animation.setStartValue(0.0)
        animation.setEndValue(1.0)
        animation.setEasingCurve(QEasingCurve.OutCubic)
        animation.start(QAbstractAnimation.DeleteWhenStopped)
        self._page_animation = animation

    def message(self, text):
        QMessageBox.information(self, APP, text)

    def running(self):
        return bool(self.engine.thread and self.engine.thread.is_alive())

    def toggle(self):
        if self.engine.active:
            return self.message('仍有请求正在处理，请在请求完成后停止。')
        if self.running():
            self.engine.halt()
        elif self.profile.get('password') or self.profile.get('key'):
            self.engine.start()
        else:
            self.restore()
            self.select(4)
        self.tick()

    def restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def open_keys(self):
        self.restore()
        self.select(2)

    def tray_click(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.restore()

    def closeEvent(self, event):
        event.ignore()
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.hide()
        else:
            self.showMinimized()

    def quit(self):
        if self.engine.active:
            return self.message('仍有请求正在处理，请在请求完成后退出。')
        if not self.ops.shutdown():
            return
        self.engine.halt()
        self.tray.hide()
        QApplication.quit()


def self_check(app):
    import tempfile
    from PySide6.QtCore import QEventLoop
    from management import STEPS
    with tempfile.TemporaryDirectory() as folder:
        window = Window(Store(Path(folder), None))
        window.setAttribute(Qt.WA_DontShowOnScreen)
        window.show()
        for i in range(len(NAV)):
            window.select(i)
            app.processEvents()
            if window.pages.currentIndex() != i or window.grab().isNull():
                return 4
        window.close()
        window.tray.hide()
        ops = window.ops
        errors = []
        window.message = errors.append
        results = []
        for request in ('check', 'quit'):
            loop = QEventLoop()
            def receive(data):
                results.append(data)
                loop.quit()
            ops.call(request, {}, receive, request)
            QTimer.singleShot(8000, loop.quit)
            loop.exec()
            if errors or ops.pending:
                return 5
        ops.process.waitForFinished(3000)
        return 0 if results[0]['steps'] == list(STEPS) and results[1] and not errors else 6


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP)
    app.setApplicationDisplayName(APP)
    app.setQuitOnLastWindowClosed(False)
    app.setStyle('Fusion')
    app.setStyleSheet(stylesheet())
    if '--self-check' in sys.argv:
        return self_check(app)
    DATA.mkdir(exist_ok=True, parents=True)
    lock = QLockFile(str(DATA / 'desktop.lock'))
    if not lock.tryLock(150):
        client = QLocalSocket()
        # An earlier gateway can still own the same profile during an upgrade.
        for name in (APP, LEGACY_APP):
            client.connectToServer(name)
            if client.waitForConnected(1000):
                return 0
            client.abort()
        QMessageBox.warning(None, APP, '无法唤回正在运行的网关，请从系统托盘打开。')
        return 1
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.UserAccessOption)
    server.listen(APP)
    window = Window(Store())

    def show_existing():
        while server.hasPendingConnections():
            server.nextPendingConnection().close()
        window.restore()

    server.newConnection.connect(show_existing)
    if '--tray' not in sys.argv or not QSystemTrayIcon.isSystemTrayAvailable() or not (
            window.profile.get('password') or window.profile.get('key')):
        window.show()
    app.aboutToQuit.connect(window.engine.halt)
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
