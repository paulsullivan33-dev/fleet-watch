#!/usr/bin/env python3
"""fleet_watch.py — Python port of fleet-watch.sh (mutual fleet monitor).

Runs on the Arduino Q and the Raspberry Pi 4 (one copy per box), from the
same ~/fleet-watch/ directory, reading the same fleet-watch.conf and
triage-prompt.txt as the bash version. Behavior mirrors the bash watcher:

  1. Local + fleet health over SSH (load, disk, mem, OOM kills, Ollama
     API, temperature, failed services, SMART, read-only mounts, clock).
  2. Duel watching: start/end alerts, stuck-duel detection.
  3. Peer monitor heartbeat (Q watches Pi, Pi watches Q).
  4. Expansion checks: fileList web + job worker, NerdMiner drop-outs,
     daily newly-failed systemd units, usenetFetch stall.
  5. Split triage: one small Ollama call per issue group; this program
     assembles the alert, owns severity and suggested checks; the model
     only writes prose. Clean runs make no model call.
  6. ntfy alerts only on state changes (6h same-issue suppression),
     plus a "recovered" note and a daily alive ping.
  7. Service checks (2026-11-15, config-driven, empty disables): the
     dxticker /health endpoint and upstream's timer/last-run result.
     Their alert text is script-owned; no model call for these groups.
  8. Host coverage from ~/MACHINES (2026-11-15, optional): the Vostro's
     host list is fetched over SSH at most every MACHINES_REFRESH_H and
     cached locally, so a Vostro outage never blinds the watcher. Full
     checks run on FLEET_HOSTS + MACHINES hosts, minus self, the peer
     and HOST_EXCLUDE. A host the watcher cannot LOG IN to (host key /
     key auth) is a coverage warning, not "host down".
  9. Alerts append a "Raw evidence" block under each issue group: the
     verbatim probe/report lines behind the finding, capped per source
     and in total so the block fits the ntfy body limit alongside the
     triage prose (2026-11-17 — the alert prose once reported a failed
     "bash service" that was really a curl error line in the probe
     output; the raw line would have given it away at a glance).

Differences from the bash version, by design:
  * OOM kills are remembered per host (newest reported kernel timestamp
    + boot identity in state), so one already-reported kill never flags
    again; only a NEWER kill re-flags. The bash version re-derived the
    flag from dmesg on every run for the whole 24h window.
  * Dmesg disk/filesystem errors get the same per-event memory
    (2026-12-05): only errors NEWER than the newest already reported
    for the host+boot flag, and first sight of a host records a
    baseline instead of alerting on whatever history sits in the ring
    buffer. Before this, any error line in the tail of dmesg
    re-flagged whenever the alert bundle changed — one Pi Buffer I/O
    error 22 days old alerted four times in two days.
  * --beta mode (or FW_BETA=1): everything is labeled BETA — ntfy titles
    get a "BETA " prefix — and state/log/report live in
    ~/.fleet-watch-beta, so a beta watcher can shadow the production
    bash watcher on the same box without touching its state. The peer
    heartbeat is still READ from the production path (that is the point
    of the check); beta writes its own heartbeat only inside its own
    state dir, where nothing production reads it.

Needs: python3 (stdlib only), ssh, curl on PATH.
Install: copy alongside fleet-watch.sh; test with DRY_RUN=1, then e.g.
  3-53/10 * * * * /usr/bin/timeout 540 /usr/bin/python3 /home/paul/fleet-watch/fleet_watch.py --beta
"""

import fcntl
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
except Exception:  # Python < 3.9: miner history falls back to local time
    ZoneInfo = None

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------- config

DEFAULTS = {
    "MODEL": "qwen3:1.7b",
    "FLEET_HOSTS": "",
    "DUEL_DIR": os.path.expanduser("~/dual"),
    "INTERVAL_MIN": "10",
    "DISK_WARN": "85",
    "DISK_CRIT": "95",
    "TEMP_WARN": "80",
    "OOM_WINDOW_HOURS": "24",
    "STUCK_AFTER_MIN": "60",
    "OLLAMA_HOST": "http://localhost:11434",
    "DRY_RUN": "0",
    "LOG_KEEP_LINES": "50000",
    "OLLAMA_HOSTS": "",
    "FILELIST_HOSTS": "192.168.1.119 192.168.1.118 192.168.1.92 192.168.1.248",
    "FILELIST_PORT": "8081",
    "FILELIST_WORKER_HOST": "paul@192.168.1.119",
    "MINER_IPS": "192.168.1.125 192.168.1.154 192.168.1.188 192.168.1.190",
    # NerdMiner drop history (2026-11-23). MINER_HISTORY_DIR empty = off.
    # When set, each miner check also appends drop/return events to
    # events.jsonl in that dir, keeps state.json, and renders a big-text
    # index.html. MINER_HISTORY_SYNC (host:path) optionally scps the
    # three files after a change. Enable on ONE watcher only, or the
    # two histories double up. Recording only — alerts are unaffected,
    # and recorder failures are logged, never raised.
    "MINER_HISTORY_DIR": "",
    "MINER_HISTORY_SYNC": "",
    "FAILED_UNIT_HOSTS": "",
    "FAILED_UNITS_INTERVAL_H": "23",
    "USENET_HOST": "paul@192.168.1.119",
    "USENET_STALL_MIN": "60",
    # Service checks (empty disables each).
    "DXTICKER_HEALTH_URL": "",
    "DXTICKER_STALE_SEC": "1800",
    "UPSTREAM_HOST": "",
    "UPSTREAM_MAX_AGE_H": "5",
    # Host coverage from the Vostro's ~/MACHINES (empty disables).
    # Form: ssh-target:path, e.g. paul@192.168.1.119:~/MACHINES
    "MACHINES_SOURCE": "",
    "MACHINES_REFRESH_H": "24",
    "HOST_EXCLUDE": "",
    # Total seconds the model calls of one run may use; the rest of the
    # groups go out as raw findings. Keeps a run inside cron's 540 s even
    # when the triage box is busy and more hosts mean more issue groups.
    "TRIAGE_BUDGET_SEC": "240",
}


def load_config(path):
    """Parse a bash-style KEY=value conf. Conf wins over environment for
    keys it sets (same net effect as `source` + := defaults in bash);
    environment fills keys the conf does not set; DEFAULTS fill the rest.
    $HOME / ${HOME} and previously parsed $VARS expand in values."""
    cfg = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                cfg[key] = val
    known = set(DEFAULTS) | {"PEER_HOST", "NTFY_URL"} | set(cfg)
    merged = dict(DEFAULTS)
    for k in known:
        if k in os.environ and k not in cfg:
            merged[k] = os.environ[k]
    merged.update(cfg)
    # Expand $VARS (notably $HOME in DUEL_DIR) using environ + parsed cfg.
    for _ in range(3):
        changed = False
        for k, v in list(merged.items()):
            if "$" not in v:
                continue
            env = dict(os.environ)
            env.update(merged)
            nv = os.path.expandvars(v) if False else _expand(v, env)
            if nv != v:
                merged[k] = nv
                changed = True
        if not changed:
            break
    return merged


def _expand(val, env):
    def repl(m):
        name = m.group(1) or m.group(2)
        return env.get(name, m.group(0))
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", repl, val)


def cfg_int(cfg, key):
    try:
        return int(str(cfg.get(key, DEFAULTS.get(key, "0"))).strip())
    except ValueError:
        return 0


# ----------------------------------------------------------------- state

def state_key_for(label):
    return re.sub(r"[^A-Za-z0-9]", "_", str(label))


class State:
    """key=value text file, format-compatible with the bash state file."""

    def __init__(self, path):
        self.path = path
        self.data = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.rstrip("\n")
                    if "=" in line:
                        k, _, v = line.partition("=")
                        self.data[k] = v

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = str(value)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for k, v in self.data.items():
                f.write(f"{k}={v}\n")
        os.replace(tmp, self.path)


# ---------------------------------------------------------------- watcher

class Watcher:
    def __init__(self, beta=False, conf_path=None, home=None):
        self.beta = beta
        self.home = home or os.path.expanduser("~")
        conf_path = conf_path or os.path.join(SCRIPT_DIR, "fleet-watch.conf")
        self.cfg = load_config(conf_path)
        self.dry_run = str(self.cfg.get("DRY_RUN", "0")) == "1" or \
            os.environ.get("FW_DRY_RUN") == "1"
        suffix = "-beta" if beta else ""
        self.state_dir = os.path.join(self.home, f".fleet-watch{suffix}")
        os.makedirs(self.state_dir, exist_ok=True)
        self.log_file = os.path.join(self.state_dir, "fleet-watch.log")
        self.state = State(os.path.join(self.state_dir, "state"))
        self.heartbeat_file = os.path.join(self.state_dir, "heartbeat")
        self.report_file = os.path.join(self.state_dir, "report.txt")
        self.prompt_file = os.path.join(SCRIPT_DIR, "triage-prompt.txt")
        self.hostname = os.uname().nodename
        self.self_label = f"self({self.hostname})"
        self.flags = []            # "sev:kind:finding text"
        self.report = []           # report lines
        self.triage_summary = []   # one-liner per host/check
        self.detail_by_host = {}   # label -> deep-disk text
        self.probe_by_label = {}   # label -> raw probe output (alert evidence)
        self.dmesg_new = {}        # label -> NEW dmesg error count this run
        self.oom_window_sec = cfg_int(self.cfg, "OOM_WINDOW_HOURS") * 3600

    # -- logging ------------------------------------------------------
    def log(self, msg):
        stamp = datetime.now().strftime("%F %T")
        with open(self.log_file, "a", encoding="utf-8") as f:
            f.write(f"{stamp} {msg}\n")

    def log_block(self, tag, text):
        stamp = datetime.now().strftime("%F %T")
        with open(self.log_file, "a", encoding="utf-8") as f:
            f.write(f"===== {stamp} [{tag}] begin =====\n")
            f.write(text)
            if not text.endswith("\n"):
                f.write("\n")
            f.write(f"===== {stamp} [{tag}] end =====\n")

    def rotate_log(self):
        keep = cfg_int(self.cfg, "LOG_KEEP_LINES")
        if keep <= 0 or not os.path.exists(self.log_file):
            return
        with open(self.log_file, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        if len(lines) > keep:
            with open(self.log_file, "w", encoding="utf-8") as f:
                f.writelines(lines[-keep:])

    # -- notify -------------------------------------------------------
    def notify(self, pri, title, msg, tags="satellite"):
        if self.beta:
            title = "BETA " + title
        if self.dry_run:
            head = " | ".join(msg.splitlines()[:3])
            print(f"DRY-RUN ntfy pri={pri} [{title}]: {head}")
            self.log(f"DRY-RUN would send ntfy (pri {pri}): {title}")
            return True
        url = self.cfg.get("NTFY_URL", "")
        r = subprocess.run(
            ["curl", "-fsS", "-m", "15", "-H", f"Title: {title}",
             "-H", f"Priority: {pri}", "-H", f"Tags: {tags}",
             "-d", msg, url],
            capture_output=True, text=True)
        if r.returncode == 0:
            self.log(f"ntfy sent (pri {pri}): {title}")
            return True
        self.log(f"ntfy FAILED (pri {pri}): {title}")
        return False

    # -- unreachable debounce ------------------------------------------
    def unreach_should_flag(self, label):
        key = "unreach_" + state_key_for(label)
        n = int(self.state.get(key, "0") or 0) + 1
        self.state.set(key, n)
        return n >= 2

    def unreach_clear(self, label):
        self.state.set("unreach_" + state_key_for(label), 0)

    # -- shell runner ---------------------------------------------------
    @staticmethod
    def run(cmd, timeout=60):
        """Run a command list, merging stderr into stdout (bash 2>&1).
        Returns (rc, text). rc=124-style failures surface as rc!=0."""
        try:
            r = subprocess.run(cmd, stdout=subprocess.PIPE, text=True,
                               timeout=timeout, stderr=subprocess.STDOUT)
            return r.returncode, r.stdout or ""
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            return 124, out
        except OSError as e:
            return 127, str(e)


# ----------------------------------------------------------------- probes
# The remote probe text mirrors the bash PROBE byte-for-byte except the
# OOM section: it now reports uptime seconds plus the last 5 kills
# UNfiltered, so the watcher can apply its per-event memory locally.

PROBE_TEMPLATE = r'''echo "== uptime"; uptime; echo "== df"; df -Ph -x tmpfs -x devtmpfs -x overlay -x squashfs 2>/dev/null; echo "== mem"; free -m | head -2; echo "== cores"; nproc; echo "== temp"; (vcgencmd measure_temp 2>/dev/null || awk "{print \$1/1000 \" C\"}" /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo n/a); echo "== oom"; up=$(cut -d. -f1 /proc/uptime 2>/dev/null || echo 0); echo "uptime_sec=$up"; dmesg 2>/dev/null | grep -i "killed process" | tail -5; echo "== ollama"; curl -s -m 5 http://localhost:11434/api/tags -o /dev/null -w "api_http=%{http_code}\n" || echo "api=down"; echo "== failedsvc"; systemctl --failed --no-legend 2>/dev/null | head -20; echo "== rebootreq"; [ -f /var/run/reboot-required ] && echo yes || echo no; echo "== inodes"; df -iP / 2>/dev/null | tail -1 | tr -s " " | cut -d" " -f5 | tr -cd "0-9"; echo; echo "== smart"; for d in /dev/sda /dev/sdb /dev/nvme0n1 /dev/mmcblk0; do [ -b "$d" ] || continue; case "$d" in /dev/mmcblk*) b="/sys/block/${d#/dev/}/device"; [ -f "$b/pre_eol_info" ] || continue; pe=$(cat "$b/pre_eol_info" 2>/dev/null); la=$(cut -d" " -f1 "$b/life_time" 2>/dev/null); [ -z "$pe" ] && continue; if [ "$pe" = "0x03" ] || [ "$la" = "0x0b" ]; then echo "$d: failed"; else echo "$d: passed"; fi;; *) [ -x /usr/local/sbin/drive-health ] && continue; r=$(sudo -n smartctl -H "$d" 2>/dev/null; smartctl -H "$d" 2>/dev/null); w=$(echo "$r" | grep -oiE "passed|failed" | head -1); if [ -n "$w" ]; then echo "$d: $w"; elif ! systemd-detect-virt -q 2>/dev/null; then echo "$d: unchecked"; fi;; esac; done; if [ -x /usr/local/sbin/drive-health ]; then sudo -n /usr/local/sbin/drive-health 2>/dev/null || echo "drives: unchecked"; fi; echo "== ro"; grep -E " (ext4|xfs|btrfs) " /proc/mounts 2>/dev/null | grep -v "bind" | grep -vE " /(snap|var/snap)(/|$)" | cut -d" " -f2,4 | grep -E "[ ,]ro(,|$)" | cut -d" " -f1 | head -5; echo "== dmesg"; dmesg 2>/dev/null | grep -iE "I/O error|EXT4-fs error|Buffer I/O error|scsi error" | tail -5; echo "== clock"; timedatectl show -p NTPSynchronized --value 2>/dev/null || echo unknown; echo "== end"'''

DEEP_DISK = r'''echo "== du"; timeout 50 du -sh ~/.ollama/models ~/dual/logs 2>/dev/null; echo "== topdirs"; timeout 50 du -sh ~/* 2>/dev/null | sort -rh | head -6; echo "== journal"; journalctl --disk-usage 2>/dev/null | head -2; echo "== models"; timeout 20 ollama list 2>/dev/null | head -12'''

USENET_PROBE_PCPU = r'''pids=$(pgrep -f "[u]senet-fetch" || true); if [ -z "$pids" ]; then echo running=0; else echo running=1; c=0; for p in $pids; do t=$(ps -o times= -p "$p" 2>/dev/null | tr -d " "); c=$((c + ${t:-0})); done; echo "cpu=$c"; fi'''

USENET_PROBE_DB = r'''d="$HOME/usenetFetch"; m1=$(stat -c %Y "$d/usenet-fetch.db" 2>/dev/null || echo 0); m2=$(stat -c %Y "$d/usenet-fetch.db-wal" 2>/dev/null || echo 0); if [ "$m2" -gt "$m1" ]; then m=$m2; else m=$m1; fi; echo "mtime=$m"; p=$(timeout 60 sqlite3 "file:$d/usenet-fetch.db?mode=ro" "SELECT COUNT(*) FROM pending_releases;" 2>/dev/null || echo -1); echo "pending=$p"'''


def split_sections(out):
    """Split probe output into {section_name: [lines]} on '== name' lines."""
    sections = {}
    cur = None
    for line in out.splitlines():
        m = re.match(r"^== (.+)$", line)
        if m:
            cur = m.group(1)
            sections.setdefault(cur, [])
        elif cur is not None:
            sections[cur].append(line)
    return sections


# ------------------------------------------------------------ host checks

def run_probe(w, host):
    if host == "localhost":
        w.log("probe -> localhost (bash -c PROBE)")
        return w.run(["bash", "-c", PROBE_TEMPLATE], timeout=120)
    w.log(f"probe -> {host} (ssh PROBE)")
    return w.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                  "-o", "StrictHostKeyChecking=accept-new", host,
                  PROBE_TEMPLATE], timeout=120)


def run_deep_disk(w, host, cmd=None):
    cmd = cmd or DEEP_DISK
    w.log(f"deep-disk -> {host} (ssh DEEP_DISK)")
    if host == "localhost":
        return w.run(["bash", "-c", cmd], timeout=180)[1]
    return w.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                  host, cmd], timeout=180)[1]


def df_entries(out):
    """(usage_int, mount) for each /dev/ df line in the probe output."""
    entries = []
    for line in split_sections(out).get("df", []):
        if not line.startswith("/dev/"):
            continue
        parts = line.split()
        if len(parts) >= 6 and parts[4].endswith("%"):
            try:
                entries.append((int(parts[4].rstrip("%")), parts[5]))
            except ValueError:
                pass
    return entries


def disk_flags_for(w, label, out):
    for usage, mnt in df_entries(out):
        if usage >= cfg_int(w.cfg, "DISK_CRIT"):
            w.flags.append(f"crit:disk:{label} {mnt} at {usage}%")
        elif usage >= cfg_int(w.cfg, "DISK_WARN"):
            w.flags.append(f"warn:disk:{label} {mnt} at {usage}%")


def failed_svc_info(out):
    """(count, 'name1,name2') for the failedsvc section."""
    lines = [ln for ln in split_sections(out).get("failedsvc", []) if ln.strip()]
    names = []
    for ln in lines:
        ln = re.sub(r"^[^A-Za-z0-9_@.:-]+", "", ln)
        tok = ln.split()
        if tok:
            names.append(tok[0])
    return len(lines), ",".join(names[:5])


def _section_first(sections, name):
    lines = sections.get(name, [])
    return lines[0] if lines else ""


def triage_host_line(w, label, out, ollama_mon=True):
    sections = split_sections(out)
    up = _section_first(sections, "uptime")
    up = up.split(" ", 1)[1] if " " in up else up  # strip leading clock time
    entries = df_entries(out)
    disk = ""
    if entries:
        usage, mnt = max(entries)
        disk = f"{usage}% ({mnt})"
    mem = ""
    for ln in sections.get("mem", []):
        p = ln.split()
        if p and p[0] == "Mem:" and len(p) >= 7:
            mem = f"{p[6]}M avail"
    oll = ""
    if ollama_mon:
        # Only monitored hosts get an Ollama token here. The probe curls
        # every host's port 11434, so an unmonitored host's raw output
        # always says api=down; printing that in the summary once led the
        # triage model to report "Ollama is down" for a host that does
        # not run Ollama at all (2026-11-16, deb-prox-vm).
        m = re.search(r"api_http=[0-9]+|api=down", out)
        if m:
            oll = m.group(0)
    extra = ""
    n, names = failed_svc_info(out)
    if n > 0:
        extra += f" | failed_svc:{n}({names})"
    if _section_first(sections, "rebootreq") == "yes":
        extra += " | reboot-required"
    ro = [ln for ln in sections.get("ro", []) if ln.strip()][:5]
    if ro:
        extra += " | readonly:" + ",".join(ro)
    # NEW-error count from dmesg_check when check_host already ran it
    # (the normal flow); raw section count only as a fallback.
    dm_n = w.dmesg_new.get(label)
    if dm_n is None:
        dm_n = len([ln for ln in sections.get("dmesg", []) if ln.strip()])
    if dm_n > 0:
        extra += f" | dmesg_err:{dm_n}"
    if _section_first(sections, "clock") == "no":
        extra += " | clock:unsynced"
    tp = _section_first(sections, "temp")
    mnum = re.search(r"[0-9]+(\.[0-9]+)?", tp)
    if mnum and int(float(mnum.group(0))) >= cfg_int(w.cfg, "TEMP_WARN"):
        extra += f" | temp:{mnum.group(0)}C"
    return (f"- {label}: {up or 'n/a'} | worst disk: {disk or 'n/a'} | "
            f"mem: {mem or 'n/a'} | ollama: {oll or 'n/a'}{extra}")


def oom_check(w, label, out, now):
    """Per-event OOM memory: flag only kills NEWER than the newest one
    already reported for this host+boot. State: oom_seen_<label> =
    '<boot_epoch>:<max_kernel_ts>'. Kernel timestamps reset at reboot;
    a changed boot identity invalidates the stored timestamp (dmesg is
    fresh after a reboot anyway, so in-window kills are genuinely new).
    """
    sections = split_sections(out)
    up = 0
    kills = []
    for ln in sections.get("oom", []):
        if ln.startswith("uptime_sec="):
            try:
                up = int(ln.split("=", 1)[1])
            except ValueError:
                pass
        m = re.match(r"\[\s*(\d+)\.", ln)
        if m and "killed process" in ln.lower():
            kills.append(int(m.group(1)))
    if up <= 0 or not kills:
        return
    in_window = [t for t in kills if up - t < w.oom_window_sec]
    if not in_window:
        return
    boot_epoch = now - up
    key = "oom_seen_" + state_key_for(label)
    seen_ts = -1
    stored = w.state.get(key)
    if stored and ":" in stored:
        b, _, ts = stored.partition(":")
        try:
            if abs(int(b) - boot_epoch) <= 180:
                seen_ts = int(ts)
        except ValueError:
            pass
    if any(t > seen_ts for t in in_window):
        w.flags.append(
            f"warn:oom:{label} shows OOM-killed processes in dmesg "
            f"(last {cfg_int(w.cfg, 'OOM_WINDOW_HOURS')}h)")
    newest = max(in_window)
    if newest > seen_ts:
        w.state.set(key, f"{boot_epoch}:{newest}")


def dmesg_check(w, label, out, now):
    """Per-event dmesg-error memory, mirroring oom_check: flag only
    disk/filesystem errors NEWER than the newest one already reported
    for this host+boot. State: dmesg_seen_<label> =
    '<boot_epoch>:<max_kernel_ts>', with boot identity derived from
    the probe's uptime_sec exactly as oom_check derives it. Three
    modes per host:
      baseline  — no stored watermark: record the newest timestamp
        present and report nothing. Errors already sitting in the
        ring buffer when the watcher first looks are old news (the
        same first-sight rule failed_units_eval uses). This is what
        retires long-lived errors the day the fix deploys.
      watermark — stored boot matches: only errors with a kernel
        timestamp above the stored one are new.
      newboot   — stored watermark is from a previous boot: dmesg is
        fresh since the reboot, so errors present are genuinely from
        this boot and count as new (oom_check treats post-reboot
        kills the same way).
    Lines without a parseable kernel timestamp (rare — dmesg lines
    normally always carry one), and all lines when the probe's
    uptime is unavailable, fall back to a stored set of line hashes,
    dmesg_hash_<label>, with the same first-sight baseline. Returns
    the number of NEW error lines; check_host stashes it in
    w.dmesg_new so the triage line reports the same count.
    """
    sections = split_sections(out)
    lines = [ln for ln in sections.get("dmesg", []) if ln.strip()]
    if not lines:
        return 0
    up = 0
    for ln in sections.get("oom", []):
        if ln.startswith("uptime_sec="):
            try:
                up = int(ln.split("=", 1)[1])
            except ValueError:
                pass
    key = "dmesg_seen_" + state_key_for(label)
    stored = w.state.get(key)
    boot_epoch = now - up if up > 0 else 0
    mode = "baseline"
    seen_ts = -1
    if up <= 0:
        mode = "hashonly"
    elif stored and ":" in stored:
        b, _, ts = stored.partition(":")
        try:
            if abs(int(b) - boot_epoch) <= 180:
                mode = "watermark"
                seen_ts = int(ts)
            else:
                mode = "newboot"
        except ValueError:
            pass
    hkey = "dmesg_hash_" + state_key_for(label)
    hstored = w.state.get(hkey)
    seen_hashes = hstored.split(",") if hstored else None
    new = 0
    new_hashes = []
    max_ts = seen_ts
    for ln in lines:
        m = re.match(r"\[\s*(\d+)\.", ln)
        if m and mode not in ("baseline", "hashonly"):
            t = int(m.group(1))
            if t > max_ts:
                max_ts = t
            if mode == "newboot" or t > seen_ts:
                new += 1
            continue
        if m and mode == "baseline":
            t = int(m.group(1))
            if t > max_ts:
                max_ts = t
            continue
        h = hashlib.md5(
            ln.strip().encode("utf-8", "replace")).hexdigest()[:12]
        if seen_hashes is None:
            new_hashes.append(h)  # hash-fallback baseline run
        elif h not in seen_hashes and h not in new_hashes:
            new += 1
            new_hashes.append(h)
    if up > 0 and mode != "hashonly" and max_ts > seen_ts:
        w.state.set(key, f"{boot_epoch}:{max_ts}")
    if new_hashes:
        merged = (seen_hashes or []) + new_hashes
        w.state.set(hkey, ",".join(merged[-50:]))
    return new


def ollama_expected(w, host):
    hosts = w.cfg.get("OLLAMA_HOSTS", "")
    if not hosts:
        return True
    return host in hosts.split()


LOGIN_REFUSED_MARKERS = (
    "Host key verification failed",
    "Permission denied (publickey",
    "REMOTE HOST IDENTIFICATION HAS CHANGED",
    "No ED25519 host key is known",
    "No ECDSA host key is known",
    "No RSA host key is known",
)


def login_refused(out):
    text = out or ""
    return any(m in text for m in LOGIN_REFUSED_MARKERS)


def check_host(w, host, label, now=None):
    now = now or int(time.time())
    rc, out = run_probe(w, host)
    # Kept verbatim so a later alert can show the raw lines behind any
    # finding for this host (see render_evidence).
    w.probe_by_label[label] = out or ""
    if rc != 0 and login_refused(out):
        # The host answered but refused this watcher: a coverage gap to
        # fix once (ssh-copy-id), not an outage. Never CRIT.
        w.unreach_clear(label)
        w.report.append(f"[{label}] LOGIN REFUSED (host key or key auth)")
        w.triage_summary.append(
            f"- {label}: watcher cannot log in (host key or key auth)")
        w.flags.append(
            f"warn:coverage:{label} fleet-watch on {w.hostname} cannot log "
            "in (host key or key auth); not checked")
        return
    if rc != 0 or not out:
        w.report.append(f"[{label}] UNREACHABLE")
        if w.unreach_should_flag(label):
            w.triage_summary.append(
                f"- {label}: UNREACHABLE via SSH (2+ consecutive runs)")
            w.flags.append(
                f"crit:unreachable:{label} did not answer SSH "
                "(2+ consecutive runs)")
        else:
            w.triage_summary.append(
                f"- {label}: UNREACHABLE via SSH (first miss — alerting "
                "starts at 2 consecutive)")
            w.log(f"{label} unreachable: first consecutive miss (debounced)")
        return
    w.unreach_clear(label)
    w.report.append(f"[{label}]")
    w.report.extend(out.rstrip("\n").splitlines())
    w.dmesg_new[label] = dmesg_check(w, label, out, now)
    w.triage_summary.append(
        triage_host_line(w, label, out, ollama_expected(w, host)))
    disk_flags_for(w, label, out)
    oom_check(w, label, out, now)
    sections = split_sections(out)
    if "api=down" in out:
        if ollama_expected(w, host):
            w.flags.append(f"warn:ollama_down:{label} Ollama API not answering")
        else:
            w.report.append(
                f"(Ollama check skipped for {label}: not in OLLAMA_HOSTS)")
    n, names = failed_svc_info(out)
    if n > 0:
        w.flags.append(
            f"warn:failedsvc:{label} has {n} failed systemd service(s): {names}")
    if _section_first(sections, "rebootreq") == "yes":
        w.flags.append(f"warn:reboot_required:{label} has a pending reboot")
    inodes_raw = _section_first(sections, "inodes").strip()
    inodes = int(inodes_raw) if inodes_raw.isdigit() else 0
    if inodes >= cfg_int(w.cfg, "DISK_CRIT"):
        w.flags.append(f"crit:inodes:{label} / at {inodes}% inodes used")
    elif inodes >= cfg_int(w.cfg, "DISK_WARN"):
        w.flags.append(f"warn:inodes:{label} / at {inodes}% inodes used")
    smart_bad = [ln for ln in sections.get("smart", [])
                 if "failed" in ln.lower()]
    if smart_bad:
        w.flags.append(
            f"warn:smart:{label} disk health FAILED: "
            + ";".join(smart_bad))
    # A check that couldn't run used to look the same as a healthy drive.
    smart_wear = [ln for ln in sections.get("smart", []) if ": warning" in ln]
    if smart_wear:
        w.flags.append(
            f"warn:smart_wear:{label} drive showing early signs of trouble: "
            + ";".join(smart_wear))
    smart_blind = [ln.split(":")[0] for ln in sections.get("smart", [])
                   if ": unchecked" in ln]
    if smart_blind:
        w.flags.append(
            f"warn:smart_unchecked:{label} drive health can't be checked: "
            + ",".join(smart_blind))
    ro_mounts = [ln for ln in sections.get("ro", []) if ln.strip()][:5]
    if ro_mounts:
        w.flags.append(
            f"warn:readonly:{label} read-only mount(s): " + ",".join(ro_mounts))
    if w.dmesg_new.get(label, 0) > 0:
        w.flags.append(
            f"warn:dmesg:{label} {w.dmesg_new[label]} new disk/filesystem "
            "error(s) in dmesg")
    if _section_first(sections, "clock") == "no":
        w.flags.append(f"warn:clock:{label} system clock not NTP-synchronized")
    tp = _section_first(sections, "temp")
    mnum = re.search(r"[0-9]+(\.[0-9]+)?", tp)
    if mnum and int(float(mnum.group(0))) >= cfg_int(w.cfg, "TEMP_WARN"):
        w.flags.append(
            f"warn:temp:{label} CPU temp at or above "
            f"{cfg_int(w.cfg, 'TEMP_WARN')}C")
    tripped = [mnt for usage, mnt in df_entries(out)
               if usage >= cfg_int(w.cfg, "DISK_WARN")]
    if tripped:
        deep_cmd = DEEP_DISK
        for mnt in tripped:
            deep_cmd += (f'; echo "== topdirs {mnt}"; timeout 60 du -sh '
                         f'"{mnt}"/* 2>/dev/null | sort -rh | head -8')
        detail = run_deep_disk(w, host, deep_cmd)
        w.report.append(f"[disk detail {label}]")
        w.report.extend(detail.rstrip("\n").splitlines())
        w.detail_by_host[label] = detail


# ----------------------------------------------------------------- duels

def _pgrep(pattern):
    r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    return [p for p in r.stdout.split() if p.isdigit()]


def duel_name(pid):
    r = subprocess.run(["ps", "-o", "args=", "-p", str(pid)],
                       capture_output=True, text=True)
    cmdline = (r.stdout or "").strip()
    m = re.search(r"ollama_duel\.py\s+(\S+)", cmdline)
    if m:
        return os.path.basename(m.group(1)).removesuffix(".json").replace(" ", "_")
    return f"pid-{pid}"


def track_duels(w, pids):
    cur = " ".join(f"{p}:{duel_name(p)}" for p in pids)
    prev = w.state.get("duel_pids", "") or ""
    if cur == prev:
        return
    cur_set = cur.split() if cur else []
    prev_set = prev.split() if prev else []
    delivered = True
    for pair in cur_set:
        if pair not in prev_set:
            entry = pair.split(":", 1)[1]
            if not w.notify(2, f"fleet-watch duel started [{w.hostname}]",
                            f"Duel started on {w.hostname}: {entry}."):
                delivered = False
            w.log(f"duel started: {entry}")
    for pair in prev_set:
        if pair not in cur_set:
            entry = pair.split(":", 1)[1]
            if not w.notify(2, f"fleet-watch duel ended [{w.hostname}]",
                            f"Duel ended on {w.hostname}: {entry}."):
                delivered = False
            w.log(f"duel ended: {entry}")
    if delivered:
        w.state.set("duel_pids", cur)
    w.report.append(f"[duels] tracked: {cur or 'none'} (was: {prev or 'none'})")


def check_duels(w, now=None):
    now = now or int(time.time())
    pids = _pgrep("[o]llama_duel.py")
    track_duels(w, pids)
    if not pids:
        w.report.append("[duels] none running")
        return
    w.report.append(f"[duels] pids: {' '.join(pids)}")
    duel_dir = w.cfg.get("DUEL_DIR", os.path.expanduser("~/dual"))
    age_m = None
    log_path = os.path.join(duel_dir, "run_results.log")
    if os.path.exists(log_path):
        age_m = (now - int(os.path.getmtime(log_path))) // 60
        w.report.append(f"[duels] run_results.log age: {age_m}m")
    else:
        w.report.append(f"[duels] no run_results.log in {duel_dir}")
    logs = sorted(glob.glob(os.path.join(duel_dir, "output/logs/*.log")),
                  key=lambda p: os.path.getmtime(p), reverse=True)
    if logs:
        newest_age = (now - int(os.path.getmtime(logs[0]))) // 60
        w.report.append(
            f"[duels] newest transcript: {os.path.basename(logs[0])} "
            f"({newest_age}m old)")
        if age_m is None or newest_age < age_m:
            age_m = newest_age
    age_m = age_m or 0
    maxcpu = 0
    for p in _pgrep("[l]lama-server"):
        r = subprocess.run(["ps", "-o", "%cpu=", "-p", p],
                           capture_output=True, text=True)
        try:
            maxcpu = max(maxcpu, int(float((r.stdout or "0").strip())))
        except ValueError:
            pass
    w.report.append(f"[duels] llama-server max cpu: {maxcpu}%")
    stuck = cfg_int(w.cfg, "STUCK_AFTER_MIN")
    if age_m > stuck and maxcpu > 70:
        w.flags.append(
            f"crit:duel_stuck:no duel output for {age_m}m while llama-server "
            f"pegged at {maxcpu}% (pids {' '.join(pids)})")
    elif age_m > stuck:
        w.flags.append(
            f"warn:duel_idle:no duel output for {age_m}m, llama-server idle "
            "(probably loading next model)")


# ------------------------------------------------------------------ peer

def peer_check(w, now=None):
    now = now or int(time.time())
    peer = w.cfg.get("PEER_HOST", "")
    fails = int(w.state.get("peer_fail_count", "0") or 0)
    rc, out = w.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                     peer, "cat ~/.fleet-watch/heartbeat"], timeout=30)
    rts = (out or "").strip()
    if rc == 0 and rts.isdigit():
        age = (now - int(rts)) // 60
        w.report.append(f"[peer {peer}] heartbeat age: {age}m")
        w.log(f"peer {peer}: heartbeat age {age}m")
        if age > cfg_int(w.cfg, "INTERVAL_MIN") * 3:
            w.flags.append(f"warn:peer_stale:{peer} heartbeat {age}m old")
        w.state.set("peer_fail_count", 0)
    else:
        fails += 1
        w.state.set("peer_fail_count", fails)
        w.report.append(
            f"[peer {peer}] heartbeat unreachable (consecutive fail {fails})")
        w.log(f"peer {peer}: heartbeat unreachable (consecutive fail {fails})")
        if fails >= 2:
            w.flags.append(
                f"crit:peer_silent:{peer} silent for 2 consecutive checks")


# --------------------------------------------------------------- fileList

def filelist_web_code(w, ip):
    rc, out = w.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                     "-m", "5", f"http://{ip}:{w.cfg.get('FILELIST_PORT', '8081')}/"],
                    timeout=15)
    code = (out or "").strip()
    return code if code else "000"


def filelist_worker_state(w):
    host = w.cfg.get("FILELIST_WORKER_HOST", "")
    rc, out = w.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                     host,
                     'pgrep -f "[j]ob_worker.py" >/dev/null 2>&1 && '
                     "echo up || echo down"], timeout=30)
    val = (out or "").strip()
    return val if val in ("up", "down") else "unreachable"


def filelist_eval(w, ip, code, worker):
    label = f"filelist-{ip}"
    port = w.cfg.get("FILELIST_PORT", "8081")
    if code and code != "000":
        w.unreach_clear(label)
        w.report.append(f"[filelist {ip}] web answering (HTTP {code})")
        w.triage_summary.append(f"- {ip}: fileList web OK (HTTP {code})")
    else:
        w.report.append(f"[filelist {ip}] web NOT answering")
        w.triage_summary.append(f"- {ip}: fileList web not answering")
        if w.unreach_should_flag(label):
            w.flags.append(
                f"warn:filelist:{ip} fileList web UI not answering on "
                f"http://{ip}:{port}/ (2+ consecutive checks)")
        else:
            w.log(f"filelist {ip}: first consecutive web miss (debounced)")
    if worker == "up":
        w.unreach_clear("filelist-worker")
        w.report.append(f"[filelist {ip}] job worker running")
    elif worker == "down":
        w.report.append(f"[filelist {ip}] job worker NOT running")
        w.triage_summary.append(f"- {ip}: fileList job worker NOT running")
        if w.unreach_should_flag("filelist-worker"):
            w.flags.append(
                f"warn:filelist:{ip} fileList job worker (job_worker.py) "
                "not running — queued jobs will sit stranded")
        else:
            w.log("filelist worker: first consecutive miss (debounced)")
    elif worker == "unreachable":
        w.report.append(
            f"[filelist {ip}] job worker state unknown (SSH to "
            f"{w.cfg.get('FILELIST_WORKER_HOST', '')} failed)")


def check_filelist(w, now=None):
    now = now or int(time.time())
    hosts = enforce_machines(
        w, w.cfg.get("FILELIST_HOSTS", "").split(), now, "FILELIST_HOSTS")
    if not hosts:
        return
    worker_host = w.cfg.get("FILELIST_WORKER_HOST", "")
    worker_ip = worker_host.rsplit("@", 1)[-1] if worker_host else ""
    for ip in hosts:
        code = filelist_web_code(w, ip)
        worker = "skip"
        if worker_ip and ip == worker_ip:
            worker = filelist_worker_state(w)
        filelist_eval(w, ip, code, worker)


# ---------------------------------------------------------------- miners

def miner_swarm_snapshot(w):
    """Poll every miner's /swarm once. Returns (present, responders):
    present is the space-joined sorted string of IPs in the swarm
    (responders plus every device IP any responder names); responders
    is the list of miner IPs whose own /swarm answered. An empty
    responders list means the check itself was unreadable."""
    present = set()
    responders = []
    for ip in w.cfg.get("MINER_IPS", "").split():
        try:
            req = urllib.request.Request(f"http://{ip}/swarm")
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.load(resp)
            responders.append(ip)
            present.add(ip)
            for dev in data.get("devices", []):
                dip = str(dev.get("ip", ""))
                if dip:
                    present.add(dip)
        except Exception:
            continue
    return " ".join(sorted(present)), responders


def miner_present_set(w):
    return miner_swarm_snapshot(w)[0]


def in_list(item, lst):
    return item in lst.split()


def miners_eval(w, present):
    seen = w.state.get("miners_seen", "") or ""
    down = w.state.get("miners_down", "") or ""
    new_seen, new_down = seen, ""
    for ip in w.cfg.get("MINER_IPS", "").split():
        if in_list(ip, present):
            w.unreach_clear(f"miner-{ip}")
            if not in_list(ip, new_seen):
                new_seen = (new_seen + " " + ip).strip()
            if in_list(ip, down):
                w.report.append(f"[miners] {ip} back in the swarm (recovered)")
                w.triage_summary.append(f"- {ip}: NerdMiner back in the swarm")
                w.log(f"miner {ip} recovered")
            else:
                w.triage_summary.append(f"- {ip}: NerdMiner in swarm")
        elif in_list(ip, down):
            new_down = (new_down + " " + ip).strip()
            w.triage_summary.append(f"- {ip}: NerdMiner still out of the swarm")
        elif in_list(ip, seen):
            w.triage_summary.append(f"- {ip}: NerdMiner missing from swarm")
            if w.unreach_should_flag(f"miner-{ip}"):
                w.flags.append(
                    f"warn:miner_down:{ip} NerdMiner has dropped out of the "
                    "swarm (absent 2+ consecutive checks)")
                new_down = (new_down + " " + ip).strip()
        else:
            w.report.append(
                f"[miners] {ip} not present (never seen — not alerting)")
            w.triage_summary.append(f"- {ip}: NerdMiner never seen (not alerting)")
    w.state.set("miners_seen", new_seen.strip())
    w.state.set("miners_down", new_down.strip())
    w.report.append(
        f"[miners] present:{present or ' none'} | down:{new_down.strip() or ' none'}")


# ------------------------------------------------------- miner history
# Persistent NerdMiner drop history (2026-11-23): every drop and return
# with timestamps and durations, daily tallies, and a big-text page.
# Recording only — the alert path above is untouched, a drop is only
# recorded once fleet-watch's own 2-check debounce has put the miner in
# miners_down, and every failure here is logged and swallowed so a
# history bug can never affect alerting. Times are fleet-watch check
# times (cron cadence, ~10 min) in America/Chicago. Timing is recorded;
# no cause for a drop is ever inferred.

def ct_now():
    """Current time in America/Chicago (fleet local time)."""
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("America/Chicago"))
        except Exception:
            pass
    return datetime.now().astimezone()


def in_league_window(when=None):
    """True during the duel league window, 22:00-06:00 America/Chicago.

    Added 2026-12-10 (Paul approved): triage points at a REMOTE Ollama
    (the ProDesk), so the old local-only duel guard in run() never
    engaged, and both watchers spent the league night queueing
    /api/generate calls against the box running the league. In this
    window fleet-watch still runs every basic check and sends raw
    alerts; only the LLM triage (and its OLLAMA_HOST /api/tags
    preflight) is deferred. Checks re-detect still-active flags every
    run, so triage resumes by itself on the first run at/after 06:00,
    still under TRIAGE_BUDGET_SEC and the 6h same-issue suppression.

    `when` defaults to now in America/Chicago (ct_now, zoneinfo, so
    DST is handled and the host's own timezone does not matter). An
    aware datetime is converted to America/Chicago; a naive one is
    taken as Chicago wall time (that is how the boundary tests pass
    times in).
    """
    when = _as_ct(when)
    return when.hour >= 22 or when.hour < 6


def _as_ct(when=None):
    """`when` as America/Chicago wall time (now if None). Aware datetimes
    are converted; naive ones are taken as Chicago wall time."""
    if when is None:
        return ct_now()
    if when.tzinfo is not None and ZoneInfo is not None:
        try:
            return when.astimezone(ZoneInfo("America/Chicago"))
        except Exception:
            pass
    return when


def in_triage_hours(when=None):
    """True 07:00-22:00 America/Chicago: the only hours LLM triage may
    call the model (Paul, 2026-12-10: overnight nothing is getting
    fixed anyway, and 22:00 is when the league window takes the box)."""
    return 7 <= _as_ct(when).hour < 22


def triage_decision(last_attempt_hour, when=None):
    """(allowed, defer_reason, hour_key) for LLM triage this run.

    Always allowed (Paul, 2026-12-19): an LLM evaluates every run
    that has flags -- "there is plenty of inference to go around."
    This retires the 2026-12-10 rules (at most one attempt per clock
    hour, and only 07:00-22:00 CT). `last_attempt_hour` is still
    accepted and the current hour key still returned so the caller
    can keep stamping state, but neither gates anything now. A dead
    endpoint is caught by the caller's preflight and degrades the
    run to raw findings with a triage_endpoint flag.
    """
    when = _as_ct(when)
    return (True, "", when.strftime("%Y-%m-%dT%H"))


def _mh_paths(w):
    d = os.path.expanduser(w.cfg.get("MINER_HISTORY_DIR", "") or "")
    return (d, os.path.join(d, "state.json"),
            os.path.join(d, "events.jsonl"), os.path.join(d, "index.html"))


def _mh_load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st, dict) and isinstance(st.get("miners"), dict):
            return st
    except Exception:
        pass
    return {"baseline_done": False, "miners": {}}


def _mh_save_state(path, st):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _mh_append_event(path, ev):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, sort_keys=True) + "\n")


def _mh_read_events(path):
    events = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    return events


def _mh_parse_ts(s):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _mh_fmt_ts(iso):
    dt = _mh_parse_ts(iso)
    if dt is None:
        return iso or "?"
    return dt.strftime("%Y-%m-%d %H:%M %Z")


def _mh_fmt_dur(sec):
    sec = int(round(float(sec)))
    if sec < 60:
        return f"{sec}s"
    m, _s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def miner_history_record(w, present, responders):
    """Record one miner check in the drop history. Gated by
    MINER_HISTORY_DIR (empty = off). Never raises."""
    if not (w.cfg.get("MINER_HISTORY_DIR", "") or "").strip():
        return
    try:
        _miner_history_record(w, present, responders)
    except Exception as e:
        try:
            w.log(f"miner history: recording failed: {e!r}")
        except Exception:
            pass


def _miner_history_record(w, present, responders):
    hist_dir, state_path, events_path, page_path = _mh_paths(w)
    os.makedirs(hist_dir, exist_ok=True)
    now = ct_now()
    now_iso = now.isoformat(timespec="seconds")
    ips = w.cfg.get("MINER_IPS", "").split()
    present_set = set(present.split())
    down_set = set((w.state.get("miners_down", "") or "").split())
    st = _mh_load_state(state_path)
    miners = st.setdefault("miners", {})
    changed = False

    if not responders:
        # No /swarm read succeeded at all: the check itself is
        # unreadable. That is NOT a drop — record it and move on.
        _mh_append_event(events_path, {"event": "unreadable", "ts": now_iso})
        w.log("miner history: swarm check unreadable (no /swarm answered)")
        changed = True
    elif not st.get("baseline_done"):
        for ip in ips:
            if ip in present_set:
                miners[ip] = {"state": "up", "absent_since": None,
                              "drop_start": None}
                ev_state = "present"
            elif ip in down_set:
                miners[ip] = {"state": "down", "absent_since": now_iso,
                              "drop_start": now_iso}
                ev_state = "down"
            else:
                miners[ip] = {"state": "up", "absent_since": now_iso,
                              "drop_start": None}
                ev_state = "absent"
            _mh_append_event(events_path,
                             {"event": "baseline", "miner": ip,
                              "state": ev_state, "ts": now_iso})
        st["baseline_done"] = True
        w.log("miner history: baseline recorded")
        changed = True
    else:
        for ip in ips:
            m = miners.setdefault(ip, {"state": "up", "absent_since": None,
                                       "drop_start": None})
            if ip in present_set:
                if m.get("state") == "down":
                    start = m.get("drop_start") or now_iso
                    sdt = _mh_parse_ts(start)
                    dur = (now - sdt).total_seconds() if sdt else 0
                    _mh_append_event(events_path,
                                     {"event": "return", "miner": ip,
                                      "start": start, "end": now_iso,
                                      "duration_sec": int(dur)})
                    w.log(f"miner history: {ip} returned after "
                          f"{_mh_fmt_dur(dur)}")
                    changed = True
                m["state"] = "up"
                m["absent_since"] = None
                m["drop_start"] = None
            elif ip in down_set:
                if m.get("state") != "down":
                    start = m.get("absent_since") or now_iso
                    _mh_append_event(events_path,
                                     {"event": "drop", "miner": ip,
                                      "start": start, "ts": now_iso})
                    m["state"] = "down"
                    m["drop_start"] = start
                    w.log(f"miner history: {ip} drop recorded "
                          f"(out since {start})")
                    changed = True
                m["absent_since"] = None
            elif m.get("state") == "up" and not m.get("absent_since"):
                # Absent, but the debounce has not fired yet: remember
                # when the absence began. No event unless it reaches
                # the down set.
                m["absent_since"] = now_iso
                changed = True
    _mh_save_state(state_path, st)
    # An open drop makes today's tallies grow between checks, so the
    # page (and its synced copy) is refreshed while any miner is out.
    if changed or any(m.get("state") == "down" for m in miners.values()):
        _mh_render(w, hist_dir, events_path, page_path, st)
        _mh_sync(w, hist_dir)


def _mh_render(w, hist_dir, events_path, page_path, st):
    import html as _html
    esc = _html.escape
    events = _mh_read_events(events_path)
    now = ct_now()
    now_iso = now.isoformat(timespec="seconds")
    today = now.date()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    ips = w.cfg.get("MINER_IPS", "").split()
    miners = st.get("miners", {})

    swap_iso = None
    try:
        with open(os.path.join(hist_dir, "swap_time"),
                  encoding="utf-8") as f:
            swap_iso = f.read().strip() or None
    except Exception:
        swap_iso = None
    swap_dt = _mh_parse_ts(swap_iso) if swap_iso else None

    def swap_tag(iso):
        if swap_dt is None:
            return ""
        dt = _mh_parse_ts(iso)
        if dt is None:
            return ""
        return " (before swap)" if dt < swap_dt else " (after swap)"

    stats = {ip: {"drops_today": 0, "out_today": 0.0, "counting": False,
                  "drops_total": 0, "out_total": 0.0} for ip in ips}
    for ev in events:
        ip = ev.get("miner")
        if ip not in stats:
            continue
        if ev.get("event") == "drop":
            stats[ip]["drops_total"] += 1
            sdt = _mh_parse_ts(ev.get("start", ""))
            if sdt and sdt.date() == today:
                stats[ip]["drops_today"] += 1
        elif ev.get("event") == "return":
            dur = float(ev.get("duration_sec") or 0)
            stats[ip]["out_total"] += dur
            sdt = _mh_parse_ts(ev.get("start", ""))
            if sdt and sdt.date() == today:
                stats[ip]["out_today"] += dur
    for ip in ips:
        m = miners.get(ip, {})
        if m.get("state") == "down":
            sdt = _mh_parse_ts(m.get("drop_start", ""))
            if sdt:
                stats[ip]["out_total"] += max(
                    0.0, (now - sdt).total_seconds())
                if sdt.date() == today:
                    stats[ip]["out_today"] += (now - sdt).total_seconds()
                    stats[ip]["counting"] = True
                elif sdt < midnight:
                    stats[ip]["out_today"] += (now - midnight).total_seconds()
                    stats[ip]["counting"] = True

    rows = []
    for ip in ips:
        m = miners.get(ip, {})
        if m.get("state") == "down":
            status = f"OUT since {_mh_fmt_ts(m.get('drop_start'))}"
            cls = "out"
        else:
            status = "Present"
            cls = "ok"
        s = stats[ip]
        rows.append(
            f'<tr><td>{esc(ip)}</td><td class="{cls}">{esc(status)}</td>'
            f"<td>{s['drops_today']}</td>"
            f"<td>{_mh_fmt_dur(s['out_today'])}"
            f"{' and counting' if s['counting'] else ''}</td>"
            f"<td>{s['drops_total']}</td>"
            f"<td>{_mh_fmt_dur(s['out_total'])}</td></tr>")

    ev_lines = []
    for ev in reversed(events):
        kind = ev.get("event")
        ip = ev.get("miner", "")
        if kind == "baseline":
            line = (f"{_mh_fmt_ts(ev.get('ts'))} — baseline: {ip} "
                    f"{ev.get('state', '?')} when history started")
            tag_iso = ev.get("ts")
        elif kind == "drop":
            line = (f"{_mh_fmt_ts(ev.get('start'))} — {ip} dropped out "
                    f"(first seen out at this check)")
            tag_iso = ev.get("start")
        elif kind == "return":
            line = (f"{_mh_fmt_ts(ev.get('end'))} — {ip} returned; out "
                    f"since {_mh_fmt_ts(ev.get('start'))}; hang lasted "
                    f"{_mh_fmt_dur(ev.get('duration_sec') or 0)}")
            tag_iso = ev.get("start")
        elif kind == "unreadable":
            line = (f"{_mh_fmt_ts(ev.get('ts'))} — swarm check "
                    f"unreadable: no miner answered (not a drop)")
            tag_iso = ev.get("ts")
        else:
            line = f"{_mh_fmt_ts(ev.get('ts'))} — {kind} {ip}"
            tag_iso = ev.get("ts")
        ev_lines.append(f"<li>{esc(line + swap_tag(tag_iso))}</li>")

    if swap_dt is not None:
        swap_html = (f"<p>Port/cable swap noted: "
                     f"{esc(_mh_fmt_ts(swap_iso))}. Events are labelled "
                     f"before/after the swap.</p>")
    else:
        swap_html = "<p>Port/cable swap: not yet noted.</p>"

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>NerdMiner drop history</title>
<style>
body {{ font-family: sans-serif; font-size: 27px; line-height: 1.5;
       margin: 2rem; max-width: 60rem; }}
h1 {{ font-size: 44px; }}
h2 {{ font-size: 34px; margin-top: 2.2rem; }}
table {{ border-collapse: collapse; font-size: 27px; }}
th, td {{ border: 2px solid #888; padding: 0.45rem 0.9rem;
         text-align: left; }}
td.out {{ font-weight: bold; }}
li {{ margin: 0.35rem 0; }}
</style>
</head>
<body>
<h1>NerdMiner drop history</h1>
<p>Updated {_mh_fmt_ts(now_iso)}</p>
<p>Times are fleet-watch check times (checks run about every 10
minutes), Central time. A drop is recorded when a miner has been out
of the swarm for two checks in a row; its start is the first check
that found it missing. Timing only — no cause is recorded.</p>
<h2>Status and tallies</h2>
<table>
<tr><th>Miner</th><th>Status</th><th>Drops today</th>
<th>Time out today</th><th>Drops all-time</th><th>Time out all-time</th></tr>
{''.join(rows)}
</table>
<h2>The .190 port/cable swap</h2>
{swap_html}
<h2>Events (newest first)</h2>
<ul>
{''.join(ev_lines)}
</ul>
</body>
</html>
"""
    tmp = page_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(page)
    os.replace(tmp, page_path)


def _mh_sync(w, hist_dir):
    target = (w.cfg.get("MINER_HISTORY_SYNC", "") or "").strip()
    if not target:
        return
    files = [os.path.join(hist_dir, n)
             for n in ("index.html", "events.jsonl", "state.json")]
    rc, out = w.run(["scp", "-o", "BatchMode=yes", "-o",
                     "ConnectTimeout=10"] + files +
                    [target.rstrip("/") + "/"], timeout=30)
    if rc != 0:
        w.log(f"miner history: sync to {target} failed rc={rc}: "
              f"{(out or '').strip()[:200]}")


def check_miners(w):
    if not w.cfg.get("MINER_IPS", "").split():
        return
    present, responders = miner_swarm_snapshot(w)
    miners_eval(w, present)
    miner_history_record(w, present, responders)


# ----------------------------------------------------------- failed units

UNIT_SUFFIXES = (".service", ".mount", ".timer", ".socket", ".target",
                 ".path", ".slice", ".scope", ".device", ".swap", ".automount")


def failed_units_parse(text):
    units = set()
    for ln in text.splitlines():
        ln = re.sub(r"^[^A-Za-z0-9_@.:-]+", "", ln)
        tok = ln.split()
        if tok and tok[0].endswith(UNIT_SUFFIXES):
            units.add(tok[0])
    return sorted(units)


def failed_units_eval(w, host, cur_units):
    key = "failed_units_" + state_key_for(host)
    cur_csv = ",".join(cur_units)
    if w.state.get(key) is None:
        w.state.set(key, cur_csv)
        w.report.append(
            f"[failed-units {host}] baseline recorded (failed now: "
            f"{cur_csv or 'none'} — pre-existing, not alerting)")
        w.log(f"failed-units {host}: baseline recorded ({cur_csv or 'none'})")
        return
    known = (w.state.get(key) or "").split(",") if w.state.get(key) else []
    new = [u for u in cur_units if u not in known]
    w.state.set(key, cur_csv)
    new_list = " ".join(new)
    if new_list:
        w.flags.append(
            f"warn:failed_new:{host} newly failed systemd unit(s): {new_list}")
    w.report.append(
        f"[failed-units {host}] failed now: {cur_csv or 'none'} | "
        f"new: {new_list or 'none'}")


def check_failed_units(w, now=None):
    now = now or int(time.time())
    hosts = enforce_machines(
        w, w.cfg.get("FAILED_UNIT_HOSTS", "").split(), now,
        "FAILED_UNIT_HOSTS")
    if not hosts:
        return
    last = int(w.state.get("failed_units_last_run", "0") or 0)
    interval = cfg_int(w.cfg, "FAILED_UNITS_INTERVAL_H") * 3600
    if now - last < interval:
        w.report.append(
            f"[failed-units] daily check not due "
            f"(last run {(now - last) // 3600}h ago)")
        return
    w.state.set("failed_units_last_run", now)
    for host in hosts:
        rc, out = w.run(["ssh", "-o", "BatchMode=yes", "-o",
                         "ConnectTimeout=8", host,
                         "systemctl --failed --no-legend 2>/dev/null || true"],
                        timeout=30)
        if rc == 0:
            failed_units_eval(w, host, failed_units_parse(out))
        else:
            w.report.append(
                f"[failed-units {host}] SSH FAILED — cannot check "
                "(coverage gap)")
            w.log(f"failed-units {host}: ssh failed (coverage gap)")


# --------------------------------------------------------------- usenet

def usenet_probe(w, host):
    rc1, a = w.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                    host, USENET_PROBE_PCPU], timeout=30)
    if rc1 != 0:
        return None
    rc2, b = w.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                    host, USENET_PROBE_DB], timeout=90)
    if rc2 != 0:
        return None
    return a + "\n" + b


def usenet_eval(w, out, now):
    host = w.cfg.get("USENET_HOST", "")
    kv = {}
    for ln in out.splitlines():
        if "=" in ln:
            k, _, v = ln.partition("=")
            kv[k.strip()] = v.strip()
    running = kv.get("running", "0")
    pending = kv.get("pending", "")
    cpu = kv.get("cpu", "0")
    mtime = kv.get("mtime", "0")
    if running != "1":
        w.state.set("usenet_sample", "")
        w.state.set("usenet_sample_time", 0)
        w.report.append(
            f"[usenet] usenetFetch not running on {host} "
            "(normal — stall check silent)")
        return
    if not re.fullmatch(r"-?\d+", pending or "") or pending == "-1":
        w.report.append(
            f"[usenet] usenetFetch running on {host} but pending count "
            "unavailable — stall check skipped")
        return
    if int(pending) <= 0:
        w.state.set("usenet_sample", "")
        w.state.set("usenet_sample_time", 0)
        w.report.append(
            f"[usenet] usenetFetch running on {host}, pending=0 "
            "(nothing waiting — stall check silent)")
        return
    sample = f"{pending}|{cpu}|{mtime}"
    prev = w.state.get("usenet_sample", "") or ""
    prev_time = int(w.state.get("usenet_sample_time", "0") or 0)
    if sample != prev:
        w.state.set("usenet_sample", sample)
        w.state.set("usenet_sample_time", now)
        w.report.append(
            f"[usenet] usenetFetch alive on {host}: pending={pending}, "
            "signs of life current")
        return
    idle_min = (now - prev_time) // 60
    w.report.append(
        f"[usenet] usenetFetch on {host}: pending={pending} unchanged "
        f"for {idle_min}m")
    if idle_min >= cfg_int(w.cfg, "USENET_STALL_MIN"):
        w.flags.append(
            f"warn:usenet_stall:{host} usenetFetch appears stalled: process "
            f"running, {pending} releases pending, but no DB writes, no CPU "
            f"progress and no queue change for {idle_min}m")


def check_usenet_stall(w, now=None):
    now = now or int(time.time())
    host = w.cfg.get("USENET_HOST", "")
    if not host:
        return
    out = usenet_probe(w, host)
    if out is not None:
        usenet_eval(w, out, now)
    else:
        w.report.append(
            f"[usenet] cannot probe {host} over SSH (coverage gap)")
        w.log(f"usenet: ssh probe to {host} failed (coverage gap)")


# -------------------------------------------------------- service checks

def dxticker_fetch(w, url):
    """Return the parsed /health JSON, or None if unreachable/unparseable."""
    try:
        with urllib.request.urlopen(url, timeout=8) as resp:
            return json.load(resp)
    except Exception:
        return None


def dxticker_eval(w, health, now=None):
    url = w.cfg.get("DXTICKER_HEALTH_URL", "")
    if health is None:
        w.report.append(f"[dxticker] health endpoint NOT answering ({url})")
        w.triage_summary.append("- dxticker: health endpoint not answering")
        if w.unreach_should_flag("dxticker"):
            w.flags.append(
                f"warn:dxticker:dxticker health endpoint not answering at "
                f"{url} (2+ consecutive checks)")
        else:
            w.log("dxticker: first consecutive miss (debounced)")
        return
    w.unreach_clear("dxticker")
    version = health.get("version", "?")
    connected = bool(health.get("mqtt_connected"))
    age = health.get("last_msg_age_s")
    stale = cfg_int(w.cfg, "DXTICKER_STALE_SEC")
    problems = []
    if not connected:
        problems.append("MQTT disconnected")
    if age is None or (isinstance(age, (int, float)) and age > stale):
        mins = int(age // 60) if isinstance(age, (int, float)) else None
        problems.append(f"no spots for {mins}m" if mins is not None
                        else "no spots received since start")
    w.report.append(
        f"[dxticker] version {version}, mqtt_connected={connected}, "
        f"last_msg_age_s={age}")
    if not problems:
        w.unreach_clear("dxticker-feed")
        w.triage_summary.append(f"- dxticker: OK (v{version})")
        return
    text = ", ".join(problems)
    w.triage_summary.append(f"- dxticker: {text}")
    if w.unreach_should_flag("dxticker-feed"):
        w.flags.append(f"warn:dxticker:dxticker {text} (2+ consecutive checks)")
    else:
        w.log(f"dxticker: {text} (first consecutive check, debounced)")


def check_dxticker(w, now=None):
    url = w.cfg.get("DXTICKER_HEALTH_URL", "")
    if not url:
        return
    dxticker_eval(w, dxticker_fetch(w, url), now)


UPSTREAM_PROBE = (
    'r=$(systemctl --user show -p Result --value upstream.service 2>/dev/null); '
    't=$(systemctl --user show -p LastTriggerUSec --value upstream.timer 2>/dev/null); '
    'e=$(date -d "$t" +%s 2>/dev/null || echo 0); '
    'echo "result=$r"; echo "last=$e"')


def upstream_eval(w, out, now):
    host = w.cfg.get("UPSTREAM_HOST", "")
    kv = {}
    for ln in (out or "").splitlines():
        if "=" in ln:
            k, _, v = ln.partition("=")
            kv[k.strip()] = v.strip()
    result = kv.get("result", "")
    last = kv.get("last", "0")
    last = int(last) if last.isdigit() else 0
    if not result or last <= 0:
        w.report.append(
            f"[upstream] timer/service state unavailable on {host} "
            f"(result={result or '?'}, last={last})")
        w.triage_summary.append("- upstream: timer state unavailable")
        if w.unreach_should_flag("upstream-state"):
            w.flags.append(
                "warn:upstream:upstream timer or service not found on "
                f"{host} (2+ consecutive checks)")
        return
    w.unreach_clear("upstream-state")
    age_h = (now - last) // 3600
    w.report.append(
        f"[upstream] last run result={result}, timer last fired {age_h}h ago")
    problems = []
    if result != "success":
        problems.append(f"last run failed (Result={result})")
    max_h = cfg_int(w.cfg, "UPSTREAM_MAX_AGE_H")
    if now - last > max_h * 3600:
        problems.append(f"timer last fired {age_h}h ago (expected every 2h)")
    if problems:
        text = "; ".join(problems)
        w.triage_summary.append(f"- upstream: {text}")
        w.flags.append(f"warn:upstream:upstream {text}")
    else:
        w.triage_summary.append("- upstream: OK")


def check_upstream(w, now=None):
    now = now or int(time.time())
    host = w.cfg.get("UPSTREAM_HOST", "")
    if not host:
        return
    rc, out = w.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                     host, UPSTREAM_PROBE], timeout=30)
    if rc != 0:
        # Reachability of the host itself is check_host's job.
        w.report.append(f"[upstream] cannot probe {host} over SSH (coverage gap)")
        w.log(f"upstream: ssh probe to {host} failed (coverage gap)")
        return
    upstream_eval(w, out, now)


# --------------------------------------------------------- host coverage

def parse_machines(text):
    hosts = []
    for ln in (text or "").splitlines():
        ln = ln.split("#", 1)[0].strip()
        if ln:
            tok = ln.split()[0]
            if tok not in hosts:
                hosts.append(tok)
    return hosts


def host_part(target):
    return target.rsplit("@", 1)[-1]


def own_addresses(w):
    rc, out = w.run(["hostname", "-I"], timeout=10)
    addrs = set((out or "").split()) if rc == 0 else set()
    return addrs | {"localhost", "127.0.0.1", w.hostname}


def machines_hosts(w, now):
    """Hosts from the cached ~/MACHINES copy, refreshing it when due.
    Returns [] when disabled or when nothing has ever been fetched."""
    source = w.cfg.get("MACHINES_SOURCE", "")
    if not source or ":" not in source:
        return []
    cache = os.path.join(w.state_dir, "machines.cache")
    last = int(w.state.get("machines_refreshed", "0") or 0)
    if now - last >= cfg_int(w.cfg, "MACHINES_REFRESH_H") * 3600 \
            or not os.path.exists(cache):
        src_host, _, path = source.partition(":")
        rc, out = w.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                         src_host, f"cat {path}"], timeout=30)
        fetched = parse_machines(out) if rc == 0 else []
        if fetched:
            tmp = cache + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(fetched) + "\n")
            os.replace(tmp, cache)
            w.state.set("machines_refreshed", now)
            w.log(f"machines: refreshed {len(fetched)} host(s) from {source}")
        else:
            w.log(f"machines: refresh from {source} failed; using cached copy")
            w.report.append(
                f"[hosts] MACHINES refresh from {source} failed — using cache")
    if not os.path.exists(cache):
        return []
    with open(cache, encoding="utf-8", errors="replace") as f:
        return parse_machines(f.read())


def machines_roster(w, now):
    """machines_hosts(), memoized for one `now`: several checks consult
    the roster per run, and a failed refresh must be attempted (and
    reported) at most once per run, not once per check."""
    memo = getattr(w, "_machines_roster", None)
    if memo is not None and memo[0] == now:
        return memo[1]
    roster = machines_hosts(w, now)
    w._machines_roster = (now, roster)
    return roster


def enforce_machines(w, hosts, now, what):
    """MACHINES is the source of truth for which machines exist (Paul,
    2026-11-21): a conf host list may only name machines that are in
    MACHINES. An entry pointing anywhere else is stale — the machine
    was retired or the address reused — so it is skipped, and the skip
    is logged and reported rather than silently probed run after run.
    When no MACHINES roster is available (disabled, or never fetched)
    the list passes through untouched: no answer is not an empty
    roster. localhost is always allowed."""
    roster = machines_roster(w, now)
    if not roster:
        return hosts
    allowed = {host_part(h) for h in roster} | {"localhost", "127.0.0.1"}
    kept = []
    for h in hosts:
        if host_part(h) in allowed:
            kept.append(h)
        else:
            w.log(f"hosts: {h} in {what} is not in MACHINES — skipped "
                  f"(MACHINES is the source of truth)")
            w.report.append(
                f"[hosts] {h} in {what} is not in MACHINES — skipped")
    return kept


def fleet_hosts(w, now=None):
    """FLEET_HOSTS plus cached MACHINES hosts, minus self, peer, HOST_EXCLUDE;
    de-duplicated by address, FLEET_HOSTS order first. FLEET_HOSTS entries
    that are not in MACHINES are dropped (see enforce_machines)."""
    now = now or int(time.time())
    peer = w.cfg.get("PEER_HOST", "")
    exclude = w.cfg.get("HOST_EXCLUDE", "").split()
    excl_parts = {host_part(e) for e in exclude}
    skip_parts = {host_part(peer)} | excl_parts
    mine = own_addresses(w) if w.cfg.get("MACHINES_SOURCE", "") else set()
    out, seen = [], set()
    conf_hosts = enforce_machines(
        w, w.cfg.get("FLEET_HOSTS", "").split(), now, "FLEET_HOSTS")
    for h in conf_hosts + machines_roster(w, now):
        part = host_part(h)
        if h == peer or part in skip_parts or part in mine or part in seen:
            continue
        seen.add(part)
        out.append(h)
    return out


# ---------------------------------------------------------------- triage

def worst_sev(flags):
    sev = "OK"
    for f in flags:
        s = f.split(":", 1)[0]
        if s == "crit":
            return "CRIT"
        if s == "warn":
            sev = "WARN"
    return sev


def rule_verdict(flags):
    return [f"- {f.split(':', 2)[2] if f.count(':') >= 2 else f}" for f in flags]


def flag_kind(flag):
    parts = flag.split(":", 2)
    return parts[1] if len(parts) > 1 else ""


def flag_rest(flag):
    parts = flag.split(":", 2)
    return parts[2] if len(parts) > 2 else ""


def flag_group(w, flag):
    kind = flag_kind(flag)
    if kind in ("duel_stuck", "duel_idle"):
        return w.self_label
    if kind == "triage_endpoint":
        return "triage"
    rest = flag_rest(flag)
    return rest.split(" ", 1)[0] if rest else ""


def flag_mount(flag):
    words = flag_rest(flag).split(" ")
    return words[1] if len(words) > 1 else ""


def group_key_for(w, flag):
    if flag_kind(flag) == "disk":
        return f"{flag_group(w, flag)}|disk|{flag_mount(flag)}"
    return flag_group(w, flag)


def group_flags(flags, key, w):
    return [f for f in flags if group_key_for(w, f) == key]


def group_flags_text(w, key):
    return "\n".join(f"- {flag_rest(f)}" for f in group_flags(w.flags, key, w))


def mount_section(detail, mount):
    out = []
    active = False
    for ln in detail.splitlines():
        if ln.startswith("== "):
            if active:
                break
            if ln == f"== topdirs {mount}":
                active = True
        if active:
            out.append(ln)
    return "\n".join(out)


def hint_for(kind, mount=""):
    table = {
        "disk": f"Check: du -sh {mount}/* 2>/dev/null | sort -rh | head",
        "inodes": f"Check: df -i {mount or '/'}",
        "failedsvc": "Check: systemctl --failed, then journalctl -u <unit> -n 50 for the one that matters",
        "smart": "Check: sudo smartctl -a <device> for the full SMART report",
        "smart_wear": "Check: sudo smartctl -a <device>; make sure what's on it is backed up",
        "smart_unchecked": "Check: sudo -n /usr/local/sbin/drive-health; if it's missing, run setup-drives.sh there",
        "readonly": 'Check: dmesg | grep -iE "error|remount" for what forced it read-only',
        "dmesg": 'Check: dmesg | grep -iE "I/O error|EXT4-fs error" | tail',
        "temp": "Check: uptime for load; vcgencmd measure_temp or sensors for cooling",
        "ollama_down": "Check: systemctl status ollama; curl -s localhost:11434/api/tags",
        "oom": 'Check: dmesg | grep -i "killed process" to see what was killed',
        "clock": "Check: timedatectl; systemctl status systemd-timesyncd",
        "duel_stuck": "Check: tail the newest log in ~/dual/output/logs",
        "duel_idle": "Check: tail the newest log in ~/dual/output/logs",
        "filelist": "Check: curl -sI http://<host>:8081/ for the web side; on the Vostro, ps aux | grep job_worker for the worker",
        "miner_down": "Check: ping the miner, then curl -s http://<ip>/swarm to see whether it answers at all",
        "failed_new": "Check: systemctl status <unit> on the host, then journalctl -u <unit> -n 50",
        "usenet_stall": "Check: on the Vostro, ps aux | grep usenet-fetch and tail ~/usenetFetch/daily_log.txt",
        "peer_silent": "Check: ssh to the peer and tail ~/.fleet-watch/fleet-watch.log",
        "peer_stale": "Check: ssh to the peer and tail ~/.fleet-watch/fleet-watch.log",
        "unreachable": "Check: ping the host, then ssh -v to find the failure point",
        "reboot_required": "Note: reboot when convenient to finish pending updates",
        "dxticker": "Check: curl -s http://192.168.1.119:8086/health; on the Vostro, journalctl --user -u dxticker -n 30",
        "upstream": "Check: on the Vostro, systemctl --user status upstream.service upstream.timer; journalctl --user -u upstream -n 30",
        "coverage": "Check: from this watcher, ssh <host> once to accept its host key, then ssh-copy-id <host>",
    }
    return table.get(kind, "")


def group_hint(w, key):
    mount = key.split("|disk|", 1)[1] if "|disk|" in key else ""
    for f in group_flags(w.flags, key, w):
        return hint_for(flag_kind(f), mount)
    return ""


def build_group_input(w, key):
    label = key.split("|", 1)[0]
    mount = key.split("|disk|", 1)[1] if "|disk|" in key else ""
    lines = [f"# FINDINGS (only these — one host{', one filesystem' if mount else ''})"]
    has_duel = False
    for f in group_flags(w.flags, key, w):
        lines.append(f"- {flag_rest(f)}")
        if flag_kind(f) in ("duel_stuck", "duel_idle"):
            has_duel = True
    for ln in w.triage_summary:
        if ln.startswith(f"- {label}:"):
            lines.append("# HOST SUMMARY")
            lines.append(ln)
            break
    if has_duel:
        lines.append("# DUEL STATE")
        lines.extend(l for l in w.report if l.startswith("[duels]"))
    peer = w.cfg.get("PEER_HOST", "")
    if peer and label == peer:
        lines.extend([l for l in w.report if l.startswith("[peer ")][:1])
    if mount:
        lines.append(f"# DISK DETAIL — largest entries on {mount} ONLY")
        lines.append(mount_section(w.detail_by_host.get(label, ""), mount))
    return "\n".join(lines) + "\n"


# ------------------------------------------------------- raw evidence
# Alerts carry the verbatim probe/report lines behind each finding, so
# the reader never has to take the triage prose on faith. Motivating
# case (2026-11-17): on a host without curl, the probe's Ollama check
# emitted "bash: line 1: curl: command not found" on stderr; the line
# landed in the failedsvc section, was parsed as a failed service named
# "bash:", and the alert prose reported a nonexistent bash service. Had
# the alert shown the raw section, the artifact was obvious at a glance.

# Flag kind -> probe section(s) whose lines produced the finding.
EVIDENCE_SECTIONS = {
    "disk": ("df",),
    "inodes": ("inodes",),
    "failedsvc": ("failedsvc",),
    "reboot_required": ("rebootreq",),
    "smart": ("smart",),
    "smart_wear": ("smart",),
    "smart_unchecked": ("smart",),
    "readonly": ("ro",),
    "dmesg": ("dmesg",),
    "clock": ("clock",),
    "temp": ("temp",),
    "ollama_down": ("ollama",),
    "oom": ("oom",),
}

# Flag kind -> prefix of the w.report lines that record the check.
EVIDENCE_REPORT_PREFIX = {
    "duel_stuck": "[duels]",
    "duel_idle": "[duels]",
    "peer_silent": "[peer ",
    "peer_stale": "[peer ",
    "failed_new": "[failed-units {label}]",
    "filelist": "[filelist {label}]",
    "miner_down": "[miners]",
    "usenet_stall": "[usenet]",
    "dxticker": "[dxticker]",
    "upstream": "[upstream]",
}

# Size discipline: alerts go out over ntfy.sh (~4 KB body). The raw
# block is capped per source and in total; the triage prose is composed
# first and never trimmed to make room — when something gives, raw gives.
EVIDENCE_LINES_PER_SOURCE = 8
EVIDENCE_CHARS_PER_SOURCE = 400
EVIDENCE_BUDGET_CHARS = 1200
EVIDENCE_TRUNCATED = "… (raw truncated)"


def evidence_sources_for(w, key):
    """[(source_name, [raw lines])] behind one issue group's findings,
    in flag order, de-duplicated. Lines are verbatim and unedited."""
    label = key.split("|", 1)[0]
    mount = key.split("|disk|", 1)[1] if "|disk|" in key else ""
    sources = []
    seen = set()

    def add(source, lines):
        lines = [ln for ln in lines if ln.strip()]
        sig = (source, tuple(lines))
        if lines and sig not in seen:
            seen.add(sig)
            sources.append((source, lines))

    sections = None
    for flag in group_flags(w.flags, key, w):
        kind = flag_kind(flag)
        if kind in EVIDENCE_SECTIONS:
            if sections is None:
                sections = split_sections(w.probe_by_label.get(label, ""))
            for sec in EVIDENCE_SECTIONS[kind]:
                lines = sections.get(sec, [])
                if kind == "disk" and mount:
                    own = [ln for ln in lines
                           if ln.split() and ln.split()[-1] == mount]
                    if own:
                        lines = own
                add(sec, lines)
        elif kind in ("unreachable", "coverage"):
            # No probe sections exist: the ssh output itself (connect
            # or auth error text) is the evidence.
            add("ssh output",
                (w.probe_by_label.get(label, "") or "").splitlines())
        elif kind in EVIDENCE_REPORT_PREFIX:
            prefix = EVIDENCE_REPORT_PREFIX[kind].format(label=label)
            add(kind, [ln for ln in w.report if ln.startswith(prefix)])
    return sources


def _cap_evidence_lines(lines):
    """(kept, truncated) under the per-source caps. The first line is
    always kept whole — verbatim beats the char cap for a single line;
    the alert-wide budget still bounds the total."""
    kept, used = [], 0
    for ln in lines:
        if kept and (len(kept) >= EVIDENCE_LINES_PER_SOURCE
                     or used + len(ln) + 1 > EVIDENCE_CHARS_PER_SOURCE):
            return kept, True
        kept.append(ln)
        used += len(ln) + 1
    return kept, False


def render_evidence(w, key, budget):
    """The 'Raw evidence:' block for one issue group, or '' when the
    group has no retained raw lines. budget is a one-element list with
    the chars left for this alert's raw blocks, shared across groups."""
    blocks = evidence_sources_for(w, key)
    if not blocks:
        return ""
    out = ["Raw evidence:"]
    truncated = False
    for source, lines in blocks:
        kept, cut = _cap_evidence_lines(lines)
        truncated = truncated or cut
        block = [f"[{source}]"] + kept
        cost = sum(len(ln) + 1 for ln in block)
        if cost > budget[0]:
            truncated = True
            break
        out.extend(block)
        budget[0] -= cost
    if len(out) == 1:
        # Sources exist but nothing fit what is left of the budget.
        return f"Raw evidence:\n{EVIDENCE_TRUNCATED}\n"
    if truncated:
        out.append(EVIDENCE_TRUNCATED)
    return "\n".join(out) + "\n"


# Deterministic checks whose findings explain themselves: their groups
# never go to the model (script-owned text plus the read-only hint).
SCRIPT_ONLY_KINDS = {"dxticker", "upstream", "coverage"}


def script_only_group(w, key):
    flags = group_flags(w.flags, key, w)
    return bool(flags) and all(flag_kind(f) in SCRIPT_ONLY_KINDS for f in flags)


def call_model(w, group_file, timeout=300):
    prompt = ""
    if os.path.exists(w.prompt_file):
        with open(w.prompt_file, encoding="utf-8", errors="replace") as f:
            prompt = f.read()
    with open(group_file, encoding="utf-8", errors="replace") as f:
        report = f.read()
    body = json.dumps({
        "model": w.cfg.get("MODEL"),
        "prompt": prompt + "\n\n# CURRENT FINDINGS — one issue group "
                  "(times America/Chicago)\n" + report,
        "stream": False,
        "think": False,
        "options": {"num_predict": 150},
    }).encode()
    req = urllib.request.Request(
        w.cfg.get("OLLAMA_HOST", "") + "/api/generate", data=body,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)["response"]
    except Exception as e:  # degrade to raw flags, like the bash version
        err_path = os.path.join(w.state_dir, "triage_err.txt")
        with open(err_path, "w", encoding="utf-8") as f:
            f.write(str(e))
        return ""


def strip_model_text(text):
    kept = []
    for ln in text.splitlines():
        if re.match(r"(VERDICT|SUGGESTION):", ln.strip(), re.I):
            continue
        ln = ln.strip()
        if ln:
            kept.append(ln)
    return "\n".join(kept[:4])


def normalize_dedup_key(key):
    key = re.sub(r"[0-9]+m( old)?", "", key)
    key = re.sub(r"(at|pegged at) [0-9]+%", "", key)
    key = re.sub(r"\(pids [0-9 ]+\)", "", key)
    key = re.sub(r"[0-9]+h ago", "", key)
    return key


def maybe_alert(w, sev, reason, full, key=None):
    """6h same-issue suppression on a single stored hash, as the bash
    version: a failed delivery does NOT advance the dedup state."""
    if key is None:
        key = f"{sev}|{reason}"
    digest = hashlib.md5(normalize_dedup_key(key).encode()).hexdigest()
    now = int(time.time())
    last_hash = w.state.get("last_alert_hash", "none") or "none"
    last_time = int(w.state.get("last_alert_time", "0") or 0)
    if digest == last_hash and now - last_time < 21600:
        w.log(f"alert suppressed (same issue <6h): {reason}")
        return True
    pri, tags = (4, "rotating_light") if sev == "CRIT" else (3, "warning")
    if not w.notify(pri, f"fleet-watch {sev} [{w.hostname}]", full, tags):
        return False
    w.state.set("last_alert_hash", digest)
    w.state.set("last_alert_time", now)
    w.state.set("last_verdict", sev)
    return True


# ------------------------------------------------------------------ main

def run(w):
    w.rotate_log()
    w.log(f"run start (DRY_RUN={1 if w.dry_run else 0})")
    w.log_block("command PROBE", PROBE_TEMPLATE + "\n")
    w.log_block("command DEEP_DISK", DEEP_DISK + "\n")
    stamp = datetime.now().strftime("%F %T %Z")
    header = f"# fleet-watch run {stamp}" + (" BETA" if w.beta else "")
    w.report.append(header)
    now = int(time.time())

    check_host(w, "localhost", w.self_label, now)
    hosts = fleet_hosts(w, now)
    w.report.append(f"[hosts] full checks on {len(hosts)}: {' '.join(hosts)}")
    for h in hosts:
        check_host(w, h, h, now)
    check_duels(w, now)
    peer_check(w, now)
    check_filelist(w, now)
    check_miners(w)
    check_failed_units(w, now)
    check_usenet_stall(w, now)
    check_dxticker(w, now)
    check_upstream(w, now)

    report_text = "\n".join(w.report) + "\n"
    with open(w.report_file, "w", encoding="utf-8") as f:
        f.write(report_text)
    w.log_block("report", report_text)

    overview = "# FLAGS (what fired this run)\n"
    overview += "\n".join(rule_verdict(w.flags))
    if w.flags:
        overview += "\n"
    overview += "# HOST SUMMARIES (one line each)\n"
    overview += "\n".join(w.triage_summary) + "\n"
    triage_file = os.path.join(w.state_dir, "triage_input.txt")
    with open(triage_file, "w", encoding="utf-8") as f:
        f.write(overview)
    w.log_block("triage overview", overview)

    # LLM triage runs on every run that has flags (Paul,
    # 2026-12-19), around the clock; the OLLAMA_HOST preflight runs
    # whenever there are flags to triage. A dead endpoint flags
    # triage_endpoint and the run degrades to raw findings; a dead
    # HOST still flags unreachable via the SSH checks.
    # The only fallback to raw findings is Robby not answering
    # (the preflight, or a call itself); no per-run time budget.
    triage_eligible, triage_defer_reason, triage_hour = triage_decision(
        w.state.get("last_triage_attempt_hour"))
    endpoint_down = False
    rc = 0
    if w.flags and triage_eligible:
        w.state.set("last_triage_attempt_hour", triage_hour)
        rc, _ = w.run(["curl", "-s", "-m", "10",
                       w.cfg.get("OLLAMA_HOST", "") + "/api/tags",
                       "-o", "/dev/null"], timeout=20)
    elif w.flags:
        w.log(f"LLM triage and OLLAMA_HOST preflight deferred: "
              f"{triage_defer_reason}; basic checks and raw alerts "
              f"continue")
    if rc != 0:
        endpoint_down = True
        w.flags.append(
            f"warn:triage_endpoint:OLLAMA_HOST "
            f"{w.cfg.get('OLLAMA_HOST', '')} not answering — triage "
            "degraded to rule-based")

    sev = worst_sev(w.flags)
    last = w.state.get("last_verdict", "OK") or "OK"

    if sev == "OK":
        recovery_delivered = True
        if last != "OK":
            if w.notify(2, f"fleet-watch recovered [{w.hostname}]",
                        f"All checks clear again. Previous state: {last}.",
                        "white_check_mark"):
                w.log(f"recovered (was {last})")
            else:
                recovery_delivered = False
        lp = int(w.state.get("last_daily_ping", "0") or 0)
        if now - lp > 86400:
            if w.notify(1, f"fleet-watch alive [{w.hostname}]",
                        "Daily check-in: all fleet checks clear.", "zzz"):
                w.state.set("last_daily_ping", now)
        if recovery_delivered:
            w.state.set("last_verdict", "OK")
        w.log("OK")
    else:
        ollama_host = w.cfg.get("OLLAMA_HOST", "")
        local_triage = ollama_host.startswith(
            ("http://localhost", "http://127.", "https://localhost",
             "https://127."))
        allow_triage = True
        if local_triage and _pgrep("[o]llama_duel.py"):
            r = subprocess.run(["ollama", "ps"], capture_output=True, text=True)
            if w.cfg.get("MODEL", "") not in (r.stdout or ""):
                allow_triage = False
                w.log("triage model calls skipped: duel active with "
                      "another model loaded")
        if endpoint_down:
            allow_triage = False
        if not triage_eligible:
            allow_triage = False
            w.log(f"triage model calls deferred: {triage_defer_reason}; "
                  f"raw findings only")

        group_keys = []
        for f in w.flags:
            k = group_key_for(w, f)
            if k not in group_keys:
                group_keys.append(k)
        if allow_triage:
            w.log(f"triage: calling {w.cfg.get('MODEL')} at {ollama_host} "
                  f"for {len(group_keys)} issue group(s)")
        body = ""
        model_any = False
        ev_budget = [EVIDENCE_BUDGET_CHARS]
        for key in group_keys:
            g_label = key.split("|", 1)[0]
            g_mount = key.split("|disk|", 1)[1] if "|disk|" in key else ""
            g_file = os.path.join(
                w.state_dir,
                f"triage_input.{state_key_for(key)}.txt")
            g_input = build_group_input(w, key)
            with open(g_file, "w", encoding="utf-8") as f:
                f.write(g_input)
            w.log_block(f"triage input [{key}]", g_input)
            g_answer = ""
            use_model = allow_triage and not script_only_group(w, key)
            if use_model:
                g_answer = call_model(w, g_file)
                w.log_block(f"triage response [{key}]", g_answer + "\n")
                if not g_answer:
                    err = ""
                    err_path = os.path.join(w.state_dir, "triage_err.txt")
                    if os.path.exists(err_path):
                        with open(err_path, encoding="utf-8",
                                  errors="replace") as f:
                            err = f.read()[:300].replace("\n", " ")
                    w.log(f"triage call failed for {key}: {err}")
            g_text = strip_model_text(g_answer)
            heading = f"[{g_label} — disk {g_mount}]" if g_mount else f"[{g_label}]"
            body += heading + "\n"
            if g_text:
                model_any = True
                body += g_text + "\n"
            else:
                body += group_flags_text(w, key) + "\n"
            hint = group_hint(w, key)
            if hint:
                body += hint + "\n"
            body += render_evidence(w, key, ev_budget)
        if model_any:
            full = f"fleet-watch {sev} — per-issue triage:\n" + body
        elif triage_defer_reason:
            full = (f"fleet-watch {sev} (LLM triage deferred — "
                    f"{triage_defer_reason}; raw findings):\n" + body)
        else:
            full = (f"fleet-watch {sev} (model triage unavailable — raw "
                    f"findings):\n" + body)
        verdict_lines = rule_verdict(w.flags)
        reason = verdict_lines[0][2:][:160] if verdict_lines else ""
        maybe_alert(w, sev, reason, full,
                    f"{sev}|" + ";".join(verdict_lines))
        w.log(f"{sev}: {reason}")

    w.log(f"run end: {sev}")
    with open(w.heartbeat_file, "w", encoding="utf-8") as f:
        f.write(f"{int(time.time())}\n")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    beta = "--beta" in argv or os.environ.get("FW_BETA") == "1"
    w = Watcher(beta=beta)
    if not w.cfg.get("PEER_HOST") or not w.cfg.get("NTFY_URL"):
        print("fleet-watch: set PEER_HOST and NTFY_URL in fleet-watch.conf",
              file=sys.stderr)
        return 1
    lock_path = os.path.join(w.state_dir, "lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("fleet-watch: another run in progress, exiting")
        return 0
    return run(w)


if __name__ == "__main__":
    sys.exit(main())
