"""Start doc-archive without a console window (pythonw). Output goes to logs\docarchive.log next to this file.

  launch.pyw               open the search screen (starts the app if it is not running)
  launch.pyw --background  start at logon without opening the screen
"""
import pathlib
import sys

here = pathlib.Path(__file__).resolve().parent
(here / "logs").mkdir(exist_ok=True)
log = open(here / "logs" / "docarchive.log", "a", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = log  # pythonw has no console; uvicorn/logging must write somewhere
import os  # noqa: E402
os.environ["DOCARCHIVE_LOG"] = str(here / "logs" / "docarchive.log")  # shown in error messages

args = ["-c", str(here / "config.toml"), "serve"]
if "--background" in sys.argv:
    args.append("--no-browser")

from docarchive.cli import main  # noqa: E402

raise SystemExit(main(args))
