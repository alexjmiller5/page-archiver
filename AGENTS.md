# Page Archiver

Public, generic Python application for durable web-page capture. No analytics.
Source selectors and personal URLs are runtime state, never repository content.

## Development

Use uv through just; the environment lives outside an iCloud checkout.
`just test`, `just check`, `just fmt`, `just run --help`, `just build`.
Write behavior tests before implementation. Run capture fixtures with a fresh
browser; never attach tests to a user's logged-in browser or forward hub credentials.
Do not classify blocked/login/partial pages as complete successful captures.
Opt-in readable partial captures retain both verified artifacts with a distinct
partial status and safe missing-resource/unfinished-section count warning.
Primary-content loading/auth failures retain no artifacts. Windowed mode uses
a fresh browser, the same public proxy and the same capture deadline.

## Ownership

The application owns its standard state directory, SQLite queue and capture spool.
Discovery commands (`list`, `search`, `coverage`) only read supported hub APIs.
Coverage uses current source table/row/column/exact URL, preserves the best retained
archive across later failures, and reads matching local pending work without queue
creation or migration. Unavailable queue state is unknown, never zero. Metadata
availability is distinct from verified artifact bytes and newest-revision coverage.
Soma is an approved shared service, accessed only through its supported row,
subscription and file APIs with an independently revocable consumer credential.
It owns retained captures and metadata. Removal of this consumer preserves retained
archives. No backing storage bindings, platform tokens or another app's credentials.
A browser never receives hub auth. The app never stores user cookies.
Only the manual `capture --attach` command reuses a signed-in browser; the watcher
and backfill never do. It works in its own window and changes nothing else there.
Manual captures publish with the sentinels documented in docs/hub-setup.md.
`adopt-config` checks the already bound local queue and the hub's read-only
configuration surfaces, then publishes a private fallback for non-secret settings.
The original secure credential supplier and managed configuration keep their priority.

## Packaging and installation

The app exports a Nix package and a generic home-manager module. Installed services
run packaged code, never a working tree. Credential input is a secure-storage,
environment or command seam configured by the operator. Deployment requires an
explicit operator decision after package checks; tests and public source publication
are not a runtime deployment.

## Plans

The generic architecture is docs/design.md; the consumer contract is docs/hub-setup.md.
The runner plan is docs/superpowers/plans/2026-10-03-durable-runner.md. Hub changes
use the hub's canonical fixtures and generated contracts. Do not pretend unfinished routes
or a future Iris viewer have shipped.
