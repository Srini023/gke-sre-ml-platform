# Lab: testing a VM shutdown hook on Compute Engine

Runs [`graceful-shutdown`](../../tools/graceful-shutdown) as a real Compute Engine shutdown hook
(metadata key `shutdown-script`) and tests what happens when the VM stops: what systemd shows, whether each
step runs, and what Compute Engine does when the hook takes too long. Findings: [Day 22 notes](../../docs/day22-notes.md).

| File | What it does |
|---|---|
| [`startup.sh`](startup.sh) | Metadata `startup-script`. Downloads the tool at a pinned commit, installs a demo app (systemd service), its control script, a fake load-balancer drain and log shipping to Cloud Storage |
| [`shutdown.sh`](shutdown.sh) | Metadata `shutdown-script`. Records the systemd jobs queued at shutdown, runs `graceful-shutdown`, uploads its own log |
| [`results/hook-log.txt`](results/hook-log.txt) | The hook log from all six experiments |

Every experiment is chosen with instance metadata, so nothing on the VM is edited by hand:

| Metadata key | Values | Effect |
|---|---|---|
| `drain-mode` | `ok`, `fail`, `slow` | the fake drain succeeds, fails, or sleeps `slow-seconds` |
| `hook-deadline` | seconds | `graceful-shutdown --deadline` (total budget) |
| `step-timeout` | seconds | `graceful-shutdown --step-timeout` (limit per command) |
| `tool-ref` | commit | which version of the tool the VM downloads |
| `lab-bucket` | bucket name | where markers, app logs and hook logs go |

## Run it (about 45 minutes, a few cents)

```bash
export PROJECT=<project> ZONE=europe-west3-a REGION=europe-west3 BUCKET=<project>-shutdown-lab SA=shutdown-lab
gcloud storage buckets create gs://$BUCKET --location=$REGION --uniform-bucket-level-access
gcloud iam service-accounts create $SA --display-name="shutdown-hook lab VM"
# the VM may only write to this one bucket
gcloud storage buckets add-iam-policy-binding gs://$BUCKET \
  --member="serviceAccount:${SA}@${PROJECT}.iam.gserviceaccount.com" --role=roles/storage.objectAdmin

gcloud compute instances create shutdown-lab-vm --zone=$ZONE \
  --machine-type=e2-small --image-family=debian-12 --image-project=debian-cloud --boot-disk-size=10GB \
  --service-account=${SA}@${PROJECT}.iam.gserviceaccount.com --scopes=cloud-platform \
  --metadata-from-file=startup-script=labs/shutdown-hook/startup.sh,shutdown-script=labs/shutdown-hook/shutdown.sh \
  --metadata=lab-bucket=$BUCKET,tool-ref=<commit>,drain-mode=ok,hook-deadline=60,step-timeout=20,slow-seconds=100

# one experiment: change metadata, start, stop, read the hook log
gcloud compute instances add-metadata shutdown-lab-vm --zone=$ZONE --metadata=drain-mode=fail
gcloud compute instances start shutdown-lab-vm --zone=$ZONE && sleep 60
gcloud compute instances stop shutdown-lab-vm --zone=$ZONE
gcloud storage cat "$(gcloud storage ls gs://$BUCKET/hook/ | sort | tail -1)"
```

## Tear down and verify

```bash
gcloud compute instances delete shutdown-lab-vm --zone=$ZONE --quiet
gcloud storage rm -r gs://$BUCKET
gcloud iam service-accounts delete ${SA}@${PROJECT}.iam.gserviceaccount.com --quiet
gcloud compute instances list; gcloud compute disks list; python3 tools/gke-guard/gke_guard.py
```

## Design notes

- **The hook must not stop the app with `systemctl stop`.** It runs inside `google-shutdown-scripts.service`
  while systemd is already processing the shutdown, so a new stop job can wait on the hook itself. The app is
  stopped through its own control script instead.
- **`Before=google-shutdown-scripts.service` on the app unit.** Units stop in reverse start order, so systemd
  stops the app only after the hook has run; the hook finds it running (confirmed in every experiment).
- **The hook appends to a log file on disk as well as uploading it**, so a run that Compute Engine kills is
  still readable after the next boot (that is how experiment 5 was observed).
