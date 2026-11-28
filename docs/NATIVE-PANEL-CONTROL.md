# Native Panel Control

Development API for explicit restart/stop of a verified managed startup. Both clients and Web retain authentication/CSRF checks. External WSGI has no native control capability. GET never starts, repairs or replays control.

`POST /api/about/native/control-requests` accepts exactly:

```json
{
  "request_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "action": "restart",
  "expected_instance_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "expected_boot_id": "cccccccccccccccccccccccccccccccc",
  "confirm": true
}
```

IDs are 32 lowercase hexadecimal characters; action is `restart` or `stop`. JSON is limited to 4 KiB and duplicate fields/query arguments are rejected. A new request returns 202, an identical existing ID returns its original record with 200, changed content returns 409. `GET /api/about/native/control-requests/<request_id>` returns the original record. A missing record or connection failure does not prove that control never executed.

The response wraps `operation` with action, original installation/boot, request ID, phase/status, timestamps, dispatcher activity, bounded error information and an optional observed boot. Status is `accepted`, `dispatched`, `restart_observed`, `rejected` or `unknown`. `restart_observed` means a managed startup of the same installation with a different boot was observed after the start command returned. It is not a causal proof that this request alone produced the new boot. Stop never returns a "stopped" result.

Signed records and their private key live in `.panel-control` outside restored data. Limits are 1000 permanent request IDs and 16 KiB per receipt. Old IDs are not deleted to recover capacity. At most one non-rejected request per boot is admitted; any live dispatcher also blocks admission for a replacement boot. The independent dispatcher holds its own per-request and global leases. The explicit owner/dispatcher handshake is:

```text
accepted -> ready -> dispatched -> armed
restart: original owner releases lock -> start_requested -> start_returned
stop: original owner releases lock -> owner_released
```

The real owner exits itself only after durable authorization. No delayed numeric PID is signaled. Restart invokes only `start`, never an old stop/restart command. No startup hook or GET resumes a previous intent. SourceOperation coordinates dispatch with source updates and restore admission.

The root-level instance marker v2 persists the latest real boot and timestamp so an old dispatcher can detect replacement. v1 markers upgrade on the next real registration while preserving installation identity. Data commit/rollback does not change the marker. Corrupt markers are not repaired by reads or failed registration.

Capability reads inspect managed identity and the control script without executing deployment commands. POST additionally checks systemd ownership and a restart policy compatible with deliberate successful exit. An actual owner under systemd uses a separate `systemd-run --service-type=exec` unit so service cgroup cleanup does not terminate the dispatcher. `Restart=always/on-success` is unsupported. A loaded service with a different MainPID is not treated as this installation's service.

Validation uses temporary roots, harmless platform scripts, real child-process handoff and authenticated routes. Linux/Windows CI includes the control and identity tests. Live systemd and real installed panel control require isolated manual acceptance; mock command assertions do not prove those deployment paths. Stable services are not controlled during development.
