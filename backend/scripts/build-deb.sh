#!/usr/bin/env bash
# 构建 mobiledive 的 Debian 安装包（纯 Python，无需 debhelper）。
#
# 用法:
#   bash scripts/build-deb.sh              # 默认 arm64 -> dist/mobiledive_<version>_arm64.deb（当前 0.2.0）
#   ARCH=all bash scripts/build-deb.sh     # 架构无关包
#   ARCH=amd64 bash scripts/build-deb.sh   # 其他架构
#
# 依赖: dpkg-deb（Debian/Ubuntu 自带）、tar、gzip、coreutils。
# 可在 x86_64 机器上交叉“打包”出 arm64 的包，因为包内只有 Python 源码，不含二进制。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PKG="mobiledive"
VERSION="$(sed -n 's/^__version__ = "\([^"]*\)"/\1/p' "$ROOT/$PKG/__init__.py" | head -n 1)"
ARCH="${ARCH:-arm64}"
OUT_DIR="${OUT_DIR:-$ROOT/dist}"
STAGE="$ROOT/build/deb-root"
CONTROL="$STAGE/DEBIAN"

if [[ -z "$VERSION" ]]; then
  echo "无法从 $PKG/__init__.py 读取版本号" >&2
  exit 1
fi

if ! command -v dpkg-deb >/dev/null 2>&1; then
  echo "缺少 dpkg-deb：请在 Debian/Ubuntu（或装有 dpkg 的 WSL / chroot）里运行本脚本。" >&2
  exit 1
fi

rm -rf "$STAGE"
mkdir -p "$CONTROL" \
  "$STAGE/usr/bin" \
  "$STAGE/usr/lib/python3/dist-packages" \
  "$STAGE/usr/share/doc/$PKG" \
  "$STAGE/usr/share/man/man1"

# 1) Python 包 -> /usr/lib/python3/dist-packages/mobiledive
cp -a "$ROOT/$PKG" "$STAGE/usr/lib/python3/dist-packages/$PKG"
find "$STAGE/usr/lib/python3/dist-packages/$PKG" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$STAGE/usr/lib/python3/dist-packages/$PKG" -type f -name '*.py[co]' -delete

# 2) 启动脚本 -> /usr/bin/mobiledive
cat > "$STAGE/usr/bin/$PKG" <<'LAUNCHER'
#!/bin/sh
# mobiledive 启动器（Debian 包安装后 /usr/lib/python3/dist-packages 已在 sys.path 中）
exec python3 -m mobiledive "$@"
LAUNCHER
chmod 0755 "$STAGE/usr/bin/$PKG"

# 3) 文档 / 版权 / changelog / man
DOCDIR="$STAGE/usr/share/doc/$PKG"
cp "$ROOT/debian/copyright" "$DOCDIR/copyright"
gzip -9nc "$ROOT/README.md" > "$DOCDIR/README.md.gz"
gzip -9nc "$ROOT/LICENSE" > "$DOCDIR/LICENSE.gz"
gzip -9nc "$ROOT/debian/changelog" > "$DOCDIR/changelog.Debian.gz"
cp "$ROOT/debian/mobiledive.1" "$STAGE/usr/share/man/man1/$PKG.1"
gzip -9n "$STAGE/usr/share/man/man1/$PKG.1"

# 4) DEBIAN/control
INSTALLED_SIZE="$(du -sk "$STAGE" | cut -f1)"
cat > "$CONTROL/control" <<EOF
Package: $PKG
Version: $VERSION
Section: utils
Priority: optional
Architecture: $ARCH
Maintainer: mobiledive contributors <mobiledive@localhost>
Installed-Size: $INSTALLED_SIZE
Depends: python3 (>= 3.9), python3-pil
Recommends: ffmpeg, alsa-utils, espeak-ng
Suggests: android-tools-adb, util-linux
Description: Skydive-style voice and screen phone-operating agent
 Mobiledive streams the phone's primary display through scrcpy-server (no
 virtual display), asks an OpenAI-compatible vision model with streaming
 tool calling for the next action, requires confirmation for sensitive
 operations, and executes the action through the scrcpy stream backend
 (Android nsenter bridge), ADB, or a built-in mock device.  It records
 six-clock latency for every action and is tailored for arm64 Debian,
 including Debian chroot environments on Android tablets such as the
 Xiaomi Pad 5.
EOF
chmod 0644 "$CONTROL/control"

# 5) DEBIAN/md5sums
( cd "$STAGE" && find usr -type f -print0 | LC_ALL=C sort -z | xargs -0 md5sum ) > "$CONTROL/md5sums"
chmod 0644 "$CONTROL/md5sums"

# 6) 打包（--root-owner-group 让普通用户也能生成 root:root 属主的包）
mkdir -p "$OUT_DIR"
DEB="$OUT_DIR/${PKG}_${VERSION}_${ARCH}.deb"
rm -f "$DEB"
dpkg-deb --root-owner-group -Zxz --build "$STAGE" "$DEB" >/dev/null

echo "已生成: $DEB"
echo "大小: $(du -h "$DEB" | cut -f1)"
dpkg-deb --info "$DEB" | sed -n '1,26p'