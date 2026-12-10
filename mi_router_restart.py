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


def project_version() -> str:
    """从 VERSION 文件读版本号（单一来源）。"""
    try:
        return (BASE_DIR / "VERSION").read_text(encoding="utf-8").strip() or "0.0.0"
    except OSError:
        return "0.0.0"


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
# ═════════════════════════ 设备身份（MAC） ═════════════════════════
#
# 为什么不用 IP 当身份：
#   重启后 DHCP 会重新分配地址，实测 AX6S .116→.117、BE3600 .141→.142。
#   只要判定依据是「某个 IP 有没有响应」，就必然出错：
#     · 假阳性：IP 被别的设备抢走，探测成功但根本不是原来那台
#     · 假阴性：设备换了 IP，原 IP 永远不响应，被误判为失败
#   所以一切以 MAC 为准，IP 只是「当前在哪」的缓存。

ARP_FILE = "/proc/net/arp"


def normalize_mac(mac: str | None) -> str:
    """把 MAC 统一成 AA:BB:CC:DD:EE:FF 大写形式；无效返回空串。"""
    raw = re.sub(r"[^0-9A-Fa-f]", "", mac or "").upper()
    return ":".join(raw[i:i + 2] for i in range(0, 12, 2)) if len(raw) == 12 else ""


def arp_table() -> dict[str, str]:
    """
    读本机 ARP 表，返回 {ip: mac}。

    优先 /proc/net/arp（任何 Linux 都有，容器里不用装 iproute2）；
    只保留 flags 含 0x2（已完成解析）且 MAC 非全零的条目 ——
    没解析成功的条目 MAC 是 00:00:00:00:00:00，拿它当身份会全错。
    """
    table: dict[str, str] = {}
    try:
        with open(ARP_FILE, encoding="utf-8") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) < 4:
                    continue
                ip, flags, hw = parts[0], parts[2], parts[3]
                mac = normalize_mac(hw)
                if not mac:
                    continue
                try:
                    if not (int(flags, 16) & 0x2):
                        continue
                except ValueError:
                    continue
                table[ip] = mac
    except OSError:
        pass

    if not table:                      # 兜底：非 Linux 或有 ip 命令时
        try:
            out = subprocess.run(["ip", "neigh"], capture_output=True, text=True, timeout=5).stdout
            for line in out.splitlines():
                parts = line.split()
                if "lladdr" in parts:
                    mac = normalize_mac(parts[parts.index("lladdr") + 1])
                    if mac:
                        table[parts[0]] = mac
        except (subprocess.SubprocessError, FileNotFoundError, ValueError, IndexError):
            pass
    return table


def identify(ip: str, expected_mac: str | None = None) -> dict | None:
    """
    确认某个 IP 上到底是哪台设备。

    expected_mac 不为空时会做身份校验：ARP 里的 MAC 对不上就认为「这个 IP 上
    不是我们要找的那台」（多半是 DHCP 把它分给了别的设备），返回 None。
    这正是旧版 probe() 缺的一环 —— 旧版只看「有没有 HTTP 响应」，谁占了这个
    IP 都算数，于是会出现假阳性。
    """
    info = probe(ip)
    if info is None:
        return None
    mac = arp_table().get(ip, "")
    want = normalize_mac(expected_mac)
    if want and mac and mac != want:
        log.debug("  %s 上的设备是 %s，不是期望的 %s", ip, mac, want)
        return None
    model = fetch_model(ip)
    return {
        "ip": ip,
        "mac": mac,
        "name": model.get("displayName") or model.get("model") or "?",
        "model": model.get("model") or "",
        "hardware": model.get("hardware") or "",
        "firmware": model.get("romversion") or "",
    }


def scan_routers(subnet: str | None = None, workers: int = 96, timeout: float = 1.2) -> dict[str, dict]:
    """
    扫描网段，返回 {MAC: {ip, name, hardware, firmware}}。

    用于「设备换了 IP，按 MAC 把它找回来」。探测本身会产生流量、填充 ARP 表，
    所以扫完直接读 ARP 就能把 IP 和 MAC 对上。
    """
    import ipaddress
    from concurrent.futures import ThreadPoolExecutor

    net_str = subnet or guess_subnet()
    try:
        net = ipaddress.ip_network(net_str, strict=False)
    except ValueError:
        return {}
    if net.num_addresses > 2048:
        return {}
    me = local_ip()
    hosts = [str(h) for h in net.hosts() if str(h) != me]

    def one(ip: str) -> dict | None:
        try:
            rsp = requests.get(f"http://{ip}/cgi-bin/luci/api/xqsystem/init_info",
                               timeout=(timeout, timeout * 2))
            data = rsp.json()
        except (requests.RequestException, ValueError):
            return None
        if not isinstance(data, dict) or not data.get("model"):
            return None
        return {"ip": ip,
                "name": data.get("displayName") or data.get("model"),
                "hardware": data.get("hardware") or "",
                "firmware": data.get("romversion") or ""}

    hits: list[dict] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for item in pool.map(one, hosts):
            if item:
                hits.append(item)

    table = arp_table()
    result: dict[str, dict] = {}
    for item in hits:
        mac = table.get(item["ip"])
        if not mac:                     # 极少见：扫到了但 ARP 还没填上，补一次
            probe(item["ip"])
            mac = arp_table().get(item["ip"])
        if mac:
            result[mac] = item
    return result


def adopt_by_hardware(node: dict, claimed: set[str], scanned: dict[str, dict]) -> dict | None:
    """
    配置里没有 MAC、设备又不在原 IP 时，按**硬件型号**把它认领回来。

    匹配依据是 scanned 里的 hardware（如 RB03 / RN01 / RD08），并且该设备
    还没有被别的配置节点占用。只有唯一匹配时才认领 —— 宁可不认，也不要认错。
    """
    want = (node.get("hardware") or "").upper()
    if not want:
        return None
    cands = [info for mac, info in scanned.items()
             if mac not in claimed and (info.get("hardware") or "").upper() == want]
    if len(cands) != 1:
        return None
    info = cands[0]
    return {**info, "mac": next(m for m, i in scanned.items() if i is info)}


def adopt_by_name_hint(node: dict, claimed: set[str], scanned: dict[str, dict]) -> dict | None:
    """
    最后一层兜底：按**名称里的型号线索**认领。

    场景：配置里既没 MAC 也没型号，设备又换了 IP —— 这是全新的配置第一次遇到漂移。
    从节点名里抽 >=3 位的字母数字词（例如「二楼 AX6S」→ AX6S），
    去匹配扫描到的设备名/硬件代号。只有唯一匹配时才认领，宁可认不出也不认错。
    """
    raw = {t.upper() for t in re.findall(r"[A-Za-z]{2,}[0-9]*[A-Za-z0-9]*", str(node.get("name") or ""))
           if len(t) >= 3 and not t.isdigit()}
    # 优先只用品类词（含数字的型号代号，如 BE3600 / RN01），
    # 否则 "Pro"、"Max" 这种通用词会同时命中一堆设备，永远无法唯一匹配
    tokens = {t for t in raw if any(c.isdigit() for c in t)} or raw
    if not tokens:
        return None
    cands: list[tuple[str, dict]] = []
    for mac, info in scanned.items():
        if mac in claimed:
            continue
        hay = f"{info.get('name','')} {info.get('hardware','')}".upper()
        if any(tok in hay for tok in tokens):
            cands.append((mac, info))
    if len(cands) != 1:
        return None
    mac, info = cands[0]
    return {**info, "mac": mac}


def locate(mac: str, hint_ip: str | None = None, subnet: str | None = None) -> str | None:
    """
    按 MAC 找设备当前 IP：先试上次已知的 IP（便宜），不行再扫全网段。
    找不到返回 None。
    """
    want = normalize_mac(mac)
    if not want:
        return None
    if hint_ip and identify(hint_ip, want) is not None:
        return hint_ip
    return scan_routers(subnet).get(want, {}).get("ip")


def gateway_ip_map(gateway_ip: str, password: str) -> dict[str, str] | None:
    """
    登录网关读 device_list，返回 {MAC: 当前 IP}（只含 AP/mesh 节点）。

    比扫描网段便宜得多（1 次登录 + 1 次请求），面板刷新状态时优先用它，
    这样设备换了 IP 也能立刻显示正确状态。
    """
    token = login(gateway_ip, password)
    if not token:
        return None
    try:
        entries = requests.get(
            f"http://{gateway_ip}/cgi-bin/luci/;stok={token}/api/xqsystem/device_list",
            timeout=HTTP_TIMEOUT).json().get("list") or []
    except (requests.RequestException, ValueError, AttributeError):
        return None
    mapping: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("isap"):
            continue
        ip = entry.get("ip")
        mac = normalize_mac(entry.get("mac"))
        if ip and mac:
            mapping[mac] = ip
    return mapping


# ═══════════════════════ 掉线 / 回线判定 ═══════════════════════
def wait_down(devices: list[dict], timeout: float = 120, poll: float = 5,
              confirm: int = 2) -> tuple[set[str], dict[str, float]]:
    """
    确认设备真的下线了。

    判据：**该 MAC 不再在原 IP 上应答**，且连续 confirm 次都如此。
    为什么要连续确认：路由器收到 reboot 后还会应答一小会儿，单次探测容易
    把「正在关机」当成「还在跑」。

    返回 (已确认下线的 MAC 集合, {mac: 耗时秒})。
    """
    start = time.time()
    streak: dict[str, int] = {d["mac"]: 0 for d in devices}
    down: set[str] = set()
    elapsed: dict[str, float] = {}

    while len(down) < len(devices) and time.time() - start < timeout:
        for dev in devices:
            mac = dev["mac"]
            if mac in down:
                continue
            if identify(dev["ip"], mac) is None:
                streak[mac] += 1
                if streak[mac] >= max(1, confirm):
                    down.add(mac)
                    elapsed[mac] = round(time.time() - start, 1)
                    log.info("  ↓ %s %s 已离线（%.0fs）",
                             dev.get("name") or "", dev["ip"], elapsed[mac])
            else:
                streak[mac] = 0
        if len(down) < len(devices):
            time.sleep(poll)
    return down, elapsed


def wait_up(devices: list[dict], timeout: float = 600, poll: float = 10,
            confirm: int = 2, subnet: str | None = None) -> tuple[dict[str, dict], set[str]]:
    """
    等待设备回线，**按 MAC 找，不认死 IP**。

    判据：能按 MAC 找到它，并且连续 confirm 次都找得到、IP 不再变化。
    为什么要连续确认：路由器刚启动时可能已经能应答 HTTP，但 Wi-Fi / mesh
    链路还没起来，单次成功会把「半启动」误判成「已恢复」。

    返回 ({mac: {ip, elapsed, moved_from}}, 超时仍未找到的 MAC 集合)。
    """
    start = time.time()
    streak: dict[str, int] = {d["mac"]: 0 for d in devices}
    last_ip: dict[str, str | None] = {d["mac"]: d.get("ip") for d in devices}
    # 记住重启前的原始 IP：判定「是否换了 IP」要和它比，
    # 不能和上一轮探测结果比 —— 否则第二轮时 last_ip 已经更新，变化信息就丢了
    origin_ip: dict[str, str | None] = {d["mac"]: d.get("ip") for d in devices}
    done: dict[str, dict] = {}
    by_mac = {d["mac"]: d for d in devices}

    while len(done) < len(devices) and time.time() - start < timeout:
        pending = [d for d in devices if d["mac"] not in done]
        hits: dict[str, str] = {}

        # 第一步：先试各自上次的 IP，便宜（一次 HTTP）
        need_scan = []
        for dev in pending:
            hint = last_ip.get(dev["mac"])
            if hint and identify(hint, dev["mac"]) is not None:
                hits[dev["mac"]] = hint
            else:
                need_scan.append(dev)

        # 第二步：剩下的扫一次网段统一找（一次扫描服务所有待定设备）
        if need_scan:
            scanned = scan_routers(subnet)
            for mac, item in scanned.items():
                if mac in by_mac and mac not in done:
                    hits[mac] = item["ip"]

        for mac, ip in hits.items():
            before = origin_ip.get(mac)
            moved_from = before if before and before != ip else None
            if moved_from and last_ip.get(mac) != ip:
                log.info("  ↪ %s IP 变了：%s → %s", by_mac[mac].get("name") or "", before, ip)
            last_ip[mac] = ip
            streak[mac] += 1
            if streak[mac] >= max(1, confirm):
                done[mac] = {
                    "ip": ip,
                    "elapsed": round(time.time() - start, 1),
                    "moved_from": moved_from,
                }
                log.info("  ↑ %s %s 已回线（%.0fs）",
                         by_mac[mac].get("name") or "", ip, done[mac]["elapsed"])
                last_ip[mac] = ip
        for mac in list(streak):
            if mac not in done and mac not in hits:
                streak[mac] = 0

        if len(done) < len(devices):
            time.sleep(poll)

    missing = {d["mac"] for d in devices if d["mac"] not in done}
    return done, missing


def verify_all(devices: list[dict], grace: float = 180, poll: float = 15,
               subnet: str | None = None) -> tuple[dict[str, str], set[str]]:
    """
    终检：在宽限期内反复确认所有设备都在线。

    旧版的做法是「网关一回来立刻做一次终检」，结果把还在启动的子节点判成失败
    （实测 .152 就是这样被误报的）。这里给一段宽限期，只有持续找不到才算真失败。
    """
    start = time.time()
    found: dict[str, str] = {}
    missing: set[str] = set()
    last_ip = {d["mac"]: d.get("ip") for d in devices}

    while True:
        for dev in devices:
            mac = dev["mac"]
            hint = last_ip.get(mac)
            if hint and identify(hint, mac) is not None:
                found[mac] = hint
            else:
                ip = locate(mac, hint, subnet)
                if ip:
                    found[mac] = ip
                    last_ip[mac] = ip
                elif mac in found:
                    found.pop(mac, None)
        missing = {d["mac"] for d in devices if d["mac"] not in found}
        if not missing or time.time() - start >= grace:
            break
        log.info("  终检：还有 %d 台未确认，%.0fs 后再查（剩余宽限 %.0fs）",
                 len(missing), poll, grace - (time.time() - start))
        time.sleep(poll)
    return found, missing


def sync_node_ips(cfg: dict, mac2ip: dict[str, str], path=None) -> list[tuple[str, str, str]]:
    """
    把设备的新 IP 写回配置（含首次补齐 MAC 字段）。

    IP 漂移之后如果不回写，下一次运行就会用过期 IP 去连、面板也会一直显示离线。
    返回 [(name, 旧IP, 新IP)] 变更列表。
    """
    changes: list[tuple[str, str, str]] = []
    dirty = False
    for node in cfg.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        mac = normalize_mac(node.get("mac"))
        if not mac:
            continue
        new_ip = mac2ip.get(mac)
        if not new_ip:
            continue
        old_ip = node.get("ip")
        if new_ip != old_ip:
            node["ip"] = new_ip
            changes.append((node.get("name") or new_ip, old_ip or "-", new_ip))
            dirty = True
    if dirty:
        save_config(cfg, path)
        for name, old, new in changes:
            log.info("  ↻ 配置已更新：%s %s → %s", name, old, new)
    return changes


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
def resolve_nodes(nodes: list[dict], subnet: str | None = None,
                  verbose: bool = True) -> tuple[list[dict], list[str], list[tuple[str, str, str]], bool]:
    """
    把配置里的节点解析成「当前 IP + MAC」。两轮，避免互相干扰：

      第一轮：按配置里的 IP 逐个确认（顺带补齐 MAC / 型号）
      第二轮：对没连上的，扫一次网段，再按 MAC → 型号 → 名称线索依次认领

    为什么必须两轮：认领时要把「已经被别人占用的设备」排除掉，
    而第一轮还没跑完时，有些设备尚未登记，会导致歧义（例如 "Pro" 同时
    命中网关和 BE3600 Pro）。

    返回 (baseline, 失败描述列表, IP 变化列表, 是否需要写回配置)
    """
    claimed: set[str] = set()
    resolved: dict[int, dict] = {}
    failures: list[str] = []
    changes: list[tuple[str, str, str]] = []
    need_save = False

    def note_mac(node: dict, info: dict) -> None:
        nonlocal need_save
        mac = info.get("mac") or ""
        if mac and normalize_mac(node.get("mac")) != mac:
            node["mac"] = mac
            need_save = True
        if info.get("hardware") and node.get("hardware") != info["hardware"]:
            node["hardware"] = info["hardware"]
            need_save = True

    # ── 第一轮：按配置 IP 确认 ──
    for idx, node in enumerate(nodes):
        want = normalize_mac(node.get("mac"))
        info = identify(node["ip"], want or None)
        if info:
            note_mac(node, info)
            if info.get("mac"):
                claimed.add(info["mac"])
            resolved[idx] = info

    # ── 第二轮：对未解析的，扫网段后认领 ──
    pending = [i for i in range(len(nodes)) if i not in resolved]
    if pending:
        if verbose:
            log.info("  扫描网段，尝试找回 %d 台未响应的设备…", len(pending))
        scanned = scan_routers(subnet)
        for idx in pending:
            node = nodes[idx]
            want = normalize_mac(node.get("mac"))
            new_ip = None
            hit = None

            if want:                                    # ① 按 MAC 找
                found = scanned.get(want, {}).get("ip") or locate(want, None, subnet)
                if found:
                    hit = identify(found, want)
            if hit is None:                             # ② 按型号 / 名称线索认领
                adopted = adopt_by_hardware(node, claimed, scanned) or \
                          adopt_by_name_hint(node, claimed, scanned)
                if adopted:
                    hit = identify(adopted["ip"], adopted["mac"])
            if hit is None:
                failures.append(f"{node.get('name') or node['ip']} 找不到（配置 {node['ip']}）")
                continue

            new_ip = hit["ip"]
            if new_ip != node["ip"]:
                if verbose:
                    log.warning("  ↪ %s 已换 IP：%s → %s", node.get("name") or node["ip"],
                                node["ip"], new_ip)
                changes.append((node.get("name") or new_ip, node["ip"], new_ip))
                node["ip"] = new_ip
                need_save = True
            note_mac(node, hit)
            if hit.get("mac"):
                claimed.add(hit["mac"])
            resolved[idx] = hit

    baseline: list[dict] = []
    for idx, node in enumerate(nodes):
        info = resolved.get(idx)
        if not info:
            continue
        baseline.append({
            "mac": info.get("mac") or f"ip:{info['ip']}",
            "ip": node["ip"],
            "name": node.get("name") or info.get("name"),
            "hardware": info.get("hardware") or "",
            "gateway": bool(node.get("gateway")),
            "node": node,
            "info": info,
        })
    return baseline, failures, changes, need_save


def cmd_probe(cfg: dict) -> int:
    """
    只读预检：确认每台设备现在在哪、身份对不对。

    解析顺序：配置里的 IP → 按 MAC 找 → 按型号认领 → 按名称线索认领。
    顺带把 MAC / 型号写回配置，之后就以 MAC 为准，IP 漂移也不会误判。
    """
    log.info("═══ 预检（只读，不重启）═══")
    nodes = [n for n in (cfg.get("nodes") or []) if isinstance(n, dict) and n.get("ip")]
    if not nodes:
        log.error("配置里没有节点，请先在面板里添加")
        return 2

    baseline, failures, changes, need_save = resolve_nodes(nodes, cfg.get("subnet") or None)
    if need_save:
        save_config(cfg)

    by_ok = {b["ip"] for b in baseline}
    for b in baseline:
        ip = b["ip"]
        params = fetch_login_params(ip)
        algo = "-" if not params else ("SHA256" if params[1] == 1 else "SHA1")
        log.info("  ✓ %-16s %-24s ROM %-8s 登录 %-7s MAC %s",
                 ip, b["info"].get("name") or "?",
                 b["info"].get("firmware") or "?", algo, b["mac"])
    for node in nodes:
        if node["ip"] not in by_ok:
            log.error("  ✗ %-16s %s 找不到", node["ip"], node.get("name") or "")

    if changes:
        log.info("")
        for name, old, new in changes:
            log.info("  ↪ %s：%s → %s（配置已更新）", name, old, new)
    if need_save and not changes:
        log.info("  配置已更新（补齐 MAC / 型号）")

    log.info("预检结束：%d/%d 在线%s", len(baseline), len(nodes),
             f"，{len(changes)} 台 IP 已变化并已修正" if changes else "")
    return 0 if not failures else 1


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
    """
    全屋重启。整个流程以 **MAC 为设备身份**，IP 只作为「上次在哪」的提示。

    步骤：
      1. 建立身份基线：逐台确认 MAC（首次运行会把 MAC 写进配置）
      2. 按阶段重启（先子节点，后网关），每台发送前按 MAC 重新定位当前 IP
      3. 掉线判定：该 MAC 不再在原 IP 应答，连续 2 次确认
      4. 回线判定：按 MAC 在任意 IP 上找到它，连续 2 次、IP 稳定才算恢复
      5. 终检：宽限期内反复确认，避免把「还在启动」误判成「失败」
      6. IP 变化回写配置，并写进通知
    """
    nodes = [n for n in (cfg.get("nodes") or []) if isinstance(n, dict) and n.get("ip")]
    if not nodes:
        log.error("配置里没有有效节点")
        return 2

    if only is not None:
        # 必须是精确的 IP 列表：传字符串会让 `ip in only` 退化成子串匹配
        if isinstance(only, str):
            only = [only]
        wanted = {str(x).strip() for x in only if str(x).strip()}
        if not wanted:
            log.error("--only 后面必须跟至少一个 IP")
            return 2
        # 支持用「配置里的 IP」或「设备当前的 IP」指定；解析不到的当前 IP 再按 MAC 兜底
        matched = [n for n in nodes if n.get("ip") in wanted]
        if not matched:
            for ip in wanted:
                hit = identify(ip)          # 这个 IP 上是什么设备
                if hit and hit.get("mac"):
                    matched += [n for n in nodes
                                if normalize_mac(n.get("mac")) == hit["mac"] and n not in matched]
        nodes = matched
        if not nodes:
            log.error("--only 指定的 IP 无法对应到任何配置里的设备：%s", ", ".join(sorted(wanted)))
            return 2

    password = read_password(cfg)
    if not password:
        return 2

    timing = cfg.get("timing") or {}
    interval = float(timing.get("reboot_interval", 2))
    down_timeout = float(timing.get("down_timeout", 120))
    recover_timeout = float(timing.get("recover_timeout", 600))
    poll = float(timing.get("recover_poll", 10))
    confirm = int(timing.get("verify_confirm", 2))
    grace = float(timing.get("final_grace", 180))
    subnet = cfg.get("subnet") or None

    report: list[str] = []
    failures: list[str] = []
    ip_changes: list[tuple[str, str, str]] = []

    # ── 1. 建立身份基线（复用两轮解析，IP 漂移会被自动纠正）──
    log.info("═══ 建立设备身份基线（以 MAC 为准）═══")
    baseline, unresolved, resolved_changes, need_save = resolve_nodes(nodes, subnet)
    for node in nodes:
        if node["ip"] not in {b["ip"] for b in baseline}:
            name = node.get("name") or node["ip"]
            log.error("  ✗ %s 找不到设备", name)
            failures.append(f"{name} 基线阶段离线")
            report.append(f"{name}：基线阶段离线，跳过")
    for name, old, new in resolved_changes:
        log.info("  ↪ %s：%s → %s", name, old, new)
        ip_changes.append((name, old, new))
    for b in baseline:
        log.info("  ✓ %-16s MAC %-20s %s", b["ip"], b["mac"], b["name"])
    if need_save:
        save_config(cfg)
        log.info("  已把 MAC / 型号写入配置（之后 IP 变化不影响判定）")

    if not baseline:
        log.error("没有可操作的设备，终止")
        return 2

    def run_stage(stage: list[dict], label: str) -> None:
        if not stage:
            return
        log.info("─── %s：%d 台 ───", label, len(stage))
        fired: list[dict] = []
        for dev in stage:
            # 发送前按 MAC 重新定位（上一阶段可能已经让它的 IP 变了）
            current = dev["ip"]
            if dev["mac"].startswith("ip:"):
                got = identify(current, None)
            else:
                found_ip = locate(dev["mac"], current, subnet)
                got = identify(found_ip, dev["mac"]) if found_ip else None
            if got is None:
                log.warning("  ! %s 找不到，跳过", dev["name"])
                report.append(f"{dev['name']}：重启前已失联")
                failures.append(f"{dev['name']} 重启前失联")
                continue
            if got["ip"] != current:
                log.info("  ↪ %s IP 变化：%s → %s", dev["name"], current, got["ip"])
                dev["ip"] = got["ip"]
                ip_changes.append((dev["name"], current, got["ip"]))
                dev["node"]["ip"] = got["ip"]
                save_config(cfg)

            token = login(got["ip"], password)
            if not token or not send_reboot(got["ip"], token):
                failures.append(f"{dev['name']} 重启指令失败")
                report.append(f"{dev['name']}：重启指令失败")
                continue
            fired.append(dev)
            time.sleep(interval)

        if not fired:
            return

        # 掉线确认
        down, _ = wait_down(fired, timeout=down_timeout, poll=5, confirm=confirm)
        for dev in fired:
            if dev["mac"] in down:
                continue
            if dev["mac"].startswith("ip:"):
                # 没有 MAC 的设备退化成 IP 判断
                if probe(dev["ip"]) is None:
                    continue
            log.warning("  ! %s 未观察到下线（指令可能未生效）", dev["name"])
            failures.append(f"{dev['name']} 未观察到下线")

        # 回线确认（按 MAC 找）
        up, missing = wait_up(fired, timeout=recover_timeout, poll=poll,
                              confirm=confirm, subnet=subnet)
        for dev in fired:
            mac = dev["mac"]
            if mac in up:
                info = up[mac]
                moved = info.get("moved_from")
                suffix = f"（IP 变为 {info['ip']}）" if moved else ""
                report.append(f"{dev['name']}：{info['elapsed']:.0f}s 回线{suffix}")
                if moved:
                    ip_changes.append((dev["name"], moved, info["ip"]))
                    dev["node"]["ip"] = info["ip"]
                dev["ip"] = info["ip"]
            else:
                report.append(f"{dev['name']}：⚠ {recover_timeout:.0f}s 内未回线")
                failures.append(f"{dev['name']} 未回线")

    log.info("═══ 开始重启（%d 台）═══", len(baseline))
    run_stage([b for b in baseline if not b["gateway"]], "第一阶段：子节点")
    gw = [b for b in baseline if b["gateway"]]
    if gw:
        time.sleep(5)
        run_stage(gw, "第二阶段：主路由（网关）")

    # ── 终检（宽限期）──
    log.info("═══ 终检（宽限 %.0fs，按 MAC 确认）═══", grace)
    final, missing = verify_all(baseline, grace=grace, poll=15, subnet=subnet)
    if missing:
        names = [b["name"] for b in baseline if b["mac"] in missing]
        log.error("终检仍未确认在线：%s", "、".join(names))
        failures.extend(f"{n} 终检未在线" for n in names)
    else:
        log.info("终检通过：全部 %d 台在线", len(baseline))
        for b in baseline:
            new_ip = final.get(b["mac"])
            if new_ip and new_ip != b["node"].get("ip"):
                b["node"]["ip"] = new_ip

    # ── IP 变化回写配置 ──
    if cfg.get("auto_update_ips", True):
        auto_changes = sync_node_ips(cfg, {b["mac"]: final.get(b["mac"], b["ip"]) for b in baseline})
        for name, old, new in auto_changes:
            if (name, old, new) not in ip_changes:
                ip_changes.append((name, old, new))
    else:
        save_config(cfg)

    success = not failures
    title = "✅ 小米 Mesh 定时重启完成" if success else "⚠️ 小米 Mesh 定时重启有异常"
    lines = [f"{time.strftime('%Y-%m-%d %H:%M')} 全屋路由重启结果", ""]
    lines += report
    if ip_changes:
        uniq = list(dict.fromkeys(ip_changes))
        lines += ["", "IP 已变化（DHCP 重新分配，配置已自动更新）："]
        lines += [f"· {name}：{old} → {new}" for name, old, new in uniq]
    if failures:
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
               "  %(prog)s --only 192.168.1.20  只重启指定设备\n"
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
    ap.add_argument("-V", "--version", action="version",
                    version=f"MiRouterRestartHelper {project_version()}")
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
