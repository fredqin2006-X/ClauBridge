"""Exercise the actual SSH snippets without a real login or network traffic."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from subscription import AUTH, USAGE, current_windows, query


class SubscriptionTests(unittest.TestCase):
    def execute(self, script):
        out = StringIO()
        with redirect_stdout(out):
            exec(script, {})
        return json.loads(out.getvalue())

    def usage(self, status, data, retry=None):
        client = Mock()
        response = client.getresponse.return_value
        response.status = status
        response.getheader.return_value = retry
        response.read.return_value = json.dumps(data).encode()
        credentials = b'{"claudeAiOauth":{"accessToken":"private-test-value"}}'
        with patch.object(Path, 'read_bytes', return_value=credentials), \
                patch('http.client.HTTPSConnection', return_value=client) as https, \
                patch('time.time', return_value=1000):
            result = self.execute(USAGE)
        https.assert_called_once_with('api.anthropic.com', timeout=10)
        self.assertEqual(client.request.call_args.args, ('GET', '/api/oauth/usage'))
        self.assertEqual(client.request.call_args.kwargs['headers']['Authorization'], 'Bearer private-test-value')
        client.close.assert_called_once()
        self.assertNotIn('private-test-value', json.dumps(result))
        return result

    def test_ssh_only_returns_usage_and_reset_times(self):
        data = self.usage(200, dict(five_hour=dict(utilization=0, resets_at=None),
                                    seven_day=dict(utilization=17.5, resets_at='1970-01-01T01:00:00.123Z'),
                                    extra_usage={'text': 'private-test-value'}))
        self.assertEqual(data, dict(sample=1000, windows=dict(five_hour=[0, None], seven_day=[17.5, 3600])))
        self.assertEqual(current_windows(data, 1000), {'five_hour': (0, None), 'seven_day': (17.5, 3600)})
        self.assertEqual(current_windows(data, 1601), {})

    def test_invalid_or_expired_windows(self):
        data = self.usage(200, {'five_hour': {'utilization': True},
                                'seven_day': {'utilization': 2, 'resets_at': 'invalid'}})
        self.assertEqual(data, {'error': 'empty'})
        for invalid in ([-1, None], [None, None], [101, None], [2, 1000], [10, 'bad'], ['0', None]):
            self.assertEqual(current_windows(dict(sample=1000, windows={'five_hour': invalid}), 1000), {})

    def test_rate_limit_and_auth_errors(self):
        self.assertEqual(self.usage(429, {}, '240'), {'error': 'limited', 'retry': 240})
        self.assertEqual(self.usage(401, {}), {'error': 'login'})
        self.assertEqual(self.usage(302, {}), {'error': 'upstream'})
        with patch.object(Path, 'read_bytes', side_effect=FileNotFoundError):
            self.assertEqual(self.execute(USAGE), {'error': 'login'})
        with patch('subscription.Connection', side_effect=OSError('private')):
            self.assertEqual(query({}, USAGE), {'error': 'ssh'})

    def test_auth_status_does_not_return_account_details(self):
        for logged in (True, False, None):
            with patch('subprocess.run') as run:
                run.return_value.stdout = json.dumps({'loggedIn': logged, 'email': 'private'})
                self.assertEqual(self.execute(AUTH), {'authorized': logged})
                self.assertEqual(run.call_args.args[0][1:], ['auth', 'status', '--json'])
