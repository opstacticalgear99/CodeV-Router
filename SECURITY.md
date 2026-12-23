# Security

CodeV Router is designed for trusted, local use. The API accepts Bearer credentials with distinct admin and client roles. Clients with Agent access can invoke native tools with the privileges of the desktop user; restrict access accordingly.

## Credential handling

- Generate a new Router key for each client, scope it to the required models, and keep administrator credentials separate.
- Use platform Keychain or a private vault. Protect runtime data, backups and master keys with restricted filesystem permissions.
- Never commit a plaintext key, password, API token, service account JSON, SSH private key, OAuth session, key export, runtime database, or personal configuration.
- Revoke and replace a credential immediately if it is disclosed. Removing a credential from a Git commit alone does not revoke it.
- This repository is public. Review the staged diff and scan new files before every push, especially if adding deployment scripts or configuration examples. Use placeholders for personal identifiers and never include runtime data.

Report vulnerabilities privately through the repository owner. Avoid attaching customer data, live credentials or unredacted logs to issues.
