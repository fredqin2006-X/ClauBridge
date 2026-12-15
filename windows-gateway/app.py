"""ClauBridge desktop gateway, Qt tray and local administration."""
from pathlib import Path
import sys
import time
import winreg

from PySide6.QtCore import (Qt, QTimer, QSize, QPoint, QPointF, QRect, QRectF, QLockFile, QEasingCurve,
    QVariantAnimation, Signal)
from PySide6.QtGui import (QColor, QFont, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog,
    QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu,
    QMessageBox, QProgressBar, QPushButton, QSizePolicy, QSpinBox, QStackedWidget, QSystemTrayIcon,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget, QToolTip)

from engine import ADDRESS, Engine
from store import APP, DATA, Store, midnight
from subscription import USAGE, WorkspaceRead, current_windows
from controls import GREEN, MUTED, RED, HERE, ICONS, icon, label, button, row, box, rule, stylesheet
from management import Management


RUN = r'Software\Microsoft\Windows\CurrentVersion\Run'
LEGACY_APP = 'SafeCodeGateway'
NAV = [('layout-dashboard', '网关总览'), ('chart-column', '用量统计'), ('key-round', 'API 密钥'),
       ('list-filter', '请求记录'), ('server', '连接设置'),
       ('list-checks', '部署模式'), ('wrench', '维护模式')]
SETTINGS = 4          # The only place where the administrator connection is configured.
SERVER_PAGES = (5, 6)  # Deployment and maintenance require that connection.
LOCKED = '#aab8bf'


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


def cell(obj, i, j, value, color=None, tooltip=None):
    it = QTableWidgetItem(str(value))
    if color:
        it.setForeground(QColor(color))
    if tooltip:
        it.setToolTip(tooltip)
    obj.setItem(i, j, it)


class batched:
    """Fill a table without re-measuring every ResizeToContents column after each cell.

    With live resizing each setItem() costs about 1 ms, so a 50-row log stalled the UI for 300 ms.
    """

    def __init__(self, obj):
        self.obj = obj

    def __enter__(self):
        header = self.obj.horizontalHeader()
        self.modes = [header.sectionResizeMode(i) for i in range(header.count())]
        for i, mode in enumerate(self.modes):
            if mode == QHeaderView.ResizeToContents:
                header.setSectionResizeMode(i, QHeaderView.Interactive)
        self.obj.setUpdatesEnabled(False)
        return self.obj

    def __exit__(self, *_):
        header = self.obj.horizontalHeader()
        for i, mode in enumerate(self.modes):
            if mode == QHeaderView.ResizeToContents:
                header.setSectionResizeMode(i, mode)
        self.obj.setUpdatesEnabled(True)


def fill(obj, rows):
    """Replace table contents only when they changed. Cells hold text, color and optional tooltip."""
    if getattr(obj, '_rows', None) == rows:
        return
    obj._rows = rows
    with batched(obj):
        obj.setRowCount(len(rows))
        for i, values in enumerate(rows):
            for j, values_for_cell in enumerate(values):
                cell(obj, i, j, *values_for_cell)


def token_cells(output, thinking, cache, written, read=None):
    if written is None:
        read = written = 0
    elif read is None:
        read = cache - written
    split = f'缓存读取 {read:,}\n缓存写入 {written:,}'
    if cache > read + written:
        split += f'\n旧版未区分 {cache - read - written:,}'
    detail = f'已报告的思考 Token（含在输出内） {thinking:,}' if thinking is not None else '未报告思考 Token'
    return [(f'{output:,}', None, detail), (f'{cache:,}', None, split)]


class Pages(QStackedWidget):
    """Stacked pages with a snapshot transition.

    Both pages are rendered once into pixmaps and a light overlay cross-fades and slides them.
    Nothing stays attached to the live widgets, so tables and hover effects keep repainting directly.
    """

    def __init__(self):
        super().__init__()
        self.cover = Transition(self)

    def snapshot(self):
        self.cover.finish()
        page = self.currentWidget()
        if page is None or not self.isVisible():
            return None
        if page.layout():
            page.layout().activate()
        root = self.window()
        return root.grab(QRect(self.mapTo(root, QPoint(0, 0)), self.size()))

    def play(self, old, forward):
        new = self.snapshot()
        if old is not None and new is not None:
            self.cover.play(old, new, 1 if forward else -1)


class Transition(QWidget):
    DURATION = 230
    DISTANCE = 22

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.hide()
        self.old = self.new = None
        self.t = 1.0
        self.direction = 1
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(self.DURATION)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(1.0)
        self.animation.setEasingCurve(QEasingCurve.OutCubic)
        self.animation.valueChanged.connect(self.step)
        self.animation.finished.connect(self.finish)

    def play(self, old, new, direction):
        self.old, self.new, self.direction, self.t = old, new, direction, 0.0
        self.setGeometry(self.parentWidget().rect())
        self.raise_()
        self.show()
        self.animation.start()

    def step(self, value):
        self.t = value
        self.update()

    def finish(self):
        if self.animation.state() == QVariantAnimation.Running:
            self.animation.stop()
        self.hide()
        self.old = self.new = None

    def paintEvent(self, event):
        if self.old is None:
            return
        with QPainter(self) as p:
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.drawPixmap(0, 0, self.old)
            # The old page fades out while drifting slightly away and the new one settles in.
            p.fillRect(self.rect(), QColor(244, 248, 249, round(255 * min(1.0, self.t * 1.6))))
            shift = self.DISTANCE * self.direction * (1 - self.t)
            p.setOpacity(self.t)
            p.drawPixmap(QPointF(0, shift), self.new)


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
        self.profile = store.profile() or {}
        self.reset_quota()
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
        self.locked = None
        for i, (name, title) in enumerate(NAV):
            if i == SETTINGS:
                rail.addSpacing(12)
                rail.addWidget(label('   服务器管理', 'railGroup'))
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
            self.start_stop)
        self.alert = label('', 'warn', True)
        self.alert.hide()
        content.addWidget(self.alert)
        content.addWidget(rule())
        self.pages = Pages()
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
        self.select(SETTINGS)
        if self.ops.auto_connect.isChecked():
            self.ops.connect(automatic=True)

    def home(self, layout):
        strip, top = card(gap=8, margin=16)
        row(top, label('本机地址', 'sub'), label(ADDRESS, 'mono'),
            button('', 'copy', lambda: self.copy(ADDRESS), 'icon', '复制网关地址'), None,
            label('上游', 'small'), label('Claude Code', 'value'))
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
        recent_frame, recent = card(gap=6, margin=10)
        line = row(recent, label('最近请求', 'section'), None,
                   button('更多记录', action=lambda: self.select(3), style='action'))
        line.setContentsMargins(6, 2, 0, 0)
        self.recent = self.log_table()
        self.recent.setMinimumHeight(80)
        recent.addWidget(self.recent, 1)
        layout.addWidget(recent_frame, 3)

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
        self.quota_refresh = button('', 'refresh-cw', self.refresh_quota, 'icon', '刷新 Claude 订阅额度')
        row(quota, label('Claude 订阅额度', 'section'), None, self.quota_refresh)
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
        row(tbody, label('网关用量', 'section'), None, label('本机时间 · 缓存读写合计', 'small'))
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
        self.ops.connection(layout)
        lower = box(vertical=False, gap=14)
        self.target = label('', 'value')
        current, top = card(gap=10, margin=16)
        row(top, label('网关转发目标', 'section'), None, self.target)
        top.addWidget(label('在维护模式的“忠实代理 → 接入网关”中切换。管理连接不改变转发目标。', 'small', True))
        self.effort_cap = QComboBox()
        self.effort_cap.addItem('跟随客户端', None)
        for name in ('low', 'medium', 'high'):
            self.effort_cap.addItem(name, name)
        self.effort_cap.setCurrentIndex(max(0, self.effort_cap.findData(self.store.effort_cap())))
        self.effort_cap.setToolTip('对所有本机密钥生效。只降低明确指定且超过上限的思考强度，已运行的工具链不受影响。')
        self.effort_cap.currentIndexChanged.connect(
            lambda _: self.store.set_effort_cap(self.effort_cap.currentData()))
        row(top, label('思考强度上限', 'value'), None, self.effort_cap)
        top.addStretch()
        row(top, button('部署模式', 'list-checks', lambda: self.select(5), 'soft'),
            button('维护模式', 'wrench', lambda: self.select(6), 'soft'), None)
        lower.addWidget(current, 3)
        windows, body = card(gap=9, margin=16)
        lower.addWidget(windows, 2)
        layout.addLayout(lower)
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
        body.addWidget(label('更换 EXE 位置后需重新设置此项。', 'small', True))
        body.addWidget(self.ops.auto_connect)
        body.addStretch()
        layout.addStretch()

    def set_target(self, profile):
        if self.engine.active:
            return self.message('仍有请求正在处理，请在请求完成后保存。')
        self.store.save(profile)
        self.profile = profile
        self.reset_quota()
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

    def reset_quota(self):
        self.quota_data = {}
        self.quota_pending = False
        self.quota_due = self.quota_retry = 0

    def refresh_quota(self):
        if not self.profile or self.quota_pending or time.monotonic() < self.quota_retry:
            return
        profile = self.profile
        self.quota_pending = True
        self.quota_refresh.setEnabled(False)
        self.source.setText('正在查询 Claude 订阅额度…')

        def received(data):
            if profile is not self.profile:
                return
            self.quota_pending = False
            self.quota_data = data
            self.quota_due = time.monotonic() + 60
            if data.get('error') == 'limited':
                retry = data.get('retry')
                self.quota_retry = time.monotonic() + (max(60, retry) if type(retry) is int else 300)
                self.quota_due = self.quota_retry
            self.show_quota()

        WorkspaceRead(self, profile, USAGE, received)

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
            if QMessageBox.warning(self, '删除密钥', f'永久删除 “{key["name"]}” 后，使用它的客户端将无法继续请求。'
                                   '\n历史请求将匿名保留。该操作无法撤销。', QMessageBox.Ok | QMessageBox.Cancel,
                                   QMessageBox.Cancel) == QMessageBox.Ok:
                secret = self.store.secret(kid)
                self.store.revoke(kid)
                if secret and QApplication.clipboard().text() == secret:
                    QApplication.clipboard().clear()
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
        with batched(self.key_table) as obj:
            obj.setRowCount(0)
            obj.setRowCount(len(keys))
            self.key_rows(obj, keys)

    def key_rows(self, obj, keys):
        for i, key in enumerate(keys):
            status = '启用' if key['enabled'] else '已停用'
            cell(obj, i, 0, key['name'])
            cell(obj, i, 1, key['hint'], MUTED)
            cell(obj, i, 2, status, GREEN if key['enabled'] else MUTED)
            cell(obj, i, 3, f'{key["used"]} / {key["daily"] or "不限"}')
            cell(obj, i, 4, when(key['last']))
            actions = QWidget()
            controls = box(actions, False, 3)
            toggle = ('pause', '停用') if key['enabled'] else ('play', '启用')
            for action, tip in [('copy', '复制密钥'), ('pencil', '编辑'), toggle, ('trash-2', '永久删除')]:
                controls.addWidget(button('', action, lambda k=key, a=action: self.key_action(k, a), 'icon', tip))
            obj.setCellWidget(i, 5, actions)

    def show_quota(self):
        data = self.quota_data
        windows = current_windows(data)
        self.quota_refresh.setEnabled(bool(self.profile) and not self.quota_pending
                                      and time.monotonic() >= self.quota_retry)
        if not self.profile:
            self.source.setText('尚未接入 VPS')
        elif self.quota_pending:
            self.source.setText('正在查询 Claude 订阅额度…')
        elif windows:
            self.source.setText('Claude  ·  ' + when(data['sample'], '%Y-%m-%d %H:%M:%S'))
        else:
            messages = {'login': '请在 VPS 检查 Claude 订阅登录状态',
                        'limited': '查询受限，稍后自动重试',
                        'ssh': '无法连接 VPS 工作账户',
                        'upstream': 'Claude 额度查询失败，稍后自动重试'}
            self.source.setText(messages.get(data.get('error'), '暂无有效的 Claude 订阅额度'))
        for (info, bar), key in zip(self.quotas, ('five_hour', 'seven_day')):
            if key in windows:
                used, reset = windows[key]
                info.setText(f'已用 {used:g}%' + (f'  ·  重置 {when(reset)}' if reset else ''))
                bar.setValue(round(used))
                bar.show()
            else:
                bar.hide()
                info.setText('无数据')

    def update_usage(self):
        if self.isVisible() and not self.isMinimized() and time.monotonic() >= self.quota_due:
            self.refresh_quota()
        self.show_quota()
        rows = []
        for period, since in [('今天', midnight()), ('近 5 小时', time.time()-18000),
                              ('近 7 天', time.time()-604800)]:
            t = self.store.metrics(since, 3600)[0]
            rows.append([(period, None), (t['n'], None), (t['ok'], None), (f"{t['i']:,}", None),
                         *token_cells(t['o'], t['thinking'], t['c'], t['cache_write'], t['cache_read']),
                         (f"{t['ms']/1000:.2f} s", None)])
        fill(self.usage_table, rows)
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
        self.lock_nav()
        if page >= SETTINGS:
            self.ops.tick()
        if page >= 5:
            return
        name = self.profile.get('host', '未接入 VPS')
        self.target.setText(self.target.fontMetrics().elidedText(name, Qt.ElideMiddle, 286))
        self.target.setToolTip(name)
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
        if page == SETTINGS:
            return
        totals, _, recent = self.store.metrics(midnight(), 3600)
        if page == 0:
            self.update_server(engine.stats)
            obj = self.recent
        else:
            obj = self.history
            if self.filter.currentIndex():
                recent = [r for r in recent if (200 <= r['code'] < 300) == (self.filter.currentIndex() == 1)]
        rows = []
        for r in recent:
            code = r['code']
            rows.append([(when(r['at'], '%m-%d %H:%M:%S'), None), (r['name'], None),
                         (code or '处理中', GREEN if code == 200 else RED), (r['input'], None),
                         *token_cells(r['output'], r['thinking'], r['cache'], r['cache_write']),
                         (f"{r['ms']/1000:.2f} s", None)])
        fill(obj, rows)

    def update_server(self, stats):
        address = f"{self.profile['host']}:{self.profile['port']}" if self.profile else '未接入 VPS'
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
        if self.pages.currentIndex() == 1:
            self.refresh_quota()
        self.engine.refresh.set()
        self.tick()

    def select(self, n):
        if n in SERVER_PAGES and not self.ops.info:
            return self.require_connection('进入' + NAV[n][1])
        self.show_page(n)

    def require_connection(self, action):
        """Deployment and maintenance only work on a connected server. Send the user to the one
        place where that connection is made instead of opening a page full of disabled controls."""
        if self.isHidden():
            self.restore()
        self.show_page(SETTINGS)
        self.ops.focus_login()
        busy = (self.ops.pending or {}).get('op') == 'connect'
        self.message(('服务器正在连接，请在连接完成后再' if busy else
                      '尚未连接服务器。请先在“连接设置”中填写登录信息并连接，再') + action + '。')

    def leave_server_pages(self):
        if self.pages.currentIndex() in SERVER_PAGES:
            self.show_page(SETTINGS)

    def show_page(self, n):
        previous = self.pages.currentIndex()
        animate = n != previous and self.isVisible() and not self.isMinimized()
        old = self.pages.snapshot() if animate else None
        self.title.setText('配置开发环境' if n == 5 else NAV[n][1])
        for b in self.nav:
            b.setChecked(False)
        self.nav[n].setChecked(True)
        self.pages.setCurrentIndex(n)
        self.paint_nav()
        self.tick()
        if animate:
            self.pages.play(old, n > previous)

    def paint_nav(self):
        current = self.pages.currentIndex()
        for i, b in enumerate(self.nav):
            locked = i in SERVER_PAGES and bool(self.locked)
            b.setIcon(icon(NAV[i][0], GREEN if i == current else LOCKED if locked else MUTED))

    def lock_nav(self):
        locked = not self.ops.info
        if locked == self.locked:
            return
        self.locked = locked
        for i in SERVER_PAGES:
            b = self.nav[i]
            b.setProperty('locked', locked)
            b.setToolTip('需先在“连接设置”中连接服务器' if locked else '')
            b.style().unpolish(b)
            b.style().polish(b)
        self.paint_nav()

    def message(self, text):
        QMessageBox.information(self, APP, text)

    def running(self):
        return bool(self.engine.thread and self.engine.thread.is_alive())

    def toggle(self):
        if self.engine.active:
            return self.message('仍有请求正在处理，请在请求完成后停止。')
        if self.running():
            self.engine.halt()
        elif self.profile:
            self.engine.start()
        else:
            self.restore()
            self.select(5)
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
        window = Window(Store(Path(folder)))
        window.setAttribute(Qt.WA_DontShowOnScreen)
        window.show()
        notes = []
        window.message = notes.append
        for i in range(len(NAV)):
            window.select(i)
            app.processEvents()
            expected = SETTINGS if i in SERVER_PAGES else i
            if window.pages.currentIndex() != expected or window.grab().isNull():
                return 4
            if i in SERVER_PAGES:
                window.show_page(i)
                app.processEvents()
                if window.grab().isNull():
                    return 4
        if len(notes) != len(SERVER_PAGES):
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
    if '--tray' not in sys.argv or not QSystemTrayIcon.isSystemTrayAvailable() or not window.profile:
        window.show()
    app.aboutToQuit.connect(window.engine.halt)
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
