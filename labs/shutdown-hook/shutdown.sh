#!/bin/bash
# Shutdown hook for the lab (metadata key: shutdown-script). Compute Engine runs it when the VM stops.
# It records what systemd shows at that moment, runs graceful-shutdown, and uploads its own log.
bucket="$(/opt/lab/md.sh lab-bucket)"
deadline="$(/opt/lab/md.sh hook-deadline)"
step="$(/opt/lab/md.sh step-timeout)"
force=""; [ "$(/opt/lab/md.sh hook-force)" = "true" ] && force="--force"
LOG=/var/log/shutdown-hook.log
{
  echo "LAB-HOOK: start $(date -u +%T.%3N) deadline=${deadline:-60}s step-timeout=${step:-20}s drain-mode=$(/opt/lab/md.sh drain-mode) force=${force:-no}"
  echo "LAB-HOOK: systemd jobs queued right now:"
  systemctl list-jobs --no-legend --no-pager | grep -E "(shutdown|reboot|halt|poweroff|final|umount)\.target" | sed 's/^/LAB-HOOK:   /'
  echo "LAB-HOOK: app before: $(/opt/lab/app-ctl.sh status)"
  python3 /opt/lab/graceful_shutdown.py $force \
    --drain-cmd /opt/lab/drain.sh \
    --stop-cmd "/opt/lab/app-ctl.sh stop" \
    --status-cmd "/opt/lab/app-ctl.sh status" --stopped-text stopped \
    --log-cmd /opt/lab/ship-logs.sh \
    --deadline "${deadline:-60}" --step-timeout "${step:-20}" --poll 1 2>&1 | sed -u 's/^/LAB-HOOK: /'
  echo "LAB-HOOK: graceful-shutdown exit=${PIPESTATUS[0]}"
  echo "LAB-HOOK: end $(date -u +%T.%3N)"
} 2>&1 | tee -a "$LOG"
gcloud storage cp "$LOG" "gs://${bucket}/hook/$(hostname)-$(date +%s).log" --quiet
