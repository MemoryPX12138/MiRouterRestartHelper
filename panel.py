#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
小米 Mesh 全屋定时重启 —— 图形设置面板

零额外依赖：只用 Python 标准库起一个本地 HTTP 服务，前端是纯 HTML/CSS/JS，
不需要 npm、不需要构建，clone 下来就能跑。

启动：
    python3 panel.py                        # 监听 config.yml 里的 panel.host / panel.port
    python3 panel.py --host 0.0.0.0 --port 17865
    python3 panel.py --host 127.0.0.1       # 只允许本机访问

登录：
    首次访问会要求设置管理员用户名和密码（终端会打印一个一次性设置码，防止局域网里
    别人抢先注册）。之后每次访问都要登录，会话存在 HttpOnly Cookie 里，默认 7 天有效。

安全措施：
    - 密码用 PBKDF2-HMAC-SHA256（20 万次迭代 + 随机盐）存储，不落明文
    - 会话令牌用 secrets 随机生成，服务端校验，Cookie 为 HttpOnly + SameSite=Lax
    - 所有写操作要求自定义请求头 X-MMH，挡掉跨站表单 CSRF
    - 登录失败按来源 IP 限速，连续失败会临时锁定
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import mi_router_restart as core

BASE_DIR = Path(__file__).resolve().parent


def project_version() -> str:
    """从 VERSION 文件读版本号，保持单一来源，不在代码里写死。"""
    try:
        return (BASE_DIR / "VERSION").read_text(encoding="utf-8").strip() or "0.0.0"
    except OSError:
        return "0.0.0"


STATIC_DIR = BASE_DIR / "static"
AUTH_FILE = BASE_DIR / ".panel-auth.json"

MAX_BODY = 256 * 1024
STATUS_CACHE_TTL = 3.0      # 秒；status 结果的短缓存时长
IP_RE = re.compile(r"^(\d{1,3}\.){3}\d{1,3}$")

# ── 认证参数 ──
PBKDF2_ITERATIONS = 200_000
SESSION_COOKIE = "mrr_session"
SESSION_TTL = 7 * 24 * 3600        # 7 天
FAIL_WINDOW = 15 * 60              # 失败计数窗口
FAIL_LIMIT = 5                     # 窗口内允许的失败次数
LOCK_BASE = 60                     # 超出后的基础锁定时长（秒），逐次翻倍
LOCK_MAX = 900

log = logging.getLogger("mrr.panel")


# ══════════════════════════ 账号 / 会话 / 限速 ══════════════════════════
def _hash_password(password: str, salt: bytes, iterations: int) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations).hex()


class Auth:
    """账号存储 + 会话管理 + 登录限速。数据落在 .panel-auth.json（权限 600）。"""

    def __init__(self, path: Path = AUTH_FILE):
        self.path = path
        self.lock = threading.Lock()
        self.sessions: dict[str, tuple[str, float]] = {}
        self.failures: dict[str, list[float]] = {}
        self.locked_until: dict[str, float] = {}
        self._last_purge = 0.0
        # 首次启动（还没有账号）时生成一次性设置码，只有能看到终端的人才知道
        self.setup_code: str | None = None
        if not self.has_account():
            # 8 字节 = 64 bit 熵。原来只有 3 字节（24 bit），局域网内可以穷举
            self.setup_code = secrets.token_hex(8).upper()

    # ── 账号文件 ──
    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except OSError as exc:
            log.error("读不到账号文件 %s：%s", self.path, exc)
            return {}
        except ValueError as exc:
            # 文件损坏时所有登录都会失败，且和「设置码已失效」提示互相矛盾，
            # 这里必须留痕，否则根本查不出来
            log.error("账号文件 %s 已损坏（%s），请删除它重新设置账号：python3 panel.py --reset-account",
                      self.path, exc)
            return {}

    def has_account(self) -> bool:
        data = self._load()
        return bool(data.get("username") and data.get("hash"))

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.path)

    # ── 首次设置 ──
    def create_account(self, username: str, password: str, code: str) -> tuple[bool, str]:
        with self.lock:
            if self.has_account():
                return False, "管理员账号已存在，请直接登录"
            if not self.setup_code:
                return False, "设置码已失效，请重启面板"
            if not hmac.compare_digest((code or "").strip().upper(), self.setup_code):
                return False, "设置码不正确（终端启动日志里有）"
            username = (username or "").strip()
            # 用户名不限制字符集：中文、邮箱、2 个字符的名字都行。
            # 只挡空白字符和控制字符（会破坏日志、Cookie 和终端显示）。
            if not re.fullmatch(r"[^\s\x00-\x1f\x7f]{1,64}", username):
                return False, "用户名需 1~64 个字符，不能含空格"
            if len(password or "") < 8:
                return False, "密码至少 8 位"
            salt = secrets.token_bytes(16)
            self._save({
                "version": 1,
                "username": username,
                "algo": "pbkdf2_sha256",
                "iterations": PBKDF2_ITERATIONS,
                "salt": salt.hex(),
                "hash": _hash_password(password, salt, PBKDF2_ITERATIONS),
                "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            })
            self.setup_code = None
            log.info("面板管理员账号已创建：%s", username)
            return True, ""

    # ── 校验 ──
    def verify(self, username: str, password: str) -> bool:
        data = self._load()
        if not data.get("hash"):
            return False
        if (username or "").strip() != data.get("username"):
            # 用户名也走一次哈希，避免通过响应时间探测用户名是否存在
            # 迭代次数必须和真实校验一致，否则响应时间差能用来枚举用户名
            _hash_password(password or "", bytes.fromhex(data.get("salt", "00")),
                           int(data.get("iterations", PBKDF2_ITERATIONS)))
            return False
        salt = bytes.fromhex(data["salt"])
        iterations = int(data.get("iterations", PBKDF2_ITERATIONS))
        return hmac.compare_digest(_hash_password(password or "", salt, iterations), data["hash"])

    def change_password(self, username: str, old: str, new: str) -> tuple[bool, str]:
        with self.lock:
            if not self.verify(username, old):
                return False, "原密码不正确"
            if len(new or "") < 8:
                return False, "新密码至少 8 位"
            data = self._load()
            salt = secrets.token_bytes(16)
            data.update({
                "salt": salt.hex(),
                "hash": _hash_password(new, salt, int(data.get("iterations", PBKDF2_ITERATIONS))),
                "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            })
            self._save(data)
            self.sessions.clear()          # 改密码后踢掉所有会话
            return True, ""

    # ── 会话 ──
    def new_session(self, username: str) -> str:
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.sessions[token] = (username, time.time() + SESSION_TTL)
        return token

    def purge(self) -> None:
        """惰性回收过期会话和过期的失败计数，避免长期运行无限增长。"""
        now = time.time()
        if now - self._last_purge < 300:
            return
        with self.lock:
            self._last_purge = now
            for tok in [t for t, (_, exp) in self.sessions.items() if exp < now]:
                self.sessions.pop(tok, None)
            for ip in [i for i, hits in self.failures.items()
                       if not any(now - h < FAIL_WINDOW for h in hits)]:
                self.failures.pop(ip, None)
                self.locked_until.pop(ip, None)
            for ip in [i for i, until in self.locked_until.items() if until < now]:
                self.locked_until.pop(ip, None)

    def session_user(self, token: str | None) -> str | None:
        if not token:
            return None
        self.purge()
        with self.lock:
            entry = self.sessions.get(token)
            if not entry:
                return None
            username, expiry = entry
            if expiry < time.time():
                self.sessions.pop(token, None)
                return None
            self.sessions[token] = (username, time.time() + SESSION_TTL)   # 滑动续期
            return username

    def drop_session(self, token: str | None) -> None:
        if token:
            with self.lock:
                self.sessions.pop(token, None)

    # ── 登录限速 ──
    def lock_remaining(self, ip: str) -> int:
        with self.lock:
            until = self.locked_until.get(ip, 0)
        return max(0, int(until - time.time()))

    def record_failure(self, ip: str) -> int:
        """记一次失败；返回剩余锁定秒数（0 表示还没锁）。"""
        now = time.time()
        with self.lock:
            hits = [t for t in self.failures.get(ip, []) if now - t < FAIL_WINDOW]
            hits.append(now)
            self.failures[ip] = hits
            if len(hits) >= FAIL_LIMIT:
                lock = min(LOCK_BASE * (2 ** (len(hits) - FAIL_LIMIT)), LOCK_MAX)
                self.locked_until[ip] = now + lock
                return lock
        return 0

    def clear_failures(self, ip: str) -> None:
        with self.lock:
            self.failures.pop(ip, None)
            self.locked_until.pop(ip, None)


# ══════════════════════════ 后台任务（带日志缓冲） ══════════════════════════
class BufferHandler(logging.Handler):
    def __init__(self, sink: list[str]):
        super().__init__()
        self.sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.sink.append(self.format(record))
        except Exception:  # noqa: BLE001
            pass


class Job:
    def __init__(self, kind: str):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.status = "running"      # running | done | failed | error
        self.lines: list[str] = []
        self.result: int | str | None = None
        self.data: list | dict | None = None     # 结构化结果（如扫描到的设备列表）
        self.started = time.time()
        self.ended: float | None = None

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "lines": self.lines[-400:],
            "result": self.result,
            "data": self.data,
            "elapsed": round((self.ended or time.time()) - self.started, 1),
        }


class App:
    """面板的全部业务逻辑；HTTP 层只负责路由、鉴权和 JSON 编解码。"""

    def __init__(self, config_file: str | None, auth: Auth, scheduler_enabled: bool = False):
        self.config_file = config_file
        self.auth = auth
        # Docker 部署时由 --schedule 打开：面板要据此显示「内置调度」而不是「定时器未安装」
        self.scheduler_enabled = scheduler_enabled
        self.jobs: dict[str, Job] = {}
        self.jobs_lock = threading.Lock()
        self.busy_lock = threading.Lock()
        self.busy: str | None = None
        self._status_cache: tuple[float, dict] | None = None
        self._status_lock = threading.Lock()

    # ── 配置 ──
    def public_config(self) -> dict:
        cfg = core.load_config(self.config_file)
        pwd_path = core.resolve_path(cfg, "password_file")
        try:
            has_pwd = bool(pwd_path and pwd_path.read_text(encoding="utf-8").strip())
        except OSError:
            has_pwd = False
        return {
            "schedule": cfg.get("schedule", "06:00"),
            "nodes": cfg.get("nodes") or [],
            "notify": {
                "driver": (cfg.get("notify") or {}).get("driver", "fnos"),
                "on_success": bool((cfg.get("notify") or {}).get("on_success", True)),
                "on_failure": bool((cfg.get("notify") or {}).get("on_failure", True)),
                "webhook_url": (cfg.get("notify") or {}).get("webhook_url", ""),
            },
            "timing": cfg.get("timing") or {},
            "router_password_set": has_pwd,
            "config_path": str(core.config_path(self.config_file)),
        }

    def save_config(self, payload: dict) -> tuple[int, dict]:
        cfg = core.load_config(self.config_file)
        schedule = str(payload.get("schedule", cfg.get("schedule", "06:00"))).strip()
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", schedule):
            return 400, {"error": "定时时间格式应为 HH:MM（24 小时制），例如 06:00"}

        nodes_in = payload.get("nodes") or []
        if not isinstance(nodes_in, list) or not nodes_in:
            return 400, {"error": "至少需要一个节点"}
        seen: set[str] = set()
        nodes: list[dict] = []
        for item in nodes_in:
            ip = str(item.get("ip", "")).strip()
            if not IP_RE.match(ip):
                return 400, {"error": f"IP 格式不对：{ip!r}"}
            if ip in seen:
                return 400, {"error": f"IP 重复：{ip}"}
            seen.add(ip)
            node = {"ip": ip, "name": str(item.get("name") or ip).strip() or ip}
            if item.get("gateway"):
                node["gateway"] = True
            nodes.append(node)

        notify_in = payload.get("notify") or {}
        driver = str(notify_in.get("driver", "fnos")).lower()
        if driver not in ("fnos", "webhook", "none"):
            return 400, {"error": "通知方式只能是 fnos / webhook / none"}
        if driver == "webhook" and not str(notify_in.get("webhook_url", "")).startswith(("http://", "https://")):
            return 400, {"error": "webhook 方式需要填写 http(s) 地址"}

        cfg["schedule"] = schedule
        cfg["nodes"] = nodes
        prev_notify = cfg.get("notify") or {}
        cfg["notify"] = {
            "driver": driver,
            "on_success": bool(notify_in.get("on_success", True)),
            "on_failure": bool(notify_in.get("on_failure", True)),
            "webhook_url": str(notify_in.get("webhook_url", "")).strip(),
            # 这几个不在面板里编辑，必须原样保留，否则保存一次配置就被重置了
            "from": prev_notify.get("from", "trim.mi-router-restart"),
            "uid": prev_notify.get("uid", 1),
            "format": prev_notify.get("format", "text"),
        }
        timing = payload.get("timing")
        if isinstance(timing, dict):
            merged = dict(cfg.get("timing") or {})
            for key in ("reboot_interval", "down_timeout", "recover_timeout", "recover_poll"):
                if key in timing:
                    try:
                        merged[key] = max(1, int(float(timing[key])))
                    except (TypeError, ValueError):
                        return 400, {"error": f"timing.{key} 必须是数字"}
            cfg["timing"] = merged

        path = core.save_config(cfg, self.config_file)
        log.info("配置已保存：%s（%d 个节点，每天 %s）", path, len(nodes), schedule)
        return 200, {"ok": True, "saved_to": str(path), "config": self.public_config()}

    def save_router_password(self, payload: dict) -> tuple[int, dict]:
        pwd = str(payload.get("password", ""))
        if not pwd.strip():
            return 400, {"error": "密码不能为空"}
        cfg = core.load_config(self.config_file)
        path = core.write_password(cfg, pwd)
        log.info("路由器管理密码已更新（%s，权限 600）", path)
        return 200, {"ok": True, "router_password_set": True}

    # ── 状态 ──
    def status(self) -> dict:
        # 一次 status 要对每台设备发 3 个 HTTP 请求，6 台就是 18 个。
        # 前端刷新/轮询很频繁，加个短缓存，避免把路由器打爆。
        now = time.time()
        with self._status_lock:
            if self._status_cache and now - self._status_cache[0] < STATUS_CACHE_TTL:
                return {**self._status_cache[1], "busy": self.busy}

        cfg = core.load_config(self.config_file)
        nodes = [n for n in (cfg.get("nodes") or []) if isinstance(n, dict)]

        # 关键：设备重启后会被 DHCP 换 IP。如果只按配置里的旧 IP 判断，
        # 就会出现「设备明明在线、面板显示离线」。
        # 这里先用网关的 device_list 拿一份 MAC → 当前 IP 的权威映射（一次登录即可），
        # 比逐个扫网段便宜得多；拿不到再退回按配置 IP 判断。
        live_ip: dict[str, str] = {}
        password = core.read_password(cfg)
        gateway_ip = next((n.get("ip") for n in nodes if n.get("gateway")), None) or core.default_gateway()
        if password and gateway_ip:
            try:
                mapping = core.gateway_ip_map(gateway_ip, password)
                if mapping:
                    live_ip = mapping
            except Exception as exc:  # noqa: BLE001
                log.debug("读 mesh 地址映射失败，退回按配置 IP 判断：%s", exc)

        def one(node: dict) -> dict:
            mac = core.normalize_mac(node.get("mac"))
            ip = live_ip.get(mac) or node.get("ip", "")
            info = core.identify(ip, mac or None)
            if info is None:
                return {**node, "online": False, "current_ip": ip,
                        "ip_moved": bool(live_ip.get(mac) and live_ip.get(mac) != node.get("ip"))}
            params = core.fetch_login_params(ip)
            return {
                **node,
                "online": True,
                "ip": node.get("ip"),          # 配置里的 IP（可能过期）
                "current_ip": info["ip"],      # 实际所在 IP
                "ip_moved": info["ip"] != node.get("ip"),
                "mac": info.get("mac") or node.get("mac"),
                "model": info.get("name") or "?",
                "firmware": info.get("firmware") or "?",
                "algorithm": "?" if not params else ("SHA256" if params[1] == 1 else "SHA1"),
            }

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(nodes)))) as pool:
            items = list(pool.map(one, nodes)) if nodes else []

        result = {
            "nodes": items,
            "online": sum(1 for i in items if i.get("online")),
            "total": len(items),
            "ip_moved_count": sum(1 for i in items if i.get("ip_moved")),
            "schedule": cfg.get("schedule"),
            "router_password_set": self.public_config()["router_password_set"],
            "busy": self.busy,
            "timer": self.timer_info(),
        }
        with self._status_lock:
            self._status_cache = (time.time(), result)
        return result

    def timer_info(self) -> dict:
        """
        返回 {"installed": bool, "next": "ISO 时间" 或 None}。

        两个坑：
          1. `--output=json` 的 next 是 epoch **微秒**整数，前端按毫秒解释会显示成 5 万年以后
          2. `--output=json` 是 systemd 250+ 才有的，老系统会直接报错，
             不能因为拿不到 JSON 就谎报「定时器未安装」
        """
        import subprocess

        # ── 内置调度器（Docker）：容器里没有 systemd，不能再谎报「未安装」──
        if self.scheduler_enabled:
            cfg = core.load_config(self.config_file)
            schedule = str(cfg.get("schedule", "06:00")).strip()
            m = SCHEDULE_RE.fullmatch(schedule)
            nxt = None
            if m:
                now = time.localtime()
                now_sec = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
                want = int(m.group(1)) * 3600 + int(m.group(2)) * 60
                delta = want - now_sec
                if delta < 0:
                    delta += 86400          # 今天已过点 → 明天同一时刻
                nxt = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() + delta))
            return {"installed": True, "source": "builtin", "next": nxt}

        def to_iso(value) -> str | None:
            if value in (None, "", 0, "0"):
                return None
            try:
                num = int(value)
            except (TypeError, ValueError):
                return str(value) if isinstance(value, str) else None
            if num <= 0:
                return None
            seconds = num / 1_000_000 if num > 10**14 else num   # 微秒 → 秒
            try:
                return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(seconds))
            except (OverflowError, OSError, ValueError):
                return None

        try:
            out = subprocess.run(
                ["systemctl", "list-timers", "mi-router-restart.timer", "--no-pager", "--output=json"],
                capture_output=True, text=True, timeout=5,
            )
            if out.returncode == 0 and out.stdout.strip():
                data = json.loads(out.stdout)
                return {"installed": True, "source": "systemd",
                        "next": to_iso(data[0].get("next")) if data else None}
        except (subprocess.SubprocessError, ValueError, FileNotFoundError):
            pass

        # 兜底：用 is-enabled / is-active 判断，不依赖 JSON 输出
        try:
            enabled = subprocess.run(["systemctl", "is-enabled", "mi-router-restart.timer"],
                                     capture_output=True, text=True, timeout=5).stdout.strip()
            active = subprocess.run(["systemctl", "is-active", "mi-router-restart.timer"],
                                    capture_output=True, text=True, timeout=5).stdout.strip()
            return {"installed": enabled == "enabled" or active == "active",
                    "source": "systemd", "next": None}
        except (subprocess.SubprocessError, FileNotFoundError):
            return {"installed": False, "error": "systemctl 不可用"}

    # ── 日志 ──
    def tail_log(self, lines: int = 200) -> list[str]:
        cfg = core.load_config(self.config_file)
        p = core.resolve_path(cfg, "log_file")
        if not p or not p.exists():
            return []
        try:
            # 从文件尾部倒着读，避免日志变大后每次请求都把整个文件读进内存
            with open(p, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                block = min(size, max(4096, lines * 220))
                f.seek(size - block)
                chunk = f.read(block).decode("utf-8", "replace")
            tail = chunk.splitlines()[-lines:]
            return tail
        except OSError:
            return []

    # ── 任务 ──
    def start_job(self, kind: str, params: dict) -> tuple[int, dict]:
        cfg = core.load_config(self.config_file)
        job = Job(kind)

        # 类型校验：传字符串会让 `ip in only` 退化成子串匹配，可能多重启一台
        only = params.get("only")
        if only is not None and not isinstance(only, list):
            return 400, {"error": "only 必须是 IP 字符串数组"}

        def run_discover() -> int:
            found = core.discover(params.get("subnet") or cfg.get("subnet") or None)
            known = {node["ip"] for node in (cfg.get("nodes") or [])}
            gateway = next((item["ip"] for item in found if item["gateway"]), None)

            # 有路由器密码就顺带解析 mesh 上下级关系，用来给出重启顺序
            topo = None
            password = core.read_password(cfg)
            if password and gateway:
                topo = core.fetch_topology(gateway, password)

            for item in found:
                depth = topo[item["ip"]]["depth"] if topo and item["ip"] in topo else "-"
                core.log.info("  %-16s %-24s %-7s %-9s %-7s 第%s层 %s", item["ip"], item["name"],
                              item["hardware"] or "?", item["firmware"] or "?",
                              item["algorithm"], depth,
                              "★ 未加入配置" if item["ip"] not in known else "已在配置")
            job.data = {
                "devices": found,
                "topology": topo or {},
                "order": core.suggest_order(topo, gateway) if topo else [],
                "gateway": gateway,
            }
            return 0 if found else 1

        runners = {
            "probe": lambda: core.cmd_probe(cfg),
            "dry-run": lambda: core.cmd_dry_run(cfg),
            "notify-test": lambda: core.cmd_notify_test(cfg),
            "install-timer": lambda: core.cmd_install_timer(cfg),
            "reboot": lambda: core.cmd_reboot(cfg, params.get("only") or None),
            "discover": run_discover,
        }
        runner = runners.get(kind)
        if runner is None:
            return 400, {"error": f"未知任务类型：{kind}"}

        # 同一时刻只允许一个任务：重启是破坏性操作，不允许并发
        if not self.busy_lock.acquire(blocking=False):
            return 409, {"error": f"已有任务在跑（{self.busy}），请等它结束"}
        self.busy = kind

        with self.jobs_lock:
            self.jobs[job.id] = job
            for old in list(self.jobs)[:-20]:      # 只保留最近 20 个任务
                self.jobs.pop(old, None)

        def worker() -> None:
            # 直接把 handler 挂到 job.lines 上，这样 /api/job 轮询时能实时看到输出。
            # 原来写的是局部 buf，只在任务结束时才赋给 job.lines，整个运行期间控制台是空的。
            handler = BufferHandler(job.lines)
            core.log.addHandler(handler)
            try:
                rc = runner()
                job.result = rc
                job.status = "done" if rc == 0 else "failed"
            except Exception as exc:  # noqa: BLE001
                job.result = str(exc)
                job.status = "error"
                core.log.exception("任务异常：%s", exc)
            finally:
                core.log.removeHandler(handler)
                job.ended = time.time()
                self.busy = None
                self.busy_lock.release()

        threading.Thread(target=worker, daemon=True, name=f"job-{kind}").start()
        return 200, {"job": job.id, "kind": kind}

    def get_job(self, job_id: str) -> tuple[int, dict]:
        with self.jobs_lock:
            job = self.jobs.get(job_id)
        return (200, job.as_dict()) if job else (404, {"error": "任务不存在"})


# ══════════════════════════════ HTTP 层 ══════════════════════════════
# 公开路径直接在 do_GET / do_POST 里判断，不另设白名单表（避免与真实逻辑不一致）


class Handler(BaseHTTPRequestHandler):
    server_version = f"MiRouterRestartHelper/{project_version()}"
    app: App

    def log_message(self, fmt: str, *args) -> None:  # 静音默认访问日志
        pass

    # ── 工具 ──
    def _security_headers(self) -> None:
        """
        面板可能监听 0.0.0.0，必须挡住 clickjacking ——
        否则别人可以用 iframe 把你的面板套进恶意页面，诱导你点「立即重启全部」。
        （X-MMH 头只能防跨站脚本发起请求，防不住用户自己在 iframe 里点。）
        """
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )

    def _json(self, status: int, payload: dict, cookies: list[str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        for cookie in cookies or []:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _static(self, rel: str) -> None:
        target = (STATIC_DIR / rel).resolve()
        try:
            inside = target.is_relative_to(STATIC_DIR)
        except AttributeError:                       # Python < 3.9
            inside = str(target).startswith(str(STATIC_DIR) + os.sep)
        if not inside or not target.is_file():
            self._json(404, {"error": "not found"})
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
        }.get(target.suffix, "application/octet-stream")
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self._security_headers()
        # 面板是本地工具，改完就希望立刻生效，不让浏览器缓存
        self.send_header("Cache-Control", "no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(data)

    def _cookie(self, name: str) -> str | None:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            key, _, value = part.strip().partition("=")
            if key == name:
                return value
        return None

    def _current_user(self) -> str | None:
        return self.app.auth.session_user(self._cookie(SESSION_COOKIE))

    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else "?"

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"JSON 解析失败：{exc}") from exc
        return data if isinstance(data, dict) else {}

    def _session_cookie(self, token: str, max_age: int = SESSION_TTL) -> str:
        return f"{SESSION_COOKIE}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax"

    # ── 路由：GET ──
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/favicon.ico":
            return self._json(204, {})
        if not path.startswith("/api/"):
            return self._json(404, {"error": "not found"})

        try:
            if path == "/api/session":
                user = self._current_user()
                return self._json(200, {
                    "authenticated": bool(user),
                    "username": user,
                    "needs_setup": not self.app.auth.has_account(),
                    "setup_code_required": bool(self.app.auth.setup_code),
                })
            if not self._current_user():
                return self._json(401, {"error": "未登录", "needs_login": True})

            if path == "/api/config":
                return self._json(200, self.app.public_config())
            if path == "/api/status":
                return self._json(200, self.app.status())
            if path == "/api/log":
                query = parse_qs(parsed.query)
                try:
                    lines = int(query.get("lines", ["200"])[0])
                except ValueError:
                    return self._json(400, {"error": "lines 必须是整数"})
                return self._json(200, {"lines": self.app.tail_log(max(1, min(lines, 2000)))})
            if path.startswith("/api/job/"):
                return self._json(*self.app.get_job(path[len("/api/job/"):]))
            return self._json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            log.exception("GET %s 失败", path)
            return self._json(500, {"error": "服务器内部错误，详情见面板日志"})

    # ── 路由：POST ──
    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if not path.startswith("/api/"):
            return self._json(404, {"error": "not found"})

        # CSRF：跨站表单无法设置自定义请求头
        if self.headers.get("X-MMH") != "1":
            return self._json(403, {"error": "缺少 X-MMH 请求头（跨站请求已拦截）"})

        try:
            payload = self._body()
            ip = self._client_ip()

            # ── 首次设置 ──
            if path == "/api/setup":
                # 设置码校验在 PBKDF2 之前，每次尝试极廉价，必须和登录一样限速，
                # 否则局域网内可以穷举设置码把管理员账号抢注掉
                remain = self.app.auth.lock_remaining(ip)
                if remain:
                    return self._json(429, {"error": f"尝试过于频繁，请 {remain} 秒后再试"})
                ok, err = self.app.auth.create_account(
                    str(payload.get("username", "")), str(payload.get("password", "")),
                    str(payload.get("setup_code", "")),
                )
                if not ok:
                    self.app.auth.record_failure(ip)
                    return self._json(400, {"error": err})
                self.app.auth.clear_failures(ip)
                token = self.app.auth.new_session(str(payload.get("username", "")).strip())
                return self._json(200, {"ok": True, "username": str(payload.get("username", "")).strip()},
                                  [self._session_cookie(token)])

            # ── 登录 ──
            if path == "/api/login":
                remain = self.app.auth.lock_remaining(ip)
                if remain:
                    return self._json(429, {"error": f"尝试过于频繁，请 {remain} 秒后再试"})
                username = str(payload.get("username", "")).strip()
                if self.app.auth.verify(username, str(payload.get("password", ""))):
                    self.app.auth.clear_failures(ip)
                    token = self.app.auth.new_session(username)
                    log.info("面板登录成功：%s @ %s", username, ip)
                    return self._json(200, {"ok": True, "username": username},
                                      [self._session_cookie(token)])
                lock = self.app.auth.record_failure(ip)
                log.warning("面板登录失败：%s @ %s（%s）", username, ip,
                            f"锁定 {lock}s" if lock else "计数中")
                msg = "用户名或密码错误"
                if lock:
                    msg += f"；失败次数过多，已锁定 {lock} 秒"
                return self._json(401, {"error": msg})

            # ── 以下全部需要登录 ──
            user = self._current_user()
            if not user:
                return self._json(401, {"error": "未登录", "needs_login": True})

            if path == "/api/logout":
                self.app.auth.drop_session(self._cookie(SESSION_COOKIE))
                return self._json(200, {"ok": True}, [self._session_cookie("", 0)])

            if path == "/api/account/password":
                ok, err = self.app.auth.change_password(
                    user, str(payload.get("old_password", "")), str(payload.get("new_password", "")),
                )
                if not ok:
                    return self._json(400, {"error": err})
                return self._json(200, {"ok": True}, [self._session_cookie("", 0)])

            if path == "/api/config":
                return self._json(*self.app.save_config(payload))
            if path == "/api/router-password":
                return self._json(*self.app.save_router_password(payload))
            if path.startswith("/api/run/"):
                return self._json(*self.app.start_job(path[len("/api/run/"):], payload))
            return self._json(404, {"error": "not found"})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            log.exception("POST %s 失败", path)
            return self._json(500, {"error": "服务器内部错误，详情见面板日志"})


# ════════════════════════════ 内置调度器 ════════════════════════════
SCHEDULE_TICK = 30          # 每多少秒检查一次是否到点
SCHEDULE_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")


def should_fire(now_min: int, target_min: int, today: str,
                fired_on: str | None, catch_up: bool, first_round: bool) -> tuple[bool, str | None]:
    """
    纯函数：判断这一刻该不该触发重启。返回 (是否触发, 新的 fired_on)。

    抽出来是为了能单测 —— 定时逻辑错了要么不重启，要么一天重启好几次，很难靠人眼发现。
    """
    if first_round and now_min > target_min and not catch_up:
        # 启动时今天的时间已经「过了」，且不允许补跑 → 记成今天已跑过。
        # 注意必须是严格大于：正好卡在 06:00 启动时应该正常触发，
        # 用 >= 会把这种情况误判成「已经错过」，导致当天一次都不重启。
        return False, today
    if now_min >= target_min and fired_on != today:
        return True, today
    return False, fired_on


def scheduler_loop(app: "App", stop: threading.Event) -> None:
    """
    进程内定时器：到点就调 start_job("reboot")，走和面板按钮完全相同的路径
    （同一把 busy 锁、同样的日志、同样的通知）。

    为什么需要它：Docker 容器里没有 systemd，装不了 timer。
    有这个就不依赖 systemd 了 —— 容器一起就自动带上调度。
    """
    fired_on: str | None = None
    first_round = True
    while not stop.is_set():
        try:
            cfg = core.load_config(app.config_file)
            schedule = str(cfg.get("schedule", "06:00")).strip()
            m = SCHEDULE_RE.fullmatch(schedule)
            if not m:
                if first_round:
                    core.log.error("内置调度器：schedule 格式不对（%r），已暂停调度", schedule)
                first_round = False
                stop.wait(SCHEDULE_TICK)
                continue

            now = time.localtime()
            today = time.strftime("%Y-%m-%d", now)
            now_min = now.tm_hour * 60 + now.tm_min
            target_min = int(m.group(1)) * 60 + int(m.group(2))
            catch_up = bool((cfg.get("panel") or {}).get("catch_up", False))

            fire, fired_on = should_fire(now_min, target_min, today, fired_on, catch_up, first_round)
            if first_round:
                first_round = False
                core.log.info("内置调度器已启动：每天 %s%s", schedule,
                              "" if catch_up else "（错过不补跑）")
            if fire:
                core.log.info("内置调度器触发：到点 %s，开始执行", schedule)
                code, body = app.start_job("reboot", {})
                if code != 200:
                    core.log.warning("内置调度器启动任务失败：%s", body.get("error"))
        except Exception as exc:  # noqa: BLE001
            core.log.exception("内置调度器异常：%s", exc)
        stop.wait(SCHEDULE_TICK)


# ══════════════════════════════ 启动 ══════════════════════════════
def lan_addresses() -> list[str]:
    """尽量列出本机的局域网 IPv4 地址，方便直接给出可访问的链接。"""
    found: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr not in found and not addr.startswith("127."):
                found.append(addr)
    except OSError:
        pass
    try:  # 兜底：连一个外部地址看本机走哪个网卡（不会真的发包）
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            addr = s.getsockname()[0]
            if addr not in found and not addr.startswith("127."):
                found.append(addr)
    except OSError:
        pass
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="小米 Mesh 定时重启 · 图形设置面板")
    ap.add_argument("-c", "--config", help="配置文件路径（默认 ./config.yml）")
    ap.add_argument("--host", help="监听地址（默认取 config.yml 的 panel.host，缺省 127.0.0.1）")
    ap.add_argument("--port", type=int, help="监听端口（默认取 config.yml 的 panel.port，缺省 17865）")
    ap.add_argument("--reset-account", action="store_true", help="删除面板账号，下次访问重新设置")
    ap.add_argument("--auth-file", help="账号文件路径（默认项目目录下的 .panel-auth.json）")
    ap.add_argument("--schedule", action="store_true",
                    help="启用进程内定时器（Docker 部署用，不依赖 systemd）")
    ap.add_argument("-V", "--version", action="version",
                    version=f"MiRouterRestartHelper panel {project_version()}")
    args = ap.parse_args(argv)

    # 输出重定向到文件时也保持行缓冲，否则启动横幅（含设置码）会卡在缓冲区里
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, OSError):
        pass

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-5s %(message)s", datefmt="%H:%M:%S")
    cfg = core.load_config(args.config)
    core.setup_logging(cfg, verbose=False)

    auth_file = Path(args.auth_file) if args.auth_file else AUTH_FILE
    if args.reset_account:
        try:
            auth_file.unlink()
            print(f"已删除 {auth_file}，下次访问面板会要求重新设置账号。")
        except FileNotFoundError:
            print("当前没有设置过账号。")
        return 0

    panel_cfg = cfg.get("panel") or {}
    host = args.host or str(panel_cfg.get("host") or "127.0.0.1")
    port = args.port or int(panel_cfg.get("port") or 17865)

    auth = Auth(auth_file)
    Handler.app = App(args.config, auth, scheduler_enabled=args.schedule)
    httpd = ThreadingHTTPServer((host, port), Handler)

    print("═" * 58)
    if host in ("0.0.0.0", "::", ""):
        print(f"面板已启动（局域网模式），监听 {host}:{port}")
        for addr in lan_addresses():
            print(f"  访问：http://{addr}:{port}/")
        print("  本机：http://127.0.0.1:%d/" % port)
        print("  ⚠ 同一局域网内任何人都能打开登录页（需账号密码）")
    else:
        print(f"面板已启动（仅本机），访问 http://127.0.0.1:{port}/")

    if auth.setup_code:
        print("─" * 58)
        print("  首次使用，请设置管理员账号。")
        print(f"  一次性设置码： {auth.setup_code}")
        print("  （只有能看到这段终端输出的人才能完成设置，防止被别人抢先注册）")
    else:
        print("  已有管理员账号，请登录。")
    stop_event = threading.Event()
    if args.schedule:
        threading.Thread(target=scheduler_loop, args=(Handler.app, stop_event),
                         daemon=True, name="scheduler").start()

    print("═" * 58)
    if args.schedule:
        print("  内置调度器：已启用（不依赖 systemd，适合 Docker）")
    print("按 Ctrl+C 停止")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        stop_event.set()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
