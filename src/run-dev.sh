#!/bin/bash
# ============================================================
#  开发运行器：用已安装的 flatpak 运行时，直接跑本目录的源码
#
#  为什么需要它：flatpak 安装后的文件是只读的（不可变部署），
#  改完代码没法直接覆盖。重新 flatpak-builder 打包一次要好几分钟，
#  调一个小改动不值当。这个脚本借运行时自带的 gi / WebKit，
#  跑你正在改的那份源码，改完存盘重启即可生效。
#
#  用法：./run-dev.sh
# ============================================================
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
APP_ID="com.user.wereadautoread"

if [ ! -f "$HERE/weread-auto.py" ]; then
  echo "✗ 没找到 weread-auto.py（脚本需和源码同目录）" >&2
  exit 1
fi

exec /usr/bin/flatpak run \
  --command=python3 \
  "$APP_ID" \
  "$HERE/weread-auto.py" "$@"
