# fleet-watch

Mutual fleet monitor for a home AI lab. Two small always-on boxes
(e.g. an Arduino Uno Q and a Raspberry Pi 4) watch each other and the
rest of the fleet, and send [ntfy](https://ntfy.sh) push alerts when
something needs attention.

## How it works

Every run (cron, every 10 minutes):

1. **Health checks** over passwordless SSH: reachability, load vs cores,
   disk and inode usage, memory, OOM kills from the last 24h
   (`OOM_WINDOW_HOURS`), Ollama API, temperature (warn at `TEMP_WARN`,
   default 80C), failed systemd services, pending-reboot flag, SMART
   disk health (see [Drive health](#drive-health)), read-only remounts, disk/filesystem errors
   in dmesg, and NTP clock sync.
2. **Stuck-job detection**: a duel/inference process alive plus its newest
   per-duel transcript not growing plus the inference server pegged =
   stuck (CRIT). A stale log with an idle server = probably loading the
   next model (WARN).
3. **Peer heartbeat**: each monitor checks the other's heartbeat timestamp.
   Two consecutive failures = the peer is silent (CRIT) — so if one box
   dies, the other tells you.
4. **Model triage, only when something looks off**: clean runs skip the
   model entirely. When checks trip, the model is called once per issue
   group — per flagged host, and per flagged filesystem — and each call
   sees only its own group's findings, so its explanation can't wander
   onto the wrong host or the wrong disk. The script assembles the
   alert, owns the severity, and appends a read-only check chosen by
   code; the model only writes plain-language prose. If the triage
   endpoint is unreachable, the alert goes out with the rule-based
   findings instead — plus a WARN that the triage brain is offline.
5. **Disk detail**: when a mount crosses the warn/crit threshold, the
   run collects the largest entries on that mount, and the disk group's
   triage call sees only that mount's entries.
6. **Expansion checks** (config-driven; an empty list disables one):
   - **fileList health** — every fileList web UI must return an HTTP
     answer (its normal answer is a 302 login redirect), and on the
     Vostro the job-worker process must be alive: a dead worker strands
     queued jobs silently while the UI looks fine.
   - **NerdMiner drop-off** — swarm membership is the union of every
     miner's `/swarm` device list; a miner that was seen and drops out
     alerts (debounced), one that was never seen never does.
   - **Newly failed systemd units, daily** — per-host baselines mean
     only units that fail *newly* alert; pre-existing failures baseline
     silently. Hosts the watcher cannot SSH to are coverage gaps in the
     report, not alerts.
   - **usenetFetch stall** — only armed while the process runs (not
     running is its normal state): releases pending plus state-DB
     mtime, process CPU time, and pending count *all* frozen for
     `USENET_STALL_MIN` minutes (default 60) means stalled. Slow but
     alive always moves one of the three.
7. **Service checks** (2026-11-15; config-driven, empty disables):
   - **dxticker** (`DXTICKER_HEALTH_URL`): the `/health` endpoint must
     answer, show `mqtt_connected`, and report a spot within
     `DXTICKER_STALE_SEC` (default 1800). Every problem is debounced over
     2 runs. dxticker alerts on a stalled feed itself; this check exists
     for the case it can't report: the process being dead.
   - **upstream** (`UPSTREAM_HOST`): over SSH, the last run's `Result`
     must be `success` and the timer must have fired within
     `UPSTREAM_MAX_AGE_H` (default 5; it runs every 2 h). A single failed
     run is also caught by upstream's own `OnFailure` hook. This check
     flags a stuck timer.
   - These findings are self-explanatory, so their alert text is
     script-owned: no model call for these groups.
8. **Host coverage from `~/MACHINES`** (2026-11-15; `MACHINES_SOURCE`,
   empty disables): the Vostro's host list is fetched over SSH at most
   every `MACHINES_REFRESH_H` (default 24) and cached in the state dir,
   so a Vostro outage never blinds the watcher. Full checks run on
   `FLEET_HOSTS` + `MACHINES`, minus this watcher's own addresses, the
   peer and `HOST_EXCLUDE`. A host that answers but refuses this
   watcher's login (unknown host key, key auth) is a WARN coverage
   finding with the fix in the hint; it's never a CRIT "unreachable".
9. **Triage time budget** (`TRIAGE_BUDGET_SEC`, default 240): the model
   calls of one run share this budget. Groups past it go out as raw
   findings, so a busy triage box can't push a run past cron's 540 s
   `timeout` and silence the heartbeat. More hosts means more groups.

## Coexistence with duels

The health checks and heartbeats are plain SSH — no impact on running
duels. The triage model call only fires when something already looks
wrong. When triage runs on a remote box (`OLLAMA_HOST` pointing
elsewhere), nothing loads locally at all, so duels are completely
unaffected. With local triage the old OOM guard still applies: if a duel
is mid-turn with a *different* model in memory, the triage call is
skipped (loading two models at once OOM-killed small boxes before) and
the alert goes out with the rule-based findings instead.

## Remote triage

By default the triage model runs on the monitor itself (`OLLAMA_HOST`
defaults to `http://localhost:11434`). Point it at a bigger always-on
box for better verdicts and zero local memory pressure:

```bash
OLLAMA_HOST="http://192.168.1.236:11434"
MODEL="qwen3.5:4b"
```

The target's Ollama must listen on the LAN (`OLLAMA_HOST=0.0.0.0` in
its systemd environment — note: Ollama has no auth, so keep this
LAN-only). The monitor probes the endpoint every run and raises a WARN
if it's unreachable; triage then falls back to the rule-based verdicts.

## Alert discipline
- Alerts fire **only on state changes** — no repeat spam for the same
  ongoing issue (one reminder if it's still broken after 6h). Volatile
  measurements (ages, percentages, PID lists) are normalized out of the
  dedup hash so steady states stay quiet.
- All notification titles carry the sender hostname (`[name]`), so you
  can tell which monitor is talking at a glance.
- A "recovered" note goes out when things clear, so silence stays trustworthy.
- A low-priority daily "alive" ping proves the monitor itself is working.
- ntfy priorities: 3 = warning, 4 = critical, 2 = recovered, 1 = daily ping.

## Files

- `fleet-watch.sh` — the monitor (bash, zero non-standard deps beyond
  `ssh`, `curl`, `python3`, `ollama`)
- `triage-prompt.txt` — the triage model's instructions (explain-only:
  the script owns severity and suggested checks, not the model)
- `fleet-watch.conf.q` / `fleet-watch.conf.pi` — per-box config templates;
  copy the right one to `fleet-watch.conf` and edit the marked lines (peer
  host, fleet hosts, ntfy topic URL, `OLLAMA_HOST`/`MODEL` for remote triage)

## Drive health

`smartctl` needs root, so each machine with real drives needs a one-time
setup. Copy `drives/` to it and run, from your own account:

```
sudo bash setup-drives.sh
```

That installs `smartmontools` if it's missing, plus
`/usr/local/sbin/drive-health`: a root-owned, read-only script that
ignores any options. The sudo rule it adds covers that script and nothing
else. `sudo bash setup-drives.sh --remove` takes both off again.

`drive-health` finds every drive itself and doesn't wake sleeping ones.
As well as the drive's own verdict, it warns about early signs the verdict
tends to leave out: pending or uncorrectable sectors, more than 10
reallocated sectors, NVMe media errors and wear.

Without it, the monitor falls back to `smartctl` on the usual device
names. A physical machine whose drives can't be checked raises
`smart_unchecked` rather than passing silently.

## Install

```bash
# from a machine that can reach the box:
scp fleet-watch.sh fleet-watch.conf.q triage-prompt.txt user@box:~/fleet-watch/
ssh user@box 'cd ~/fleet-watch && mv fleet-watch.conf.q fleet-watch.conf \
  && chmod +x fleet-watch.sh && chmod 600 fleet-watch.conf'
```

Passwordless SSH is required in *both* directions, not just from your
workstation: your workstation -> each monitor (install, debug), **and**
each monitor -> the other monitor (the peer heartbeat check runs over
SSH and uses `BatchMode=yes`, so a password prompt means a failed check).

```bash
# if a monitor has no keypair yet:
ssh user@box1 'ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519'
# then exchange keys both ways (one-time password prompt each):
ssh user@box1 'ssh-copy-id user@box2'
ssh user@box2 'ssh-copy-id user@box1'
# sanity check (should print a number, not an error):
ssh user@box1 "ssh -o BatchMode=yes user@box2 'cat ~/.fleet-watch/heartbeat'"
```

Verify the copy, set `DRY_RUN=1` in the conf, and run once by hand — it
prints what it *would* send without touching ntfy. Then flip `DRY_RUN`
off and add to cron on both boxes:

```
*/10 * * * * /usr/bin/timeout 540 /home/user/fleet-watch/fleet-watch.sh
```

State lives in `~/.fleet-watch/` (log, state, heartbeat). The first real
run sends the daily "alive" ping so you know it's working.
