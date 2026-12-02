# Security policy

## Supported versions

Only the latest release (the `latest` Docker image) receives security fixes.

## Reporting a vulnerability

Please **do not open a public issue**. Report it privately through
[GitHub's private vulnerability reporting](https://github.com/v4lgrind/scout/security/advisories/new)
with the affected version, the steps to reproduce and the impact you expect.

You should get a first answer within 7 days. Once a fix is released, the advisory is published
and you are credited unless you ask otherwise.

## What Scout stores

Keep this in mind when deploying:

- The web login password is stored as an argon2 hash.
- The ListenBrainz token, LLM API key, Jellyfin API key, webhook URL and notification URLs entered in
  the web UI are stored **in plain text** in the SQLite database in `/data`. Protect that folder (and its backups)
  like a password file, or pass these secrets as environment variables instead.
- Secrets are never shown back in the web UI or written to the logs. Notification URLs are shown with
  their scheme and host only (`https://host/•••`, `ntfy://•••`).
- Setting `AUTH_DISABLED=true` removes the login: only do this behind a reverse proxy that
  authenticates users.
