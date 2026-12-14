# Keep Box self-hostable

Read [the self-hosting contract](docs/architecture.md) before changing Box.

- Installation, local sign-in, model configuration, operation, updates,
  backup and restore must work when HobCrew services are unreachable.
- Never require a HobCrew account, subscription, license check, access token,
  managed configuration or a particular infrastructure provider.
- Keep integrations opt-in. With no configuration they must make no requests
  to HobCrew. Test both configured and absent settings.
- Preserve the local Docker Compose build and manual release by version tag.
  Keep publishing credentials out of builds, images and installations.
- Exercise changes in the existing Compose setup. Include regression tests
  for both the user interface and the underlying service where applicable.
  Never run the disposable VM test on a developer or customer machine.
