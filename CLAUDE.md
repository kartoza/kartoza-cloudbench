# CloudBench — notes for Claude

## Working conventions

- CI runs `ruff check .` and `black --check .`. Format with **black**, only the
  files you changed — never `ruff format`, never whole directories.
- Don't run `makemigrations`; the maintainer makes migrations themselves.
- Don't commit unless asked.
- Use `time.monotonic()` for deadlines/durations, `timezone.now()` for
  timestamps that are stored. In tests, don't patch `time.monotonic` (it's the
  global function); set the timeout setting instead.

## CloudNativeGIS conversions (`apps/s3/cng_lite.py`)

A conversion is a `CngLiteJob` run by `CNGProcessingClient`, one step per
status, so a restart carries on from wherever its status says
(`resume_interrupted_conversions`). Requests to CloudNativeGIS and GeoHosting
are logged in `CngLiteJobLog` (sensitive values redacted).

Two modes, chosen by `CLOUDNATIVEGIS_ON_DEMAND`:

- **Non-demand**: every job runs on the fixed `CLOUDNATIVEGIS_URL` /
  `CLOUDNATIVEGIS_API_TOKEN`.
- **On-demand**: each job gets its own Hetzner server, started and deleted by
  GeoHosting (`~/Development/GeoHosting`) through its OAuth-protected API
  (`apps/core/geohosting.py`, `GeoHostingClient`).

```
[PENDING]
   ▼
[PROVISIONING]  CngLiteJob.provision()
   non-demand: url/token from settings
   on-demand:  POST GeoHosting /servers/ {job_id, username, hetzner_server_id}
                 400 account not linked / type not enabled ───→ error
                 409 "being deleted" → wait, POST again
               poll GET /servers/<job_id>/ (no deadline — GeoHosting decides)
                 provisioning → wait
                 failed ──────────────────────────────────────→ error
                 404 / deleted → POST again
                 ready → url + token of its server
   wait_until_healthy(): GET {url}/health, max 600s ──────────→ error
   ▼
[PUSHING]       POST to cng-lite, with a presigned URL to the source
[POLLING]       GET /api/v1/jobs/<id> - in a loop; or, with CLOUDNATIVEGIS_CALLBACK_URL,
                once, then CNG calls back (apps/s3/cng_callback.py) and the run ends
[VERIFYING]     check the results CloudNativeGIS uploaded straight to the bucket
[PUBLISHING]    upload to S3 + Portolan catalog
   ▼
finish_job(outcome)   ◄── an error at any step (outcome = completed / failed)
   non-demand: straight to the final status
   on-demand:  [DEPROVISIONING] (outcome saved)
                 DELETE GeoHosting /servers/<job_id>/
                   204 → done
                   202 → token cleared, poll GET until deleted / 404
                 a failed delete is only logged; the outcome stands
   ▼
[COMPLETED] / [FAILED]   (completed_at set)
```

Cancelling (`DELETE /api/s3/conversion/jobs/<id>`, `cng_lite.cancel_job`):
allowed while pending … polling (not once verifying/publishing). The job goes
`CANCELLING`; whatever runs it stops at its next `update_job`/poll
(`JobCancelled`), then `finish_job(CANCELLED)` — deprovisioning on demand.
Jobs depending on it (a GeoPackage's raster job) are cancelled with it; a
restart finishes a `CANCELLING` job as `CANCELLED`.

| | Non-demand | On-demand |
|---|---|---|
| `is_valid()` | `CLOUDNATIVEGIS_URL` set | GeoHosting configured (`GEOHOSTING_URL`, client id/secret) |
| `health()` / `availability()` | `GET {CLOUDNATIVEGIS_URL}/health` | GeoHosting's `/healthy/` OK **and** one of `/server-types/` in stock (`available`, from Hetzner's `server_types[].locations[].available`) |
| Tools API `cloudnativegis` | `onDemand: false`, `servers: []` | `onDemand: true`, `servers`: the enabled types |
| Server type | — | picked in the upload dialog (`serverTypeId`, required); saved as `hetzner_server_id`, its specs in `hetzner_server_specification` |
| Provisioning | URL/token from settings | POST, poll until `ready` |
| `/health` wait | max 600s (`CLOUDNATIVEGIS_PROVISIONING_TIMEOUT`, hardcoded) | same (normally instant: GeoHosting already checked it) |
| Finishing | straight to completed/failed | deprovisioning, then completed/failed |

Resuming after a restart:

| Status | Carries on with |
|---|---|
| `pending` / `provisioning` | `provision()` again (on-demand: same server for the same job) |
| `pushing` … `publishing` | `wait_until_healthy()`, then that step |
| `deprovisioning` | deleting the server only, then `outcome` (mosaics too) |
| any other active mosaic | failed via `finish_job`, which still deletes its server |

Callbacks (`CLOUDNATIVEGIS_CALLBACK_URL` set): the push sends CNG `{url, secret}`
(secret = HMAC(SECRET_KEY, job id), nothing stored); CNG POSTs signed
`processing`/`done`/`failed` events (`X-CNG-Timestamp`, `X-CNG-Signature`);
`done`/`failed` only make CloudBench GET the job itself. POLLING -> VERIFYING is
an atomic claim, so a callback, a `reconcile` (job quiet for
`CLOUDNATIVEGIS_CALLBACK_RECONCILE_AFTER`, from the Jobs list / bulk
coordinator) and a restart's resume never all publish it. A CNG that doesn't
answer `"callback": "accepted"` is polled as before. Mosaics still poll.

Sweep (`cng_lite.sweep_conversions`): what the Jobs list does for its viewer's
jobs (`reconcile`, `expire_stalled_job`, `expire_stalled_inspection`), for every
active job gone quiet - so a lost callback or a dead thread still times out and
deletes its on-demand server with nobody watching. `manage.py sweep_conversions
[--every N]`, run by the worker (inline: started by `entrypoint.sh` with
gunicorn) (`CLOUDNATIVEGIS_SWEEP_INTERVAL`, default 60, 0 = off), and the
"Check on quiet conversions" button on the admin's job list.

Background work (`apps/s3/background.py`): every background thread for
conversions, bulk coordinators, mosaics, GeoPackage staging/inspection and
callbacks is started with `background.start(func, *args)`; `func` is marked
`@background.task`, its args JSON-serialisable (ids, strings). With
`CLOUDBENCH_BACKGROUND=inline` that's a thread of the web process; with
`worker` it's a `BackgroundTask` row the worker container (`manage.py
run_worker`, same image) claims and runs in a thread, deleting it after. The
worker starts by dropping the tasks it had claimed, then resumes interrupted
jobs as `resume_conversions` does (skipping those with a task still waiting),
runs the sweep, and polls for tasks. Whatever loads a job/batch and runs it
holds `background.exclusive(id)` first and checks it's still active, so a
waiting task and the resume never run one job twice. Run one worker only.
Tests patch `apps.s3.background.threading.Thread`.

VRT of a raster dataset (`apps/s3/bulk_dataset.py`): once a batch's layers are
done, CloudNativeGIS's `/api/v1/raster-vrt` builds the VRT and overview from
presigned COG URLs and uploads them; it's polled as a coordinator step (state
in `batch.raster_dataset`: `cngJobId`, then `built`). The PMTiles are started
as soon as it's built, then CloudBench writes the catalog
(`bulk_vrt.publish_raster_dataset(built=...)`). On demand it uses the server
`release_idle` keeps. No server, no endpoint, a failed job or past
`CLOUDNATIVEGIS_VRT_TIMEOUT` (3600): CloudBench builds it itself, as it also
does for the admin's rebuild and for a separate VRT collection (`create_vrt`).

PMTiles of a raster dataset (`apps/s3/bulk_pmtiles.py`): a bulk upload asked
for them (`pmtiles_options`: colour ramp, zooms, WebP/PNG) gets them once its
dataset is built, as one more coordinator step (`step`, never waiting; state
in `batch.pmtiles`). CloudBench sends CloudNativeGIS's
`/api/v1/raster-pmtiles` the dataset's VRT with presigned sources
(`bulk_vrt.remote_vrt`) and presigned part URLs of a multipart upload it
started for `<dataset>/<dataset>.pmtiles`; it polls the job (no callback),
completes the upload, checks it and lists it as the collection's `pmtiles`
asset. On demand it runs on one of the batch's servers, which
`bulk_servers.release_idle` keeps for it once the layers are done (or a new
one); cancelling the batch aborts the upload. The admin's "Draw PMTiles
again" redraws them; retrying failed layers draws them again too.

Timeouts on the on-demand server's start/delete are GeoHosting's job, not
CloudBench's: CloudBench polls until GeoHosting says ready/failed/deleted.

## On-demand servers: plan and status

GeoHosting side (`django_project/geohosting_controller/`):

| # | Work | Status |
|---|---|---|
| G1 | `HetznerClient` as a service (`connections/hetzner.py`) | done |
| G2 | `EncryptedCharField`, `HetznerServerType` catalog (admin "Sync from Hetzner"), `HetznerServer`, `CloudBenchLog`, admin | done |
| G3 | `start()` / `remove()`, Celery tasks `spin_up_server` / `delete_server` | done |
| G4 | API `POST /servers/`, `GET` / `DELETE /servers/<job_id>/` (OAuth scope `cloudbench` only) | done |
| G5 | Reaper (Celery beat) for stuck/forgotten servers | deferred — **required before production** |
| G6 | Tests for G1–G4 | written, not run |

CloudBench side:

| # | Work | Status |
|---|---|---|
| C1 | `CngLiteJobLog` model + read-only admin inline; logs push (always), poll (done/failed/404/error) | done |
| C2 | `GeoHostingClient.create_server` / `get_server` / `delete_server`, logged as target `geohosting` | done |
| C3 | On-demand `CngLiteJob.provision()` (no CloudBench-side deadline) | done |
| C4 | `DEPROVISIONING` status, `outcome` field, `CngLiteJob.deprovision()`, `finish_job()`; mosaic uses it; frontend treats `deprovisioning` as active | done |
| C5 | Resume `provisioning` (server gone → ask again) and `deprovisioning` | done |
| C6 | Tests (`test_core_geohosting.py`, `test_s3_on_demand_provision.py`, `test_s3_deprovision.py`, `test_s3_cng_lite_job_log.py`) | written, not run |

Decisions:

- Auth: CloudBench uses an OAuth client-credentials token, scope `cloudbench`,
  which GeoHosting only grants the Application whose client id is
  `CLOUDBENCH_OAUTH_CLIENT_ID`. OAuth only, no session.
- The job's owner username must be a GeoHosting user (400 otherwise).
- Asynchronous: POST answers 202, Celery spins the server up, CloudBench polls.
- The cng-lite token is stored encrypted on both sides and cleared once the
  server is deleted.
- Server type: the user picks one of GeoHosting's enabled x86 `HetznerServerType`s
  (by id) in the upload dialog; it's required on demand. Only that one is
  started — out of stock fails the job, no fallback.
- `HetznerServerType` sync: a changed price/currency is a new row (no unique
  constraint), taking over `enable` from the old one; the old row is kept.
- No CloudBench-side timeout for starting/deleting a server, and no stale
  handling there: GeoHosting handles it.
- GeoHosting never waits for Hetzner inside a task: `spin_up_server` /
  `delete_server` only create/delete the server and save Hetzner's
  `action_id`; the beat task `check_servers` (every 10 s) carries each
  provisioning/deleting instance on (action done → cng-lite up → ready;
  deletion done → deleted), with `START_TIMEOUT` (10 min) and
  `PICKUP_TIMEOUT` (5 min). A worker restart loses nothing.

Still to do:

- Run the tests on both sides (migrations are made: CloudBench `s3` up to
  `0017` - main's `0015_cnglitejob_verifying_status`, then this branch's
  `0016` outcome/deprovisioning and `0017` hetzner_server_id; the
  cancelling/cancelled statuses still need one - GeoHosting
  `geohosting_controller` `0002`, plus `action_id`).
- Rebuild the frontend bundle (`make build-frontend`): the one in `static/`
  predates the per-step statuses and the server picker.
- G5 reaper (its max server age is undecided, e.g. 7 hours).

Deferred:

- Internal/private network to the cng servers (public IP for now).
- A limit on how many servers (and how much cost) can run at once (a bulk upload has
  its own, `CLOUDNATIVEGIS_BULK_MAX_SERVERS`, per batch).
- One server for both of a GeoPackage's jobs (vector + raster).
- Reading a GeoPackage's layers straight from S3. The upload dialog's
  inspection (`inspect_geopackage`) no longer asks CloudNativeGIS: CloudBench
  reads the staged copy on disk itself (`geopackage.read_contents`, ogr2ogr),
  so it works on demand too. The goal is GDAL `/vsicurl/<presigned URL>`
  (only the gpkg_* tables are fetched), for uploads straight to S3; it works
  on MinIO but fails on DigitalOcean Spaces ("Unable to open datasource",
  even with `CPL_VSIL_CURL_USE_HEAD=NO`).
- (Optional) listing `cryptography` in GeoHosting's `requirements.txt`.
