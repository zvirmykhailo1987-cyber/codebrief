# ADR 0004: Job state in the database, Redis only to wake workers; leases for crash recovery

Status: accepted

## Context

The service indexes many repositories. Workers can crash, be killed by the orchestrator or lose the
network; a job must not be lost or run twice to completion with conflicting results.

## Decision

* The `jobs` table is the source of truth: id, state (`queued`, `running`, `done`, `failed`),
  attempts, holder, `lease_until`, result, error.
* **Idempotent ids:** `sha1(repo | root | content snapshot)`. Enqueueing the same tree twice returns
  the same job; a changed tree is a new job. Re-indexing an unchanged snapshot is a no-op anyway.
* **Claim with a lease:** a worker claims a job in one conditional update (only if queued, or running
  with an expired lease, and attempts below the limit) and heartbeats every `lease/3`.
* **Crash recovery:** a dead worker stops heartbeating; any worker's reaper re-queues jobs whose lease
  expired. `tests/test_worker.py` kills a real worker process mid-job; `scripts/e2e_check.py --compose`
  kills a worker container in the compose stack and checks another worker finishes the job.
* **Retries:** a failed attempt goes back to `queued` (only its current holder can do that) and its id
  is pushed again after an exponential backoff, until `CODEBRIEF_MAX_ATTEMPTS`; then `failed` with the
  error kept. A `failed` job can be given a fresh set of attempts once the cause is fixed
  (`worker.retry`, `POST /api/jobs/{id}/retry`); nothing else can be retried.
* **Names:** an enqueue whose repository name is already indexed from a different folder is refused
  (409) unless the request says `"replace": true`; without a name, a second folder with the same base
  name gets the name plus a short path hash.
* **Redis** (`LPUSH`/`BRPOP` on `codebrief:jobs`) only carries ids so idle workers wake at once. Losing
  Redis loses no work: without it workers poll the table (`StoreQueue`).

## Consequences

* At-least-once execution: a worker that is merely slow past its lease can be overtaken; indexing is
  idempotent, so the second run produces the same snapshot. Its late heartbeat fails and it stops renewing.
* No scheduler, priorities or per-tenant quotas.
