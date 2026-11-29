# Native Action Recovery

Development API for APP process-restart recovery. Authentication remains required. Queries are observations only: no replay, scheduler reload, current-task inference, marker repair or collection mutation.

## Installation Binding

`GET /api/about/native/installation` returns:

```json
{"ok":true,"installation":{"status":"ready","installation_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}
```

The same `installation` is included in native maintenance info, with `installation_identity` and `action_receipts` capabilities. Identity persists in the root `.fls-installation.json`, outside restored data, and is independent of managed instance/boot IDs. It works for ordinary WSGI workers. Startup alone may create it, under a cross-process lease and durable atomic publication. A valid copied marker at a different root receives a new ID. Corrupt existing markers are preserved and disable binding, with no temporary replacement ID.

Missing, changed or corrupt identity after startup yields 503 with status `unavailable` and null ID. GET never initializes, locks or repairs identity. API responses expose neither root path nor device/inode metadata.

Clients may send `X-FLS-Installation` on business API requests. After authentication, malformed/empty values yield 400, a different installation yields 409, and unavailable evidence yields 503. Requests without the header retain compatibility. Authentication/setup endpoints are excluded so credentials can be established independently. Error responses and observations use `Cache-Control: no-store`.

## Action Checkpoints

- `GET /api/task/requests/<request_id>`
- `GET /api/task/config-requests/<request_id>` (task configuration saves)
- `GET /api/collection/requests/save/<request_id>`
- `GET /api/collection/requests/delete/<request_id>`

IDs are exactly 32 lowercase hex characters. Query arguments are rejected. Responses wrap `receipt` with `request_id`, `kind`, `state`, `saved`, and `results` containing only `target_id`/`status`. Task receipts additionally return `action` and `reload_required`. No raw messages, input drafts, task configuration or stored collection content are returned.

`recorded` means a final durable checkpoint exists; task rows can be succeeded/skipped/failed/not_attempted. Intermediate checkpoints and final unknown task rows retain `unknown`. `saved` is a persisted boolean only when present, otherwise null; task run/stop often have no saved flag. Collection prepared/delete-partial checkpoints are unknown. A completed save/delete is saved=true; an explicitly persisted failed save is saved=false. These are historical conclusions about the original request, not a claim about the current task/collection contents.

Missing records return 404 without `saved`. Invalid IDs/query arguments return 400. Malformed, oversized, duplicated-field or linked records return 503 without `saved`. Data restore exclusion retains the shared 503 busy response with `Retry-After: 1`. Reads are bounded to 1 MiB, reject symlink parents and hardlinked/reparse receipt files, and do not write receipts. An opened previous atomic checkpoint may remain observable while a writer publishes its next checkpoint.

The APP must durably store only canonical panel URL, installation ID, kind, request ID and timestamp before sending a mutation. Storage failure must prevent dispatch. After restart, query with the recorded installation header and original request ID. A missing or corrupt receipt never authorizes automatic retry. No API guarantees exactly-once execution after arbitrary filesystem damage; unresolved outcomes remain unknown for explicit user review.

## Task Configuration Checkpoints

Since develop `20261129.8`, the request-only configuration endpoint returns the
same receipt envelope with kind `task_config`, exactly one task ID/status result,
and a boolean `cleanup_required`. It reads the existing signed checkpoint under
`.task_config_requests`, even after task deletion or later configuration edits.
It does not return the configuration path, content, fingerprint or signature.
The prepared checkpoint stays unknown/saved=null; saved and not_saved checkpoints
are recorded with saved=true/false and succeeded/failed respectively. A cleanup
flag describes the historical receipt and does not authorize cleanup during GET.

Configuration receipts use their existing stricter 8192-byte limit and HMAC
verification, with duplicate-field, file identity, hardlink and reparse checks.
The original task-bound GET and POST contracts remain available. Missing and
corrupt evidence are preserved and never reconstructed from current files.

## Proxy Configuration Checkpoints

Since develop `20261129.12`, `GET /api/proxy/action-requests/<request_id>`
returns kind `proxy_config`, action `new`/`edit`/`toggle`/`delete` and exactly
one target ID/status. A completed checkpoint is recorded/saved=true/succeeded;
prepared and failed checkpoints remain unknown/saved=null/unknown, even when
the current proxy happens to match. No current proxy or task references are
read, no probe or mutation is started, and no record is rewritten.

The shared bounded reader enforces the same 1 MiB/duplicate/link/identity
guards. Native HMAC validation, input version, scope and deterministic new
target checks are retained through the existing shared proxy validator.
Unsigned legacy Web receipts are unavailable (503) here and continue to work
through the unchanged legacy endpoint. The DTO exposes no address, name,
credentials, fingerprint, version, signature or exception text. Historical
success does not establish whether the proxy currently exists or matches.
