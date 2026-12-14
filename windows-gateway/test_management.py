"""Isolated tests for the desktop management path. No SSH or model traffic."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QEventLoop, QTimer
from app import QApplication, Window, Qt, stylesheet
from build_remote import stage
from controls import HERE, ICONS
from desktop_profile import DesktopProfile
from management import OPS, STEPS, plan
from store import Store, seal


class ManagementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        cls.app.setStyleSheet(stylesheet())

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root)

    def window(self):
        w = Window(self.store)
        w.setAttribute(Qt.WA_DontShowOnScreen)
        w.message = Mock()
        w.ops.confirm = Mock(return_value=True)
        w.show()
        self.addCleanup(w.hide)
        self.addCleanup(w.tray.hide)
        return w

    def test_manager(self):
        target = os.environ.get('SCFD_TEST_OPS', str(OPS))
        commands = [dict(op='check'), dict(op='connect', host='127.0.0.1', user='test',
                    port=22, password='test'), dict(op='deploy', step='account'), dict(op='quit')]
        result = subprocess.run([target, '--stdio'], timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
            input=b''.join(json.dumps(c).encode()+b'\n' for c in commands), capture_output=True, check=True)
        check, blocked, offline, stop = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(check['value']['steps'], list(STEPS))
        self.assertEqual(len(check['value']['files']), 6)
        self.assertIn('独立 Ubuntu VPS', blocked['error'])
        self.assertIn('连接', offline['error'])
        self.assertTrue(stop['ok'])

    def test_gui_process(self):
        w = self.window()
        ops = w.ops
        ops.process.setProgram(os.environ.get('SCFD_TEST_OPS', str(OPS)))
        for op in ['check', 'quit']:
            loop = QEventLoop()
            reply = []
            def receive(data):
                reply.append(data)
                loop.quit()
            ops.call(op, {}, receive, 'test')
            QTimer.singleShot(6500, loop.quit)
            loop.exec()
            self.assertTrue(reply)
            if op == 'check':
                self.assertEqual(reply[0]['steps'], list(STEPS))
        ops.process.waitForFinished(2500)
        self.assertEqual(ops.process.exitCode(), 0)

    def test_legacy_route_is_not_loaded(self):
        legacy = seal(json.dumps(dict(host='lab.example.invalid', user='operator', password='synthetic')))
        with self.store.db() as db:
            db.executemany("INSERT INTO config VALUES(?,?)", [('ssh', legacy), ('nas', legacy)])
        self.assertIsNone(self.store.profile())
        w = self.window()
        self.assertEqual(w.engine.status, '待配置')
        self.assertIn('未接入 VPS', w.target.text())
        vps = dict(kind='vps', key='workspace-key', pin='test')
        self.store.save(vps)
        self.assertEqual(Store(self.root).profile(), vps)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT data FROM config WHERE name='nas'").fetchone()[0], legacy)

    def test_remembered_vps_login(self):
        login = dict(host='server.invalid', user='operator', port=2222,
                     password='synthetic-password-for-local-test')
        snapshot = dict(host=login['host'], port=login['port'],
                        server=dict(username='workspace', hostname='test', osName='Ubuntu'),
                        faithful=dict(slots=2))
        w = self.window()
        w.ops.call = Mock()
        ops = w.ops
        ops.host.setText(login['host'])
        ops.user.setText(login['user'])
        ops.port.setValue(login['port'])
        ops.password.setText(login['password'])
        ops.remember.setChecked(True)
        ops.connect()
        op, payload, connected, _ = w.ops.call.call_args.args
        self.assertEqual((op, payload), ('connect', login))
        self.assertFalse(ops.password.text())
        self.assertIsNone(self.store.profile('vps-login'))
        connected(snapshot)
        self.assertNotIn(login['password'].encode(), self.store.path.read_bytes())
        self.assertIsNone(self.store.profile())

        self.store = Store(self.root)
        self.assertEqual(self.store.profile('vps-login'), login)
        w = self.window()
        w.ops.call = Mock()
        ops = w.ops
        self.assertEqual(ops.host.text(), login['host'])
        self.assertEqual(ops.user.text(), login['user'])
        self.assertEqual(ops.port.value(), login['port'])
        self.assertFalse(ops.password.text())
        self.assertTrue(ops.remember.isChecked())
        self.assertIn('已保存', ops.password.placeholderText())
        ops.host.setText('other.invalid')
        self.assertNotIn('已保存', ops.password.placeholderText())
        ops.connect()
        w.ops.call.assert_not_called()
        w.message.assert_called_once()

        ops.host.setText(login['host'])
        ops.remember.setChecked(False)
        ops.connect()
        op, payload, connected, _ = w.ops.call.call_args.args
        self.assertEqual((op, payload), ('connect', login))
        connected(snapshot)
        self.assertIsNone(Store(self.root).profile('vps-login'))
        self.assertFalse(ops.auto_connect.isEnabled())

    def test_auto_connect_uses_only_remembered_endpoint(self):
        self.assertFalse(self.window().ops.auto_connect.isEnabled())
        login = dict(host='server.invalid', user='operator', port=2222, password='test')
        self.store.save_vps_login(login)
        with patch('management.Management.call') as call:
            ops = self.window().ops
            call.assert_not_called()
            ops.auto_connect.click()
            self.assertTrue(Store(self.root).profile('vps-login')['autoConnect'])
            ops = self.window().ops
            op, payload, connected, _ = call.call_args.args
            self.assertEqual((op, payload), ('connect', login))
            self.assertTrue(ops.auto_pending)
            connected(dict(host=login['host'], port=login['port'], faithful=dict(slots=2),
                           server=dict(username='workspace', hostname='test', osName='Ubuntu')))
            self.assertFalse(ops.auto_pending)
            self.assertIsNone(self.store.profile())
            ops.auto_connect.click()
            call.reset_mock()
            ops = self.window().ops
            call.assert_not_called()
            ops.auto_connect.click()
            ops.host.setText('other.invalid')
            self.assertFalse(ops.auto_connect.isChecked())
            ops.connect(automatic=True)
            call.assert_not_called()

    def test_auto_connect_never_confirms_new_fingerprint(self):
        self.store.save_vps_login(dict(host='server.invalid', user='operator', port=22,
                                       password='test', autoConnect=True))
        with patch('management.Management.call'):
            w = self.window()
        ops = w.ops
        ops.pending = {'op': 'connect'}
        with patch.object(ops, 'process') as process:
            process.canReadLine.side_effect = [True, False]
            process.readLine.return_value = b'{"trust":{"fingerprint":"unverified"}}'
            ops.read()
        ops.confirm.assert_not_called()
        w.message.assert_not_called()
        self.assertFalse(ops.auto_pending)
        self.assertIn('指纹', ops.status)
        self.assertFalse(ops.info)

    def test_deployment_checks_managed_workspace_authorization(self):
        w = self.window()
        w.profile = dict(host='forward.invalid')
        ops = w.ops
        data = dict(host='manager.invalid', port=2222, key='key', known='known', fingerprint='pin',
                    server=dict(username='workspace', osName='test', statuses={'faithful': True}))
        ops.call = lambda op, params, complete, title: complete(data)
        with patch('management.WorkspaceRead') as read:
            for auth, expected in [(True, '忠实代理已部署'), (False, '请在 VPS 终端'), (None, '未能确认')]:
                ops.queue = ['faithful']
                ops.next_step()
                _, profile, _, done = read.call_args.args
                self.assertEqual((profile['host'], profile['user']), ('manager.invalid', 'workspace'))
                done({'authorized': auth})
                if auth:
                    self.assertEqual(ops.status, expected)
                else:
                    self.assertIn(expected, ops.status)
            ops.queue = ['faithful']
            ops.next_step()
            ops.clear()
            read.call_args.args[-1]({'authorized': False})
            self.assertIn('已断开', ops.status)

    def test_quota_updates_on_visible_page_only(self):
        w = self.window()
        w.profile = dict(host='forward.invalid', snapshot='legacy.json')
        with patch('app.WorkspaceRead') as read:
            w.select(1)
            w.tick()
            read.assert_called_once()
            done = read.call_args.args[-1]
            done(dict(sample=int(time.time()), windows={'five_hour': [0, None], 'seven_day': [5, None]}))
            w.tick()
            self.assertIn('已用 0%', w.quotas[0][0].text())
            self.assertEqual(w.quotas[1][1].value(), 5)
            read.assert_called_once()
            w.quota_refresh.click()
            self.assertEqual(read.call_count, 2)
            old = read.call_args.args[-1]
            w.profile = dict(host='other.invalid')
            w.reset_quota()
            old({'error': 'login'})
            self.assertEqual(w.quota_data, {})
            w.hide()
            w.tick()
            self.assertEqual(read.call_count, 2)
            w.show()
            w.tick()
            self.assertEqual(read.call_count, 3)
            read.call_args.args[-1]({'error': 'limited', 'retry': 120})
            w.refresh()
            self.assertEqual(read.call_count, 3)
            self.assertIn('受限', w.source.text())
            self.assertFalse(w.quota_refresh.isEnabled())
            self.assertTrue(w.quotas[1][1].isHidden())

    def test_deploy_queue(self):
        w = self.window()
        ops = w.ops
        data = dict(host='test.invalid',port=22,server=dict(osName='test',statuses={},hostname='test'))
        ops.accept(data)
        sent = []
        def submit(op, fields, callback, title):
            key = fields['step']
            sent.append(key)
            if key == 'ssh':
                return ops.fail('synthetic failure')
            data['server']['statuses'][key] = True
            callback(data)
        ops.call = submit
        ops.deploy('faithful')
        self.assertEqual(sent, ['account','claude','ssh'])
        self.assertEqual(ops.failed, 'ssh')
        self.assertEqual(plan(['faithful'], data['server']['statuses']), ['ssh','faithful'])
        self.assertFalse(ops.queue)
        self.assertIsNone(self.store.profile())

    def test_layout(self):
        w = self.window()
        w.resize(946, 655)
        ops = w.ops
        self.assertFalse(hasattr(ops, 'link'))
        self.assertTrue(w.pages.widget(4).isAncestorOf(ops.host))
        for n in (5, 6):
            w.message.reset_mock()
            w.select(n)
            self.app.processEvents()
            self.assertEqual(w.pages.currentIndex(), 4)
            self.assertTrue(w.nav[4].isChecked())
            self.assertFalse(w.nav[n].isChecked())
            w.message.assert_called_once()
            self.assertIn('连接设置', w.message.call_args.args[0])
        self.assertTrue(w.nav[5].property('locked'))
        self.assertTrue(ops.connect_button.isVisibleTo(w))
        self.assertFalse(ops.disconnect_button.isVisibleTo(w))
        ops.accept(dict(host='test.invalid', port=22,
                        server=dict(osName='Ubuntu', statuses={}, hostname='test')))
        w.tick()
        self.assertFalse(w.nav[5].property('locked'))
        self.assertFalse(ops.host.isEnabled())
        self.assertTrue(ops.disconnect_button.isVisibleTo(w))
        for n in (5, 6):
            w.message.reset_mock()
            w.select(n)
            self.app.processEvents()
            self.assertEqual(w.pages.currentIndex(), n)
            w.message.assert_not_called()
            self.assertFalse(w.start_stop.isVisible())
            self.assertEqual(w.width(), 946)
        ops.clear()
        self.assertEqual(w.pages.currentIndex(), 4)
        self.assertTrue(w.nav[6].property('locked'))
        self.assertFalse(w.ops.actions['bind'][0].isEnabled())
        self.assertIn('chevron-down.svg', stylesheet())
        self.assertTrue((ICONS/'chevron-up.svg').exists())
        self.assertEqual(len(w.ops.rows), 8)
        self.assertFalse(any('codex' in k for k in w.ops.actions))

    def test_unconnected_actions_open_settings(self):
        w = self.window()
        w.ops.call = Mock()
        w.show_page(6)
        w.ops.run('rdp')
        w.ops.deploy()
        w.ops.refresh()
        w.ops.call.assert_not_called()
        self.assertEqual(w.pages.currentIndex(), 4)
        self.assertEqual(w.message.call_count, 3)

    def test_table_refresh_is_batched(self):
        w = self.window()
        kid = self.store.keys()[0]['id']
        with self.store.db() as db:
            db.executemany("INSERT INTO log(kid,at,code,ms,input,output,cache) VALUES(?,?,200,900,10,20,30)",
                           [(kid, 1700000000 + i) for i in range(60)])
        w.select(3)
        self.assertEqual(w.history.rowCount(), 50)
        before = w.history.item(0, 0)
        w.tick()
        self.assertIs(w.history.item(0, 0), before)
        header = w.history.horizontalHeader()
        self.assertEqual(header.sectionResizeMode(0), header.ResizeMode.ResizeToContents)

    def test_desktop_reversible(self):
        folder = self.root / 'client'
        folder.mkdir()
        original = b'{"entries":[],"appliedId":"original","hybridPointer":"previous"}'
        meta = folder / '_meta.json'
        meta.write_bytes(original)
        profile = DesktopProfile(self.root, folder)
        profile.apply(self.store.secret(1), 'claude-sonnet-4-6')
        updated = meta.read_bytes()
        entry = json.loads(updated)['entries'][-1]
        self.assertEqual(entry['name'], 'ClauBridge')
        config = json.loads((folder / (entry['id'] + '.json')).read_bytes())
        self.assertEqual(config['deploymentDisplayName'], 'ClauBridge')
        meta.write_bytes(b'{}')
        with self.assertRaises(ValueError):
            profile.restore()
        self.assertEqual(meta.read_bytes(), b'{}')
        meta.write_bytes(updated)
        profile.restore()
        self.assertEqual(meta.read_bytes(), original)
        self.assertEqual(list(folder.iterdir()), [meta])

    def test_vps_install_and_rollback(self):
        spec = importlib.util.spec_from_file_location('installer', HERE / 'manager/provision.py')
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, fcntl=Mock(), pwd=Mock()):
            spec.loader.exec_module(mod)
        mod.BASE, mod.UNIT = self.root/'missing', self.root/'test.service'
        mod.owner = Mock(return_value='workspace')
        mod.UNIT.write_text('# Unmanaged service\n')
        with self.assertRaisesRegex(ValueError, '未覆盖'):
            mod.handle(dict(action='inspect'))
        mod.UNIT.write_text('# SafeCode Gateway managed service\n')
        self.assertFalse(mod.handle(dict(action='inspect'))['healthy'])
        mod.BASE = self.root
        mod.system = Mock(return_value=True)
        mod.wait_ready = Mock()
        links = {}
        mod.release = lambda key: links.get(key, '')
        mod.point = lambda name, target: links.update({name:target})
        src = HERE.parent / 'safe-code-faithful-proxy-sourcecode/src/SafeCode.Core/Remote'
        stage(src, self.root)
        agent = (self.root / 'agent.py').read_text(encoding='utf-8')
        self.assertNotIn('codex', agent.lower())
        self.assertIn('def setup_claude(', agent)
        self.assertIn('def setup_ssh(', agent)
        files = {k: next((f/k).read_text(encoding='utf-8') for f in
                (self.root, HERE/'manager', HERE.parent/'gateway', src) if (f/k).exists()) for k in mod.FILES}
        self.assertIn('faithful_desktop.FaithfulBackend', files['desktop_gateway.py'])
        self.assertFalse(any('codex' in source.lower() for source in files.values()))
        with self.assertRaises(ValueError):
            mod.check_files({**files, '../other.py':''}, 2)
        with self.assertRaises(ValueError):
            mod.check_files(files, 10)
        mod.install(dict(action='install', files=files, slots=2), 'workspace')
        old = links['current']
        self.assertIn('User=workspace', mod.UNIT.read_text())
        self.assertIn('Description=ClauBridge faithful proxy', mod.UNIT.read_text())
        mod.install(dict(action='install', files=files, slots=4), 'workspace')
        self.assertEqual(links['previous'], old)
        mod.install(dict(action='rollback'), 'workspace')
        self.assertEqual(links['current'], old)
        mod.wait_ready.side_effect = [ValueError('synthetic failure'), None]
        with self.assertRaisesRegex(ValueError, '已恢复'):
            mod.install(dict(action='install', files=files, slots=3), 'workspace')
        self.assertEqual(links['current'], old)


if __name__ == '__main__':
    unittest.main()
