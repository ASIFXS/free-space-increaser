"""Starts the real app with a temporary home folder and uses it the way the page does.

Run as a normal user:   python3 tests/test_app.py
It needs no admin rights, removes no packages and leaves your own files alone.
"""
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

APP = pathlib.Path(__file__).resolve().parent.parent / "linux-drive-cleanup.py"


def make(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


class AppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = pathlib.Path(os.path.realpath(tempfile.mkdtemp(prefix="cleanup-test-")))
        cls.outside = pathlib.Path(tempfile.mkdtemp(prefix="cleanup-outside-"))
        make(cls.outside / "keep.txt", 10)
        make(cls.home / ".cache/pip/a", 300000)
        (cls.home / ".cache/pip/link").symlink_to(cls.outside)
        make(cls.home / "real_ws/build/o", 200000)
        make(cls.home / "real_ws/src/node.py", 10)
        make(cls.home / "other_ws/build/o", 200000)
        cls.video = make(cls.home / "Videos/it's <b>big</b>.mp4", 900000)
        cls.doc = make(cls.home / "Documents/thesis.pdf", 500000)
        env = {k: v for k, v in os.environ.items() if k not in ("XDG_DATA_HOME", "XDG_CONFIG_HOME")}
        cls.app = subprocess.Popen([sys.executable, str(APP), "--no-browser"], stdout=subprocess.PIPE,
                                   universal_newlines=True, env=dict(env, HOME=str(cls.home)))
        link = ""
        while "http" not in link:
            link = cls.app.stdout.readline().strip()
        cls.base, cls.key = link.split("/#k=")
        cls.session = ""
        cls.session = cls.call("hello", {"key": cls.key})[1]["session"]

    @classmethod
    def tearDownClass(cls):
        cls.app.terminate()
        cls.app.wait()
        cls.app.stdout.close()
        shutil.rmtree(str(cls.home))
        shutil.rmtree(str(cls.outside))

    @classmethod
    def call(cls, name, body=None, **headers):
        h = {"Content-Type": "application/json", "X-Session": cls.session}
        h.update({k.replace("_", "-"): v for k, v in headers.items()})
        req = urllib.request.Request(cls.base + "/api/" + name, json.dumps(body or {}).encode(), h)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read().decode())

    def job(self, name, body=None):
        code, answer = self.call(name, body)
        self.assertEqual(code, 200, answer)
        while True:
            j = self.call("job")[1]
            if j["state"] != "running":
                return j
            time.sleep(0.05)

    def scan(self):
        self.call("files/start")
        while True:
            s = self.call("files/status")[1]
            if s["done"]:
                self.assertIsNone(s["error"])
                return s["result"]
            time.sleep(0.05)

    def test_only_this_page_can_connect(self):
        self.assertEqual(self.call("info", X_Session="wrong")[0], 401)
        self.assertEqual(self.call("hello", {"key": self.key})[0], 401, "the link works once")
        self.assertEqual(self.call("info", Origin="http://example.com")[0], 403)
        self.assertEqual(self.call("info", Host="example.com")[0], 403)
        self.assertEqual(self.call("info", Content_Type="text/plain")[0], 403)

    def test_unknown_requests_are_refused(self):
        self.assertEqual(self.call("clean", {"ids": ["; rm -rf /"]})[0], 409)
        self.assertEqual(self.call("trash", {"paths": ["/etc/passwd"]})[0], 409)
        self.assertEqual(self.call("programs/remove", {"items": [["apt", "x; reboot"]]})[0], 409)

    def test_clean_removes_only_the_cache(self):
        self.assertGreater(self.call("measure", {"id": "pkgcache"})[1]["size"], 0)
        self.assertEqual(self.job("clean", {"ids": ["pkgcache", "rosbuild"]})["state"], "ok")
        self.assertFalse((self.home / ".cache/pip").exists())
        self.assertTrue((self.outside / "keep.txt").exists(), "links are removed, not followed")
        self.assertFalse((self.home / "real_ws/build").exists())
        self.assertTrue((self.home / "real_ws/src/node.py").exists())
        self.assertTrue((self.home / "other_ws/build/o").exists(), "no src folder, so not a ROS workspace")

    def test_trash_and_undo(self):
        files = [f["p"] for f in self.scan()["files"]]
        self.assertIn(str(self.video), files)
        self.assertFalse([f for f in files if "/.cache/" in f], "hidden folders are not listed")
        self.assertEqual(self.job("trash", {"paths": [str(self.video)]})["state"], "ok")
        self.assertFalse(self.video.exists())
        self.assertEqual(self.job("undo")["state"], "ok")
        self.assertEqual(self.video.stat().st_size, 900000)

    def test_folder_swapped_for_a_link_is_refused(self):
        self.scan()
        make(self.outside / "thesis.pdf", 10)
        real = self.home / "Documents"
        real.rename(self.home / "moved")
        real.symlink_to(self.outside)
        try:
            self.assertEqual(self.job("trash", {"paths": [str(self.doc)]})["state"], "failed")
            self.assertTrue((self.outside / "thesis.pdf").exists())
        finally:
            real.unlink()
            (self.home / "moved").rename(real)

    def test_system_packages_are_locked(self):
        rows = {r["name"]: r for r in self.call("programs")[1]["rows"]}
        if "bash" not in rows:
            self.skipTest("no supported package tool here")
        self.assertTrue(rows["bash"]["locked"])


    def test_whole_drive_list(self):
        self.scan()
        while True:
            d = self.call("drive/status")[1]
            if d["done"]:
                break
            time.sleep(0.2)
        self.assertIsNone(d["error"])
        docs = str(self.home / "Documents")
        make(self.home / "project/data.bin", 1500000)
        for path in ("/etc/passwd", str(self.home), docs, str(self.home / ".config"), str(self.home / "project/../.ssh"), "x"):
            self.assertEqual(self.call("drive/trash", {"paths": [path]})[0], 409, path)
        self.assertEqual(self.job("drive/trash", {"paths": [str(self.home / "project")]})["state"], "ok")
        self.assertFalse((self.home / "project").exists())
        self.assertEqual(self.job("undo")["state"], "ok")
        self.assertTrue((self.home / "project/data.bin").exists())

    def test_small_items_and_system_folders(self):
        self.scan()
        while not self.call("drive/status")[1]["done"]:
            time.sleep(0.2)
        make(self.home / "tiny/a/one.txt", 10)
        make(self.home / "tiny/two.txt", 5000)
        tiny = str(self.home / "tiny")
        self.assertEqual(self.call("drive/list", {"path": tiny})[1]["small"], 2)
        rows = self.call("drive/list", {"path": tiny, "small": True})[1]["rows"]
        self.assertEqual({os.path.basename(r["p"]) for r in rows}, {"a", "two.txt"})
        self.assertTrue(all(r["s"] > 0 for r in rows))
        for path in ("/", "/etc", "/usr", "/usr/bin", "/usr/local", "/usr/local/lib", "/opt", "/opt/../etc", str(self.home), "x"):
            self.assertEqual(self.call("drive/erase", {"path": path})[0], 409, path)
        self.assertEqual(self.call("docker/remove", {"kind": "image", "id": "--all"})[0], 409)

    def test_show_in_files_needs_a_real_place(self):
        for path in ("/nope", "relative", "/etc/../etc/passwd", "--help"):
            self.assertEqual(self.call("open", {"path": path})[0], 409, path)
        self.assertEqual(self.call("measure", {"id": "pkgcache"})[1]["at"],
                         [p for p in [str(self.home / ".cache/pip")] if os.path.isdir(p)])

    def test_settings_are_checked_and_saved(self):
        first = self.call("info")[1]
        self.assertEqual(first["system"], first["auto"])
        self.call("settings", {"keepLogs": "1; reboot", "system": "nonsense", "fileMonths": True})
        self.assertEqual(self.call("info")[1]["settings"], first["settings"])
        for s in first["systems"]:
            code = self.call("settings", {"system": s["key"]})[0]
            self.assertEqual(code, 200 if s["here"] else 409, s["key"])
        self.call("settings", {"system": "other", "keepLogs": 500})
        self.assertFalse([r for r in self.call("programs")[1]["rows"] if r["src"] == "pkg"])
        saved = json.loads((self.home / ".config/linux-drive-cleanup/settings.json").read_text())
        self.assertEqual((saved["system"], saved["keepLogs"]), ("other", 500))
        self.call("settings", first["defaults"])


class DetectTest(unittest.TestCase):
    def test_finds_the_right_system(self):
        spec = importlib.util.spec_from_file_location("app", str(APP))
        app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app)
        app.here = lambda key: True
        for name, like, want in (("ubuntu", "debian", "apt"), ("linuxmint", "ubuntu debian", "apt"), ("fedora", "", "dnf"),
                                 ("rocky", "rhel centos fedora", "dnf"), ("arch", "", "pacman"), ("manjaro", "arch", "pacman"),
                                 ("opensuse-tumbleweed", "opensuse suse", "zypper"), ("nixos", "", "other")):
            app.os_release = lambda: {"ID": name, "ID_LIKE": like}
            self.assertEqual(app.detect(), want, name)


if __name__ == "__main__":
    if os.geteuid() == 0:
        sys.exit("Run this as your normal user, without sudo.")
    unittest.main(verbosity=2)
