"""Your record of what went out is kept safe: one run at a time, private, with a way back, and a server that stays up."""

import contextlib
import errno
import imaplib
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fuck_data_brokers import cli, errors, inbound, mcp_server, replies, storage, tracker

from .support import FdbCase


SRC = str(Path(__file__).resolve().parent.parent / 'src')


def another_run(code):
    """A second copy of the tool, started while this one is at work. FDB_HOME is inherited from the test."""
    return subprocess.run([sys.executable, '-c', 'import sys; sys.path.insert(0, sys.argv[1]); from fuck_data_brokers import main, storage, errors\n' + code, SRC],
                          capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120)


class SafekeepingTests(FdbCase):
    def test_two_runs_at_once_never_save_over_each_other(self):
        self.person()
        letter = tracker.prepare(self.state, 1)[0]
        storage.save(self.state)
        with storage.one_at_a_time():  # this run is in the middle of sending
            other = another_run('storage.LOCK_WAIT = 0\nsys.exit(main(["sent", "all"]))')
            self.assertEqual(other.returncode, 1, other.stdout + other.stderr)
            self.assertIn('Another run of this tool is still working', other.stdout)
            self.assertNotIn('Traceback', other.stdout + other.stderr)
            self.assertEqual(storage.load()['requests'][letter['ref']]['state'], 'draft', 'the run that had to wait changed nothing')
            with storage.one_at_a_time():  # the run that holds it is never locked out by itself
                pass
        after = another_run('storage.LOCK_WAIT = 0\nsys.exit(main(["sent", "all"]))')
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertEqual(storage.load()['requests'][letter['ref']]['state'], 'sent', 'once the first run is done the next one goes ahead')

    def test_a_run_that_died_does_not_block_the_next(self):
        died = another_run('import os\nwith storage.one_at_a_time():\n    os._exit(3)')
        self.assertEqual(died.returncode, 3)
        with storage.one_at_a_time(wait=0):
            pass

    def test_a_folder_with_no_locks_works_as_it_always_did(self):
        module, call = ('msvcrt', 'locking') if os.name == 'nt' else ('fcntl', 'flock')
        with mock.patch(module + '.' + call, side_effect=OSError(errno.ENOLCK, 'No locks available')):
            with storage.one_at_a_time(wait=0):  # some network drives: the run goes ahead, as it did before there was a lock
                storage.save(self.state)
        with mock.patch.object(storage, 'open', side_effect=PermissionError(errno.EACCES, 'read-only'), create=True):
            with storage.one_at_a_time(wait=0):
                self.assertEqual(tracker.status(storage.load())['requests'], 0)

    def test_a_mail_server_that_never_answers_does_not_hold_the_next_run_up(self):
        silent = socket.socket()
        self.addCleanup(silent.close)
        silent.bind(('127.0.0.1', 0))
        silent.listen(1)
        started = time.perf_counter()
        with mock.patch.object(inbound, 'MAILBOX_WAIT', 1), self.assertRaises(OSError):
            inbound.reach(lambda host, ssl_context: imaplib.IMAP4_SSL(host, silent.getsockname()[1], ssl_context=ssl_context), '127.0.0.1')
        self.assertLess(time.perf_counter() - started, 30)
        self.assertIsNone(socket.getdefaulttimeout(), 'the limit is for the mailbox connection and nothing else')

    def test_an_ai_waits_its_turn_too(self):
        held = another_run('storage.LOCK_WAIT = 0\n'
                           'with storage.one_at_a_time():\n'
                           '    import subprocess\n'
                           '    code = "import sys; sys.path.insert(0, sys.argv[1]); from fuck_data_brokers import storage, mcp_server; storage.LOCK_WAIT = 0; '
                           'print(mcp_server.mcp_line(sys.argv[2])[\'result\'][\'content\'][0][\'text\'])"\n'
                           '    print(subprocess.run([sys.executable, "-c", code, sys.argv[1], \'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"fdb_status"}}\'], capture_output=True, text=True).stdout)')
        self.assertIn('Another run of this tool is still working', held.stdout, held.stderr)

    @unittest.skipUnless(os.name == 'posix', 'file modes are a POSIX thing')
    def test_other_accounts_on_the_computer_cannot_read_your_letters(self):
        home = Path(self.folder.name, 'made-by-the-tool')
        os.environ['FDB_HOME'] = str(home)
        self.state = storage.load()
        self.person()
        tracker.prepare(self.state, 1)
        storage.save(self.state)
        storage.save(self.state)
        mode = lambda path: oct(path.stat().st_mode & 0o777)
        self.assertEqual(mode(home), '0o700', 'a home folder the tool made is closed to everyone else')
        self.assertEqual(mode(home / 'outbox'), '0o700', 'the letters and pages carry your name, email and city')
        self.assertEqual({mode(home / name) for name in ('state.json', 'state.bak')}, {'0o600'})

    def test_the_state_before_the_last_save_is_kept(self):
        self.person()
        storage.save(self.state)
        first = Path(self.folder.name, 'state.json').read_bytes()
        tracker.prepare(self.state, 1)
        storage.save(self.state)
        self.assertEqual(Path(self.folder.name, 'state.bak').read_bytes(), first)
        self.assertNotEqual(Path(self.folder.name, 'state.json').read_bytes(), first)

    def test_two_threads_at_once_never_bypass_lock_or_clobber_temp_file(self):
        self.person()
        storage.save(self.state)
        entered = threading.Event()
        release = threading.Event()
        errors_seen = []

        def worker():
            try:
                with storage.one_at_a_time(wait=0):
                    entered.set()
                    release.wait(timeout=5)
            except Exception as exc:
                errors_seen.append(exc)

        first = threading.Thread(target=worker)
        first.start()
        self.assertTrue(entered.wait(timeout=5))
        try:
            with self.assertRaises(errors.Oops) as ctx:
                with storage.one_at_a_time(wait=0):
                    pass
            self.assertIn('Another run of this tool is still working', str(ctx.exception))
        finally:
            release.set()
            first.join(timeout=5)
        self.assertEqual(errors_seen, [])

        # Concurrent saves under one_at_a_time serialize cleanly without damaging state.json.
        save_errors = []

        def saver(idx):
            try:
                with storage.one_at_a_time(wait=5):
                    st = storage.load()
                    st.setdefault('notes_test', []).append(idx)
                    storage.save(st)
            except Exception as exc:
                save_errors.append(exc)

        threads = [threading.Thread(target=saver, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(save_errors, [])
        loaded = storage.load()
        self.assertEqual(sorted(loaded.get('notes_test', [])), list(range(6)))

    def test_a_damaged_state_file_is_never_a_stack_trace_and_never_thrown_away(self):
        self.sent_request()
        storage.save(self.state)
        storage.save(self.state)
        for damage in (b'{"profile": ', b'', b'[1, 2]', b'\xff\xfe\x00'):
            Path(self.folder.name, 'state.json').write_bytes(damage)
            shown = io.StringIO()
            with contextlib.redirect_stdout(shown):
                try:
                    cli.main(['status'])
                    storage.load()
                except errors.Oops:
                    pass  # said in plain words: fine
            self.assertNotIn('Traceback', shown.getvalue())
            kept = [path.read_bytes() for path in Path(self.folder.name).iterdir() if path.is_file()]
            self.assertTrue(damage in kept or damage == b'', 'the damaged file is still there for the person to look at')
            self.assertTrue(any(b'Avery Exampleton' in data for data in kept), 'and the good copy from before is still there')
            storage.save(self.state)
            storage.save(self.state)

    def test_a_state_file_from_before_a_key_existed_still_loads(self):
        Path(self.folder.name, 'state.json').write_text('{"profile": null}', encoding='utf-8')
        self.assertEqual(tracker.status(storage.load())['requests'], 0)

    def test_the_mcp_server_outlives_anything_a_client_sends(self):
        ping, note = {'jsonrpc': '2.0', 'id': 7, 'method': 'ping'}, {'jsonrpc': '2.0', 'method': 'notifications/initialized'}
        self.assertEqual(mcp_server.mcp_line('{not json')['error']['code'], -32700)
        for odd in ('[]', '"x"', '5', 'null', '[5]'):
            answer = mcp_server.mcp_line(odd)
            self.assertEqual((answer[0] if odd == '[5]' else answer)['error']['code'], -32600, odd)
        self.assertEqual(mcp_server.mcp_line(json.dumps([ping, note, dict(ping, id=8)])), [{'jsonrpc': '2.0', 'id': 7, 'result': {}}, {'jsonrpc': '2.0', 'id': 8, 'result': {}}])
        self.assertIsNone(mcp_server.mcp_line(json.dumps([note])), 'several notifications together need no answer')
        self.assertIsNone(mcp_server.mcp_line(json.dumps(note)))
        self.assertEqual(mcp_server.mcp_line('{"jsonrpc":"2.0","id":1,"method":"initialize","params":"x"}')['error']['code'], -32603)

    def test_a_long_reply_with_no_full_stops_is_read_as_fast_as_any_other(self):
        started = time.perf_counter()
        self.assertEqual(replies.classify('thank you for contacting us ' + 'name address city phone, ' * 12000), 'received')
        self.assertEqual(replies.classify('we are unable to verify your request ' + 'row of a table ' * 20000), 'refused')
        self.assertEqual(replies.classify('if we are unable to verify it, we will write, ' + 'and so on ' * 20000 + 'it is still pending'), 'received')
        self.assertLess(time.perf_counter() - started, 20, 'it used to take minutes: every letter looked ahead to the end of the reply')
        # The fast way sets aside exactly what the patterns do: a warning about a missing answer first, then the rest.
        for said in ('it has not been processed yet. we cannot process it; sorry', 'if we are unable to verify it, we will write, and it is pending, ok',
                     'we need an additional 45 days, once done, we write. cannot be deleted', 'pending', '', 'when ready; yet, if so, under review! after that, nothing',
                     'we decline, as it is exempt, and being processed, until then, no. once pending, yet',
                     'reply soon. if you do not, we cannot complete it, and it is pending. without your reply, no; it was closed without a reply, yet'):
            self.assertEqual(replies.set_aside('refused', said), re.sub(replies.SET_ASIDE['refused'], ' ', re.sub(replies.IF_NO_ANSWER, ' ', said)), said)
