"""Local Windows tests. No network beyond loopback and no saved user profile."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from http.client import HTTPConnection
from io import BytesIO, StringIO
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app import QApplication, HERE, Window, Qt, QPushButton, QLabel, stylesheet
from engine import Connection, Handler, Meter, Server, VpsChannels
from store import Store, quota


class ChannelTests(unittest.TestCase):
    @staticmethod
    def channel():
        ch = Mock(closed=False, eof_received=False)
        ch.exit_status_ready.return_value = False
        return ch

    def wait_spare(self, pool):
        for _ in range(100):
            with pool.lock:
                if not pool.preparing:
                    return pool.spare
            threading.Event().wait(.01)
        self.fail('Channel preparation stalled')

    def test_one_shot_concurrent_channels(self):
        transport = Mock()
        transport.open_session.side_effect = self.channel_factory
        pool = VpsChannels(transport)
        self.addCleanup(pool.close)
        first = self.wait_spare(pool)
        first.exec_command.assert_called_once()
        with ThreadPoolExecutor(max_workers=4) as workers:
            used = list(workers.map(lambda _: pool.take(), range(4)))
        self.assertIn(first, used)
        self.assertEqual(len(set(used)), 4)
        spare = self.wait_spare(pool)
        self.assertNotIn(spare, used)
        pool.close()
        spare.close.assert_called_once()
        for channel in used:
            channel.close.assert_not_called()
        with self.assertRaises(EOFError):
            pool.take()

    def channel_factory(self, **kwargs):
        return self.channel()

    def test_discard_dead_spare_and_recover_from_prefetch_failure(self):
        transport = Mock()
        transport.open_session.side_effect = [OSError(), self.channel(), self.channel(),
                                              self.channel(), self.channel()]
        pool = VpsChannels(transport)
        self.addCleanup(pool.close)
        self.assertIsNone(self.wait_spare(pool))
        pool.take()
        stale = self.wait_spare(pool)
        stale.eof_received = True
        self.assertIsNot(pool.take(), stale)
        stale.close.assert_called_once()
        self.assertIsNotNone(self.wait_spare(pool))

    def test_close_during_prepare(self):
        transport, channel = Mock(), self.channel()
        resume, done = threading.Event(), threading.Event()
        transport.open_session.return_value = channel
        channel.exec_command.side_effect = lambda _: resume.wait(2)
        channel.close.side_effect = done.set
        pool = VpsChannels(transport)
        pool.close()
        resume.set()
        self.assertTrue(done.wait(2))
        self.assertIsNone(pool.spare)


class DesktopTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store(self.root)

    def test_issue_pause_revoke(self):
        key = self.store.issue('test')
        self.assertEqual(len(key), 43)
        self.assertNotIn(key.encode(), self.store.path.read_bytes())
        self.assertEqual(Store(self.root).secret(2), key)
        self.assertEqual(self.store.admit(key, False)[0], 200)
        self.store.change(2, 'new', 5, False)
        self.assertEqual(self.store.admit(key)[0], 401)
        self.store.change(2, 'new', 5, True)
        self.assertEqual(self.store.admit(key)[0], 200)
        self.store.revoke(2)
        self.store.change(2, 'new', 0, True)
        self.assertEqual(self.store.admit(key)[0], 401)
        self.assertIsNone(self.store.secret(2))

    def test_limit(self):
        key = self.store.issue('test', 3)
        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = list(pool.map(lambda _: self.store.admit(key)[0], range(10)))
        self.assertEqual(codes.count(200), 3)
        self.assertEqual(codes.count(429), 7)
        self.assertEqual(self.store.admit(self.store.secret(1))[0], 200)

    def test_meter(self):
        stream = (b'data: {"message":{"usage":{"input_tokens":5,"output_tokens":1}}}\n\n'
                  b'data: {"usage":{"output_tokens":20}}\n\ndata: {"type":"message_stop"}\n\n')
        target = BytesIO()
        meter = Meter(target)
        meter.write(b'Content-Type: text/event-stream\r\n\r\n')
        for n in range(0, len(stream), 7):
            meter.write(stream[n:n+7])
        self.assertTrue(target.getvalue().endswith(stream))
        self.assertEqual(meter.finish(), {'input_tokens': 5, 'output_tokens': 20})
        self.assertTrue(meter.done)

    def test_profile_and_quota(self):
        profile = dict(kind='vps', key='synthetic-workspace-key-path', user='fake', snapshot='legacy.json')
        self.store.save(profile)
        self.assertNotIn(profile['key'].encode(), self.store.path.read_bytes())
        self.assertEqual(self.store.profile(), profile)
        self.assertEqual(self.store.snapshot_path(), 'legacy.json')
        self.store.save_snapshot('new.json')
        self.assertEqual(Store(self.root).snapshot_path(), 'new.json')
        raw = json.dumps(dict(state='available', sampled_at=1000,
                              windows=dict(five_hour=dict(used=17.5, resets_at=1400), seven_day=dict(used=115))))
        self.assertEqual(quota(raw, 1100), {'five_hour': (17.5, 1400, 1000, False)})
        self.assertTrue(quota(raw, 1450)['five_hour'][3])
        self.assertEqual(quota('truncated'), {})

    def test_vps_inspection_executes_remote_statistics_script(self):
        (self.root / '.local/state/scfd-vps').mkdir(parents=True)
        proc = {
            '/proc/meminfo': 'MemTotal: 1024 kB\nMemAvailable: 512 kB\n',
            '/proc/uptime': '123.0 0.0\n',
        }

        def run(*argv):
            if argv[:2] == ('python3', '-IB'):
                return 'ok'
            self.assertEqual(argv[:2], ('python3', '-c'))
            output = StringIO()
            with patch.object(Path, 'home', return_value=self.root), \
                    patch.object(Path, 'read_text', autospec=True,
                                 side_effect=lambda path: proc[path.as_posix()]), \
                    patch('os.getloadavg', return_value=(0.5, 0.0, 0.0), create=True), \
                    redirect_stdout(output):
                exec(argv[2], {})
            return output.getvalue()

        stats = Connection.inspect(Mock(run=run))
        self.assertEqual(stats['load'], 0.5)
        self.assertEqual(stats['uptime'], 123)
        self.assertEqual(list(stats['health'].values()), ['healthy'])

    def test_http(self):
        key = self.store.issue('http', 1)
        with Server(('127.0.0.1', 0), Handler) as server:
            server.store = self.store
            server.local_key = 'internal'
            server.busy = lambda n: None
            server.with_tools = True
            server.service_key = 'synthetic'
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for headers, code in [({}, 401), ({'x-api-key': key, 'Authorization': 'Bearer '+key}, 401),
                                      ({'x-api-key': key}, 400), ({'Authorization': 'Bearer '+key}, 429)]:
                    with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as client:
                        client.request('POST', '/v1/messages', b'{}', headers)
                        response = client.getresponse()
                        self.assertEqual(response.status, code)
                        response.read()
            finally:
                server.shutdown()
                thread.join(3)
        self.assertEqual(self.store.metrics(0, 3600)[2][0]['code'], 400)

    def test_navigation_and_tray(self):
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        app.setStyleSheet(stylesheet())
        window = Window(self.store)
        window.setAttribute(Qt.WA_DontShowOnScreen)
        window.resize(946, 655)
        window.show()
        self.assertEqual(window.windowTitle(), 'ClauBridge')
        self.assertIn('ClauBridge', window.tray.toolTip())
        self.assertEqual(window.tray.contextMenu().actions()[0].text(), '打开 ClauBridge')
        brand = window.findChild(QLabel, 'brand')
        self.assertEqual(brand.text(), 'ClauBridge')
        self.assertGreaterEqual(brand.width(), brand.fontMetrics().horizontalAdvance(brand.text()))
        self.assertFalse(any('收入托盘' in item.text() for item in window.findChildren(QPushButton)))
        window.message = Mock()
        for index, nav in enumerate(window.nav):
            nav.click()
            app.processEvents()
            expected = 4 if index in (5, 6) else index
            self.assertEqual(window.pages.currentIndex(), expected)
            self.assertTrue(window.nav[expected].isChecked())
        self.assertEqual(window.message.call_count, 2)
        window.ops.info = dict(host='test.invalid', port=22, server=dict(osName='Ubuntu', statuses={}))
        for index in (5, 6):
            window.nav[index].click()
            app.processEvents()
            self.assertEqual(window.pages.currentIndex(), index)
            self.assertTrue(window.nav[index].isChecked())
        window.ops.info = {}
        window.close()
        app.processEvents()
        self.assertFalse(window.isVisible())
        window.tray.contextMenu().actions()[0].trigger()
        app.processEvents()
        self.assertTrue(window.isVisible())
        self.assertTrue(window.tray.isVisible())
        window.tray.hide()
        window.hide()


if __name__ == '__main__':
    unittest.main()
