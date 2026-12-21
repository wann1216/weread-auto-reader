/* 微信读书自动阅读注入脚本
 * 由 Python 宿主通过 run_javascript 注入。
 * 提供 window.__WR 对象：start(sec) / pause() / stop() / setInterval(sec) / status()
 * 核心：方向键单次 keydown 翻页；快照判定是否卡住；检测到读完自动跳推荐第一本。
 */
(function () {
  if (window.__WR && window.__WR.__ready) return;

  var S = {
    running: false,
    seconds: 20,   // 默认 20 秒/页（用户要求；两版 Python 默认值与之一致）
    timer: null,
    pages: 0,
    stuck: 0,
    lastSnap: '',
    bookTitle: '',
    switching: false,
    // 阅读时间段（分钟数，0-1439）
    winEnabled: true,
    winStart: 0,
    winEnd: 0,
    winActive: null,        // 上次检测到的是否在时段内，null=尚未判定
    watchdog: null,
    // 无人值守：打开软件自动找书读、读完自动换下一本（默认关，登录后再开更安全）
    autoPilot: true,
    manualPause: false,
    halted: false,            // 用户点了“停止”：彻底接管，禁止任何自动跳转/开始
    gen: 0,                   // 跳转代次：stop 时 +1 让已排队的跳转失效
    hardStop: false,          // 持久停止：重载页面后仍需用户手动恢复
    lastFind: 0,
    __ready: true
  };

  // ---- 跨页面重载的熔断计数（存 localStorage，防"跳转→加载→再跳"死循环）----
  var TRIP_KEY = '__wr_jumps';
  var TRIP_WINDOW = 20000;     // 20 秒窗口
  var TRIP_MAX = 4;            // 窗口内超过 4 次跳转就熔断
  function bumpJump() {
    try {
      var now = Date.now();
      var rec = JSON.parse(localStorage.getItem(TRIP_KEY) || '[]');
      rec = rec.filter(function (t) { return now - t < TRIP_WINDOW; });
      rec.push(now);
      localStorage.setItem(TRIP_KEY, JSON.stringify(rec));
      if (rec.length >= TRIP_MAX) {
        // 熔断写分级标记 'trip'（自动熔断，冷却后自恢复），
        // 不再写 '1'（那是用户主动停止，必须手动恢复）
        localStorage.setItem('__wr_halted', 'trip');
        localStorage.setItem('__wr_trip_at', String(now));
        return true;   // 熔断
      }
    } catch (e) {}
    return false;
  }
  function resetJumps() {
    try { localStorage.removeItem(TRIP_KEY); } catch (e) {}
  }

  function log(msg) {
    try { console.log('[WR] ' + msg); } catch (e) {}
    try {
      if (window.webkit && window.webkit.messageHandlers &&
          window.webkit.messageHandlers.wrlog) {
        window.webkit.messageHandlers.wrlog.postMessage(String(msg));
      }
    } catch (e) {}
  }

  // 正文容器候选（按可靠性排序）。微信读书改版后 .readerContent 已不存在，
  // 现用 .readerChapterContent（内含 #preRenderContainer 渲染正文）。
  var CONTENT_SELS = [
    '.readerContent',              // 兼容旧结构
    '.readerChapterContent',       // 现版
    '#preRenderContainer',
    '.renderTargetContent',
    '.app_content .readerChapterContent'
  ];

  function contentEl() {
    for (var i = 0; i < CONTENT_SELS.length; i++) {
      var e = document.querySelector(CONTENT_SELS[i]);
      if (e) return e;
    }
    return null;
  }

  // body.innerText 每读一次都会触发一次同步布局。watchdog 每秒
  // 要读好几次（登录判定/介绍页/详情页/读完判定），软件渲染下就是周期性
  // 掉帧。缓存 500ms，登录检测最多延迟半秒，感知不到。
  var _bodyCache = { at: 0, txt: '' };
  function bodyText() {
    var now = Date.now();
    if (_bodyCache.txt && now - _bodyCache.at < 5000) return _bodyCache.txt;
    var t = (document.body && document.body.innerText) || '';
    _bodyCache.at = now; _bodyCache.txt = t;
    return t;
  }

  // 健壮的正文容器定位：站点改版也不至于恒等快照
  function target() {
    var s = contentEl();
    if (s && s.innerText && s.innerText.trim().length > 20) return s;
    var best = null, bl = 0;
    var nodes = document.querySelectorAll('div,section,article');
    for (var i = 0; i < nodes.length; i++) {
      var e = nodes[i];
      var t = e.innerText || '';
      if (t.length > bl && t.length < 20000 && e.offsetHeight > 200) {
        bl = t.length; best = e;
      }
    }
    return best || document.body;
  }

  // 视口内的正文文本 —— 真正的"当前页"。
  // 微信读书的正文有三种落点，必须按顺序试：
  //  ① .readerChapterContent 可见且有字 → 取视口内文字（最准）
  //  ② 正文被放进隐藏的 #preRenderContainer（display:none 时 innerText 为空，
  //     只能读 textContent，并剔除内联 <style>，否则快照里全是 CSS）
  //  ③ 兜底：页面上最大的可见块（老版本 DOM）
  // 直接用 contentEl() 会踩坑：它命中的往往只是"章节标题 + 上一页/下一页"
  // 那 19 个字，快照恒定 → 每本书读两分钟就误判读完乱跳书。
  var _visCache = { at: 0, txt: '', sig: '' };
  function viewportText(el) {
    var out = '';
    try {
      if (!el || !document.createTreeWalker) return '';
      var walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, null, false);
      var n, guard = 0;
      var vh = window.innerHeight || 0;
      while ((n = walker.nextNode()) && guard++ < 4000) {
        var p = n.parentElement;
        if (!p) continue;
        var r = p.getBoundingClientRect();
        if (r.bottom < 0 || r.top > vh) continue;
        if (r.width < 2 || r.height < 2) continue;
        var s = (n.nodeValue || '').trim();
        if (s) out += s;
      }
    } catch (e) { out = ''; }
    return out;
  }
  // 预渲染容器的纯正文（去掉 <style>/<script>）
  function preRenderText(pre) {
    try {
      var clone = pre.cloneNode(true);
      var junk = clone.querySelectorAll('style,script');
      for (var i = 0; i < junk.length; i++) {
        if (junk[i].parentNode) junk[i].parentNode.removeChild(junk[i]);
      }
      return (clone.textContent || '').replace(/[ \t\u3000]+/g, ' ').trim();
    } catch (e) { return ''; }
  }
  function visibleText() {
    var now = Date.now();
    if (_visCache.txt && now - _visCache.at < 800) return _visCache.txt;
    var txt = '';
    var c = contentEl();
    if (c) {
      var ci = 0;
      try { ci = (c.innerText || '').length; } catch (e) { ci = 0; }
      if (ci > 100) txt = viewportText(c);
    }
    if (txt.length < 50) {
      var pre = document.getElementById('preRenderContainer');
      if (pre) txt = preRenderText(pre);
    }
    if (txt.length < 50) txt = viewportText(target());
    _visCache.at = now; _visCache.txt = txt;
    return txt;
  }

  // 正文 canvas 的像素指纹。
  // 微信读书新版阅读器把正文画在 <canvas> 上（两栏各一块
  // 378x774），整页 innerText 只剩"章节标题/上一页/下一页"十几个字 ——
  // 所有基于文本的"读完"判定都会失真。像素指纹才是"当前页"的真值：
  // 翻页必变，点不动就不变。
  var _cvCache = { at: 0, fp: '' };
  function canvasFingerprint() {
    var now = Date.now();
    if (_cvCache.fp && now - _cvCache.at < 6000) return _cvCache.fp;
    var cs = document.querySelectorAll('canvas');
    if (!cs.length) { _cvCache.at = now; _cvCache.fp = ''; return ''; }
    var sig = '', used = 0;
    try {
      var tmp = document.createElement('canvas');
      tmp.width = 6; tmp.height = 6;
      var ctx = tmp.getContext('2d');
      for (var i = 0; i < cs.length && i < 4; i++) {
        var r = cs[i].getBoundingClientRect ? cs[i].getBoundingClientRect() : null;
        if (!r || r.width < 100 || r.height < 100) continue;
        ctx.clearRect(0, 0, 6, 6);
        ctx.drawImage(cs[i], 0, 0, 6, 6);
        var d = ctx.getImageData(0, 0, 6, 6).data;
        for (var j = 0; j < d.length; j += 8) {
          sig += String.fromCharCode(48 + (d[j] >> 4));
        }
        used++;
      }
    } catch (e) { _cvCache.at = now; _cvCache.fp = ''; return ''; }
    var out = used ? sig : '';
    _cvCache.at = now; _cvCache.fp = out;
    return out;
  }

  function snap() {
    var fp = canvasFingerprint();
    if (fp) return 'c|' + fp;
    var txt = visibleText();
    if (!txt) return '';
    // 指纹 = 长度 + 开头120字 + 结尾80字：翻页后即使开头连续，结尾通常已变化，
    // 显著降低"正文连续→误判卡住→误判读完跳走"的概率
    var head = txt.slice(0, 120);
    var tail = txt.length > 80 ? txt.slice(-80) : txt;
    return txt.length + '|' + head + '|' + tail;
  }

  function title() {
    var t = document.title || '';
    var m = document.querySelector('.readerTitle,.bookName,h1');
    if (m && m.innerText && m.innerText.trim()) return m.innerText.trim();
    return t.replace(/[-_|].*微信读书.*/, '').trim() || t;
  }

  // 单次方向键事件：只发一次 keydown + 50ms 后 keyup，绝不发到 document 两次
  function kb(code, type) {
    var el = contentEl() || document.activeElement || document.body;
    var keyCode = code === 'ArrowRight' ? 39 : (code === 'ArrowLeft' ? 37 : 40);
    try {
      el.dispatchEvent(new KeyboardEvent(type, {
        key: code, code: code, bubbles: true, cancelable: true,
        keyCode: keyCode, which: keyCode, view: window
      }));
    } catch (e) {
      // 老内核兜底
      var ev = document.createEvent('Event');
      ev.initEvent(type, true, true);
      el.dispatchEvent(ev);
    }
  }

  // 点击页面上真实的「下一页」按钮（封面/版权/详情首屏靠它翻页，键盘无效）
  function clickPageTurn(next) {
    var want = next ? '下一页' : '上一页';
    var all = document.querySelectorAll('button, div, span, a');
    var best = null;
    for (var i = 0; i < all.length; i++) {
      var e = all[i];
      if (e.children && e.children.length > 0) continue;   // 只取叶子节点
      var t = (e.innerText || '').trim();
      if (t !== want) continue;
      var r = e.getBoundingClientRect ? e.getBoundingClientRect() : null;
      if (!r || r.width < 10 || r.height < 10) continue;
      // 翻页按钮一般在页面底部：取最靠下的那个
      if (!best || r.top > best.r.top) best = { el: e, r: r };
    }
    if (!best) return false;
    try { best.el.click(); return true; } catch (err) { return false; }
  }

  // 本地导入的书（book_convert.py 生成的 HTML）：读到末尾不跳微信读书，
  // 停在本页即可 —— 本地书没有"下一本"链接，跳走只会丢书。
  // 注意：新版本转换器把内容放在 window.__LOCAL_BLOCKS__ 里，
  // 兼容 __LOCAL_PARAS__ 与当前标记，避免换版本后豁免失效。
  function isLocalBook() {
    return !!(window.__LOCAL_BOOK__ &&
              (window.__LOCAL_BLOCKS__ || window.__LOCAL_PARAS__));
  }

  function flip() {
    if (isLocalBook() && window.__LOCAL_BOOK__.next) {
      // next() 返回 false = 已经到最后一页：本地书没有"下一本"，
      // 直接走 nextBook() 收尾（停住并通知宿主），不要空转累加页数。
      if (window.__LOCAL_BOOK__.next() === false) {
        nextBook();
        return;
      }
      S.pages++;
      log('翻页 #' + S.pages + '（本地书）');
      return;
    }
    // 微信读书打开新书第一屏是内容介绍页（书封+简介+「下一页」按钮），
    // 这一屏左右方向键不生效，只有点「下一页」才能进入正文。
    // 因此优先点按钮，点不到再发键盘事件。
    if (!clickPageTurn(true)) {
      kb('ArrowRight', 'keydown');
      // 按住时长做 35~90ms 自然抖动，避免固定 50ms 的机械特征
      var hold = 35 + Math.floor(Math.random() * 56);
      setTimeout(function () { kb('ArrowRight', 'keyup'); }, hold);
    }
    S.pages++;
    log('翻页 #' + S.pages);
  }

  // 手动上一页（键盘左箭头 / 侧栏按钮）：只发一次方向键，不计入自动翻页数
  function flipPrev() {
    if (isLocalBook() && window.__LOCAL_BOOK__.prev) {
      window.__LOCAL_BOOK__.prev();
      log('手动上一页（本地书）');
      return;
    }
    if (!clickPageTurn(false)) {
      kb('ArrowLeft', 'keydown');
      setTimeout(function () { kb('ArrowLeft', 'keyup'); }, 45);
    }
    log('手动上一页');
  }

  // ===== 书签：空格键添加/删除 =====
  // 不自己维护书签数据，而是点击微信读书站点自己的书签控件 —— 这样书签
  // 真正落到用户的微信读书账户，能在"书签/笔记"里看到、跨设备同步。
  // 站点改版频繁，书签控件的 class 不固定，所以按 title/aria-label/文本
  // 多策略识别，取可见且最像按钮的那个。
  function findBookmarkControl() {
    var all = document.querySelectorAll('button,div,span,a,[role="button"],li,svg');
    var best = null;
    for (var i = 0; i < all.length; i++) {
      var e = all[i];
      var title = (e.getAttribute && (e.getAttribute('title') ||
                   e.getAttribute('aria-label') || e.getAttribute('data-title') || '')) || '';
      var cls = (typeof e.className === 'string') ? e.className :
                (e.className && e.className.baseVal) || '';
      var txt = (e.innerText || '').trim();
      var blob = title + ' ' + cls + ' ' + txt;
      // 命中"书签/bookmark/mark_fin"，排除 bookmarklet 之类无关词
      if (!/书签|bookmark|mark_fin/i.test(blob) || /bookmarklet/i.test(blob)) continue;
      var r = e.getBoundingClientRect ? e.getBoundingClientRect() : null;
      var visible = !!(r && r.width >= 10 && r.height >= 10 &&
                       r.bottom >= 0 && r.top <= (window.innerHeight || 0) &&
                       r.right >= 0 && r.left <= (window.innerWidth || 0));
      var leaf = !(e.children && e.children.length);
      // 微信读书的书签控件平时是隐藏的浮动角标（hover 才显示），
      // JS 的 .click() 对隐藏元素同样有效，所以不再强制要求可见。
      // 按语义强度打分：浮动角书签 > 底部栏书签 > 其它。
      var score = 0;
      if (/wr_reader_float_corner_bookm/i.test(cls)) score += 200;
      if (/readerFooter_mark_fin/i.test(cls)) score += 100;
      if (/添加书签|删除书签|已加书签|取消书签|移除书签/.test(txt)) score += 60;
      if (/书签/.test(title)) score += 40;
      if (/bookmark/i.test(cls)) score += 20;
      if (visible) score += 30;
      if (leaf) score += 10;
      if (score <= 0) continue;
      if (!best || score > best.score) {
        best = { el: e, score: score, title: title, txt: txt, cls: cls };
      }
    }
    return best;
  }

  // 探测结果：给诊断用，列出页面上所有"书签"相关元素
  function bookmarkProbe() {
    var out = [];
    try {
      var all = document.querySelectorAll(
        '[title*="书签"],[aria-label*="书签"],[class*="bookmark"],[class*="Bookmark"],[class*="mark"]');
      for (var i = 0; i < all.length && i < 10; i++) {
        var e = all[i];
        var r = e.getBoundingClientRect ? e.getBoundingClientRect() : null;
        out.push((e.tagName || '').toLowerCase() + '.' + String(e.className || '').slice(0, 28) +
          ' t=' + String(e.getAttribute('title') || e.getAttribute('aria-label') || '') +
          ' vis=' + (r ? Math.round(r.width) + 'x' + Math.round(r.height) : '-'));
      }
    } catch (e) {}
    return out;
  }

  function toggleBookmark() {
    if (isLocalBook() && window.__LOCAL_BOOK__.toggleBookmark) {
      var r = window.__LOCAL_BOOK__.toggleBookmark();
      log('BOOKMARK 本地书 ' + r);
      return r;
    }
    var bm = findBookmarkControl();
    if (!bm) {
      log('BOOKMARK 未找到站点书签控件；候选: ' + bookmarkProbe().join(' | '));
      return '未找到书签按钮';
    }
    var before = bm.title || bm.txt;
    var wasAdded = /删除|取消|移除|已加|已添加/.test(before);
    try { bm.el.click(); } catch (e) { log('BOOKMARK 点击失败 ' + e); return '点击失败'; }
    // 站点的书签状态是异步更新的：延迟再读一次真实状态，
    // 同时检测"失败/请登录"提示，给出准确反馈。
    setTimeout(function () {
      var cur = findBookmarkControl();
      var after = (cur && (cur.title || cur.txt)) || '';
      var body = (document.body && document.body.innerText || '').slice(-600);
      if (/添加书签失败|请先登录|登录后可|操作失败/.test(body + after)) {
        log('BOOKMARK 添加/删除失败（可能未登录）');
        return;
      }
      var nowAdded = /删除|取消|移除|已加|已添加/.test(after);
      var verdict = nowAdded !== wasAdded
        ? (nowAdded ? '已添加书签' : '已删除书签')
        : (wasAdded ? '已删除书签' : '已添加书签');
      log('BOOKMARK [' + before + ' -> ' + after + '] ' + verdict);
    }, 1200);
    log('BOOKMARK 已点击 [' + before + '] -> ' + (wasAdded ? '删除' : '添加') + '书签');
    return wasAdded ? '已删除书签' : '已添加书签';
  }

  // 检测是否读完：以「视口内正文连续多轮完全不变」为主证据
  function isFinished(cur) {
    // 读 visibleText()，与快照同源。不用 contentEl().innerText：canvas 渲染下
    // 它只有"章节标题+上一页+下一页"十几个字，长度证据会完全失真。
    var txt = visibleText() || bodyText();
    var len = txt.length;
    // canvas 模式下 bodyText 只剩标题/按钮，正文里的"写想法"不会混进来，
    // 所以这里出现"读完"字样就是真读完了 —— 比等 6 轮快得多。
    if (canvasFingerprint()) {
      var bt = bodyText();
      if (/本书已读完|已读完本书|读完本书|全书完/.test(bt)) return true;
    }
    // 结束标记只查"当前页末尾"，且必须已经翻不动了才采信 ——
    // 正文容器若装的是整章，"全书完"只会在最末，别处的同名字样不该跳书。
    if (S.stuck >= 4) {
      var tailTxt = txt.slice(-200);
      var marks = ['全书完', '已读完', '读完本书', '本书已完结', '全书完结',
                   '本书到此结束', '（完）', '-end-'];
      for (var i = 0; i < marks.length; i++) {
        if (tailTxt.indexOf(marks[i]) >= 0) return true;
      }
    }
    if (S.lastSnap && cur === S.lastSnap) {
      S.stuck++;
      // 读完判定只以「视口正文连续多轮完全不变」为硬证据：翻页有效时
      // 视口文本必变（见 visibleText），不变就说明点不动了。
      // 不用 pageTurnCount() 作判据：全书末页的翻页按钮只是置灰/降低透明度，
      // 元素和文字都还在，计数恒 > 0，会导致永远判不出读完、卡在末页空翻。
      // 也不用 clickPageTurn(true) 做探针：它会真的点下去，随后 flip() 再点一次，
      // 一次 tick 翻两页。
      // 6 轮约 2 分钟，足够排除加载/重绘的短暂停顿；误判代价只是一本书，
      // 永久卡死的代价是整晚不读书。
      if (S.stuck >= 6) {
        if (!S._stuckLogged) {
          S._stuckLogged = true;
          log('连续 6 轮视口无变化：正文 ' + len + ' 字，翻页控件 ' +
              pageTurnCount() + ' 个 → 判定已到全书末页');
        }
        // 能走到这里说明快照是有内容的（文本或 canvas 指纹），空白快照在
        // tick 里已被挡掉，所以不必再卡长度。
        if (document.readyState === 'complete' && !isBookDetailPage()) {
          return true;
        }
      } else {
        S._stuckLogged = false;
      }
    } else {
      S.stuck = 0;
    }
    return false;
  }

  // 是否停在「书籍详情 / 内容介绍」首屏。
  // 微信读书打开一本新书时，第一屏是书封+简介+「加入书架」+推荐值，
  // 它同样带「下一页」按钮，很容易被误判成正文页 —— 那样只会空翻、永远读不到正文。
  function inBookIntroPage() {
    // 正文页顶部同样有「加入书架」，canvas 渲染下 body 里还会
    // 零散出现"人点评"等文案 —— reader 路由且有 canvas 正文就不是首屏。
    if (/\/web\/reader\//.test(location.href || '') && canvasFingerprint()) return false;
    var body = bodyText();
    if (body.indexOf('加入书架') < 0) return false;
    var marks = ['微信读书推荐值', '万人点评', '人点评', '会员卡可读'];
    for (var i = 0; i < marks.length; i++) {
      if (body.indexOf(marks[i]) >= 0) return true;
    }
    return false;
  }

  // 判断当前是否已在阅读页（有正文容器）
  // 是否为「正在阅读正文」的页面。
  // 注意要排除书籍详情页（也有 .readerChapterContent，但内容是简介+目录）。
  function isReaderPage() {
    // 本地导入的书：转换出的 HTML 本身就是阅读页，直接认。
    if (isLocalBook()) return true;
    var href = location.href || '';
    var inReaderRoute = /\/web\/reader\//.test(href);
    var hasPager = pageTurnCount() > 0;

    // 正文页顶部也有「加入书架」，正文又是 canvas 渲染，
    // 旧的"介绍页/详情页"标志在正文页同样成立，把正文误判成详情页 →
    // 每秒点「阅读」/点推荐卡片 → 死循环（实测空转 10 分钟）。
    // 路由已 reader + 有翻页控件或 canvas 正文 → 直接认定阅读页。
    if (inReaderRoute && (hasPager || canvasFingerprint())) return true;

    // ① 先排除详情/介绍首屏（不是正文，必须点一下才进入）
    if (inBookIntroPage()) return false;

    // ② URL 已是阅读器路由，且页面有翻页控件
    if (inReaderRoute && hasPager) return true;

    var c = contentEl();
    if (!c || c.offsetHeight <= 100) return false;
    var txt = (c.innerText || '').trim();
    if (txt.length < 10) return false;
    var paras = c.querySelectorAll('p').length;
    // 阅读器里的章节/版权页可能很短：有翻页控件就算是阅读页
    if (hasPager) return true;
    // 正文页通常有较多段落或较长文本
    if (txt.length > 500) return true;
    return paras >= 5;
  }

  // 找出阅读器底部的「上一页 / 下一页」翻页控件（改版后仍然存在）
  function pageTurnButtons() {
    var out = [];
    var all = document.querySelectorAll('button, div, span, a');
    for (var i = 0; i < all.length; i++) {
      var e = all[i];
      var t = (e.innerText || '').trim();
      if (t !== '下一页' && t !== '上一页') continue;
      if (e.children.length > 0) continue;      // 只要叶子节点，避免匹配到外层容器
      // 末页的翻页按钮只是置灰（元素还在），不能算作"还有下一页"，
      // 否则全书读完永远判不出来。置灰的一律不算可用。
      if (e.disabled || e.getAttribute('aria-disabled') === 'true') continue;
      var ecls = (typeof e.className === 'string') ? e.className : '';
      if (/disabled/i.test(ecls)) continue;
      var r = e.getBoundingClientRect ? e.getBoundingClientRect() : null;
      if (r && r.width > 10 && r.height > 10) out.push(e);
    }
    return out;
  }

  // 翻页控件数量（带 500ms 缓存）：isReaderPage/status 每 3 秒、watchdog 每秒
  // 都要问一次，而每问一次都是全 DOM 扫描 + 逐个取几何。缓存后只剩零头。
  var _pagerCache = { at: 0, count: -1 };
  function pageTurnCount() {
    var now = Date.now();
    if (_pagerCache.count >= 0 && now - _pagerCache.at < 500) return _pagerCache.count;
    var c = pageTurnButtons().length;
    _pagerCache.at = now; _pagerCache.count = c;
    return c;
  }

  // 从当前页搜集可用的书籍链接：优先阅读器链接，其次书籍详情
  function collectBookUrls() {
    var out = [];
    var sels = ['a[href*="/web/reader/"]', 'a[href*="/web/book/"]',
                'a[href*="bookId="]', 'a[href*="/book/"]'];
    for (var s = 0; s < sels.length; s++) {
      var links = document.querySelectorAll(sels[s]);
      for (var i = 0; i < links.length; i++) {
        var h = links[i].getAttribute('href');
        if (!h || h.indexOf('javascript') === 0) continue;
        if (h.charAt(0) === '/') h = 'https://weread.qq.com' + h;
        if (h.indexOf('weread.qq.com') < 0) continue;
        if (out.indexOf(h) < 0) out.push(h);
      }
      if (out.length) break;   // 优先用第一批（阅读器链接）
    }
    return out;
  }

  // 首页/书城的书卡常常是 div 而不是 <a>（没有 href），
  // 这时按"封面图 + 书名"定位可点击的书籍卡片，直接点进去。
  function clickFirstBookCard() {
    // 正文页里也有推荐卡片，绝不能在正文页点它们（会把读者踢走）
    if (/\/web\/reader\//.test(location.href || '')) return false;
    // 排除导航/工具栏区域，只取内容区的卡片
    var cardSels = [
      '.shelfBook', '.bookCard', '.book_card', '.book-item', '.bookItem',
      '[class*="bookCard"]', '[class*="book_card"]', '[class*="shelf"] [class*="book"]',
      '.recommendBook', '[class*="recommend"] [class*="book"]'
    ];
    for (var s = 0; s < cardSels.length; s++) {
      var cards = document.querySelectorAll(cardSels[s]);
      for (var i = 0; i < cards.length; i++) {
        var c = cards[i];
        var r = c.getBoundingClientRect ? c.getBoundingClientRect() : null;
        // 卡片要有实际尺寸且在视口内
        if (!r || r.width < 60 || r.height < 80) continue;
        if (r.top > window.innerHeight || r.bottom < 0) continue;
        var txt = (c.innerText || '').trim();
        if (!txt) continue;                    // 空卡片跳过
        if (/搜索|登录|加入书架|换一批/.test(txt)) continue;
        try { c.click(); return true; } catch (e) {}
      }
    }
    // 兜底：直接点第一张封面图（img 在有链接上下文里通常可点）
    var imgs = document.querySelectorAll(
      '.shelfBook img, [class*="book"] img, [class*="cover"] img, img[class*="cover"]');
    for (var j = 0; j < imgs.length; j++) {
      var im = imgs[j];
      var ir = im.getBoundingClientRect ? im.getBoundingClientRect() : null;
      if (!ir || ir.width < 50 || ir.height < 60) continue;
      if (ir.top > window.innerHeight || ir.bottom < 0) continue;
      var parent = im.closest('a, [role="button"], [class*="book"], [class*="Book"]');
      try {
        if (parent) { parent.click(); return true; }
        im.click(); return true;
      } catch (e) {}
    }
    return false;
  }

  // ===== 读完换书：按首页「猜你喜欢」从左到右逐本读=====
  // 流程：读完 → nextBook() 置 pickPending 并回首页 → autoFindBook() 里
  // 优先从「猜你喜欢」区域按屏幕从左到右挑一本没读过的打开；
  // 本轮读完点「换一批」，换到新一批后再从最左边开始，循环往复。
  // 状态放 sessionStorage：换书要跨页面跳转，JS 状态会丢，必须持久化到会话。
  var PICK_KEY = '__wr_pick_pending';
  var GUESS_STATE_KEY = '__wr_guess_state';
  var PICK_ATTEMPTS_KEY = '__wr_pick_attempts';

  function pickPendingGet() {
    try { return window.sessionStorage.getItem(PICK_KEY) === '1'; } catch (e) { return false; }
  }
  function pickPendingSet(v) {
    try {
      if (v) window.sessionStorage.setItem(PICK_KEY, '1');
      else window.sessionStorage.removeItem(PICK_KEY);
    } catch (e) {}
  }

  // ===== 用户手动回首页/书架：停在首页，不再被无人值守拉回书里 =====
  // 场景：阅读中点站点顶栏「首页」「我的书架」或控制台「⌂ 首页」。
  // 以前页面一加载，看门狗就 autoFindBook()→「自动续读上次的书」/点书卡，
  // 瞬间又跳回阅读页，用户看到的是"点了首页根本回不去"。
  // 跨页跳转用 localStorage 记住；用户点「开始」或自己打开一本书后清除。
  var HOME_HOLD_KEY = '__wr_home_hold';
  function homeHoldGet() {
    try { return localStorage.getItem(HOME_HOLD_KEY) === '1'; } catch (e) { return false; }
  }
  function homeHoldSet(v, quiet) {
    var cur = homeHoldGet();
    try {
      if (v) localStorage.setItem(HOME_HOLD_KEY, '1');
      else localStorage.removeItem(HOME_HOLD_KEY);
    } catch (e) {}
    if (!!v && !cur && !quiet) {
      // 手动回首页：立刻停掉翻页与待执行的跳转，别在页面卸载前又跳走
      S.running = false;
      S.gen++;
      if (S.timer) { clearTimeout(S.timer); S.timer = null; }
      S.switching = false;
      S.nextAt = 0;
      // 在阅读页上置的标记：导航尚未完成期间页仍停在 reader 路由，
      // 看门狗不能把它误判成"用户又点进书"而提前解除，否则又会被拉回书里。
      // 在首页/书架页上置的标记（宿主按钮或首页重载）不算 _holdSelf，
      // 之后用户自己点进书时看门狗要能正常解除停留。
      S._holdSelf = inBookRoute();
      log('已回首页：暂停自动找书（点「开始」或打开一本书继续）');
    } else if (!v && cur && !quiet) {
      S._holdSelf = false;
      log('已恢复自动找书');
    }
  }
  function inBookRoute() {
    return isLocalBook() || /\/web\/(reader|book)\//.test(location.href || '');
  }
  function guessState() {
    // 改用 localStorage —— sessionStorage 在应用重启后清空，
    // 会导致"已读过的猜你喜欢书目"全部忘记，又从第一本重读。
    try {
      var s = JSON.parse(window.localStorage.getItem(GUESS_STATE_KEY) || '{}');
      return (s && typeof s === 'object') ? s : {};
    } catch (e) { return {}; }
  }
  function guessStateSave(s) {
    try { window.localStorage.setItem(GUESS_STATE_KEY, JSON.stringify(s)); } catch (e) {}
  }

  // 把"刚读完的这本"记进 tried。只在被选中时记账是不够的：
  // 被"排除当前书"跳过的那本同样是刚读完的，不记就会在读下一本时
  // 又把它选回来，两本无限来回跳。
  function markTriedCurrent() {
    var id = curBookId();
    if (!id) return;
    try {
      var st = guessState();
      var tried = st.tried || [];
      for (var i = 0; i < tried.length; i++) {
        if (String(tried[i]).indexOf(id) >= 0) return;   // 已记过
      }
      tried.push('https://weread.qq.com/web/reader/' + id);
      st.tried = tried;
      guessStateSave(st);
    } catch (e) {}
  }
  function pickAttempts() {
    try { return parseInt(window.sessionStorage.getItem(PICK_ATTEMPTS_KEY) || '0', 10) || 0; } catch (e) { return 0; }
  }
  function pickAttemptsInc() {
    try { window.sessionStorage.setItem(PICK_ATTEMPTS_KEY, String(pickAttempts() + 1)); } catch (e) {}
  }
  function pickAttemptsReset() {
    try { window.sessionStorage.removeItem(PICK_ATTEMPTS_KEY); } catch (e) {}
  }

  // 定位「猜你喜欢」区块：从标题向上爬到合适大小的容器，
  // 收口条件用"区块内书籍链接数量 2~30"，取第一个满足的最小容器。
  // 不能用"容器文本字数"收口：区块里 6 本书的标题+作者很容易超过阈值，
  // 条件永不成立就会一路爬到 body，把整页书籍链接（侧栏"最近阅读"、
  // 顶部"继续阅读"）都收进来，排序后点到的不是猜你喜欢的第一本。
  function guessSection() {
    var heads = document.querySelectorAll('div,span,h2,h3,h4,a,strong,b');
    var GUESS_TITLES = ['猜你喜欢', '为你推荐', '推荐好书', '热门推荐'];
    var BOOK_LINK_SEL = 'a[href*="/book/"],a[href*="bookId="],a[href*="/web/reader/"]';
    for (var i = 0; i < heads.length; i++) {
      var t = (heads[i].innerText || '').trim();
      if (GUESS_TITLES.indexOf(t) < 0) continue;
      // 记下标题自身的屏幕位置。首页「继续阅读」和「猜你喜欢」
      // 上下相邻，向上爬容器时很容易把两块都框进来；有了标题 top，
      // collectGuessBooks 就能把标题上方的卡片（旧书）全部剔除。
      var hRect = heads[i].getBoundingClientRect ? heads[i].getBoundingClientRect() : null;
      var hTop = hRect ? hRect.top : 0;
      var mark = function (b) {
        try { b.__wrGuessTop = hTop; b.__wrGuessTitle = t; } catch (e) {}
        return b;
      };
      var box = heads[i], up = 0, fallback = null;
      while (box && up < 8) {
        var cnt = 0;
        try { cnt = box.querySelectorAll(BOOK_LINK_SEL).length; } catch (e) { cnt = 0; }
        if (cnt >= 2 && cnt <= 30) {
          var txt = box.innerText || '';
          if (txt.indexOf('换一批') >= 0) return mark(box);   // 同层有换一批 → 就是它
          if (!fallback) fallback = box;                      // 无换一批：记住最小候选
        }
        box = box.parentElement; up++;
      }
      if (fallback) return mark(fallback);
      return mark(heads[i].parentElement || heads[i]);
    }
    return null;
  }

  // 当前正在读的书 id（用于从推荐里排除"刚读完的这本"）
  // 微信读书阅读页地址是 /web/reader/<id> 这种路径形式，没有
  // bookId= 参数；旧正则只认 bookId= → 恒为空 → 排除失效，换书又点回同一本。
  function curBookId() {
    var h = location.href || '';
    var m = /[?&]bookId=([A-Za-z0-9]+)/.exec(h);
    if (m) return m[1];
    m = /\/web\/reader\/([A-Za-z0-9]+)/.exec(h);
    if (m) return m[1];
    m = /\/web\/book\/([A-Za-z0-9]+)/.exec(h);
    if (m) return m[1];
    return '';
  }

  // 最近在读的书 id：换书要先跳回首页，整页重载后 location 已不是阅读页，
  // 取不到当前 id。所以在阅读页每次识别到就写 localStorage，首页挑推荐时读回来。
  // 注意：文件后面还有同名 rememberBook（记录 __wr_last_book 供续读用），
  // JS 函数声明提升后后者会覆盖前者 —— 所以这里必须用不同名字。
  function markCurBook() {
    try {
      var id = curBookId();
      if (id && id !== S._lastRemembered) {
        S._lastRemembered = id;
        localStorage.setItem('__wr_cur_book', id);
      }
    } catch (e) {}
  }
  function lastBookId() {
    try { return localStorage.getItem('__wr_cur_book') || ''; } catch (e) { return ''; }
  }

  // 收集区块内的书：优先 <a> 链接，其次无链接卡片（封面图）。
  // 按「行(top) → 列(left)」排序，并剔除标题上方的卡片。
  // 首页「继续阅读」就在「猜你喜欢」正上方，链接结构完全一样，
  // 只按 left 排序会把上一区块（含刚读完的旧书）排到最前 → 又点回旧书。
  function collectGuessBooks(box) {
    var out = [], seen = {};
    var gTop = (typeof box.__wrGuessTop === 'number') ? box.__wrGuessTop : null;
    var cur = curBookId() || lastBookId();
    function leftOf(el) {
      var r = el && el.getBoundingClientRect ? el.getBoundingClientRect() : null;
      return r ? (r.left || 0) : 0;
    }
    function topOf(el) {
      var r = el && el.getBoundingClientRect ? el.getBoundingClientRect() : null;
      return r ? (r.top || 0) : 0;
    }
    function aboveTitle(el) {
      return gTop !== null && topOf(el) < gTop - 20;
    }
    var as = box.querySelectorAll ? box.querySelectorAll('a[href]') : [];
    for (var i = 0; i < as.length; i++) {
      var h = as[i].getAttribute ? (as[i].getAttribute('href') || '') : '';
      var tx = (as[i].innerText || '').trim();
      if (tx === '换一批') continue;
      if (h.charAt(0) === '/') h = 'https://weread.qq.com' + h;
      if (h.indexOf('weread.qq.com') < 0) continue;
      if (!/(\/book\/|bookId=|\/web\/reader\/|\/web\/book\/)/.test(h)) continue;
      var r0 = as[i].getBoundingClientRect ? as[i].getBoundingClientRect() : null;
      if (!r0 || r0.width < 20 || r0.height < 20) continue;
      if (aboveTitle(as[i])) continue;
      if (cur && h.indexOf(cur) >= 0) continue;      // 别把刚读完的这本又点开
      if (seen[h]) continue;
      seen[h] = 1;
      out.push({ url: h, key: h, el: as[i], left: leftOf(as[i]), top: topOf(as[i]) });
    }
    var imgs = box.querySelectorAll ? box.querySelectorAll('img') : [];
    for (var j = 0; j < imgs.length; j++) {
      var im = imgs[j];
      var r = im.getBoundingClientRect ? im.getBoundingClientRect() : null;
      if (!r || (r.width || 0) < 40 || (r.height || 0) < 50) continue;
      if (aboveTitle(im)) continue;
      var p = null;
      try {
        p = im.closest ? (im.closest('a,[role="button"],[class*="book"],[class*="Book"]') || im.parentElement)
                       : im.parentElement;
      } catch (e) { p = im.parentElement; }
      if (!p) continue;
      // 是链接卡片的已在上面收集过，跳过避免重复
      if (p.tagName === 'A' || (p.getAttribute && p.getAttribute('href'))) continue;
      if (/换一批/.test((p.innerText || '').trim())) continue;
      var kk = (p.innerText || '').trim() || (im.getAttribute && im.getAttribute('src')) || ('img' + j);
      if (seen[kk]) continue;
      seen[kk] = 1;
      out.push({ url: '', key: kk, el: p, left: leftOf(p), top: topOf(p) });
    }
    // 先按「行」（每 40px 视为同一行）从上到下，再按 left 从左到右
    out.sort(function (a, b) {
      var ra = Math.round((a.top || 0) / 40), rb = Math.round((b.top || 0) / 40);
      if (ra !== rb) return ra - rb;
      return a.left - b.left;
    });
    return out;
  }

  function clickRefreshGuess(box) {
    var els = box.querySelectorAll ? box.querySelectorAll('a,button,span,div') : [];
    var cand = null;
    for (var i = 0; i < els.length; i++) {
      var t = (els[i].innerText || '').trim();
      if (t !== '换一批') continue;
      if (els[i].children && els[i].children.length === 0) { cand = els[i]; break; }
      if (!cand) cand = els[i];
    }
    if (cand) { try { cand.click(); return true; } catch (e) {} }
    return false;
  }

  // 挑一本本轮没读过的（从左到右）；本轮读完 → 点「换一批」→ 换到新一批再从最左开始
  function pickGuessBook() {
    var box = guessSection();
    if (!box) return false;
    var books = collectGuessBooks(box);
    if (!books.length) return false;
    var st = guessState();
    var sig = books.map(function (b) { return b.key; }).join('|');
    // 不因为"书单变了"就清空 tried：猜你喜欢每次回首页都会重新洗牌
    // （位置相同、内容不同），一洗牌就清空会让去重形同虚设，
    // 刚读完的书又被选中，来回跳。
    st.batchSig = sig;
    var tried = (st.tried && st.tried.length) ? st.tried : [];
    if (tried.length > 120) tried = tried.slice(-120);   // 只增不清，防无限增长
    st.tried = tried;
    var pick = null, pickIdx = -1;
    for (var i = 0; i < books.length; i++) {
      if (tried.indexOf(books[i].key) < 0) { pick = books[i]; pickIdx = i; break; }
    }
    if (!pick) {
      // 候选全读过：点「换一批」（10 秒内不重复点，等它刷新）
      var now = Date.now();
      if (st.rf && (now - st.rf) < 10000) return false;
      st.rfCount = (st.rfCount || 0) + 1;
      if (st.rfCount >= 3) {
        // 连点三次换一批还是没有新书 → 候选池确实读遍了，清空重来
        st.tried = []; st.rfCount = 0;
        log('「猜你喜欢」候选已读遍，清空已读记录重新开始');
        guessStateSave(st);
        return false;
      }
      log('「猜你喜欢」本轮已读完，点击换一批（第 ' + st.rfCount + ' 次）');
      st.rf = now;
      guessStateSave(st);
      clickRefreshGuess(box);
      return false;
    }
    var _pre = [];
    for (var _i = 0; _i < books.length && _i < 8; _i++) {
      _pre.push((_i + 1) + ':' + Math.round(books[_i].left || 0) + ',' +
                Math.round(books[_i].top || 0));
    }
    log('「猜你喜欢」候选 ' + books.length + ' 本 → ' + _pre.join(' '));
    log('按「猜你喜欢」从左到右打开下一本（第 ' + (pickIdx + 1) + '/' +
        books.length + ' 本，left=' + Math.round(pick.left || 0) + '）：' +
        pick.key.slice(0, 60));
    // 先真正触发跳转，成功后才记为已读。若先记录再跳转，一旦这次跳转
    // 被熔断拦下或点击没生效，这本书就被永久标记成"读过"，
    // 下次只能从第二本开始。
    if (pick.url) {
      if (goUrl(pick.url) === false) {
        log('本次跳转未生效（已熔断），不记入已读，稍后重试第一本');
        return false;
      }
    } else {
      try { pick.el.click(); } catch (e) { return false; }
      S.switching = true;
      setTimeout(function () { S.switching = false; }, 4000);
    }
    tried.push(pick.key);
    st.tried = tried;
    guessStateSave(st);
    pickAttemptsReset();
    return true;
  }

  function goUrl(url) {
    // 熔断检查：短时间内反复跳转（跳转→加载→再跳的死循环）就彻底停下
    if (bumpJump()) {
      S.halted = true; S.hardStop = true; S.switching = false;
      log('检测到反复跳转死循环，已自动停止（可点“开始”恢复）');
      return false;   // 告诉调用方没跳成，别把这本书记成已读
    }
    S.switching = true;
    var gen = S.gen;   // 记录代次：stop 后递增，旧跳转作废
    setTimeout(function () {
      if (gen !== S.gen || S.halted) { S.switching = false; return; }
      window.location.href = url || 'https://weread.qq.com/';
      setTimeout(function () { S.switching = false; S.stuck = 0; S.blankFlip = 0; }, 4000);
    }, 300);
    return true;
  }

  // 读完当前书：换下一本（优先首页推荐第一本），读完自动循环
  function nextBook() {
    if (isLocalBook()) {
      // 本地书读完：不跳走，停在最后一页并通知宿主
      log('本地书已读完，停在末页');
      S.running = false;
      try {
        if (window.webkit && window.webkit.messageHandlers &&
            window.webkit.messageHandlers.wrnext) {
          window.webkit.messageHandlers.wrnext.postMessage('__LOCAL_DONE__');
        }
      } catch (e) {}
      return;
    }
    if (S.switching) return;
    S.switching = true;
    homeHoldSet(false, true);   // 自动换书回首页，不能被"手动回首页"标记拦住
    S._holdSelf = false;
    S.blankFlip = 0;                          // 别把上一本末页的计数带到新书
    try { markTriedCurrent(); } catch (e) {}   // 读完的这本别再选回来
    log('本书读完，回首页按「猜你喜欢」顺序换下一本');
    pickPendingSet(true);              // 首页加载后由 autoFindBook 挑下一本（从左到右）
    // 通知宿主
    try {
      if (window.webkit && window.webkit.messageHandlers &&
          window.webkit.messageHandlers.wrnext) {
        window.webkit.messageHandlers.wrnext.postMessage('');
      }
    } catch (e) {}
    goUrl('https://weread.qq.com/');   // 先回首页，猜你喜欢在首页上
  }

  // 无人值守：不在阅读页时自动找第一本书进入；在书架/首页反复尝试
  // 书籍详情页上点「阅读」/「下一页」按钮，进入正文
  function clickReadButton() {
    // 注意：优先精确匹配，避免点到统计信息里的"阅读 25.1万人"
    // 去掉裸「阅读」——首页/侧栏到处是"阅读"字样，容易误点
    var texts = ['开始阅读', '继续阅读', '立即阅读', '下一页'];
    // 优先按钮类元素，避免误点到文字链接
    var cands = document.querySelectorAll(
      'button, a, div[role="button"], .readerFooter, .readerFooter_button, [class*="next"], span');
    for (var i = 0; i < cands.length; i++) {
      var e = cands[i];
      var t = (e.innerText || '').trim();
      if (t.length > 8) continue;
      // 排除统计类文本（含数字的"阅读 25.1万人"）
      if (/\d/.test(t) && t.indexOf('页') < 0) continue;
      for (var j = 0; j < texts.length; j++) {
        if (t === texts[j] || (texts[j] === '下一页' && t.indexOf('下一页') >= 0)) {
          var r = e.getBoundingClientRect();
          if (r.width > 10 && r.height > 10) {
            try { e.click(); return true; } catch (err) {}
          }
        }
      }
    }
    return false;
  }

  // 是否在书籍详情页（有书目信息 + 「阅读」按钮）
  function isBookDetailPage() {
    var inReaderRoute = /\/web\/reader\//.test(location.href || '');
    // reader 路由 + canvas 正文 = 一定是正文页，不是详情页
    if (inReaderRoute && canvasFingerprint()) return false;
    var body = bodyText();
    // 全书末页同样带「微信读书推荐值」和「加入书架」，而正文画在 canvas 上、
    // 容器里几乎没有 <p>，会被下面的判据误判成"书籍详情页" → 读完永远判不出来，
    // 卡在末页空翻。结束标记是读完页独有的，直接排除。
    if (/全书完|全书完结|本书已读完|已读完本书|读完本书/.test(body)) return false;
    // reader 路由下带翻页控件的一定是正文页：详情页没有「上一页/下一页」。
    // canvas 指纹取不到时（画布被跨域污染，getImageData 抛异常）靠这条兜底。
    if (inReaderRoute && pageTurnCount() > 0) return false;
    // 判据必须是详情页专有标志。不能用"万字/人点评"：首页推荐卡片常显示
    // "12.5万字"、"3.2万人点评"，会让首页被当成详情页，点到首页的
    // 「继续阅读」又回到旧书。
    var hasInfo = /微信读书推荐值|加入书架|会员卡可读/.test(body);
    var hasRead = /(^|\n)\s*(阅读|开始阅读|继续阅读)/.test(body);
    var c = contentEl();
    var paras = c ? c.querySelectorAll('p').length : 0;
    return hasInfo && (hasRead || paras < 8);
  }

  // ---- 上次阅读位置记忆：跨会话续读同一本书 ----
  var LAST_KEY = '__wr_last_book';
  var TRIED_KEY = '__wr_last_tried';
  function rememberBook() {
    try {
      var href = location.href || '';
      if (!/\/web\/reader\//.test(href)) return;
      var m = /bookId=([^&]+)/.exec(href);
      var id = m ? m[1] : href.split('/').pop();
      if (!id) return;
      localStorage.setItem(LAST_KEY, JSON.stringify({ id: id, url: href }));
    } catch (e) {}
  }
  function lastBookUrl() {
    try {
      var rec = JSON.parse(localStorage.getItem(LAST_KEY) || 'null');
      return rec && rec.url ? rec.url : '';
    } catch (e) { return ''; }
  }
  // 续读失败（书下架/链接失效）时不能无限重试，2 分钟内只试一次
  function canTryLast() {
    try {
      var t = parseInt(localStorage.getItem(TRIED_KEY) || '0', 10) || 0;
      return Date.now() - t > 120000;
    } catch (e) { return false; }
  }
  function markTriedLast() {
    try { localStorage.setItem(TRIED_KEY, String(Date.now())); } catch (e) {}
  }

  function autoFindBook() {
    if (S.switching || isReaderPage()) return;
    if (homeHoldGet()) return;   // 用户手动回首页/书架：停在首页，不自动找书
    if (isLoginPage()) {
      // 只在状态变化时记一次，避免每秒刷屏
      if (!S._loginLogged) { S._loginLogged = true; log('等待登录：已暂停自动找书'); }
      return;
    }
    S._loginLogged = false;

    // ⓪ 已在阅读器内、但停在书籍介绍首屏：点「下一页」翻进正文，
    //    千万不要去点「阅读」或重新找书（会跳回书城/详情页）。
    if (inBookIntroPage()) {
      if (clickPageTurn(true)) {
        if (!S._introLogged) { S._introLogged = true; log('书前介绍页，自动翻到正文'); }
        S.lastFind = Date.now();
        return;
      }
    }

    var now = Date.now();
    var throttle = isBookDetailPage() ? 2500 : 8000;   // 详情页尝试更快
    if (now - S.lastFind < throttle) return;
    S.lastFind = now;

    // ① 详情页：点「阅读」进正文
    if (isBookDetailPage()) {
      if (clickReadButton()) {
        log('已在书籍详情页，自动点「阅读」进入正文');
        return;
      }
      log('详情页未找到「阅读」按钮，稍后重试');
    }

    // ①.5 读完换书：按「猜你喜欢」从左到右逐本打开（优先于续读/默认找书）
    // 找不到区块时刷新首页继续等，绝不降级到"上次的书"（那等于重读旧书）；
    // 反复跳转由 goUrl 的 bumpJump() 熔断兜底。
    if (pickPendingGet()) {
      pickAttemptsInc();
      if (pickAttempts() > 12) {
        // 不再回首页（goUrl 会累积熔断跳转计数，反复跳会被熔断停机），
        // 放弃本轮换书模式，走默认书城找书并跳过"上次的书"。
        pickPendingSet(false); pickAttemptsReset();
        S._skipLastOnce = true;
        log('「猜你喜欢」不可用，改用书城找书（跳过旧书、不回首页）');
        return;
      } else if (pickGuessBook()) {
        return;
      } else {
        log('等待「猜你喜欢」区域出现…');
        return;
      }
    }

    // ② 优先回到上次读到的那本书（微信读书自己也会记住进度，
    //    这样重启程序不会又从书城第一本开始）
    var last = lastBookUrl();
    var skipLast = S._skipLastOnce; S._skipLastOnce = false;   // 消费一次性标记
    if (last && canTryLast() && !skipLast) {
      markTriedLast();
      log('自动续读上次的书');
      goUrl(last);
      return;
    }

    // ③ 书城/书架页：找第一本书的链接进入
    var urls = collectBookUrls();
    if (urls.length) {
      log('自动打开第一本书开始阅读：' + urls[0].slice(0, 60));
      goUrl(urls[0]);
      return;
    }

    // ③ 书卡不是链接（纯 div 卡片）：直接点第一张卡片进详情/正文
    if (clickFirstBookCard()) {
      log('已点击首页第一本书的卡片');
      S.switching = true;
      setTimeout(function () { S.switching = false; }, 4000);
      return;
    }

    log('当前页面未发现书籍链接或卡片，等待页面内容');
    // 找不到书就什么都不做（避免"首页↔加载"无限循环）
  }

  // 间隔波动：严格按 -3,-2,-1,0,+1,+2,+3 的顺序循环，最小 1 秒
  var JITTER = [-3, -2, -1, 0, 1, 2, 3];
  var jIdx = 0;
  function nextDelay() {
    var d = S.seconds + JITTER[jIdx % JITTER.length];
    jIdx++;
    if (d < 1) d = 1;   // 基准太小时防止变成负数/0
    // 拟人化：偶尔停下来“细读”一会（约 1/8 概率，额外 1~4 秒）
    if (Math.random() < 0.12) d += 1 + Math.floor(Math.random() * 4);
    return d;
  }

  function schedule() {
    if (!S.running) return;
    // 先清掉可能还挂着的旧定时器。hostTick 提前触发 tick 后
    // 会再 schedule 一个新的，旧的那个到点又 tick 一次 —— 表现为"一次翻
    // 两页 / 间隔忽然变很短"。
    if (S.timer) { clearTimeout(S.timer); S.timer = null; }
    var d = nextDelay();
    log('下次翻页间隔 ' + d + 's');
    S.nextAt = Date.now() + d * 1000;   // 宿主驱动用：应翻时刻
    S.timer = setTimeout(function () { tick(); }, d * 1000);
  }

  function doFlip() {
    _cvCache.at = 0; _cvCache.fp = '';       // 取翻页前的真值，不吃缓存
    var before = canvasFingerprint();
    try { flip(); } catch (e) { return; }
    // 全书末页：翻页动作照发了但画面纹丝不动。末页常常连 DOM 文本都取不到
    // （正文画在 canvas 上，body.innerText 只剩百来字），结束标记检测不到，
    // 于是既判不出读完、又永远翻不动 —— 表现为停在「全书完」干等。
    // 这里用像素指纹兜底：翻页前后完全一致就累积 blankFlip，连续 3 次算读完。
    if (before) {
      var gen0 = S.gen;
      setTimeout(function () {
        // 期间换书/停止过，这次比对无意义
        if (gen0 !== S.gen || S.halted || S.switching) return;
        try {
          // canvasFingerprint 有 1.5s 缓存，这里必须强制重算，
          // 否则取到的就是翻页前的旧值，比对恒等 → 每本书都会被判成读完。
          _cvCache.at = 0; _cvCache.fp = '';
          var after = canvasFingerprint();
          if (after && after === before) S.blankFlip = (S.blankFlip || 0) + 1;
          else S.blankFlip = 0;
        } catch (e) {}
      }, 900);
    }
  }

  function tick() {
    S.nextAt = 0;   // 已执行本轮（宿主/定时器先到者执行，另一个因 nextAt=0 失效）
    try { markCurBook(); } catch (e) {}   // 记住在读的书，供换书时排除
    // 本轮执行即作废挂起的旧定时器，避免 hostTick 与 timer 双触发
    if (S.timer) { clearTimeout(S.timer); S.timer = null; }
    if (!S.running) return;
    // 正在跳转/换书：挂起翻页，等新书正文出现（避免误判"读完"再次跳走）。
    // 注意必须重新排程 —— 旧代码这里裸 return，定时器已执行完不再有下一个，
    // S.running 仍为 true 使 watchdog 不会重启，翻页链就此静默断掉。
    if (S.switching) { schedule(); return; }
    // 翻页点了但画面连续多轮纹丝不动 → 已到全书末页。
    // 放在快照判定之前：末页的 DOM 文本往往不足以让 isFinished 得出结论。
    if ((S.blankFlip || 0) >= 3 && document.readyState === 'complete'
        && !isBookDetailPage()) {
      log('翻页后画面连续 ' + S.blankFlip + ' 轮无变化 → 判定已到全书末页');
      S.blankFlip = 0;
      nextBook();
      return;
    }
    var cur = snap();
    // 快照异常（正文还没渲染出来，如翻页动画中/加载慢）：跳过本次判定，
    // 下次 tick 再来，不累计 stuck（防止误判读完跳走）
    var blank = !cur || cur.length < 30;
    if (blank) {
      // 快照已改为"视口文本"，纯图片页/插画页会取不到文字。
      // 这时不能干等（会永远停在这一页），照常翻页，只是不做读完判定。
      var raw = '';
      try { var ce = contentEl(); raw = (ce && ce.innerText) || ''; } catch (e) { raw = ''; }
      // canvas 渲染模式下 raw 永远很短，但页面确实有正文 → 照样翻页
      var hasCanvas = false;
      try { hasCanvas = document.querySelectorAll('canvas').length > 0; } catch (e) {}
      if ((raw.length >= 30 || hasCanvas) && S.pages < 5000) { doFlip(); }
      schedule(); return;
    }
    if (isFinished(cur)) {
      nextBook();
      return;
    }
    S.lastSnap = cur;
    doFlip();
    schedule();  // 每次翻页后重新调度，间隔有变化
  }

  // 巡检定时器。翻页本身由 tick 自己的 setTimeout 驱动，watchdog 只是
  // 「时段切换 / 登录态 / 样式被站点重写」的兜底，1.5 秒足够。
  // 软件渲染下这一轮开销不便宜：innerText 取全文会强制一次布局，
  // canvas 取样更是 GPU 回读，所以能省就省。
  function startWatchdog() {
    if (S.watchdog) clearInterval(S.watchdog);
    S.watchdog = setInterval(watchdog, 1500);
  }

  // ===== 阅读时间段 =====
  // 关键教训：flatpak 沙箱里 WebKit 的本地时区是错的（实测 GMT-0600 北美中部，
  // 而系统是 CST GMT+0800）。于是 16:20 被算成 02:20 → 永远判"时段外"，
  // autoPilot 一启动就被 watchdog 暂停，表现为"读一两秒就停"。
  // 解决办法：时间一律以宿主推送的"本地当天第几分钟"为准（hostMinutes），
  // 宿主用 Python 的 time 模块算，绝对准确；JS 自己算只作没推送时的兜底。
  var TZ = { offsetMin: null, hostMinutes: null, hostAt: 0 };

  function setTimezoneOffset(offMin) {
    if (typeof offMin === 'number' && Math.abs(offMin) <= 14 * 60) {
      TZ.offsetMin = offMin;
      log('时区校准：UTC' + (offMin >= 0 ? '+' : '') + (offMin / 60) + ' 小时');
    }
  }

  // 宿主推送当前本地时间（分钟数 + 该时刻的 UTC 毫秒），JS 用它 + 已过时间推算
  function setHostClock(localMinutes, utcMs) {
    if (typeof localMinutes === 'number' && localMinutes >= 0 && localMinutes < 1440) {
      TZ.hostMinutes = localMinutes;
      TZ.hostAt = (typeof utcMs === 'number' && utcMs > 0) ? utcMs : Date.now();
    }
  }

  function nowMinutes() {
    // ① 优先用宿主时钟（最可靠，完全绕开 WebView 时区）
    if (TZ.hostMinutes !== null) {
      var elapsed = Math.floor((Date.now() - TZ.hostAt) / 60000);
      var m = (TZ.hostMinutes + elapsed) % 1440;
      if (m < 0) m += 1440;
      return m;
    }
    // ② 有偏移：用绝对 UTC 毫秒 + 偏移推算
    if (TZ.offsetMin !== null) {
      var ld = new Date(Date.now() + TZ.offsetMin * 60000);
      return ld.getUTCHours() * 60 + ld.getUTCMinutes();
    }
    // ③ 兜底：JS 本地时间（沙箱内可能不准）
    var d = new Date();
    return d.getHours() * 60 + d.getMinutes();
  }

  // 判断当前是否在设定时段内；支持跨午夜（如 22:00 → 02:00）
  function inTimeWindow() {
    if (!S.winEnabled) return true;
    var n = nowMinutes(), a = S.winStart, b = S.winEnd;
    if (a === b) return true;                 // 起止相同视为全天
    if (a < b) return n >= a && n < b;         // 同一天内的区间
    return n >= a || n < b;                    // 跨午夜区间
  }

  function fmtMin(m) {
    var h = Math.floor(m / 60), mm = m % 60;
    return (h < 10 ? '0' : '') + h + ':' + (mm < 10 ? '0' : '') + mm;
  }

  // 元素是否真的在屏幕上可见（用于区分隐藏的登录弹层模板和真实弹窗）
  function isVisible(el) {
    if (!el) return false;
    var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    if (!r || r.width < 40 || r.height < 40) return false;
    if (r.bottom < 0 || r.right < 0) return false;
    if (r.top > (window.innerHeight || 0) || r.left > (window.innerWidth || 0)) return false;
    var st = window.getComputedStyle ? window.getComputedStyle(el) : null;
    if (st && (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') < 0.05)) {
      return false;
    }
    return true;
  }

  // 是否处于登录/扫码相关页面（未登录时不能自动找书，否则会死循环跳转）
  function isLoginPage() {
    var href = location.href || '';
    // 只认明确的登录路由，避免误伤带类似字符的正常页面
    if (/\/(login|passport|signin)(\/|\?|$)/i.test(href)) return true;

    // 已经在阅读器里了：除非有真实可见的扫码弹层，否则绝不判成登录页。
    // （阅读页正文本来就没有书籍链接，早年用"无书链接 + 有扫码字样"判断会误伤，
    //   导致刚翻一页就被暂停，必须靠"真实可见的二维码弹层"这一条硬证据）
    if (isReaderPage()) {
      return hasVisibleQrDialog();
    }

    // 未进阅读器：同样只认真实可见的扫码弹层
    if (hasVisibleQrDialog()) return true;

    // 明确的登录提示文字 + 页面上找不到任何书 → 认为需要登录
    var bodyTxt = bodyText();
    var txt = bodyTxt.slice(0, 3000);
    if (/请先登录|请登录后|登录后可|手机号登录|登录微信读书/.test(txt)) {
      if (collectBookUrls().length === 0) return true;
    }
    // 真正的白屏（连标题/导航都没有）才认为是异常页面；
    // 阈值不能定太高，首页正文里出现"登录"两个字是常态
    if (txt.replace(/\s/g, '').length < 30 && collectBookUrls().length === 0) return true;
    return false;
  }

  // 是否存在"真实可见"的扫码登录弹层（唯一的登录判定硬证据）
  // 判定要求同时满足两条，避免把普通图片/封面误当二维码：
  //   a) 页面上能看到"使用微信扫一扫登录/扫码登录"这句提示文字
  //   b) 同时有一个可见的、近似正方形的二维码元素（100~600px）
  function hasVisibleQrDialog() {
    var bodyTxt = bodyText();
    if (!/使用微信扫一扫登录|微信扫一扫登录|扫码登录|微信扫码登录/.test(bodyTxt)) {
      return false;
    }
    var cands = document.querySelectorAll(
      'img[src*="qr"], canvas.qrcode, .login_qrcode, .wr_login_dialog, ' +
      '[class*="qrcode"], [class*="QRCode"], [class*="loginDialog"], [class*="login_dialog"]');
    for (var i = 0; i < cands.length; i++) {
      var el = cands[i];
      if (!isVisible(el)) continue;
      var r = el.getBoundingClientRect();
      if (r.width < 100 || r.height < 100) continue;
      // 二维码是近似正方形，且不会太大（避免把整页容器当成二维码）
      var ratio = r.width / r.height;
      if (ratio > 0.7 && ratio < 1.43 && r.width <= 600) return true;
    }
    return false;
  }

  // 每秒巡检：
  //  - 离开时段 → 自动暂停；进入时段 → 解除手动暂停
  //  - 时段内且无人值守：不在阅读页就自动找书；已进书却没在翻页就自动开始
  //  - 手动暂停标记保证用户在时段内点暂停后不会被立刻拉起
  // ===== 外观：浅色阅读主题 + 纯阅读模式 =====
  // 微信读书自己用 body 上的 wr_whiteTheme 类控制浅色，页面上那个「太阳」按钮
  // （button.readerControls_item.white）就是开关。这里直接点它，避免自己写一套
  // 颜色去盖站点样式（站点用内联样式，硬盖很容易留白块/花屏）。
  var LOOK = { light: false, pure: false };

  function themeIsLight() {
    var b = document.body ? (document.body.className || '') : '';
    return /wr_whiteTheme/.test(b);
  }

  // 浅色主题下的正文颜色。
  // 踩过的两个坑：
  // 1) 站点在 .readerChapterContent_container 上写了内联
  //    color: rgb(238,240,244)（深色主题的浅字），普通样式表规则压不住；
  // 2) 正文结构分层很多（.readerChapterContent / .reader_flyleaf_page /
  //    .wr_flyleaf_page_bookIntro_content ...），逐个列选择器必然漏。
  // 所以用「通配后代 + !important」的样式表打底，再对可能带内联的少数
  // 容器用 style.setProperty(..., 'important') 补刀。
  function applyLightTextFix(on) {
    var id = '__wr_lighttext';
    var st = document.getElementById(id);
    if (!on) {
      if (st && st.parentNode) st.parentNode.removeChild(st);
      // 同时清掉之前打的内联补丁
      var clear = ['.readerChapterContent_container', '.readerChapterContent',
                   '.wr_various_font_provider_wrapper'];
      for (var i = 0; i < clear.length; i++) {
        var ns = document.querySelectorAll(clear[i]);
        for (var j = 0; j < ns.length; j++) ns[j].style.removeProperty('color');
      }
      return;
    }
    if (!st) {
      st = document.createElement('style');
      st.id = id;
      (document.head || document.documentElement).appendChild(st);
      // 关键：正文元素的 class 五花八门（renderTargetPageInfo_header、
      // wr_flyleaf_page_bookIntro_content、outline_... 等），逐个列必然漏。
      // 而它们祖先层级也不统一，所以直接在 body 下通配 —— 浅色模式下
      // 整页本来就该是深字浅底，这样最稳。
      //
      // 另外：微信读书的「书籍介绍」首屏是一个 introDialog 弹层，
      // 它自带一层 rgba(50,50,50,0.8) 的深色蒙层。文字就算改成纯黑，
      // 叠在这层 80% 灰蒙层上也会被混成 #B2B2B2（实测 178,178,178），
      // 看起来就是"浅灰字看不见"。所以浅色模式下必须把蒙层也换成浅色。
      st.textContent =
        'body.wr_whiteTheme,' +
        'body.wr_whiteTheme *{' +
        'color:#000000 !important;' +
        '-webkit-text-fill-color:#000000 !important;' +
        '}' +
        'body.wr_whiteTheme [class*="introDialog"],' +
        'body.wr_whiteTheme [class*="introDialog"] *{' +
        'background-color:transparent !important;' +
        'background-image:none !important;' +
        '}' +
        // introDialog 容器本身给个浅底，避免直接透出下层深色
        'body.wr_whiteTheme [class*="introDialog"]{' +
        'background-color:rgba(255,255,255,0.96) !important;' +
        '}' +
        // 遮罩层改成极淡的白色
        'body.wr_whiteTheme [class*="mask"],' +
        'body.wr_whiteTheme [class*="Mask"],' +
        'body.wr_whiteTheme .wr_mask{' +
        'background-color:rgba(0,0,0,0.08) !important;' +
        '}' +
        // 关键：实测正文 computed color 已是 #000000，但屏幕像素是 #646468
        // （≈255*0.4，正好等于"黑字以 60% 不透明度叠在白底"）。
        // 说明站点给正文容器设了 opacity≈0.6（翻页淡入残留/阅读效果），
        // 光改 color 没用，必须把正文层强制恢复为完全不透明。
        'body.wr_whiteTheme .readerChapterContent,' +
        'body.wr_whiteTheme .readerChapterContent *,' +
        'body.wr_whiteTheme #preRenderContainer,' +
        'body.wr_whiteTheme #preRenderContainer *,' +
        'body.wr_whiteTheme .renderTargetContent,' +
        'body.wr_whiteTheme .renderTargetContent *{' +
        'opacity:1 !important;' +
        'filter:none !important;' +
        'mix-blend-mode:normal !important;' +
        '-webkit-text-fill-color:#000000 !important;' +
        'color:#000000 !important;' +
        '}';
    }
    // 内联样式优先级高于样式表，必须直接改元素。
    // 只在值确实不同时才写：重复 setProperty 同一个值仍会让内联样式标脏，
    // 触发一轮样式重算 + 重绘，软件渲染下就是一次看得见的顿。
    // 用「读当前内联值再比较」而不是打标记 —— 站点若中途重置颜色，还能补回去。
    var inline = ['.readerChapterContent_container', '.readerChapterContent',
                  '.wr_various_font_provider_wrapper', '.reader_flyleaf_container'];
    for (var k = 0; k < inline.length; k++) {
      var nodes = document.querySelectorAll(inline[k]);
      for (var m = 0; m < nodes.length; m++) {
        var el = nodes[m];
        var cur = el.style.getPropertyValue('color');
        if (cur === 'rgb(0, 0, 0)' || cur === '#000000' || cur === 'black') continue;
        el.style.setProperty('color', '#000000', 'important');
      }
    }
  }

  function applyLightTheme(on) {
    LOOK.light = !!on;
    if (!document.body) return;
    // 实测：站点自身的浅色开关就是 body 上的 wr_whiteTheme 类，
    // 直接加类立即生效（正文底色 28,28,29 → 255,255,255），
    // 比模拟点击那个「太阳」按钮可靠得多（按钮可能还没渲染/被隐藏）。
    if (on) {
      if (!themeIsLight()) document.body.classList.add('wr_whiteTheme');
      applyLightTextFix(true);
    } else {
      document.body.classList.remove('wr_whiteTheme');
      applyLightTextFix(false);
    }
  }

  // 纯阅读模式：隐藏站点自带的顶栏与右侧竖条（翻页控件在底部，不受影响）。
  // 只隐藏，不删除 —— 事件监听都还在，自动翻页照常工作。
  function applyPureMode(on) {
    LOOK.pure = !!on;
    var st = document.getElementById('__wr_pure');
    // body 上加 pure_mode 类：本地书的 CSS 靠它隐藏顶栏/翻页条
    if (document.body) {
      if (on) document.body.classList.add('pure_mode');
      else document.body.classList.remove('pure_mode');
    }
    if (!on) {
      if (st && st.parentNode) st.parentNode.removeChild(st);
      return;
    }
    if (!st) {
      st = document.createElement('style');
      st.id = '__wr_pure';
      (document.head || document.documentElement).appendChild(st);
    }
    st.textContent =
      '.readerControls{display:none !important;}' +
      '.readerTopBar{display:none !important;}' +
      '.wr_readerTopBar{display:none !important;}' +
      // 本地书（book_convert.py 生成）的顶栏/翻页条/浮动书签
      'body.pure_mode .wrTopBar{opacity:0 !important;pointer-events:none !important;}' +
      'body.pure_mode .wrPager{opacity:0 !important;pointer-events:none !important;}' +
      'body.pure_mode .wrFloat{opacity:0 !important;}' +
      'body.pure_mode .wrPager:hover{opacity:1 !important;pointer-events:auto !important;}';
  }

  function setLook(lightOn, pureOn) {
    applyLightTheme(lightOn);
    applyPureMode(pureOn);
  }

  // 每次页面变化后轻微重放一次（站点重渲染会把我加的 style 冲掉）
  function refreshLook() {
    if (LOOK.pure && !document.getElementById('__wr_pure')) applyPureMode(true);
    // body 的 class 每次翻章都会被站点重写，pure_mode 要跟着补回来
    if (LOOK.pure && document.body &&
        !document.body.classList.contains('pure_mode')) {
      document.body.classList.add('pure_mode');
    }
    // 站点每次翻章都会重写 body 的 class 和内联样式，所以每轮都补一次。
    // 只做属性赋值，开销极小。
    if (LOOK.light) {
      if (!themeIsLight()) document.body.classList.add('wr_whiteTheme');
      // 站点重渲染会清掉 head 里的 style，所以这里也只补节点、不重设内容
      if (!document.getElementById('__wr_lighttext')) applyLightTextFix(true);
      else applyLightTextFix(true);   // 内联补丁每轮都刷新（很便宜）
    }
  }

  function watchdog() {
    if (S.halted || S.hardStop) {
      // 自动熔断（trip）冷却 90 秒后自动恢复；
      // 用户主动停止（'1' / hardStop）依然保持停止，等手动点开始。
      try {
        var hv = localStorage.getItem('__wr_halted');
        var tat = parseInt(localStorage.getItem('__wr_trip_at') || '0', 10) || 0;
        if (!S.hardStop && hv === 'trip' && tat && Date.now() - tat > 90000) {
          clearHalt();
          log('自动熔断冷却结束，恢复阅读（若仍反复跳转会再次熔断保护）');
        }
      } catch (e) {}
      return;
    }
    // 分频：样式补丁和登录判定都是重活（querySelectorAll / innerText / canvas 回读），
    // 没必要每次都做。站点只在翻章时重写 body class，而翻章间隔 20 秒起，
    // 所以 3 秒兜一次绰绰有余。
    S.tick = (S.tick || 0) + 1;
    var heavy = (S.tick % 2 === 1);

    if (heavy) refreshLook();
    var active = inTimeWindow();
    if (active !== S.winActive) {
      S.winActive = active;
      if (active) {
        S.manualPause = false;
        log('进入阅读时间段 ' + fmtMin(S.winStart) + '-' + fmtMin(S.winEnd));
      } else if (S.running) {
        pause(true);   // 系统暂停：回到时段内能自动恢复
        log('离开阅读时间段，自动暂停');
      }
    }
    if (!active) return;

    // 需要登录（弹出真实的扫码框）：立刻暂停翻页并停止一切自动动作，
    // 否则会反复关掉登录框/继续翻页，导致无法扫码。
    // 注意：只在"确实存在可见扫码弹层"时才暂停，避免误判把正常阅读掐掉。
    // 页面加载中（翻页/导航的 DOM 半成品阶段）不做登录判定——
    // 此时弹层/文案结构不完整，误判会触发"已自动暂停"，加载完又自动恢复，
    // 表现为"动不动已暂停、一会儿又自己读了、恢复时卡一下"。
    if (heavy && document.readyState === 'complete' && isLoginPage()) {
      if (S.running) {
        pause(true);
        log('检测到扫码登录框，已自动暂停（登录后会自动继续）');
      } else if (!S._loginLogged) {
        S._loginLogged = true;
        log('等待扫码登录中（登录后会自动开始阅读）');
      }
      return;
    }
    S._loginLogged = false;

    if (S.autoPilot) {
      if (S.switching) return;
      // 页面尚未加载完成（导航中/正文渲染中）：什么都不做，避免误判后反复跳转
      if (document.readyState !== 'complete') {
        if (!S._rsLogged) { S._rsLogged = true; log('页面加载中（' + document.readyState + '），稍后自动找书'); }
        return;
      }
      S._rsLogged = false;
      // 用户手动回首页/书架后停在首页；若用户自己点进一本书（reader/book 路由），
      // 说明又要读了，解除停留并恢复自动阅读。
      if (homeHoldGet()) {
        if (inBookRoute() && !S._holdSelf) {
          // 从导航页自己点进一本书：解除停留，恢复自动阅读
          homeHoldSet(false, true);
          log('已回到书籍页面，恢复自动阅读');
        } else {
          // 有停留标记但还在书里（多半是回首页的导航还没完成）→ 继续等
          if (!S._holdLogged) { S._holdLogged = true; log('已停在首页（手动回首页），不自动找书'); }
          return;
        }
      }
      S._holdLogged = false;
      if (!isReaderPage()) {
        autoFindBook();            // 打开软件/读完换书后自己找书
      } else {
        if (pickPendingGet()) {        // 已成功进入新书正文 → 本次换书闭环
          pickPendingSet(false); pickAttemptsReset();
          log('已进入新书正文，换书完成');
        }
        rememberBook();            // 记住这本书，下次启动直接续读
        if (!S.running && !S.manualPause) start(S.seconds);   // 已进书但未翻页 → 自动开始
      }
    }
  }

  // 宿主调用：enable=true 开启时段控制，startMin/endMin 为 0-1439 的分钟数
  // nest=true 表示宿主正在批量应用设置（还会紧接着改 autoPilot），
  // 此时不要立刻跑 watchdog，等批量设置完成后再由 setAutoPilot 统一触发，
  // 避免中间态（时段已改、无人值守还是旧值）导致刚读一两秒就被暂停。
  function setTimeWindow(enable, startMin, endMin, nest) {
    S.winEnabled = !!enable;
    if (typeof startMin === 'number') S.winStart = startMin;
    if (typeof endMin === 'number') S.winEnd = endMin;
    S.winActive = null;   // 强制下一次 watchdog 重新判定并立即执行
    log(enable
      ? ('阅读时间段设为 ' + fmtMin(S.winStart) + '-' + fmtMin(S.winEnd))
      : '阅读时间段已关闭（改为手动控制）');
    if (!nest) watchdog();
  }

  function clearHalt() {
    S.halted = false; S.hardStop = false;
    try { localStorage.removeItem('__wr_halted'); } catch (e) {}
    resetJumps();   // 用户主动开始 → 重置熔断计数
  }

  // 程序新启动（用户重新打开软件）时调用：
  // 清掉上次残留的“停止”标记，让它按默认设置自动开始阅读。
  // 注意与页面内跳转区分——跳转时不会调用，所以本次点“停止”依然有效。
  function freshStart() {
    clearHalt();
    homeHoldSet(false, true);   // 重新打开软件：回到正常的无人值守流程
    S.manualPause = false;
    S.pages = 0; S.stuck = 0; S.lastSnap = ''; S.blankFlip = 0;
    log('新会话启动：清除上次停止标记，准备自动阅读');
    watchdog();
  }

  function start(sec) {
    clearHalt();            // 手动开始 → 解除停止状态
    homeHoldSet(false);     // 用户手动开始 → 解除"停在首页"状态
    // 手动开始必须一并清掉"用户暂停"标记，否则点继续后
    // 翻页是恢复了，但状态行一直显示"已暂停"、阅读时长也不计入统计。
    S.manualPause = false;
    if (typeof sec === 'number' && sec > 0) S.seconds = sec;
    if (S.running) return;
    S.running = true;
    S.blankFlip = 0;
    S.bookTitle = title();
    log('开始自动阅读，基准间隔 ' + S.seconds + 's（±3s 波动）');
    schedule();
  }

  // auto=true 表示系统自动暂停（如扫码弹层/离开时段）：
  //   此时不设 manualPause，条件恢复后能自动接着读
  // auto=false（默认）表示用户主动暂停：时段内不再自动拉起
  function pause(auto) {
    S.running = false;
    if (!auto) S.manualPause = true;
    if (S.timer) { clearTimeout(S.timer); S.timer = null; }
    log(auto ? '已自动暂停' : '已暂停');
  }

  // 无人值守开关：开启后立即触发一次找书/开始
  // fromHost=true 表示是宿主在页面加载后自动套用设置，不应解除用户的“停止”决定
  function setAutoPilot(enable, fromHost) {
    var wasOn = S.autoPilot;
    S.autoPilot = !!enable;
    if (enable) {
      if (fromHost) {
        // 页面自动重放：若处于停止状态则保持停止，不自动恢复
        if (S.halted || S.hardStop) {
          log('保持停止状态（可点“开始”或重新勾选无人值守恢复）');
          return;
        }
        if (homeHoldGet()) {
          // 手动回首页的停留标记跨页保留：重放设置时不能把它清掉
          log('保持首页停留状态（点“开始”或打开一本书继续）');
          return;
        }
      } else {
        clearHalt();   // 用户主动开启 → 解除停止
        // 只有"无人值守"从关到开（用户主动勾选）才解除首页停留；
        // 改时间段/外观等其它设置也会走 apply_settings(false)，不能顺带跳回书里。
        if (!wasOn) homeHoldSet(false, true);
      }
    }
    S.manualPause = false;
    log(S.autoPilot ? '已开启无人值守（自动找书/自动换书）' : '已关闭无人值守（改为手动）');
    watchdog();
  }

  function stop() {
    S.halted = true;        // 彻底停止：watchdog 不再自动找书/换书/开始
    S.gen++;                // 作废已排队但还没执行的跳转
    S.switching = false;
    pause();
    S.pages = 0; S.stuck = 0; S.lastSnap = ''; S.blankFlip = 0;
    // 持久化：页面重载/重新注入脚本后仍保持停止，避免又自动跳走影响扫码登录
    try { localStorage.setItem('__wr_halted', '1'); } catch (e) {}
    log('已停止（自动跳转全部关闭，可正常扫码登录）');
  }

  function setIntervalSec(sec) {
    S.seconds = sec;
    if (S.running) {
      if (S.timer) clearTimeout(S.timer);
      schedule();
    }
    log('基准间隔设为 ' + sec + 's（±3s 波动）');
  }

  function status() {
    return JSON.stringify({
      running: S.running, seconds: S.seconds, pages: S.pages,
      title: S.bookTitle || title(), stuck: S.stuck, blankFlip: S.blankFlip || 0,
      // winActive 实时计算：不能依赖 watchdog 缓存的 S.winActive，
      // 因为登录页/暂停时 watchdog 会提前 return，缓存值可能永远是 null（显示"时段外"）
      winEnabled: S.winEnabled, winActive: inTimeWindow(),
      winStart: S.winStart, winEnd: S.winEnd,
      autoPilot: S.autoPilot, reader: isReaderPage(),
      rs: document.readyState, halted: S.halted || S.hardStop,
      manualPause: S.manualPause, switching: S.switching,
      // 页面是否可见。微信自己只在 visible 时计阅读时长（实测：窗口最小化时
      // 一次都不上报，窗口可见时每 30 秒上报一次 rt=30），宿主统计要和它对齐。
      visible: document.visibilityState === 'visible',
      homeHold: homeHoldGet(),
      ready: true
    });
  }

  window.__WR = {
    start: start, pause: pause, stop: stop,
    setInterval: setIntervalSec, status: status,
    setTimeWindow: setTimeWindow, inTimeWindow: inTimeWindow,
    setTimezoneOffset: setTimezoneOffset, setHostClock: setHostClock,
    setAutoPilot: setAutoPilot,
    freshStart: freshStart,
    setHomeHold: homeHoldSet,
    setLook: setLook,
    flip: flip, flipPrev: flipPrev, nextBook: nextBook,
    // 宿主后台驱动：窗口最小化后 WebKit 会节流 JS 定时器，
    // 由宿主 3 秒轮询调这里兜底。只在"应翻时刻已到"时才真正 tick，幂等。
    hostTick: function (force) {
      try {
        if (!S.running || S.switching) return;
        // force=true：后台长时间无进展时由宿主强推一轮，仍然走 tick 的
        // 读完判定/空快照保护，不会像裸 flip 那样在末页继续空翻。
        if (force) { tick(); return; }
        if (!S.nextAt) return;
        if (Date.now() + 800 >= S.nextAt) { tick(); }
      } catch (e) {}
    },
    pickGuess: pickGuessBook,
    toggleBookmark: toggleBookmark, bookmarkProbe: bookmarkProbe,
    log: log, __ready: true,
    // 诊断出口：排查"为什么不动"时可以直接调用
    diag: function () {
      return JSON.stringify({
        href: location.href,
        reader: isReaderPage(),
        login: isLoginPage(),
        qrDialog: hasVisibleQrDialog(),
        bookUrls: collectBookUrls().length,
        pickPending: pickPendingGet(),
        guessTried: (guessState().tried || []).length,
        pager: pageTurnButtons().length,
        rs: document.readyState,
        nowMin: nowMinutes(),
        winActive: inTimeWindow(),
        running: S.running, autoPilot: S.autoPilot,
        halted: S.halted || S.hardStop, manualPause: S.manualPause,
        homeHold: homeHoldGet(),
        bookmarks: bookmarkProbe()
      });
    }
  };

  // 监听用户点击站点「首页 / 我的书架」链接：跨页记住"这次是自己要回去的"，
  // 免得页面一加载就被无人值守又拉回书里。捕获阶段注册，站点路由拦截也拦不住。
  function bindHomeLinkClick() {
    try {
      if (window.__wrHomeClickBound) return;
      window.__wrHomeClickBound = true;
      document.addEventListener('click', function (ev) {
        try {
          var t = ev.target;
          while (t && t.nodeType === 1) {
            if (t.tagName === 'A') {
              var raw = t.getAttribute('href') || '';
              if (/^https?:\/\/weread\.qq\.com/.test(raw)) {
                raw = raw.replace(/^https?:\/\/weread\.qq\.com/, '') || '/';
              }
              var path = raw.split(/[?#]/)[0];
              // 不管是读者页还是首页/书架，点「首页」「我的书架」都算
              // 用户主动回导航页：置停留，别让无人值守马上又跳进书里。
              if (path === '/' || path === '/web/shelf' || path === '/web/shelf/') {
                homeHoldSet(true);
              }
              break;
            }
            t = t.parentNode;
          }
        } catch (e) {}
      }, true);
    } catch (e) {}
  }

  // 恢复持久停止标记：上次用户点了“停止”，本次打开保持不自动跳，等用户手动开始
  try {
    if (localStorage.getItem('__wr_halted') === '1') {
      S.halted = true; S.hardStop = true; S.autoPilot = false;
    }
  } catch (e) {}

  bindHomeLinkClick();
  startWatchdog();
  log('自动阅读脚本已注入');
})();
