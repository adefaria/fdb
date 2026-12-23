"""Where the tool keeps your things: one state file and an outbox folder in your home, and the lists shipped with it."""

import contextlib
import errno
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path

from . import errors, pages


# The lists shipped with the tool: brokers.json, more_brokers.json, platforms.json and learned.json.
DATA = Path(__file__).resolve().parent / 'data'


def only_you(path, mode):
    """Your name, email and city are in these files. On a computer you share, other accounts get no way in."""
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def home():
    path, ours = Path(os.environ.get('FDB_HOME') or Path.home() / '.fuck_data_brokers'), not os.environ.get('FDB_HOME')
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
        ours = True
    if ours:  # a folder FDB_HOME names that was already there is yours to arrange; what the tool puts in it is closed below
        only_you(path, 0o700)
    return path


def load():
    """Your state, as the last run left it. A file that is there but cannot be read is never treated as a fresh start:
    that would forget every letter that went out, and write them all again."""
    file = home() / 'state.json'
    if not file.exists():
        return {'profile': None, 'brokers': {}, 'requests': {}}
    try:
        state = json.loads(file.read_text(encoding='utf-8'))
    except ValueError:
        state = None
    if not isinstance(state, dict):
        state = damaged(file, file.with_suffix('.bak'))
    for key, empty in (('profile', None), ('brokers', {}), ('requests', {})):
        state.setdefault(key, empty)
    return state


def damaged(file, backup):
    """state.json is there and is not a state: cut short, emptied, or overwritten by something else. `backup` is the copy
    of the state as it was one save earlier, if a save has been made since this version was installed (check
    backup.exists()). Return the state to carry on with, or raise errors.Oops with what the person should do."""
    # Stop and tell. The earlier copy is one save behind: carrying on from it unasked could forget a letter that was
    # already sent and send it again. So nothing is changed here, and the person decides.
    said = 'Your record of what was sent cannot be read: ' + str(file) + ' is damaged. Nothing was changed and nothing was sent.\n'
    if backup.exists():
        raise errors.Oops(said + 'A copy from one step earlier is next to it: ' + str(backup) + '. To go back to it, keep the damaged file under another name, '
                          'then copy ' + backup.name + ' to ' + file.name + '. The copy may be missing your last step, so look at "status" before you send anything.')
    raise errors.Oops(said + 'There is no earlier copy. To start again, move that file somewhere else (keep it: it may still be readable by eye) and run "setup".')


def save(state):
    file = home() / 'state.json'
    fd, raw_temp = tempfile.mkstemp(prefix=f'.{file.name}.', suffix='.tmp', dir=file.parent)
    temp = Path(raw_temp)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            only_you(temp, 0o600)
            handle.write(json.dumps(state, indent=1, ensure_ascii=False))
        if file.exists():  # the state as it was before this save: the way back if this file is ever damaged
            backup = file.with_suffix('.bak')
            backup.touch(mode=0o600)
            only_you(backup, 0o600)
            shutil.copyfile(file, backup)
        os.replace(temp, file)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    pages.refresh_pages(state)


LOCK_WAIT = 10  # seconds a run waits for another to finish before it says so and stops
_thread_lock = threading.Lock()
_thread_state = threading.local()


BUSY = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK}  # what a system says when another run holds the lock


def take(handle):
    """True when this run may go ahead, False when another run holds the lock. A system or a folder that has no such
    locks (some network drives) is as it always was: the run goes ahead."""
    try:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        pass
    except OSError as problem:
        return problem.errno not in BUSY
    return True


@contextlib.contextmanager
def one_at_a_time(wait=None):
    """From reading the state to saving it, one run at a time. Two at once (a scheduled "auto" while you "send") would
    each save what it read, and the later save would forget what the earlier one recorded: a letter that went out
    would be a draft again, and would go out twice. The system holds the lock and lets go of it when the run ends,
    however it ends, so a run that crashed never blocks the next."""
    held = getattr(_thread_state, 'held', 0)
    if held:  # this thread already has it
        _thread_state.held = held + 1
        try:
            yield
        finally:
            _thread_state.held -= 1
        return
    timeout = LOCK_WAIT if wait is None else wait
    until = time.monotonic() + timeout
    acquired = _thread_lock.acquire(timeout=max(0.0, timeout)) if timeout > 0 else _thread_lock.acquire(blocking=False)
    if not acquired:
        raise errors.Oops('Another run of this tool is still working (a scheduled "auto", or a window you left open in the middle of something). '
                          'Nothing was changed. Try again when it has finished.')
    handle = None
    try:
        try:
            handle = open(home() / 'state.lock', 'a+')
        except OSError:  # a folder that takes no new file: no lock, as before, and the save says what is wrong
            handle = None
        while handle and not take(handle):
            if time.monotonic() >= until:
                raise errors.Oops('Another run of this tool is still working (a scheduled "auto", or a window you left open in the middle of something). '
                                  'Nothing was changed. Try again when it has finished.')
            time.sleep(0.2)
        _thread_state.held = 1
        try:
            yield
        finally:
            _thread_state.held = 0
    finally:
        if handle:
            handle.close()  # closing the file lets go of the lock
        _thread_lock.release()


def outbox(name):
    folder = home() / 'outbox'
    folder.mkdir(exist_ok=True)
    only_you(folder, 0o700)
    return folder / name
