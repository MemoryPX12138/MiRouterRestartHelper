#!/usr/bin/env bash
#
# MiRouterRestartHelper 一键安装脚本
#
#   bash install.sh                 装依赖 + 初始化配置（不装定时器）
#   bash install.sh --timer         额外安装 systemd 定时器
#   bash install.sh --panel-service 额外把面板装成开机自启的 systemd 服务
#
# 不会覆盖已存在的 config.yml 和 .router-password。
#
# 定时器默认不装：装了之后次日到点就会真的重启设备。
# 请先在面板里跑通「预检 → 试登录 → 单台重启」，确认无误后再 --timer。

set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

WITH_TIMER=0          # 默认不装：装了就真重启，必须先验证过
WITH_PANEL_SERVICE=0
for arg in "$@"; do
  case "$arg" in
    --timer) WITH_TIMER=1 ;;
    --no-timer) WITH_TIMER=0 ;;
    --panel-service) WITH_PANEL_SERVICE=1 ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数：$arg" >&2; exit 2 ;;
  esac
done

say() { printf '\033[1;36m▸\033[0m %s\n' "$*"; }
ok()  { printf '\033[1;32m✓\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m✗\033[0m %s\n' "$*" >&2; exit 1; }

# ── 1. 环境检查 ──
say "检查 Python 环境"
command -v python3 >/dev/null || die "没找到 python3"
PY_OK=$(python3 -c 'import sys; print(1 if sys.version_info >= (3,9) else 0)')
[ "$PY_OK" = "1" ] || die "需要 Python 3.9 或更高版本（当前：$(python3 -V 2>&1)）"
ok "$(python3 -V 2>&1)"

# ── 2. 依赖 ──
say "安装 Python 依赖"
if python3 -m pip install -r requirements.txt --quiet 2>/dev/null; then
  ok "依赖已就绪"
else
  python3 -m pip install -r requirements.txt --quiet --break-system-packages \
    || die "依赖安装失败，请手动执行：python3 -m pip install -r requirements.txt"
  ok "依赖已就绪"
fi

# ── 3. 配置文件 ──
if [ -f config.yml ]; then
  ok "config.yml 已存在，跳过"
else
  cp config.example.yml config.yml
  ok "已生成 config.yml（记得改里面的设备 IP）"
fi

# ── 4. 路由器密码 ──
if [ -s .router-password ]; then
  ok ".router-password 已存在，跳过"
else
  printf '请输入路由器管理密码（输入不显示）：'
  read -rs ROUTER_PWD
  echo
  [ -n "$ROUTER_PWD" ] || die "密码不能为空"
  printf '%s' "$ROUTER_PWD" > .router-password
  chmod 600 .router-password
  unset ROUTER_PWD
  ok "密码已保存到 .router-password（权限 600）"
fi

# ── 5. 面板服务（可选）──
if [ "$WITH_PANEL_SERVICE" = "1" ]; then
  say "安装面板 systemd 服务"
  UNIT="systemd/mi-router-restart-panel.service"
  mkdir -p systemd
  cat > "$UNIT" <<EOF
[Unit]
Description=MiRouterRestartHelper 设置面板
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$(id -un)
Group=$(id -gn)
ExecStart="$(command -v python3)" "$DIR/panel.py"
Restart=on-failure
RestartSec=5
SyslogIdentifier=mi-router-restart-panel

[Install]
WantedBy=multi-user.target
EOF
  sudo install -m 0644 "$UNIT" /etc/systemd/system/mi-router-restart-panel.service
  sudo systemctl daemon-reload
  sudo systemctl enable --now mi-router-restart-panel
  ok "面板服务已启动（systemctl status mi-router-restart-panel）"
fi

# ── 6. 定时器（可选）──
if [ "$WITH_TIMER" = "1" ]; then
  # 拦截「还没改配置就装定时器」：示例配置里的 IP 是占位值，
  # 但 192.168.31.1 恰好是小米路由器的出厂默认网关，很多人家里真是这个地址。
  # 不拦的话，clone 完直接跑一遍，次日 06:00 就会把人家真实网关重启掉。
  if grep -qE '^\s*-\s*ip:\s*192\.168\.31\.[123]\s*$' config.yml 2>/dev/null; then
    die "config.yml 里还是示例 IP（192.168.31.1/2/3），请先改成你自己的设备地址再装定时器"
  fi
  say "安装定时重启任务"
  if python3 mi_router_restart.py --install-timer; then
    ok "定时器已安装"
  else
    printf '\033[1;33m!\033[0m 定时器安装失败，可稍后在面板里点「安装定时器」重试\n'
  fi
else
  say "跳过定时器（默认行为）"
  echo "  确认设备都对了之后，执行下面任一方式再装："
  echo "    bash install.sh --timer"
  echo "    或面板里点「⏱ 安装定时器」"
fi

echo
ok "源码方式安装完成"
echo
echo "  提示：推荐优先使用 Docker 部署 —— 不用在宿主机装 Python、不用配 systemd，"
echo "        升级只需换镜像。详见 README 的「快速开始 · 方式一」。"
echo
echo "  启动面板：python3 panel.py"
echo "  面板地址：http://127.0.0.1:$(python3 -c "
import sys; sys.path.insert(0,'.')
try:
    import mi_router_restart as m
    print((m.load_config(None).get('panel') or {}).get('port', 17865))
except Exception:
    print(17865)
" 2>/dev/null || echo 17865)/"
