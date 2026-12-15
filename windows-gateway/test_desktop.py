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

from app import QApplication, HERE, Window, Qt, QPushButton, QLabel, stylesheet, token_cells
from engine import Connection, Engine, Handler, Meter, Server, VpsChannels, VpsLink
import continuity
import local
import wire
from store import Store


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

    def test_reconnect_requires_same_service_before_sending(self):
        link = VpsLink({'pin': 'pinned'}, threading.Event())
        self.addCleanup(link.close)
        with patch('engine.Connection') as create, patch('engine.VpsChannels') as pool:
            first, second, changed = [Mock() for _ in range(3)]
            create.return_value.__enter__.side_effect = [first, second, changed]
            first.run.return_value = second.run.return_value = 'a' * 43
            changed.run.return_value = 'b' * 43
            link.connect()
            first.connection.get_transport.return_value.is_active.return_value = False
            self.assertIs(link.take(), pool.return_value.take.return_value)
            self.assertEqual(create.call_count, 2)
            second.connection.get_transport.return_value.is_active.return_value = False
            with self.assertRaisesRegex(ValueError, 'credential changed'):
                link.take()
            self.assertEqual(pool.return_value.take.call_count, 1)
            self.assertEqual(link.secret, 'a' * 43)

    def test_statistics_failure_does_not_close_link(self):
        engine = Engine(Mock())
        link, ssh = Mock(), Mock()
        link.connect.return_value = ssh, Mock()
        ssh.inspect.side_effect = [RuntimeError('private'), {'health': {'忠实代理': 'healthy'}}]
        engine.refresh = Mock()
        def wait(seconds):
            if seconds == 1:
                engine.stop.set()
            return True
        engine.refresh.wait.side_effect = wait
        engine.monitor(link)
        self.assertEqual(engine.status, '运行中')
        self.assertEqual(ssh.inspect.call_count, 2)
        link.close.assert_not_called()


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
        self.assertEqual(len(self.store.keys()), 1)
        replacement = self.store.issue('replacement', 1)
        self.assertEqual(self.store.keys()[0]['used'], 0)
        self.assertEqual(self.store.admit(replacement)[0], 200)
        self.assertEqual(self.store.metrics(0, 3600)[2][-1]['name'], '已删除密钥')

    def test_upgrade_purges_revoked_keys_without_losing_stats(self):
        token = self.store.secret(1)
        _, ticket = self.store.admit(token)
        with self.store.db() as db:
            db.execute("PRAGMA user_version=0")
            db.execute("UPDATE keys SET secret=NULL,hash=NULL,enabled=0")
        upgraded = Store(self.root)
        upgraded.finish(ticket, 200, 15, {'input_tokens': 3})
        self.assertEqual(upgraded.keys(), [])
        self.assertEqual(upgraded.admit(token)[0], 401)
        total, _, recent = upgraded.metrics(0, 3600)
        self.assertEqual((total['n'], total['i'], recent[0]['kid']), (1, 3, None))
        with upgraded.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM keys').fetchone()[0], 0)

    def test_delete_last_key_does_not_reimport_legacy_file(self):
        folder = self.root / 'legacy'
        folder.mkdir()
        token = 'x' * 43
        (folder / 'client.key').write_text(token)
        store = Store(folder)
        self.assertEqual(store.secret(1), token)
        store.revoke(1)
        self.assertEqual(Store(folder).keys(), [])
        self.assertEqual(store.admit(token)[0], 401)

    def test_limit(self):
        key = self.store.issue('test', 3)
        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = list(pool.map(lambda _: self.store.admit(key)[0], range(10)))
        self.assertEqual(codes.count(200), 3)
        self.assertEqual(codes.count(429), 7)
        self.assertEqual(self.store.admit(self.store.secret(1))[0], 200)

    def test_optional_effort_cap(self):
        self.assertIsNone(self.store.effort_cap())
        self.store.set_effort_cap('medium')
        self.assertEqual(Store(self.root).effort_cap(), 'medium')
        with self.assertRaises(ValueError):
            self.store.set_effort_cap('invalid')
        for effort, expected in [('low', 'low'), ('medium', 'medium'), ('high', 'medium'),
                                 ('xhigh', 'medium'), ('max', 'medium'), ('other', 'other'), (None, None)]:
            request = dict(messages=[dict(content=wire.blocks('hello'))], model='original')
            if effort:
                request['output_config'] = dict(effort=effort)
            local.limit_effort(request, self.store.effort_cap)
            self.assertEqual(request.get('output_config', {}).get('effort'), expected)
            self.assertEqual(request['model'], 'original')
        request = dict(messages=[dict(content=[dict(type='tool_result')])], output_config=dict(effort='high'))
        local.limit_effort(request, self.store.effort_cap)
        self.assertEqual(request['output_config']['effort'], 'high')
        self.store.set_effort_cap(None)
        self.assertIsNone(Store(self.root).effort_cap())

    def test_compaction_proof_after_restart(self):
        key = continuity.digest('backend-key-session')
        cache = continuity.Sessions(self.store)
        turn = cache.turn(key)
        assistant = dict(role='assistant', content='answer')
        messages = [dict(role='user', content='hello'), assistant,
                    dict(role='user', content=[dict(type='text',
                        text='CRITICAL: Respond with TEXT ONLY. Do NOT call any tools. '
                        'Your task is to create a detailed summary of the conversation so far in <summary>.')])]
        turn.prefix(messages)
        reply = '<summary>private text</summary>'
        record = continuity.Response(turn, False)
        record.receive(json.dumps(dict(stop_reason='end_turn', content=[dict(type='text', text=reply)])).encode())
        record.finish()
        expected = wire.advance(turn.last_input, 'assistant', reply)
        self.assertNotIn(expected.encode(), self.store.path.read_bytes())
        self.assertNotIn('private text', self.store.read_continuity(key))
        restarted = continuity.Sessions(Store(self.root))
        self.assertIsNone(restarted.turn(continuity.digest('other-key')).previous.summary)
        turn = restarted.turn(key)
        wrapper = 'This session is being continued from a previous conversation that ran out of context.'
        wrapper += '\n\nSummary:\nprivate text\nContinue.\n'
        request = dict(model='claude-haiku-5-5', max_tokens=200, messages=[
            dict(role='user', content=wrapper), assistant, dict(role='user', content='after restart')])
        self.assertEqual(wire.project(turn.unwrap(request), continuity=turn)['_prefix'], expected)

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

    def test_cache_split_and_thinking_with_legacy_logs(self):
        key = self.store.secret(1)
        with self.store.db() as db:
            db.execute('ALTER TABLE log DROP COLUMN cache_write')
            db.execute('ALTER TABLE log DROP COLUMN thinking')
            db.execute('INSERT INTO log VALUES(1,1,1,200,1,1,1,17)')
        store = Store(self.root)
        meter = Meter(BytesIO())
        meter.write(b'Content-Type: text/event-stream\r\n\r\n')
        meter.write(b'data: {"message":{"usage":{"cache_read_input_tokens":91,"cache_creation_input_tokens":5}}}\n\n')
        meter.write(b'data: {"usage":{"output_tokens":20,"output_tokens_details":{"thinking_tokens":13}}}\n\n')
        meter.write(b'data: {"type":"message_stop"}\n\n')
        store.finish(store.admit(key)[1], 200, 123, meter.finish())
        totals, _, recent = store.metrics(0, 3600)
        self.assertEqual((totals['o'], totals['thinking'], totals['c']), (21, 13, 113))
        self.assertEqual((totals['cache_read'], totals['cache_write']), (91, 5))
        self.assertIsNone(recent[1]['cache_write'])
        self.assertEqual(recent[0]['cache'], 96)
        tips = token_cells(21, 13, 113, 5, 91)
        self.assertIn('13', tips[0][2])
        self.assertIn('旧版未区分 17', tips[1][2])

    def test_bash_replay_after_restart(self):
        key = continuity.digest('isolated')
        turn = continuity.Sessions(self.store).turn(key)
        user = dict(role='user', content=wire.blocks('task'))
        turn.unwrap(dict(system=r' - Primary working directory: E:\private dir', messages=[user]))
        turn.prefix([user])
        call = dict(type='tool_use', id='fixture', name='Bash',
                    input=dict(command='cd "/e/private dir" && echo sample'))
        turn.completed('tool_use', '', [call])
        self.assertNotIn('private dir', self.store.read_continuity(key))
        restored = continuity.Sessions(Store(self.root)).turn(key)
        replay = dict(call, input=dict(command='echo sample'))
        history = [user, dict(role='assistant', content=[replay]), dict(role='user', content=wire.blocks('next'))]
        expected = wire.advance(turn.last_input, 'assistant', [call])
        self.assertEqual(restored.prefix(history), expected)
        self.assertNotEqual(continuity.Sessions(self.store).turn(b'other').prefix(history), expected)
        replay['id'] = 'another'
        self.assertNotEqual(continuity.Sessions(self.store).turn(key).prefix(history), expected)

    def test_profile(self):
        profile = dict(kind='vps', key='synthetic-workspace-key-path', user='fake', snapshot='legacy.json')
        self.store.save(profile)
        self.assertNotIn(profile['key'].encode(), self.store.path.read_bytes())
        self.assertEqual(self.store.profile(), profile)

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
        self.assertNotIn('quota', stats)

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
        self.assertIsNone(window.effort_cap.currentData())
        window.effort_cap.setCurrentText('medium')
        self.assertEqual(self.store.effort_cap(), 'medium')
        window.effort_cap.setCurrentIndex(0)
        self.assertIsNone(self.store.effort_cap())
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
