"""Editing a harness's user-level config files in place, for installers.

What install-hooks.py needs to edit them safely: parsing that refuses what it
cannot read, the TOML statement boundaries its text edits use, and the
backed-up atomic write.

Imported by path (`sys.path.insert(0, <checkout>/lib)`), because the
installer runs under `python3 -I`.
"""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time


def _invalid_constant(token):
    raise ValueError(f'invalid JSON constant: {token}')


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key {key!r}')
        result[key] = value
    return result


def json_object(text):
    """The JSON object in text, {} for an empty file; anything else is a ValueError."""
    if not text.strip():
        return {}
    config = json.loads(text, parse_constant=_invalid_constant, object_pairs_hook=_unique_object)
    if not isinstance(config, dict):
        raise ValueError('not a JSON object')
    return config


def toml():
    """tomllib, or a ValueError the installers report as the reason."""
    try:
        import tomllib
    except ImportError:
        raise ValueError(f'needs Python 3.11+ for tomllib, this is {sys.version.split()[0]}') from None
    return tomllib


def read(path):
    """Keep the exact text for comparisons and backups. Only an absent file is None."""
    try:
        return path.read_bytes().decode('utf-8')
    except FileNotFoundError:
        return None


def toml_lines(text):
    """Split at LF, keeping LF or CRLF and the first line's newline style."""
    *complete, last = text.split('\n')
    lines = [line + '\n' for line in complete]
    if last:
        lines.append(last)
    return lines, '\r\n' if complete and complete[0].endswith('\r') else '\n'


def toml_statement_lines(lines, is_candidate):
    """Yield matching statement starts in a document the caller has parsed."""
    parser = toml()
    for index, line in enumerate(lines):
        if not is_candidate(line):
            continue
        try:
            # Inside an array or multiline string this prefix is incomplete.
            parser.loads(''.join(lines[:index]))
        except parser.TOMLDecodeError:
            continue
        yield index


def toml_table_headers(lines):
    return toml_statement_lines(lines, lambda line: line.lstrip(' \t').startswith('['))


def toml_assignment_end(lines, start, expected):
    """Exclusive end of one verified assignment, including any continuation lines."""
    parser = toml()
    for end in range(start + 1, len(lines) + 1):
        try:
            assignment = parser.loads(''.join(lines[start:end]))
        except parser.TOMLDecodeError:
            continue
        if assignment == expected:
            return end
        break
    raise ValueError('cannot identify the complete TOML assignment')


def _check_unchanged(path, old):
    if read(path) != old:
        raise ValueError('settings changed during the edit, rerun the installer')


def _backup(backups, label, suffix, old):
    backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = backups.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError(f'backup directory {backups} must be owned by you and have mode 0700')
    prefix = f'{label}-{time.strftime("%Y%m%d%H%M%S")}-{os.getpid()}-'
    fd, name = tempfile.mkstemp(dir=backups, prefix=prefix, suffix=suffix)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(old.encode('utf-8'))
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def write(path, old, new, backups, label):
    """Back up and atomically replace a changed file, preserving its mode
    (0600 for a new file). Return whether the file changed.

    No change, no write -- so --remove never creates a file. A symlinked config is
    written where it points, so the link survives."""
    if (old or '') == new:
        return False
    path = Path(os.path.realpath(path))
    _check_unchanged(path, old)
    mode = 0o600
    if old is not None:
        _backup(backups, label, path.suffix, old)
        mode = path.stat().st_mode & 0o777
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(new)
        os.chmod(tmp, mode)
        # Another writer can still race the rename after this last check.
        _check_unchanged(path, old)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True
