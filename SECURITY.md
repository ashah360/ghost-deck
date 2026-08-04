# Security

## Reporting a vulnerability

Use GitHub's private vulnerability reporting for this repository (Security → Report a vulnerability) so details never touch the public issue tracker. If private reporting is not available to you, open a public issue that asks only for a safe contact channel — do not include any detail of the vulnerability itself.

## Keep secrets out of public issues

Never paste into a public issue, pull request, or discussion:

- bearer tokens or token-file contents,
- registry records or session identifiers (`uid`s, `bcId`s),
- prompts or session titles,
- local filesystem paths, hostnames, or SSH destinations.

Ghost Deck itself keeps secrets out of argv, logs, and its health file; reports and reproductions must hold the same line. Use synthetic identifiers like the demo's (`demo-uid-NN`, all-zero `bc-` UUIDs, `example.invalid`).

## Scope note

The v1 transport is loopback-only by design: the server binds `127.0.0.1` and the Mac reaches it through a supervised SSH local forward. "The server is unreachable from the network" is working as intended, not a vulnerability.
