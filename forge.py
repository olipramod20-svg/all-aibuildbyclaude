"""Forge: prompt -> files -> checks -> preview -> GitHub, with free-tier failover."""
import base64, hashlib, html, json, os, re, secrets, shutil, subprocess, tempfile, time
import urllib.request, urllib.parse, urllib.error
from functools import partial
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROJECTS, CACHE = ROOT / "projects", ROOT / ".cache"
PORT, TOKEN, cooldown = 8765, secrets.token_hex(16), {}

if (ROOT / ".env").exists():
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        k, sep, v = line.partition("=")
        if sep and v.strip(): os.environ.setdefault(k.strip(), v.strip())

def http(url, data=None, key=None, timeout=180):
    head = {"Content-Type": "application/json", "User-Agent": "forge/1.0"}
    if key: head["Authorization"] = "Bearer " + key
    body = json.dumps(data).encode() if data else None
    with urllib.request.urlopen(urllib.request.Request(url, body, head), timeout=timeout) as r:
        return r.read()

def pick_model(p, key):
    if p.get("model"): return p["model"]
    ids = [m["id"] for m in json.loads(http(p["url"] + "/models", key=key))["data"]]
    ids = [i for i in ids if not re.search("whisper|embed|tts|guard|audio|image|vision|rerank", i, re.I)]
    for want in p.get("prefer", []):
        hit = sorted((i for i in ids if want in i), reverse=True)
        if hit:
            p["model"] = hit[0]
            return hit[0]
    raise RuntimeError("no suitable model; set \"model\" in providers.json")

def ask(system, user, log, max_tokens=8000):
    CACHE.mkdir(exist_ok=True)
    cached = CACHE / hashlib.sha256((system + user).encode()).hexdigest()
    if cached.exists():
        log.append("Used cached answer (no quota spent)")
        return cached.read_text(encoding="utf-8")
    for p in json.loads((ROOT / "providers.json").read_text()):
        name, key = p["name"], os.getenv(p.get("key", ""), "")
        if p.get("key") and not key or cooldown.get(name, 0) > time.time(): continue
        try:
            model = pick_model(p, key)
            res = json.loads(http(p["url"] + "/chat/completions", {
                "model": model, "max_tokens": max_tokens,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}]}, key))
            choice = res["choices"][0]
            text = choice["message"]["content"]
            if not text or choice.get("finish_reason") == "length":
                raise RuntimeError("answer empty or cut off")
            log.append(f"Answered by {name} ({model})")
            cached.write_text(text, encoding="utf-8")
            return text
        except urllib.error.HTTPError as e:
            cooldown[name] = time.time() + (900 if e.code == 429 else 120)
            log.append(f"{name}: HTTP {e.code}, switching")
        except Exception as e:
            cooldown[name] = time.time() + 120
            log.append(f"{name}: {e}, switching")
    raise RuntimeError("All providers are unavailable. Add more keys or wait for limits to reset.")

SYSTEM = """You build small complete projects. Reply ONLY with files, each as:
=== FILE: relative/path ===
contents
=== END ===
Web apps and games: static, with index.html, relative paths, no build step. 3D: Three.js from a pinned CDN version.
Wrap localStorage in try/catch. Always include README.md. Never include API keys.
When editing, return only changed files, each in full. For research or quizzes, write README.md and an index.html showing it."""

def safe(base, rel):
    path = (base / rel).resolve()
    if base.resolve() not in path.parents or ".git" in path.parts or ".github" in path.parts:
        raise ValueError("Unsafe path: " + rel)
    return path

def save(folder, reply):
    files = re.findall(r"^=== FILE: (.+?) ===\r?\n(.*?)^=== END ===", reply, re.S | re.M)
    if not files: raise RuntimeError("The model returned no files. Try again with different wording.")
    for rel, content in files:
        path = safe(folder, rel.strip())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

def check(folder):
    """Static checks only: generated code is never executed here."""
    errors = []
    for f in folder.rglob("*"):
        if ".git" in f.parts or not f.is_file(): continue
        text = f.read_text(encoding="utf-8", errors="ignore")
        try:
            if f.suffix == ".py": compile(text, f.name, "exec")
            if f.suffix == ".json": json.loads(text)
        except Exception as e:
            errors.append(f"{f.name}: {e}")
        if f.suffix in (".js", ".mjs") and shutil.which("node"):
            with tempfile.TemporaryDirectory() as t:
                copy = Path(t) / ("x.mjs" if re.search(r"^\s*(import|export)\s", text, re.M) else "x.js")
                copy.write_text(text, encoding="utf-8")
                r = subprocess.run(["node", "--check", str(copy)], capture_output=True, text=True)
                if r.returncode: errors.append(f"{f.name}: {r.stderr[-400:]}")
        if f.suffix == ".html":
            for ref in re.findall(r"""<(?:script|link|img)[^>]+(?:src|href)=["']([^"'#?]+)""", text):
                if not re.match(r"(https?:|data:|//)", ref) and not (f.parent / ref).exists():
                    errors.append(f"{f.name}: missing file {ref}")
    return errors

def build(name, prompt, log):
    folder = PROJECTS / name
    folder.mkdir(parents=True, exist_ok=True)
    old, size = "", 0
    for f in sorted(folder.rglob("*")):
        if f.is_file() and ".git" not in f.parts and f.suffix in (".html", ".js", ".css", ".py", ".md", ".json"):
            t = f.read_text(encoding="utf-8", errors="ignore")
            size += len(t)
            if size > 40000: raise RuntimeError("Project is too big to edit safely with free models.")
            old += f"\n=== FILE: {f.relative_to(folder).as_posix()} ===\n{t}\n=== END ===\n"
    save(folder, ask(SYSTEM, prompt + ("\n\nCurrent files:" + old if old else ""), log))
    for attempt in range(3):
        errors = check(folder)
        if not errors:
            log.append("Static checks passed. Try the preview yourself too.")
            return
        log.append("Check failed: " + "; ".join(errors))
        if attempt < 2:
            bad = "".join(f"\n=== FILE: {f.relative_to(folder).as_posix()} ===\n{f.read_text(encoding='utf-8', errors='ignore')}\n=== END ===\n"
                          for f in folder.rglob("*") if f.is_file() and ".git" not in f.parts and any(f.name in e for e in errors))
            save(folder, ask(SYSTEM, "Fix these errors:\n" + "\n".join(errors) + bad, log))

def run(cmd, cwd):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if r.returncode: raise RuntimeError((r.stderr or r.stdout)[-500:])
    return r.stdout.strip()

def push(name, log):
    d = PROJECTS / name
    if not d.is_dir(): raise RuntimeError("Build the project first.")
    if not (d / ".git").exists():
        run(["git", "init", "-b", "main"], d)
        (d / ".gitignore").write_text(".env\n*.key\nnode_modules/\n")
    run(["git", "add", "-A"], d)
    if run(["git", "status", "--porcelain"], d): run(["git", "commit", "-m", "Update from Forge"], d)
    if "origin" in run(["git", "remote"], d).split(): run(["git", "push", "-u", "origin", "main"], d)
    else: run(["gh", "repo", "create", name, "--private", "--source", ".", "--push"], d)
    log.append("Pushed to GitHub")

def publish(name, log):
    push(name, log)
    d = PROJECTS / name
    run(["gh", "repo", "edit", "--visibility", "public", "--accept-visibility-change-consequences"], d)
    repo = run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], d)
    try: run(["gh", "api", f"repos/{repo}/pages", "-f", "source[branch]=main", "-f", "source[path]=/"], d)
    except RuntimeError as e:
        if "409" not in str(e): raise
    owner, rep = repo.split("/")
    log.append(f"Live in a few minutes: https://{owner}.github.io/{rep}/")

def image(name, prompt, log):
    d = PROJECTS / name
    d.mkdir(parents=True, exist_ok=True)
    url = "https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt, safe="")
    data = http(url, key=os.getenv("POLLINATIONS_API_KEY"))
    n = len(list(d.glob("img*.jpg"))) + 1
    (d / f"img{n:03}.jpg").write_bytes(data)
    tags = "".join(f'<img src="{f.name}" style="max-width:100%">' for f in sorted(d.glob("img*.jpg")))
    if not (d / "index.html").exists() or (d / ".gallery").exists():
        (d / ".gallery").touch()
        (d / "index.html").write_text(tags, encoding="utf-8")
    log.append(f"Saved img{n:03}.jpg")

def video(name, prompt, log):
    """Slideshow video from this project's images (needs ffmpeg)."""
    d = PROJECTS / name
    if not list(d.glob("img*.jpg")): raise RuntimeError("Make some images in this project first.")
    run(["ffmpeg", "-y", "-framerate", "1/3", "-i", "img%03d.jpg", "-vf",
         "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:-1:-1,format=yuv420p",
         "-r", "30", "video.mp4"], d)
    (d / "index.html").write_text('<video src="video.mp4" controls style="width:100%"></video>')
    log.append("Saved video.mp4")

PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width"><title>Forge</title>
<style>body{margin:0;font:16px system-ui;background:#eef1f4;color:#17212b;display:flex;flex-wrap:wrap;gap:16px;padding:16px}
section{flex:1 1 300px}main{flex:3 1 500px}input,textarea{box-sizing:border-box;width:100%;padding:10px;margin-bottom:8px;font:inherit}
button{padding:9px 14px;margin:0 4px 6px 0;font:inherit;border:1px solid #17212b;background:#fff;cursor:pointer}
button:first-of-type{background:#1f5eff;color:#fff}pre{white-space:pre-wrap}iframe{width:100%;height:85vh;border:1px solid #99a;background:#fff}</style>
<section><h1>Forge</h1><input id=n placeholder="project-name"><textarea id=p rows=6 placeholder="Make a 3D car racing game"></textarea>
<button onclick="go('build')">Build</button><button onclick="go('image')">Make image</button><button onclick="go('video')">Make video</button>
<button onclick="go('push')">Push private</button><button onclick="go('publish')">Publish public</button><pre id=l></pre></section>
<main><iframe id=v sandbox="allow-scripts allow-pointer-lock" title="Preview"></iframe></main>
<script>async function go(a){if(a=='publish'&&!confirm('Make this repo and all its history PUBLIC?'))return;
l.textContent='Working...';const bs=document.querySelectorAll('button');bs.forEach(b=>b.disabled=true);
try{const r=await(await fetch('/'+a,{method:'POST',headers:{'X-Token':'__T__'},body:JSON.stringify({name:n.value,prompt:p.value})})).json();
l.textContent=r.log.join('\\n');v.src='/p/'+n.value+'/index.html?'+Date.now()}catch(e){l.textContent=e}
bs.forEach(b=>b.disabled=false)}</script>"""

class Handler(SimpleHTTPRequestHandler):
    def local(self):
        return self.headers.get("Host") in (f"localhost:{PORT}", f"127.0.0.1:{PORT}")
    def reply(self, body, kind):
        self.send_response(200); self.send_header("Content-Type", kind); self.end_headers(); self.wfile.write(body)
    def end_headers(self):
        if self.path.startswith("/p/"):
            self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-pointer-lock")
            self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()
    def do_GET(self):
        if not self.local() or ".git" in urllib.parse.unquote(self.path): return self.send_error(403)
        if self.path == "/": return self.reply(PAGE.replace("__T__", TOKEN).encode(), "text/html; charset=utf-8")
        if not self.path.startswith("/p/"): return self.send_error(404)
        self.path_full, self.path = self.path, self.path[2:]
        f = self.send_head_path()
    def send_head_path(self):
        target = Path(self.translate_path(self.path))
        if not target.is_file() or PROJECTS.resolve() not in target.resolve().parents: return self.send_error(404)
        data, kind = target.read_bytes(), self.guess_type(str(target))
        self.path = "/p" + self.path
        self.reply(data, kind)
    def do_POST(self):
        if not self.local() or self.headers.get("X-Token") != TOKEN: return self.send_error(403)
        log = []
        try:
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            name, prompt = req["name"].strip(), req["prompt"].strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,60}", name): raise ValueError("Name: letters, numbers, - or _ only")
            action = self.path[1:]
            if action in ("build", "image"):
                if not prompt: raise ValueError("Type a prompt first.")
                {"build": build, "image": image}[action](name, prompt, log)
            elif action == "video": video(name, prompt, log)
            elif action == "push": push(name, log)
            elif action == "publish": publish(name, log)
        except Exception as e:
            log.append(f"Error: {e}")
        self.reply(json.dumps({"log": log}).encode(), "application/json")

if __name__ == "__main__":
    PROJECTS.mkdir(exist_ok=True)
    print(f"Open http://localhost:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), partial(Handler, directory=str(PROJECTS))).serve_forever()
