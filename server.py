"""MCP đơn giản bọc `agy -p` (Antigravity CLI, headless).

Tool: agy_ask(prompt, model?, effort?, cwd?, timeout_sec?)
Transport: streamable-http (mặc định, cần MCP_TOKEN) hoặc stdio (MCP_TRANSPORT=stdio).
"""
import fcntl
import hmac
import json
import os
import pty
import re
import signal
import struct
import subprocess
import termios
import threading
from urllib.parse import parse_qs

from mcp.server.fastmcp import FastMCP

AGY_BIN = os.environ.get("AGY_BIN", "agy")
WORKDIR = os.environ.get("AGY_WORKDIR", "/workspace")
DEFAULT_TIMEOUT = int(os.environ.get("AGY_TIMEOUT", "600"))
TOKEN = os.environ.get("MCP_TOKEN", "")
TRANSPORT = os.environ.get("MCP_TRANSPORT", "streamable-http")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8765"))

mcp = FastMCP("agy-mcp", host=HOST, port=PORT)


def _run(args, cwd, timeout):
    # stdin=DEVNULL: tránh agy -p treo khi chờ stdin (lỗi đã biết)
    return subprocess.run(
        args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=timeout,
    )


@mcp.tool()
def agy_ask(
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
    try:
        r = _run(args, workdir, timeout + 30)
    except FileNotFoundError:
        return f"ERROR: không tìm thấy '{AGY_BIN}' (cài agy hoặc đặt AGY_BIN)"
    except subprocess.TimeoutExpired:
        return f"ERROR: quá thời gian {timeout}s"

    out = r.stdout.strip()
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        # exit 0 hay không, trả thô để dễ debug (stderr thường chứa lỗi đăng nhập/quyền)
        return f"exit={r.returncode}\nSTDOUT:\n{out}\nSTDERR:\n{r.stderr.strip()}"

    # soft-deny quyền vẫn exit 0 -> luôn kiểm tra status
    status = data.get("status", "?")
    if status != "SUCCESS":
        return f"status={status} exit={r.returncode}\nerror={data.get('error')}\nSTDERR:\n{r.stderr.strip()}"
    return data.get("response", "")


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
import secrets
import time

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
        return await _respond(send, 200, ADMIN_HTML, "text/html")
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
