# Runbook: High CPU saturation on a Compute Engine VM

**Owner:** Srinivas B V · **Last reviewed:** 1 Dec 2026
**Applies to:** Linux VMs on Compute Engine with the Google Cloud Ops Agent installed.

> **Background.** This runbook was written after a P1 incident caused by fleet-wide CPU saturation, where the
> first instinct was to roll back the application. The root cause was outside the application, so a rollback
> would not have helped. The runbook therefore makes a **kernel log review mandatory before any rollback**,
> and identifies the process and the technical layer consuming the CPU. All names below are generic; no
> production details are included.

## 1. When to use it

- CPU utilisation above **90% for 5 minutes or more**, or load average above the vCPU count.
- Users report slowness and the VM is the suspected bottleneck.
- Before anyone proposes a rollback for a CPU problem.

**Rule: never roll back before step 3 (kernel review) is recorded in the incident ticket.**

## 2. Prerequisites

| Item | Why |
|---|---|
| Ops Agent installed and reporting (VM → Observability tab shows a green check) | Without it there is no per-process CPU, no CPU-by-state split, no load average and no OS logs. The hypervisor CPU metric alone cannot name the process |
| Cloud Monitoring dashboard "System metric" with a `$vm` variable | One dashboard for every VM; all charts and log panels follow the selected VM |
| Access to Cloud Logging and SSH (or OS Login) to the VM | For the kernel log and on-host checks |

Check the agent on the VM:

```bash
sudo systemctl status "google-cloud-ops-agent*"    # active (running) = healthy
```

## 3. The dashboard (9 widgets, read top to bottom)

| # | Widget | Metric / query | Question it answers |
|---|---|---|---|
| 1 | CPU utilisation | `CPU utilization (OS reported)`, filter `cpu_state != idle`, Sum; thresholds 80 / 90 % | Is the VM really saturated, and since when? |
| 2 | CPU by state | Same metric, Sum **by `cpu_state`**, stacked bar | Which layer: user (app), system (kernel), wait (disk), steal (hypervisor), nice (low-priority jobs)? |
| 3 | Load average (5m) | `CPU load average (5m)`; thresholds at vCPU count and below | Are processes queuing for CPU? |
| 4 | Memory utilisation | `Memory utilization`, filter **`state = used`** | Is this really memory pressure showing up as CPU? |
| 5 | Top processes by CPU | `Process CPU`, Sum by `command`, **Top 10 by mean** (1000 ms/s = 1 vCPU) | Which process is responsible? |
| 6 | Kernel log review | Logs panel (query below) | Is there an OS or kernel problem a rollback would not fix? |
| 7 | Kernel review checklist | Text widget | What does each kernel event mean? |
| 8 | Recent changes | Logs panel on admin audit logs (query below) | Did anything change on the VM just before the spike? |
| 9 | Rollback decision | Text widget (decision table, section 5) | Roll back, scale, fix the VM, or stop a job? |

**Kernel log review** (empty panel = healthy). On RHEL the OS log is `messages`; on Debian/Ubuntu it is `syslog`:

```
resource.type="gce_instance"
(log_id("messages") OR log_id("syslog"))
jsonPayload.message=~"kernel: .*(soft lockup|hung_task|blocked for more than|Out of memory|oom-kill|rcu_sched|throttled|segfault)"
labels."compute.googleapis.com/resource_name"="${vm.value}"
```

**Recent changes** (stop, start, resize, metadata on this VM only):

```
log_id("cloudaudit.googleapis.com/activity")
protoPayload.serviceName="compute.googleapis.com"
protoPayload.resourceName:"instances/${vm.value}"
```

Charts and log panels filter on the **VM name**, not the instance ID, so they keep working when a VM is recreated.

## 4. Procedure during an incident

1. **Confirm saturation.** CPU above 90% for several minutes **and** load above the vCPU count. A short blip with
   no queuing is not an incident.
2. **Locate the layer** with CPU by state:
   - mostly **user** → application code or a user-space job;
   - high **system** → kernel work *or* a process making many system calls (not automatically a kernel fault);
   - high **wait** → disk I/O;
   - high **steal** (over about 10%) → hypervisor contention, not your code.
3. **Kernel gate (mandatory).** Check the Kernel log review panel and record the result in the ticket.
   On the VM, for confirmation:
   ```bash
   sudo dmesg -T | tail -200
   sudo journalctl -k --since "-1h"
   ```
   | Kernel event | Meaning |
   |---|---|
   | `Out of memory` / `oom-kill` | Memory problem, not application code |
   | `soft lockup` / `rcu_sched` stall | Kernel, driver or hypervisor issue |
   | `blocked for more than 120 seconds` (hung task) | I/O wait, not CPU |
   | `throttled` / repeated `segfault` | Host throttling or a crash-restart loop |
   **Any hit → treat as infrastructure. Do not roll back.** No hits → continue.
4. **Find the process** with Top processes; use Memory to rule out memory pressure.
5. **Check for change** with Recent changes, and the deploy history of the application (deploys done inside
   the VM do not appear in audit logs; look for service restarts in the OS log or the CI/CD history).
6. **Decide** with the table below, act, and record the result.

## 5. Decision table

| Finding | Action |
|---|---|
| Kernel event found | **No rollback.** Fix the VM: resize, restart, memory, or escalate to the platform/cloud provider |
| Application process hot **and** a deploy just before the spike | **Roll back.** Confirm CPU drops within 10 minutes |
| Application process hot, no deploy, traffic up | **Scale up or out**: capacity issue |
| Non-application process hot (security scanner, package cache refresh, integrity check, agents) | **Stop or reschedule the job.** No rollback |
| Regular spikes every minute | Check cron for the service account: `sudo crontab -u <service-user> -l` |

**Record in the ticket:** kernel review result, top process, action taken, and the CPU graph after the action.

## 6. Validation (how the dashboard was tested)

A controlled 5-minute load, one busy process per vCPU, stopping by itself:

```bash
nproc
for i in $(seq $(nproc)); do timeout 300 yes > /dev/null & done
# stop early: pkill yes
```

Result in the pilot (4-vCPU RHEL 8 VM):

| Widget | Expected | Observed |
|---|---|---|
| CPU utilisation | Near 100% | About 5% → 100% for 5 minutes, then back to baseline |
| Load average (5m) | Above 4 | Peaked at about 6.8 (the 5-minute average lags) |
| Top processes | `yes` at the top | About 3.5 of 4 vCPUs |
| Memory | Flat | Flat, about 40% |
| Kernel log | Empty | Empty |
| CPU by state | Mostly user | Mostly **system**: `yes > /dev/null` spends its time in write system calls |

Verdict from the decision table: non-application process, no recent change, no kernel event → stop the job, no
rollback. Correct for the test.

**Lesson:** high system CPU alone does not mean a kernel fault. The kernel log decides.

## 7. Pitfalls found while building it

| Pitfall | Fix |
|---|---|
| CPU chart dominated by a line near 95% | That was the idle state: filter `cpu_state != idle` |
| Memory showed about 96% | `state != free` counts the Linux page cache: use `state = used` |
| Threshold drawn at 0.9% | Threshold boxes are in percent: type 90 |
| Top processes showed 45+ lines | Sort & Limit: top 10 by mean |
| Kernel panel always empty | Wrong log name and field: `messages`/`syslog` and `jsonPayload.message` |
| Kernel search matched package names | Match `kernel:` with the colon, not `kernel` |
| Log query syntax errors | Curly quotes from copy-paste: type queries on a normal keyboard |
| Charts broke after a VM was recreated | Filter on VM name, not instance ID |
| Toolbar filter did not reach log panels | Use a saved dashboard variable (`${vm.value}`), not a temporary filter |
| A red text widget looked like an alert when nothing was wrong | Keep reference text neutral; use a scorecard on a log-based metric (`kernel_cpu_events`, 0 = green) for real status |
| Log times misread during an incident | The VM clock was in a different time zone from the responders; check it first |

## 8. Known gaps and next steps

- **Alerting:** add an alert policy (CPU above 90% for 5 minutes) that links to this runbook, so nobody has to
  watch the dashboard.
- **Kernel events tile:** log-based counter `kernel_cpu_events` with a scorecard, 0 = green, 1+ = red.
- **Deploy visibility:** show application releases done inside the VM (service restarts or CI/CD history) in
  Recent changes.
- **As code:** rebuild the dashboard, alert and log-based metric in Terraform in this repo's lab project and
  validate with the same stress test.
