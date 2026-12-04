# 更新日志

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.3.7] - 2026-12-04

改为显示**微信读书官方**记录的阅读时长。

### 背景

1.3.6 的柱状图用的是本机估算：只在「运行中 + 窗口可见」时按秒累加。
这跟微信读书 App 里看到的数字必然对不上 —— 微信的计时是它自己每 30 秒
上报一次 `rt=30` 累计出来的，口径（可见性判定、休眠、卡顿）都不一样。

### 做法：接官方 Skills API

微信读书开放了只读的 Agent 网关，可以直接拿到官方的阅读统计：

```
POST https://i.weread.qq.com/api/agent/gateway
Authorization: Bearer wrk-xxxx
{"api_name":"/readdata/detail","mode":"weekly","baseTime":0,"skill_version":"1.0.3"}
```

回包：
- `readTimes` —— 对象，key 是当天 00:00 时间戳，value 是秒数（本周按天分桶）
- `totalReadTime` —— 本周总秒数
- `baseTime` —— 服务端归一化后的本周一 00:00

### 界面

柱状图**下方**加了一张小卡片：「官方阅读时长」+ 输入框 + `⟳` 按钮。
（图在上、输入在下——侧栏越往下越次要，填 Key 是一次性的事。）
Key 从 `https://weread.qq.com/r/weread-skills` 获取（形如 `wrk-` 开头）。

- 填了 Key：柱状图显示官方数据，tooltip 标注「（官方）」
- 没填 / 拉取失败：自动退回本机估算，tooltip 标注「（本机估算）」

### 细节

- 请求放在**后台线程**，网络慢也不卡界面；每 10 分钟自动同步一次
- `errcode` 非 0 也按失败处理（网关有时 HTTP 200 但业务报错）
- 401/403 提示「Key 无效或已过期」
- `_save_cfg` 会带上 Key；优先读输入框当前内容，避免改其他设置时把刚粘的 Key 冲掉


### 打包

新增 `packaging/rebuild-flatpak.sh`：把 `src/` 的改动就地覆盖进已安装的
flatpak（秒级、不需要 SDK、不动数据目录）。之前的流程是手工 cp，
容易漏文件也没法校验，现在带 md5 比对和 dry-run。

另加 `packaging/com.user.wereadautoread.json`（flatpak-builder manifest），
给需要从零构建的场合用。

## [1.3.6] - 2026-12-04

新增：侧栏「本周阅读时长」柱状图（扁长样式，柱顶标时长）。

### 样式

放在控制面板最底部、状态卡片下面，占满侧栏宽度（约 206×84）。
七根柱子对应周一~周日，柱顶直接标紧凑时长（`45m` / `8.8h`），
下面一行周几。最高的一根深蓝、其余浅蓝，今天那根标签用蓝色。

不画 Y 轴刻度：侧栏只有 200px 宽，刻度会把柱子挤没，
而柱顶数字比刻度更直接。想知道精确时长把鼠标停在图上，
tooltip 会给出「本周共 X · 周三最多 Y」。

### 数据

`reading_stats.py` 新增 `week_seconds()`：按周一起算（与微信读书的
「本周」一致），返回 7 天秒数 + 今天索引。

### 实现要点

- 用 `Gtk.DrawingArea` + Cairo 手绘，没引入图表库
- 绘图逻辑拆成 `_paint_week(cr, W, H)`，不依赖控件实例 ——
  这样可以离屏渲染成 PNG 做验证，不用真开窗口
- 只在数值变化时 `queue_draw()`（跟着「今日阅读」大字的刷新走），
  不做定时重绘
- 空数据（本周还没读）画一行提示，而不是七根 0 高的柱子（看着像坏了）

## [1.3.5] - 2026-12-04

性能：治卡顿。打开、关闭、阅读三处都做了收敛，功能一个没动。

### 阅读发涩

网页里每 1.5 秒一轮的巡检（watchdog）是主因，里面有几件很贵的事，
原来全按同一频率在跑：

| 原来 | 现在 | 为什么贵 |
|---|---|---|
| 每轮都 `refreshLook()`（4 次 `querySelectorAll` + 逐节点写 `style.color`） | 每 2 轮（约 3 秒）一次，且**只在值不同时才写** | 重复写同一个内联值仍会把样式标脏，触发全页重算；软件渲染下就是一次看得见的顿 |
| 每轮 `isLoginPage()` → `bodyText()` → `body.innerText` | 降到每 2 轮一次；`bodyText` 缓存 500ms → 5000ms | `innerText` 会强制一次布局，是整轮里最贵的一步 |
| 每轮 `canvasFingerprint()`（`drawImage` + `getImageData`） | 缓存 1500ms → 6000ms，取样 12×12 → 6×6 | `getImageData` 是 GPU 回读，微信读书正文本身就是 canvas |
| 巡检间隔 1000ms | 1500ms | 翻页由 tick 自己的 setTimeout 驱动，watchdog 只是兜底 |

### 关闭慢

`quit_app()` 里 `hide()` 只是把请求排进队列，主循环忙的时候这一帧不会立刻
画出来 —— 用户看到的就是"点了关闭窗口还在"。现在 `hide()` 后立刻把事件队列
跑空（`_pump_events()`，有 200 轮上限防死循环）。

退出时在 `quit()` 之后直接 `os._exit(0)`：`quit()` 只是让主循环退出，
之后 Python 还要跑 WebKit/GTK 析构（Web/Network/GPU 三个子进程逐个回收），
软件渲染下能拖好几秒，期间任务栏图标一直挂着。设置和统计此前已落盘。

### 打开慢

`Gtk.StatusIcon` 要跟面板做一轮 XEmbed 握手，在 flatpak + UKUI 下可能卡住
几十上百毫秒，而它跟首屏毫无关系。改为窗口显示后用 `GLib.idle_add`
建托盘（`_init_tray_soon()`）。

### 另外发现（未改，需要你决策）

`packaging/flatpak-metadata` 里写死了三行，**强制 WebKit 走软件渲染**：

```
LIBGL_ALWAYS_SOFTWARE=1
WEBKIT_DISABLE_COMPOSITING_MODE=1
GDK_GL=disable
```

这台机器是 Glenfly Arise1020（`arise` 驱动）。当初锁软渲染多半是因为驱动
有问题。但 `devices=dri` 是开着的，如果驱动现在可用，开回硬件加速对
canvas 正文渲染会有数量级的提升。

为此加了 `src/run-gpu.sh` 做 A/B 对比（只是把这三个变量去掉，其余不变）：

```bash
./run-dev.sh   # 软件渲染（现状）
./run-gpu.sh   # 硬件加速（试验）
```

花屏/黑块/闪退 = 驱动确实不行，继续用软的。

### 附带

新增 `src/run-dev.sh`：用已安装的 flatpak 运行时直接跑本目录源码。
flatpak 安装后的文件是只读的（不可变部署），改完没法直接覆盖，
重新 `flatpak-builder` 一次要好几分钟，调小改动不值当。

```bash
cd src && ./run-dev.sh
```

## [1.3.4] - 2026-12-02

修复：全屏状态进入后台计时后，恢复时不能回到全屏。

### 问题

F11 全屏的窗口进「后台计时」，退出后只变回一块大窗口，不是全屏。

原因：保存状态时只记了 `max`（最大化），**没记全屏**。而全屏 ≠ 最大化——
实测 `is_maximized()` 在全屏时返回 `False`，于是恢复时走了 `resize` 分支。

```
全屏后  full=1 max=0  is_maximized()=False
```

### 修复

- 保存时增加 `full` 字段（`window_fullscreen()` 读 `_NET_WM_STATE_FULLSCREEN`）
- 恢复优先级：**全屏 > 最大化 > 原尺寸+位置**
  全屏必须最先判断，混在 maximize 里会退化成「一块大窗口」。

### 顺带加固

`max` 的判断也从 `win.is_maximized()` 换成 `window_maximized()`（读 WM 的
`_NET_WM_STATE`）——和 `Gdk.Window.get_state()` 一样，GTK 的状态查询可能
读到内部缓存。实测四个窗口（两个最大化、两个普通）全部判断正确。

## [1.3.3] - 2026-12-02

换上设计好的应用图标。

### 变更

- **窗口图标和托盘图标**从主题里的 `accessories-text-editor`（通用文本编辑器，
  和微信读书毫无关系）换成**设计好的图标**：橙色圆角背景 + 打开的书 +
  右上角闹钟，寓意"到点自动阅读"。

### 新增

- `app_icon_path()`：按固定顺序找图标文件
  1. flatpak 内 `../share/icons/hicolor/256x256/apps/com.user.wereadautoread.png`
  2. 仓库 `src/icons/weread.png`
  3. 都找不到回退 `set_icon_name("com.user.wereadautoread")`

  用 `set_icon_from_file()` 而不是 `set_icon_name()`，因为图标不在系统主题里，
  按名字找不到。
- `src/icons/weread.png` —— 图标本体（256×256）
- `src/icons/preview-effect.png` —— 设计稿效果图（600×690）

## [1.3.2] - 2026-12-02

后台计时窗口改为「防最小化，不置顶」—— 可被其他窗口覆盖，但绝不缩到任务栏。

### 变更

- **撤掉 v1.3.0 的置顶**（`keep_above`）：用户明确说「可以被其他窗口覆盖」，
  置顶反而会挡住别的窗口。z-order 回到 `keep_below`（可被覆盖）。
- **改成主动防最小化**：每秒检查窗口是否被最小化，一旦发现立刻拉回。
  覆盖「显示桌面」（WM 批量最小化）和 Alt+F9 之类的途径。

### 新增

- `window_iconified(win)`：读窗口的 `WM_STATE` 判断是否最小化
  （`0=Withdrawn 1=Normal 3=Iconic`）。

### 为什么不用 `Gdk.Window.get_state()`

实测它返回的是 GDK 内部缓存，`iconify()` 之后仍是旧值，不反映 WM 的真实状态。
（代码里 `_is_fullscreen` 那段注释也提到过同样的问题。）
`WM_STATE` 是 ICCCM 标准属性、由窗口管理器写入，可靠。

实测对照 `xprop`：Normal→False、Iconic→True，全部一致。

## [1.3.1] - 2026-12-02

撤回 v1.2.0 的「任务栏去图标」改动，「⤓ 后台阅读」恢复最小化占任务栏。

### 变更

- **「⤓ 后台阅读」从 `withdraw()` 改回 `iconify()`**：窗口最小化后任务栏
  留图标，点它就能回来。撤回了 v1.2.0 里"退到托盘、任务栏不留图标"的行为。
- **托盘图标保留**：单击 = 最小化/恢复切换，右键 = 显示窗口 / 彻底退出。
  任务栏和托盘两边都能把窗口叫回来。
- v1.3.0 的「显示桌面时自动置顶」**不变**。

### 计时行为

仍然不变：「⤓ 后台阅读」只翻页**不计时**，攒时长仍用「后台计时」模式。

## [1.3.0] - 2026-12-02

后台计时的小窗在「显示桌面」时不再被遮住。

### 修复

- **点「显示桌面」后小窗看不见**：后台计时的窗口是 `keep_below`（置底），
  平时藏在别的窗口后面是对的，但用户点「显示桌面」时别的窗口都撤了，
  这小窗却因为仍在置底被随后的东西盖住，看着像消失了。
  现在每秒看一眼根窗口的 `_NET_SHOWING_DESKTOP`：
  **正在显示桌面就临时置顶**（`keep_above`），恢复后再置回置底。
  轮询只在后台模式下开，退出即停，正常阅读不浪费。

### 实现说明

判断「是否在显示桌面」用 ctypes 直调 Xlib 读 `_NET_SHOWING_DESKTOP`：

| 做法 | 为什么不用 |
|---|---|
| `Gdk.property_get` | PyGObject 里签名不兼容，传参直接 `TypeError` |
| `subprocess` 调 `xprop` | 每秒 fork 一次；flatpak 沙箱里未必有 `xprop` |

ctypes 版本装了静默的 `XSetErrorHandler`，属性不存在/窗口已消失这类
X 错误只返回 `None`（等价"不在显示桌面"），绝不影响阅读主流程。

实测对照 `xprop -root _NET_SHOWING_DESKTOP`：`1` ↔ `True`、`0` ↔ `False`，
两种状态都一致。

## [1.2.0] - 2026-12-02

「⤓ 后台阅读」改走系统托盘，不再在任务栏留图标。

### 变更

- **「⤓ 后台阅读」从 `iconify()` 改为 `withdraw()`**：窗口从任务栏完全消失，
  只留系统托盘图标（单击恢复/隐藏，右键菜单：显示窗口 / 彻底退出）。
  **计时行为不变**——仍然只翻页不计时（要攒时长仍用「后台计时」模式）。

### 新增

- **系统托盘图标**（`Gtk.StatusIcon`）：单击 = 恢复/隐藏切换，右键 = 菜单
- `do_activate` 里初始化托盘；`_restore_window()` 增加从 withdraw 状态拉回的 `gw.show()`

### 为什么不用 `SKIP_TASKBAR`

排查 UKUI panel 的插件后确认：

| 组件 | 行为 |
|---|---|
| `_NET_WM_STATE_SKIP_TASKBAR` | **`libtaskbar.so` 完全不读**，设了没用 |
| `panel.conf` 的 `hideApp=` | 是 `libstatusnotifier.so` 读的，控制**托盘**，不管任务栏 |
| `_NET_WM_WINDOW_TYPE` 改 UTILITY | 实测也无效（`acceptWindow()` 走 `windowType`，但不按这个过滤） |

唯一有效的是 **`Gdk.Window.withdraw()`**（X 层 unmap）——实测 `xdotool windowunmap`
后任务栏图标立刻消失。注意 `Gtk.Window` **没有** `withdraw()`，必须走 `Gdk.Window`。

### 顺带修正一处旧结论

代码注释里写「`Gtk.Application` 在最后一个窗口消失后会自动退出，`hold()` 也拦不住」。
实测用 Xvfb 验证：**`hold()` 能拦住**，前提是配 `withdraw()` 而不是 `hide()`。

## [1.1.0] - 2026-12-01

修掉两个直接影响使用的问题（读完卡死、时长虚高），并新增「后台计时」模式。

### 新增

- **后台计时模式**（`59f302c` / `8ee6b6f`）：窗口缩成 360×120 贴右下角、置于其他窗口下方，
  微信照常累计阅读时长。尺寸取 120 高是因为微信用到页面**实际可见尺寸**判定：
  实测窗口高 105px（视口 6px）时上报归零，120px（视口 21px）恢复正常。
  - 进入时隐藏标题栏装饰与侧栏，标题显示「后台计时中 · 微信照常计时」
  - 退出时还原窗口尺寸、位置与最大化状态
  - 状态存入 `settings.json` 的 `bg_mode`，下次启动自动进入
- **标题栏图标按钮**（`ec6116e`）：时钟图标紧贴最小化按钮左边，开启态高亮；
  与侧栏复选框双向同步

### 修复

- **读完一本书后卡在「全书完」不再换书**（`b56e7fe`）
  - 原因：末页正文画在 canvas 上，`body.innerText` 只有百来字且不含「全书完」；
    页面又有「微信读书推荐值」「加入书架」、正文容器几乎没有 `<p>`，
    被 `isBookDetailPage()` 误判成书籍详情页，`isFinished()` 的保护条件永远不成立，
    `stuck` 涨到 20 也不触发换书
  - 修法：① 页面出现结束标记、或 reader 路由下有可用翻页控件，直接判为正文页；
    ② 新增 canvas 像素指纹兜底——翻页前后完全一致且连续 3 轮，判定已到末页
- **阅读时长虚高数倍**（`138fa5b`）
  - 原因：微信只在 `visibilityState === 'visible'` 时计时，窗口最小化后**完全不记**；
    本工具按进程墙钟累加，窗口在后台时照算，界面显示比手机端高出数倍
  - 修法：统计口径加入 `visible` 条件，与微信对齐；状态栏在不可见时明确提示
    「窗口在后台 · 微信不计时长」

### 变更

- 标题栏由系统装饰（SSD）改为 `Gtk.HeaderBar` 自绘（CSD），以便在窗口按钮左侧
  放置自定义控件
- `status()` 新增 `visible` 字段，供宿主同步统计口径

### 实测数据（供排查参考）

在 6.5 分钟窗口内对比微信 `/web/book/read` 上报与服务端 `book.readingTime`：

| 窗口状态 | 上报次数 | 服务端计时 |
|---|---|---|
| 最小化 | 0 | 不涨（451 → 451） |
| 可见 | 每 30 秒 1 次，`rt=30` | 正常累计 |
| 被最大化窗口完全盖住 | 每 30 秒 1 次，`rt=30` | 正常累计 |

结论：可见时是 1:1 按秒计，不打折；「被遮挡」不影响计时，只有「最小化」会中断。

## [1.0.0] - 2026-11-30

首个发布版本（`c18f675`）。

### 功能

- 自动翻页：间隔可调，默认 20 秒并带 ±3 秒随机抖动
- 无人值守：自动找书、进入正文、读完换书
- 读完换书：按首页「猜你喜欢」从左到右逐本阅读，本批读完自动换一批
- 时间窗：只在设定时段内阅读，支持跨午夜
- 本地书架：导入 TXT / EPUB / PDF / MOBI / DOC / DOCX 并转换为微信读书风格 HTML
- 扫码登录：内嵌 WebView 登录，Cookie 持久化
- 阅读统计：按天记录时长
- 沉浸模式：隐藏控制台与网页侧栏
- 后台续跑：窗口被遮挡时由宿主轮询兜底翻页
