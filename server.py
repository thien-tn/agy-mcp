"""MCP đơn giản bọc `agy -p` (Antigravity CLI, headless).

Tool: agy_ask(prompt, model?, effort?, cwd?, timeout_sec?)
Transport: streamable-http (mặc định, cần MCP_TOKEN) hoặc stdio (MCP_TRANSPORT=stdio).
"""
import fcntl
import base64
import hmac
import json
import os
import pty
import re
import secrets
import signal
import struct
import subprocess
import termios
import threading
import time
from urllib.parse import parse_qs

from mcp.server.fastmcp import FastMCP

AGY_BIN = os.environ.get("AGY_BIN", "agy")
WORKDIR = os.environ.get("AGY_WORKDIR", "/workspace")
DEFAULT_TIMEOUT = int(os.environ.get("AGY_TIMEOUT", "600"))
TOKEN = os.environ.get("MCP_TOKEN", "")
TRANSPORT = os.environ.get("MCP_TRANSPORT", "streamable-http")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8765"))

DATA_DIR = os.path.join(os.path.expanduser("~"), ".gemini", "agy-mcp")
CALL_LOG = os.path.join(DATA_DIR, "calls.jsonl")
_log_lock = threading.Lock()


def _log_call(model, effort, status, dur, usage, prompt):
    # Ghi nhật ký mỗi lần agy_ask (nằm trong volume ~/.gemini nên không mất khi redeploy)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        usage = usage if isinstance(usage, dict) else {}
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "model": model or "(mặc định)", "effort": effort or "",
            "status": status, "duration_s": round(dur, 1),
            "input_tokens": usage.get("input_tokens") or usage.get("prompt_tokens") or 0,
            "output_tokens": usage.get("output_tokens") or usage.get("completion_tokens") or 0,
            "total_tokens": usage.get("total_tokens") or 0,
            "prompt_preview": " ".join(prompt.split())[:80],
        }
        with _log_lock, open(CALL_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


mcp = FastMCP("agy-mcp", host=HOST, port=PORT)


def _run(args, cwd, timeout):
    # stdin=DEVNULL: tránh agy -p treo khi chờ stdin (lỗi đã biết)
    return subprocess.run(
        args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=timeout,
    )


def _ask_impl(
    prompt: str,
    model: str = "",
    effort: str = "",
    cwd: str = "",
    timeout_sec: int = 0,
) -> str:
    """Giao một tác vụ trọn gói cho Antigravity CLI (agy -p) rồi trả kết quả.

    prompt phải tự đủ ngữ cảnh (agy không thấy cuộc trò chuyện hiện tại).
    model/effort để trống = mặc định của agy (effort: low|medium|high|xhigh|max).
    """
    timeout = timeout_sec or DEFAULT_TIMEOUT
    workdir = cwd or WORKDIR
    os.makedirs(workdir, exist_ok=True)
    args = [AGY_BIN, "-p", prompt, "--output-format", "json",
            "--print-timeout", f"{timeout}s"]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    t0 = time.time()
    try:
        r = _run(args, workdir, timeout + 30)
    except FileNotFoundError:
        return f"ERROR: không tìm thấy '{AGY_BIN}' (cài agy hoặc đặt AGY_BIN)"
    except subprocess.TimeoutExpired:
        _log_call(model, effort, "TIMEOUT", time.time() - t0, None, prompt)
        return f"ERROR: quá thời gian {timeout}s"

    out = r.stdout.strip()
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        _log_call(model, effort, "BAD_JSON", time.time() - t0, None, prompt)
        # exit 0 hay không, trả thô để dễ debug (stderr thường chứa lỗi đăng nhập/quyền)
        return f"exit={r.returncode}\nSTDOUT:\n{out}\nSTDERR:\n{r.stderr.strip()}"

    # soft-deny quyền vẫn exit 0 -> luôn kiểm tra status
    status = data.get("status", "?")
    _log_call(model, effort, status, time.time() - t0, data.get("usage"), prompt)
    if status != "SUCCESS":
        return f"status={status} exit={r.returncode}\nerror={data.get('error')}\nSTDERR:\n{r.stderr.strip()}"
    return data.get("response", "")


# ---------------- Job chạy nền cho tác vụ dài (tránh gateway cắt kết nối) ----------------
JOBS_DIR = os.path.join(DATA_DIR, "jobs")
BOOT_ID = secrets.token_hex(4)


def _job_path(jid):
    return os.path.join(JOBS_DIR, f"{re.sub('[^a-f0-9]', '', jid)}.json")


def _job_write(jid, data):
    os.makedirs(JOBS_DIR, exist_ok=True)
    tmp = _job_path(jid) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, _job_path(jid))


def _job_run(jid, meta, args):
    try:
        text = _ask_impl(*args)
        status = "ERROR" if text.startswith(("ERROR:", "status=", "exit=")) else "DONE"
    except Exception as e:  # không để thread chết im lặng
        text, status = f"ERROR: {e}", "ERROR"
    meta.update({"status": status, "finished": time.time(), "result": text})
    _job_write(jid, meta)


@mcp.tool()
def agy_ask(
    prompt: str,
    model: str = "",
    effort: str = "",
    cwd: str = "",
    timeout_sec: int = 0,
) -> str:
    """Giao một tác vụ NGẮN (dưới ~60 giây) cho agy rồi trả kết quả ngay.

    Tác vụ dài (viết code/HTML lớn, nghiên cứu) hãy dùng agy_start + agy_result để khỏi bị ngắt kết nối.
    prompt phải tự đủ ngữ cảnh. model/effort để trống = mặc định (effort: low|medium|high|xhigh|max).
    """
    return _ask_impl(prompt, model, effort, cwd, timeout_sec)


@mcp.tool()
def agy_start(
    prompt: str,
    model: str = "",
    effort: str = "",
    cwd: str = "",
    timeout_sec: int = 900,
) -> str:
    """Bắt đầu tác vụ DÀI chạy nền, trả về job_id ngay. Lấy kết quả bằng agy_result(job_id)."""
    jid = secrets.token_hex(4)
    meta = {"id": jid, "status": "RUNNING", "boot": BOOT_ID, "started": time.time(),
            "model": model or "(mặc định)", "prompt_preview": " ".join(prompt.split())[:80], "result": ""}
    _job_write(jid, meta)
    threading.Thread(target=_job_run, args=(jid, meta, (prompt, model, effort, cwd, timeout_sec)),
                     daemon=True).start()
    return f"job_id={jid}"


@mcp.tool()
def agy_result(job_id: str, offset: int = 0, limit: int = 30000) -> str:
    """Xem trạng thái/kết quả của job: RUNNING | DONE | ERROR | INTERRUPTED. Kết quả dài thì đọc theo offset/limit."""
    try:
        with open(_job_path(job_id), encoding="utf-8") as f:
            job = json.load(f)
    except OSError:
        return "ERROR: không có job này"
    if job["status"] == "RUNNING" and job.get("boot") != BOOT_ID:
        job["status"] = "INTERRUPTED"  # server đã restart khi job đang chạy
    el = int((job.get("finished") or time.time()) - job["started"])
    head = f"status={job['status']} elapsed={el}s model={job['model']}"
    if job["status"] == "RUNNING":
        return head + "\n(đang chạy, gọi lại agy_result sau ít phút)"
    res = job.get("result", "")
    chunk = res[offset:offset + limit]
    more = f"\n[còn tiếp: gọi lại với offset={offset + limit}]" if offset + limit < len(res) else ""
    return f"{head} total_chars={len(res)}\n{chunk}{more}"


@mcp.tool()
def agy_status() -> str:
    """Kiểm tra agy đã cài và đã đăng nhập chưa (agy login --status)."""
    try:
        v = _run([AGY_BIN, "--version"], None, 30)
        s = _run([AGY_BIN, "login", "--status"], None, 30)
    except FileNotFoundError:
        return f"ERROR: không tìm thấy '{AGY_BIN}'"
    except subprocess.TimeoutExpired:
        return "ERROR: timeout"
    logged = "đã đăng nhập" if s.returncode == 0 else "CHƯA đăng nhập (chạy: agy login --no-browser)"
    return f"version: {v.stdout.strip() or v.stderr.strip()}\nlogin: {logged}"


# ---------------- Trang /admin: đăng nhập agy bằng trình duyệt ----------------
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_lock = threading.Lock()
_cur = {"s": None}
_status_cache = {"t": 0.0, "v": False}


class LoginSession:
    """Mỗi lần bấm 'bắt đầu' = 1 phiên riêng (PKCE verifier nằm trong tiến trình agy)."""

    def __init__(self):
        self.sid = secrets.token_hex(4)
        self.buf = ""
        self.proc = None
        self.fd = None

    def running(self):
        return bool(self.proc and self.proc.poll() is None)


def _reader(sess, fd):
    while True:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        txt = ANSI.sub("", data.decode(errors="replace")).replace("\r", "")
        sess.buf = (sess.buf + txt)[-8000:]  # chỉ ghi vào buf của CHÍNH phiên này


def login_start(force=False):
    with _lock:
        cur = _cur["s"]
        if cur and cur.running() and not force:
            return cur.sid  # đang chờ mã: giữ nguyên link, không tạo link mới
        if cur and cur.running():
            try:
                os.killpg(cur.proc.pid, signal.SIGTERM)
            except OSError:
                pass
        sess = LoginSession()
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 1000, 0, 0))
        sess.proc = subprocess.Popen(
            [AGY_BIN, "login", "--no-browser"], stdin=slave, stdout=slave,
            stderr=slave, close_fds=True, start_new_session=True,
        )
        os.close(slave)
        sess.fd = master
        _cur["s"] = sess
        _status_cache["t"] = 0.0
        threading.Thread(target=_reader, args=(sess, master), daemon=True).start()
        return sess.sid


def login_code(code, sid):
    sess = _cur["s"]
    if not sess or not sess.running():
        return "no_session"
    if sid != sess.sid:
        return "stale"  # mã lấy từ link của phiên cũ
    os.write(sess.fd, (code.strip() + "\n").encode())
    return "ok"


def _logged_in():
    # tránh gọi `agy login --status` liên tục khi đang đăng nhập dở
    sess = _cur["s"]
    if sess and sess.running():
        return False
    if time.time() - _status_cache["t"] > 10:
        try:
            _status_cache["v"] = _run([AGY_BIN, "login", "--status"], None, 30).returncode == 0
        except Exception:
            _status_cache["v"] = False
        _status_cache["t"] = time.time()
    return _status_cache["v"]


def login_state():
    sess = _cur["s"]
    buf = sess.buf if sess else ""
    m = re.search(r"https?://\S+", buf)
    return {
        "sid": sess.sid if sess else "",
        "running": bool(sess and sess.running()),
        "url": m.group(0) if m else "",
        "output": buf[-2000:],
        "logged_in": _logged_in(),
    }


# ---------------- Dữ liệu tổng quan cho trang admin ----------------
_cache = {}


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def _jwt_claims(tok):
    try:
        part = tok.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:
        return {}


def _walk_json(obj, found):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "id_token" and isinstance(v, str):
                c = _jwt_claims(v)
                for f in ("email", "name", "picture"):
                    if c.get(f) and not found.get(f):
                        found[f] = c[f]
            elif k in ("email", "active") and isinstance(v, str) and "@" in v and not found.get("email"):
                found["email"] = v
            elif k in ("name", "picture") and isinstance(v, str) and not found.get(k) and k == "picture":
                found[k] = v
            else:
                _walk_json(v, found)
    elif isinstance(obj, list):
        for v in obj[:20]:
            _walk_json(v, found)


def _account_info():
    info = {"email": "", "name": "", "picture": "", "source": "", "status_text": ""}
    try:
        r = _run([AGY_BIN, "login", "--status"], None, 30)
        txt = ANSI.sub("", (r.stdout + "\n" + r.stderr).strip())
        info["status_text"] = txt[:300]
        m = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", txt)
        if m:
            info["email"], info["source"] = m.group(0), "agy login --status"
    except Exception:
        pass
    if not info["email"]:
        root = os.path.join(os.path.expanduser("~"), ".gemini")
        found = {}
        for dp, dns, fns in os.walk(root):
            if dp[len(root):].count(os.sep) >= 3:
                dns[:] = []
            dns[:] = [d for d in dns if d not in ("conversations", "agy-mcp", "brain", "tmp", "history")]
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    if os.path.getsize(fp) > 300_000:
                        continue
                    if not (fn.endswith(".json") or "token" in fn or "account" in fn):
                        continue
                    _walk_json(json.load(open(fp, encoding="utf-8")), found)
                    if found.get("email"):
                        info["source"] = "file:" + fn
                        break
                except Exception:
                    continue
            if found.get("email"):
                break
        info.update({k: v for k, v in found.items() if v})
    return info


def _usage_info():
    try:
        r = _run([AGY_BIN, "usage"], None, 60)
        raw = ANSI.sub("", r.stdout.strip() or r.stderr.strip())
    except Exception as e:
        return {"groups": [], "raw": f"ERROR: {e}"}
    groups = {}
    for line in raw.splitlines():
        parts = [x.strip() for x in line.split("\t")]
        if len(parts) < 3:
            continue
        pct = re.search(r"(\d+(?:\.\d+)?)\s*%", parts[2])
        groups.setdefault(parts[0], []).append({
            "name": parts[1],
            "percent_remaining": float(pct.group(1)) if pct else None,
            "resets_at": parts[3] if len(parts) > 3 and parts[3] else None,
        })
    return {"groups": [{"group": g, "limits": l} for g, l in groups.items()], "raw": raw}


def _models_info():
    try:
        r = _run([AGY_BIN, "models"], None, 60)
        raw = ANSI.sub("", r.stdout.strip())
    except Exception:
        return []
    out = []
    for line in raw.splitlines():
        parts = [x.strip() for x in line.split("\t")]
        if len(parts) < 2 or not parts[0]:
            continue
        slug = parts[0]
        last = slug.rsplit("-", 1)[-1]
        out.append({
            "slug": slug, "label": parts[1],
            "effort": last if last in ("low", "medium", "high", "xhigh") else None,
            "quota_group": "Gemini Models" if slug.startswith("gemini") else "Claude and GPT models",
        })
    return out


def _read_calls(limit=2000):
    try:
        with open(CALL_LOG, encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return []
    recs = []
    for ln in lines:
        try:
            recs.append(json.loads(ln))
        except Exception:
            pass
    return recs


def overview():
    models = _cached("models", 300, _models_info)
    calls = _read_calls()
    per = {}
    for c in calls:
        d = per.setdefault(c["model"], {"calls": 0, "errors": 0, "input_tokens": 0, "output_tokens": 0, "last_used": ""})
        d["calls"] += 1
        d["errors"] += 0 if c.get("status") == "SUCCESS" else 1
        d["input_tokens"] += c.get("input_tokens") or 0
        d["output_tokens"] += c.get("output_tokens") or 0
        d["last_used"] = c.get("ts", "")
    for m in models:
        m.update(per.get(m["slug"], {"calls": 0, "errors": 0, "input_tokens": 0, "output_tokens": 0, "last_used": ""}))
    try:
        ver = _cached("ver", 600, lambda: (_run([AGY_BIN, "--version"], None, 30).stdout.strip()))
    except Exception:
        ver = "?"
    ok = sum(1 for c in calls if c.get("status") == "SUCCESS")
    return {
        "now": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "version": ver, "workdir": WORKDIR,
        "logged_in": _logged_in(),
        "account": _cached("account", 60, _account_info),
        "usage": _cached("usage", 30, _usage_info),
        "models": models,
        "other_models_used": [{"slug": k, **v} for k, v in per.items() if k not in {m["slug"] for m in models}],
        "totals": {
            "calls": len(calls), "ok": ok, "errors": len(calls) - ok,
            "input_tokens": sum(c.get("input_tokens") or 0 for c in calls),
            "output_tokens": sum(c.get("output_tokens") or 0 for c in calls),
        },
        "recent_calls": list(reversed(calls[-20:])),
        "usage_note": "agy usage chỉ cho quota theo NHÓM (Gemini / Claude+GPT); số liệu theo từng model chỉ gồm các lần gọi qua MCP này.",
    }


ADMIN_HTML = """<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>agy login</title>
<style>body{font:16px system-ui;max-width:640px;margin:2rem auto;padding:0 1rem}
button,input{font:inherit;padding:.6rem .9rem;margin:.3rem 0}input{width:100%;box-sizing:border-box}
pre{background:#111;color:#ddd;padding:.8rem;overflow:auto;white-space:pre-wrap;word-break:break-all;max-height:14rem}
.ok{color:#0a0}.no{color:#c00}.warn{background:#fff3cd;padding:.5rem;border-radius:6px}</style>
<h2>Đăng nhập Antigravity (agy)</h2>
<p>Trạng thái: <b id=st>...</b> · Phiên: <code id=sid>-</code></p>
<button id=start>1. Bắt đầu đăng nhập</button>
<button id=redo style="display:none">Làm lại (tạo link mới)</button>
<p id=linkbox style="display:none">2. Mở <b>link này</b>, đăng nhập Google, copy mã: <br><a id=link target=_blank rel=noopener></a></p>
<div id=codebox style="display:none">3. Dán mã xác thực:
<input id=code autocomplete=off><button id=send>Gửi mã</button>
<p class=warn>Chỉ dùng mã lấy từ link ở trên (phiên <b id=sid2></b>). Bấm "Làm lại" sẽ tạo link mới và link cũ hết hiệu lực.</p></div>
<hr>
<button id=usage>Kiểm tra quota</button>
<button id=logout style="color:#c00">Đăng xuất agy</button>
<p id=msg></p>
<p>Log:</p><pre id=out></pre>
<script>
const k=new URLSearchParams(location.search).get('key')||'';
const q='?key='+encodeURIComponent(k);
const $=id=>document.getElementById(id);
let cur='';
async function api(path,extra,body){
  const post=path!=='/admin/state'&&path!=='/admin/usage';
  const r=await fetch(path+q+(extra||''),post?{method:'POST',body:body||''}:{});
  if(!r.ok)throw new Error(path+' -> HTTP '+r.status);return r.json();}
async function refresh(){
  const s=await api('/admin/state');
  cur=s.sid;
  $('st').innerHTML=s.logged_in?'<span class=ok>ĐÃ đăng nhập</span>':(s.running?'đang chờ mã':'<span class=no>CHƯA đăng nhập</span>');
  $('sid').textContent=s.sid||'-';$('sid2').textContent=s.sid||'-';
  $('out').textContent=s.output||'';
  $('start').disabled=s.running;
  $('redo').style.display=s.running?'inline-block':'none';
  const show=s.running&&s.url;
  $('linkbox').style.display=show?'block':'none';
  if(show){$('link').href=s.url;$('link').textContent=s.url;}
  $('codebox').style.display=show?'block':'none';
}
$('start').onclick=async()=>{$('start').disabled=true;try{await api('/admin/start');}catch(e){$('msg').textContent=String(e);return;}setTimeout(refresh,1500);};
$('redo').onclick=async()=>{try{await api('/admin/start','&force=1','');}catch(e){$('msg').textContent=String(e);return;}$('code').value='';$('msg').textContent='Đã tạo link MỚI - hãy mở lại link bên trên.';setTimeout(refresh,1500);};
$('send').onclick=async()=>{
  try{const r=await api('/admin/code','&sid='+encodeURIComponent(cur),$('code').value);
    $('msg').textContent=r.result==='ok'?'Đã gửi mã, đang xác thực...':(r.result==='stale'?'Mã thuộc link CŨ. Mở link hiện tại rồi lấy mã mới.':'Chưa có phiên đăng nhập đang chạy.');
  }catch(e){$('msg').textContent=String(e);return;}
  $('code').value='';setTimeout(refresh,2500);};
$('usage').onclick=async()=>{$('msg').textContent='Đang lấy quota...';try{const r=await api('/admin/usage');$('out').textContent=r.output;$('msg').textContent='Quota (xem khung Log):';}catch(e){$('msg').textContent=String(e);}};
$('logout').onclick=async()=>{if(!confirm('Đăng xuất agy? Claude sẽ không gọi được agy cho đến khi đăng nhập lại.'))return;
  try{const r=await api('/admin/logout');$('msg').textContent='Đã đăng xuất: '+(r.output||'');}catch(e){$('msg').textContent=String(e);return;}setTimeout(refresh,1000);};
refresh();setInterval(refresh,3000);
</script>"""


async def _read_body(receive):
    body = b""
    while True:
        msg = await receive()
        body += msg.get("body", b"")
        if not msg.get("more_body"):
            return body


async def _respond(send, status, body, ctype="application/json"):
    if isinstance(body, (dict, list)):
        body = json.dumps(body)
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", f"{ctype}; charset=utf-8".encode())]})
    await send({"type": "http.response.body", "body": body.encode()})


async def handle_admin(scope, receive, send):
    path, method = scope["path"], scope["method"]
    qs = parse_qs(scope.get("query_string", b"").decode())
    if path == "/admin":
        html = ADMIN_HTML
        fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "admin.html")
        if os.path.exists(fp):
            html = open(fp, encoding="utf-8").read()
        return await _respond(send, 200, html, "text/html")
    if path == "/admin/overview":
        return await _respond(send, 200, overview())
    if path == "/admin/state":
        return await _respond(send, 200, login_state())
    if path == "/admin/start" and method == "POST":
        sid = login_start(force=qs.get("force", [""])[0] == "1")
        return await _respond(send, 200, {"ok": True, "sid": sid})
    if path == "/admin/code" and method == "POST":
        code = (await _read_body(receive)).decode()
        res = login_code(code, qs.get("sid", [""])[0])
        return await _respond(send, 200, {"result": res})
    if path == "/admin/usage":
        try:
            r = _run([AGY_BIN, "usage"], None, 60)
            out = ANSI.sub("", (r.stdout.strip() or r.stderr.strip()) or f"exit={r.returncode}")
        except Exception as e:
            out = f"ERROR: {e}"
        return await _respond(send, 200, {"output": out})
    if path == "/admin/logout" and method == "POST":
        try:
            r = _run([AGY_BIN, "logout"], None, 60)
            out = ANSI.sub("", (r.stdout.strip() or r.stderr.strip()) or f"exit={r.returncode}")
        except Exception as e:
            out = f"ERROR: {e}"
        _status_cache["t"] = 0.0
        return await _respond(send, 200, {"output": out})
    return await _respond(send, 404, {"error": "not found"})


@mcp.tool()
def agy_models() -> str:
    """Liệt kê các model agy đang dùng được (agy models). Dùng slug này cho tham số model của agy_ask."""
    try:
        r = _run([AGY_BIN, "models"], None, 60)
    except FileNotFoundError:
        return f"ERROR: không tìm thấy '{AGY_BIN}'"
    except subprocess.TimeoutExpired:
        return "ERROR: timeout"
    return (r.stdout.strip() or r.stderr.strip()) or f"exit={r.returncode}"


@mcp.tool()
def agy_usage() -> str:
    """Xem quota/mức dùng còn lại của tài khoản agy (agy usage)."""
    try:
        r = _run([AGY_BIN, "usage"], None, 60)
    except FileNotFoundError:
        return f"ERROR: không tìm thấy '{AGY_BIN}'"
    except subprocess.TimeoutExpired:
        return "ERROR: timeout"
    return (r.stdout.strip() or r.stderr.strip()) or f"exit={r.returncode}"


# ---- MCP prompts: hiện như lệnh "/" trong Claude ----
@mcp.prompt(name="agy_ask", description="Hỏi nhanh agy (chọn model/effort)")
def p_ask(prompt: str, model: str = "gemini-4-neon-high") -> str:
    return (f"Gọi tool agy_ask với model=\"{model}\" và prompt sau, "
            f"rồi trả nguyên kết quả cho tôi:\n\n{prompt}")


@mcp.prompt(name="agy_job", description="Giao việc dài cho agy chạy nền, tự lấy kết quả")
def p_job(prompt: str, model: str = "gemini-4-neon-high") -> str:
    return (f"Gọi agy_start với model=\"{model}\" và prompt sau, lấy job_id, "
            f"rồi gọi agy_result định kỳ cho đến khi DONE (đọc hết các trang), "
            f"sau đó trình bày kết quả:\n\n{prompt}")


@mcp.prompt(name="agy_review", description="Nhờ agy review code hoặc văn bản")
def p_review(content: str, focus: str = "lỗi, bảo mật, cải thiện") -> str:
    return (f"Gọi agy_start (model=\"gemini-4-neon-high\") nhờ agy review nội dung dưới đây, "
            f"tập trung vào: {focus}. Lấy kết quả bằng agy_result rồi tóm tắt cho tôi:\n\n{content}")


@mcp.prompt(name="agy_design", description="Nhờ agy thiết kế UI (trả về HTML)")
def p_design(brief: str) -> str:
    return (f"Gọi agy_start (model=\"gemini-4-neon-high\") nhờ agy thiết kế giao diện "
            f"một file HTML (CSS/JS inline, mobile-first) theo yêu cầu sau, "
            f"rồi lấy kết quả bằng agy_result:\n\n{brief}")


@mcp.prompt(name="agy_usage", description="Xem quota và tài khoản agy đang đăng nhập")
def p_usage() -> str:
    return "Gọi agy_status và agy_usage, rồi tóm tắt: tài khoản, quota từng nhóm, thời điểm reset."


def _asgi_with_auth():
    app = mcp.streamable_http_app()

    async def guarded(scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/health":
            hdrs = dict(scope["headers"])
            bearer = hdrs.get(b"authorization", b"").decode()
            key = parse_qs(scope.get("query_string", b"").decode()).get("key", [""])[0]
            ok = hmac.compare_digest(bearer, f"Bearer {TOKEN}") or hmac.compare_digest(key, TOKEN)
            if not ok:
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        if scope["type"] == "http" and scope["path"].startswith("/admin"):
            await handle_admin(scope, receive, send)
            return
        if scope["type"] == "http" and scope["path"] == "/health":
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"ok"})
            return
        await app(scope, receive, send)

    return guarded


if __name__ == "__main__":
    if TRANSPORT == "stdio":
        mcp.run("stdio")
    else:
        if not TOKEN:
            raise SystemExit("Đặt MCP_TOKEN (chuỗi bí mật dài) trước khi chạy HTTP")
        import uvicorn
        uvicorn.run(_asgi_with_auth(), host=HOST, port=PORT)
