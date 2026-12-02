#!/usr/bin/env bash
# 火柴人跑酷游戏 — 服务器部署脚本（谨慎版）
#
# 用法（在服务器上以 root 运行）：
#   bash deploy.sh                 # 第一次运行：只打印必看文件并停下
#   DEPLOY_REVIEWED=1 bash deploy.sh   # 已仔细读完必看文件、确认无冲突后再运行，正式部署
#
# 本脚本不含任何密码。假定运行环境：包文件已上传到服务器当前目录附近，
# 脚本会自动定位同目录下的 server/ 和 public/。
set -euo pipefail

APP_NAME="ssb-game"
APP_DIR="${SSB_APP_DIR:-/opt/ssb-game}"
APP_PORT="${SSB_PORT:-18080}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "============================================================"
echo "STEP 0（硬性前置）：先读 /root/AI的第一步必看"
echo "============================================================"

MUST_READ="/root/AI的第一步必看"
FOUND=0
if [ -f "$MUST_READ" ]; then
    FOUND=1
    echo "---- $MUST_READ （文件）----"
    cat "$MUST_READ"
elif [ -d "$MUST_READ" ]; then
    FOUND=1
    echo "---- $MUST_READ （目录，逐个打印其中文件）----"
    find "$MUST_READ" -type f | sort | while read -r f; do
        echo ""
        echo "===== $f ====="
        cat "$f"
    done
else
    # 兜底：在 /root 下按名字找
    MATCH="$(find /root -maxdepth 3 -name '*第一步必看*' 2>/dev/null | head -n 5 || true)"
    if [ -n "$MATCH" ]; then
        FOUND=1
        echo "$MATCH" | while read -r f; do
            echo ""
            echo "===== $f ====="
            if [ -f "$f" ]; then cat "$f"; else find "$f" -type f -exec sh -c 'echo "--- $1 ---"; cat "$1"' _ {} \; ; fi
        done
    fi
fi

if [ "$FOUND" -ne 1 ]; then
    echo ""
    echo "!! 没找到 /root/AI的第一步必看（文件或目录都不存在）。"
    echo "!! 按部署计划，未读必看文件之前不得部署。请先确认该文件的位置。"
    exit 1
fi

echo ""
echo "============================================================"
if [ "${DEPLOY_REVIEWED:-0}" != "1" ]; then
    cat <<'MSG'
已停下：请仔细读完上面必看文件的全部内容，重点确认——
  - 指定的技术栈/运行环境、可用端口、部署目录规范
  - 反向代理方式与 /ssb 路径是否已被占用
  - HTTPS 证书方式、禁止事项
若与本包的做法（Python 标准库后端 + SQLite + systemd 服务 ssb-game
+ nginx 把 /ssb 反代到本机 18080）有冲突，先停下与 Parker 确认，
不要直接继续。

确认无冲突后，重新运行：
  DEPLOY_REVIEWED=1 bash deploy.sh
MSG
    exit 1
fi

echo "DEPLOY_REVIEWED=1，已确认读完必看文件，开始部署。"
echo "============================================================"

if [ "$(id -u)" -ne 0 ]; then
    echo "!! 本脚本需要以 root 运行。"
    exit 1
fi

command -v python3 >/dev/null 2>&1 || { echo "!! 服务器上没有 python3，请按必看文件的要求先确认运行环境。"; exit 1; }

echo "[1/4] 创建应用目录：$APP_DIR"
mkdir -p "$APP_DIR/server" "$APP_DIR/public" "$APP_DIR/data"
# 保留已有数据库：data/ 目录只建不覆盖
if [ -f "$APP_DIR/data/ssb.db" ]; then
    cp -a "$APP_DIR/data/ssb.db" "$APP_DIR/data/ssb.db.bak.$(date +%Y%m%d%H%M%S)"
    echo "      已备份现有数据库一份（同目录 .bak.*）"
fi

echo "[2/4] 复制后端与静态文件"
cp -a "$SCRIPT_DIR/server/app.py" "$APP_DIR/server/app.py"
cp -a "$SCRIPT_DIR/server/requirements.txt" "$APP_DIR/server/requirements.txt" 2>/dev/null || true
# public/ 覆盖同步（游戏文件后续更新也走这里）
cp -a "$SCRIPT_DIR/public/." "$APP_DIR/public/"

echo "[3/4] 创建/更新 systemd 服务：$APP_NAME"
cat > "/etc/systemd/system/${APP_NAME}.service" <<EOF
[Unit]
Description=SSB stick-figure runner game backend
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=$APP_DIR/server
Environment=SSB_HOST=127.0.0.1
Environment=SSB_PORT=$APP_PORT
Environment=SSB_BASE_PATH=/ssb
Environment=SSB_DB_PATH=$APP_DIR/data/ssb.db
Environment=SSB_PUBLIC_DIR=$APP_DIR/public
ExecStart=/usr/bin/env python3 $APP_DIR/server/app.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "$APP_NAME"
systemctl restart "$APP_NAME"
sleep 1
systemctl --no-pager --full status "$APP_NAME" || true

echo "[4/4] 本机自检"
if curl -fsS "http://127.0.0.1:${APP_PORT}/ssb/api/leaderboard?limit=1" >/dev/null; then
    echo "      后端 API 本机可达：OK"
else
    echo "      !! 后端 API 本机不可达，请看日志：journalctl -u $APP_NAME -n 100"
fi

cat <<MSG

============================================================
后端部署完成。还差反向代理（按必看文件的规定改，不要盲目照抄）：

1. 打开本包里的 nginx-ssb.conf.snippet（示例片段），
   按服务器现有 nginx/面板配置方式，把 location /ssb/ 块
   加到 yurizyf.xfane.com 的 server 块里（改前先备份原配置）。
2. nginx -t 校验通过后再 reload。
3. 浏览器打开 https://yurizyf.xfane.com/ssb 验证：
   首屏是游戏页 -> 设一个唯一名字 -> 玩一局 -> 提交成绩
   -> 打开排行榜能看到自己。
4. 数据库文件在 $APP_DIR/data/ssb.db，备份就是拷这个文件
   （建议备份前先 systemctl stop $APP_NAME 或用 sqlite3 .backup）。
============================================================
MSG
