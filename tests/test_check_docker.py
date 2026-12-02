"""Run with: python -m unittest discover -s tests -v (Python standard library only)."""
import argparse
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from urllib.parse import parse_qs, urlparse


SCRIPT = Path(__file__).resolve().parents[1] / 'check_scripts' / 'check_docker'
CHECK = {'__name__': 'docker_check_test'}
exec(compile(SCRIPT.read_text(encoding='utf-8'), str(SCRIPT), 'exec'), CHECK)


def frame(payload, stream=1):
    return bytes([stream, 0, 0, 0]) + len(payload).to_bytes(4, 'big') + payload


def container(state='running', logs=b'', tty=False, log_status=200):
    started = datetime.now(timezone.utc) - timedelta(hours=2)
    return {'State': {'Status': state, 'StartedAt': started.strftime('%Y-%m-%dT%H:%M:%S.123456789Z')},
            'Config': {'Tty': tty}, 'logs': logs, 'log_status': log_status}


class ScriptFormatTests(unittest.TestCase):
    def test_linux_shebang_and_line_endings(self):
        raw = SCRIPT.read_bytes()
        self.assertEqual(raw.split(b'\n', 1)[0], b'#!/usr/bin/env python3')
        self.assertNotIn(b'\r', raw, 'Linux executable must use LF line endings')

    @unittest.skipUnless(os.name == 'posix', 'Direct shebang execution requires POSIX')
    def test_direct_execution_through_shebang(self):
        # Installation sets the executable bit; reproduce that without changing the source.
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / 'check_docker'
            executable.write_bytes(SCRIPT.read_bytes())
            executable.chmod(0o755)
            result = subprocess.run([str(executable), '--help'], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('--logs-since', result.stdout)


class LogDecoderTests(unittest.TestCase):
    def counts(self, payload, tty=False, response_class=io.BytesIO):
        return CHECK['count_log_events'](response_class(payload), tty,
                                         CHECK['parse_log_pattern'](CHECK['DEFAULT_ERROR_PATTERN']),
                                         CHECK['parse_log_pattern'](CHECK['DEFAULT_WARNING_PATTERN']))

    def test_interleaved_partial_lines_and_utf8(self):
        utf8 = 'WARNING: сеть'.encode()
        payload = frame(b'ER') + frame(utf8[:-1], 2) + frame(b'ROR failed\n') + frame(utf8[-1:] + b'\n', 2)
        self.assertEqual(self.counts(payload), (1, 1))

    def test_short_reads(self):
        class ShortReader(io.BytesIO):
            def read(self, size=-1):
                return super().read(min(size, 3))
        self.assertEqual(self.counts(frame(b'ERROR\nWARN\n'), response_class=ShortReader), (1, 1))

    def test_tty_colors_word_boundaries_and_precedence(self):
        payload = b'INFO terror unwarned\n\x1b[31mERROR\x1b[0m warning\nWARN: slow\nfatal: stopped'
        self.assertEqual(self.counts(payload, tty=True), (2, 1))

    def test_declared_severity_wins_over_payload_keywords(self):
        payload = (b"2026-12-02 17:00:00 [check_worker] INFO: {'warning': None, 'critical': None}\n"
                   b'{"level":"info","message":"no errors or warnings"}\n'
                   b'{"severity":"warning","message":"error counter is zero"}\n'
                   b'{"log":{"level":"error"},"message":"failed"}\n')
        self.assertEqual(self.counts(payload, tty=True), (1, 1))

    def test_worker_info_job_from_production(self):
        line = '''INFO:root:b'{"id": 3468, "command": "check_website", "address": "nnplus.ru", "state": 0, "updatedon": "2026-12-02 18:25:43", "visual": false, "first_check": false, "warning": "1", "critical": "2"}'\n'''
        payload = line.encode()
        self.assertEqual(self.counts(payload, tty=True), (0, 0))
        self.assertEqual(self.counts(frame(payload)), (0, 0))

    def test_unstructured_keywords_are_not_severity(self):
        payload = (b'No errors or warnings\n'
                   b'{"warning": "1", "critical": "2"}\n'
                   b'Job result contains ERROR: remote server unavailable\n'
                   b'{"message":"ERROR: a monitored check failed"}\n')
        self.assertEqual(self.counts(payload, tty=True), (0, 0))

    def test_recognized_prefixes_and_real_severities(self):
        payload = (b'ERROR:root:request failed\n'
                   b'WARNING:root:retrying\n'
                   b'2026-12-02 18:25:43 [check_worker] ERROR: request failed\n'
                   b'2026-12-02T18:25:43.123456789Z [WARNING] retrying\n'
                   b'2026/12/02 18:25:43 [error] 123: upstream failed\n'
                   b'Traceback (most recent call last):\n')
        self.assertEqual(self.counts(payload, tty=True), (4, 2))

    def test_truncated_or_invalid_frame_is_not_ok(self):
        for payload in (b'\x01', frame(b'ERROR')[:-1], b'badhead!'):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.counts(payload)

    def test_window_validation(self):
        for value, seconds in [('300', 300), ('30', 30), ('900', 900), ('3600', 3600), ('86400', 86400)]:
            self.assertEqual(CHECK['parse_log_window'](value), seconds)
        for value in ('0', '-1', '1.5', 'bad', '30s', '5m', '1h', '1d'):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                CHECK['parse_log_window'](value)


class DockerCliTests(unittest.TestCase):
    """Exercise CLI parsing, HTTP protocol, worker threads, return codes and perfdata."""
    def setUp(self):
        self.containers = {'worker-1': container(), 'worker-2': container()}
        self.requests = []
        scenario = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                url = urlparse(self.path)
                scenario.requests.append(url)
                status = 200
                if url.path == '/containers/json':
                    payload = [{'Names': ['/' + name]} for name in scenario.containers]
                else:
                    _, _, name, operation = url.path.split('/')
                    entry = scenario.containers.get(name)
                    if not entry:
                        status, payload = 404, {'message': 'No such container'}
                    elif operation == 'json':
                        payload = {key: entry[key] for key in ('State', 'Config')}
                    else:
                        status = entry['log_status']
                        payload = entry['logs'] if status == 200 else b'logging driver does not support reading'
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def run_check(self, *args):
        proc = subprocess.run([sys.executable, str(SCRIPT), '--connection',
                               '127.0.0.1:{}'.format(self.server.server_port), *args],
                              capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.stderr, '')
        return proc.returncode, proc.stdout.strip()

    def test_healthy_summary_and_all_metrics(self):
        code, output = self.run_check('--containers', 'worker-1', 'worker-2')
        message, metrics = output.split('|')
        self.assertEqual(code, 0)
        self.assertEqual(message, 'OK: all containers running; no error or warning log entries')
        self.assertNotIn('worker-', message)
        for name in self.containers:
            self.assertRegex(metrics, 'uptime_' + name + r'=\d+s;;;0;')
            self.assertIn('log_events_' + name + '=0;;;0;', metrics)
        self.assertEqual(len(metrics.split()), 2 * len(self.containers))

    def test_nonrunning_states_are_critical(self):
        for state in ('exited', 'paused', 'restarting', 'dead', 'created'):
            with self.subTest(state=state):
                self.containers['worker-1']['State']['Status'] = state
                code, output = self.run_check('--containers', 'worker-1')
                self.assertEqual(code, 2)
                self.assertIn('worker-1 state is ' + state, output)
                self.assertIn('uptime_worker-1=0s', output)

    def test_warning_alone_is_critical(self):
        self.containers['worker-1']['logs'] = frame(b'WARN slow\n', 2)
        code, output = self.run_check()
        self.assertEqual(code, 2)
        self.assertIn('worker-1: 0 error(s), 1 warning(s)', output)
        self.assertNotIn('worker-2', output.split('|')[0])
        self.assertIn('log_events_worker-1=1;', output)

    def test_errors_and_warnings_and_common_window(self):
        self.containers['worker-1']['logs'] = frame(b'ERROR failed\nWARNING slow\n', 2)
        code, output = self.run_check('--logs-since', '900')
        self.assertEqual(code, 2)
        self.assertIn('1 error(s), 1 warning(s) in logs over the last 900s', output)
        self.assertIn('log_events_worker-1=2;', output)
        queries = [parse_qs(url.query) for url in self.requests if url.path.endswith('/logs')]
        self.assertEqual(len(queries), 2)
        self.assertEqual(queries[0]['until'], queries[1]['until'])
        for query in queries:
            self.assertEqual(int(query['until'][0]) - int(query['since'][0]), 900)
            self.assertEqual(query['stdout'], ['1'])
            self.assertEqual(query['stderr'], ['1'])
            self.assertEqual(query['follow'], ['0'])

    def test_missing_container_does_not_hide_healthy_one(self):
        code, output = self.run_check('--containers', 'worker-1', 'missing')
        self.assertEqual(code, 2)
        self.assertIn('No containers match missing', output)
        self.assertIn('uptime_worker-1=', output)

    def test_empty_daemon_and_unmatched_pattern(self):
        for args in (('--containers', 'absent.*'), ()):
            with self.subTest(args=args):
                self.containers.clear()
                code, output = self.run_check(*args)
                self.assertEqual(code, 2)
                self.assertNotIn('OK:', output)

    def test_unavailable_logs_are_unknown_without_false_zeroes(self):
        self.containers['worker-1']['log_status'] = 500
        code, output = self.run_check()
        self.assertEqual(code, 3)
        self.assertIn('worker-1: cannot read logs (HTTP 500)', output)
        self.assertNotIn('log_events_worker-1=', output)
        self.assertIn('log_events_worker-2=0;', output)

    def test_confirmed_critical_takes_priority_over_unknown(self):
        self.containers['worker-1']['log_status'] = 500
        self.containers['worker-2']['State']['Status'] = 'exited'
        code, output = self.run_check()
        self.assertEqual(code, 2)
        self.assertIn('UNKNOWN:', output)
        self.assertIn('CRITICAL:', output)

    def test_legacy_status_and_no_ok_keep_metrics(self):
        code, output = self.run_check('--status', 'RUNNING', '--no-ok')
        self.assertEqual(code, 0)
        self.assertIn('|', output)

    def test_no_performance_suppresses_only_metrics(self):
        code, output = self.run_check('--no-performance')
        self.assertEqual(code, 0)
        self.assertNotIn('|', output)

    def test_plain_tty_logs(self):
        self.containers = {'console': container(logs=b'INFO ready\nwarning: disk\n', tty=True)}
        code, output = self.run_check()
        self.assertEqual(code, 2)
        self.assertIn('log_events_console=1;', output)

    def test_custom_severity_pattern(self):
        self.containers['worker-1']['logs'] = frame(b'INFO no errors\nlevel=E failed\n')
        code, output = self.run_check('--log-error-pattern', r'\blevel=E\b')
        self.assertEqual(code, 2)
        self.assertIn('log_events_worker-1=1;', output)

    def test_worker_payloads_do_not_raise_critical(self):
        self.containers['worker-1']['logs'] = frame(
            b'INFO:root:b\'{"warning":"1","critical":"2"}\'\n'
            b'{"warning":"1","critical":"2"}\n')
        code, output = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn('log_events_worker-1=0;', output)


if __name__ == '__main__':
    unittest.main()
