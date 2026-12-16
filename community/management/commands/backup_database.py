r"""
Takes a PostgreSQL backup with pg_dump. The deploy runs this before migrating.

Backups are in pg_dump's custom format and hold personal data, so they live
outside public_html and only the account that made them can read them.

pg_dump refuses a server newer than itself, and the one on PATH may be older than
the server, so this looks for a versioned install first (see find_pg_dump).

To restore one, create an empty database owned by the API's database user, then
run the pg_restore that sits next to the pg_dump named in the deploy's output:

    /usr/pgsql-NN/bin/pg_restore --exit-on-error --no-owner --no-privileges \
        --host=DB_HOST --port=DB_PORT --username=DB_USER --dbname=NEW_DB_NAME \
        ~/backups/vicers-api/vicers-api-YYYYMMDDTHHMMSSZ.dump

It asks for the password. Then set DB_NAME in the server's .env to the new
database, put the code back to the commit that was live before that deploy, and
restart vicers-api. Restoring over the live database instead would leave behind
any table a later migration added, and the next migrate would trip over it.
"""

import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

DEFAULT_OUTPUT_DIR = '~/backups/vicers-api'
DEFAULT_KEEP = 14

# Matches only the names this command writes, so pruning never touches a file
# somebody put in the directory by hand.
BACKUP_GLOB = f'vicers-api-{"[0-9]" * 8}T{"[0-9]" * 6}Z.dump'

# Where the PostgreSQL packages for RHEL-family servers put each version's tools.
VERSIONED_ROOT = Path('/usr')


def find_pg_dump(server_major):
    """
    The oldest versioned pg_dump that is new enough for the server, or plain
    'pg_dump' from PATH when there is none.
    """
    found = []
    for path in VERSIONED_ROOT.glob('pgsql-*/bin/pg_dump'):
        match = re.fullmatch(r'pgsql-(\d+)', path.parent.parent.name)
        if match and int(match[1]) >= server_major and os.access(path, os.X_OK):
            found.append((int(match[1]), str(path)))
    return min(found)[1] if found else 'pg_dump'


class Command(BaseCommand):
    help = 'Backs up the PostgreSQL database with pg_dump and prunes old backups.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--output-dir', default=DEFAULT_OUTPUT_DIR,
            help='Where backups go. Must be outside public_html. Default: %(default)s',
        )
        parser.add_argument(
            '--keep', type=int, default=DEFAULT_KEEP,
            help='How many backups to keep, counting the new one. Default: %(default)s',
        )

    def handle(self, *args, **options):
        if connection.vendor != 'postgresql':
            raise CommandError(
                f'backup_database only supports PostgreSQL; this database is {connection.vendor}.'
            )
        if options['keep'] < 1:
            raise CommandError('--keep must be at least 1.')

        output_dir = self.prepare_dir(options['output_dir'])
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        final = output_dir / f'vicers-api-{stamp}.dump'
        partial = output_dir / f'{final.name}.partial'

        try:
            # Created first so it is never readable by anyone else, even while
            # pg_dump is still writing to it.
            os.close(os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            try:
                self.dump(partial)
                size = partial.stat().st_size
                if size == 0:
                    raise CommandError('pg_dump produced an empty file. No backup was made.')
                partial.rename(final)
            finally:
                partial.unlink(missing_ok=True)
        except OSError as exc:
            raise CommandError(f'Could not write the backup: {exc}') from exc

        for old in sorted(output_dir.glob(BACKUP_GLOB), reverse=True)[options['keep']:]:
            old.unlink()
            self.stdout.write(f'Pruned {old.name}')
        # Left behind only when an earlier run was killed partway. Deploys run one at
        # a time, so nothing is still writing to them.
        for stale in output_dir.glob(f'{BACKUP_GLOB}.partial'):
            stale.unlink()
            self.stdout.write(f'Removed unfinished {stale.name}')

        self.stdout.write(self.style.SUCCESS(f'Backed up to {final} ({size} bytes)'))

    def prepare_dir(self, value):
        output_dir = Path(value).expanduser().resolve()
        if 'public_html' in output_dir.parts:
            raise CommandError(f'{output_dir} is inside public_html. Backups must not be.')
        try:
            output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            mode = output_dir.stat().st_mode & 0o777
        except OSError as exc:
            raise CommandError(f'Could not create the backup directory: {exc}') from exc
        # Refused rather than tightened: --output-dir could name a directory
        # something else depends on, such as the home directory.
        if mode != 0o700:
            raise CommandError(f'{output_dir} has mode {mode:o}. Run chmod 700 on it first.')
        return output_dir

    def dump(self, path):
        db = connection.settings_dict
        server_major = connection.pg_version // 10000
        pg_dump = find_pg_dump(server_major)
        self.stdout.write(f'Backing up PostgreSQL {server_major} with {pg_dump}')
        command = [pg_dump, '--format=custom', '--no-password', f'--file={path}']
        for flag, key in (('host', 'HOST'), ('port', 'PORT'), ('username', 'USER'), ('dbname', 'NAME')):
            if db.get(key):
                command.append(f'--{flag}={db[key]}')

        # The password goes in the environment because anyone on the server can
        # read another process's arguments.
        env = {**os.environ}
        if db.get('PASSWORD'):
            env['PGPASSWORD'] = db['PASSWORD']

        try:
            result = subprocess.run(command, env=env, stderr=subprocess.PIPE, text=True)
        except FileNotFoundError as exc:
            raise CommandError(f'{pg_dump} was not found. No backup was made.') from exc
        if result.returncode != 0:
            raise CommandError(
                f'{pg_dump} failed with exit code {result.returncode}. No backup was made.\n'
                f'{result.stderr.strip()}'
            )
