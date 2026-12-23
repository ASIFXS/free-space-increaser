"""Builds the app and the demo page.

src/app.py + src/ui.html   ->  linux-drive-cleanup.py   (the app, one file)
src/ui.html + demo/*.html  ->  docs/index.html          (the web page, with an example PC)
linux-drive-cleanup.py     ->  docs/start.txt           (the same app as one command to paste)

Run it after you change anything in src/ or demo/:   python3 build.py
"""
import base64
import gzip
import os
import pathlib

root = pathlib.Path(__file__).resolve().parent
ui = (root / "src/ui.html").read_text(encoding="utf-8")
app = (root / "src/app.py").read_text(encoding="utf-8")
assert "'''" not in ui, "the page is stored between triple quotes, so it can't contain them"

one = app.replace("@@PAGE@@", ui)
target = root / "linux-drive-cleanup.py"
target.write_text(one, encoding="utf-8")
os.chmod(target, 0o755)

page = ui
for mark in ("HEAD", "TOP", "DEMO"):
    page = page.replace("<!--%s-->" % mark, (root / "demo" / (mark.lower() + ".html")).read_text(encoding="utf-8"))
(root / "docs/index.html").write_text(page, encoding="utf-8")
(root / "docs/linux-drive-cleanup.txt").write_text(one, encoding="utf-8")   # what the demo's download button saves
# The leading space keeps it out of the shell history. Works in bash, zsh and fish.
place = "~/.local/share/linux-drive-cleanup"
packed = base64.encodebytes(gzip.compress(one.encode("utf-8"), 9, mtime=0)).decode()
packed = "\n".join(packed.replace("\n", "")[i:i + 160] for i in range(0, len(packed), 160)).strip()
start = " clear; mkdir -p %s && echo '\n%s\n' | base64 -d | gzip -d > %s/linux-drive-cleanup.py && python3 %s/linux-drive-cleanup.py --add-to-menu"
(root / "docs/start.txt").write_text(start % (place, packed, place, place), encoding="utf-8")
print("Built linux-drive-cleanup.py and docs/index.html")
