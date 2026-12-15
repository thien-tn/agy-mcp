"""MCP đơn giản bọc `agy -p` (Antigravity CLI, headless).

Tool: agy_ask(prompt, model?, effort?, cwd?, timeout_sec?)
Transport: streamable-http (mặc định, cần MCP_TOKEN) hoặc stdio (MCP_TRANSPORT=stdio).
"""
import hmac
import json
import os
import subprocess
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
