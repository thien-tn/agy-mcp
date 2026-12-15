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
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_login = {"proc": None, "buf": ""}
_lock = threading.Lock()


def _reader(fd):
    while True:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        txt = ANSI.sub("", data.decode(errors="replace")).replace("\r", "")
        _login["buf"] = (_login["buf"] + txt)[-8000:]


def login_start():
    with _lock:
        old = _login["proc"]
        if old and old.poll() is None:
            try:
                os.killpg(old.pid, signal.SIGTERM)
            except OSError:
                pass
        master, slave = pty.openpty()
        # terminal rất rộng để URL dài không bị ngắt dòng
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 1000, 0, 0))
        _login["buf"] = ""
        _login["proc"] = subprocess.Popen(
            [AGY_BIN, "login", "--no-browser"], stdin=slave, stdout=slave,
            stderr=slave, close_fds=True, start_new_session=True,
        )
        os.close(slave)
        _login["fd"] = master
        threading.Thread(target=_reader, args=(master,), daemon=True).start()


def login_code(code):
    fd = _login.get("fd")
    proc = _login["proc"]
    if not fd or not proc or proc.poll() is not None:
        return False
    os.write(fd, (code.strip() + "\n").encode())
    return True


def login_state():
    proc = _login["proc"]
    buf = _login["buf"]
    m = re.search(r"https?://\S+", buf)
    try:
        st = _run([AGY_BIN, "login", "--status"], None, 30)
        logged_in = st.returncode == 0
    except Exception:
        logged_in = False
    return {
        "running": bool(proc and proc.poll() is None),
        "url": m.group(0) if m else "",
        "output": buf[-2000:],
        "logged_in": logged_in,
    }


ADMIN_HTML = """<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>agy login</title>
<style>body{font:16px system-ui;max-width:640px;margin:2rem auto;padding:0 1rem}
button,input{font:inherit;padding:.6rem .9rem;margin:.3rem 0}input{width:100%;box-sizing:border-box}
pre{background:#111;color:#ddd;padding:.8rem;overflow:auto;white-space:pre-wrap;word-break:break-all}
.ok{color:#0a0}.no{color:#c00}</style>
<h2>Đăng nhập Antigravity (agy)</h2>
<p>Trạng thái: <b id=st>...</b></p>
<button id=start>1. Bắt đầu đăng nhập</button>
<p id=linkbox style="display:none">2. Mở link, đăng nhập Google, copy mã: <br><a id=link target=_blank rel=noopener></a></p>
<div id=codebox style="display:none">3. Dán mã xác thực:
<input id=code autocomplete=off><button id=send>Gửi mã</button></div>
<p>Log:</p><pre id=out></pre>
<script>
const k=new URLSearchParams(location.search).get('key')||'';
const q='?key='+encodeURIComponent(k);
const $=id=>document.getElementById(id);
async function api(path,body){const r=await fetch(path+q,body!==undefined?{method:'POST',body}:{});if(!r.ok)throw new Error(path+' → HTTP '+r.status);return r.json();}
async function refresh(){
  const s=await api('/admin/state');
  $('st').innerHTML=s.logged_in?'<span class=ok>ĐÃ đăng nhập</span>':'<span class=no>CHƯA đăng nhập</span>';
  $('out').textContent=s.output||'';
  if(s.url){$('linkbox').style.display='block';$('link').href=s.url;$('link').textContent=s.url;}
  $('codebox').style.display=(s.running&&s.url)?'block':'none';
}
$('start').onclick=async()=>{try{await api('/admin/start','');}catch(e){$('out').textContent=String(e);return;}setTimeout(refresh,1500);};
$('send').onclick=async()=>{try{await api('/admin/code',$('code').value);}catch(e){$('out').textContent=String(e);return;}$('code').value='';setTimeout(refresh,2000);};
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
    if path == "/admin":
        return await _respond(send, 200, ADMIN_HTML, "text/html")
    if path == "/admin/state":
        return await _respond(send, 200, login_state())
    if path == "/admin/start" and method == "POST":
        login_start()
        return await _respond(send, 200, {"ok": True})
    if path == "/admin/code" and method == "POST":
        code = (await _read_body(receive)).decode()
        return await _respond(send, 200, {"ok": login_code(code)})
    return await _respond(send, 404, {"error": "not found"})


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
