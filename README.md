# immich-ctl

Migrate Google Photos exports to Immich, record account inventories and
rebuild libraries from local backups.

| Workflow | Where to start |
| --- | --- |
| [Migration](migration/README.md) | [Import a Google Takeout export one year at a time](migration/MIGRATION.md) |
| [Backup](backup/README.md) | [Save a snapshot](backup/README.md#snapshot-assets-and-album-memberships) alongside each account’s `immich-archiver` export |
| [Restore](restore/README.md) | [Recover libraries and shared albums from a local backup](restore/RECOVERY.md) |
| [Utilities](utilities/README.md) | [Test credentials](utilities/README.md#test-immich-credentials) or [create an album](utilities/README.md#create-an-album-and-add-existing-photos) |

## Requirements

- Python 3.11 or newer. The scripts use the standard library.
- For server commands, an Immich server URL and a separate API key per account.
- For Takeout extraction, recovery and upload, the [pinned version of immich-go](.github/workflows/ci.yml) on PATH.
- For companion video checks and recovery planning, `ffprobe` from FFmpeg on PATH.
- For downloading backup originals and sidecars, [immich-archiver](https://github.com/pixelunioneu/immich-archiver).
- For development, [uv](https://docs.astral.sh/uv/).

## Running the commands

Run scripts directly from the repository root. All commands and subcommands
support `--help`.

```bash
./migration/immich-takeout --help
./backup/immich-snapshot --help
./restore/immich-restore --help
./utilities/immich-ping --help
```

To install the commands in the project's virtual environment, run
`uv sync --locked --no-dev`. Installed commands keep their original names,
for example `.venv/bin/immich-restore --help`. Update any scripts that call
the old repository paths to use the workflow directories above.

## Account setup

Create a separate private INI file for each account using
[account.example.ini](account.example.ini). Replace `ACCOUNT` with a new
account label. The install command overwrites an existing file.

```bash
mkdir -p ~/.config/immich-ctl
chmod 700 ~/.config/immich-ctl
install -m 600 account.example.ini ~/.config/immich-ctl/ACCOUNT.ini
```

Enter the server URL and API key in the file. Check the returned name,
email and user ID before running any commands that change the library.

```bash
./utilities/immich-ping --config ~/.config/immich-ctl/ACCOUNT.ini
```

## Development

From the repository root, run the following commands.

```bash
uv sync --locked --dev --group mutation
make check
uv run --locked ruff format .
```

- Unit tests and Hypothesis property tests on synthetic archives.
- Extraction and recovery integration tests when `immich-go` is installed.
  A separate CI job runs these against the pinned version.
- Ruff lint and formatting checks.
- Mypy type checking for the scripts and shared modules.
- Installed-command `--help` smoke checks.
- Mutmut mutation testing of shared helpers in `immich_ctl/`.

Mutation tests run on copies of the helpers. The extensionless CLI scripts are
not mutated. Surviving mutations may reveal missing assertions or equivalent
behaviour and do not fail the checks. Local output shows a summary. Full output
is saved to `mutants/check.log`. Inspect survivors with these commands.

```bash
uv run --locked --no-sync mutmut results
uv run --locked --no-sync mutmut browse
```

GitHub Actions runs the standard checks on Python 3.11–3.14 using synthetic data
and no Immich credentials. Mutation testing runs locally through `make check`
only.

Run `make test-e2e` separately for the [live Docker recovery tests](tests/e2e/README.md).
They create their own local accounts and synthetic media. Run
`make test-e2e-transfer` separately to exercise interrupted large video uploads.
