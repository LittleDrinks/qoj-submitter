"""Challenge recovery through the public client and command interfaces."""
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from qoj_submitter.browser import open_page
from qoj_submitter.cli import execute, parser
from qoj_submitter.client import QojClient, QojError, SubmissionForm, UnknownSubmission


def response(status=200, text='ok', **headers):
    value = requests.Response()
    value.status_code = status
    value.url = 'https://qoj.ac/'
    value._content = text.encode()
    value.headers.update(headers)
    return value


class ChallengeHandoffTests(unittest.TestCase):
    def test_read_continues_after_browser_verification(self):
        session = requests.Session()
        session.get = Mock(side_effect=[response(403, **{'cf-mitigated': 'challenge'}), response()])
        verify = Mock()
        client = QojClient('https://qoj.ac', session=session, on_challenge=verify)
        self.assertEqual(client.get('/').text, 'ok')
        verify.assert_called_once_with('https://qoj.ac/')
        self.assertEqual(session.get.call_count, 2)

    def test_human_verification_has_a_separate_timeout_from_reads(self):
        clock = [0]
        session = requests.Session()
        session.get = Mock(side_effect=[response(403, **{'cf-mitigated': 'challenge'}), response()])
        def verify(_):
            clock[0] = 120
        with patch('time.monotonic', side_effect=lambda: clock[0]):
            client = QojClient('https://qoj.ac', session=session, on_challenge=verify)
            self.assertEqual(client.get('/').text, 'ok')
        self.assertGreater(session.get.call_args.kwargs['timeout'], 0)

    def test_upload_challenge_opens_browser_but_never_reposts(self):
        session = requests.Session()
        session.post = Mock(return_value=response(403, **{'cf-mitigated': 'challenge'}))
        verify = Mock()
        client = QojClient('https://qoj.ac', session=session, on_challenge=verify)
        form = SubmissionForm('https://qoj.ac/contest/1/problem/2', 'token', ['C++20'])
        with self.assertRaises(UnknownSubmission):
            client.submit(form, 'a.cpp', b'code', 'C++20', '1', recover_receipt=False)
        verify.assert_called_once_with(form.action)
        self.assertEqual(session.post.call_count, 1)

    def test_disabled_browser_preserves_challenge_error(self):
        session = requests.Session()
        session.get = Mock(return_value=response(403, **{'cf-mitigated': 'challenge'}))
        client = QojClient('https://qoj.ac', session=session)
        with self.assertRaisesRegex(QojError, 'Cloudflare'):
            client.get('/')
        self.assertEqual(session.get.call_count, 1)

    def test_terminal_login_reports_cloudflare_without_opening_a_browser(self):
        for method in ('GET', 'POST'):
            with self.subTest(method=method):
                session = requests.Session()
                challenge = response(403, **{'cf-mitigated': 'challenge'})
                form = response(text="<script>function submitLoginPost() {x={_token: 'abc'};}</script>")
                session.get = Mock(return_value=challenge if method == 'GET' else form)
                session.post = Mock(return_value=challenge)
                client = QojClient('https://qoj.ac', session=session)
                args = parser().parse_args(['login'])
                with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'XDG_DATA_HOME': root}), \
                        patch('qoj_submitter.cli.QojClient', return_value=client), \
                        patch('builtins.input', return_value='Tester') as username_prompt, \
                        patch('getpass.getpass', return_value='fixture-password') as password_prompt, \
                        patch('qoj_submitter.cli.open_page') as launch:
                    with self.assertRaises(QojError) as caught:
                        execute(args)
                username_prompt.assert_called_once()
                password_prompt.assert_called_once()
                launch.assert_not_called()
                self.assertIn('Cloudflare blocked the terminal login', str(caught.exception))
                self.assertIn('https://qoj.ac/login', str(caught.exception))
                self.assertEqual(session.get.call_count, 1)
                self.assertEqual(session.post.call_count, int(method == 'POST'))


class BrowserLaunchTests(unittest.TestCase):
    url = 'https://qoj.ac/contest/1/submissions'

    def test_wsl_uses_windows_default_browser(self):
        with patch('sys.stdin.isatty', return_value=True), patch('sys.platform', 'linux'), \
                patch('platform.release', return_value='6.18.33.2-microsoft-standard-WSL2'), \
                patch('shutil.which', return_value='/mnt/c/Windows/System32/rundll32.exe'), \
                patch('subprocess.Popen') as launch:
            open_page(self.url)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0], [
            '/mnt/c/Windows/System32/rundll32.exe', 'url.dll,FileProtocolHandler', self.url,
        ])

    def test_explicit_browser_gets_only_the_url(self):
        executable = os.path.abspath('Firefox Browser')
        with patch('sys.stdin.isatty', return_value=False), patch('subprocess.Popen') as launch:
            open_page(self.url, executable=executable)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0], [executable, self.url])

    def test_disabled_or_noninteractive_does_not_launch(self):
        with patch('sys.stdin.isatty', return_value=False), patch('subprocess.Popen') as launch:
            open_page(self.url)
            open_page(self.url, executable=sys.executable, disabled=True)
        launch.assert_not_called()

    def test_launcher_failure_leaves_manual_handoff_available(self):
        with patch('subprocess.Popen', side_effect=OSError):
            open_page(self.url, executable=sys.executable)


if __name__ == '__main__':
    unittest.main()
