# Self-hosting contract

The owner of a Box controls the server, local sign-in, model provider, data,
backups and update schedule. The server must work when every HobCrew service
is unavailable. There is no HobCrew account, subscription or remote license
check in the self-hosted path.

## Boundaries

| Box on the owner's server | Optional managed service |
| --- | --- |
| Setup, local authentication, Webapp and Hermes | Purchasing and provisioning a server |
| Owner's model settings and encrypted secrets | Central management of crews |
| Local monitoring, backup and restore | A configured metrics collector or push relay |
| Local builds and operator-controlled upgrades | Snapshot preparation and fleet rollout |

New integrations must be disabled until explicitly configured. Missing
configuration must leave the local path usable and silent. Credentials for
publishing or provisioning never belong in the image. Keep the release
format and manual tag path compatible with [standalone updates](installation.md#updating).

The standard installer needs public software sources, including GitHub
and image registries. A remote model provider, public certificate authority
or external backup destination has its own availability requirements.
Independence from HobCrew does not imply offline operation.

## Verification

Run the fast checks from the repository root with Docker Compose installed.

```sh
python3 -m unittest discover -s tests -p test_standalone.py -v
```

The registry fixture requires Linux root and Bash, jq and sed. CI runs
these checks in an isolated network namespace. The fixture supplies a
synthetic list of public tags and exercises the real update checker.

On pull requests and before publishing, **Standalone compatibility** also
installs the source on a disposable Ubuntu VM using the existing Compose
file, a temporary certificate and a generated password. It blocks DNS for
hobcrew.com and subdomains, checks the first backup, local services and
optional integrations, saves a test provider configuration and loads the
Webapp over HTTPS after restart. It does not send a model request. Never
run this host installation on a persistent machine.

The **image** job checks the packaged installer, runs the backup and
restore tests with restic, and builds and checks the distributable image
before publishing. Require both GitHub Actions checks on master. Keep
the standalone job free of deployment credentials and package write access.

## Optional release checks

The managed release service can dispatch Box release checks on master.
The quick check authenticates BOX_PR_TOKEN and reads repository metadata,
the Dockerfile and pull requests. It does not prove a write would succeed.
The full check also runs the standalone installation, exercises the release
script with simulated GitHub writes and builds and tests the current commit.
It has no package write grant, never passes the bot token to the build,
and does not create a tag, release, snapshot or crew. A new upstream release
is not required. No installation depends on this workflow.
