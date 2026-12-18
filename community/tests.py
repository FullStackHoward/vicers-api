"""
The database backup the deploy takes before migrating, and the hourly events sync.

What matters most: a backup that did not work stops the deploy and costs no
older backup, the password never appears in the arguments, and nobody else on
the server can read the file. And a sync that Discord did not answer costs no
saved events.
"""

import subprocess
import tempfile
from datetime import timedelta
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

import aiohttp
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from community.management.commands.sync_discord_events import GUILD_COMMUNITY_MAP
from community.models import Community, Event

MODULE = 'community.management.commands.backup_database'
PASSWORD = 'not-a-real-password'

POSTGRES = mock.Mock(vendor='postgresql', pg_version=160004, settings_dict={
    'NAME': 'test_db',
    'USER': 'test_user',
    'PASSWORD': PASSWORD,
    'HOST': 'db.test',
    'PORT': '5432',
})


class BackupDatabaseTests(SimpleTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dir = self.root / 'backups' / 'vicers-api'

        # An empty stand-in for /usr, so what this machine has installed is ignored.
        self.usr = self.root / 'usr'
        for target, new in (('VERSIONED_ROOT', self.usr), ('connection', POSTGRES),
                            ('subprocess.run', mock.Mock())):
            patcher = mock.patch(f'{MODULE}.{target}', new)
            patched = patcher.start()
            self.addCleanup(patcher.stop)
        self.run_mock = patched
        self.run_mock.side_effect = self.pg_dump()

    def pg_dump(self, content=b'PGDMP', returncode=0, stderr=''):
        """A stand-in for pg_dump that writes to --file like the real one."""
        def run(command, **kwargs):
            path = Path(next(a for a in command if a.startswith('--file=')).removeprefix('--file='))
            self.mode_while_writing = path.stat().st_mode & 0o777
            self.written_to = path
            path.write_bytes(content)
            return subprocess.CompletedProcess(command, returncode, stderr=stderr)
        return run

    def backup(self, **options):
        out = StringIO()
        call_command('backup_database', output_dir=str(self.dir), stdout=out, **options)
        return out.getvalue()

    def old_backups(self, count):
        self.dir.mkdir(mode=0o700, parents=True)
        names = [f'vicers-api-2020010{n}T000000Z.dump' for n in range(1, count + 1)]
        for name in names:
            (self.dir / name).write_bytes(b'old')
        return names

    def names(self):
        return sorted(p.name for p in self.dir.iterdir())

    def test_writes_a_private_backup(self):
        self.backup()

        [path] = self.dir.iterdir()
        self.assertRegex(path.name, r'^vicers-api-\d{8}T\d{6}Z\.dump$')
        self.assertEqual(path.read_bytes(), b'PGDMP')
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.dir.stat().st_mode & 0o777, 0o700)
        # Private from the start, and under another name until it is complete.
        self.assertEqual(self.mode_while_writing, 0o600)
        self.assertEqual(self.written_to.name, f'{path.name}.partial')

    def test_password_goes_in_the_environment_only(self):
        output = self.backup()

        [command], kwargs = self.run_mock.call_args
        self.assertEqual(command[0], 'pg_dump')
        for argument in ('--format=custom', '--host=db.test', '--port=5432',
                         '--username=test_user', '--dbname=test_db'):
            self.assertIn(argument, command)
        self.assertNotIn(PASSWORD, ' '.join(command))
        self.assertNotIn(PASSWORD, output)
        self.assertEqual(kwargs['env']['PGPASSWORD'], PASSWORD)

    def install(self, name, mode=0o755):
        path = self.usr / name / 'bin' / 'pg_dump'
        path.parent.mkdir(parents=True)
        path.touch()
        path.chmod(mode)
        return str(path)

    def used(self):
        return self.run_mock.call_args.args[0][0]

    def test_uses_the_oldest_install_the_server_version_allows(self):
        # The server is version 16. 9.6 and 15 are too old for it.
        for name in ('pgsql-9.6', 'pgsql-15', 'pgsql-18', 'pgsql-tools'):
            self.install(name)
        seventeen = self.install('pgsql-17')

        output = self.backup()

        self.assertEqual(self.used(), seventeen)
        self.assertIn(f'PostgreSQL 16 with {seventeen}', output)

    def test_compares_versions_as_numbers(self):
        with mock.patch.object(POSTGRES, 'pg_version', 90624):
            self.install('pgsql-18')
            ten = self.install('pgsql-10')
            self.backup()
        self.assertEqual(self.used(), ten)

    def test_falls_back_to_path_when_no_install_is_new_enough(self):
        self.install('pgsql-15')
        self.install('pgsql-16', mode=0o644)
        self.backup()
        self.assertEqual(self.used(), 'pg_dump')

    def test_prunes_only_its_own_oldest_backups(self):
        old = self.old_backups(4)
        by_hand = 'vicers-api-before-launch.dump'
        (self.dir / by_hand).write_bytes(b'mine')

        self.backup(keep=3)

        names = self.names()
        self.assertEqual(len(names), 4)
        self.assertIn(by_hand, names)
        self.assertEqual([n for n in old if n in names], old[2:])

    def test_clears_what_a_killed_run_left_behind(self):
        self.old_backups(1)
        stale = self.dir / 'vicers-api-20200102T000000Z.dump.partial'
        stale.write_bytes(b'half')

        self.backup()

        self.assertFalse(stale.exists())
        self.assertEqual(len(self.names()), 2)

    def test_default_directory_is_under_the_home_directory(self):
        with mock.patch.dict('os.environ', {'HOME': str(self.root)}):
            call_command('backup_database', stdout=StringIO())

        self.assertEqual(len(self.names()), 1)

    def test_a_failure_leaves_the_old_backups_and_nothing_else(self):
        old = self.old_backups(3)
        failures = {
            'not found': FileNotFoundError('pg_dump'),
            'no such server': self.pg_dump(returncode=1, stderr='no such server'),
            'empty file': self.pg_dump(content=b''),
        }
        for message, side_effect in failures.items():
            with self.subTest(message):
                self.run_mock.side_effect = side_effect
                with self.assertRaisesMessage(CommandError, message):
                    self.backup(keep=1)
                self.assertEqual(self.names(), old)

    def test_refuses_other_databases(self):
        with mock.patch(f'{MODULE}.connection', mock.Mock(vendor='sqlite')):
            with self.assertRaisesMessage(CommandError, 'only supports PostgreSQL'):
                self.backup()
        self.run_mock.assert_not_called()
        self.assertFalse(self.dir.exists())

    def test_refuses_to_keep_nothing(self):
        with self.assertRaisesMessage(CommandError, '--keep'):
            self.backup(keep=0)
        self.run_mock.assert_not_called()

    def test_refuses_a_directory_the_web_server_can_serve(self):
        self.dir = self.root / 'public_html' / 'backups'
        with self.assertRaisesMessage(CommandError, 'public_html'):
            self.backup()
        self.assertFalse(self.dir.exists())

    def test_refuses_a_directory_others_can_read(self):
        self.dir.mkdir(parents=True)
        self.dir.chmod(0o755)
        with self.assertRaisesMessage(CommandError, 'chmod 700'):
            self.backup()
        self.run_mock.assert_not_called()


class SyncDiscordEventsTests(TestCase):
    GAMERS, CREATORS = Community.VICE_GAMERS, Community.VICE_CREATORS

    def setUp(self):
        # What Discord says for each community: a list of events, a status code
        # that is not 200, or an exception.
        self.discord = {self.GAMERS: [], self.CREATORS: []}
        patcher = mock.patch('aiohttp.ClientSession.get', self.get)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.start = timezone.now() + timedelta(days=3)
        for pk, community in (('11', self.GAMERS), ('22', self.CREATORS)):
            Event.objects.create(title=f'Saved {pk}', discord_event_id=pk,
                                 community=community, start_time=self.start)

    def get(self, url, **kwargs):
        [answer] = [self.discord[community] for guild, community in GUILD_COMMUNITY_MAP.items()
                    if f'/guilds/{guild}/' in url]
        manager = mock.MagicMock()
        if isinstance(answer, Exception):
            manager.__aenter__.side_effect = answer
        else:
            ok = isinstance(answer, list)
            manager.__aenter__.return_value = mock.Mock(
                status=200 if ok else answer,
                json=mock.AsyncMock(return_value=answer),
                text=mock.AsyncMock(return_value='401: Unauthorized'),
            )
        return manager

    def event(self, pk, **fields):
        return {'id': pk, 'name': f'Event {pk}', 'description': 'Come along',
                'scheduled_start_time': self.start.isoformat(),
                'scheduled_end_time': None, **fields}

    def sync(self):
        out = StringIO()
        with redirect_stdout(out):
            call_command('sync_discord_events', stdout=out)
        return out.getvalue()

    def titles(self, community):
        return list(Event.objects.filter(community=community).values_list('title', flat=True))

    def test_a_failed_request_keeps_the_saved_events(self):
        failures = (401, 429, 503, aiohttp.ClientConnectionError('down'), TimeoutError())
        for failure in failures:
            with self.subTest(failure=failure):
                self.discord = {self.GAMERS: failure, self.CREATORS: failure}
                with self.assertRaisesMessage(CommandError, 'vicegamers, vicecreators'):
                    self.sync()
                self.assertEqual(self.titles(self.GAMERS), ['Saved 11'])
                self.assertEqual(self.titles(self.CREATORS), ['Saved 22'])

    def test_a_failure_says_why(self):
        self.discord[self.GAMERS] = 401
        out = StringIO()
        with redirect_stdout(out), self.assertRaises(CommandError):
            call_command('sync_discord_events')
        self.assertIn('401: Unauthorized', out.getvalue())

    def test_one_failed_community_does_not_stop_the_other(self):
        self.discord = {self.GAMERS: aiohttp.ClientConnectionError('down'),
                        self.CREATORS: [self.event('33')]}
        with self.assertRaisesMessage(CommandError, 'failed for: vicegamers'):
            self.sync()
        self.assertEqual(self.titles(self.GAMERS), ['Saved 11'])
        self.assertEqual(self.titles(self.CREATORS), ['Event 33'])

    def test_an_empty_answer_removes_the_saved_events(self):
        self.discord[self.CREATORS] = [self.event('22')]
        self.assertIn('sync complete', self.sync())
        self.assertEqual(self.titles(self.GAMERS), [])
        self.assertEqual(self.titles(self.CREATORS), ['Event 22'])

    def test_takes_an_event_without_a_description(self):
        self.discord[self.GAMERS] = [self.event('44', description=None)]
        self.sync()
        self.assertEqual(Event.objects.get(discord_event_id='44').description, '')
