# Cloud API with a local render worker

VisionFlow can keep the Console and Control Plane deployed while running the
FFmpeg render worker on an operator's Windows machine. The local process makes
outbound HTTPS requests to the deployed API; it does not need a public port,
local PostgreSQL, a Tailscale database tunnel, or direct database credentials.

This worker consumes durable `render_jobs` created by the Auto Production
handoff. Planning, asset selection, workflow state, and object storage remain
owned by the deployed backend. Input and output media move through short-lived
object-storage URLs.

## Configure the deployed backend

Set these values in the backend's private environment and redeploy it:

| Variable | Required value |
| --- | --- |
| `VISIONFLOW_RENDER_TARGET` | `REMOTE_PERSONAL_WORKER` |
| `VISIONFLOW_RENDER_JOB_BACKEND` | `postgres` |
| `VISIONFLOW_WORKER_TOKENS` | JSON object mapping the worker ID to a unique random token of at least 32 characters, for example `{"desktop-main":"<secret>"}` |
| `VISIONFLOW_OBJECT_STORE_ENDPOINT` | S3-compatible API endpoint, such as the R2 account endpoint |
| `VISIONFLOW_OBJECT_STORE_BUCKET` | Bucket name only, without a path |
| `VISIONFLOW_OBJECT_STORE_ACCESS_KEY_ID` | Private object-storage credential |
| `VISIONFLOW_OBJECT_STORE_SECRET_ACCESS_KEY` | Private object-storage credential |

The backend also needs its current PostgreSQL migrations applied (including
`0021_remote_render_workers`) and the normal production database configuration.
Never put the worker token or object-storage credentials in the frontend
environment.

The Console's JSON batch form submits a `LOCAL_PRODUCTION` request. Deploy a
Control Plane build that supports that request and set
`VISIONFLOW_DURABLE_PRODUCTION=1` for the rollout. The API commits the batch and
its workflow dispatch before returning. A job waiting for a Windows worker
stays in the remote queue. After rendering, open the job in Production to
review its rendered revision. The YouTube schedule becomes eligible after
review and at the saved time. Scheduled upload also requires the running
outbox relay and publisher worker on the configured Redis stream.

The credential variable is named `VISIONFLOW_WORKER_TOKENS` in the current
backend code. `VISIONFLOW_WORKER_CREDENTIALS` is not read by the worker auth
module.

## Configure and run the Windows worker

Use the same worker ID and token configured on the backend. Store the token in
the existing DPAPI-protected token file, created under the same Windows account
that will run the worker. Do not put the plain token in a checked-in file.

From PowerShell:

```powershell
Set-Location D:\VisionFlow\VisionFlow_Bakend
$env:VISIONFLOW_API_BASE_URL = 'https://<your-deployed-api-origin>'
.\scripts\start_local_render_stack.ps1 -WorkerId 'desktop-main' -Check
```

`-Check` verifies FFmpeg/FFprobe, decrypts the local token, registers the worker,
and sends a heartbeat. It does not claim a render job. After it succeeds, start
the worker without `-Check`:

```powershell
.\scripts\start_local_render_stack.ps1 -WorkerId 'desktop-main'
```

Use `-TokenFile` and `-WorkDir` to override the default local paths. The worker
allows one render at a time, renews its lease, checkpoints output locally, and
reconciles upload/completion after a restart. Keep the work directory on a disk
with enough free space for source assets, cache, and final MP4 files.

## Expected flow

1. The deployed backend creates an Auto Production run and persists its render
   job in PostgreSQL.
2. The local worker polls the authenticated render-worker API and claims the
   job using a lease.
3. It downloads inputs using scoped URLs, renders with the canonical FFmpeg
   pipeline, and uploads the result using a scoped URL.
4. The backend verifies the uploaded object and advances the run. The Console's
   Local Renderer indicator should show the worker as online while heartbeats
   are fresh.

If the worker is offline, the backend may still accept a run, but rendering
waits in the durable queue until an eligible worker claims it. A successful
worker registration alone does not prove that a complete video was rendered;
verify one real run through final playback and review after setup.

## Scope boundary

This worker handles Auto Production `render_jobs`. The separate short-form
workflow event consumer and legacy Telegram/MySQL/BullMQ workers are different
execution paths. Do not assume this worker moves those paths to local rendering
until they are explicitly routed through the render-worker API.
