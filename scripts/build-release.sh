#!/usr/bin/env bash
#
# 打发布包：把源码打成 tar.gz / zip，自动排除本机私有数据。
#
#   bash scripts/build-release.sh
#
# 产物在 dist/ 下。

set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

VERSION="$(cat VERSION 2>/dev/null || echo "0.0.0")"
NAME="MiRouterRestartHelper-${VERSION}"
DIST="dist"

say() { printf '\033[1;36m▸\033[0m %s\n' "$*"; }
ok()  { printf '\033[1;32m✓\033[0m %s\n' "$*"; }

# 绝对不打包的东西：本机配置、密码、账号、日志、缓存
EXCLUDES=(
  ".git" ".git/*"
  "config.yml"
  ".router-password"
  ".panel-auth.json"
  ".env" ".env.*"
  "logs" "logs/*"
  "__pycache__" "*/__pycache__" "*.pyc"
  "dist" "dist/*"
  "systemd/*.service" "systemd/*.timer"
  ".DS_Store"
)

say "打包 ${NAME}"
rm -rf "$DIST" && mkdir -p "$DIST"

TAR_ARGS=()
for e in "${EXCLUDES[@]}"; do TAR_ARGS+=(--exclude="$e"); done

tar -czf "$DIST/${NAME}.tar.gz" "${TAR_ARGS[@]}" -C "$DIR/.." "$(basename "$DIR")" \
  --transform "s,^$(basename "$DIR"),${NAME}," 2>/dev/null \
  || tar -czf "$DIST/${NAME}.tar.gz" "${TAR_ARGS[@]}" -C "$DIR" .

if command -v zip >/dev/null; then
  ( cd "$DIR" && zip -qr "${DIST}/${NAME}.zip" . -x "${EXCLUDES[@]}" )
else
  say "没有 zip 命令，跳过 zip 包"
fi

# 附上校验和
( cd "$DIST" && sha256sum ./*.tar.gz ./*.zip > SHA256SUMS 2>/dev/null || sha256sum ./*.tar.gz > SHA256SUMS )

echo
ok "打包完成"
ls -lh "$DIST"
echo
say "自检：确认包里没有敏感文件"
for f in config.yml .router-password .panel-auth.json .env; do
  if tar -tzf "$DIST/${NAME}.tar.gz" | grep -q "/${f}$"; then
    printf '\033[1;31m✗ 包里含有 %s，请检查排除规则！\033[0m\n' "$f" >&2
    exit 1
  fi
done
ok "干净，未包含任何本机私有数据"
