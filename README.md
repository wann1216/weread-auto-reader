# 微信读书自动阅读（Weread Auto Reader）

登录微信读书网页版，按设定间隔自动翻页，读完后自动从首页「猜你喜欢」继续下一本——桌面端的无人值守阅读工具。

![GTK3](https://img.shields.io/badge/UI-GTK3-blue) ![Python](https://img.shields.io/badge/Python-3.x-blue) ![Flatpak](https://img.shields.io/badge/Packaging-Flatpak-green) ![Version](https://img.shields.io/badge/version-1.0.0-brightgreen)

## 功能

- **自动翻页**：间隔可调（默认 20 秒，±3 秒随机抖动），模拟自然阅读节奏
- **无人值守**：自动找书、进入正文、读完换书，全程无需人工干预
- **读完换书**：按首页「猜你喜欢」从左到右逐本阅读，本批读完后自动「换一批」继续
- **时间窗**：只在设定时段内自动阅读（支持跨午夜），离开时段自动暂停
- **本地书架**：导入 TXT / EPUB / PDF，转换为微信读书风格 HTML 离线阅读
- **扫码登录**：内嵌 WebView 扫码登录，Cookie 持久化，重启不掉登录态
- **阅读统计**：按天记录阅读时长与翻页数
- **后台阅读**：控制面板「⤓ 后台阅读」最小化到后台继续翻页；点窗口 X 则彻底退出
- **沉浸模式**：一键隐藏控制台与网页侧栏，只看正文

## 界面

| 控件 | 作用 |
|---|---|
| `▶ 开始自动阅读` | 开始 / 恢复自动翻页 |
| `⏸ 暂停 / 继续` | 暂停或继续（暂停不计入阅读时长） |
| `⏹ 停止` | 停止自动阅读，交还控制权 |
| `⤓ 后台阅读` | 隐藏窗口到后台，继续自动翻页 |
| `← 上一页` / `⟶` / `⌂ 首页` | 手动翻页与回首页 |
| `＋ 导入` | 导入本地 TXT / EPUB / PDF |
| `📚 我的书` | 本地书架，支持从书架删除 |
| `隐藏控制台` | 沉浸模式：只看正文 |

- **基准间隔（秒）**：每页停留时间，实际间隔在此基础上 ±3 秒随机
- **仅在我设定的时间段自动阅读**：默认 08:00–22:00，支持跨午夜（如 22:00–06:00）

## 架构

```
src/
├── weread-auto.py     # 主程序：GTK3 窗口 + WebKit2 WebView + 状态轮询
├── auto_reader.js     # 注入网页的自动阅读引擎：翻页 / 找书 / 换书 / 看门狗
├── book_convert.py    # 本地书转换（TXT / EPUB / PDF → 微信读书风格 HTML）
└── reading_stats.py   # 阅读时长统计（按天落盘）
packaging/
├── flatpak-metadata   # Flatpak 打包元数据
└── weread-auto.desktop
```

- **宿主层（Python / GTK）**：窗口、控制面板、每 2 秒轮询页面状态、向页面推送时段时钟
- **页面层（注入 JS）**：`window.__WR` 驱动翻页与换书；看门狗每秒巡检；状态经 WebKit message handler 回传宿主
- **跨页面状态**：翻页计数、已读书目、最近在读书记录在 `localStorage` / `sessionStorage`，页面跳转与重启后仍有效

### 关键实现说明

**正文识别**：微信读书新版阅读器的正文绘制在 `<canvas>` 上，DOM 里取不到文字。因此「是否读完」不以文字长度判断，而是对 canvas 做 12×12 缩略像素指纹——翻页必然变化，点不动就完全不变，连续多轮不变即判定读完。

**换书流程**：读完 → 回首页 → 定位「猜你喜欢」区块 → 按「行 → 列」排序取左上第一本 → 排除刚读完的书与已读记录 → 跳转。已读记录持久化，避免在两本书之间来回跳。

**页面判定**：`/web/reader/` 路由且有翻页控件或 canvas 正文，即认定为阅读页。不以页面文案判断——正文页与详情页的文案高度重合。

**后台续跑**：窗口最小化后 WebKit 会节流 JS 定时器，由宿主轮询调用 `hostTick` 兜底，确保后台仍按间隔翻页。

## 构建 / 运行

依赖：Python 3、GTK3、WebKit2GTK-4.1、Flatpak runtime `org.gnome.Platform//51`

```bash
# 直接运行（开发）
python3 src/weread-auto.py
```

```bash
# Flatpak 构建
flatpak-builder --user --install build-dir packaging/flatpak-metadata
flatpak run com.user.wereadautoread
```

`book_convert.py` 的 PDF 转换依赖 `pypdf`：

```bash
pip install pypdf
```

## 使用流程

1. 启动应用，在内嵌网页中扫码登录微信读书
2. 在控制面板设定「基准间隔」与「时间段」
3. 点「▶ 开始自动阅读」——若当前不在正文页，会自动找一本书进入
4. 需要离开时点「⤓ 后台阅读」，程序会在后台继续翻页；点窗口 X 则彻底退出
5. 读完全书后自动回首页，从「猜你喜欢」左上第一本继续

## 已知限制

- 依赖微信读书网页版当前 DOM 结构；官方改版后可能需要适配选择器
- 正文为 canvas 渲染，因此无法提取文字内容，功能限于翻页与换书
- 阅读统计只统计自动阅读期间的时长
- 仅支持桌面 Linux（GTK3 + WebKit2GTK）

## 版本

**v1.0.0** — 首个发布版本。

## 说明

本项目仅用于个人学习与自动化阅读辅助，请遵守微信读书的服务条款。请勿用于商业用途或大规模抓取内容。
