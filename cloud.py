"""Runs inside GitHub Actions. Generated code is checked, never executed."""
import os, shutil, sys
from pathlib import Path
import re, forge

forge.PROJECTS = Path("drafts")
forge.SYSTEM += "\nGames and sites must work when index.html is double-clicked: use classic script tags, no ES modules, no fetch of local files. For Three.js use https://cdn.jsdelivr.net/npm/three@0.149.0/build/three.min.js"
action, name, prompt = os.environ["ACTION"], os.environ["NAME"].strip(), os.environ.get("PROMPT", "").strip()
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,60}", name): sys.exit("Name: letters, numbers, - or _ only")
draft, log = forge.PROJECTS / name, []
try:
    if action in ("build", "image"):
        if not prompt: sys.exit("A prompt is needed")
        getattr(forge, action)(name, prompt, log)
        if action == "build" and forge.check(draft): sys.exit("Build still has errors")
    elif action == "video": forge.video(name, prompt, log)
    elif action == "publish":
        if not (draft / "index.html").exists(): sys.exit("Build it first")
        shutil.copytree(draft, Path("site") / name, dirs_exist_ok=True)
        log.append("Copied to the website")
finally:
    print("\n".join(log))
