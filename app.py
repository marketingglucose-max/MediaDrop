#!/usr/bin/env python3
"""MediaDrop — local, permission-based media downloader."""
import os, sys, json, secrets, re, time, signal, shutil, pathlib, threading, queue, subprocess, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

BASE = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path(os.environ.get("MEDIADROP_DATA", str(pathlib.Path.home()/".local/share/MediaDrop")))
DEST = pathlib.Path(os.environ.get("MEDIADROP_DEST", str(pathlib.Path.home()/"Downloads/MediaDrop")))
HISTORY = DATA/"history.json"
TOKEN = secrets.token_urlsafe(32)
LOCK = threading.RLock()
JOBS, PROCS = {}, {}
Q = queue.Queue()
MAX_JOBS = 100
QUALITY = {"best":2160, "2160":2160,"1440":1440,"1080":1080,"720":720,"480":480,"360":360}
BROWSERS = {"none", "chrome", "firefox", "edge", "safari", "brave"}
HOSTS = {"instagram.com":"Instagram", "tiktok.com":"TikTok", "youtube.com":"YouTube", "youtu.be":"YouTube"}

def platform_for(url):
    if not isinstance(url,str) or len(url)>2048 or any(ord(c)<32 for c in url):
        raise ValueError("Сілтеме жарамсыз.")
    p = urlsplit(url.strip())
    host = (p.hostname or "").lower().rstrip(".")
    if p.scheme != "https" or p.username or p.password or p.port not in (None,443) or not p.path or p.path=="/":
        raise ValueError("Толық HTTPS видео сілтемесін енгізіңіз.")
    for domain, name in HOSTS.items():
        if host == domain or host.endswith("." + domain):
            if name=="Instagram" and not re.match(r"^/(reel|reels|p|tv|stories)/", p.path):
                raise ValueError("Instagram пост, Reels немесе Stories сілтемесін енгізіңіз.")
            if name=="YouTube" and host.endswith("youtube.com") and not re.match(r"^/(watch|shorts/|live/)",p.path):
                raise ValueError("YouTube видео немесе Shorts сілтемесін енгізіңіз.")
            return name
    raise ValueError("Тек Instagram, TikTok және YouTube қолдау көрсетіледі.")

def executable(name):
    candidates=[BASE/"bin"/name, pathlib.Path("/opt/homebrew/bin")/name, pathlib.Path("/usr/local/bin")/name]
    for p in candidates:
        if p.is_file() and os.access(str(p),os.X_OK): return str(p)
    return shutil.which(name)

def tools_status():
    node = executable("node")
    deno = executable("deno")
    ffmpeg=executable("ffmpeg")
    ffprobe=executable("ffprobe")
    return {"engine": bool(executable("yt-dlp")), "ffmpeg":bool(ffmpeg and ffprobe), "js":bool(deno or node),
            "dest":str(DEST)}

def restore():
    DATA.mkdir(parents=True,exist_ok=True)
    DEST.mkdir(parents=True,exist_ok=True)
    try:
        obj=json.loads(HISTORY.read_text())
        for j in obj:
            if j["status"] in ("queued","running"): j.update(status="error", message="Алдыңғы жұмыс тоқтатылды.")
            JOBS[j["id"]]=j
    except (OSError, ValueError, KeyError, TypeError): pass

def save():
    with LOCK:
        temp=HISTORY.with_suffix(".tmp")
        temp.write_text(json.dumps(list(JOBS.values())[-MAX_JOBS:],ensure_ascii=False,indent=2))
        temp.replace(HISTORY)

def update(jid, **values):
    with LOCK:
        JOBS[jid].update(values)
        if values.get("status") in ("done","error","cancelled"): save()

def make_command(j):
    engine=executable("yt-dlp")
    if not engine: raise RuntimeError("Жүктеу модулі орнатылмаған. Setup.command файлын іске қосыңыз.")
    h=QUALITY[j["quality"]]
    ffmp=executable("ffmpeg"); ffpr=executable("ffprobe")
    # Fall back to available combined video/audio if merging is not possible.
    cap = "" if j["quality"] == "best" else f"[height<={h}]"
    fmt=(f"bv*{cap}+ba/b{cap}/b" if ffmp and ffpr else f"b{cap}/b")
    args=[engine,"--ignore-config","--no-playlist","--no-simulate","--newline","--progress",
          "--no-warnings","--socket-timeout","30","--retries","3","--no-overwrites",
          "--restrict-filenames","--trim-filenames","100",
          "-P",str(DEST),"-o",f'{j["platform"]}/%(title)s [%(id)s].%(ext)s',
          "--format",fmt,
          "--print","before_dl:MDTITLE:%(title)j",
          "--print","after_move:MDPATH:%(filepath)j",
          "--progress-template","download:MDPROG:%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s"]
    if ffmp and ffpr: args+=["--ffmpeg-location",str(pathlib.Path(ffmp).parent),"--merge-output-format","mp4"]
    deno=executable("deno"); node=executable("node")
    if deno: args+=["--js-runtimes","deno:"+deno]
    elif node: args+=["--js-runtimes","node:"+node]
    if j["browser"]!="none": args+=["--cookies-from-browser", j["browser"]]
    return args+["--",j["url"]]

def job_worker():
    while True:
        jid=Q.get()
        try:
            with LOCK:
                j=JOBS.get(jid)
                if not j or j["status"]!="queued": continue
                update(jid,status="running",progress=0,message="Видео тексерілуде…")
            args=make_command(j)
            with LOCK:
                if JOBS[jid]["status"]=="cancelled": continue
                p=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding="utf-8",errors="replace",start_new_session=True)
                PROCS[jid]=p
            tail=[]
            for raw in p.stdout:
                line=raw.strip()
                if line.startswith("MDPROG:"):
                    parts=line[7:].split("|")
                    try: pr=float(parts[0].strip().rstrip("%"))
                    except (ValueError,IndexError): pr=0
                    update(jid,progress=max(0,min(pr,100)),message="Жүктелуде…",speed=parts[1].strip() if len(parts)>1 else "",eta=parts[2].strip() if len(parts)>2 else "")
                elif line.startswith("MDTITLE:"):
                    try: update(jid,title=json.loads(line[8:]))
                    except ValueError: pass
                elif line.startswith("MDPATH:"):
                    try:
                        path=pathlib.Path(json.loads(line[7:])).resolve()
                        if path.is_relative_to(DEST.resolve()) and path.is_file(): update(jid,file=str(path),size=path.stat().st_size)
                    except (ValueError,TypeError,OSError): pass
                elif line: tail=(tail+[line])[-8:]
            code=p.wait()
            with LOCK:
                PROCS.pop(jid,None)
                if JOBS[jid]["status"]=="cancelled": continue
                if code==0: update(jid,status="done",progress=100,message="Сақталды",speed="",eta="")
                else: update(jid,status="error",message="Жүктеу сәтсіз аяқталды.",detail="\n".join(tail)[-2000:],speed="",eta="")
        except Exception as e:
            with LOCK:
                if jid in JOBS and JOBS[jid]["status"]!="cancelled": update(jid,status="error",message=str(e),speed="",eta="")
        finally:
            Q.task_done()

def enqueue(payload):
    if payload.get("authorized") is not True: raise ValueError("Жүктеуге құқығыңыз бар екенін растаңыз.")
    urls=payload.get("urls")
    quality=payload.get("quality","1080")
    browser=payload.get("browser","none")
    if quality not in QUALITY or browser not in BROWSERS or not isinstance(urls,list) or not 1<=len(urls)<=15:
        raise ValueError("1–15 сілтеме мен сапаны таңдаңыз.")
    validated=[(u.strip(), platform_for(u)) for u in urls]
    if not executable("yt-dlp"): raise ValueError("Алдымен Setup.command файлын іске қосыңыз.")
    with LOCK:
        if sum(j["status"] in ("queued","running") for j in JOBS.values())+len(validated)>30: raise ValueError("Кезек толды.")
        created=[]
        for u, platform in validated:
            jid=secrets.token_hex(8)
            JOBS[jid]={"id":jid,"url":u,"platform":platform,"quality":quality,"browser":browser,"status":"queued","progress":0,"title":"","message":"Кезекте","created":int(time.time()),"speed":"","eta":"","file":"","size":0}
            created.append(jid)
        # Keep active jobs and up to 100 total history items.
        for k in list(JOBS):
            if len(JOBS)<=MAX_JOBS: break
            if JOBS[k]["status"] not in ("queued","running"): JOBS.pop(k)
        save()
        for jid in created: Q.put(jid)
    return created

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def reply(self,obj,status=200):
        data=json.dumps(obj,ensure_ascii=False).encode()
        self.send_response(status); self.send_header("Content-Type","application/json; charset=utf-8"); self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        if self.path=="/":
            data=(BASE/"index.html").read_text().replace("__LOCAL_API_TOKEN__",TOKEN).encode()
            self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(data))); self.send_header("X-Frame-Options","DENY"); self.end_headers(); self.wfile.write(data)
        elif self.path=="/api/state" and self.headers.get("X-MediaDrop") == TOKEN:
            with LOCK: self.reply({"jobs":list(reversed(list(JOBS.values()))),"tools":tools_status()})
        else: self.reply({"error":"Not found"},404)
    def do_POST(self):
        if self.headers.get("X-MediaDrop")!=TOKEN: return self.reply({"error":"Forbidden"},403)
        try:
            n=int(self.headers.get("Content-Length","0"))
            if n<0 or n>50000: raise ValueError("Сұраныс тым үлкен.")
            body=json.loads(self.rfile.read(n) or b"{}")
            if self.path=="/api/queue": self.reply({"ids":enqueue(body)})
            elif self.path=="/api/cancel":
                jid=body.get("id")
                with LOCK:
                    j=JOBS.get(jid)
                    if not j or j["status"] not in ("queued","running"): raise ValueError("Белсенді жүктеу табылмады.")
                    update(jid,status="cancelled",message="Тоқтатылды",speed="",eta="")
                    p=PROCS.get(jid)
                    if p and p.poll() is None:
                        try: os.killpg(p.pid,signal.SIGTERM)
                        except ProcessLookupError: pass
                self.reply({"ok":True})
            elif self.path=="/api/folder":
                subprocess.Popen(["/usr/bin/open",str(DEST)]); self.reply({"ok":True})
            elif self.path=="/api/reveal":
                with LOCK: f=JOBS.get(body.get("id"),{}).get("file")
                if not f: raise ValueError("Файл табылмады.")
                p=pathlib.Path(f).resolve()
                if not p.is_relative_to(DEST.resolve()) or not p.is_file(): raise ValueError("Файл табылмады.")
                subprocess.Popen(["/usr/bin/open","-R",str(p)]); self.reply({"ok":True})
            elif self.path=="/api/clear":
                with LOCK:
                    for k in list(JOBS):
                        if JOBS[k]["status"] not in ("queued","running"): JOBS.pop(k)
                    save()
                self.reply({"ok":True})
            else: self.reply({"error":"Not found"},404)
        except (ValueError,TypeError,OSError,KeyError) as e: self.reply({"error":str(e)},400)
        except Exception: self.reply({"error":"Ішкі қате."},500)

if __name__=="__main__":
    restore()
    threading.Thread(target=job_worker,daemon=True).start()
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    url=f"http://127.0.0.1:{server.server_port}"
    print(url,flush=True)
    if "--no-browser" not in sys.argv: webbrowser.open(url)
    try: server.serve_forever()
    except KeyboardInterrupt:
        with LOCK:
            for p in PROCS.values():
                try: os.killpg(p.pid,signal.SIGTERM)
                except ProcessLookupError: pass
        server.server_close()
