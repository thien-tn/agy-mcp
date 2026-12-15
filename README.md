# agy-mcp

MCP đơn giản bọc `agy -p` (Antigravity CLI, headless). Tool: `agy_ask`, `agy_status`.

## Deploy Coolify (Dockerfile)
- Env: `MCP_TOKEN=<chuỗi ngẫu nhiên dài>`
- Persistent storage: `/root/.gemini` và `/workspace`
- Port 8765, gắn domain (HTTPS)

## Đăng nhập agy (1 lần, ngay trong container)
    docker exec -it <container> agy login --no-browser
Mở URL trên máy khác, dán mã. Kiểm tra: `agy login --status`.
Restart container rồi gọi `agy_status` để chắc token còn sống.
Đừng chép file token từ máy khác sang.

## Kết nối từ Claude
URL: `https://<domain>/mcp`, header `Authorization: Bearer <MCP_TOKEN>`.
Connector claude.ai (không gắn được header): `https://<domain>/mcp?key=<MCP_TOKEN>`.

## Lưu ý ToS (Google Antigravity, mục 6)
Chỉ dùng để giao tác vụ trọn gói cho agy, một người dùng.
Không biến thành proxy model, không dùng chung tài khoản.

## Đăng nhập agy bằng trình duyệt
Mở `https://<domain>/admin?key=<MCP_TOKEN>` → "Bắt đầu đăng nhập" → mở link, đăng nhập Google, dán mã → "Gửi mã".
