# Security and data boundaries

For a vulnerability report, use [private vulnerability reporting if enabled](https://github.com/engbruns/ANTOS/security/advisories/new) or contact the repository owner through a private channel. Use the public issue tracker for ordinary bugs with reproducible, redacted inputs.

- Keep provider keys in process or user environment variables. Keep user settings, account files, worktree metadata, session identifiers, SQLite state, backups, logs and auditor signing keys outside source control.
- Registered external model routes require explicit approval and public or synthetic input. Select an upstream for OpenRouter and set cost limits. Web retrieval needs a separate public-research approval. Returned web text stays untrusted.
- Keep control databases and the review signing key in separate trusted storage for independent acceptance. Completion Gate validates the pinned public key and current evidence. Its local trust boundary depends on who can write the database, inputs and verifier.
- When a credential is disclosed, revoke or rotate it first, review its access logs, and report the affected revision privately. History cleanup needs coordination with the repository owner and collaborators.

CI runs redacted Gitleaks rules over Git history and nested portable assets. The repository also checks tracked file types and manifests. These checks establish scan coverage and results for a revision. Review filenames, generated artifacts and historical content for project-specific private data before publishing.
