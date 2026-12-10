#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
小米 Mesh 全屋定时重启 —— 核心逻辑与命令行

原理：走路由器自带的 LuCI HTTP 接口，不刷机、不开 SSH、不改路由器任何配置。
  ① GET  /cgi-bin/luci/web/home                     → 抓 key 与 newEncryptMode
  ② nonce = "0_<deviceId>_<unix秒>_<随机数>"，算双层哈希
  ③ POST /cgi-bin/luci/api/xqsystem/login           → 拿 token(stok)
  ④ POST /cgi-bin/luci/;stok=<token>/api/xqsystem/reboot?client=web

为什么不能直接用 wzpan/MiMeshHelper：
  - 它只实现了 SHA1 登录；新固件（newEncryptMode=1）要 SHA256，直接登录失败
  - 它把子节点 MAC 塞进 nonce 来「指定节点」，但服务端并不校验该字段，
    请求始终发往 miwifi.com（主路由）→ 实际只会反复重启主路由

本文件同时被 panel.py 作为库引用，所以尽量保持无副作用、无全局状态。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests
import yaml

BASE_DIR = Path(__file__).resolve().parent
CONFIG_NAME = "config.yml"
EXAMPLE_CONFIG_NAME = "config.example.yml"

# 登录页里写死的占位 deviceId（页面对任何型号都发这个值，服务端不校验）
DUMMY_DEVICE_ID = "00:a0:c9:a1:29:8b"

HTTP_TIMEOUT = (3, 10)

# 飞牛（fnOS）通知协议常量
TRIM_SOCKET = "/run/trim_srv.socket"
TRIM_CMD_SEND_NOTIFY = 0x0200
TRIM_HEADER_BYTES = 28
TRIM_RESPONSE_BYTES = 16
LEVEL_INFO, LEVEL_WARN, LEVEL_ERROR = 0, 1, 2

log = logging.getLogger("mrr")


# ══════════════════════════════ 配置 ══════════════════════════════
DEFAULT_CONFIG: dict = {
    "schedule": "06:00",
    "password_file": ".router-password",
    "nodes": [],
    "timing": {
        "reboot_interval": 2,
        "down_timeout": 90,
        "recover_timeout": 600,
        "recover_poll": 10,
    },
    "notify": {
        "driver": "fnos",
        "on_success": True,
        "on_failure": True,
        "webhook_url": "",
        "from": "trim.mi-router-restart",
        "uid": 1,          # 0=所有管理员，1=所有用户；飞牛配纯文本时用 1
        "format": "text",  # text | fields | i18n（别用 i18n，会把 JSON 原样显示）
    },
    "log_file": "logs/restart.log",
}


def config_path(path: str | os.PathLike | None = None) -> Path:
    if path:
        return Path(path).expanduser().resolve()
    return BASE_DIR / CONFIG_NAME


def deep_merge(base: dict, override: dict) -> dict:
    """把 override 合并进 base 的副本（嵌套 dict 递归合并）。"""
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: str | os.PathLike | None = None) -> dict:
    """读取配置并与默认值合并；文件不存在时返回默认值（面板首次启动会用到）。"""
    p = config_path(path)
    raw: dict = {}
    if p.exists():
        with open(p, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    cfg = deep_merge(DEFAULT_CONFIG, raw)
    # YAML 里写 `notify:`（后面不跟内容）会解析成 None，deep_merge 会用它覆盖默认 dict，
    # 后面 cfg["notify"].get(...) 就 AttributeError。这里统一归一化。
    for key in ("notify", "timing"):
        if not isinstance(cfg.get(key), dict):
            cfg[key] = dict(DEFAULT_CONFIG[key])
    if not isinstance(cfg.get("nodes"), list):
        cfg["nodes"] = []
    cfg["_path"] = str(p)
    return cfg


_CONFIG_LOCK = threading.Lock()


def atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    """
    先写临时文件再 os.replace —— 避免「先截断再写」的两个坑：
      1. 写到一半被读（systemd 定时器读到半截 config → nodes 为空 → 静默跳过重启）
      2. 写失败后文件变成空的
    文件创建时就用目标权限，不会有一段时间是可读的。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_config(cfg: dict, path: str | os.PathLike | None = None) -> Path:
    """写回配置，剔除内部键（_ 开头），保持人类可读的键顺序。原子写 + 串行化。"""
    p = config_path(path or cfg.get("_path"))
    clean = {k: v for k, v in cfg.items() if not k.startswith("_")}
    body = yaml.safe_dump(clean, allow_unicode=True, sort_keys=False, default_flow_style=False)
    text = (
        "# 小米 Mesh 全屋定时重启 · 配置文件\n"
        "# 本文件包含你的网络拓扑，建议不要提交到公开仓库（已在 .gitignore 中排除）\n"
        "# 字段说明见 config.example.yml\n\n"
    ) + body
    with _CONFIG_LOCK:
        atomic_write(p, text)
    return p


def resolve_path(cfg: dict, key: str) -> Path | None:
    """配置里的相对路径一律相对配置文件所在目录解析。"""
    value = cfg.get(key)
    if not value:
        return None
    p = Path(str(value)).expanduser()
    return p if p.is_absolute() else Path(cfg.get("_path", BASE_DIR / CONFIG_NAME)).parent / p


def read_password(cfg: dict) -> str | None:
    p = resolve_path(cfg, "password_file")
    if p is None:
        log.error("配置里没有 password_file")
        return None
    try:
        pwd = p.read_text(encoding="utf-8").strip()
    except OSError:
        log.error("读不到密码文件 %s", p)
        return None
    if not pwd:
        log.error("密码文件 %s 是空的", p)
        return None
    mode = p.stat().st_mode & 0o777
    if mode & 0o077:
        log.warning("密码文件 %s 权限是 %o，建议 chmod 600", p, mode)
    return pwd


def write_password(cfg: dict, password: str) -> Path:
    """
    写路由器管理密码。用 0600 直接创建 + 原子替换 ——
    不能用 write_text 再 chmod：那样在 umask=022 的系统上会有一小段 0644 的窗口，
    多用户 NAS 上别人能读到明文。
    """
    p = resolve_path(cfg, "password_file") or (BASE_DIR / ".router-password")
    atomic_write(p, password.strip(), mode=0o600)
    return p


# ══════════════════════════════ 日志 ══════════════════════════════
def setup_logging(cfg: dict, verbose: bool = False, extra_handlers=None) -> None:
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.handlers.clear()
    log.propagate = False        # 否则子 logger（mrr.panel）会让同一条日志打两遍
    fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)

    log_file = resolve_path(cfg, "log_file")
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)

    for handler in extra_handlers or []:
        handler.setFormatter(fmt)
        log.addHandler(handler)


# ════════════════════════════ 通知驱动 ════════════════════════════
def _fnos_encode(content: str, title: str, fmt: str) -> str:
    """
    把正文编码成飞牛要的形式。

    实测结论（踩过坑）：
      - text   ：纯文本，配 uid=1（广播）时飞牛照原样存，显示正常。**默认用这个。**
      - fields ：JSON 里直接给 content/title，持久化类别能收，理论最优但未在本机验证渲染。
      - i18n   ：只给 template 语言映射 —— 飞牛查不到对应 i18n key 时会把整段 JSON
                 当正文存下来，通知里显示的是一坨 JSON。**不要用。**
    """
    if fmt == "fields":
        return json.dumps({"eventId": "", "data": {}, "title": title, "content": content},
                          ensure_ascii=False)
    if fmt == "i18n":
        return json.dumps({"template": {lang: content for lang in
                                        ("zh", "zh-CN", "zh-HK", "zh-TW", "en")},
                           "eventId": "", "data": {}}, ensure_ascii=False)
    return content


def _fnos_send(title: str, content: str, level: int, cfg: dict,
               uid: int, fmt: str) -> tuple[bool, str]:
    """发一次飞牛通知。返回 (是否成功, 说明)。"""
    try:
        payload = _fnos_encode(content, title, fmt)
        t, c, f = (title.encode("utf-8"), payload.encode("utf-8"),
                   str(cfg["notify"].get("from", "trim.mi-router-restart")).encode("utf-8"))
        if any(b"\x00" in x for x in (t, c, f)):
            return False, "通知字段含 NUL 字符"
        total = TRIM_HEADER_BYTES + len(t) + 1 + len(c) + 1 + len(f) + 1
        session = random.getrandbits(64) or 1
        packet = (
            struct.pack("<IIQIII", total, TRIM_CMD_SEND_NOTIFY, session, uid, 0, level)
            + t + b"\x00" + c + b"\x00" + f + b"\x00"
        )
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(TRIM_SOCKET)
            sock.sendall(packet)
            buf = b""
            while len(buf) < TRIM_RESPONSE_BYTES:
                chunk = sock.recv(TRIM_RESPONSE_BYTES - len(buf))
                if not chunk:
                    break
                buf += chunk
        if len(buf) < TRIM_RESPONSE_BYTES:
            return False, "飞牛通知服务提前关闭连接"
        _, echo, errno = struct.unpack("<IQI", buf[:TRIM_RESPONSE_BYTES])
        if echo != session:
            return False, "会话号不匹配"
        return errno == 0, f"errno={errno} (uid={uid}, {fmt})"
    except FileNotFoundError:
        return False, f"找不到 {TRIM_SOCKET}（不是飞牛系统？）"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def _notify_fnos(title: str, content: str, level: int, cfg: dict) -> tuple[bool, str]:
    """
    飞牛 NAS 系统通知，走 /run/trim_srv.socket 的内部 RPC（命令 0x0200）。

    因为是本地 Unix socket，主路由重启、全家断网时依然能发。
    格式和 uid 可配；默认 uid=1 + 纯文本 —— 这是实测能正常显示的组合。
    被拒（errno=0xFFFF）时自动降级到广播纯文本再试一次。
    """
    uid = int(cfg["notify"].get("uid", 1))
    fmt = str(cfg["notify"].get("format", "text")).lower()
    if fmt not in ("text", "fields", "i18n"):
        fmt = "text"

    attempts = [(uid, fmt)]
    if (uid, fmt) != (1, "text"):
        attempts.append((1, "text"))          # 兜底：广播 + 纯文本

    last = (False, "未发送")
    for try_uid, try_fmt in attempts:
        ok, info = _fnos_send(title, content, level, cfg, try_uid, try_fmt)
        if ok:
            return True, info
        last = (False, info)
        if "errno=65535" not in info:          # 不是「格式/目标被拒」，重试也没用
            return last
    return last


def _host_is_private(url: str) -> bool:
    """判断 URL 的主机是否指向内网/回环/链路本地地址。"""
    import ipaddress
    from urllib.parse import urlparse

    try:
        host = urlparse(url).hostname
    except ValueError:
        return True
    if not host:
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False                      # 解析不了就交给 requests 去报错
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return True
    return False


def _notify_webhook(title: str, content: str, level: int, cfg: dict) -> tuple[bool, str]:
    """
    通用 Webhook：POST JSON。可对接企业微信/钉钉/飞书/Bark 的自建网关或 ntfy。

    默认拒绝内网地址（防止被配置指向 127.0.0.1 / 169.254.169.254 之类的内部服务），
    也不跟随重定向（避免先过校验再 302 到内网）。
    确实要推局域网里的服务，把 notify.allow_private_webhook 设成 true。
    """
    url = (cfg["notify"].get("webhook_url") or "").strip()
    if not url:
        return False, "notify.webhook_url 未配置"
    if not url.startswith(("http://", "https://")):
        return False, "notify.webhook_url 必须以 http:// 或 https:// 开头"
    if not cfg["notify"].get("allow_private_webhook", False) and _host_is_private(url):
        return False, "webhook 指向内网/回环地址，已拒绝（如确实需要，把 notify.allow_private_webhook 设为 true）"
    try:
        r = requests.post(
            url,
            json={"title": title, "content": content, "level": level, "source": "mi-router-restart"},
            timeout=HTTP_TIMEOUT,
            allow_redirects=False,
        )
        return r.ok, f"HTTP {r.status_code}"
    except requests.RequestException as exc:
        return False, str(exc)


NOTIFY_DRIVERS = {"fnos": _notify_fnos, "webhook": _notify_webhook}


def notify(cfg: dict, title: str, content: str, level: int = LEVEL_INFO) -> bool:
    driver_name = (cfg["notify"].get("driver") or "none").lower()
    if driver_name in ("none", ""):
        log.info("通知驱动为 none，跳过推送")
        return True
    driver = NOTIFY_DRIVERS.get(driver_name)
    if driver is None:
        log.error("未知的通知驱动 %r（可选：fnos / webhook / none）", driver_name)
        return False
    ok, info = driver(title, content, level, cfg)
    log.info("通知[%s] %s（%s）", driver_name, "已发送" if ok else "发送失败", info)
    return ok


# ══════════════════════════ 路由器 HTTP 层 ══════════════════════════
def http_get(url: str, **kw) -> requests.Response | None:
    try:
        return requests.get(url, timeout=HTTP_TIMEOUT, **kw)
    except requests.RequestException as exc:
        # 以前这里完全静默，「预检离线」根本分不清是超时、拒绝连接还是 DNS 失败
        log.debug("GET %s 失败：%s: %s", url, type(exc).__name__, exc)
        return None


def probe(ip: str) -> dict | None:
    """免登录探活。fac_info 不需要 token，响应也小；不可达时返回 None。"""
    r = http_get(f"http://{ip}/cgi-bin/luci/api/xqsystem/fac_info")
    if r is None or r.status_code != 200:
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def fetch_model(ip: str) -> dict:
    """免登录取型号信息。init_info 比 fac_info 多 displayName / romversion / mesh 能力位。"""
    r = http_get(f"http://{ip}/cgi-bin/luci/api/xqsystem/init_info")
    if r is None or r.status_code != 200:
        return {}
    try:
        data = r.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def fetch_login_params(ip: str) -> tuple[str, int] | None:
    """
    从登录页内嵌 JS 里取 key 和 newEncryptMode。

    返回 (key, mode)：mode==1 → SHA256（新固件），否则 SHA1（老固件，如 Redmi AX6S）。
    """
    r = http_get(f"http://{ip}/cgi-bin/luci/web/home")
    if r is None or r.status_code != 200:
        return None
    html = r.text
    # 固件不同版本可能用单引号也可能用双引号，两种都认
    m_key = re.search(r"""key:\s*['"]([0-9a-fA-F]{16,})['"]""", html)
    if not m_key:
        return None
    m_mode = re.search(r"""newEncryptMode\s*=\s*parseInt\(\s*['"](\d+)['"]\s*\)""", html)
    return m_key.group(1), int(m_mode.group(1)) if m_mode else 0


def build_password(nonce: str, password: str, key: str, mode: int) -> str:
    """双层哈希：mode 1 用 SHA256（新固件），否则 SHA1（老固件）。"""
    algo = hashlib.sha256 if mode == 1 else hashlib.sha1
    inner = algo((password + key).encode("utf-8")).hexdigest()
    return algo((nonce + inner).encode("utf-8")).hexdigest()


def login(ip: str, password: str) -> str | None:
    """登录并返回 token；失败返回 None 并记录原因。不做重试，避免触发路由器封禁。"""
    params = fetch_login_params(ip)
    if not params:
        log.error("  ✗ %s 取不到登录页参数", ip)
        return None
    key, mode = params
    nonce = "_".join([str(0), DUMMY_DEVICE_ID, str(int(time.time())), str(random.randint(0, 9999))])
    hashed = build_password(nonce, password, key, mode)
    algo_name = "SHA256" if mode == 1 else "SHA1"
    try:
        r = requests.post(
            f"http://{ip}/cgi-bin/luci/api/xqsystem/login",
            data={"username": "admin", "logtype": "2", "password": hashed, "nonce": nonce},
            timeout=HTTP_TIMEOUT,
        )
        rsp = r.json()
    except (requests.RequestException, ValueError) as exc:
        log.error("  ✗ %s 登录请求失败：%s", ip, exc)
        return None
    if rsp.get("code") != 0:
        log.error("  ✗ %s 登录失败（%s）：%s", ip, algo_name, rsp.get("msg") or rsp)
        return None
    token = rsp.get("token")
    if not token:
        m = re.search(r";stok=([^/]+)", rsp.get("url") or "")
        token = m.group(1) if m else None
    if not token:
        log.error("  ✗ %s 登录成功但没拿到 token：%s", ip, rsp)
        return None
    log.info("  ✓ %s 登录成功（%s）", ip, algo_name)
    return token


def send_reboot(ip: str, token: str) -> bool:
    """发送重启指令。新固件对 POST 更友好，GET 作为兜底。"""
    url = f"http://{ip}/cgi-bin/luci/;stok={token}/api/xqsystem/reboot?client=web"
    for method in ("post", "get"):
        try:
            resp = getattr(requests, method)(url, timeout=HTTP_TIMEOUT)
        except requests.RequestException as exc:
            log.debug("  %s %s 请求失败：%s", ip, method.upper(), exc)
            continue
        try:
            rsp = resp.json()
        except ValueError:
            # 拿到了响应但不是 JSON —— 设备很可能已经开始重启了。
            # 这时候绝不能再补一个 GET，否则会连发两次重启指令。
            log.info("  ✓ %s 重启指令已发出（%s，响应非 JSON，视为成功）", ip, method.upper())
            return True
        if rsp.get("code") == 0:
            log.info("  ✓ %s 重启指令已送达（%s）", ip, method.upper())
            return True
        log.debug("  %s %s 返回：%s", ip, method.upper(), rsp)
    log.error("  ✗ %s 重启指令未被接受", ip)
    return False


# ════════════════════════════ 等待回线 ════════════════════════════
def wait_down(ips: list[str], timeout: float = 90, poll: float = 3) -> set[str]:
    """等待节点停止响应（确认指令真的生效了）。返回已观察到下线的 IP 集合。"""
    start, down, pending = time.time(), set(), list(ips)
    while pending and time.time() - start < timeout:
        for ip in list(pending):
            if probe(ip) is None:
                down.add(ip)
                pending.remove(ip)
                log.info("  ↓ %s 已离线（%.0fs）", ip, time.time() - start)
        if pending:
            time.sleep(poll)
    return down


def wait_up(ips: list[str], timeout: float, poll: float = 10) -> tuple[dict[str, float], set[str]]:
    """等待节点重新响应。返回 ({ip: 耗时秒}, 超时未回线的集合)。"""
    start, up, pending = time.time(), {}, set(ips)
    while pending and time.time() - start < timeout:
        for ip in list(pending):
            if probe(ip) is not None:
                up[ip] = round(time.time() - start, 1)
                pending.discard(ip)
                log.info("  ↑ %s 已回线（%.0fs）", ip, up[ip])
        if pending:
            time.sleep(poll)
    return up, pending


# ══════════════════════════ 网段发现 ══════════════════════════
def default_gateway() -> str | None:
    """
    读默认网关。优先 /proc/net/route（Linux），失败再试 `ip route`。
    都没有就返回 None —— 调用方会退化成「按 IP 排序」，不会报错。
    """
    try:
        with open("/proc/net/route", encoding="utf-8") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == "00000000":
                    gw = int(parts[2], 16)
                    return ".".join(str((gw >> shift) & 0xFF) for shift in (0, 8, 16, 24))
    except (OSError, ValueError):
        pass
    try:
        out = subprocess.run(["ip", "route", "show", "default"],
                             capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"\bdefault\s+via\s+(\d+\.\d+\.\d+\.\d+)", out)
        if m:
            return m.group(1)
    except (subprocess.SubprocessError, FileNotFoundError):
        pass
    log.debug("拿不到默认网关（非 Linux 或没有 ip 命令），将退化为按 IP 排序")
    return None


def local_ip() -> str | None:
    """拿本机局域网地址。UDP connect 不会真的发包，只是让内核选路由。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return None


def guess_subnet() -> str:
    """猜一个网段：优先用本机地址所在的 /24，其次用默认网关所在的 /24。"""
    for candidate in (local_ip(), default_gateway()):
        if candidate and not candidate.startswith("127."):
            return ".".join(candidate.split(".")[:3]) + ".0/24"
    return "192.168.31.0/24"


def discover(subnet: str | None = None, workers: int = 96, timeout: float = 1.5) -> list[dict]:
    """
    扫描网段，找出所有响应小米 LuCI 接口的设备。

    判定依据是 /cgi-bin/luci/api/xqsystem/init_info 返回了带 model 字段的 JSON ——
    普通设备在这个路径上要么 404、要么返回非 JSON，不会误判。
    整个过程只发 GET，不登录、不改任何设置。
    """
    import ipaddress
    from concurrent.futures import ThreadPoolExecutor

    net_str = subnet or guess_subnet()
    try:
        net = ipaddress.ip_network(net_str, strict=False)
    except ValueError:
        log.error("网段格式不对：%s（示例：192.168.31.0/24）", net_str)
        return []
    if net.num_addresses > 2048:
        log.error("网段太大（%d 个地址），最多支持 /21", net.num_addresses)
        return []

    hosts = [str(host) for host in net.hosts()]
    me = local_ip()
    gw = default_gateway()
    log.info("扫描 %s（%d 个地址，%d 线程）…", net, len(hosts), workers)

    def one(ip: str) -> dict | None:
        if ip == me:
            return None
        try:
            rsp = requests.get(
                f"http://{ip}/cgi-bin/luci/api/xqsystem/init_info",
                timeout=(timeout, timeout * 2),
            )
            data = rsp.json()
        except (requests.RequestException, ValueError):
            return None
        if not isinstance(data, dict) or not data.get("model"):
            return None
        params = fetch_login_params(ip)
        return {
            "ip": ip,
            "name": data.get("displayName") or data.get("model"),
            "model": data.get("model"),
            "hardware": data.get("hardware"),
            "firmware": data.get("romversion"),
            "algorithm": "?" if not params else ("SHA256" if params[1] == 1 else "SHA1"),
            "mesh": bool(data.get("isSupportMesh")),
            "gateway": ip == gw,
        }

    found: list[dict] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for item in pool.map(one, hosts):
            if item:
                found.append(item)
    found.sort(key=lambda x: tuple(int(part) for part in x["ip"].split(".")))
    log.info("扫描完成：发现 %d 台小米/Redmi 路由", len(found))
    return found


def fetch_topology(gateway_ip: str, password: str) -> dict | None:
    """
    登录网关，解析 mesh 的上下级关系。

    返回 {ip: {"ip","parent","depth","name","source"}}（不含网关自身）；失败返回 None。

    两个数据源，优先级如下：
      1. /api/xqsystem/device_list —— 每个 AP 条目带 `parent`（上级路由的 MAC）。
         这是最全的：实测它包含了 topo_graph 会漏掉的节点。
      2. /api/misystem/topo_graph —— 嵌套树结构，作为兜底。
    """
    token = login(gateway_ip, password)
    if not token:
        return None
    base = f"http://{gateway_ip}/cgi-bin/luci/;stok={token}/api"

    # ── 数据源 1：device_list ──
    aps: dict[str, dict] = {}
    try:
        entries = requests.get(f"{base}/xqsystem/device_list", timeout=HTTP_TIMEOUT).json().get("list") or []
    except (requests.RequestException, ValueError, AttributeError):
        entries = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("isap"):
            continue                      # isap 非 0 = 这是个 AP（mesh 节点）
        ip = entry.get("ip")
        mac = (entry.get("mac") or "").upper()
        if not ip or not mac:
            continue
        aps[mac] = {
            "ip": ip,
            "parent_mac": (entry.get("parent") or "").upper(),
            "name": entry.get("origin_name") or entry.get("devname") or "",
        }

    if aps:
        mac2ip = {mac: info["ip"] for mac, info in aps.items()}

        def depth_of(mac: str, guard: frozenset[str] = frozenset()) -> int:
            if mac in guard:                      # 环路保护
                return 1
            parent_mac = aps[mac]["parent_mac"]
            if not parent_mac or parent_mac not in aps:
                return 1                          # 上级是网关（或未知）→ 第一层
            return depth_of(parent_mac, guard | {mac}) + 1

        topo: dict[str, dict] = {}
        for mac, info in aps.items():
            parent_mac = info["parent_mac"]
            topo[info["ip"]] = {
                "ip": info["ip"],
                "parent": mac2ip.get(parent_mac) or gateway_ip,
                "parent_mac": parent_mac,
                "depth": depth_of(mac),
                "name": info["name"],
                "source": "device_list",
            }
        if topo:
            log.info("拓扑：从 device_list 解析到 %d 个 mesh 节点", len(topo))
            return topo

    # ── 数据源 2：topo_graph（嵌套树）──
    try:
        graph = requests.get(f"{base}/misystem/topo_graph", timeout=HTTP_TIMEOUT).json().get("graph") or {}
    except (requests.RequestException, ValueError, AttributeError):
        graph = {}
    topo = {}

    def walk(node: dict, depth: int, parent: str | None) -> None:
        ip = node.get("ip")
        if ip and ip != gateway_ip:
            topo[ip] = {
                "ip": ip,
                "parent": parent or gateway_ip,
                "parent_mac": "",
                "depth": max(1, depth),
                "name": node.get("locale") or node.get("hardware") or "",
                "source": "topo_graph",
            }
        for child in node.get("leafs") or []:
            walk(child, depth + 1, ip)

    if graph:
        walk(graph, 0, None)
    if topo:
        log.info("拓扑：从 topo_graph 解析到 %d 个 mesh 节点", len(topo))
        return topo
    log.warning("拿不到拓扑信息（可能没有 mesh 节点，或接口变了）")
    return None


def suggest_order(topo: dict | None, gateway_ip: str | None = None) -> list[str]:
    """
    按拓扑给出重启顺序：**深的先重启、浅的后重启、网关最后**。

    这样父节点永远在它的子节点之后重启 —— 否则父节点一断，
    通往子节点的路就没了，重启指令根本送不到。
    """
    if not topo:
        return []
    def sort_key(ip: str):
        try:
            octets = tuple(int(part) for part in ip.split("."))
        except ValueError:
            octets = (999, 999, 999, 999)
        return (-topo[ip]["depth"], octets)

    order = sorted(topo, key=sort_key)
    if gateway_ip:
        order.append(gateway_ip)
    return order


def cmd_topology(cfg: dict) -> int:
    password = read_password(cfg)
    if not password:
        log.error("需要路由器管理密码才能读取 mesh 拓扑")
        return 2
    gateway = default_gateway() or (cfg.get("nodes") or [{}])[0].get("ip")
    log.info("网关：%s", gateway)
    topo = fetch_topology(gateway, password)
    if not topo:
        return 1

    log.info("")
    log.info("%-16s %-5s %-16s %-26s %s", "IP", "层级", "上级", "设备名", "数据源")
    log.info("-" * 88)
    for ip in sorted(topo, key=lambda i: (topo[i]["depth"], i)):
        node = topo[ip]
        log.info("%-16s %-5d %-16s %-26s %s",
                 ip, node["depth"], node["parent"], node["name"] or "?", node["source"])
    log.info("")
    order = suggest_order(topo, gateway)
    log.info("建议重启顺序（深的先重启，网关最后）：")
    for idx, ip in enumerate(order, 1):
        note = "网关" if ip == gateway else f"第 {topo[ip]['depth']} 层"
        log.info("  %d. %-16s %s", idx, ip, note)
    return 0


def cmd_discover(cfg: dict, subnet: str | None = None) -> int:
    items = discover(subnet or (cfg.get("subnet") or None))
    if not items:
        log.info("没发现任何小米/Redmi 路由，检查一下网段是否正确")
        return 1
    known = {node["ip"] for node in (cfg.get("nodes") or [])}
    gateway = next((i["ip"] for i in items if i["gateway"]), None)

    # 有密码就顺便把 mesh 上下级关系也读出来
    topo = None
    password = read_password(cfg)
    if password and gateway:
        topo = fetch_topology(gateway, password)

    log.info("")
    log.info("%-16s %-24s %-7s %-9s %-7s %-8s %s",
             "IP", "型号", "硬件", "固件", "登录", "层级", "备注")
    log.info("-" * 92)
    for item in items:
        note = []
        if item["gateway"]:
            note.append("网关")
        note.append("已在配置" if item["ip"] in known else "★ 未加入配置")
        depth = topo[item["ip"]]["depth"] if topo and item["ip"] in topo else "-"
        log.info("%-16s %-24s %-7s %-9s %-7s %-8s %s",
                 item["ip"], item["name"], item["hardware"] or "?",
                 item["firmware"] or "?", item["algorithm"], depth, " / ".join(note))

    if topo and gateway:
        log.info("")
        log.info("建议重启顺序（深的先重启，网关最后）：")
        for idx, ip in enumerate(suggest_order(topo, gateway), 1):
            log.info("  %d. %-16s %s", idx, ip,
                     "网关" if ip == gateway else f"第 {topo[ip]['depth']} 层，上级 {topo[ip]['parent']}")
    return 0


# ══════════════════════════════ 命令 ══════════════════════════════
def cmd_probe(cfg: dict) -> int:
    log.info("═══ 预检（只读，不重启）═══")
    nodes = cfg.get("nodes") or []
    if not nodes:
        log.error("配置里没有节点，请先在面板里添加")
        return 2
    offline = 0
    for node in nodes:
        ip = node["ip"]
        if probe(ip) is None:
            log.error("  ✗ %-16s 不可达", ip)
            offline += 1
            continue
        info = fetch_model(ip)
        params = fetch_login_params(ip)
        algo = "?" if not params else ("SHA256" if params[1] == 1 else "SHA1")
        log.info("  ✓ %-16s %-26s ROM %-8s 登录 %s",
                 ip, info.get("displayName") or info.get("model") or "?",
                 info.get("romversion") or "?", algo)
    log.info("预检结束：%d/%d 在线", len(nodes) - offline, len(nodes))
    return 0 if offline == 0 else 1


def cmd_dry_run(cfg: dict) -> int:
    log.info("═══ 演练（会登录，但不发重启指令）═══")
    password = read_password(cfg)
    if not password:
        return 2
    ok = 0
    for node in cfg.get("nodes") or []:
        ip = node["ip"]
        if probe(ip) is None:
            log.error("  ✗ %s 不可达，跳过", ip)
            continue
        if login(ip, password):
            ok += 1
    log.info("演练结束：%d 个节点登录成功", ok)
    return 0 if ok else 1


def cmd_reboot(cfg: dict, only: list[str] | None = None) -> int:
    nodes = cfg.get("nodes") or []
    if only is not None:
        # 必须是精确的 IP 列表：传字符串会让 `ip in only` 退化成子串匹配
        # （"192.168.1.15" in "192.168.1.152" 竟然为 True，会多重启一台）
        if isinstance(only, str):
            only = [only]
        wanted = {str(x).strip() for x in only if str(x).strip()}
        if not wanted:
            log.error("--only 后面必须跟至少一个 IP")
            return 2
        nodes = [n for n in nodes if n.get("ip") in wanted]
        if not nodes:
            log.error("--only 指定的 IP 不在配置里：%s", ", ".join(sorted(wanted)))
            return 2
    if not nodes:
        log.error("配置里没有节点")
        return 2

    password = read_password(cfg)
    if not password:
        return 2

    children = [n for n in nodes if not n.get("gateway")]
    gateways = [n for n in nodes if n.get("gateway")]
    timing = cfg.get("timing") or {}
    interval = float(timing.get("reboot_interval", 2))
    down_timeout = float(timing.get("down_timeout", 90))
    recover_timeout = float(timing.get("recover_timeout", 600))
    poll = float(timing.get("recover_poll", 10))

    report: list[str] = []
    failures: list[str] = []

    def run_stage(stage_nodes: list[dict], label: str) -> None:
        if not stage_nodes:
            return
        log.info("─── %s：%d 台 ───", label, len(stage_nodes))
        fired: list[str] = []
        for node in stage_nodes:
            if not isinstance(node, dict) or not node.get("ip"):
                log.warning("  ! 配置里有无效的节点条目，已跳过：%r", node)
                failures.append("配置里有无效节点条目")
                continue
            ip, name = node["ip"], node.get("name") or node["ip"]
            if probe(ip) is None:
                log.warning("  ! %s 预检离线，跳过", ip)
                report.append(f"{name}：预检离线，未重启")
                failures.append(f"{ip} 预检离线")
                continue
            token = login(ip, password)
            if not token or not send_reboot(ip, token):
                failures.append(f"{ip} 重启指令失败")
                report.append(f"{name}：重启指令失败")
                continue
            fired.append(ip)
            time.sleep(interval)

        if not fired:
            return
        down = wait_down(fired, timeout=down_timeout)
        for ip in (ip for ip in fired if ip not in down):
            log.warning("  ! %s 未观察到下线（指令可能未生效）", ip)
            failures.append(f"{ip} 未观察到下线")

        up, _timed_out = wait_up(fired, timeout=recover_timeout, poll=poll)
        for node in stage_nodes:
            ip = node["ip"]
            if ip not in fired:
                continue
            name = node.get("name") or ip
            if ip in up:
                report.append(f"{name}：{up[ip]:.0f}s 回线")
            else:
                report.append(f"{name}：⚠ {recover_timeout:.0f}s 内未回线")
                failures.append(f"{ip} 未回线")

    log.info("═══ 开始重启（%d 台）═══", len(nodes))
    run_stage(children, "第一阶段：子节点")
    # 子节点都回来了再动主路由，否则网关一断就分不清谁没回来
    if gateways:
        time.sleep(5)
        run_stage(gateways, "第二阶段：主路由（网关）")

    log.info("═══ 终检 ═══")
    final_offline = [n["ip"] for n in nodes if probe(n["ip"]) is None]
    if final_offline:
        log.error("终检未在线：%s", ", ".join(final_offline))
        failures.extend(f"{ip} 终检未在线" for ip in final_offline)
    else:
        log.info("终检通过：全部 %d 台在线", len(nodes))

    success = not failures
    title = "✅ 小米 Mesh 定时重启完成" if success else "⚠️ 小米 Mesh 定时重启有异常"
    lines = [f"{time.strftime('%Y-%m-%d %H:%M')} 全屋路由重启结果", ""]
    lines += report
    if failures:
        # 同一条失败可能被多个阶段记录，去重后再展示
        lines += ["", "需要关注："] + [f"· {f}" for f in dict.fromkeys(failures)]
    content = "\n".join(lines)

    want = cfg.get("notify") or {}
    if (success and want.get("on_success", True)) or (not success and want.get("on_failure", True)):
        notify(cfg, title, content, LEVEL_INFO if success else LEVEL_ERROR)
    log.info("\n%s", content)
    return 0 if success else 1


def cmd_notify_test(cfg: dict) -> int:
    driver = (cfg["notify"].get("driver") or "none").lower()
    if driver == "none":
        log.warning("当前通知方式为 none（不通知），测试通知不会真正发送。"
                    "想测的话先把 config.yml 的 notify.driver 改成 fnos 或 webhook。")
        return 1
    ok = notify(
        cfg,
        "🔔 小米 Mesh 重启助手 · 测试通知",
        f"{time.strftime('%Y-%m-%d %H:%M:%S')}\n通知通道测试成功。\n来自：mi_router_restart.py",
    )
    return 0 if ok else 1


# ══════════════════════════ systemd 定时器 ══════════════════════════
# 注意：这里刻意不写 WorkingDirectory=。
#   1) 脚本用 Path(__file__) 定位自身目录，不依赖当前工作目录；
#   2) systemd 的 WorkingDirectory= 不支持引号，路径带空格时根本写不对
#      （写成 "…" 会报 "path is not absolute"，整个单元变成致命错误）。
# ExecStart= 是支持引号的，所以带空格的路径在这里没问题。
SERVICE_TEMPLATE = """[Unit]
Description=小米 Mesh 全屋定时重启
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User={user}
Group={group}
ExecStart="{python}" "{script}"
TimeoutStartSec=1800
Nice=10
SyslogIdentifier=mi-router-restart
StandardOutput=journal
StandardError=journal
"""

TIMER_TEMPLATE = """[Unit]
Description=每天 {time} 重启小米 Mesh 全屋路由

[Timer]
OnCalendar=*-*-* {time}:00
Persistent=true
AccuracySec=30s
Unit=mi-router-restart.service

[Install]
WantedBy=timers.target
"""


def _sd_escape(value: object) -> str:
    """
    转义要写进 systemd 单元的字符串。
    systemd 里 % 是 specifier 前缀、$ 会做环境变量展开，双引号要转义。
    路径里带这些字符时（虽然少见）会把单元写坏。
    """
    return str(value).replace("%", "%%").replace("$", "$$").replace('"', '\\"')


def render_units(cfg: dict) -> tuple[str, str]:
    """按当前配置渲染 service / timer 内容。"""
    import getpass
    import grp
    import pwd

    user = os.environ.get("SUDO_USER") or os.environ.get("USER") or ""
    if not user or user == "root":
        try:
            user = getpass.getuser()
        except Exception:  # noqa: BLE001
            user = "root"

    try:
        gid = pwd.getpwnam(user).pw_gid
        group = grp.getgrgid(gid).gr_name
    except KeyError:
        group = user
    return (
        SERVICE_TEMPLATE.format(
            user=_sd_escape(user), group=_sd_escape(group),
            python=_sd_escape(sys.executable),
            script=_sd_escape(BASE_DIR / "mi_router_restart.py"),
        ),
        TIMER_TEMPLATE.format(time=cfg.get("schedule", "06:00")),
    )


def cmd_install_timer(cfg: dict) -> int:
    """按 config.yml 的 schedule 安装 systemd 定时器，并在装完后自检。"""
    schedule = str(cfg.get("schedule", "06:00"))
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", schedule):
        log.error("schedule 格式应为 HH:MM（24 小时制），当前是 %r", schedule)
        return 2
    dest = Path("/etc/systemd/system")
    if not dest.exists():
        log.error("没有 /etc/systemd/system，本功能需要 systemd")
        return 2

    service, timer = render_units(cfg)
    sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]

    def capture(cmd: list[str], timeout: float = 60) -> tuple[int, str]:
        # 必须带超时：systemctl 在某些情况下会挂住，没超时的话面板的 busy 锁永不释放，
        # 之后所有任务都会 409，只能重启进程。
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
        except FileNotFoundError:
            return 127, f"找不到命令 {cmd[0]}"
        except subprocess.TimeoutExpired:
            return 124, f"命令超时（{timeout}s）：{' '.join(cmd)}"
        except subprocess.SubprocessError as exc:
            return 1, str(exc)

    def must(cmd: list[str], what: str) -> bool:
        rc, out = capture(cmd)
        if rc != 0:
            log.error("%s 失败：", what)
            for line in out.strip().splitlines()[:6]:
                log.error("  %s", line)
            return False
        return True

    # 先落到项目目录，便于人工核对
    staging = BASE_DIR / "systemd"
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "mi-router-restart.service").write_text(service, encoding="utf-8")
    (staging / "mi-router-restart.timer").write_text(timer, encoding="utf-8")

    for name in ("mi-router-restart.service", "mi-router-restart.timer"):
        if not must(sudo + ["install", "-m", "0644", str(staging / name), str(dest / name)],
                    f"安装 {name}"):
            log.error("如果 sudo 需要密码，请手动执行：")
            log.error("  sudo cp %s %s", staging / name, dest / name)
            return 1

    if not must(sudo + ["systemctl", "daemon-reload"], "重载 systemd"):
        return 1

    # ── 自检 1：单元文件语法与路径（WorkingDirectory 加引号这类坑就靠它挡）──
    rc, out = capture(["systemd-analyze", "verify",
                       str(dest / "mi-router-restart.service"), str(dest / "mi-router-restart.timer")])
    if rc == 127:
        log.warning("没有 systemd-analyze，跳过单元校验")
    else:
        problems = [line for line in out.splitlines()
                    if "mi-router-restart" in line and any(
                        key in line.lower() for key in
                        ("error", "fatal", "not absolute", "bad unit", "failed"))]
        if problems or (rc != 0 and not out.strip()):
            if not problems:
                problems = [f"systemd-analyze 返回码 {rc}"]
            log.error("单元文件校验不通过，已停止（定时器没有启用）：")
            for line in problems[:8]:
                log.error("  %s", line)
            return 1

    if not must(sudo + ["systemctl", "enable", "--now", "mi-router-restart.timer"], "启用定时器"):
        return 1

    # ── 自检 2：真的 active 了吗（"装上了但没跑" 是另一种静默失败）──
    rc, out = capture(["systemctl", "is-active", "mi-router-restart.timer"])
    state = out.strip()
    if state != "active":
        log.error("定时器已安装，但状态是 %r，没有跑起来", state or "未知")
        log.error("排查：sudo systemctl status mi-router-restart.timer")
        log.error("     sudo journalctl -u mi-router-restart.timer -n 30")
        return 1

    # ── 自检 3：下一次触发时间 ──
    rc, out = capture(["systemctl", "show", "mi-router-restart.timer", "-p", "NextElapseUSecRealtime", "--value"])
    nxt = out.strip()
    log.info("✓ 定时器已安装并启用：每天 %s", schedule)
    if nxt and nxt not in ("0", "n/a"):
        log.info("  下次执行：%s", nxt)
    rc, out = capture(["systemctl", "list-timers", "mi-router-restart.timer", "--no-pager"])
    for line in out.splitlines()[:2]:
        log.info("  %s", line.strip())
    return 0


def cmd_status(cfg: dict) -> int:
    log.info("配置文件：%s", cfg.get("_path"))
    log.info("定时：每天 %s（systemd timer）", cfg.get("schedule"))
    p = resolve_path(cfg, "password_file")
    try:
        has_pwd = bool(p and p.read_text(encoding="utf-8").strip())
    except OSError:
        has_pwd = False
    log.info("密码：%s", f"已设置（{p}）" if has_pwd else "未设置")
    log.info("通知：%s", cfg["notify"].get("driver"))
    log.info("节点：%d 台", len(cfg.get("nodes") or []))
    try:
        out = subprocess.run(
            ["systemctl", "list-timers", "mi-router-restart.timer", "--no-pager"],
            capture_output=True, text=True, timeout=5,
        )
        log.info("定时器状态：\n%s", out.stdout.strip() or out.stderr.strip())
    except (subprocess.SubprocessError, FileNotFoundError):
        log.info("定时器状态：未安装或 systemctl 不可用")
    return 0


# ══════════════════════════════ 入口 ══════════════════════════════
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="mi_router_restart.py",
        description="小米 Mesh 全屋定时重启（多节点直连版）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n"
               "  %(prog)s --discover            扫描网段找设备\n"
               "  %(prog)s --topology            读 mesh 拓扑，给出重启顺序\n"
               "  %(prog)s --probe               只读预检（不需要密码）\n"
               "  %(prog)s --dry-run             试登录，不重启\n"
               "  %(prog)s --only 192.168.31.20  只重启指定设备\n"
               "  %(prog)s --install-timer       安装每天定时任务\n"
               "  python3 panel.py               打开图形设置面板\n",
    )
    ap.add_argument("-c", "--config", help="配置文件路径（默认 ./config.yml）")
    ap.add_argument("--probe", action="store_true", help="只读预检：探测在线 + 识别登录算法")
    ap.add_argument("--dry-run", action="store_true", help="登录但不发重启指令")
    ap.add_argument("--only", nargs="+", metavar="IP",
                    help="只处理指定 IP（必须至少给一个，避免漏参导致全量重启）")
    ap.add_argument("--notify-test", action="store_true", help="发一条测试通知")
    ap.add_argument("--discover", action="store_true", help="扫描网段，列出所有小米/Redmi 路由")
    ap.add_argument("--topology", action="store_true", help="读取 mesh 上下级关系，给出重启顺序")
    ap.add_argument("--subnet", metavar="CIDR", help="指定扫描网段，如 192.168.31.0/24（默认自动探测）")
    ap.add_argument("--install-timer", action="store_true", help="按配置安装 systemd 定时器")
    ap.add_argument("--print-timer", action="store_true", help="打印将生成的 systemd 单元")
    ap.add_argument("--status", action="store_true", help="查看当前配置与定时器状态")
    ap.add_argument("-v", "--verbose", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    setup_logging(cfg, args.verbose)

    if args.print_timer:
        service, timer = render_units(cfg)
        print("─" * 20, "mi-router-restart.service", "─" * 20)
        print(service)
        print("─" * 20, "mi-router-restart.timer", "─" * 20)
        print(timer)
        return 0
    if args.discover:
        return cmd_discover(cfg, args.subnet)
    if args.topology:
        return cmd_topology(cfg)
    if args.status:
        return cmd_status(cfg)
    if args.install_timer:
        return cmd_install_timer(cfg)
    if args.notify_test:
        return cmd_notify_test(cfg)
    if args.probe:
        return cmd_probe(cfg)
    if args.dry_run:
        return cmd_dry_run(cfg)
    return cmd_reboot(cfg, args.only)


if __name__ == "__main__":
    sys.exit(main())
