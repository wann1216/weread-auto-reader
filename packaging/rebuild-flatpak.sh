#!/bin/bash
# ============================================================
#  把 src/ 的最新代码装进「已安装的 flatpak」（原地更新）
#
#  为什么需要这个脚本：
#  flatpak 安装后的文件属于不可变部署，`flatpak update` 会覆盖它；
#  而正经重新打包需要 org.gnome.Sdk + 能跑 flatpak build-export 的环境，
#  改一行代码就打包一次太重。这个脚本走的是「直接覆盖部署目录里的文件」，
#  秒级生效，数据目录（登录态/统计/本地书）完全不碰。
#
#  用法：
#      ./packaging/rebuild-flatpak.sh            # 覆盖安装
#      ./packaging/rebuild-flatpak.sh --dry-run  # 只比对，不写入
#
#  ⚠️ 这是「原地改」，部署的 commit 校验和会过期。
#     将来 `flatpak update` 或 `flatpak repair` 会把程序文件还原成旧版。
#     真要长期维护，用同目录下的 com.user.wereadautoread.json 重新打包：
#         flatpak-builder --user --install --force-clean build-dir \
#             packaging/com.user.wereadautoread.json
# ============================================================
set -euo pipefail

APP_ID="com.user.wereadautoread"
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$HERE/../src"
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

# 已安装部署的路径（current/active 是指向具体 commit 的软链）
DEPLOY="$HOME/.local/share/flatpak/app/$APP_ID/current/active/files/bin"

if [ ! -d "$DEPLOY" ]; then
  echo "✗ 没找到已安装的应用：$DEPLOY" >&2
  echo "  先装一次：flatpak install --user ./repo $APP_ID" >&2
  exit 1
fi

echo "部署目录: $DEPLOY"
echo "源码目录: $SRC"
echo

# 要同步的文件（只放程序本体，不放 run-dev.sh 这类开发脚本）
FILES=(weread-auto.py auto_reader.js reading_stats.py book_convert.py)

fail=0
for f in "${FILES[@]}"; do
  s="$SRC/$f"
  d="$DEPLOY/$f"
  if [ ! -f "$s" ]; then
    echo "  ✗ 源码缺失: $f"; fail=1; continue
  fi
  a=$(md5sum "$s" | cut -d' ' -f1)
  b=""
  [ -f "$d" ] && b=$(md5sum "$d" | cut -d' ' -f1)
  if [ "$a" = "$b" ]; then
    echo "  = $f（一致）"
    continue
  fi
  if [ "$DRY" = "1" ]; then
    echo "  ~ $f（需要更新）"
    continue
  fi
  cp "$s" "$d"
  chmod "$([ "$f" = "weread-auto.py" ] && echo 755 || echo 644)" "$d"
  echo "  ✓ $f 已更新"
done

# 图标（app_icon_path 会找 ../share/icons，也找 bin/icons）
if [ -f "$SRC/icons/weread.png" ] && [ "$DRY" = "0" ]; then
  mkdir -p "$DEPLOY/icons"
  cp "$SRC/icons/weread.png" "$DEPLOY/icons/weread.png"
  echo "  ✓ icons/weread.png"
fi

[ "$fail" = "1" ] && exit 1
[ "$DRY" = "1" ] && { echo; echo "（dry-run，未写入）"; exit 0; }

# 收尾校验：确认部署里的文件确实等于源码
echo
echo "校验："
bad=0
for f in "${FILES[@]}"; do
  a=$(md5sum "$SRC/$f" | cut -d' ' -f1)
  b=$(md5sum "$DEPLOY/$f" | cut -d' ' -f1)
  if [ "$a" != "$b" ]; then echo "  ✗ $f 不一致"; bad=1; fi
done
[ "$bad" = "0" ] && echo "  ✓ 全部一致"

# 清掉历史遗留的备份文件（早期手动改代码留下的 *.bak-*）
n=$(find "$DEPLOY" -maxdepth 1 -name "*.bak*" | wc -l)
if [ "$n" -gt 0 ]; then
  find "$DEPLOY" -maxdepth 1 -name "*.bak*" -delete
  echo "  ✓ 清掉 $n 个历史备份文件"
fi

echo
echo "完成。重新打开应用即可生效（若已在运行，先按 Q 退出）。"
