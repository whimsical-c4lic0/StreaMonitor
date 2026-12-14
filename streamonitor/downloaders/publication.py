"""Exclusive recording ownership and restartable publication of validated media."""

import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def recording_lock(folder):
    """Serialize capture, recovery and cleanup, including across monitor processes."""
    # Mirror the destination name on the same filesystem so case handling and
    # ownership agree even when monitors mount the downloads root differently.
    folder = Path(folder).resolve()
    locks = folder.parent / '.streamonitor-locks'
    locks.mkdir(parents=True, exist_ok=True)
    # Keep the lock inode stable: deleting it could let a second owner lock a
    # different inode. Closing the descriptor releases ownership even on crash.
    with (locks / folder.name).open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextmanager
def staging(parent):
    folder = Path(tempfile.mkdtemp(dir=parent, prefix='.streamonitor-'))
    try:
        yield folder
    finally:
        if not (folder / 'commit.json').exists():
            shutil.rmtree(folder, ignore_errors=True)


def _identity(path):
    stat = path.stat(follow_symlinks=False)
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def publish(folder, outputs, sources, replace=None):
    """Journal the verified set before exposing any file or removing any input."""
    if any(not p.parent.samefile(folder.parent) for p in sources):
        raise OSError('Recording inputs must be in the destination folder')
    manifest = {
        'outputs': {p.name: _identity(p) for p in outputs},
        'sources': {p.name: _identity(p) for p in sources},
        'replace': replace.name if replace else None,
    }
    draft = folder / 'commit.new'
    with draft.open('x', encoding='utf-8') as handle:
        json.dump(manifest, handle)
        handle.flush()
        os.fsync(handle.fileno())
    draft.replace(folder / 'commit.json')
    _finish(folder)


def _finish(folder):
    journal = folder / 'commit.json'
    state = json.loads(journal.read_text(encoding='utf-8'))
    parent = folder.parent
    sources = state['sources']
    for name in (*state['outputs'], *sources):
        if not name or Path(name).name != name or name in ('.', '..'):
            raise ValueError('Invalid recording journal filename')
    if not state['outputs']:
        raise ValueError('Recording journal has no outputs')
    for name, identity in state['outputs'].items():
        staged, target = folder / name, parent / name
        if target.exists() and _identity(target) == identity:
            continue  # Already published before the interruption.
        if _identity(staged) != identity:
            raise OSError(f'Staged recording changed: {staged}')
        if name == state['replace'] and name in sources and _identity(target) == sources[name]:
            staged.replace(target)  # Only a merge replaces its own original base.
        elif os.name == 'nt':
            staged.rename(target)  # Windows rename refuses existing destinations.
        else:
            os.link(staged, target)  # Atomic no-clobber publication.
    for name, identity in sources.items():
        path = parent / name
        if name not in state['outputs'] and path.exists():
            if _identity(path) != identity:
                raise OSError(f'Recording changed before cleanup: {path}')
            path.unlink()
    journal.unlink()


def resume_publications(parent):
    """Run under recording_lock, before looking for orphaned captures or parts."""
    for folder in Path(parent).iterdir():
        if not re.fullmatch(r'\.streamonitor-[a-z0-9_]{8}', folder.name):
            continue
        if folder.is_symlink() or not folder.is_dir():
            continue
        if (folder / 'commit.json').exists():
            _finish(folder)
        # No journal means either no inputs were touched or cleanup completed.
        shutil.rmtree(folder)
