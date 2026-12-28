"""Drive-health checks: the probe text itself, the flags, and drives/drive-health.

The SMART check shipped broken and stayed that way because nothing ran
the probe text. These tests do, in bash, with stand-in tools and files
in place of real drives. No fleet, SSH or ntfy.
"""
import importlib.machinery
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
import fleet_watch as fw

HOST = "paul@host.invalid"


def bash_probe():
    """The PROBE string from the retired bash version."""
    with open(os.path.join(ROOT, "fleet-watch.sh"), encoding="utf-8") as f:
        return re.search(r"^PROBE='(.*)'$", f.read(), re.M).group(1)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name
        self.tool("sudo", 'shift; exec "$@"')
        self.tool("systemd-detect-virt", "exit 1")
        self.tool("df", 'echo "/dev/x 100 7 93 7% /"')
        self.tool("curl", "exit 7")

    def tool(self, name, body):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write("#!/bin/bash\n" + body + "\n")
        os.chmod(path, 0o755)

    def smartctl(self, result, code):
        self.tool("smartctl", f'echo "self-assessment test result: {result}"; exit {code}')

    def probe(self, text=None, drives=("sda",), helper=False):
        for d in drives:
            open(os.path.join(self.dir, d), "w").close()
        text = (text or fw.PROBE_TEMPLATE).replace('[ -b "$d" ]', '[ -e "$d" ]')
        text = re.sub(r"/dev/(sd[ab]|nvme0n1)\b", self.dir + r"/\1", text)
        text = text.replace("/usr/local/sbin/drive-health", self.dir + "/drive-health")
        text = text.replace("/dev/mmcblk", self.dir + "/mmcblk")
        env = dict(os.environ, PATH=self.dir + ":" + os.environ["PATH"])
        out = subprocess.run(["bash", "-c", text], env=env, text=True, timeout=60,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        return out, {k: [ln.replace(self.dir, "/dev") for ln in v]
                     for k, v in fw.split_sections(out).items()}

    def test_every_header_starts_its_own_line(self):
        self.smartctl("PASSED", 0)
        for text in (fw.PROBE_TEMPLATE, bash_probe()):
            out, sections = self.probe(text)
            self.assertEqual(sections["inodes"], ["7"])
            self.assertEqual(sections["smart"], ["/dev/sda: PASSED"])
            self.assertEqual(len(re.findall(r"^== ", out, re.M)), out.count("== "))

    def test_failing_drive_is_reported_despite_exit_code(self):
        # smartctl sets exit bit 3 (8) exactly when a drive is failing.
        self.smartctl("FAILED!", 8)
        for text in (fw.PROBE_TEMPLATE, bash_probe()):
            self.assertEqual(self.probe(text)[1]["smart"], ["/dev/sda: FAILED"])

    def test_check_that_cannot_run_says_so(self):
        self.tool("smartctl", "exit 127")
        self.assertEqual(self.probe()[1]["smart"], ["/dev/sda: unchecked"])

    def test_virtual_machines_and_sd_cards_stay_quiet(self):
        self.tool("smartctl", "exit 127")
        self.assertEqual(self.probe(drives=("mmcblk0",))[1]["smart"], [])
        self.tool("systemd-detect-virt", "exit 0")
        self.assertEqual(self.probe()[1]["smart"], [])

    def test_helper_replaces_the_fixed_drive_list(self):
        self.tool("smartctl", "exit 127")
        self.tool("drive-health", 'echo "/dev/sdc: warning | M | pending=3"')
        self.assertEqual(self.probe()[1]["smart"], ["/dev/sdc: warning | M | pending=3"])
        self.tool("drive-health", "exit 1")
        self.assertEqual(self.probe()[1]["smart"], ["drives: unchecked"])


class FlagTests(unittest.TestCase):
    def flags(self, smart="", inodes="7"):
        out = (f"== uptime\nup\n== inodes\n{inodes}\n== smart\n{smart}\n"
               "== ro\n== dmesg\n== clock\nyes\n== end\n")
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "fleet-watch.conf")
            with open(conf, "w") as f:
                f.write('PEER_HOST="paul@peer.invalid"\n'
                        'NTFY_URL="https://ntfy.example.invalid/topic"\n')
            w = fw.Watcher(beta=True, conf_path=conf, home=tmp)
            orig, fw.run_probe = fw.run_probe, lambda *_: (0, out)
            try:
                fw.check_host(w, HOST, HOST, now=1_700_000_000)
            finally:
                fw.run_probe = orig
            return w.flags

    def test_kinds(self):
        for line, kind in (("/dev/sda: passed | M | pending=0", None),
                           ("/dev/sda: asleep", None),
                           ("/dev/sda: FAILED", "smart"),
                           ("/dev/sda: failed | M | pending=9", "smart"),
                           ("/dev/sda: warning | M | pending=3", "smart_wear"),
                           ("/dev/sda: unchecked", "smart_unchecked")):
            with self.subTest(line):
                kinds = [fw.flag_kind(f) for f in self.flags(line)]
                self.assertEqual(kinds, [kind] if kind else [])
                if kind:
                    self.assertTrue(fw.hint_for(kind))
                    self.assertEqual(fw.EVIDENCE_SECTIONS[kind], ("smart",))

    def test_inode_threshold(self):
        self.assertEqual([fw.flag_kind(f) for f in self.flags(inodes="97")], ["inodes"])


class DriveHealthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = os.path.join(ROOT, "drives", "drive-health")
        loader = importlib.machinery.SourceFileLoader("drive_health", path)
        keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        try:
            cls.dh = importlib.util.module_from_spec(
                importlib.util.spec_from_loader("drive_health", loader))
            loader.exec_module(cls.dh)
        finally:
            sys.dont_write_bytecode = keep

    @staticmethod
    def ata(ok=True, **raw):
        ids = {"reallocated": 5, "pending": 197, "uncorrectable": 198}
        return {"model_name": "A | B;", "smart_status": {"passed": ok},
                "ata_smart_attributes": {"table": [
                    {"id": i, "raw": {"value": raw.get(k, 0)}} for k, i in ids.items()]}}

    @staticmethod
    def nvme(**k):
        return {"smart_status": {"passed": True}, "nvme_smart_health_information_log": {
            "percentage_used": 3, "available_spare": 100,
            "available_spare_threshold": 10, "media_errors": 0, "critical_warning": 0, **k}}

    def test_verdicts(self):
        for data, word in ((self.ata(), "passed"), (self.ata(reallocated=4), "passed"),
                           (self.ata(reallocated=40), "warning"), (self.ata(pending=1), "warning"),
                           (self.ata(uncorrectable=2), "warning"), (self.ata(ok=False), "failed"),
                           ({}, "unchecked"), (self.nvme(), "passed"),
                           (self.nvme(media_errors=1), "warning"),
                           (self.nvme(percentage_used=95), "warning"),
                           (self.nvme(available_spare=5), "warning")):
            with self.subTest(word=word, data=data):
                self.assertEqual(self.dh.judge(data)[0], word)

    def test_failing_asleep_and_usb_drives(self):
        replies = {"/dev/sda": (8, self.ata(ok=False)), "/dev/sdb": (3, {}), "/dev/sdc": (1, {})}
        self.dh.drives = lambda: ["sda", "sdb", "sdc"]
        self.dh.smart = lambda dev, *extra: (0, self.ata()) if extra else replies[dev]
        self.dh.saved = lambda: {}
        out = self.dh.look()
        self.assertTrue(out["/dev/sda"].startswith("failed | A  B | "))
        self.assertEqual(out["/dev/sdb"], "asleep")
        self.assertTrue(out["/dev/sdc"].startswith("passed"))
        # A sleeping drive keeps its last result, so a warning isn't forgotten.
        self.dh.saved = lambda: {"drives": {"/dev/sdb": "warning | X | pending=3"}}
        self.assertEqual(self.dh.look()["/dev/sdb"], "warning | X | pending=3")


if __name__ == "__main__":
    unittest.main()
