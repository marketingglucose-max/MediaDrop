#!/usr/bin/env python3
"""MediaDrop — local, permission-based media downloader."""
import os, sys, json, secrets, hmac, hashlib, re, time, signal, shutil, pathlib, threading, queue, subprocess, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, quote

BASE = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path(os.environ.get("MEDIADROP_DATA", str(pathlib.Path.home()/".local/share/MediaDrop")))
DEST = pathlib.Path(os.environ.get("MEDIADROP_DEST", str(pathlib.Path.home()/"Downloads/MediaDrop")))
HISTORY = DATA/"history.json"
TOKEN = secrets.token_urlsafe(32)
# Online mode: MEDIADROP_PASSWORD = one shared login; MEDIADROP_PUBLIC=1 = no login,
# every visitor sees only their own jobs. With neither, the app stays local.
PASSWORD = os.environ.get("MEDIADROP_PASSWORD", "")
PUBLIC = os.environ.get("MEDIADROP_PUBLIC") == "1" and not PASSWORD
ONLINE = PUBLIC or bool(PASSWORD)
MAX_ACTIVE_PER_VISITOR = 3
JOB_TIMEOUT = 15*60
KEEP_HOURS = float(os.environ.get("MEDIADROP_KEEP_HOURS", "24"))
SESSION_DAYS = 30
SESSION_KEY = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), b"mediadrop-session", 200000)
LOGIN_FAILS = []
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

def sign_session(expires):
    return f"{expires}.{hmac.new(SESSION_KEY, str(expires).encode(), hashlib.sha256).hexdigest()}"

def valid_session(value):
    try: expires=int(value.split(".",1)[0])
    except ValueError: return False
    return expires>time.time() and hmac.compare_digest(value.encode(), sign_session(expires).encode())

def check_password(given):
    """True/False, or None when there were too many recent failures."""
    now=time.time()
    with LOCK:
        LOGIN_FAILS[:]=[t for t in LOGIN_FAILS if now-t<600]
        if len(LOGIN_FAILS)>=10: return None
        if hmac.compare_digest(str(given).encode(), PASSWORD.encode()): return True
        LOGIN_FAILS.append(now)
        return False

def saved_file(j):
    """The job's file, only if it really is inside the download folder."""
    if not j or not j.get("file"): return None
    p=pathlib.Path(j["file"]).resolve()
    return p if p.is_relative_to(DEST.resolve()) and p.is_file() else None

def drop_job(jid):
    """Forget a job. Online, its folder on the server goes too; local files are kept."""
    if JOBS.pop(jid,None) and ONLINE: shutil.rmtree(DEST/jid,ignore_errors=True)

def cleaner():
    while True:
        with LOCK:
            old=[k for k,j in JOBS.items() if j["status"] not in ("queued","running") and time.time()-j["created"]>KEEP_HOURS*3600]
            for k in old:
                try: drop_job(k)
                except OSError: pass
            if old: save()
        time.sleep(600)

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
    # "res" is the smaller side, so vertical 1080x1920 counts as 1080p.
    any_fmt="bv*+ba/b" if ffmp and ffpr else "b"
    fmt=any_fmt
    if wants_h264(j):
        # H.264 + AAC opens everywhere; VP9/AV1 does not open in QuickTime or on iPhone.
        # Instagram's ready-made H.264 files come with an unknown codec, hence the last choice.
        fmt=("bv*[vcodec^=avc1]+ba[acodec^=mp4a]/" if ffmp and ffpr else "")+\
            "b[vcodec~='^(avc1|h264)']/b[ext=mp4][vcodec!~=?'^(vp|av0|h265|hev|hvc)']/"+any_fmt
    args=[engine,"--ignore-config","--no-playlist","--no-simulate","--newline","--progress",
          "--no-warnings","--socket-timeout","30","--retries","3","--no-overwrites",
          "--restrict-filenames","--trim-filenames","100",
          "-P",str(DEST),"-o",f'{j["id"] if ONLINE else j["platform"]}/%(title)s [%(id)s].%(ext)s',
          "--format",fmt,"--format-sort",f"res:{h}",
          "--print","before_dl:MDTITLE:%(title)j",
          "--print","after_move:MDPATH:%(filepath)j",
          "--progress-template","download:MDPROG:%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s"]
    if ffmp and ffpr: args+=["--ffmpeg-location",str(pathlib.Path(ffmp).parent),"--merge-output-format","mp4"]
    deno=executable("deno"); node=executable("node")
    if deno: args+=["--js-runtimes","deno:"+deno]
    elif node: args+=["--js-runtimes","node:"+node]
    if ONLINE: args+=["--max-filesize","300M" if PUBLIC else "1G"]
    if j["browser"]!="none": args+=["--cookies-from-browser", j["browser"]]
    return args+["--",j["url"]]

def wants_h264(j):
    """Everything except YouTube above 1080p, which has no H.264 version."""
    return j["platform"]!="YouTube" or j["quality"] not in ("best","2160","1440")

def make_playable(jid):
    """Convert the saved video to H.264/AAC if it is something else. Returns the final message."""
    with LOCK: j=dict(JOBS[jid])
    path=saved_file(j); ffmp=executable("ffmpeg"); ffpr=executable("ffprobe")
    if not path or not ffmp or not ffpr: return "Сақталды"
    try:
        info=subprocess.run([ffpr,"-v","error","-show_entries","stream=codec_type,codec_name,pix_fmt:stream_disposition=attached_pic","-of","json",str(path)],capture_output=True,text=True,timeout=120)
        streams=json.loads(info.stdout).get("streams",[])
    except (ValueError,OSError,subprocess.TimeoutExpired): streams=[]
    if not streams: return "Сақталды"
    video=next((x for x in streams if x.get("codec_type")=="video" and not x.get("disposition",{}).get("attached_pic")),None)
    audio=next((x for x in streams if x.get("codec_type")=="audio"),None)
    if not video: return "Тек дыбыс сақталды: бұл сілтемеде видео жоқ"
    v_ok=video.get("codec_name")=="h264" and video.get("pix_fmt") in ("yuv420p","yuvj420p")
    a_ok=not audio or audio.get("codec_name") in ("aac","mp3")
    if not wants_h264(j) or (v_ok and a_ok and path.suffix==".mp4"): return "Сақталды"
    temp=path.with_name(path.stem+".h264.tmp.mp4"); final=path.with_suffix(".mp4")
    args=[ffmp,"-nostdin","-v","error","-y","-i",str(path),"-map","0:v:0","-map","0:a:0?"]
    args+=["-c:v","copy"] if v_ok else ["-c:v","libx264","-preset","veryfast","-crf","22","-pix_fmt","yuv420p","-vf","scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    args+=["-c:a","copy"] if a_ok else ["-c:a","aac","-b:a","160k"]
    with LOCK:
        if JOBS[jid]["status"]=="cancelled": return ""
        update(jid,message="Барлық құрылғыда ашылатын форматқа ауыстырылуда…",speed="",eta="")
        p=subprocess.Popen(args+["-movflags","+faststart",str(temp)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        PROCS[jid]=p
    try: code=p.wait(timeout=JOB_TIMEOUT)
    except subprocess.TimeoutExpired: kill_group(p); p.wait(); code=1
    if code or not temp.is_file():
        temp.unlink(missing_ok=True)
        return "Сақталды, бірақ форматы ауыспады: ашылмаса, VLC қолданыңыз"
    temp.replace(final)
    if final!=path: path.unlink(missing_ok=True)
    update(jid,file=str(final),size=final.stat().st_size)
    return "Сақталды"

def error_message(lines):
    text="\n".join(lines)
    if "not a bot" in text:
        return "YouTube бұл серверге видео бермейді. YouTube үшін Mac нұсқасын қолданыңыз." if ONLINE else "YouTube аккаунтпен кіруді сұрап тұр. «Аккаунт арқылы кіру» бөлімінен браузерді таңдаңыз."
    return "Жүктеу сәтсіз аяқталды."

def kill_group(p):
    if p.poll() is None:
        try: os.killpg(p.pid,signal.SIGTERM)
        except ProcessLookupError: pass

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
            if ONLINE:
                timer=threading.Timer(JOB_TIMEOUT,kill_group,(p,)); timer.daemon=True; timer.start()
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
            if ONLINE: timer.cancel()
            message=make_playable(jid) if code==0 else ""
            with LOCK:
                PROCS.pop(jid,None)
                if JOBS[jid]["status"]=="cancelled": continue
                if code==0 and ONLINE and not saved_file(JOBS[jid]): update(jid,status="error",message="Файл сақталмады (тым үлкен болуы мүмкін).",detail="\n".join(tail)[-2000:],speed="",eta="")
                elif code==0: update(jid,status="done",progress=100,message=message,speed="",eta="")
                else: update(jid,status="error",message=error_message(tail),detail="\n".join(tail)[-2000:],speed="",eta="")
        except Exception as e:
            with LOCK:
                if jid in JOBS and JOBS[jid]["status"]!="cancelled": update(jid,status="error",message=str(e),speed="",eta="")
        finally:
            Q.task_done()

def enqueue(payload, owner=""):
    if payload.get("authorized") is not True: raise ValueError("Жүктеуге құқығыңыз бар екенін растаңыз.")
    urls=payload.get("urls")
    quality=payload.get("quality","1080")
    browser="none" if ONLINE else payload.get("browser","none")
    if quality not in QUALITY or browser not in BROWSERS or not isinstance(urls,list) or not 1<=len(urls)<=15:
        raise ValueError("1–15 сілтеме мен сапаны таңдаңыз.")
    validated=[(u.strip(), platform_for(u)) for u in urls]
    if not executable("yt-dlp"): raise ValueError("Алдымен Setup.command файлын іске қосыңыз.")
    with LOCK:
        if PUBLIC and sum(j["status"] in ("queued","running") and j.get("owner")==owner for j in JOBS.values())+len(validated)>MAX_ACTIVE_PER_VISITOR:
            raise ValueError(f"Бір уақытта ең көбі {MAX_ACTIVE_PER_VISITOR} видео жүктеуге болады.")
        if sum(j["status"] in ("queued","running") for j in JOBS.values())+len(validated)>30: raise ValueError("Кезек толды.")
        created=[]
        for u, platform in validated:
            jid=secrets.token_hex(8)
            JOBS[jid]={"id":jid,"owner":owner,"url":u,"platform":platform,"quality":quality,"browser":browser,"status":"queued","progress":0,"title":"","message":"Кезекте","created":int(time.time()),"speed":"","eta":"","file":"","size":0}
            created.append(jid)
        # Keep active jobs and up to 100 total history items.
        for k in list(JOBS):
            if len(JOBS)<=MAX_JOBS: break
            if JOBS[k]["status"] not in ("queued","running"): drop_job(k)
        save()
        for jid in created: Q.put(jid)
    return created

class Handler(BaseHTTPRequestHandler):
    timeout = 120
    def log_message(self,*args): pass
    def signed_in(self):
        if not PASSWORD: return True
        for part in self.headers.get("Cookie","").split(";"):
            k,_,v=part.strip().partition("=")
            if k=="mediadrop" and valid_session(v): return True
        return False
    def visitor(self):
        """Random per-browser id in public mode; shared ("") otherwise."""
        if PUBLIC:
            for part in self.headers.get("Cookie","").split(";"):
                k,_,v=part.strip().partition("=")
                if k=="visitor" and re.fullmatch(r"[0-9a-f]{32}",v): return v
        return ""
    def mine(self,j):
        return bool(j) and (not PUBLIC or (self.visitor()!="" and hmac.compare_digest(j.get("owner",""),self.visitor())))
    def secure(self):
        return "; Secure" if self.headers.get("X-Forwarded-Proto","").startswith("https") else ""
    def page(self,name):
        data=(BASE/name).read_text(encoding="utf-8").replace("__LOCAL_API_TOKEN__",TOKEN).replace("__ONLINE__","1" if ONLINE else "").encode()
        self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(data))); self.send_header("X-Frame-Options","DENY")
        if PUBLIC and not self.visitor(): self.send_header("Set-Cookie",f"visitor={secrets.token_hex(16)}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax{self.secure()}")
        self.end_headers(); self.wfile.write(data)
    def send_file(self,jid):
        with LOCK: p=saved_file(JOBS.get(jid)) if self.mine(JOBS.get(jid)) else None
        if not p: return self.reply({"error":"Файл табылмады немесе мерзімі өтті."},404)
        with p.open("rb") as f:
            self.send_response(200); self.send_header("Content-Type","video/mp4" if p.suffix==".mp4" else "application/octet-stream")
            self.send_header("Content-Length",str(os.fstat(f.fileno()).st_size)); self.send_header("Cache-Control","private, no-store"); self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Content-Disposition","attachment; filename*=UTF-8''"+quote(p.name,safe="")); self.end_headers()
            try: shutil.copyfileobj(f,self.wfile,256*1024)
            except OSError: self.close_connection=True
    def login(self):
        n=int(self.headers.get("Content-Length","0"))
        if n<0 or n>2000: raise ValueError("Сұраныс тым үлкен.")
        body=json.loads(self.rfile.read(n) or b"{}")
        ok=check_password(body.get("password","") if isinstance(body,dict) else "")
        if ok is None: return self.reply({"error":"Қате әрекет тым көп. 10 минуттан кейін қайталаңыз."},429)
        if not ok: return self.reply({"error":"Құпиясөз қате."},401)
        age=SESSION_DAYS*86400
        self.reply({"ok":True},cookie=f"mediadrop={sign_session(int(time.time())+age)}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax{self.secure()}")
    def reply(self,obj,status=200,cookie=None):
        data=json.dumps(obj,ensure_ascii=False).encode()
        self.send_response(status); self.send_header("Content-Type","application/json; charset=utf-8")
        if cookie: self.send_header("Set-Cookie",cookie)
        self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        if self.path=="/healthz": self.reply({"ok":True})
        elif self.path=="/": self.page("index.html" if self.signed_in() else "login.html")
        elif not self.signed_in(): self.reply({"error":"Қайта кіріңіз."},401)
        elif ONLINE and urlsplit(self.path).path=="/api/file": self.send_file(parse_qs(urlsplit(self.path).query).get("id",[""])[0])
        elif self.path=="/api/state" and self.headers.get("X-MediaDrop") == TOKEN:
            with LOCK: self.reply({"jobs":[j for j in reversed(list(JOBS.values())) if self.mine(j)],"tools":tools_status()})
        else: self.reply({"error":"Not found"},404)
    def do_POST(self):
        if PASSWORD and self.path=="/api/login":
            try: return self.login()
            except (ValueError,TypeError): return self.reply({"error":"Сұраныс жарамсыз."},400)
        if not self.signed_in(): return self.reply({"error":"Қайта кіріңіз."},401)
        if self.headers.get("X-MediaDrop")!=TOKEN: return self.reply({"error":"Forbidden"},403)
        try:
            n=int(self.headers.get("Content-Length","0"))
            if n<0 or n>50000: raise ValueError("Сұраныс тым үлкен.")
            body=json.loads(self.rfile.read(n) or b"{}")
            if self.path=="/api/queue":
                if PUBLIC and not self.visitor(): raise ValueError("Браузерде cookies рұқсатын қосып, бетті жаңартыңыз.")
                self.reply({"ids":enqueue(body,self.visitor())})
            elif self.path=="/api/cancel":
                jid=body.get("id")
                with LOCK:
                    j=JOBS.get(jid)
                    if not self.mine(j) or j["status"] not in ("queued","running"): raise ValueError("Белсенді жүктеу табылмады.")
                    update(jid,status="cancelled",message="Тоқтатылды",speed="",eta="")
                    p=PROCS.get(jid)
                    if p and p.poll() is None:
                        try: os.killpg(p.pid,signal.SIGTERM)
                        except ProcessLookupError: pass
                self.reply({"ok":True})
            elif ONLINE and self.path in ("/api/folder","/api/reveal"): self.reply({"error":"Not found"},404)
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
                        if self.mine(JOBS[k]) and JOBS[k]["status"] not in ("queued","running"): drop_job(k)
                    save()
                self.reply({"ok":True})
            else: self.reply({"error":"Not found"},404)
        except (ValueError,TypeError,OSError,KeyError) as e: self.reply({"error":str(e)},400)
        except Exception: self.reply({"error":"Ішкі қате."},500)

if __name__=="__main__":
    if PASSWORD and len(PASSWORD)<10: sys.exit("MEDIADROP_PASSWORD кемінде 10 таңба болуы керек.")
    restore()
    if ONLINE:
        threading.Thread(target=cleaner,daemon=True).start()
        threading.Thread(target=job_worker,daemon=True).start()  # second worker
        def stop(*_): raise KeyboardInterrupt
        signal.signal(signal.SIGTERM,stop)
    threading.Thread(target=job_worker,daemon=True).start()
    server=ThreadingHTTPServer(("0.0.0.0",int(os.environ.get("PORT","8080"))) if ONLINE else ("127.0.0.1",0),Handler)
    url=f"http://127.0.0.1:{server.server_port}"
    print(url,flush=True)
    if not ONLINE and "--no-browser" not in sys.argv: webbrowser.open(url)
    try: server.serve_forever()
    except KeyboardInterrupt:
        with LOCK:
            for p in PROCS.values():
                try: os.killpg(p.pid,signal.SIGTERM)
                except ProcessLookupError: pass
        server.server_close()
