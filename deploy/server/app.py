#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
火柴人跑酷游戏后端（纯 Python 3 标准库，无第三方依赖）。

功能：
- 在子路径（默认 /ssb）下托管 public/ 里的静态文件（游戏本体）。
- 实现部署计划里的最小 API：
    GET  /ssb/api/name-available?name=xxx   查名字可用性
    POST /ssb/api/register                  注册名字，返回一次性令牌（服务器只存哈希）
    POST /ssb/api/rename                    改名（必须带本设备令牌）
    POST /ssb/api/scores                    提交成绩（必须带已注册名字 + 令牌）
    GET  /ssb/api/leaderboard?limit=50      排行榜
    GET  /ssb/api/best?name=xxx             查某个注册名的历史最佳
- 数据存 SQLite（players + scores 两张表），名字按归一化规则全局唯一。

配置（环境变量）：
    SSB_PORT        监听端口            默认 18080
    SSB_HOST        监听地址            默认 127.0.0.1（由反向代理对外）
    SSB_DB_PATH     SQLite 文件路径     默认 ./ssb.db（相对本文件目录）
    SSB_BASE_PATH   子路径              默认 /ssb
    SSB_PUBLIC_DIR  静态文件目录        默认 ../public（相对本文件目录）

运行：python3 app.py
"""

import hashlib
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

# ---------------------------------------------------------------- 配置

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _env(name, default):
    v = os.environ.get(name)
    return v if v not in (None, "") else default


PORT = int(_env("SSB_PORT", _env("PORT", "18080")))
HOST = _env("SSB_HOST", "127.0.0.1")
BASE_PATH = "/" + _env("SSB_BASE_PATH", "/ssb").strip("/")  # -> "/ssb"
DB_PATH = _env("SSB_DB_PATH", _env("DB_PATH", os.path.join(BASE_DIR, "ssb.db")))
PUBLIC_DIR = os.path.abspath(
    _env("SSB_PUBLIC_DIR", os.path.join(BASE_DIR, "..", "public"))
)

# 成绩合理性上限（上线前可按实际玩法调整）
MAX_SCORE = 1_000_000
MAX_SURVIVAL_SECONDS = 24 * 3600
MAX_COINS = 100_000

# 写接口限流：同一 IP 每 60 秒最多 N 次（注册/改名/提交成绩分别计数）
RATE_LIMIT_PER_MINUTE = 60

# 名字里禁止出现的词（敏感/冒充类，归一化后匹配）
BANNED_WORDS = [
    "管理员", "官方", "客服", "系统", "admin", "administrator",
    "official", "root", "gm", "版主", "站长",
]
# 名字里禁止出现的字符（HTML/脚本相关及控制字符）
FORBIDDEN_CHARS = set('<>&"\'`\\/|^~@#$%*+=?!:;,.，。、；：？！·…—()（）[]{}<>')

# ---------------------------------------------------------------- 数据库

_db_lock = threading.Lock()
_conn = None


def db():
    global _conn
    if _conn is None:
        os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL;")
        _conn.execute("PRAGMA foreign_keys=ON;")
        _conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS players (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                name       TEXT NOT NULL,
                name_norm  TEXT NOT NULL UNIQUE,
                token_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS scores (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                player_id        INTEGER NOT NULL REFERENCES players(id),
                score            INTEGER NOT NULL,
                survival_seconds INTEGER NOT NULL,
                coins            INTEGER NOT NULL,
                created_at       TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_scores_score
                ON scores(score DESC, created_at ASC);
            CREATE INDEX IF NOT EXISTS idx_scores_player
                ON scores(player_id);
            """
        )
        _conn.commit()
    return _conn


def utc_now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------- 名字规则

def normalize_name(name):
    """归一化：NFKC（全角转半角等）-> 去首尾空格 -> 英文转小写。"""
    if not isinstance(name, str):
        return ""
    return unicodedata.normalize("NFKC", name).strip().lower()


def validate_name(raw_name):
    """
    校验名字，返回 (clean_name, name_norm, error_message)。
    error_message 为 None 表示通过。
    """
    if not isinstance(raw_name, str):
        return None, None, "名字格式不正确"
    clean = raw_name.strip()
    norm = normalize_name(raw_name)
    # 长度按归一化前、去空格后的字符数计（汉字按 1 字计）
    if len(clean) < 2 or len(clean) > 12:
        return None, None, "名字长度需为 2–12 个字符"
    if any(ord(c) < 32 or ord(c) == 127 for c in clean):
        return None, None, "名字含有非法字符"
    if any(c in FORBIDDEN_CHARS for c in clean):
        return None, None, "名字含有不允许的字符"
    # 必须至少含一个汉字/字母/数字（禁纯标点、纯符号）
    if not any(c.isalnum() for c in unicodedata.normalize("NFKC", clean)):
        return None, None, "名字不能是纯标点或纯符号"
    for w in BANNED_WORDS:
        if w in norm:
            return None, None, "名字含有不允许的词"
    return clean, norm, None


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def find_player_by_token(token):
    if not isinstance(token, str) or not token:
        return None
    conn = db()
    return conn.execute(
        "SELECT * FROM players WHERE token_hash = ?", (hash_token(token),)
    ).fetchone()


# ---------------------------------------------------------------- 限流

_rate_lock = threading.Lock()
_rate_hits = {}  # (ip, endpoint) -> [timestamps]


def rate_limited(ip, endpoint):
    now = time.time()
    key = (ip, endpoint)
    with _rate_lock:
        hits = [t for t in _rate_hits.get(key, []) if now - t < 60]
        if len(hits) >= RATE_LIMIT_PER_MINUTE:
            _rate_hits[key] = hits
            return True
        hits.append(now)
        _rate_hits[key] = hits
        return False


# ---------------------------------------------------------------- HTTP 处理

class Handler(BaseHTTPRequestHandler):
    server_version = "SSBGame/1.0"
    protocol_version = "HTTP/1.1"

    # ---- 工具 ----
    def log_message(self, fmt, *args):  # 简化日志到 stdout
        print("[%s] %s" % (time.strftime("%H:%M:%S"), fmt % args), flush=True)

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def error_json(self, status, message):
        self.send_json({"ok": False, "error": message}, status=status)

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 64 * 1024:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return None

    def client_ip(self):
        # 反向代理后优先用 X-Forwarded-For 的第一个地址
        xff = self.headers.get("X-Forwarded-For")
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0]

    # ---- 路由 ----
    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        qs = parse_qs(parsed.query)
        if path == BASE_PATH + "/api/name-available":
            return self.api_name_available(qs)
        if path == BASE_PATH + "/api/leaderboard":
            return self.api_leaderboard(qs)
        if path == BASE_PATH + "/api/best":
            return self.api_best(qs)
        if path.startswith(BASE_PATH + "/api/"):
            return self.error_json(404, "接口不存在")
        return self.serve_static(path)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        routes = {
            BASE_PATH + "/api/register": self.api_register,
            BASE_PATH + "/api/rename": self.api_rename,
            BASE_PATH + "/api/scores": self.api_scores,
        }
        fn = routes.get(path)
        if fn is None:
            return self.error_json(404, "接口不存在")
        if rate_limited(self.client_ip(), path):
            return self.error_json(429, "操作太频繁，请稍后再试")
        return fn()

    # ---- 静态文件 ----
    def serve_static(self, path):
        if path in ("/", ""):
            # 根路径跳到子路径（部署在子路径下）
            self.send_response(302)
            self.send_header("Location", BASE_PATH + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        prefix = BASE_PATH + "/"
        if not path.startswith(prefix) and path != BASE_PATH:
            return self.error_json(404, "页面不存在")
        rel = path[len(prefix):] if path.startswith(prefix) else ""
        if rel == "" or rel.endswith("/"):
            rel += "index.html"
        # 防目录穿越：规范化后必须仍在 PUBLIC_DIR 内
        target = os.path.normpath(os.path.join(PUBLIC_DIR, rel))
        if not (target == PUBLIC_DIR or target.startswith(PUBLIC_DIR + os.sep)):
            return self.error_json(403, "禁止访问")
        if not os.path.isfile(target):
            return self.error_json(404, "页面不存在")
        ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
        with open(target, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") or ctype in ("application/javascript", "application/json") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    # ---- API ----
    def api_name_available(self, qs):
        name = (qs.get("name") or [""])[0]
        _clean, norm, err = validate_name(name)
        if err:
            return self.send_json({"ok": True, "available": False, "error": err})
        with _db_lock:
            row = db().execute(
                "SELECT id FROM players WHERE name_norm = ?", (norm,)
            ).fetchone()
        return self.send_json({"ok": True, "available": row is None})

    def api_register(self):
        data = self.read_json_body()
        if not isinstance(data, dict):
            return self.error_json(400, "请求格式不正确")
        clean, norm, err = validate_name(data.get("name"))
        if err:
            return self.error_json(400, err)
        token = secrets.token_urlsafe(32)
        with _db_lock:
            conn = db()
            try:
                cur = conn.execute(
                    "INSERT INTO players (name, name_norm, token_hash, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (clean, norm, hash_token(token), utc_now_iso()),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                return self.error_json(409, "这个名字已经被用了，换一个")
            player_id = cur.lastrowid
        # 令牌原文只在这一次返回，服务器只存哈希
        return self.send_json(
            {"ok": True, "player_id": player_id, "name": clean, "token": token}
        )

    def api_rename(self):
        data = self.read_json_body()
        if not isinstance(data, dict):
            return self.error_json(400, "请求格式不正确")
        with _db_lock:
            player = find_player_by_token(data.get("token"))
            if player is None:
                return self.error_json(403, "令牌无效，无法改名")
            clean, norm, err = validate_name(data.get("name"))
            if err:
                return self.error_json(400, err)
            if norm == player["name_norm"]:
                return self.send_json({"ok": True, "name": player["name"]})
            conn = db()
            try:
                conn.execute(
                    "UPDATE players SET name = ?, name_norm = ? WHERE id = ?",
                    (clean, norm, player["id"]),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                return self.error_json(409, "这个名字已经被用了，换一个")
        return self.send_json({"ok": True, "name": clean})

    def api_scores(self):
        data = self.read_json_body()
        if not isinstance(data, dict):
            return self.error_json(400, "请求格式不正确")
        # 数值校验：必须为非负整数且在合理上限内
        try:
            score = data["score"]
            survival = data["survival_seconds"]
            coins = data["coins"]
        except KeyError:
            return self.error_json(400, "缺少成绩字段")
        for v in (score, survival, coins):
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                return self.error_json(400, "成绩数值不正确")
        if score > MAX_SCORE or survival > MAX_SURVIVAL_SECONDS or coins > MAX_COINS:
            return self.error_json(400, "成绩数值超出合理范围")
        # 大致自洽：分数不应远超存活时长与金币能解释的量级（阈值放宽，避免误拒）
        if score > (survival + 1) * 1000 + coins * 100 + 5000:
            return self.error_json(400, "成绩数值不合理")
        if coins > survival * 20 + 200:
            return self.error_json(400, "成绩数值不合理")
        name_norm = normalize_name(data.get("name"))
        with _db_lock:
            player = find_player_by_token(data.get("token"))
            if player is None or player["name_norm"] != name_norm:
                return self.error_json(403, "名字与令牌不匹配，无法提交成绩")
            conn = db()
            cur = conn.execute(
                "INSERT INTO scores (player_id, score, survival_seconds, coins,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (player["id"], score, survival, coins, utc_now_iso()),
            )
            conn.commit()
            score_id = cur.lastrowid
            # 本条成绩的排名：分数更高、或同分且更早提交的条数 + 1
            rank = conn.execute(
                "SELECT COUNT(*) AS c FROM scores WHERE score > ?"
                " OR (score = ? AND id < ?)",
                (score, score, score_id),
            ).fetchone()["c"] + 1
        return self.send_json({"ok": True, "score_id": score_id, "rank": rank})

    def api_leaderboard(self, qs):
        try:
            limit = int((qs.get("limit") or ["50"])[0])
        except ValueError:
            limit = 50
        limit = max(1, min(limit, 200))
        with _db_lock:
            rows = db().execute(
                "SELECT p.name AS name, s.score AS score,"
                " s.survival_seconds AS survival_seconds, s.coins AS coins,"
                " s.created_at AS created_at"
                " FROM scores s JOIN players p ON p.id = s.player_id"
                " ORDER BY s.score DESC, s.created_at ASC, s.id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        items = [
            {
                "rank": i + 1,
                "name": r["name"],
                "score": r["score"],
                "survival_seconds": r["survival_seconds"],
                "coins": r["coins"],
                "date": r["created_at"],
            }
            for i, r in enumerate(rows)
        ]
        return self.send_json({"ok": True, "items": items})

    def api_best(self, qs):
        name = (qs.get("name") or [""])[0]
        norm = normalize_name(name)
        if not norm:
            return self.error_json(400, "缺少 name 参数")
        with _db_lock:
            conn = db()
            player = conn.execute(
                "SELECT * FROM players WHERE name_norm = ?", (norm,)
            ).fetchone()
            if player is None:
                return self.error_json(404, "这个名字还没有注册")
            best = conn.execute(
                "SELECT * FROM scores WHERE player_id = ?"
                " ORDER BY score DESC, created_at ASC LIMIT 1",
                (player["id"],),
            ).fetchone()
            if best is None:
                return self.send_json(
                    {"ok": True, "name": player["name"], "best": None, "rank": None}
                )
            rank = conn.execute(
                "SELECT COUNT(*) AS c FROM scores WHERE score > ?",
                (best["score"],),
            ).fetchone()["c"] + 1
        return self.send_json(
            {
                "ok": True,
                "name": player["name"],
                "best": {
                    "score": best["score"],
                    "survival_seconds": best["survival_seconds"],
                    "coins": best["coins"],
                    "date": best["created_at"],
                },
                "rank": rank,
            }
        )


def main():
    db()  # 启动即建表
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(
        "SSB game server listening on %s:%d, base path %s, db %s, public %s"
        % (HOST, PORT, BASE_PATH, DB_PATH, PUBLIC_DIR),
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
