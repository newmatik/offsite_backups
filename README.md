# Offsite Backups

Offsite Backups sends Frappe site backups to S3-compatible storage, Dropbox, or
Google Drive.

## Requirements

- Frappe Framework v16
- Python 3.14
- Node.js 24, MariaDB, and Redis as required by the parent bench

## Installation

Install the default `version-16` branch from the bench root:

```bash
bench get-app --branch version-16 offsite_backups \
  git@github.com:newmatik/offsite_backups.git
bench --site <sitename> install-app offsite_backups
bench --site <sitename> migrate
```

Use an exact release SHA when reproducing production. The full Newmatik app
order and parity workflow are documented in
[`docs/developer-bench-v16.md`](https://github.com/newmatik/eso-newmatik/blob/version-16/docs/developer-bench-v16.md).

## Configuration

Configure only the provider used by the site:

- **S3 Backup Settings** for S3-compatible object storage
- **Dropbox Settings** for Dropbox
- **Google Drive** for Google Drive

Provider credentials belong in these site DocTypes. Never commit access keys,
refresh tokens, downloaded credentials, backup archives, or production site
configuration. Confirm a complete database-and-files backup and a restore test
before relying on a provider for disaster recovery.

## Dropbox file names

Dropbox compares names without case and in composed Unicode form, so it cannot
hold `X.pdf` and `x.pdf` side by side. When a site has such files, one keeps
its plain path in `/files` or `/private/files`. Each other one goes to the
sibling folder `/files-case-collisions` or `/private/files-case-collisions`,
under its exact name in a subfolder of its own, and the folder's `manifest.tsv`
lists `folder<TAB>name` for each of them. A file stays in the collision folder
while it exists. To restore, copy the plain folder, then copy the one file in
each listed subfolder to its name from the manifest. Subfolders the manifest
does not list belong to files deleted since. `dropbox-backup-status.json`
counts these files under `renamed_files` and the name groups that use the
collision folder under `case_collisions`. A file that could not be stored fails
the run; a plain path that holds other content is then not overwritten while a
file of its group has no copy in Dropbox, or while the manifest could not be
stored.

## Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/offsite_backups
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier

## CI

GitHub Actions workflows:

- CI: Installs Frappe v16 and this app, then runs unit tests on pull requests
  and pushes to the default `version-16` branch.
- Linters: Runs [Frappe Semgrep Rules](https://github.com/frappe/semgrep-rules) and [pip-audit](https://pypi.org/project/pip-audit/) on every pull request.

## License

MIT
