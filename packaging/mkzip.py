"""Zip the bundle for Windows: NFC names (a Mac writes NFD), UTF-8 flag, big binaries stored.
usage: python packaging/mkzip.py dist/doc-archive-win64 dist/doc-archive-win64.zip"""
import os, sys, unicodedata, zipfile
src, out = sys.argv[1], sys.argv[2]
base = os.path.dirname(src)
STORE = {".gguf", ".zip", ".whl", ".exe", ".dll"}
with zipfile.ZipFile(out + ".part", "w", allowZip64=True) as z:
    for d, dirs, files in os.walk(src):
        dirs.sort()
        for f in sorted(files):
            p = os.path.join(d, f)
            name = unicodedata.normalize("NFC", os.path.relpath(p, base)).replace(os.sep, "/")
            ext = os.path.splitext(f)[1].lower()
            z.write(p, name, zipfile.ZIP_STORED if ext in STORE else zipfile.ZIP_DEFLATED)
os.replace(out + ".part", out)
