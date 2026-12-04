#!/bin/bash
# ============================================================
#  硬件加速试验版（不影响已安装版本）
#
#  安装包的 flatpak-metadata 里写死了三行，强制 WebKit 走软件渲染：
#      LIBGL_ALWAYS_SOFTWARE=1
#      WEBKIT_DISABLE_COMPOSITING_MODE=1
#      GDK_GL=disable
#  这台机器是 Glenfly Arise1020（arise 驱动），当初多半是因为驱动
#  有问题才这么锁的。但如果驱动现在可用，开回硬件加速对
#  canvas 正文渲染（微信读书正文就是画在 canvas 上）会有明显提升。
#
#  这个脚本只是把这三个变量去掉，其余完全一样，用来做 A/B 对比：
#    ./run-dev.sh     软件渲染（现状）
#    ./run-gpu.sh     硬件加速（试验）
#
#  如果出现花屏、黑块、闪退，就说明驱动确实不行，继续用 run-dev.sh。
# ============================================================
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
APP_ID="com.user.wereadautoread"

exec /usr/bin/flatpak run \
  --command=env \
  "$APP_ID" \
  -u LIBGL_ALWAYS_SOFTWARE \
  -u WEBKIT_DISABLE_COMPOSITING_MODE \
  -u GDK_GL \
  python3 "$HERE/weread-auto.py" "$@"
