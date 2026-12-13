"""lib/config_edit.py: the config parsing and writing install-hooks.py uses."""
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

try:
    import tomllib
except ImportError:  # Python < 3.11: config_edit.toml() refuses, nothing to parse with.
    tomllib = None

LIB = Path(__file__).resolve().parents[1] / 'lib'
sys.path.insert(0, str(LIB))
import config_edit  # noqa: E402


class Local(unittest.TestCase):
    def test_this_is_the_checkouts_copy(self):
        self.assertEqual(Path(config_edit.__file__).resolve(), LIB / 'config_edit.py')


class ConfigEdit(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.backups = self.root / 'backups'

    def test_json_object_refuses_anything_but_an_object(self):
        self.assertEqual(config_edit.json_object(''), {})
        self.assertEqual(config_edit.json_object(' \n'), {})
        self.assertEqual(config_edit.json_object('{"a": 1}'), {'a': 1})
        for text in ('[]', '1', '"text"', '{broken'):
            with self.subTest(text), self.assertRaises(ValueError):
                config_edit.json_object(text)

    @unittest.skipUnless(tomllib, 'tomllib needs Python 3.11+')
    def test_toml(self):
        self.assertEqual(config_edit.toml().loads('a = 1'), {'a': 1})

    @unittest.skipUnless(tomllib, 'tomllib needs Python 3.11+')
    def test_table_headers_use_physical_statement_boundaries(self):
        config = ('# comment\u2028[false]\r\n'
                  'x = [\r\n  [1, 2]\r\n]\r\n'
                  'notes = """\r\n[also false]\r\n"""\r\n'
                  '[table]\r\n  [[array]]  \r\n[a."b]c"] # comment')
        tomllib.loads(config)
        lines, newline = config_edit.toml_lines(config)
        self.assertEqual(''.join(lines), config)
        self.assertEqual(newline, '\r\n')
        self.assertEqual([lines[i] for i in config_edit.toml_table_headers(lines)],
                         ['[table]\r\n', '  [[array]]  \r\n', '[a."b]c"] # comment'])

    def test_unchanged_text_writes_nothing(self):
        path = self.root / 'config.json'
        self.assertFalse(config_edit.write(path, '', '', self.backups, 'label'))
        self.assertFalse(path.exists())
        self.assertFalse(self.backups.exists())

    def test_a_new_file_is_private_and_needs_no_backup(self):
        path = self.root / 'nested/config.json'
        self.assertTrue(config_edit.write(path, '', '{}\n', self.backups, 'label'))
        self.assertEqual(path.read_text(), '{}\n')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertFalse(self.backups.exists())

    def test_an_existing_file_is_backed_up_and_keeps_its_mode(self):
        path = self.root / 'config.toml'
        path.write_text('old = 1\n')
        path.chmod(0o640)
        self.assertTrue(config_edit.write(path, 'old = 1\n', 'new = 2\n', self.backups, 'label'))
        self.assertEqual(path.read_text(), 'new = 2\n')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        [backup] = self.backups.iterdir()
        self.assertTrue(backup.name.startswith('label-') and backup.name.endswith('.toml'))
        self.assertEqual(backup.read_text(), 'old = 1\n')

    def test_backups_go_to_a_new_private_directory_with_its_parents(self):
        """On a fresh home the state directory does not exist yet."""
        backups = self.root / 'state/agent-notify/backups'
        path = self.root / 'config.json'
        path.write_text('{}')
        self.assertTrue(config_edit.write(path, '{}', '{"a": 1}', backups, 'label'))
        self.assertEqual(len(list(backups.iterdir())), 1)
        self.assertEqual(stat.S_IMODE(backups.stat().st_mode), 0o700)

    def test_a_symlinked_config_is_written_where_it_points(self):
        target = self.root / 'dotfiles/config.json'
        target.parent.mkdir()
        target.write_text('{}')
        link = self.root / 'config.json'
        link.symlink_to(target)
        config_edit.write(link, '{}', '{"a": 1}', self.backups, 'label')
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), '{"a": 1}')

    def test_a_failed_replace_leaves_the_file_and_no_temporary(self):
        path = self.root / 'config.json'
        path.write_text('{}')
        with mock.patch.object(config_edit.os, 'replace', side_effect=OSError('planted')), \
                self.assertRaises(OSError):
            config_edit.write(path, '{}', '{"a": 1}', self.backups, 'label')
        self.assertEqual(path.read_text(), '{}')
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['backups', 'config.json'])



if __name__ == '__main__':
    unittest.main()
