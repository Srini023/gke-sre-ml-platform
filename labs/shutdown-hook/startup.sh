#!/bin/bash
# Startup script for the shutdown-hook lab (metadata key: startup-script). Runs as root on every boot.
# Sets up: the tool under test, a demo app with its own control script, a fake load-balancer drain,
# and log shipping to Cloud Storage. Lab settings come from instance metadata, so experiments only change metadata.
set -uo pipefail
md() { curl -fsS -H "Metadata-Flavor: Google" \
  "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1" 2>/dev/null || true; }
TOOL_REF="$(md tool-ref)"
mkdir -p /opt/lab /var/www
echo "demo app on $(hostname)" > /var/www/index.html

# 1. the tool under test, pinned to a commit of the public repo
curl -fsS -o /opt/lab/graceful_shutdown.py \
  "https://raw.githubusercontent.com/Srini023/gke-sre-ml-platform/${TOOL_REF:-main}/tools/graceful-shutdown/graceful_shutdown.py"

# 2. shared helper: read a metadata attribute
cat > /opt/lab/md.sh <<'EOF'
#!/bin/bash
curl -fsS -H "Metadata-Flavor: Google" \
  "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1" 2>/dev/null || true
EOF

# 3. app control script: stop | status (the hook must not use "systemctl stop" during shutdown)
cat > /opt/lab/app-ctl.sh <<'EOF'
#!/bin/bash
case "$1" in
  stop)   pkill -TERM -f "http.server 8080" && echo "app: stopping" ;;
  status) if pgrep -f "http.server 8080" >/dev/null; then echo "app: running"; else echo "app: stopped"; fi ;;
esac
EOF

# 4. fake load-balancer drain; behaviour from metadata drain-mode = ok | fail | slow
cat > /opt/lab/drain.sh <<'EOF'
#!/bin/bash
mode="$(/opt/lab/md.sh drain-mode)"; bucket="$(/opt/lab/md.sh lab-bucket)"
case "${mode:-ok}" in
  fail) echo "drain: load balancer API error (simulated)"; exit 1 ;;
  slow) s="$(/opt/lab/md.sh slow-seconds)"; echo "drain: slow load balancer (simulated, ${s:-100}s)"; sleep "${s:-100}" ;;
esac
echo "pool member disabled at $(date -u +%T)" | gcloud storage cp - "gs://${bucket}/drain/$(hostname)-$(date +%s).txt" --quiet
echo "drain: pool member disabled"
EOF

# 5. log shipping: the app log goes to Cloud Storage (stands in for the NAS)
cat > /opt/lab/ship-logs.sh <<'EOF'
#!/bin/bash
bucket="$(/opt/lab/md.sh lab-bucket)"
gcloud storage cp /var/log/demo-app.log "gs://${bucket}/app-logs/$(hostname)-$(date +%s).log" --quiet
EOF
chmod +x /opt/lab/*.sh

# 6. demo app as a systemd service.
# Units stop in reverse start order: Before= makes systemd stop this app only AFTER
# google-shutdown-scripts.service has run the shutdown hook, so the hook finds the app still running.
cat > /etc/systemd/system/demo-app.service <<'EOF'
[Unit]
Description=Demo app for the shutdown-hook lab
After=network-online.target
Before=google-shutdown-scripts.service

[Service]
ExecStart=/usr/bin/python3 -m http.server 8080 --directory /var/www
StandardOutput=append:/var/log/demo-app.log
StandardError=append:/var/log/demo-app.log

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now demo-app
sleep 2
for i in 1 2 3; do curl -s -o /dev/null localhost:8080/; done   # some traffic for the log
echo "LAB-STARTUP: app=$(/opt/lab/app-ctl.sh status) tool=$(test -s /opt/lab/graceful_shutdown.py && echo ok || echo MISSING)"
systemctl list-unit-files 'google*' --no-legend --no-pager | sed 's/^/LAB-STARTUP: unit /'
