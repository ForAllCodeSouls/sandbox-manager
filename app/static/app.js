(function () {
  "use strict";

  const SHARE_MODE = location.pathname.startsWith("/s/");
  const SHARE_TOKEN = SHARE_MODE ? decodeURIComponent(location.pathname.split("/")[2] || "") : null;

  // Declared before `state`: loadCmdHistory() runs inside that object literal,
  // and a const read from its temporal dead zone throws — which the loader's own
  // try/catch swallowed, so the saved history silently came back empty.
  const CMD_HISTORY_KEY = "sbx_cmd_history";

  const state = {
    apiKey: localStorage.getItem("sbx_key") || "",
    list: [],
    current: null,
    shareSandbox: null,
    timer: null,
    refresh: null,
    history: loadCmdHistory(),
    // 1.9.54: ids the operator ticked in the list, keyed by id so a poll that
    // rebuilds a card can paint the square back the way it was.
    // 1.9.76: the value is the name as it read when you ticked it, not `true`.
    // A ticked box can be deleted by someone else, and then the id is all that is
    // left -- which is exactly when you need a name to say what went missing.
    picked: {},
    // 1.9.84: ids already announced as expired, and whether the first pass has
    // run (the first pass only takes notes -- a page opened at 03:00 with a dead
    // sandbox in it has nothing to announce).
    expiredSeen: {},
    // 1.9.85: counts down to a heads-up two minutes out, keyed by the id's
    // expires_at so 续 1h re-arms it without any bookkeeping.
    soonSeen: {},
    // 1.9.86: a toast you were not looking at is a note slipped into a drawer.
    // While the tab is hidden these buckets collect the same news; the one
    // summary is delivered when you come back.
    awayExpired: [],
    awaySoon: [],
    // 1.9.87: a toast lives five seconds, the news does not. Expiry and
    // heads-up both leave a line here (last 30, localStorage) so "which one
    // died while I was at lunch" still has an answer after the toast is gone.
    notices: [],
    // 1.9.89: 全部 / 到期 / 快到期. Remembered per tab (sessionStorage), same
    // rule as the audit and job filters: a filter is a view you are in, not a
    // preference you saved.
    noticeFilter: "all",
    soonSeeded: false,
    expiredSeeded: false,
    // 1.9.76: the names that were ticked and then stopped existing, waiting to be
    // mentioned once on the bar instead of subtracting one from the count in
    // silence.
    pickedGone: [],
    histIdx: -1,
    ssh: null,
    sshShell: "bash",
    busy: false,
    down: false,
    loading: false,
    filter: "",
    // 1.9.59: what the last batch could not do, and what it was trying to do.
    // Kept as rows instead of one glued sentence so the pill can count them and
    // the dialog can lay name / id / reason out on their own lines.
    bulkFail: [],
    bulkFailVerb: "",
    // 1.9.63: when that batch ran, so a report that outlived the page can say
    // how old it is instead of posing as this minute's news.
    bulkFailAt: 0,
    // 1.9.66: the last few failed batches, newest first. The three fields above are
    // always this list's head (see syncHead), so nothing else had to learn a list.
    reports: [],
    // 1.9.62: the last reversible batch, kept so its toast can offer 撤销 until
    // the next batch replaces it.
    lastUndo: null
  };
  // History navigation starts at the newest entry; -1 made the first ArrowUp
  // jump to the oldest command instead of the last one typed.
  state.histIdx = state.history.length;

  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  // The 命令 box is used in bursts ("docker ps", "ls -al", curl probes). Keeping
  // the last 100 lines in localStorage costs nothing and saves retyping.
  function loadCmdHistory() {
    try {
      const raw = JSON.parse(localStorage.getItem(CMD_HISTORY_KEY) || "[]");
      if (!Array.isArray(raw)) return [];
      return raw.filter((line) => typeof line === "string" && line.trim()).slice(-100);
    } catch (e) {
      return [];
    }
  }

  function saveCmdHistory() {
    try { localStorage.setItem(CMD_HISTORY_KEY, JSON.stringify(state.history.slice(-100))); }
    catch (e) { /* private mode */ }
  }

  /* ------------------------------------------------------------ helpers */
  class ApiError extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }

  // Returned by api() when the server answered 304: the caller keeps whatever it
  // already had instead of parsing an empty body as a failure.
  const NOT_MODIFIED = { notModified: true };
  const ETAGS = {};

  async function api(path, opts = {}) {
    const { method = "GET", json, body, raw = false, admin = true, etag = false, meta = null } = opts;
    const headers = {};
    if (admin && state.apiKey) headers["Authorization"] = "Bearer " + state.apiKey;
    if (etag && ETAGS[path]) headers["If-None-Match"] = ETAGS[path];
    let payload;
    if (json !== undefined) { headers["Content-Type"] = "application/json"; payload = JSON.stringify(json); }
    else if (body !== undefined) { headers["Content-Type"] = "application/octet-stream"; payload = body; }
    // A fetch with no deadline is a UI that hangs forever behind a dead
    // reverse proxy. Downloads and uploads get a longer rope than JSON calls.
    const timeout = opts.timeout !== undefined ? opts.timeout : (raw || body !== undefined ? 300000 : 20000);
    const controller = timeout > 0 && typeof AbortController === "function" ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), timeout) : null;
    let res;
    try {
      res = await fetch(path, {
        method, headers, body: payload, credentials: "same-origin",
        cache: "no-store",
        signal: controller ? controller.signal : undefined
      });
    } catch (err) {
      const timedOut = err && err.name === "AbortError";
      throw new ApiError(
        timedOut ? "请求超时（" + Math.round(timeout / 1000) + " 秒）" : "无法连接 manager：" + err.message,
        0
      );
    } finally {
      if (timer) clearTimeout(timer);
    }
    const tag = res.headers.get("etag");
    if (meta) { meta.status = res.status; meta.etag = tag || ""; }
    if (res.status === 401) throw new ApiError("API Key 无效或未填写", 401);
    if (res.status === 304) {
      if (tag) ETAGS[path] = tag;
      return NOT_MODIFIED;
    }
    if (!res.ok) {
      let detail = res.statusText;
      let rid = res.headers.get("x-request-id") || "";
      try {
        const j = await res.json();
        if (j && j.detail) detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
        if (j && j.request_id) rid = j.request_id;
      } catch (e) {}
      const err = new ApiError(detail, res.status);
      err.requestId = rid;
      // Server-side faults are the ones the user has to quote to an operator;
      // 4xx messages are usually self-explanatory and stay clean.
      if (rid && res.status >= 500) err.message = detail + "（追踪号 " + rid + "）";
      throw err;
    }
    if (etag && tag) ETAGS[path] = tag;
    if (raw) return res;
    if (res.status === 204) return null;
    const ct = res.headers.get("content-type") || "";
    return ct.indexOf("json") >= 0 ? res.json() : res.text();
  }

  // 1.9.69: three panels now remember what they were asked (the sandbox list
  // since 1.9.56, the audit panel since 1.9.67, the jobs sheet since 1.9.68), and
  // three of them announced it in three slightly different sentences. One place
  // says it now -- and every one of the three carries the same single way back
  // out: a filter restored without being asked for is only acceptable if
  // dropping it is one click, not a hunt through five controls.
  // 1.9.73: a restored filter is news about a state, and that state ends the
  // moment you touch the same controls by hand. Leaving the notice up for its
  // full nine seconds then reads as "this is still what is in force" -- and its
  // 放掉 button offers to undo something you already changed.
  let restoreNote = null;

  function restoredToast(what, words, drop) {
    if (!words || !words.length) return;
    const node = toast("已恢复上次的" + what + "：" + words.join(" · "), "ok",
                       { label: "放掉", run: drop });
    if (!node) return;
    restoreNote = { what: what, node: node, armed: false };
    // The restore finishes by re-reading, and re-reading saves -- the very call
    // that would retire this notice. So it is armed on the next task, not now:
    // anything that writes a filter in this same turn is still the restore
    // itself, and anything after it is the user.
    setTimeout(() => {
      if (restoreNote && restoreNote.node === node) restoreNote.armed = true;
    }, 0);
  }

  // Called by the same code that writes those filters, so "the notice is gone"
  // and "the condition changed" are one event, not two that can drift apart.
  function retireRestoreNote(what) {
    if (!restoreNote || restoreNote.what !== what || !restoreNote.armed) return;
    const node = restoreNote.node;
    restoreNote = null;
    if (!node || !node.parentNode) return;
    node.style.opacity = "0";
    node.style.transition = "opacity .18s";
    setTimeout(() => node.remove(), 200);
  }

  function toast(message, kind, action) {
    const wrap = $("toasts");
    if (!wrap) return;
    // Four is the point where stacked toasts start covering the toolbar; the
    // oldest one leaves instead of pushing the page down.
    while (wrap.children.length >= 4) wrap.firstElementChild.remove();
    const node = el("div", "toast " + (kind || ""));
    node.appendChild(el("span", "toast-text", message));
    // 1.9.62: a toast may carry one action (「撤销」). The button stops the
    // click from bubbling, because the toast's own job on click is to disappear.
    if (action) {
      const act = el("button", "toast-act", action.label);
      act.onclick = (e) => {
        e.stopPropagation();
        node.remove();
        action.run();
      };
      node.appendChild(act);
    }
    node.setAttribute("role", kind === "err" ? "alert" : "status");
    node.setAttribute("aria-live", kind === "err" ? "assertive" : "polite");
    node.title = "点击关闭";
    node.onclick = () => node.remove();
    wrap.appendChild(node);
    // A toast that vanishes while the pointer is on it is a toast nobody can
    // read (or click). Hovering holds it, leaving restarts the clock.
    // 1.9.30: how long a toast stays is about how much there is to do about it.
    // A red "docker 没响应，这轮没删无主容器" needs reading time; a green "已复制"
    // only needs a glance. Three seconds for both meant the error was gone before
    // anyone finished the sentence. 1.9.62: a toast you can act on (撤销) is a
    // decision, not a notice -- it gets a longer floor than any plain one.
    const base = kind === "err" ? 6000 : kind === "warn" ? 4200 : 2600;
    const hold = action ? Math.max(base, 9000) : base;
    let fade = 0;
    let drop = 0;
    const schedule = () => {
      clearTimeout(fade);
      clearTimeout(drop);
      fade = setTimeout(() => { node.style.opacity = "0"; node.style.transition = "opacity .3s"; }, hold - 400);
      drop = setTimeout(() => node.remove(), hold);
    };
    node.addEventListener("mouseenter", () => { clearTimeout(fade); clearTimeout(drop); });
    node.addEventListener("mouseleave", schedule);
    schedule();
    return node;
  }

  // ---------------------------------------------------------------- busy buttons
  // 1.9.32: every button here starts a request that takes seconds -- docker df,
  // an image sweep, a snapshot copy -- and nothing stopped a second click. A
  // double tap queued the same job twice; on 「清理悬空镜像」 that is two sweeps
  // racing over the same dangling images, and on 「删除」 it is a 404 toast right
  // after a success toast. withBusy() lets the first click own the button until
  // its promise settles, and says what it is doing while it holds it.
  async function withBusy(btn, label, fn) {
    if (!btn || btn.dataset.busy === "1") return;
    const wasLabel = btn.textContent;
    const wasDisabled = btn.disabled;   // 拉回副本 / 补算摘要 start out disabled
    btn.dataset.busy = "1";
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    if (label) btn.textContent = label;
    try {
      return await fn();
    } finally {
      delete btn.dataset.busy;
      btn.disabled = wasDisabled;
      btn.removeAttribute("aria-busy");
      btn.textContent = wasLabel;
    }
  }

  // ---------------------------------------------------------------- loading
  // 1.9.31: a panel that shows nothing while it waits reads as "没有数据" for as
  // long as docker takes -- and docker df takes seconds by design. Say it is
  // loading instead, in the same card language as the empty state, but only when
  // there is nothing on screen to keep: a refresh must not blink the table it
  // already has (that flicker is what makes a live panel feel broken).
  function loadingBox(label) {
    const box = el("div", "empty-box loading");
    box.appendChild(el("p", "", label || "正在读"));
    return box;
  }

  function beginLoad(container, label) {
    if (!container.firstElementChild) container.replaceChildren(loadingBox(label));
  }

  // ---------------------------------------------------------------- empty state
  // "Nothing here" and "this failed" used to be written out fifteen times, each
  // copy a hint div with its own inline padding and colour, so every panel's
  // empty state looked slightly different from its neighbour. One builder fixes
  // that -- and it is a plain block, because these panels are div.stat-table
  // containers (rows get an anonymous table box), not real <table> elements
  // (1.9.30).
  function emptyBox(text, hint, tone) {
    const box = el("div", "empty-box" + (tone ? " " + tone : ""));
    box.appendChild(el("p", "", text));
    if (hint) box.appendChild(el("span", "", hint));
    return box;
  }

  function failedBox(err) {
    return emptyBox("没取到数据：" + ((err && err.message) || err),
                    "稍后重试一次，或刷新页面", "err");
  }

  // ---------------------------------------------------------------- pagers
  // 1.9.35: one pager for every long list. Before this the jobs table cut
  // itself off at forty rows with nothing on screen saying so -- job 41, and
  // the 「重试」button that lives on it, simply did not exist for the operator.
  const PAGE_SIZES = [20, 40, 100];

  function pagerBar({ total, page, pageSize, onPage, onSize }) {
    const wrap = el("div", "pager");
    const pages = Math.max(1, Math.ceil(total / pageSize));
    const cur = Math.min(Math.max(1, page), pages);
    wrap.appendChild(el("span", "pager-total",
      "共 " + total + " 条 · 第 " + cur + " / " + pages + " 页"));
    const size = el("select", "pager-size");
    size.setAttribute("aria-label", "每页条数");
    PAGE_SIZES.forEach((n) => {
      const opt = el("option", "", n + " 条/页");
      opt.value = String(n);
      if (n === pageSize) opt.selected = true;
      size.appendChild(opt);
    });
    size.onchange = () => onSize(parseInt(size.value, 10) || pageSize);
    wrap.appendChild(size);
    const prev = el("button", "tiny", "上一页");
    prev.disabled = cur <= 1;
    prev.onclick = () => onPage(cur - 1);
    wrap.appendChild(prev);
    const next = el("button", "tiny", "下一页");
    next.disabled = cur >= pages;
    next.onclick = () => onPage(cur + 1);
    wrap.appendChild(next);
    if (pages > 2) {
      // Only worth a box once there is a page to jump to that the two buttons
      // make slow. Enter works too: the page is already a text field.
      const jump = el("input", "pager-jump");
      jump.type = "text";
      jump.inputMode = "numeric";
      jump.placeholder = "页码";
      jump.setAttribute("aria-label", "跳到第几页");
      const go = el("button", "tiny", "跳转");
      go.onclick = () => {
        const n = parseInt(jump.value, 10);
        if (!n || n < 1 || n > pages) {
          toast("页码在 1 到 " + pages + " 之间", "warn");
          return;
        }
        onPage(n);
      };
      jump.onkeydown = (ev) => { if (ev.key === "Enter") { ev.preventDefault(); go.onclick(); } };
      wrap.appendChild(jump);
      wrap.appendChild(go);
    }
    return wrap;
  }

  // Polling a hidden tab is pure waste: the list, the sparklines and the jobs
  // panel each asked the manager every few seconds while nobody was looking.
  // Every recurring refresh goes through poll(), and becoming visible again
  // refreshes immediately so the console is never stale on return.
  function poll(fn, ms) {
    return setInterval(() => {
      if (document.hidden) return;
      try { fn(); } catch (e) { /* one bad tick must not kill the interval */ }
    }, ms);
  }

  function fmtDuration(seconds) {    if (seconds <= 0) return "已到期";
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = Math.floor(seconds % 60);
    if (h > 0) return h + "h " + String(m).padStart(2, "0") + "m";
    return String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
  }

  // ---------------------------------------------------------------- dialogs
  // window.confirm/prompt look like 1998 and block the whole page; these
  // in-page dialogs return a promise instead and match the console styling.
  // 1.9.34: `null` used to mean both "cancelled" and "typed nothing", so the two
  // callers that promise 「留空则清除」 could never actually clear anything. allowEmpty
  // makes Enter/确定 hand back "" -- cancel still hands back null.
  // 1.9.91: Tab must not walk out of a modal and land on the page behind it --
  // and once 1.9.90 made the 提醒 panel drivable from the keyboard, "behind it"
  // stopped being a theoretical place. One helper, three callers: dialog(),
  // askRead() and noticesPanel().
  function trapTab(box) {
    box.addEventListener("keydown", (e) => {
      if (e.key !== "Tab") return;
      const items = Array.from(box.querySelectorAll("button, input, textarea, select"))
        .filter((node) => !node.disabled && node.offsetParent !== null);
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    });
  }

  function dialog({ title, body, value, okText, danger, allowEmpty }) {
    return new Promise((resolve) => {
      const opener = document.activeElement;
      const ov = el("div", "overlay open dlg");
      const box = el("div", "modal");
      box.setAttribute("role", "dialog");
      box.setAttribute("aria-modal", "true");
      box.setAttribute("aria-label", title);
      box.style.width = "min(440px, 100%)";
      const head = el("div", "modal-head");
      head.appendChild(el("h2", "", title));
      const x = el("button", "close", "×");
      head.appendChild(x);
      const bodyBox = document.createElement("div");
      bodyBox.className = "modal-body";
      bodyBox.appendChild(el("p", "dlg-text", body));
      let input = null;
      if (value !== undefined) {
        input = document.createElement("input");
        input.type = "text";
        input.value = value || "";
        input.style.width = "100%";
        input.style.marginTop = "10px";
        bodyBox.appendChild(input);
      }
      const foot = el("div", "modal-foot");
      const cancel = el("button", "", "取消");
      const ok = el("button", danger ? "primary danger" : "primary", okText || "确定");
      foot.appendChild(cancel);
      foot.appendChild(ok);
      box.appendChild(head);
      box.appendChild(bodyBox);
      box.appendChild(foot);
      ov.appendChild(box);
      document.body.appendChild(ov);
      const done = (result) => {
        ov.remove();
        document.removeEventListener("keydown", onKey);
        // Returning focus is what makes a keyboard flow feel finished instead
        // of dumping the caret back on <body>.
        if (opener && typeof opener.focus === "function") {
          try { opener.focus(); } catch (e) { /* element left the DOM */ }
        }
        resolve(result);
      };
      const onKey = (e) => {
        if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); done(value !== undefined ? null : false); }
        if (e.key === "Enter" && value !== undefined) {
          e.preventDefault();
          done(input.value.trim() || (allowEmpty ? "" : null));
        }
      };
      trapTab(box);
      x.onclick = () => done(value !== undefined ? null : false);
      cancel.onclick = () => done(value !== undefined ? null : false);
      ok.onclick = () => done(value !== undefined
        ? (input.value.trim() || (allowEmpty ? "" : null))
        : true);
      ov.addEventListener("click", (e) => { if (e.target === ov) done(value !== undefined ? null : false); });
      document.addEventListener("keydown", onKey);
      (input || ok).focus();
      if (input) input.select();
    });
  }

  // ---------------------------------------------------------------- reading
  // 1.9.37: every place that cut a string also put the whole thing in a `title`,
  // which is a promise only a mouse can keep. On the phone this console is most
  // often read on there is no hover at all, so the rest of a failed job's error
  // was simply unreachable. Reading gets its own overlay: the full text, copyable,
  // dismissable with Esc.
  // 1.9.60: a report you cannot act on is a dead end. The optional third
  // argument adds extra footer buttons, each handed `close` -- so a report can
  // offer the one move it implies without inventing a second dialog style.
  function askRead(title, text, actions) {
    const opener = document.activeElement;
    const ov = el("div", "overlay open dlg");
    const box = el("div", "modal");
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-modal", "true");
    box.setAttribute("aria-label", title);
    box.style.width = "min(560px, 100%)";
    const head = el("div", "modal-head");
    head.appendChild(el("h2", "", title));
    const x = el("button", "close", "×");
    head.appendChild(x);
    const bodyBox = el("div", "modal-body");
    bodyBox.appendChild(el("pre", "readbox", text));
    const foot = el("div", "modal-foot");
    (actions || []).forEach((a) => {
      const b = el("button", "", a.label);
      b.onclick = () => a.run(done);
      foot.appendChild(b);
    });
    const copy = el("button", "", "复制全文");
    const shut = el("button", "primary", "收起");
    foot.appendChild(copy);
    foot.appendChild(shut);
    box.appendChild(head);
    box.appendChild(bodyBox);
    box.appendChild(foot);
    ov.appendChild(box);
    document.body.appendChild(ov);
    const done = () => {
      ov.remove();
      document.removeEventListener("keydown", onKey);
      if (opener && typeof opener.focus === "function") {
        try { opener.focus(); } catch (e) { /* element left the DOM */ }
      }
    };
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); done(); }
    };
    trapTab(box);
    copy.onclick = () => copyAndSay(text, "已复制全文");
    x.onclick = done;
    shut.onclick = done;
    ov.addEventListener("click", (e) => { if (e.target === ov) done(); });
    document.addEventListener("keydown", onKey);
    shut.focus();
  }

  // Cut at a word boundary when there is one nearby: an error that stops in the
  // middle of a path looks like it failed twice.
  function clip(text, limit) {
    const s = String(text == null ? "" : text);
    if (s.length <= limit) return s;
    const head = s.slice(0, limit);
    const stop = Math.max(head.lastIndexOf(" "), head.lastIndexOf("\n"));
    return (stop > limit - 24 ? head.slice(0, stop) : head).replace(/\s+$/, "") + "…";
  }

  function longText(text, limit, label) {
    const s = String(text == null ? "" : text);
    const span = el("span", "clip", clip(s, limit));
    span.title = s;
    if (s.length <= limit) return span;
    const box = el("span", "clipbox");
    box.appendChild(span);
    const more = el("button", "tiny link", label || "全文");
    // The card's note opens the editor on click; reading must not.
    more.onclick = (ev) => {
      ev.stopPropagation();
      const cut = s.length > 4000;
      askRead([label || "全文", s.split("\n").length + " 行",
               cut ? "只显示前 4000 字" : s.length + " 字"].join(" · "),
              s.slice(0, 4000));
    };
    box.appendChild(more);
    return box;
  }

  function askConfirm(body, okText) {
    return dialog({ title: "请确认", body, okText: okText || "继续", danger: true });
  }

  // 1.9.94: same question, calm button. Renewing hands a sandbox more time --
  // nothing is lost -- so a red button would cry wolf. Deleting and wiping
  // still go through askConfirm.
  function askDo(body, okText) {
    return dialog({ title: "请确认", body, okText: okText || "继续", danger: false });
  }

  function askText(body, value, allowEmpty) {
    return dialog({ title: "输入", body, value, okText: "确定", allowEmpty: !!allowEmpty });
  }

  function open(id) { $(id).classList.add("open"); }
  function close(id) { $(id).classList.remove("open"); }

  document.querySelectorAll("[data-close]").forEach((b) =>
    b.addEventListener("click", () => {
      const ov = b.closest(".overlay");
      if (ov.id === "ovTty") closeTty();
      if (ov.id === "ovStats" && statsTimer) { clearInterval(statsTimer); statsTimer = null; }
      if (ov.id === "ovJobs") stopJobsTimer();
      ov.classList.remove("open");
    }));
  document.querySelectorAll(".overlay").forEach((ov) =>
    ov.addEventListener("click", (e) => {
      if (e.target !== ov) return;
      if (ov.id === "ovTty") closeTty();
      if (ov.id === "ovStats" && statsTimer) { clearInterval(statsTimer); statsTimer = null; }
      if (ov.id === "ovJobs") stopJobsTimer();
      ov.classList.remove("open");
    }));
  document.querySelectorAll("[data-toggle]").forEach((t) =>
    t.addEventListener("click", () => t.classList.toggle("on")));

  function setConn(ok, text) {
    const pill = $("connState");
    pill.className = "pill " + (ok ? "ok" : "off");
    pill.querySelector("span").textContent = text;
  }

  /* ------------------------------------------------------------ endpoints */
  function execPath(sid) {
    return SHARE_MODE ? "/api/share/" + SHARE_TOKEN + "/exec" : "/api/sandboxes/" + sid + "/exec";
  }
  function filesBase(sid) {
    return SHARE_MODE ? "/api/share/" + SHARE_TOKEN + "/files" : "/api/sandboxes/" + sid + "/files";
  }

  function filePath(sid, path) {
    return filesBase(sid) + "?path=" + encodeURIComponent(path);
  }

  /* ------------------------------------------------------------ rendering */
  function statusClass(s) {
    if (s === "paused") return "created";
    return ["running", "created", "missing", "exited", "dead"].indexOf(s) >= 0 ? s : "unknown";
  }

  function cardFor(item, animate) {
    const card = el("article", "card" + (animate ? "" : " noanim"));
    const head = el("div", "card-head");
    // 1.9.54: one square per card, no dropdown menu. Picking is the only way to
    // act on more than one sandbox, and a menu would make it two clicks to reach
    // a state ("which ones did I pick?") that must stay visible.
    if (!SHARE_MODE) {
      const pick = el("button", "pick", "");
      pick.type = "button";
      pick.setAttribute("aria-label", "选中这台沙箱");
      pick.dataset.pick = item.id;
      const on = !!state.picked[item.id];
      pick.setAttribute("aria-pressed", on ? "true" : "false");
      pick.title = on ? "取消选中" : "选中，之后可以批量续期 / 冻结 / 销毁";
      pick.onclick = (e) => {
        e.stopPropagation();
        pickSandbox(item.id, !state.picked[item.id]);
      };
      head.appendChild(pick);
    }
    const title = el("h3", "editable", item.name);
    title.title = "点击改名";
    title.onclick = () => renameSandbox(item);
    head.appendChild(title);
    head.appendChild(el("span", "status " + statusClass(item.status), item.status));
    // Verdict chips get their own row-capable box: with a name, a status and two
    // chips (1.9.19 added a duration to the busy one) the head ran out of width
    // and the *name* was the thing that got truncated to "lon...". The box wraps
    // to a second line instead of squeezing the title.
    const flags = el("div", "flags");
    // `status: running` cannot say whether the thing inside still answers; the
    // backend patrol (app/health.py) remembers that verdict and the list carries
    // it for free. Only `unhealthy` earns a chip: `starting`/`unknown` are normal
    // states, and a chip that is always there is a chip nobody reads.
    if (item.health === "unhealthy") {
      const sick = el("span", "chip bad", "健康检查失败");
      sick.title = "容器在跑，但里面的服务没响应（HEALTHCHECK 连续失败）。建议按「建议」里的配额重建一台。";
      sick.onclick = () => openProfile(item);
      flags.appendChild(sick);
    }
    // `busy`: this process is running a long call on it — an exec, or a snapshot
    // copy — and the idle sweep is deliberately keeping its hands off (1.9.16).
    // Without this chip the only evidence is that the sandbox "refuses" to idle
    // out, which looks like a bug. Grey, not amber: nothing is wrong, and it
    // clears itself the moment the call returns.
    if (item.busy) {
      // "执行中" alone cannot tell eight seconds from forty minutes, and the
      // difference decides whether the operator waits or goes looking (1.9.19).
      const spent = busyFor(item.busy_since);
      const working = el("span", "chip busy", spent ? "执行中 " + spent : "执行中");
      working.title =
        "这台正在跑" + busyWhat(item.busy_kind) +
        (spent ? "（已经 " + spent + "）" : "") +
        "，空闲巡检不会去停它；任务结束这个标记自己消失。";
      flags.appendChild(working);
    }
    if (flags.childElementCount) head.appendChild(flags);
    card.appendChild(head);
    // 1.9.77: the id is the one string on a card that gets typed into a CLI
    // (`sandboxctl exec <id>`), and it was the only one that could not be taken
    // away without a mouse drag over 11px of dim monospace. It is a button now:
    // hover underlines it, click copies it, and copyAndSay() is still the one
    // voice that says whether the clipboard took it (1.9.53).
    const sid = el("button", "sid", "id " + item.id);
    sid.type = "button";
    sid.title = "点一下复制 id（命令行里要用的就是这串）";
    sid.setAttribute("aria-label", "复制沙箱 id " + item.id);
    sid.onclick = (e) => {
      e.stopPropagation();
      copyAndSay(item.id, "已复制 id " + item.id);
    };
    card.appendChild(sid);

    const chips = el("div", "chips");
    chips.appendChild(el("span", "chip", item.cpus + " vCPU"));
    chips.appendChild(el("span", "chip", item.memory + " RAM"));
    if (item.ssh && item.ssh.port) chips.appendChild(el("span", "chip", "ssh " + item.ssh.port));
    // Operator labels ride on the same row as the resource chips: they are part
    // of how you tell two same-looking boxes apart.
    Object.keys(item.labels || {}).sort().forEach((key) => {
      const value = item.labels[key];
      const chip = el("span", "chip lab", value ? key + "=" + value : key);
      chip.title = "点击按这条标签筛选";
      chip.onclick = () => setFilter(key + "=" + value);
      chips.appendChild(chip);
    });
    const addLabel = el("span", "chip lab plus", "＋ 标签");
    addLabel.title = "给这个沙箱打几条标签，方便以后筛选";
    addLabel.onclick = () => editLabels(item);
    chips.appendChild(addLabel);
    card.appendChild(chips);

    if (item.note) {
      // The card clamps a note to two lines, which used to mean the only way to
      // read the rest was to open the editor. Long notes unfold instead.
      const long = item.note.length > 120;
      const note = el("div", "note" + (long ? " unfold" : ""), long ? "" : item.note);
      if (long) note.appendChild(longText(item.note, 120, "全文"));
      note.title = "点击修改备注";
      note.onclick = () => editNote(item);
      card.appendChild(note);
    } else {
      const blank = el("div", "note blank", "＋ 备注");
      blank.onclick = () => editNote(item);
      card.appendChild(blank);
    }

    const ttl = el("div", "ttl");
    ttl.appendChild(el("span", "label", "剩余时间"));
    const clock = el("span", "clock", "—");
    clock.dataset.expires = item.expires_at || "";
    ttl.appendChild(clock);
    card.appendChild(ttl);

    const bar = el("div", "bar");
    const fill = el("i");
    fill.dataset.expires = item.expires_at || "";
    bar.appendChild(fill);
    card.appendChild(bar);

    const actions = el("div", "actions");
    const tty = el("button", "primary", "Web 终端");
    tty.onclick = () => openTty(item);
    const term = el("button", "", "命令");
    term.onclick = () => openTerminal(item);
    const files = el("button", "", "文件");
    files.onclick = () => openFiles(item);
    actions.appendChild(tty);
    actions.appendChild(term);
    actions.appendChild(files);

    if (!SHARE_MODE) {
      const key = el("button", "", "密钥");
      key.onclick = () => openSshKey(item);
      actions.appendChild(key);
      const prof = el("button", "", "建议");
      prof.title = "按这台沙箱的实测峰值，给出重建时该开多少";
      prof.onclick = () => openProfile(item);
      actions.appendChild(prof);
      const snap = el("button", "", "快照");
      snap.onclick = () => openSnaps(item);
      actions.appendChild(snap);
      const logs = el("button", "", "日志");
      logs.onclick = () => openSbxLogs(item);
      actions.appendChild(logs);
      const share = el("button", "", "分享");
      share.onclick = () => openShare(item);
      actions.appendChild(share);
      const frozen = item.status === "paused";
      const freeze = el("button", frozen ? "primary" : "", frozen ? "解冻" : "冻结");
      freeze.onclick = () => toggleFreeze(item, freeze);
      actions.appendChild(freeze);
      const renew = el("button", "", "续 1h");
      renew.onclick = () => renewSandbox(item, renew);
      actions.appendChild(renew);
      const kill = el("button", "danger", "销毁");
      kill.onclick = () => destroySandbox(item, kill);
      actions.appendChild(kill);
    }
    card.appendChild(actions);
    return card;
  }

  // Everything a card shows. If none of it moved, the node is reused as-is, so
  // the 15s poll no longer throws away the DOM under the user's pointer.
  function cardSig(item) {
    return [
      item.id, item.name, item.status, item.cpus, item.memory,
      (item.ssh && item.ssh.port) || "", item.expires_at || "",
      item.note || "", JSON.stringify(item.labels || {})
    ].join("\u0001");
  }

  // One filter box for name, id, note and labels: a chip click fills it with
  // "owner=客户A", so anything that looks like key=value is matched as such.
  function matchesFilter(item, query) {
    if (String(item.name || "").toLowerCase().indexOf(query) >= 0) return true;
    if (String(item.id || "").toLowerCase().indexOf(query) >= 0) return true;
    if (String(item.note || "").toLowerCase().indexOf(query) >= 0) return true;
    const labels = item.labels || {};
    const eq = query.indexOf("=");
    if (eq > 0) {
      const key = query.slice(0, eq).trim();
      const want = query.slice(eq + 1).trim();
      const has = Object.prototype.hasOwnProperty.call(labels, key);
      if (!has) return false;
      return !want || String(labels[key]).toLowerCase() === want;
    }
    return Object.keys(labels).some((k) =>
      k.toLowerCase().indexOf(query) >= 0 || String(labels[k]).toLowerCase().indexOf(query) >= 0);
  }

  // 1.9.56: the filter is a question asked once and still expected to be
  // answering when you come back from the terminal. sessionStorage, not
  // localStorage: it belongs to this tab's errand, and a stale "owner=客户A"
  // greeting you in a fresh tab reads as "my sandboxes are gone".
  const FILTER_KEY = "sbx_filter";

  function readFilter() {
    try { return sessionStorage.getItem(FILTER_KEY) || ""; } catch (e) { return ""; }
  }

  // 1.9.83: the filter box said "f 聚焦，Esc 清空" -- which is advice for someone
  // with a keyboard. On a phone there is neither, so the box gets a door you can
  // press: a × inside its right edge, shown exactly when there is something to
  // clear. It clears and leaves the caret in the box, the same errand the empty
  // state's 「清除筛选」 button runs.
  function syncFilterClear() {
    const btn = $("filterClear");
    if (btn) btn.hidden = !state.filter;
  }

  function setFilter(text) {
    state.filter = text || "";
    if ($("filterInput").value !== state.filter) $("filterInput").value = state.filter;
    try {
      if (state.filter) sessionStorage.setItem(FILTER_KEY, state.filter);
      else sessionStorage.removeItem(FILTER_KEY);
    } catch (e) { /* private mode or storage full: the filter just is not sticky */ }
    retireRestoreNote("筛选");
    renderGrid();
  }

  // The ids the filter currently shows. One definition, used by both the chip
  // counter in the filterbar and the "pick them all" button.
  function shownIds() {
    const query = (state.filter || "").trim().toLowerCase();
    const list = query ? state.list.filter((item) => matchesFilter(item, query)) : state.list;
    return list.map((item) => item.id);
  }

  // 1.9.56: filtering to `owner=客户A` and then ticking twelve cards by hand is
  // the same errand 1.9.54 and 1.9.55 automated. This turns the filter into the
  // selection, and offers the way back out of it in the same button.
  function renderPickShown() {
    const btn = $("btnPickShown");
    if (!btn) return;
    const ids = shownIds();
    const query = (state.filter || "").trim();
    const all = ids.length && ids.every((id) => !!state.picked[id]);
    btn.hidden = !query || !ids.length;
    btn.textContent = all ? "取消勾选这 " + ids.length + " 台" : "勾选筛出的 " + ids.length + " 台";
    btn.title = all ? "它们已经全被勾上了，点一下全部放掉" : "把筛出来的这些一次勾上，再用左边的批量条操作";
  }

  function pickShown() {
    const ids = shownIds();
    if (!ids.length) return;
    const all = ids.every((id) => !!state.picked[id]);
    // 1.9.76: tick with the name, so a bulk tick that later goes missing can still
    // be named instead of reported as a count.
    const named = new Map(state.list.map((s) => [s.id, s.name || s.id]));
    ids.forEach((id) => {
      if (all) delete state.picked[id];
      else state.picked[id] = named.get(id) || true;
    });
    paintPicks();
    renderBulkBar();
    renderPickShown();
    toast(all ? "已放掉这 " + ids.length + " 台" : "已勾上这 " + ids.length + " 台", "ok");
  }

  function renderGrid() {
    const grid = $("grid");
    const previous = new Set(state.renderedIds || []);
    const query = (state.filter || "").trim().toLowerCase();
    const visible = query
      ? state.list.filter((item) => matchesFilter(item, query))
      : state.list;
    $("filters").hidden = !state.list.length;
    $("filterCount").textContent = query ? visible.length + " / " + state.list.length + " 个匹配" : "";
    // renderGrid runs on every list/filter change, restore included, so the
    // × can never disagree with the box it sits in.
    syncFilterClear();
    // The bulk bar is a property of the list, not of the cards: it must drop ids
    // that were destroyed (or that the poll no longer returns) before it can
    // claim a count.
    renderBulkBar();
    renderPickShown();
    if (!state.list.length) {
      grid.innerHTML = "";
      state.cards = new Map();
      $("empty").hidden = false;
      $("stats").hidden = true;
      $("trend").hidden = true;
      return;
    }
    $("empty").hidden = true;
    $("stats").hidden = false;
    if (spark.points.length) $("trend").hidden = false;
    state.renderedIds = state.list.map((s) => s.id);

    // Keyed reconciliation: reuse the card node while its signature holds,
    // rebuild only the ones that actually changed, then replaceChildren() to put
    // them in order. Focus, hover state and any open child menu survive a poll.
    const cards = state.cards || (state.cards = new Map());
    const nodes = [];
    visible.forEach((item) => {
      const sig = cardSig(item);
      const cached = cards.get(item.id);
      if (cached && cached.sig === sig) {
        nodes.push(cached.node);
        return;
      }
      const node = cardFor(item, !previous.has(item.id));
      cards.set(item.id, { sig: sig, node: node });
      nodes.push(node);
    });
    const alive = new Set(state.list.map((s) => s.id));
    Array.from(cards.keys()).forEach((id) => { if (!alive.has(id)) cards.delete(id); });

    if (!nodes.length) {
      const miss = el("div", "hint", "没有匹配「" + state.filter.trim() + "」的沙箱");
      miss.style.cssText = "grid-column:1/-1;padding:16px 4px;display:flex;gap:10px;align-items:center";
      const clear = el("button", "tiny", "清除筛选");
      clear.onclick = () => {
        setFilter("");
        $("filterInput").focus();
      };
      miss.appendChild(clear);
      nodes.push(miss);
    }
    // replaceChildren keeps the node objects (and their handlers) intact, which
    // innerHTML="" + appendChild would not.
    if (typeof grid.replaceChildren === "function") grid.replaceChildren(...nodes);
    else { grid.innerHTML = ""; nodes.forEach((node) => grid.appendChild(node)); }

    const running = state.list.filter((s) => s.status === "running").length;
    $("statRunning").innerHTML = running + "<span>个</span>";
    $("statTotal").innerHTML = state.list.length + "<span>个</span>";
    const maxTtl = state.list.reduce((a, s) => Math.max(a, s.ttl_remaining || 0), 0);
    $("statTtl").innerHTML = (maxTtl > 0 ? fmtDuration(maxTtl) : "—");
    tick();
  }

  function tick() {
    document.querySelectorAll("[data-expires]").forEach((node) => {
      // A palette row's text is its whole state; it has no bar and no 永久/clock
      // split to fall through.
      if (node.classList.contains("p-sub")) return paintLeft(node);
      if (!node.dataset.expires) {
        if (node.classList.contains("clock")) {
          node.textContent = "永久";
          node.classList.remove("warn", "crit");
        } else {
          node.style.width = "100%";
          node.classList.remove("crit");
        }
        return;
      }
      const target = new Date(node.dataset.expires).getTime();
      const left = Math.max(0, Math.floor((target - Date.now()) / 1000));
      if (node.classList.contains("clock")) {
        node.textContent = fmtDuration(left);
        node.classList.toggle("warn", left > 0 && left < 600);
        node.classList.toggle("crit", left <= 120);
      } else {
        const total = 3600;
        node.style.width = Math.max(0, Math.min(100, (left / total) * 100)) + "%";
      }
    });
    watchExpiry();
    watchSoon();
  }

  // 1.9.85: 1.9.84 says something when a box is already gone, which is honest
  // and one minute too late -- by then the work in it is gone too. This one
  // fires two minutes out, while 续 1h still helps, and a single box carries
  // that button inside the toast: the moment you learn it is about to die is the
  // moment you can save it. Keyed by expires_at, so renewing re-arms it.
  const SOON_SECONDS = 120;

  function watchSoon() {
    const seen = state.soonSeen;
    const now = Date.now();
    const due = [];
    state.list.forEach((item) => {
      if (!item.expires_at) return;
      const at = new Date(item.expires_at).getTime();
      if (!Number.isFinite(at) || at <= now) return;
      const key = String(item.expires_at);
      if (seen[item.id] === key) return;
      if (at - now > SOON_SECONDS * 1000) return;
      seen[item.id] = key;
      due.push(item);
    });
    if (!state.soonSeeded) { state.soonSeeded = true; return; }
    if (!due.length || SHARE_MODE) return;
    if (document.visibilityState === "hidden") {
      due.forEach((item) => state.awaySoon.push({
        name: item.name || item.id,
        expires_at: item.expires_at,
      }));
      return;
    }
    due.forEach((item) => recordNotice("soon", item.name || item.id));
    if (due.length === 1) {
      const item = due[0];
      const mins = Math.max(1, Math.round((new Date(item.expires_at).getTime() - now) / 60000));
      toast((item.name || item.id) + " 还剩 " + mins + " 分钟", "warn", {
        label: "续 1h",
        run: () => renewCore(item),
      });
      return;
    }
    const names = due.slice(0, 3).map((i) => i.name || i.id).join("、");
    const more = due.length > 3 ? " 等 " + due.length + " 台" : "";
    toast(names + more + " 快到期了（不到 2 分钟）", "warn");
  }

  // 1.9.87: a short history of the two announcements above. It outlives the
  // page (localStorage) and is capped, because nobody scrolls 400 of these.
  const NOTICE_KEY = "sbx_notices";
  const NOTICE_MAX = 30;

  function loadNotices() {
    try {
      const raw = JSON.parse(localStorage.getItem(NOTICE_KEY) || "[]");
      if (!Array.isArray(raw)) return [];
      return raw
        .filter((n) => n && typeof n.n === "string" && (n.k === "expired" || n.k === "soon"))
        .map((n) => ({ k: n.k, n: n.n, t: Number(n.t) || 0, r: !!n.r }))
        .slice(0, NOTICE_MAX);
    } catch (e) {
      return [];
    }
  }

  function saveNotices() {
    try {
      localStorage.setItem(NOTICE_KEY, JSON.stringify(state.notices));
    } catch (e) {
      /* a full quota is not worth a broken console */
    }
  }

  // One line per sandbox per event: the same box expiring twice (renewed, then
  // expiring again) is two facts, but the watchers already de-duplicate.
  // 1.9.94: `seen` records a fact you caused yourself -- renewing a box is not
  // news to you, so it lands in the log without bumping the unread count.
  function recordNotice(kind, name, seen) {
    if (!name) return;
    state.notices.unshift({ k: kind, n: name, t: Date.now(), r: !!seen });
    state.notices = state.notices.slice(0, NOTICE_MAX);
    saveNotices();
    paintNotices();
  }

  // 1.9.94: three facts, three pills. "已续 1h" is here because a renewed line
  // that still wears "快到期" is a lie the panel would keep telling all day.
  const NOTICE_KIND_LABEL = { expired: "到期", soon: "快到期", renewed: "已续 1h" };
  function noticeKindLabel(kind) {
    return NOTICE_KIND_LABEL[kind] || "快到期";
  }
  function noticeKindClass(kind) {
    return kind === "expired" ? " dead" : (kind === "renewed" ? " live" : "");
  }

  function unreadNotices() {
    return state.notices.filter((n) => !n.r).length;
  }

  // The count rides on the button itself: a bell icon would need its own
  // artwork, and this console does not ship icons.
  function paintNotices() {
    const btn = $("btnNotices");
    if (!btn) return;
    const n = unreadNotices();
    btn.textContent = n ? "提醒 " + (n > 9 ? "9+" : n) : "提醒";
    btn.title = state.notices.length
      ? "最近 " + state.notices.length + " 条到期提醒，未读 " + n + " 条"
      : "到期和快到期会记在这里，没读就带数字";
    btn.classList.toggle("hot", n > 0);
  }

  // 1.9.88: one line per sandbox, not per event. A box that gets 续 1h and then
  // runs out again produces two identical-looking lines, and after a week of
  // that the list is a wall of the same name. Grouped, the count carries the
  // repetition and the chip/time always describe the most recent event.
  function noticeGroups(kind) {
    const seen = Object.create(null);
    const out = [];
    state.notices.filter((n) => !kind || kind === "all" || n.k === kind).forEach((n) => {
      const g = seen[n.n];
      if (g) {
        g.count += 1;
        if (!n.r) g.unread = true;
        // kind stays the newest one: "快到期" after "到期" means you renewed it
        // and it is about to expire again, which is the fact worth showing.
        return;
      }
      const fresh = { name: n.n, k: n.k, t: n.t, r: n.r, count: 1, unread: !n.r };
      seen[n.n] = fresh;
      out.push(fresh);
    });
    return out;
  }

  // 1.9.93: the events behind one grouped line, newest first -- what "×3" is
  // counting, in the same filter the list is showing.
  function noticeEvents(name, kind) {
    return state.notices.filter((n) => n.n === name
      && (!kind || kind === "all" || n.k === kind));
  }

  // 1.9.94: once a 快到期 line has been renewed from this panel, that event is
  // history -- the sandbox is not about to die any more, so offering "续 1h"
  // again would be answering a question nobody asked. A fresh 快到期 event,
  // newer than the renewal, brings the offer back by itself.
  function renewTarget(name) {
    const item = (state.list || []).find((s) => (s.name || s.id) === name);
    if (!item) return null;
    let newest = null;
    state.notices.forEach((n) => {
      if (n.n === name && (!newest || n.t > newest.t)) newest = n;
    });
    return newest && newest.k === "soon" ? item : null;
  }

  const NOTICE_FILTER_KEY = "sbx_notice_filter";
  const NOTICE_FILTERS = [["all", "全部"], ["expired", "到期"], ["soon", "快到期"]];

  function noticeFilterLabel() {
    const hit = NOTICE_FILTERS.filter((f) => f[0] === state.noticeFilter)[0];
    return hit ? hit[1] : "全部";
  }

  function setNoticeFilter(kind) {
    state.noticeFilter = kind;
    try {
      if (kind === "all") sessionStorage.removeItem(NOTICE_FILTER_KEY);
      else sessionStorage.setItem(NOTICE_FILTER_KEY, kind);
    } catch (e) {
      /* private mode: the filter just will not survive a reload */
    }
  }

  function noticesPanel() {
    const opener = document.activeElement;
    const ov = el("div", "overlay open dlg");
    const box = el("div", "modal");
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-modal", "true");
    box.setAttribute("aria-label", "到期提醒");
    box.style.width = "min(520px, 100%)";
    const head = el("div", "modal-head");
    head.appendChild(el("h2", "", "到期提醒"));
    const x = el("button", "close", "×");
    head.appendChild(x);
    const bodyBox = el("div", "modal-body");
    const foot = el("div", "modal-foot");
    // 1.9.94: three boxes about to die is three clicks plus three confirms when
    // done one by one. This runs the same errand across all of them, and it only
    // appears when there is more than one to do.
    const renewAll = el("button", "bulk-renew", "全部续 1h");
    renewAll.type = "button";
    renewAll.hidden = true;
    const clear = el("button", "", "清空记录");
    const done = el("button", "primary", "知道了");
    foot.appendChild(renewAll);
    foot.appendChild(clear);
    foot.appendChild(done);
    box.appendChild(head);
    box.appendChild(bodyBox);
    box.appendChild(foot);
    ov.appendChild(box);
    document.body.appendChild(ov);

    const close = () => {
      ov.remove();
      document.removeEventListener("keydown", onKey);
      // Reading the list is what clears the count -- not opening it, and not
      // clicking 知道了, because Escape and a backdrop click are just as final.
      markRead();
      if (opener && opener.focus) opener.focus();
    };
    const chips = [];
    // 1.9.90: the pills answer 1 / 2 / 3 and the rows answer ↑ / ↓, so the panel
    // is drivable without a mouse. Enter on a row is the browser's own click --
    // the row is a real <button> -- so it needs nothing here.
    const onKey = (e) => {
      if (e.key === "Escape") { close(); return; }
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        const rows = Array.prototype.slice.call(bodyBox.querySelectorAll("button.notice"));
        if (!rows.length) return;
        e.preventDefault();
        const step = e.key === "ArrowDown" ? 1 : -1;
        const at = rows.indexOf(document.activeElement);
        const next = at < 0 ? (step > 0 ? 0 : rows.length - 1)
          : (at + step + rows.length) % rows.length;
        rows[next].focus();
        return;
      }
      const slot = ["1", "2", "3"].indexOf(e.key);
      if (slot < 0) return;
      e.preventDefault();
      const kind = NOTICE_FILTERS[slot][0];
      if (kind !== state.noticeFilter) {
        setNoticeFilter(kind);
        paint();
      }
      // paint() rebuilds the bar, so the focus goes to the fresh chip: the
      // keyboard user must not be dropped back on the page behind the dialog.
      if (chips[slot]) chips[slot].focus();
    };

    let pendingFocus = "";
    const paint = () => {
      bodyBox.textContent = "";
      if (!state.notices.length) {
        bodyBox.appendChild(emptyBox("还没有提醒", "有沙箱到期、或快到期时，会记在这里"));
        return;
      }
      const bar = el("div", "notefilter");
      chips.length = 0;
      NOTICE_FILTERS.forEach(([kind, label], i) => {
        const chip = el("button", "nchip" + (state.noticeFilter === kind ? " on" : ""), label);
        chip.type = "button";
        chip.title = "按 " + (i + 1) + " 也行";
        chip.setAttribute("aria-pressed", state.noticeFilter === kind ? "true" : "false");
        chip.onclick = () => {
          if (state.noticeFilter === kind) return;
          setNoticeFilter(kind);
          paint();
        };
        chips[i] = chip;
        bar.appendChild(chip);
      });
      const keys = el("span", "notekeys");
      keys.appendChild(el("b", "", "1 2 3"));
      keys.appendChild(document.createTextNode(" 换筛选 · "));
      keys.appendChild(el("b", "", "↑↓"));
      keys.appendChild(document.createTextNode(" 选一行"));
      bar.appendChild(keys);
      bodyBox.appendChild(bar);

      const filtered = state.noticeFilter !== "all";
      const groups = noticeGroups(state.noticeFilter);
      const total = groups.reduce((sum, g) => sum + g.count, 0);
      if (!groups.length) {
        bodyBox.appendChild(emptyBox("这里没有" + noticeFilterLabel(),
          filtered ? "换一个筛选，或点「全部」" : "有沙箱到期、或快到期时，会记在这里"));
        return;
      }
      bodyBox.appendChild(el("p", "dlg-text notecount",
        filtered
          ? noticeFilterLabel() + " " + total + " 条 · " + groups.length + " 台，点一行跳到那台"
          : (groups.length === total
            ? "共 " + total + " 条，点一行跳到那台"
            : "共 " + total + " 条，合并成 " + groups.length + " 台；点一行跳到那台")));
      const list = el("div", "noticelist");
      const expanders = Object.create(null);
      const soon = [];
      groups.forEach((g) => {
        // 1.9.92: the row is still the jump target; the renew button has to be
        // its sibling, because a <button> inside a <button> is not a DOM shape
        // browsers will keep.
        const line = el("div", "nrow");
        const row = el("button", "notice" + (g.unread ? " unread" : ""));
        row.type = "button";
        row.appendChild(el("span", "nk" + noticeKindClass(g.k), noticeKindLabel(g.k)));
        row.appendChild(el("span", "nm", g.name));
        row.appendChild(el("span", "nt", agoLabel(Math.max(0, Math.floor((Date.now() - g.t) / 1000)))));
        row.title = (g.count > 1 ? "最近 " + g.count + " 次 · " : "") + "跳到 " + g.name;
        row.onclick = () => {
          close();
          const hit = (state.list || []).find((s) => (s.name || s.id) === g.name);
          if (hit) revealCard(hit);
          else toast(g.name + " 已经不在列表里了", "warn");
        };
        line.appendChild(row);
        // 1.9.93: "×2" said how often, never when. It is now the switch that
        // opens the events themselves -- and it sits beside the row for the same
        // reason the renew button does: no <button> inside a <button>.
        const open = !!state.expandedNotices[g.name];
        if (g.count > 1) {
          const ex = el("button", "nexpand" + (open ? " on" : ""), "×" + g.count);
          ex.type = "button";
          ex.setAttribute("aria-expanded", open ? "true" : "false");
          ex.title = open ? "收起 " + g.name + " 的历史" : "看 " + g.name + " 这 " + g.count + " 次提醒";
          ex.onclick = (e) => {
            e.stopPropagation();
            state.expandedNotices[g.name] = !open;
            pendingFocus = g.name;
            paint();
          };
          expanders[g.name] = ex;
          line.appendChild(ex);
        }
        // A 快到期 row is the one place where "再续 1 小时" is the obvious next
        // move, and going through the card to find the button was the only way
        // to do it. Only offered while the sandbox is still on the board: an 到期
        // row is a record of something already gone.
        const live = g.k === "soon" ? renewTarget(g.name) : null;
        if (live) {
          soon.push(live);
          const rn = el("button", "nrenew", "续 1h");
          rn.type = "button";
          rn.title = "给 " + g.name + " 再续 1 小时";
          rn.onclick = (e) => {
            e.stopPropagation();
            withBusy(rn, "续期中…", () => renewCore(live)).then((done) => {
              if (!done) return;
              recordNotice("renewed", g.name, true);
              rn.textContent = "已续 1h";
              rn.disabled = true;
            });
          };
          line.appendChild(rn);
        }
        list.appendChild(line);
        if (open) {
          const hist = el("div", "nhist");
          noticeEvents(g.name, state.noticeFilter).forEach((n) => {
            const ev = el("div", "nhevent");
            ev.appendChild(el("span", "nk" + noticeKindClass(n.k),
              n.k === "expired" ? "到期" : "快到期"));
            ev.appendChild(el("span", "nht",
              agoLabel(Math.max(0, Math.floor((Date.now() - n.t) / 1000)))));
            hist.appendChild(ev);
          });
          list.appendChild(hist);
        }
      });
      bodyBox.appendChild(list);
      renewAll.hidden = soon.length < 2;
      renewAll.textContent = "全部续 1h（" + soon.length + "）";
      // The toggle rebuilt itself out of paint(), so a keyboard user who opened
      // a history would otherwise land back on <body>.
      if (pendingFocus) {
        const back = expanders[pendingFocus];
        pendingFocus = "";
        if (back) back.focus();
      }
    };

    trapTab(box);
    x.onclick = close;
    done.onclick = close;
    ov.onclick = (e) => {
      if (e.target === ov) close();
    };
    document.addEventListener("keydown", onKey);
    renewAll.onclick = async () => {
      // Recomputed at click time: the 15s poll may have moved the board since
      // the panel was painted.
      const targets = noticeGroups("soon")
        .map((g) => renewTarget(g.name))
        .filter(Boolean);
      if (targets.length < 2) { paint(); return; }
      const who = targets.length <= 3
        ? targets.map((t) => t.name || t.id).join("、")
        : "这 " + targets.length + " 台";
      if (!(await askDo("给 " + who + " 各续 1 小时？", "续 1h"))) return;
      let ok = 0;
      const bad = [];
      // One request at a time: a renewal is a write, and a burst of them is the
      // sort of thing that makes the daemon answer 409 for half the batch.
      await withBusy(renewAll, "续期中…", async () => {
        for (const item of targets) {
          try {
            await api("/api/sandboxes/" + item.id + "/renew",
              { method: "POST", json: { ttl_seconds: 3600 } });
            recordNotice("renewed", item.name || item.id, true);
            ok += 1;
          } catch (err) {
            bad.push(item.name || item.id);
          }
        }
      });
      if (bad.length) toast("续了 " + ok + " 台，" + bad.length + " 台没成：" + bad.join("、"), "warn");
      else toast("已给 " + ok + " 台各续 1 小时", "ok");
      await loadList(true);
      paint();
    };
    clear.onclick = async () => {
      if (!state.notices.length) return;
      const yes = await askConfirm("清空这 " + state.notices.length + " 条提醒？沙箱本身不受影响。", "清空");
      if (!yes) return;
      state.notices = [];
      state.expandedNotices = Object.create(null);
      saveNotices();
      paintNotices();
      paint();
      toast("提醒记录已清空", "ok");
    };
    paint();
    done.focus();
  }

  function markRead() {
    if (!unreadNotices()) return;
    state.notices = state.notices.map((n) => (n.r ? n : { k: n.k, n: n.n, t: n.t, r: true }));
    saveNotices();
    paintNotices();
  }

  // 1.9.86: what the hidden tab kept, said once when you come back. Anything
  // that expired during the gap is reported as expired (it is), anything still
  // in the window says how long is left *now*, not how long it had then -- a
  // summary that quotes a stale number is worse than none.
  function flushAway() {
    const expired = state.awayExpired.slice();
    const soon = state.awaySoon.slice();
    state.awayExpired = [];
    state.awaySoon = [];
    if (!expired.length && !soon.length) return;
    expired.forEach((name) => recordNotice("expired", name));
    if (expired.length) {
      const names = expired.slice(0, 3).join("、");
      const more = expired.length > 3 ? " 等 " + expired.length + " 台" : "";
      toast(expired.length === 1
        ? "你不在时 " + names + " 到期了，没做完的活要重来"
        : "你不在时 " + expired.length + " 台到期：" + names + more, "warn");
    }
    const now = Date.now();
    const left = soon
      .map((s) => {
        const at = new Date(s.expires_at).getTime();
        return { name: s.name, mins: Math.max(0, Math.round((at - now) / 60000)) };
      })
      .filter((s) => s.mins > 0);
    left.forEach((s) => recordNotice("soon", s.name));
    if (!left.length) return;
    const parts = left.slice(0, 3).map((s) => s.name + " 剩 " + s.mins + " 分钟").join("、");
    const more = left.length > 3 ? " 等 " + left.length + " 台" : "";
    toast(left.length === 1
      ? parts + " 就要到期了"
      : parts + more + " 就要到期了", "warn");
  }

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") flushAway();
  });

  // 1.9.84: the card's clock turns red on its own, but a clock you are not
  // looking at tells you nothing -- and a sandbox expiring mid-job is the one
  // event in this console that costs you work. So the second a box crosses into
  // 已到期 it says so once: one toast per crossing, named, and the names that
  // cross in the same second share one line instead of stacking four toasts.
  // Renewal (1h) puts the box back in the future, which re-arms it.
  function watchExpiry() {
    const seen = state.expiredSeen;
    const now = Date.now();
    const just = [];
    state.list.forEach((item) => {
      if (!item.expires_at) { delete seen[item.id]; return; }
      const at = new Date(item.expires_at).getTime();
      if (!Number.isFinite(at)) { delete seen[item.id]; return; }
      if (at > now) { delete seen[item.id]; return; }
      if (seen[item.id]) return;
      seen[item.id] = true;
      just.push(item.name || item.id);
    });
    // First pass: remember what is already gone, say nothing about it.
    if (!state.expiredSeeded) { state.expiredSeeded = true; return; }
    if (!just.length || SHARE_MODE) return;
    // Hidden tab: keep the news, do not spend it on nobody.
    if (document.visibilityState === "hidden") {
      just.forEach((name) => state.awayExpired.push(name));
      return;
    }
    just.forEach((name) => recordNotice("expired", name));
    const head = just.slice(0, 3).join("、");
    const more = just.length > 3 ? " 等 " + just.length + " 台" : "";
    toast(just.length === 1
      ? head + " 已到期，没做完的活要重来"
      : head + more + " 已到期", "warn");
  }

  /* ------------------------------------------------------------ load */
  async function loadList(quiet) {
    // A 15s poll can overlap a slow listing on a busy host; the second request
    // only races the first for the same answer.
    if (state.loading) return;
    state.loading = true;
    try {
      if (SHARE_MODE) {
        const info = await api("/api/share/" + SHARE_TOKEN, { admin: false });
        state.shareSandbox = info;
        state.list = [Object.assign({ id: "shared" }, info)];
        renderGrid();
        setConn(true, "分享模式");
      } else {
        const list = await api("/api/sandboxes", { etag: true });
        // 304 means the list is byte-identical to what is on screen: skip the
        // re-render entirely rather than rebuilding the same cards.
        if (list !== NOT_MODIFIED) {
          state.list = list;
          renderGrid();
        }
        setConn(true, "已连接");
      }
      if (state.down) {
        state.down = false;
        if (!quiet) toast("已重新连上 manager", "ok");
      }
    } catch (err) {
      const wasDown = state.down;
      state.down = true;
      if (err.status === 401) {
        setConn(false, "需要 API Key");
        if (!quiet) open("ovKey");
        return;
      }
      setConn(false, err.status === 0 ? "无法连接" : "读取失败");
      // Polling every 15s must not stack one identical toast per attempt.
      if (!quiet || !wasDown) toast(err.message, "err");
    } finally {
      state.loading = false;
    }
  }

  /* ------------------------------------------------------------ create */
  async function createSandbox() {
    const btn = $("btnCreate");
    const body = {
      name: $("fName").value.trim() || null,
      ttl_seconds: parseInt($("fTtl").value, 10),
      memory: $("fMem").value,
      cpus: parseFloat($("fCpus").value),
      pids_limit: parseInt($("fPids").value, 10),
      ssh: $("fSsh").classList.contains("on"),
      network: $("fNet").classList.contains("on") ? "default" : "none",
      template: $("fTemplate").value,
      requested_by: "web-console"
    };
    btn.disabled = true;
    btn.textContent = "创建中…";
    try {
      const info = await api("/api/sandboxes", { method: "POST", json: body });
      close("ovNew");
      // A filter that hides the thing you just created reads as a failed create.
      if (state.filter) setFilter("");
      toast("沙箱 " + info.name + " 已创建", "ok");
      await loadList(true);
      if (info.ssh && info.ssh.private_key) {
        showSshKey(info.name, Object.assign({ id: info.id }, info.ssh),
          "私钥只在这里显示一次，下方已生成可直接粘贴的一键脚本；之后卡片上的「密钥」按钮也能再打开。");
      } else {
        openTerminal(info);
      }
    } catch (err) {
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "创建";
    }
  }

  /* ------------------------------------------------------------ web tty */
  const tty = { term: null, fit: null, ws: null, item: null, observer: null };

  function ttySocketUrl(item, ticket) {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return proto + "//" + location.host + "/ws/term/" + item.id +
      "?ticket=" + encodeURIComponent(ticket) + "&cols=100&rows=30";
  }

  function closeTty() {
    if (tty.ws) { try { tty.ws.close(); } catch (e) {} tty.ws = null; }
    if (tty.observer) { tty.observer.disconnect(); tty.observer = null; }
    if (tty.term) { tty.term.dispose(); tty.term = null; tty.fit = null; }
    $("ttyHost").innerHTML = "";
  }

  async function openTty(item) {
    if (SHARE_MODE) { toast("分享链接不支持 Web 终端", "err"); return; }
    if (!window.Terminal) { toast("终端组件没加载出来（/static/vendor/xterm），刷新一下页面", "err"); return; }
    let ticket;
    try {
      const res = await api("/api/sandboxes/" + encodeURIComponent(item.id) + "/terminal", { method: "POST" });
      ticket = res && res.ticket;
    } catch (err) {
      toast("终端授权失败：" + err.message, "err");
      return;
    }
    if (!ticket) { toast("终端授权失败：没拿到票据", "err"); return; }
    closeTty();
    tty.item = item;
    $("ttySub").textContent = item.name + " · " + item.id;
    open("ovTty");
    const term = new window.Terminal({
      cursorBlink: true,
      fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
      fontSize: 13,
      theme: { background: "#05080c", foreground: "#dbe6f2", cursor: "#22d3ee", selectionBackground: "#22d3ee33" },
      scrollback: 4000,
    });
    const fit = new window.FitAddon.FitAddon();
    term.loadAddon(fit);
    term.open($("ttyHost"));
    try { fit.fit(); } catch (e) {}
    tty.term = term; tty.fit = fit;

    const ws = new WebSocket(ttySocketUrl(item, ticket));
    ws.binaryType = "arraybuffer";
    tty.ws = ws;
    let ready = false;

    ws.onopen = () => {
      ready = true;
      term.focus();
      term.write("\r\n\x1b[36m连接中…\x1b[0m\r\n");
    };
    ws.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === "error") { term.write("\r\n\x1b[31m" + msg.message + "\x1b[0m\r\n"); toast(msg.message, "err"); }
          return;
        } catch (e) { term.write(ev.data); return; }
      }
      const bytes = new Uint8Array(ev.data);
      term.write(window.TextDecoder ? new TextDecoder().decode(bytes) : ev.data);
    };
    ws.onclose = () => { ready = false; term.write("\r\n\x1b[90m[连接已关闭]\x1b[0m\r\n"); };
    ws.onerror = () => { term.write("\r\n\x1b[31m[websocket 出错]\x1b[0m\r\n"); };

    term.onData((data) => { if (ready) ws.send(data); });

    const sendSize = () => {
      if (!ready || !tty.fit) return;
      try { fit.fit(); } catch (e) {}
      ws.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows }));
    };
    tty.observer = new ResizeObserver(sendSize);
    tty.observer.observe($("ttyHost"));
    setTimeout(sendSize, 120);
  }

  /* ------------------------------------------------------------ jobs */

  async function runJob(url, reload, body) {
    const submitted = await api(url, { method: "POST", json: body || {} });
    const jobId = submitted.job_id;
    if (!jobId) return submitted;
    const t0 = Date.now();
    let misses = 0;
    for (;;) {
      await new Promise((r) => setTimeout(r, 1200));
      let job;
      try {
        job = await api("/api/jobs/" + jobId);
        misses = 0;
      } catch (err) {
        // The job lives on the server: a proxy hiccup or a restarting console
        // must not be reported as "the snapshot failed". Three strikes only.
        if (err.status === 404) throw err;
        if (++misses <= 3) continue;
        throw err;
      }
      if (job.state === "done") { toast("完成（" + Math.round((Date.now() - t0) / 1000) + " 秒）", "ok"); if (reload) await loadSnaps(); return job.result; }
      if (job.state === "failed") { toast("失败：" + job.error, "err"); throw new Error(job.error); }
      if (job.state === "cancelled") { toast("任务已在队列里被撤回", "err"); throw new Error("cancelled"); }
      if (Date.now() - t0 > 900000) throw new Error("任务超时");
    }
  }

  /* ------------------------------------------------------------ snapshots */
  const snaps = { item: null };

  async function openSnaps(item) {
    snaps.item = item;
    $("snapSub").textContent = item.name + " · " + item.id;
    open("ovSnaps");
    await loadSnaps();
  }

  // Windows are not "time left until expiry", so they get their own spelling:
  // 0s / 12m / 3h. fmtDuration answers "已到期" for 0, which would read as a bug.
  function fmtWindow(seconds) {
    if (!seconds || seconds <= 0) return "0s";
    if (seconds < 60) return Math.round(seconds) + "s";
    if (seconds < 3600) return Math.round(seconds / 60) + "m";
    return (seconds / 3600).toFixed(1).replace(/\.0$/, "") + "h";
  }

  // "768m" / "1g" / "512M" -> bytes. Used only to compare two quotas, so an
  // unparseable string returns null and the caller just skips the delta row.
  function parseMemory(text) {
    const m = /^\s*([0-9.]+)\s*([kmg])?b?\s*$/i.exec(String(text || ""));
    if (!m) return null;
    const scale = { k: 1024, m: 1024 ** 2, g: 1024 ** 3 }[String(m[2] || "").toLowerCase()] || 1;
    return Math.round(parseFloat(m[1]) * scale);
  }

  // "省 128 MiB" / "多 256 MiB" / "持平" — the sign that matters in this sheet is
  // "does my next box cost less", not "is the number bigger".
  function fmtDelta(next, now, unit) {
    if (next === null || now === null || next === undefined || now === undefined) return null;
    // NaN is falsy, so a missing field used to fall through `!diff` and print
    // "持平" — a confident answer about data that was never there.
    if (!Number.isFinite(next) || !Number.isFinite(now)) return null;
    const diff = next - now;
    if (!diff) return "持平";
    const size = unit === "MiB"
      ? Math.round(Math.abs(diff) / (1024 ** 2)) + " MiB"
      : Math.round(Math.abs(diff) * 100) / 100 + (unit ? " " + unit : "");
    return diff < 0 ? "省 " + size : "多 " + size;
  }

  function fmtBytes(n) {
    if (!n) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0; let v = n;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return v.toFixed(v >= 10 || i === 0 ? 0 : 1) + " " + units[i];
  }

  // 1.9.49: 84120 reads as a phone number. Group digits by the reader's locale --
  // this is a count, not a timestamp, so the 1.9.38 rule against toLocaleString()
  // does not apply here.
  function fmtCount(n) {
    const v = Number(n);
    return Number.isFinite(v) ? v.toLocaleString() : String(n);
  }

  async function loadSnaps() {
    const table = $("snapTable");
    beginLoad(table, "正在读快照");
    try {
      const res = await api("/api/sandboxes/" + snaps.item.id + "/snapshots");
      const rows = res.items || [];
      if (!rows.length) { table.replaceChildren(emptyBox("还没有快照。", "在沙箱卡片上点「快照」就会出现在这里")); return; }
      // 1.12.0 修 bug：这里原来只 append 不 clear，于是「读完 → 写备注 → 再读」
      // 会在面板里叠出好几份表，上面还挂着一个永远转圈的「正在读快照」。
      table.replaceChildren();
      const head = el("tr", "jobs-head");
      ["创建时间", "标签", "大小", "摘要", "操作"].forEach((text) => {
        head.appendChild(el("td", text === "大小" || text === "摘要" || text === "操作" ? "num" : "", text));
      });
      table.appendChild(head);
      rows.slice().reverse().forEach((row) => {
        const tr = el("tr");
        tr.appendChild(el("td", "name", new Date(row.created_at * 1000).toLocaleString()));
        // 1.12.0：标签后面跟一句备注。备注长了在格子里截，悬停看全文。
        const labelCell = el("td", "snap-cell", (row.label || "—") + (row.remote ? " · S3" : ""));
        if (row.note) {
          const note = el("span", "snap-note", row.note);
          note.title = row.note;
          labelCell.appendChild(note);
        }
        tr.appendChild(labelCell);
        tr.appendChild(el("td", "num", fmtBytes(row.size_bytes)));
        const dig = el("td", "num name", row.sha256 ? row.sha256.slice(0, 10) : "—");
        dig.title = row.sha256
          ? "sha256 " + row.sha256 + "\n恢复前会重新校验，不一致就拒绝覆盖"
          : "早期快照没有记录摘要，恢复时跳过校验";
        tr.appendChild(dig);
        const ops = el("td", "num");
        const noteBtn = el("button", "tiny", row.note ? "改备注" : "备注");
        noteBtn.onclick = async () => {
          const text = await askText("给这份快照写一句备注（最多 200 字，留空就擦掉）", row.note || "", true);
          if (text === null) return;
          if (text.length > 200) { toast("备注最多 200 字", "warn"); return; }
          noteBtn.disabled = true;
          try {
            await api("/api/snapshots/" + encodeURIComponent(row.id),
                       { method: "PATCH", json: { note: text } });
            toast(text.trim() ? "备注已保存" : "备注已清除", "ok");
            await loadSnaps();
          } catch (err) { toast(err.message, "err"); }
          finally { noteBtn.disabled = false; }
        };
        const restore = el("button", "tiny", "恢复");
        restore.onclick = async () => {
          if (!(await askConfirm("恢复会用该快照覆盖当前 /workspace 和 /home/sandbox，容器会被重启。继续？", "恢复"))) return;
          restore.disabled = true;
          try {
            const job = await runJob("/api/sandboxes/" + snaps.item.id + "/restore?async=true", null,
                                     { snapshot_id: row.id });
            toast("已恢复到该快照", "ok");
            await loadList(true);
          } catch (err) { toast(err.message, "err"); }
          finally { restore.disabled = false; }
        };
        const clone = el("button", "tiny", "克隆");
        clone.onclick = async () => {
          if (!(await askConfirm(
            "用这个快照派生一个新沙箱？\n会新建独立的两个卷和独立 SSH 私钥，源沙箱不受影响。",
            "克隆"))) return;
          clone.disabled = true;
          try {
            const info = await api("/api/sandboxes/" + snaps.item.id + "/clone",
                                    { method: "POST", json: { snapshot_id: row.id } });
            toast("已克隆为 " + info.name, "ok");
            close("ovSnaps");
            await loadList(true);
            if (info.ssh && info.ssh.private_key) {
              showSshKey(info.name, Object.assign({ id: info.id }, info.ssh));
            }
          } catch (err) { toast(err.message, "err"); }
          finally { clone.disabled = false; }
        };
        const del = el("button", "tiny danger", "删除");
        del.onclick = () =>
          withBusy(del, "删除中…", async () => {
            if (!(await askConfirm("删除这个快照文件？", "删除"))) return;
            try {
              await api("/api/snapshots/" + row.id, { method: "DELETE" });
              toast("已删除", "ok");
              await loadSnaps();
            } catch (err) { toast(err.message, "err"); }
          });
        ops.appendChild(noteBtn); ops.appendChild(restore); ops.appendChild(clone); ops.appendChild(del);
        tr.appendChild(ops);
        table.appendChild(tr);
      });
    } catch (err) { table.replaceChildren(failedBox(err)); }
  }

  $("btnSnapNow").onclick = async () => {
    if (!snaps.item) return;
    const btn = $("btnSnapNow");
    btn.disabled = true;
    btn.textContent = "打包中…";
    try {
      const row = await runJob("/api/sandboxes/" + snaps.item.id + "/snapshots?async=true", "snapshots");
      toast("快照 " + row.id + " 已完成（" + fmtBytes(row.size_bytes) + "）", "ok");
      await loadSnaps();
    } catch (err) { toast(err.message, "err"); }
    finally { btn.disabled = false; btn.textContent = "立即创建快照"; }
  };

  /* ------------------------------------------------------------ sandbox logs */
  async function openSbxLogs(item) {
    $("sbxLogsSub").textContent = item.name;
    $("sbxLogsOut").textContent = "加载中…";
    open("ovSbxLogs");
    try {
      const res = await api("/api/sandboxes/" + item.id + "/logs?tail=200");
      const text = res.log || "";
      $("sbxLogsOut").textContent = text || "（容器还没有输出）";
      $("sbxLogsSub").textContent = item.name + " · " + (res.status || "?") + " · " + (res.lines || 0) + " 行";
      $("sbxLogsOut").scrollTop = $("sbxLogsOut").scrollHeight;
    } catch (err) {
      $("sbxLogsOut").textContent = "读取失败：" + err.message;
    }
  }

  /* ------------------------------------------------------------ maintenance */
  function driftLine(block) {
    // "一致" is the only good answer; anything else names the three ways the
    // database and the engine can disagree.
    if (!block) return "—";
    const s = block.summary;
    if (!s) {
      // "每 0 分钟自动扫一次" was what an operator with SANDBOX_DRIFT_CHECK=0
      // got, which reads like a bug rather than a setting (1.9.27).
      return block.check_seconds
        ? "还没扫过（每 " + Math.round(block.check_seconds / 60) + " 分钟自动扫一次）"
        : "还没扫过（自动巡检已关闭，点「自检漂移」可以现在扫）";
    }
    // Repair first, drift second: the summary stores `drifted` from *before* the
    // repair ran, so checking drift first printed "漂移：…" one line after a
    // clean fix, which reads like the fix failed. Automatic repair is
    // unattended, so this line is the only place an operator learns it happened
    // -- and what it deleted (1.9.23) -- or that it could not finish (1.9.24).
    // 1.9.25: startup runs the same three passes once, then seeds this summary.
    // Saying "刚修复" about a cleanup that happened at boot reads like a repair
    // the operator just triggered, so name the origin instead.
    const boot = s.origin === "startup";
    // How long ago this was measured, appended to every branch below: "一致" is
    // only reassuring while it is recent (1.9.26).
    const age = driftAge(block);
    const when = age === null ? "" : " · " + (driftStale(block)
      ? "这份摘要停在 " + agoLabel(age) + "，巡检可能卡住了"
      : block.check_seconds ? agoLabel(age) : agoLabel(age) + "（自动巡检已关闭）");
    // 1.9.28: rows the daemon refused to describe are kept (deleting on a guess
    // is worse), but they are not evidence of a clean host either -- so say how
    // many, in the same breath, and let the row go amber.
    const blind = s.unread ? " · " + s.unread + " 条记录没查成（docker 报错），按现状算" : "";
    const tail = when + blind;
    if (s.repaired) {
      const went = repairSentence(s.repair_detail);
      if (s.repair_incomplete) {
        return (boot ? "启动时清了半截：" : "修了一半：") + (went ? went + "，" : "") +
          "卡在 " + skippedSentence(s.repair_detail) + " · 下一轮自动扫描会再试" + tail;
      }
      if (!went) return (boot ? "启动时查过：一致" : "已修复") + " · 看护 " + s.sandboxes + " 个沙箱" + tail;
      return (boot ? "启动时清掉了：" : "刚修复：") + went + " · 看护 " + s.sandboxes + " 个沙箱" + tail;
    }
    if (!s.drifted) {
      return (boot ? "启动时查过：一致" : "一致") + " · 看护 " + s.sandboxes + " 个沙箱" + tail;
    }
    // The GC summary stores counts (`missing: 1`), older builds stored arrays.
    // Reading `.length` off a number is undefined, so the line used to degrade
    // into a bare "漂移：" — accept both shapes, and name up to three victims
    // because "1 个容器不见了" does not tell anyone which one to look at.
    const count = (value) => (Array.isArray(value) ? value.length : value || 0);
    const label = (names) => {
      const list = (names || []).filter(Boolean);
      if (!list.length) return "";
      return "（" + list.slice(0, 3).join("、") + (list.length > 3 ? " 等 " + list.length + " 个" : "") + "）";
    };
    const bits = [];
    if (count(s.missing)) bits.push(count(s.missing) + " 个沙箱的容器不见了" + label(s.missing_names));
    if (count(s.orphan_containers)) bits.push(count(s.orphan_containers) + " 个无主容器" + label(s.orphan_container_names));
    if (count(s.orphan_volumes)) bits.push(count(s.orphan_volumes) + " 个无主卷" + label(s.orphan_volume_names));
    if (!bits.length) bits.push("计数对不上，点「自检漂移」看明细");
    return "漂移：" + bits.join(" · ") + (block.autorepair ? "（自动修复已开）" : "（未自动修复）") + tail;
  }

  // 1.9.23: a repair deletes rows, containers and volumes, and the old verdict
  // said only "修好了". The server answered `repair_detail` from 1.9.22 on, so
  // name what went; an older manager sends no such key and the sentence simply
  // stays short instead of printing "undefined".
  function repairSentence(detail) {
    if (!detail) return "";
    const name = (list) => {
      const items = (list || []).filter(Boolean);
      if (!items.length) return "";
      return items.slice(0, 3).join("、") + (items.length > 3 ? " 等 " + items.length + " 个" : "");
    };
    const parts = [];
    const rows = name(detail.rows);
    const boxes = name(detail.containers);
    const vols = name(detail.volumes);
    if (rows) parts.push("删掉 " + (detail.rows.length) + " 条失效记录（" + rows + "）");
    if (boxes) parts.push(detail.containers.length + " 个无主容器（" + boxes + "）");
    if (vols) parts.push(detail.volumes.length + " 个无主卷（" + vols + "）");
    return parts.join("、");
  }

  // 1.9.24: `repaired` means the pass ran, not that it succeeded. Docker can
  // die between the read pass and the sweeps, and the sweeps then skip their
  // whole job -- an empty removed-list that looks identical to "nothing to do".
  // The server sends those skips in `repair_detail.skipped`; say them out loud.
  function skippedSentence(detail) {
    const items = (detail && detail.skipped) || [];
    if (!items.length) return "";
    return items.slice(0, 3).join("；") + (items.length > 3 ? " 等 " + items.length + " 处" : "");
  }

  // 1.9.26: a summary carries `checked_at`, and the counts say nothing about how
  // old they are. A GC loop stuck behind a long image pull keeps an "一致" from
  // 40 minutes ago on screen, indistinguishable from one measured just now.
  function driftAge(block) {
    const s = block && block.summary;
    if (!s || !s.checked_at) return null;
    return Math.max(0, Math.round(Date.now() / 1000 - Number(s.checked_at)));
  }

  function driftStale(block) {
    const age = driftAge(block);
    if (age === null) return false;
    const every = Number(block.check_seconds) || 0;
    // Two missed periods is the signal. With automatic checks off there is no
    // promise about freshness to break: an hour-old reading is not "stuck", it
    // is the last one anybody asked for, and claiming otherwise trains people
    // to ignore the amber (1.9.27). Same when the server sends no interval at
    // all (older manager) -- silence beats inventing a 5-minute yardstick.
    if (!every) return false;
    return age > Math.max(120, every * 2);
  }

  function driftVerdict(report) {
    if (!report.drifted) {
      if (!report.repaired) {
        return { text: "一致：" + report.sandboxes + " 个沙箱，容器、卷、记录三方对得上（这次没动任何东西）", tone: "ok" };
      }
      const went = repairSentence(report.repair_detail);
      const tail = "现在 " + report.sandboxes + " 个沙箱三方对得上";
      return {
        text: went ? "修好了：" + went + "。" + tail : "修好了：" + tail,
        tone: "ok",
      };
    }
    const bits = [];
    report.missing.forEach((m) => bits.push(m.name + " → " + m.id + " 的容器不存在"));
    report.orphan_containers.forEach((n) => bits.push("无主容器 " + n));
    report.orphan_volumes.forEach((n) => bits.push("无主卷 " + n));
    if (report.repaired) {
      const stuck = skippedSentence(report.repair_detail);
      if (stuck) {
        const went = repairSentence(report.repair_detail);
        return {
          text: "没修全：" + bits.join("；") + "。" + (went ? went + "。" : "") +
            "卡在：" + stuck + "。下一轮自动扫描会再试",
          tone: "warn",
        };
      }
      return { text: "已修复：" + bits.join("；"), tone: "ok" };
    }
    return { text: "发现漂移（还没动）：" + bits.join("；"), tone: "warn" };
  }

  let driftLast = null;

  async function runDrift(repair) {
    const out = $("driftOut");
    out.style.color = "var(--muted)";
    out.textContent = repair ? "正在修复（会删除无主卷）…" : "正在比对数据库和 docker…";
    try {
      const report = await api("/api/maintenance/reconcile" + (repair ? "?repair=true" : ""), { method: "POST", json: {} });
      driftLast = report;
      const verdict = driftVerdict(report);
      out.style.color = verdict.tone === "ok" ? "var(--green)" : "var(--amber)";
      out.textContent = verdict.text;
      loadMaint();
    } catch (err) {
      out.style.color = "var(--red)";
      out.textContent = "自检失败：" + err.message;
    }
  }

  async function loadMaint() {
    const table = $("maintTable");
    // beginLoad, not replaceChildren: this runs again after every prune/repair,
    // and rebuilding the rows it already has would blink the panel each time.
    beginLoad(table, "正在读宿主状态（docker df 要几秒）");
    try {
      const res = await api("/api/maintenance");
      const d = res.disk || {};
      table.innerHTML = "";
      const rows = [
        ["磁盘（/data）", d.data_used_percent != null ? d.data_used_percent + "% · 剩 " + fmtBytes(d.data_free_bytes) : "—"],
        ["磁盘（docker）", d.docker_used_percent != null ? d.docker_used_percent + "% · 剩 " + fmtBytes(d.docker_free_bytes) : "—"],
        ["镜像层占用", fmtBytes(d.docker_images_bytes || 0) + " · " + (d.images_count || 0) + " 个镜像"],
        ["卷占用", fmtBytes(d.docker_volumes_bytes || 0) + " · " + (d.volumes_count || 0) + " 个卷"],
        ["空闲停机", res.idle_stop && res.idle_stop.enabled ? "开启 · " + Math.round((res.idle_stop.seconds || 0) / 60) + " 分钟无活动则停" : "关闭"],
        ["快照保留", (res.snapshot_ttl ? Math.round(res.snapshot_ttl / 3600) + " 小时后清理" : "永久保留") +
          (res.snapshots ? " · 现有 " + res.snapshots.count + " 份 " + fmtBytes(res.snapshots.bytes) : "") +
          (res.snapshots && res.snapshots.unsigned ? " · " + res.snapshots.unsigned + " 份无校验和" : "")],
        ["审计 JSONL", res.side_channels && res.side_channels.jsonl ? res.side_channels.jsonl + (res.side_channels.sink ? " · 外发中" : " · 仅本地") : "关闭"],
        ["告警 webhook", res.side_channels && res.side_channels.alert_webhook ? "已配置" : "未配置"],
        ["端口反代", (res.proxy && res.proxy.enabled ? "开启" : "关闭") + (res.proxy && res.proxy.websocket ? " · WebSocket 透传" : "") + (res.proxy && res.proxy.rpm ? " · " + res.proxy.rpm + " rpm 限流" : "")],
        ["OIDC 登录", res.oidc && res.oidc.enabled ? "已启用 · 授予 " + res.oidc.grant_scope : "未启用"],
        ["指标采样", res.metric_history && res.metric_history.enabled
          ? "每 " + res.metric_history.interval_seconds + " 秒 · 保留 " + res.metric_history.points + " 点" +
            (res.metric_history.running ? " · 运行中" : " · 采样线程未运行") +
            (res.metric_history.last_sample_at ? " · 最近 " + whenText(res.metric_history.last_sample_at) : "")
          : "关闭"],
        ["备份", res.backups && res.backups.enabled ? "每 " + Math.round(res.backups.interval_seconds / 3600) + " 小时 · 保留 " + res.backups.keep + " 份 · 现有 " + res.backups.items.length : "关闭"],
        ["漂移", driftLine(res.drift),
          driftStale(res.drift) || (res.drift.summary || {}).unread ? "warn" : ""],
      ];
      rows.forEach(function (pair) {
        try {
          const tr = el("tr");
          tr.appendChild(el("td", "name", String(pair[0])));
          const cell = el("td", "", String(pair[1] === undefined ? "—" : pair[1]));
          // A stale maintenance reading is not "clean", it is "unknown": amber,
          // the same tone the rest of the console uses for "look at this".
          if (pair[2] === "warn") cell.style.color = "var(--amber)";
          tr.appendChild(cell);
          table.appendChild(tr);
        } catch (rowErr) {
          console.warn("maint row failed", pair, rowErr);
        }
      });
      $("maintSub").textContent = d.disk_pressure ? "磁盘接近警戒线" : "节点 " + (d.node || "local");
      if (d.disk_pressure) toast("磁盘占用超过 " + d.warn_percent + "%，建议清理", "err");
      const compose = await api("/api/compose", { raw: true });
      $("composeOut").textContent = await compose.text();
    } catch (err) {
      console.warn("loadMaint failed", err);
      table.replaceChildren(failedBox(err));
    }
  }

  async function runPrune(dry) {
    if (!dry && !(await askConfirm("清理悬空镜像和过期快照？运行中的容器不受影响。", "清理"))) return;
    $("pruneOut").textContent = "处理中…";
    try {
      const res = await api("/api/maintenance/prune", { method: "POST", json: { images: true, snapshots: true, dry_run: dry } });
      $("pruneOut").textContent = (dry ? "可清理 " : "已删除 ") + res.images_deleted + " 个镜像，释放 " + fmtBytes(res.space_reclaimed_bytes || 0) + (res.snapshots_removed && res.snapshots_removed.length ? " · " + res.snapshots_removed.join(", ") : "");
      await loadMaint();
    } catch (err) { $("pruneOut").textContent = "失败：" + err.message; }
  }

  async function loadBackups() {
    const table = $("backupTable");
    beginLoad(table, "正在读备份");
    try {
      const res = await api("/api/maintenance/backups");
      table.innerHTML = "";
      if (!res.items || !res.items.length) {
        table.replaceChildren(emptyBox("还没有备份", "点上面的「立即备份」，或等每天那次自动备份"));
        return;
      }
      res.items.forEach((row, index) => {
        const tr = el("tr");
        const nameCell = el("td", "name", row.name);
        if (index === 0) nameCell.appendChild(el("span", "snap-note", "最新"));
        tr.appendChild(nameCell);
        tr.appendChild(el("td", "", fmtBytes(row.bytes)));
        tr.appendChild(el("td", "", new Date(row.created_at * 1000).toLocaleString()));
        const ops = el("td", "num");
        const dl = el("button", "tiny", "下载");
        dl.onclick = () => withBusy(dl, "下载中…", () =>
          downloadArchive("/api/maintenance/backups/" + encodeURIComponent(row.name), row.name));
        ops.appendChild(dl);
        tr.appendChild(ops);
        table.appendChild(tr);
      });
    } catch (err) {
      table.replaceChildren(failedBox(err));
    }
  }

  $("btnBackup").onclick = () =>
    withBusy($("btnBackup"), "备份中…", async () => {
      $("backupOut").textContent = "写入中…";
      try {
        const row = await api("/api/maintenance/backup", { method: "POST", json: {} });
        $("backupOut").textContent = "已写入 " + row.path + " · " + fmtBytes(row.bytes || 0) + (row.pruned && row.pruned.length ? " · 轮转掉 " + row.pruned.length + " 份" : "");
        await loadBackups();
      } catch (err) {
        $("backupOut").textContent = "失败：" + err.message;
      }
    });
  $("btnBackupList").onclick = () =>
    withBusy($("btnBackupList"), "读取中…", () => loadBackups());

  // 1.12.0：按日备份不重复写文件；下载最近一份不用先去列表里翻；
  // 审计单独导出，免得为了一张表去下一整个整包。
  $("btnBackupDaily").onclick = () =>
    withBusy($("btnBackupDaily"), "写入中…", async () => {
      try {
        const row = await api("/api/maintenance/backup/daily", { method: "POST", json: {} });
        $("backupOut").textContent = (row.skipped
          ? "今天已经备份过：" + row.name + " · " + fmtBytes(row.bytes || 0) + "（没有再写一个文件）"
          : "已写入 " + row.name + " · " + fmtBytes(row.bytes || 0) +
            (row.pruned && row.pruned.length ? " · 轮转掉 " + row.pruned.length + " 份" : ""));
        toast(row.skipped ? "今天那份已经在，就用它" : "已按日备份", row.skipped ? "warn" : "ok");
        await loadBackups();
      } catch (err) { $("backupOut").textContent = "失败：" + err.message; }
    });

  $("btnBackupLatest").onclick = () =>
    withBusy($("btnBackupLatest"), "准备中…", async () => {
      try {
        const res = await api("/api/maintenance/backups");
        if (!res.items || !res.items.length) { toast("还没有备份，先做一份", "warn"); return; }
        await downloadArchive("/api/maintenance/backups/" + encodeURIComponent(res.items[0].name),
                              res.items[0].name);
      } catch (err) { toast(err.message, "err"); }
    });

  $("btnExportAudit").onclick = () =>
    withBusy($("btnExportAudit"), "导出中…", async () => {
      const stamp = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, "");
      await downloadArchive("/api/maintenance/export/audit", "audit-" + stamp + ".csv");
    });

  async function loadRecordings() {
    const table = $("recTable");
    beginLoad(table, "正在读录像");
    try {
      const res = await api("/api/recordings");
      table.innerHTML = "";
      $("recSub").textContent = (res.count || 0) + " 份 · " + (res.enabled ? "录制开启" : "录制关闭");
      if (!res.items || !res.items.length) {
        table.replaceChildren(emptyBox("还没有录像", "打开任意沙箱的 Web 终端，录一段就会出现在这里"));
        return;
      }
      res.items.forEach((row) => {
        const tr = el("tr");
        tr.appendChild(el("td", "name", row.name));
        tr.appendChild(el("td", "", row.sandbox || "—"));
        tr.appendChild(el("td", "", fmtBytes(row.bytes || 0)));
        tr.appendChild(el("td", "", row.created_at ? new Date(row.created_at).toLocaleString() : "—"));
        const ops = el("td");
        const dl = el("button", "ghost tiny", "下载");
        dl.onclick = async () => {
          try {
            const res2 = await api("/api/recordings/" + encodeURIComponent(row.name), { raw: true });
            const blob = await res2.blob();
            const a = el("a");
            a.href = URL.createObjectURL(blob);
            a.download = row.name;
            a.click();
          } catch (err) { toast(err.message, "err"); }
        };
        ops.appendChild(dl);
        tr.appendChild(ops);
        table.appendChild(tr);
      });
    } catch (err) {
      table.replaceChildren(failedBox(err));
    }
  }

  $("btnRec").onclick = () => { open("ovRec"); loadRecordings(); };
  $("btnRecRefresh").onclick = () =>
    withBusy($("btnRecRefresh"), "读取中…", () => loadRecordings());

  /* --------------------------------------------------- snapshot retention */
  // The TTL sweep deletes on `created_at < now - ttl`, so the console can show
  // every snapshot's exact deadline instead of making people read the env var.
  function humanLeft(seconds) {
    if (seconds === null || seconds === undefined) return "永久";
    if (seconds <= 0) return "已到期";
    if (seconds < 3600) return Math.max(1, Math.round(seconds / 60)) + " 分钟后";
    if (seconds < 86400) return Math.round(seconds / 3600) + " 小时后";
    return Math.round(seconds / 86400) + " 天后";
  }

  async function loadSnapRetention() {
    const body = $("snapRetainTable");
    body.textContent = "";
    try {
      const res = await api("/api/maintenance/snapshots");
      const p = res.policy || {};
      $("snapPolicy").textContent = p.keep_forever
        ? "永久保留（SANDBOX_SNAPSHOT_TTL=0）"
        : (p.ttl_days >= 1 ? p.ttl_days + " 天" : p.ttl_seconds + " 秒") + "后自动清理" +
          " · 每 " + p.sweep_seconds + " 秒扫一次" +
          (res.due_count ? " · " + res.due_count + " 份已到期" : "");
      if (!res.count) {
        const tr = el("tr");
        const td = el("td", "ftable-empty");
        td.colSpan = 4;
        td.appendChild(emptyBox("还没有快照", "在沙箱卡片上点「快照」，或等归档任务跑一次"));
        tr.appendChild(td);
        body.appendChild(tr);
        $("snapRetainOut").textContent = "";
        $("btnSnapRepair").disabled = true;
        $("btnSnapRepair").title = "本地副本都在";
        $("btnSnapSeal").disabled = true;
        $("btnSnapSeal").title = "所有快照都有校验和";
        return;
      }
      let lost = 0;
      let unsig = 0;
      let unsigLost = 0;
      res.items.forEach((row) => {
        const tr = el("tr", "ftrow");
        let name = row.sandbox_name || (row.sandbox_id || "").slice(0, 8);
        if (row.label) name += " · " + row.label;
        if (!row.local_present && !row.remote) name += "（文件已丢失）";
        else if (!row.local_present && row.remote) { name += "（仅远端）"; lost += 1; }
        // An unsigned row whose archive is gone cannot be sealed: there is
        // nothing to read, so counting it towards the button would lie.
        if (!row.signed && row.local_present) unsig += 1;
        else if (!row.signed) unsigLost += 1;
        if (!row.signed) name += "（无校验和）";
        const cell = el("td", "fname", name);
        cell.title = row.id;
        tr.appendChild(cell);
        tr.appendChild(el("td", "fsize", fmtBytes(row.size_bytes || 0)));
        tr.appendChild(el("td", "fwhen fmade", stamp(row.created_at)));
        const when = el("td", "fwhen fexp" + (row.due ? " due" : ""), humanLeft(row.expires_in));
        if (row.expires_at) when.title = stamp(row.expires_at);
        tr.appendChild(when);
        body.appendChild(tr);
      });
      $("snapRetainOut").textContent = res.count + " 份 · 共 " + fmtBytes(res.total_bytes) +
        (res.due_count ? " · 到期 " + fmtBytes(res.due_bytes) + " 待清" : "") +
        (lost ? " · " + lost + " 份本地文件不在了（可拉回）" : "") +
        (unsig ? " · " + unsig + " 份无校验和（可补算）" : "") +
        (unsigLost ? " · " + unsigLost + " 份无校验和且归档不在本地" : "") +
        (p.snapshot_on_delete ? " · 销毁沙箱时也会自动打一份" : "");
      const repair = $("btnSnapRepair");
      repair.disabled = !lost;
      repair.title = lost ? lost + " 份的本地归档不在了，远端还有" : "本地副本都在";
      const seal = $("btnSnapSeal");
      seal.disabled = !unsig;
      seal.title = unsig ? unsig + " 份没有 sha256，可补算"
        : (unsigLost ? unsigLost + " 份无校验和的归档不在本地，补算不了" : "所有快照都有校验和");
    } catch (err) {
      const tr = el("tr");
      const td = el("td", "ftable-empty");
      td.colSpan = 4;
      td.appendChild(failedBox(err));
      tr.appendChild(td);
      body.appendChild(tr);
      $("snapPolicy").textContent = "";
      $("btnSnapRepair").disabled = true;
      $("btnSnapSeal").disabled = true;
    }
  }

  async function sweepSnapshots() {
    try {
      const res = await api("/api/maintenance/prune", {
        method: "POST", json: { images: false, snapshots: true, dry_run: false }, admin: true,
      });
      const n = (res.snapshots_removed || []).length;
      toast(n ? "已清理 " + n + " 份到期快照" : "没有到期的快照", n ? "ok" : "");
      $("snapRetainOut").textContent = n ? "清理了 " + res.snapshots_removed.join("、") : "没有到期的快照";
      await loadSnapRetention();
    } catch (err) { toast("清理失败：" + err.message, "err"); }
  }

  // Pulling an archive back is a read of S3 and a write of one file: no
  // container is touched and no row changes, so it needs no confirmation.
  async function repairSnapshots() {
    try {
      const res = await api("/api/maintenance/snapshots/repair", { method: "POST", admin: true });
      const back = res.repaired_count || 0;
      const bad = res.unrecoverable_count || 0;
      const badText = bad
        ? " · " + bad + " 份无法找回：" +
          (res.unrecoverable || []).map((u) => u.id + "（" + u.reason + "）").join("；")
        : "";
      toast(back ? "拉回 " + back + " 份" : (bad ? "有 " + bad + " 份救不回来" : "本地副本都在"),
            back ? "ok" : (bad ? "err" : ""));
      // Reload first: it owns the footer, so the summary has to be appended
      // afterwards or it would be wiped a tick later.
      await loadSnapRetention();
      const out = $("snapRetainOut");
      out.textContent = (out.textContent ? out.textContent + " · " : "") +
        "拉回 " + back + (back ? "（" + fmtBytes(res.bytes_recovered || 0) + "）" : "") + badText;
    } catch (err) { toast("拉回失败：" + err.message, "err"); }
  }

  // Sealing reads the archive once and writes only the digest column: no file is
  // moved and no container is touched, so it is safe to run while sandboxes work.
  async function sealSnapshots() {
    try {
      const res = await api("/api/maintenance/snapshots/digest", { method: "POST", admin: true });
      const done = res.sealed_count || 0;
      const bad = res.missing_count || 0;
      toast(done ? "补算 " + done + " 份" : (bad ? bad + " 份读不到，先拉回" : "都已具备校验和"),
            done ? "ok" : (bad ? "err" : ""));
      await loadSnapRetention();
      const out = $("snapRetainOut");
      out.textContent = (out.textContent ? out.textContent + " · " : "") +
        "补算摘要 " + done +
        (bad ? " · " + bad + " 份没有本地文件：" +
          (res.missing || []).map((m) => m.id).join("、") : "");
    } catch (err) { toast("补算失败：" + err.message, "err"); }
  }

  $("btnMaint").onclick = () => { open("ovMaint"); loadMaint(); loadBackups(); loadSnapRetention(); };
  $("btnSnapRetain").onclick = () =>
    withBusy($("btnSnapRetain"), "读取中…", () => loadSnapRetention());
  $("btnSnapSweep").onclick = () =>
    withBusy($("btnSnapSweep"), "清理中…", () => sweepSnapshots());
  $("btnSnapRepair").onclick = () =>
    withBusy($("btnSnapRepair"), "拉回中…", () => repairSnapshots());
  $("btnSnapSeal").onclick = () =>
    withBusy($("btnSnapSeal"), "补算中…", () => sealSnapshots());
  $("btnPruneDry").onclick = () =>
    withBusy($("btnPruneDry"), "试清理中…", () => runPrune(true));
  $("btnPruneNow").onclick = () =>
    withBusy($("btnPruneNow"), "清理中…", () => runPrune(false));
  $("btnDriftCheck").onclick = () =>
    withBusy($("btnDriftCheck"), "自检中…", () => runDrift(false));
  // 1.9.30: this was the last browser-native confirm() in the console -- every
  // other destructive button asks in the same styled dialog, and a native one
  // cannot be read on a phone in dark mode, cannot be dismissed with the theme's
  // buttons, and looks like a different product.
  $("btnDriftRepair").onclick = () =>
    withBusy($("btnDriftRepair"), "修复中…", async () => {
      const ok = await askConfirm(
        "修复会删掉没有记录对应的容器和卷，卷里的数据不会回来。继续？", "修复");
      if (ok) await runDrift(true);
    });

  /* ------------------------------------------------------------ stats */
  let statsTimer = null;

  async function refreshStats() {
    try {
      const [host, list] = await Promise.all([api("/api/host"), api("/api/sandboxes")]);
      $("hostLine").textContent =
        "宿主 " + (host.host_cpus || "?") + " 核 · " +
        fmtBytes(host.host_memory_bytes) + " 内存 · " +
        (host.sandboxes_running || 0) + "/" + (host.sandboxes_total || 0) + " 运行中 · " +
        (host.disk && host.disk.free_bytes ? "磁盘余 " + fmtBytes(host.disk.free_bytes) : "");
      const rows = [];
      for (const item of list) {
        if (item.status !== "running") continue;
        try { const s = await api("/api/sandboxes/" + item.id + "/stats"); rows.push([item, s]); }
        catch (e) { /* container raced us; skip */ }
      }
      const table = $("statTable");
      table.innerHTML = "";
      if (!rows.length) { table.replaceChildren(emptyBox("没有运行中的沙箱。", "停掉的沙箱不会出现在这里")); return; }
      rows.forEach(([item, s]) => {
        const tr = el("tr");
        tr.appendChild(el("td", "name", item.name));
        const cpu = el("td", "num");
        const bar = el("div", "bar-mini");
        const fill = el("i");
        fill.style.width = Math.min(100, (s.cpu_percent / (s.cpus_requested * 100 || 100)) * 100) + "%";
        bar.appendChild(fill); cpu.appendChild(bar);
        cpu.appendChild(document.createTextNode(" " + s.cpu_percent.toFixed(1) + "%"));
        tr.appendChild(cpu);
        const mem = el("td", "num");
        const mbar = el("div", "bar-mini");
        const mfill = el("i");
        mfill.style.width = Math.min(100, s.memory_percent || 0) + "%";
        mbar.appendChild(mfill); mem.appendChild(mbar);
        mem.appendChild(document.createTextNode(" " + fmtBytes(s.memory_bytes) + " / " + fmtBytes(s.memory_limit_bytes)));
        tr.appendChild(mem);
        tr.appendChild(el("td", "num", fmtBytes((s.disk.workspace_bytes || 0) + (s.disk.home_bytes || 0))));
        tr.appendChild(el("td", "num", String(s.pids)));
        table.appendChild(tr);
      });
      $("statsSub").textContent = "已更新 " + new Date().toLocaleTimeString();
    } catch (err) {
      $("hostLine").textContent = "读取失败：" + err.message;
    }
  }

  $("btnStats").onclick = () => {
    open("ovStats");
    refreshStats();
    if (statsTimer) clearInterval(statsTimer);
    statsTimer = poll(refreshStats, 2000);
  };

  /* ------------------------------------------------------------ sizing hint (1.9.0) */
  // `GET /api/sandboxes/{id}/profile` answers "if I rebuilt this today, what would
  // I ask for" out of measured peaks. One request, only on click: polling this
  // per card would be N extra calls a minute for a number nobody reads daily.
  let profCurrent = null;

  function ensureOption(select, value, label) {
    const want = String(value);
    for (const opt of select.options) if (opt.value === want) return opt;
    const opt = el("option", "", label);
    opt.value = want;
    select.appendChild(opt);
    return opt;
  }

  // "省" is always good here (a smaller box doing the same job), "多" is a
  // question the reader has to answer — so it gets the amber, not the red.
  function tone(delta) {
    if (!delta || delta === "持平") return "";
    return delta.indexOf("省") === 0 ? "good" : "warn";
  }

  function renderProfile(item, data) {
    profCurrent = { item, data };
    const rec = data.recommended || {};
    const peaks = data.peaks || {};
    $("profSub").textContent = item.name + " · " + item.id;
    const grid = $("profGrid");
    grid.innerHTML = "";
    const row = (k, v, cls) => {
      grid.appendChild(el("div", "k", k));
      grid.appendChild(el("div", "v" + (cls ? " " + cls : ""), v));
    };
    const conf = {
      high: "高 · 样本够多，可以照这个开",
      medium: "中 · 样本一般，先试一次",
      low: "低 · 样本太少，当参考",
      none: "无 · 还没采样",
    }[data.confidence] || String(data.confidence);
    row("来源", data.source === "measured" ? "实测" : "默认配额（样本不够）");
    row("置信度", conf);
    row("样本 / 窗口", (data.sample_count || 0) + " 个 / " + fmtWindow(data.span_seconds || 0));
    if (data.peaks) {
      row("CPU 峰值", (peaks.cpu_percent || 0).toFixed(1) + "%（" + (peaks.cpus || 0) + " 核）");
      row("内存峰值", fmtBytes(peaks.memory_bytes || 0));
      row("进程峰值", (peaks.pids || 0) + " 个");
    }
    row("现在开着", item.cpus + " 核 / " + item.memory);
    // `status` alone lies: a container whose inner sshd died still reports
    // "running". The sheet is where "rebuild it?" is decided, so the image's
    // HEALTHCHECK verdict belongs right next to the current quota.
    if (data.status) {
      const health = {
        healthy: ["运行中 · 健康检查通过", ""],
        unhealthy: ["运行中 · 健康检查失败（里面已经不响应，重建更划算）", "warn"],
        starting: ["运行中 · 健康检查还没出结果", ""],
        unknown: ["运行中 · 这个镜像没有健康检查", ""],
      }[data.health] || ["已停止", ""];
      row("现在状态", health[0], health[1]);
    }
    row("建议开", rec.cpus + " 核 / " + rec.memory + " / " + fmtWindow(rec.ttl), "strong");

    // The three deltas next to the recommendation are the actual decision: a
    // suggestion that costs more is either an OOM warning or noise, and the
    // colour has to say which. `good` = cheaper, `warn` = more expensive.
    const cpuDelta = fmtDelta(Number(rec.cpus), Number(item.cpus), "核");
    const memDelta = fmtDelta(parseMemory(rec.memory), parseMemory(item.memory), "MiB");
    // The public record only carries time *left*, so that is what the suggestion
    // is measured against; a permanent sandbox has nothing to compare and the
    // row is simply omitted instead of inventing a number.
    const ttlLeft = item.permanent ? null : Number(item.ttl_remaining);
    const ttlDelta = fmtDelta(Math.round(Number(rec.ttl) / 60),
      Number.isFinite(ttlLeft) ? Math.round(ttlLeft / 60) : null, "分钟");
    if (cpuDelta) row("CPU 相比现在", cpuDelta, tone(cpuDelta));
    if (memDelta) row("内存相比现在", memDelta, tone(memDelta));
    if (ttlDelta) row("存活相比剩余", ttlDelta, tone(ttlDelta));

    const notes = $("profNotes");
    notes.innerHTML = "";
    (data.notes || []).forEach((text) => notes.appendChild(el("li", "", text)));
    if (data.source === "measured") {
      $("profNote").textContent = "这是按实测给的，抄回新建框就是「同样的活，更省的机器」。";
    } else {
      // Threshold comes from the server: hard-coding 3 here would keep saying
      // "再采 1 次" forever the day MIN_SAMPLES changes.
      const need = Math.max(0, (data.min_samples || 0) - (data.sample_count || 0));
      $("profNote").textContent = need > 0
        ? "还差 " + need + " 次采样（现在 " + (data.sample_count || 0) + "/" + data.min_samples
          + "），先按你现在的配额给；后台每 20 秒顺手记一台，过几分钟再看。"
        : "样本够了但观测窗口太短，先按你现在的配额给；让它多跑一会儿再看。";
    }
    $("btnProfBuild").disabled = SHARE_MODE;
    open("ovProfile");
  }

  function fetchProfile(item) {
    return api("/api/sandboxes/" + encodeURIComponent(item.id) + "/profile");
  }

  async function openProfile(item) {
    try {
      renderProfile(item, await fetchProfile(item));
    } catch (err) {
      toast("读取建议失败：" + err.message, "err");
    }
  }

  // One place fills the create form from a recommendation: the sheet's button and
  // the palette both land here, so the two paths can never drift apart.
  // Filling is all it does — submitting stays the user's click.
  function applyRecommendation(item, rec) {
    // A `-2` suffix in the name would be a lie about what the new box is, so the
    // name is left empty and the server generates one.
    $("fName").value = "";
    ensureOption($("fMem"), rec.memory, rec.memory + "（建议）");
    $("fMem").value = String(rec.memory);
    ensureOption($("fTtl"), rec.ttl, fmtWindow(rec.ttl) + "（建议）");
    $("fTtl").value = String(rec.ttl);
    $("fCpus").value = String(rec.cpus);
    if (item.pids_limit) $("fPids").value = String(item.pids_limit);
    if (item.template) {
      ensureOption($("fTemplate"), item.template, item.template);
      $("fTemplate").value = item.template;
    }
    close("ovProfile");
    open("ovNew");
    toast("已按建议填好：" + rec.cpus + " 核 / " + rec.memory + " / " + fmtWindow(rec.ttl), "ok");
  }

  // Palette path: skip the sheet, go straight to a prefilled form. It still reads
  // `/profile` first — the numbers must come from measurement, not from a guess
  // made at render time.
  async function rebuildFromProfile(item) {
    try {
      const data = await fetchProfile(item);
      applyRecommendation(item, data.recommended || {});
    } catch (err) {
      toast("读取建议失败：" + err.message, "err");
    }
  }

  $("btnProfBuild").onclick = () => {
    if (!profCurrent) return;
    applyRecommendation(profCurrent.item, profCurrent.data.recommended || {});
  };

  /* ------------------------------------------------------------ keys */
  const KEY_LABELS = ["名称", "前缀", "权限", "最近使用"];

  // 1.9.52: one copy button, for the two places on this panel where text is
  // meant to leave the browser -- the key you will never see again, and the
  // prefix you paste into a CI variable or grep for in a 401 log. `cls` lets the
  // prefix wear the quiet link style while keeping the same handler.
  function copyBtn(text, what, cls, label) {
    const btn = el("button", "tiny" + (cls ? " " + cls : ""), label || "复制");
    btn.title = "复制" + what;
    // 1.9.53: a refused clipboard now says so instead of claiming success.
    btn.onclick = () => copyAndSay(text, "已复制" + what);
    return btn;
  }

  async function loadKeys() {
    const table = $("keyTable");
    beginLoad(table, "正在读 API key");
    try {
      const res = await api("/api/keys");
      table.innerHTML = "";
      (res.items || []).forEach((row) => {
        const tr = el("tr");
        tr.appendChild(el("td", "name", row.label + (row.bootstrap ? " ★" : "")));
        // 1.9.52: the prefix is the half of a key that is safe to keep, and it is
        // what a 401 in the log is matched against -- so it goes to the clipboard
        // in one click instead of being dragged across with a mouse.
        const preCell = el("td", "");
        if (row.prefix) {
          // label is the prefix itself: the value is the thing being copied, and
          // a button that only said "复制" would make four rows look identical.
          const pre = copyBtn(row.prefix, "前缀 " + row.prefix, "link key-prefix", row.prefix);
          pre.title = "复制前缀 " + row.prefix + "（日志和审计里用它认这把 key）";
          preCell.appendChild(pre);
        } else {
          preCell.textContent = "—";
        }
        tr.appendChild(preCell);
        tr.appendChild(el("td", "", row.scope));
        // 1.9.38: this was the last cell still calling `toLocaleString()` -- it
        // printed "12/25/2026, 4:50:40 AM" in a console where every other time
        // cell had already moved to `whenText()` in 1.9.36.
        tr.appendChild(whenCellTag(el("td", "num"), row.last_used_at));
        const ops = el("td", "num");
        // 1.9.47: the trail already records this key's label as `actor`, so the
        // question "what has this key been doing" is one click, not a retype.
        // The two buttons live in their own flex box: the cell itself is a grid
        // below 640px, and loose children there would land in the label column.
        const box = el("div", "key-ops");
        const trail = el("button", "tiny link", "记录");
        // 1.9.50: this row is one key, so this door leads to one key's calls.
        trail.title = "到审计里只看 " + row.label + " 这一把 key 的调用";
        trail.onclick = () => auditForActor(row.label, row.id);
        box.appendChild(trail);
        if (!row.bootstrap) {
          const del = el("button", "tiny danger", "吊销");
          del.onclick = async () => {
            if (!(await askConfirm("吊销 " + row.label + "？使用它的调用会立刻 401。", "吊销"))) return;
            try { await api("/api/keys/" + row.id, { method: "DELETE" }); toast("已吊销", "ok"); await loadKeys(); }
            catch (err) { toast(err.message, "err"); }
          };
          box.appendChild(del);
        }
        ops.appendChild(box);
        tr.appendChild(ops);
        KEY_LABELS.forEach((label, i) => {
          if (tr.children[i] && label) tr.children[i].dataset.label = label;
        });
        table.appendChild(tr);
      });
    } catch (err) {
      table.replaceChildren(failedBox(err));
    }
  }

  $("btnKeys").onclick = () => { open("ovKeys"); loadKeys(); };

  $("btnMintKey").onclick = async () => {
    const label = $("keyLabel").value.trim();
    if (!label) { toast("先写个备注", "err"); return; }
    try {
      const res = await api("/api/keys", { method: "POST", json: { label: label, scope: $("keyScope").value } });
      $("keyLabel").value = "";
      $("newKeyBox").innerHTML = "";
      // 1.9.52: this panel said "只显示这一次，复制保存好" and then handed over
      // twenty centimetres of wraps-everywhere monospace with no button. Losing
      // it means minting again, so the button belongs in the sentence.
      const note = el("div", "newkey-note");
      note.appendChild(el("span", "", "只显示这一次，复制保存好："));
      const cp = copyBtn(res.key, "这串 key");
      cp.classList.add("primary");
      note.appendChild(cp);
      $("newKeyBox").appendChild(note);
      $("newKeyBox").appendChild(el("code", "key-code", res.key));
      await loadKeys();
    } catch (err) { toast(err.message, "err"); }
  };

  /* ------------------------------------------------------------ templates */
  async function loadTemplates() {
    try {
      const res = await api("/api/templates");
      const sel = $("fTemplate");
      const current = sel.value;
      sel.innerHTML = "";
      Object.entries(res.items || {}).forEach(([name, info]) => {
        const opt = el("option", "", name);
        opt.value = name;
        if (info.description) opt.textContent = name + " — " + info.description;
        sel.appendChild(opt);
      });
      if (current && Array.from(sel.options).some((o) => o.value === current)) sel.value = current;
    } catch (err) { /* templates are optional sugar; ignore */ }
  }

  /* ------------------------------------------------------------ actions */
  // 1.9.33: same rule as the maintenance panel (1.9.32) -- a card action holds
  // its own button until the request settles. 销毁 was the worst of the three:
  // the confirm box opened *before* anything was disabled, so a double click
  // opened two boxes and the second DELETE came back 404 right after the green
  // 「已销毁」. The confirm now lives inside the hold, so it can only be asked once.
  /* ------------------------------------------------------------ 回收站 */
  // 1.11.0: 删除以前是唯一没有回头路的动作。这里只有一件事——把「删错了」从
  // 事故变成一次点击。能恢复的前提是删除时留了快照（SANDBOX_SNAPSHOT_ON_DELETE），
  // 没留的话按钮是灰的并写明原因，而不是点下去才报错。
  let trashOpen = false;

  function trashRow(rec, reload) {
    const row = el("div", "trash-row");
    const main = el("div", "trash-main");
    main.appendChild(el("span", "trash-name", rec.name || rec.sandbox_id));
    const meta = el("span", "trash-meta");
    // 时间戳坏了就别算出「20812 天前」这种鬼话，直说不知道。
    const stamp = Number(rec.deleted_at) > 0
      ? agoLabel(Math.max(0, Math.floor(Date.now() / 1000) - rec.deleted_at)) + "删除"
      : "删除时间未知";
    meta.textContent = stamp + " · " + (rec.template || "自定义镜像");
    main.appendChild(meta);
    row.appendChild(main);

    const acts = el("div", "trash-acts");
    const back = el("button", "sc-btn", "恢复");
    back.type = "button";
    if (!rec.restorable) {
      back.disabled = true;
      back.title = rec.snapshot_id
        ? "它的删除前快照已经不在了（保留期过了）"
        : "删除时没有留快照：打开 SANDBOX_SNAPSHOT_ON_DELETE 之后删的才能还原";
    }
    back.onclick = async () => {
      back.disabled = true;
      const was = back.textContent;
      back.textContent = "恢复中…";
      try {
        const made = await api("/api/trash/" + encodeURIComponent(rec.id) + "/restore", {
          method: "POST",
          body: JSON.stringify({}),
        });
        toast("已恢复成 " + (made.name || made.id), "ok");
        const key = made.ssh && made.ssh.private_key;
        if (key) copyAndSay(key, "新私钥已复制（旧的不能再用）");
        reload();
      } catch (err) {
        toast(err.message || "没恢复成功", "err");
        back.disabled = false;
        back.textContent = was;
      }
    };
    acts.appendChild(back);

    const gone = el("button", "sc-btn danger", "彻底删除");
    gone.type = "button";
    gone.onclick = async () => {
      const yes = await askConfirm(
        "彻底删除「" + (rec.name || rec.sandbox_id)
          + "」？这条记录和它的删除前快照都会删掉，之后无法恢复。",
        "彻底删除",
      );
      if (!yes) return;
      gone.disabled = true;
      try {
        const out = await api("/api/trash/" + encodeURIComponent(rec.id), { method: "DELETE" });
        toast(out.snapshots_deleted ? "已删除（连同 1 份快照）" : "已删除", "ok");
        reload();
      } catch (err) {
        toast(err.message || "没删掉", "err");
        gone.disabled = false;
      }
    };
    acts.appendChild(gone);
    row.appendChild(acts);
    return row;
  }

  async function trashPanel() {
    if (trashOpen) return;
    trashOpen = true;
    const opener = document.activeElement;
    const ov = el("div", "overlay open dlg");
    const box = el("div", "modal");
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-modal", "true");
    box.setAttribute("aria-label", "回收站");
    box.style.width = "min(560px, 100%)";
    const head = el("div", "modal-head");
    head.appendChild(el("h2", "", "回收站"));
    const x = el("button", "close", "×");
    head.appendChild(x);
    const bodyBox = el("div", "modal-body");
    const note = el("p", "hint trash-note", "");
    const list = el("div", "trash-list");
    bodyBox.appendChild(note);
    bodyBox.appendChild(list);
    const foot = el("div", "modal-foot");
    const done = el("button", "primary", "关闭");
    foot.appendChild(done);
    box.appendChild(head);
    box.appendChild(bodyBox);
    box.appendChild(foot);
    ov.appendChild(box);
    document.body.appendChild(ov);

    const close = () => {
      document.removeEventListener("keydown", onKey, true);
      ov.remove();
      trashOpen = false;
      if (opener && opener.focus) opener.focus();
    };
    trapTab(box);
    const onKey = (e) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        close();
      }
    };
    document.addEventListener("keydown", onKey, true);
    x.onclick = close;
    done.onclick = close;
    ov.onclick = (e) => {
      if (e.target === ov) close();
    };

    const reload = async () => {
      list.textContent = "";
      list.appendChild(loadingBox("读取回收站…"));
      try {
        const data = await api("/api/trash");
        const items = Array.isArray(data.items) ? data.items : [];
        note.textContent = items.length
          ? "保留最近 " + (data.keep || 0) + " 条；恢复会建一台新沙箱（新 id、新私钥），文件是删除那一刻的。"
          : "";
        list.textContent = "";
        if (!items.length) {
          list.appendChild(emptyBox("回收站是空的", "删除的沙箱会在这里留一条，能不能还原取决于删除时有没有留快照。"));
          return;
        }
        items.forEach((item) => list.appendChild(trashRow(item, reload)));
        if (!data.snapshot_on_delete) {
          const warn = el(
            "p",
            "hint trash-warn",
            "现在没开 SANDBOX_SNAPSHOT_ON_DELETE，所以这些条目只有形状、没有文件，恢复按钮是灰的。",
          );
          list.appendChild(warn);
        }
        const first = box.querySelector(".trash-acts button:not([disabled])");
        if (first) first.focus();
      } catch (err) {
        list.textContent = "";
        list.appendChild(failedBox(err));
      }
    };
    reload();
  }

  /* ------------------------------------------------------------ self-check */
  // 1.10.0: the three things that have actually gone wrong in the field are a
  // corrupt sqlite page, a full data volume, and a docker socket that stopped
  // answering. The server answers it (`GET /api/selfcheck`); this only renders
  // the answer, one row per thing, and names the failure instead of dumping a
  // stack trace in the operator's face.
  async function runSelfCheck() {
    const btn = $("btnSelfCheck");
    const box = $("selfCheckBox");
    const sum = $("selfCheckSum");
    if (!btn || !box) return;
    const was = btn.textContent;
    btn.disabled = true;
    btn.textContent = "自检中…";
    if (sum) sum.textContent = "";
    try {
      const data = await api("/api/selfcheck");
      const items = Array.isArray(data.items) ? data.items : [];
      box.textContent = "";
      // 变量叫 it，不叫 item：自检的每条是 {key,label,ok,detail,ms}，和沙箱记录
      // 是两个形状，而 tests/test_console_contract.py 会把 app.js 里所有
      // `item.<field>` 拿去 /api/sandboxes 的载荷里核对——叫 item 就会被判成
      // 「界面读了接口不发的字段」。
      items.forEach((it) => {
        const row = el("div", "sc-row" + (it.ok ? "" : " bad"));
        row.appendChild(el("span", "sc-dot"));
        row.appendChild(el("span", "sc-label", it.label || it.key || "—"));
        row.appendChild(el("span", "sc-detail", it.detail || ""));
        if (it.ms || it.ms === 0) row.appendChild(el("span", "sc-ms", it.ms + " ms"));
        box.appendChild(row);
      });
      box.hidden = !items.length;
      const bad = items.filter((it) => !it.ok);
      if (sum) {
        sum.textContent = !items.length ? "没有结果"
          : bad.length
            ? bad.length + " 项不正常：" + bad.map((it) => it.label || it.key).join("、")
            : "都正常 · " + (data.ms || 0) + " ms";
      }
      if (bad.length) toast("自检发现 " + bad.length + " 项不正常", "warn");
      else toast("自检通过", "ok");
    } catch (err) {
      box.textContent = "";
      box.hidden = true;
      if (sum) sum.textContent = "";
      toast(err.message || "自检没跑成", "err");
    } finally {
      btn.disabled = false;
      btn.textContent = was;
    }
  }

  function toggleFreeze(item, btn) {
    const frozen = item.status === "paused";
    return withBusy(btn, frozen ? "解冻中…" : "冻结中…", async () => {
      try {
        await api("/api/sandboxes/" + item.id + "/" + (frozen ? "thaw" : "freeze"), { method: "POST", json: {} });
        toast(item.name + (frozen ? " 已解冻" : " 已冻结，内存保留、CPU 归零"), "ok");
        await loadList(true);
      } catch (err) { toast(err.message, "err"); }
    });
  }

  // 1.9.85: the same errand now starts from two places -- the card's button and
  // the heads-up toast, which has no button of its own to put a spinner in. So
  // the work moved into renewCore() and the card keeps the busy state around it.
  async function renewCore(item) {
    try {
      await api("/api/sandboxes/" + item.id + "/renew", { method: "POST", json: { ttl_seconds: 3600 } });
      toast("已延长 1 小时", "ok");
      await loadList(true);
      return true;
    } catch (err) {
      toast(err.message, "err");
      return false;
    }
  }

  function renewSandbox(item, btn) {
    return withBusy(btn, "续期中…", () => renewCore(item));
  }

  function destroySandbox(item, btn) {
    return withBusy(btn, "销毁中…", async () => {
      // 1.10.0: a red button is one careless click away. Typing the name is not.
      const typed = await askText(
        "销毁 " + item.name + "：容器和两个卷都会删除，无法恢复。\n输入 " + item.name + " 确认：", "");
      if (typed === null) return;
      if (typed.trim() !== item.name) {
        toast("名字不对，没有销毁", "warn");
        return;
      }
      try {
        await api("/api/sandboxes/" + item.id, { method: "DELETE" });
        toast("已销毁", "ok");
        await loadList(true);
      } catch (err) { toast(err.message, "err"); }
    });
  }

  /* ------------------------------------------------------------ bulk */
  // 1.9.54. The card buttons all act on one sandbox, so "freeze the four boxes
  // the CI left running" was four clicks and four confirms. Picking is a plain
  // set of ids; the bar only ever offers an action that at least one picked
  // sandbox can take, and each button carries the count it would hit so the
  // operator never presses something that quietly does nothing on half of them.

  // Repaint every square from state, without touching the grid. A full
  // renderGrid() would fight the 15s poll for the user's scroll position, and it
  // would not help anyway: an unchanged card is a reused node, so its square is
  // never rebuilt (1.9.56 needed this when 勾选筛出的 ticks twelve at once).
  function paintPicks() {
    document.querySelectorAll("button.pick[data-pick]").forEach((btn) => {
      const on = !!state.picked[btn.dataset.pick];
      btn.setAttribute("aria-pressed", on ? "true" : "false");
      btn.title = on ? "取消选中" : "选中，之后可以批量续期 / 冻结 / 销毁";
    });
  }

  function pickSandbox(id, on) {
    // Keep the name with the tick: after the sandbox is gone the id is the only
    // thing left, and an id is not a name you recognise in a sentence.
    const item = on ? state.list.find((s) => s.id === id) : null;
    if (on) state.picked[id] = item ? (item.name || id) : true;
    else delete state.picked[id];
    paintPicks();
    renderBulkBar();
    renderPickShown();
  }

  // 1.9.56: id lookups go through data-pick now, so no selector escaping is left
  // to get wrong. (cssEsc() lived here for exactly one version.)
  function pickedItems() {
    const live = new Map(state.list.map((s) => [s.id, s]));
    const out = [];
    let lost = [];
    Object.keys(state.picked).forEach((id) => {
      const item = live.get(id);
      // An id that vanished between polls is not a sandbox any more: drop it
      // instead of letting the bar count a ghost. 1.9.76: say so. A count that
      // falls by one on its own reads like the panel lost something of yours.
      if (item) { out.push(item); return; }
      const label = state.picked[id];
      lost.push(label && label !== true ? label : id);
      delete state.picked[id];
    });
    if (lost.length) {
      lost = lost.filter((name, i) => lost.indexOf(name) === i).slice(0, 5);
      lost.forEach((name) => {
        if (state.pickedGone.indexOf(name) < 0) state.pickedGone.push(name);
      });
      state.pickedGone = state.pickedGone.slice(-5);
      if ($("toasts")) {
        toast(lost[0] + " 已经不在了，从勾选里去掉" +
              (lost.length > 1 ? "（还有 " + (lost.length - 1) + " 台）" : ""), "warn");
      }
    }
    return out;
  }

  function bulkApplies(kind, item) {
    if (kind === "renew") return !!item.expires_at;
    if (kind === "freeze") return item.status !== "paused";
    if (kind === "thaw") return item.status === "paused";
    return true;
  }

  // 1.9.57: using the filter as a picker (1.9.56) has one sharp edge -- the
  // picks outlive the filter. Narrow the filter afterwards and the bar still
  // says 「已选 3 台」 while one of them is nowhere on screen, and 销毁 would
  // take something you can no longer see. So the bar counts them out loud and
  // offers to drop just those; the actions keep acting on all picks (that is
  // the point of sticking), but never silently.
  function pickedAway(items) {
    const shown = new Set(shownIds());
    return items.filter((s) => !shown.has(s.id));
  }

  // 1.9.58: 40 cards later the bar is far above the fold and the selection lives
  // only on it. An IntersectionObserver says when it is out of view, so the pill
  // costs nothing while you scroll -- no scroll handler, no reflow per frame.
  let barInView = true;
  function watchBulkBar() {
    if (SHARE_MODE || !window.IntersectionObserver) return;
    const io = new IntersectionObserver((rows) => {
      barInView = rows[0].isIntersecting;
      renderPickPill();
    }, { threshold: 0 });
    io.observe($("bulkBar"));
  }

  function renderPickPill() {
    const pill = $("pickPill");
    if (!pill) return;
    const items = pickedItems();
    const n = items.length;
    pill.hidden = !n || barInView;
    if (n) pill.querySelector("b").textContent = n;
    // 1.9.75: away from the bar a bare number answers "how many" and nothing else.
    // The card you ticked was a *name*, so the pill carries one: 「已选 2 台 ·
    // build-heavy 等」. The ellipsis is only for the second one and beyond; the
    // full list lives in the tooltip, because a pill that grows with the tick is a
    // pill that eventually covers the page.
    const names = items.map((s) => s.name || s.id);
    const tail = pill.querySelector(".pick-names");
    if (tail) tail.textContent = n ? " · " + names[0] + (n > 1 ? " 等" : "") : "";
    // 1.9.59: a failure report is on the bar too, so the pill carries the same
    // news. One dot, amber, no words -- scrolling away should not feel like the
    // half-failed batch never happened.
    const bad = (state.bulkFail || []).length;
    pill.classList.toggle("has-fail", !!bad);
    const list = n ? "已选 " + n + " 台：" + names.join("、") : "";
    pill.title = (bad ? bad + " 台上次没成，" : "") +
      (list ? list + " · " : "") + "点回批量条";
    pill.setAttribute("aria-label", (list || "没有勾选") + "，回到批量条");
  }

  function pickPillGo() {
    const bar = $("bulkBar");
    if (!bar || bar.hidden) return;
    const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    bar.scrollIntoView({ block: "center", behavior: calm ? "auto" : "smooth" });
    const first = [...bar.querySelectorAll("button")].find((b) => !b.hidden && b.id !== "bulkClear");
    if (first) first.focus({ preventScroll: true });
  }

  function renderBulkBar() {
    const bar = $("bulkBar");
    if (!bar) return;
    const items = pickedItems();
    const n = items.length;
    // 1.9.61: after a batch, the tick narrows to what still needs doing -- and if
    // nothing is tickable any more but something did refuse, the bar stays so the
    // report is still reachable. A hidden bar with a live failure list is a dead end.
    // 1.9.76: a bar whose tick emptied itself because a box got deleted still has
    // something to say, so it stays until that sentence is read.
    const ghost = state.pickedGone.length;
    bar.hidden = !n && !ghost && !(state.bulkFail || []).length;
    $("bulkCount").textContent = n;
    // 「看名单」about nothing is noise; the failure button carries the bar when n is 0.
    $("bulkPeek").hidden = !n;
    // 1.9.61: with an empty tick, only the report and 取消选择 mean anything --
    // 标签/备注/销毁 on nothing would be three buttons that can only scold you.
    ["bulkLabel", "bulkNote", "bulkKill"].forEach((id) => { $(id).hidden = !n; });
    const away = pickedAway(items);
    const said = $("bulkAway");
    said.hidden = !away.length;
    said.textContent = away.length ? "· 其中 " + away.length + " 台被筛选藏住了" : "";
    // 1.9.76: ids that stopped existing while ticked. Said next to the away line,
    // because both answer the same question -- "the count changed, why?".
    const gone = $("bulkGone");
    if (gone) {
      gone.hidden = !state.pickedGone.length;
      gone.textContent = state.pickedGone.length
        ? "· " + state.pickedGone.slice(0, 2).join("、") +
          (state.pickedGone.length > 2 ? " 等 " + state.pickedGone.length + " 台" : "") +
          " 已经不在了"
        : "";
      gone.title = state.pickedGone.join("、");
    }
    const drop = $("bulkDropAway");
    drop.hidden = !away.length;
    drop.textContent = "放掉看不见的 " + away.length + " 台";
    drop.title = away.length ? away.map((s) => s.name).join("、") : "";
    // 1.9.65: with nothing ticked there is nothing to cancel, so the third button
    // says what it actually does now. Two presses (取消选择 → 清掉报告) keep the two
    // errands apart without adding a fifth button to a bar that already has five.
    const clearBtn = $("bulkClear");
    clearBtn.textContent = n ? "取消选择"
      : (state.reports || []).length ? "清掉报告" : "知道了";
    clearBtn.title = n ? "只放开勾选，上次没成的名单留着"
      : (state.reports || []).length ? "不再看这份名单" : "收起「已经不在了」这句话";
    renderPickPill();
    [["bulkRenew", "renew", "续 1h"], ["bulkFreeze", "freeze", "冻结"], ["bulkThaw", "thaw", "解冻"]].forEach(
      ([id, kind, label]) => {
        const btn = $(id);
        const hit = items.filter((s) => bulkApplies(kind, s)).length;
        // The count goes into the label, so "冻结 2" already says that two of the
        // three picked boxes are frozen and will be skipped.
        btn.textContent = n && hit !== n ? label + " " + hit : label;
        // A step that would hit nothing is not offered at all: a greyed 「冻结 0」
        // is a button that exists only to explain itself (1.9.54 probe caught it
        // on the one surviving permanent box).
        btn.hidden = !hit;
        btn.disabled = !hit;
        btn.title = hit ? "" : "选中的沙箱都不适用这一步";
      }
    );
  }

  function bulkClear() {
    // 1.9.65: this button used to do two unrelated things, and the second one ate
    // the first one's evidence. 「取消选择」 means "I am done picking" -- it says
    // nothing about wanting the failure list gone, and that list is exactly what
    // you keep while you go tick a different set. So: picks first, report only
    // when there is nothing left to un-pick (the button renames itself then).
    if (!Object.keys(state.picked).length) {
      // 1.9.76: nothing ticked, no report -- the bar is only up to explain a name
      // that went missing. One press reads it and puts the bar away.
      if (state.pickedGone.length) {
        state.pickedGone = [];
        renderBulkBar();
        renderPickPill();
        return;
      }
      if (!state.reports.length) return;
      // 1.9.66: one press takes down one entry, the newest. Press again for the one
      // before it -- the list walks back instead of vanishing in one go.
      state.reports.shift();
      syncHead();
      saveBulkReport();
      renderBulkFail();
      renderBulkBar();
      renderPickPill();
      toast(state.reports.length
        ? "收起一份，还剩 " + state.reports.length + " 份更早的"
        : "报告已收起，这份名单不留了", "ok");
      return;
    }
    state.picked = {};
    state.pickedGone = [];
    paintPicks();
    renderBulkBar();
    renderPickShown();
  }

  function bulkDropAway() {
    const away = pickedAway(pickedItems());
    away.forEach((s) => delete state.picked[s.id]);
    paintPicks();
    renderBulkBar();
    renderPickShown();
    if (away.length) toast("已放掉看不见的 " + away.length + " 台", "ok");
  }

  // 「已选 3 台」省略了是哪三台。名字是批量销毁时唯一能把人叫住的东西，所以
  // 它得能一键看全，而不是靠 hover 猜（手机上更没 hover）。
  function bulkPeek() {
    const items = pickedItems();
    if (!items.length) return toast("还没选任何一台", "warn");
    askRead(
      "已选中的 " + items.length + " 台",
      items.map((s) => s.name + "  " + s.id + "  " + (s.status || "-")).join("\n")
    );
  }

  // 1.9.55: one sequential loop, one verdict sentence, shared by every bulk
  // action. bulkRun grew a second caller the moment 标签/备注 wanted the same
  // "two went, one refused, here is its name" sentence, and two copies of that
  // sentence is how they end up disagreeing.
  async function bulkEach(items, btn, label, fn) {
    const failed = [];
    const ok = [];
    let done = 0;
    await withBusy(btn, label, async () => {
      // One at a time on purpose: the manager talks to a single docker socket,
      // and a dozen parallel calls is how you make it look hung.
      for (const item of items) {
        try {
          await fn(item);
          done += 1;
          ok.push(item);
        } catch (err) {
          failed.push({ name: item.name || item.id, id: item.id, err: err.message });
        }
      }
    });
    return { done: done, failed: failed, ok: ok };
  }

  // 1.9.61: one ending for every bulk action. Store what refused, re-read the
  // list, narrow the tick to what still needs doing, then say one sentence --
  // 「续完还是十台全勾着」means the next press repeats work already done.
  // 1.9.62: a clean, reversible batch also gets an 「撤销」 on that sentence. Half
  // a batch is not offered one: undoing the half that worked while the other half
  // refused leaves a state nobody can describe in a sentence.
  async function bulkWrap(out, verb, undoOf) {
    // 1.9.66: a failed batch is added to the shelf; a clean one only takes down the
    // entry it actually repaired. state.bulkFailVerb belongs to the shelf's head,
    // not to the batch that just ran, so it is never set by hand here.
    if (out.failed.length) pushReport(verb, out.failed);
    else settledHead(out.ok);
    renderBulkFail();
    await loadList(true);
    const kept = settlePicks();
    let undo = null;
    if (undoOf && out.ok.length && !out.failed.length) {
      state.lastUndo = undoOf(out.ok);
      undo = { label: "撤销", run: () => runUndo() };
    } else {
      state.lastUndo = null;
    }
    bulkSay(out.done, out.failed, verb, kept, undo);
  }

  // Walk the recorded "before" values back, one request at a time, the same way
  // they were written. Whatever could not be put back is named, not swallowed.
  async function runUndo() {
    const plan = state.lastUndo;
    state.lastUndo = null;
    if (!plan || !plan.rows.length) return;
    const failed = [];
    let done = 0;
    for (const row of plan.rows) {
      try {
        await plan.restore(row);
        done += 1;
      } catch (err) {
        failed.push(row.name || row.id);
      }
    }
    await loadList(true);
    // Leave the boxes you just put back ticked: that is what you want to look at.
    state.picked = {};
    state.pickedGone = [];
    const alive = new Set(state.list.map((s) => s.id));
    plan.rows.forEach((r) => { if (alive.has(r.id)) state.picked[r.id] = r.name || r.id; });
    paintPicks();
    renderBulkBar();
    renderPickShown();
    renderPickPill();
    if (!failed.length) toast("已撤回 " + done + " 台（" + plan.what + "）", "ok");
    else toast("撤回 " + done + " 台，" + failed.length + " 台没成：" + failed.join("、"), "warn");
  }

  // Keep exactly the boxes that refused and are still there; everything that
  // went through lets go. Replacing (never adding) is what makes the next press
  // mean "retry those two", not "do it all again".
  function settlePicks() {
    const rows = state.bulkFail || [];
    const alive = new Set(state.list.map((s) => s.id));
    const keep = rows.filter((r) => alive.has(r.id));
    state.picked = {};
    state.pickedGone = [];
    keep.forEach((r) => { state.picked[r.id] = r.name || r.id; });
    paintPicks();
    renderBulkBar();
    renderPickShown();
    renderPickPill();
    return keep.length;
  }

  // 1.9.59: ten names glued into one toast is a wall that vanishes in two
  // seconds. The toast now says the count and points at the button; the detail
  // waits behind it, where it can be read slowly and copied out.
  function bulkSay(done, failed, verb, kept, undo) {
    const rest = kept === undefined ? 0 : kept;
    const tail = rest ? "（还勾着的就是这 " + rest + " 台）" : "";
    if (!failed.length) {
      toast(done + " 台已" + verb + "，勾选已放开", "ok", undo || null);
    } else if (done) {
      toast(done + " 台已" + verb + "，" + failed.length + " 台没成" + tail, "warn");
    } else {
      toast(failed.length + " 台一台都没成" + tail, "err");
    }
  }

  // 1.9.63: the report of a half-failed batch lived only in memory, so the Ctrl-R
  // you press the moment something refuses ("did it really?") erased the only
  // record of which ones and why -- exactly when you need it most. sessionStorage,
  // same reasoning as the filter, plus a shelf life: a report from this morning is
  // not a task, it is archaeology.
  // 1.9.66: one slot was still one too few. You retried the two that refused and
  // they went through; then a third batch refused for its own reason, and the two
  // you never fixed were gone -- not repaired, just un-remembered. The last few
  // batches are now kept as a list, newest first, and state.bulkFail* is always its
  // head, so every caller that only ever knew about "the last batch" is unchanged.
  const REPORT_KEY = "sbx_bulk_report";
  const REPORT_TTL = 30 * 60 * 1000;
  const REPORT_KEEP = 5;

  function reportAge(at) {
    const ms = Date.now() - (Number(at) || 0);
    if (!at || ms < 60000) return "刚刚";
    if (ms < 3600000) return Math.floor(ms / 60000) + " 分钟前";
    if (ms < 86400000) return Math.floor(ms / 3600000) + " 小时前";
    return "更早";
  }

  function syncHead() {
    const head = state.reports[0] || null;
    state.bulkFail = head ? head.rows.slice() : [];
    state.bulkFailVerb = head ? head.verb : "";
    state.bulkFailAt = head ? head.at : 0;
  }

  function pushReport(verb, rows) {
    state.reports.unshift({ verb: verb, at: Date.now(), rows: rows.slice() });
    state.reports = state.reports.slice(0, REPORT_KEEP);
    syncHead();
    saveBulkReport();
  }

  // 「上次没成的那几台这次全过了」-- that entry has done its job and leaves the shelf.
  // Anything short of all of them does not: the rest are still unrepaired, and a
  // report that deletes itself while still true is worse than a stale one.
  function settledHead(ok) {
    const head = state.reports[0];
    if (!head) return false;
    const ids = head.rows.map((r) => r.id);
    const fixed = new Set(ok.map((s) => s.id));
    if (!ids.every((id) => fixed.has(id))) return false;
    state.reports.shift();
    syncHead();
    saveBulkReport();
    return true;
  }

  function saveBulkReport() {
    try {
      const keep = state.reports.filter((r) => r && r.rows && r.rows.length);
      if (!keep.length) { sessionStorage.removeItem(REPORT_KEY); return; }
      sessionStorage.setItem(REPORT_KEY, JSON.stringify({ reports: keep }));
    } catch (e) { /* private mode or full: the report just does not outlive the page */ }
  }

  function clearBulkReport() {
    try { sessionStorage.removeItem(REPORT_KEY); } catch (e) { /* nothing to clean */ }
  }

  function readBulkReport() {
    let raw = "";
    try { raw = sessionStorage.getItem(REPORT_KEY) || ""; } catch (e) { return []; }
    if (!raw) return [];
    let data = null;
    try { data = JSON.parse(raw); } catch (e) { return []; }
    // 1.9.63 wrote one report, 1.9.66 writes a short list: a tab upgraded in the
    // middle of an errand must not lose the message it was holding.
    const list = data && Array.isArray(data.reports) ? data.reports
      : (data && Array.isArray(data.rows) ? [data] : []);
    const now = Date.now();
    const out = [];
    list.forEach((rep) => {
      if (!rep || !Array.isArray(rep.rows) || !rep.rows.length) return;
      const at = Number(rep.at) || 0;
      if (!at || now - at > REPORT_TTL) return;
      // Anything that no longer looks like a row is dropped rather than rendered
      // as "undefined（undefined）" -- an old page's leftovers must not break this one.
      const rows = rep.rows
        .filter((r) => r && typeof r.id === "string" && r.id)
        .map((r) => ({ id: r.id, name: String(r.name || r.id), err: String(r.err || "") }));
      if (rows.length) out.push({ verb: String(rep.verb || "上次的操作"), at: at, rows: rows });
    });
    if (!out.length) { clearBulkReport(); return []; }
    return out.slice(0, REPORT_KEEP);
  }

  // The button only exists while there is something to show, and it says how
  // many -- so a half-failed batch can never look like a clean one.
  function renderBulkFail() {
    const btn = $("bulkFail");
    if (!btn) return;
    const rows = state.bulkFail || [];
    btn.hidden = !rows.length;
    btn.textContent = "看没成的 " + rows.length + " 台";
    btn.title = rows.length ? "上次「" + state.bulkFailVerb + "」有 " + rows.length + " 台没成" : "";
  }

  // 1.9.64: the report could only leave this page through the clipboard, and the
  // sentence this file usually travels with is "this one refuses, look for
  // yourself" -- which wants a file, not a paste. One builder feeds the dialog,
  // 复制全文 and the download, so the three can never disagree.
  function bulkFailText() {
    const head = state.reports[0];
    if (!head) return "";
    const line = (r) => r.name + "（" + r.id + "）\n    " + r.err;
    const when = (rep) => (rep.at
      ? "　跑完于 " + fullStamp(rep.at / 1000) + "（" + reportAge(rep.at) + "）"
      : "");
    let out =
      "Sandbox Console · 批量「" + head.verb + "」失败记录\n" +
      "失败：" + head.rows.length + " 台" + when(head) + "\n\n" +
      head.rows.map(line).join("\n\n");
    // 1.9.66: the older batches ride along, because the file often goes to someone
    // who is about to fix all of it, not just this evening's two.
    const older = state.reports.slice(1);
    if (older.length) {
      out += "\n\n——\n更早的批次（还没清掉）：";
      older.forEach((rep) => {
        out += "\n\n[" + rep.verb + "]" + when(rep).replace(/^　/, " ") + "\n" +
          rep.rows.map(line).join("\n\n");
      });
    }
    return out +
      "\n\n——\n成功的不在这个名单里。重试之前先看是不是同一个原因：同一台已经被别人删了、" +
      "到期了，或者容器正忙着别的任务。\n";
  }

  // sandbox-report-20261225-1423.txt
  function reportName(at) {
    const d = new Date(at || Date.now());
    const p = (n) => String(n).padStart(2, "0");
    return "sandbox-report-" + d.getFullYear() + p(d.getMonth() + 1) + p(d.getDate()) +
      "-" + p(d.getHours()) + p(d.getMinutes()) + ".txt";
  }

  // Blob + a temporary <a download>: no server round trip, no new endpoint, and
  // nothing to clean up on the host. The toast names the file, because a download
  // that lands in some folder you did not pick is easy to miss.
  function downloadText(name, text) {
    let url = "";
    try {
      url = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }));
      const a = document.createElement("a");
      a.href = url;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      toast("已存为 " + name, "ok");
      return true;
    } catch (e) {
      toast("浏览器不让下载，先「复制全文」也一样", "err");
      return false;
    } finally {
      if (url) setTimeout(() => URL.revokeObjectURL(url), 4000);
    }
  }

  function bulkFailShow() {
    const rows = state.bulkFail || [];
    if (!rows.length) return;    // 1.9.60: reading the report almost always ends in "so try those again".
    // That move lives in the report itself, so you never re-tick ten squares by
    // hand to retry the two that refused.
    const alive = new Set(state.list.map((s) => s.id));
    const back = rows.filter((r) => alive.has(r.id)).length;
    const actions = [];
    if (back) {
      actions.push({
        label: back === rows.length ? "只勾回这 " + back + " 台" : "只勾回还在的 " + back + " 台",
        run: (close) => { close(); repickFailed(); }
      });
    }
    actions.push({
      label: "存成 txt",
      run: (close) => { downloadText(reportName(state.bulkFailAt), bulkFailText()); close(); }
    });
    askRead(
      "上次「" + state.bulkFailVerb + "」有 " + rows.length + " 台没成" +
        (state.reports.length > 1 ? "（另 " + (state.reports.length - 1) + " 份更早的）" : ""),
      bulkFailText(),
      actions
    );
  }

  // Select exactly the ones that failed, so the next batch only faces them.
  // A box that left the list in the meantime (deleted, expired, renamed away)
  // cannot be ticked back -- say how many, instead of quietly dropping it.
  function repickFailed() {
    const rows = state.bulkFail || [];
    const alive = new Set(state.list.map((s) => s.id));
    const kept = rows.filter((r) => alive.has(r.id));
    const gone = rows.length - kept.length;
    state.picked = {};
    state.pickedGone = [];
    kept.forEach((r) => { state.picked[r.id] = r.name || r.id; });
    paintPicks();
    renderBulkBar();
    renderPickShown();
    renderPickPill();
    if (!kept.length) toast("这几台都已经不在列表里了", "warn");
    else if (gone) toast("勾回 " + kept.length + " 台，另 " + gone + " 台已经不在列表里", "warn");
    else toast("已勾回这 " + kept.length + " 台", "ok");
  }

  async function bulkRun(kind, btn) {
    let items = pickedItems().filter((s) => bulkApplies(kind, s));
    if (!items.length) {
      toast("先勾几台能这么做的沙箱", "warn");
      return;
    }
    const verb = { renew: "续期", freeze: "冻结", thaw: "解冻", kill: "销毁" }[kind];
    if (kind === "kill") {
      const names = items.slice(0, 5).map((s) => s.name || s.id).join("、");
      const more = items.length > 5 ? " 等 " + items.length + " 台" : "";
      // 1.9.57: the one confirm that means "gone forever" is also the one that
      // must say when part of the list is off screen.
      const away = pickedAway(items);
      const offscreen = away.length
        ? "其中 " + away.length + " 台当前筛选看不到（" +
          away.slice(0, 3).map((s) => s.name || s.id).join("、") +
          (away.length > 3 ? " 等" : "") + "）。"
        : "";
      if (!(await askConfirm("销毁 " + items.length + " 台沙箱（" + names + more + "）？" + offscreen +
                             "容器和两个卷都会删除，无法恢复。", "全部销毁"))) return;
    }
    const out = await bulkEach(items, btn, verb + "中…", async (item) => {
      const base = "/api/sandboxes/" + encodeURIComponent(item.id);
      if (kind === "kill") {
        await api(base, { method: "DELETE" });
        delete state.picked[item.id];
      } else if (kind === "renew") {
        await api(base + "/renew", { method: "POST", json: { ttl_seconds: 3600 } });
      } else {
        await api(base + "/" + (kind === "freeze" ? "freeze" : "thaw"), { method: "POST", json: {} });
      }
    });
    // 1.9.62: freeze and thaw are exact opposites, so the undo is the other verb.
    // 续期 has none -- the API only ever adds time, so there is no way back.
    await bulkWrap(out, verb, kind === "freeze" || kind === "thaw" ? (ok) => ({
      what: kind === "freeze" ? "解冻回原样" : "冻结回原样",
      rows: ok.map((s) => ({ id: s.id, name: s.name || s.id })),
      restore: (row) => api("/api/sandboxes/" + encodeURIComponent(row.id) +
        (kind === "freeze" ? "/thaw" : "/freeze"), { method: "POST", json: {} })
    }) : null);
  }

  // 1.9.55: ten boxes need the same `owner=客户A` far more often than they need
  // ten dialogs. Merge, never replace: a box may already carry `env=debug`, and
  // a bulk tagging pass that quietly wipes it is the bug people only find later.
  async function bulkLabels(btn) {
    const items = pickedItems();
    if (!items.length) {
      toast("先勾几台沙箱", "warn");
      return;
    }
    const text = await askText(
      "给这 " + items.length + " 台加标签：写成 owner=客户A, env=debug（同名的键以这次为准，其他标签保留）",
      "", true);
    if (text === null) return;
    const add = textToLabels(text);
    const keys = Object.keys(add);
    if (!keys.length) {
      toast("没有要加的标签", "warn");
      return;
    }
    const bad = keys.find((k) => !/^[A-Za-z0-9_.-]{1,32}$/.test(k));
    if (bad) {
      toast("标签名只能用字母、数字、点、横线或下划线：" + bad, "err");
      return;
    }
    const out = await bulkEach(items, btn, "加标签中…", (item) =>
      api("/api/sandboxes/" + encodeURIComponent(item.id), {
        method: "PATCH",
        json: { labels: Object.assign({}, item.labels || {}, add) }
      }));
    // The undo writes back each box's own previous map -- not "remove these keys",
    // which would also drop whatever a key overwrote on the way in.
    await bulkWrap(out, "加上标签（" + keys.join("、") + "）", (ok) => ({
      what: "标签回到操作前",
      rows: ok.map((s) => ({ id: s.id, name: s.name || s.id, was: s.labels || {} })),
      restore: (row) => api("/api/sandboxes/" + encodeURIComponent(row.id),
        { method: "PATCH", json: { labels: row.was } })
    }));
  }

  async function bulkNote(btn) {
    const items = pickedItems();
    if (!items.length) {
      toast("先勾几台沙箱", "warn");
      return;
    }
    const next = await askText("给这 " + items.length + " 台写同一句备注（留空则清空它们的备注）", "", true);
    if (next === null) return;
    if (!next) {
      const had = items.filter((s) => s.note).length;
      if (!had) {
        toast("这些沙箱本来就没有备注", "warn");
        return;
      }
      if (!(await askConfirm("这 " + had + " 台原有的备注会被清空，继续？", "清空备注"))) return;
    }
    const out = await bulkEach(items, btn, "保存中…", (item) =>
      api("/api/sandboxes/" + encodeURIComponent(item.id), { method: "PATCH", json: { note: next } }));
    await bulkWrap(out, next ? "更新备注" : "清空备注", (ok) => ({
      what: "备注回到操作前",
      rows: ok.map((s) => ({ id: s.id, name: s.name || s.id, was: s.note || "" })),
      restore: (row) => api("/api/sandboxes/" + encodeURIComponent(row.id),
        { method: "PATCH", json: { note: row.was } })
    }));
  }

  function wireBulk() {
    if (SHARE_MODE) return;
    $("bulkRenew").onclick = () => bulkRun("renew", $("bulkRenew"));
    $("bulkFreeze").onclick = () => bulkRun("freeze", $("bulkFreeze"));
    $("bulkThaw").onclick = () => bulkRun("thaw", $("bulkThaw"));
    $("bulkLabel").onclick = () => bulkLabels($("bulkLabel"));
    $("bulkNote").onclick = () => bulkNote($("bulkNote"));
    $("bulkKill").onclick = () => bulkRun("kill", $("bulkKill"));
    $("bulkPeek").onclick = () => bulkPeek();
    $("bulkFail").onclick = () => bulkFailShow();
    $("bulkDropAway").onclick = () => bulkDropAway();
    $("bulkClear").onclick = () => bulkClear();
    $("pickPill").onclick = () => pickPillGo();
  }

  /* ------------------------------------------------------------ bookkeeping */
  async function patchSandbox(item, body, okText) {
    try {
      const row = await api("/api/sandboxes/" + item.id, { method: "PATCH", json: body });
      toast(okText, "ok");
      // Show the change immediately instead of waiting for the next poll.
      const at = state.list.findIndex((s) => s.id === item.id);
      if (at >= 0) state.list[at] = Object.assign({}, state.list[at], row);
      renderGrid();
      return true;
    } catch (err) {
      toast(err.message, "err");
      return false;
    }
  }

  async function renameSandbox(item) {
    if (SHARE_MODE) return;
    const next = await askText("给 " + item.name + " 换个名字（只影响控制台显示，docker 容器名不变）", item.name);
    if (!next || next === item.name) return;
    await patchSandbox(item, { name: next }, "已改名为 " + next);
  }

  async function editNote(item) {
    if (SHARE_MODE) return;
    const next = await askText("写一句备注，留空则清除（最多 200 字）", item.note || "", true);
    if (next === null) return;
    await patchSandbox(item, { note: next }, next ? "备注已保存" : "备注已清除");
  }

  function labelsToText(labels) {
    return Object.keys(labels || {}).sort().map((k) => (labels[k] ? k + "=" + labels[k] : k)).join(", ");
  }

  function textToLabels(text) {
    const out = {};
    (text || "").split(",").forEach((part) => {
      const piece = part.trim();
      if (!piece) return;
      const eq = piece.indexOf("=");
      if (eq < 0) out[piece] = "";
      else out[piece.slice(0, eq).trim()] = piece.slice(eq + 1).trim();
    });
    return out;
  }

  async function editLabels(item) {
    if (SHARE_MODE) return;
    const next = await askText("标签写成 key=value，逗号分隔，例如 owner=客户A, env=debug（留空则全部清除）",
      labelsToText(item.labels), true);
    if (next === null) return;
    const labels = textToLabels(next);
    const keys = Object.keys(labels);
    const bad = keys.find((k) => !/^[A-Za-z0-9_.-]{1,32}$/.test(k));
    if (bad) { toast("标签名只能用字母、数字、点、横线或下划线：" + bad, "err"); return; }
    await patchSandbox(item, { labels: labels }, keys.length ? "标签已保存（" + keys.length + " 条）" : "标签已清空");
  }

  /* ------------------------------------------------------------ terminal */
  function openTerminal(item) {
    state.current = item;
    $("termTitle").textContent = item.name;
    $("termSub").textContent = SHARE_MODE ? "分享链接" : item.id;
    $("termPrompt").textContent = "sandbox:/workspace $";
    $("termOut").innerHTML = "";
    appendLine("sys", "连接到 " + item.name + "（" + item.status + "），工作目录 /workspace");
    renderTermHistory();
    open("ovTerm");
    setTimeout(() => $("termCmd").focus(), 60);
  }

  // A clickable history beats making people hammer ↑: the list shows the newest
  // 12 with the full text in the title, and picking one fills the box instead of
  // running it (half of a remembered command is usually an argument away).
  function renderTermHistory() {
    const box = $("termHist");
    const rows = state.history.slice(-12).reverse();
    box.innerHTML = "";
    $("termHistBtn").disabled = !state.history.length;
    if (!state.history.length) { box.hidden = true; return; }
    rows.forEach((line, index) => {
      const row = el("button", "term-hist-row", line);
      row.type = "button";
      row.title = line;
      if (index === 0) row.classList.add("newest");
      row.onclick = () => {
        $("termCmd").value = line;
        box.hidden = true;
        $("termCmd").focus();
      };
      box.appendChild(row);
    });
    const clear = el("button", "term-hist-row clear", "清空历史");
    clear.type = "button";
    clear.onclick = () => {
      state.history = [];
      state.histIdx = 0;
      saveCmdHistory();
      renderTermHistory();
      toast("已清空命令历史", "ok");
    };
    box.appendChild(clear);
  }

  function appendLine(kind, text) {
    const out = $("termOut");
    const line = el("div", "line " + kind, text);
    out.appendChild(line);
    out.scrollTop = out.scrollHeight;
  }

  async function runCommand(command) {
    if (!command.trim() || !state.current || state.busy) return;
    state.busy = true;
    const out = $("termOut");
    appendLine("cmd", "$ " + command);
    const pending = el("div", "line sys", "…");
    out.appendChild(pending);
    out.scrollTop = out.scrollHeight;
    state.history.push(command);
    if (state.history.length > 100) state.history = state.history.slice(-100);
    state.histIdx = state.history.length;
    saveCmdHistory();
    if (!$("termHist").hidden) renderTermHistory();
    try {
      const result = await api(execPath(state.current.id), {
        method: "POST",
        json: { command: command, timeout: 120 },
        admin: !SHARE_MODE
      });
      pending.remove();
      if (result.stdout) appendLine("out", result.stdout.replace(/\n$/, ""));
      if (result.stderr) appendLine("err", result.stderr.replace(/\n$/, ""));
      if (!result.stdout && !result.stderr) appendLine("sys", "(无输出)");
      const meta = "[exit " + result.exit_code + " · " + result.duration_ms + "ms" +
        (result.timed_out ? " · timeout" : "") + (result.truncated ? " · 输出已截断" : "") + "]";
      appendLine("sys", meta);
      if (result.cwd) $("termPrompt").textContent = "sandbox:" + result.cwd + " $";
    } catch (err) {
      pending.remove();
      appendLine("err", err.message);
    } finally {
      state.busy = false;
      $("termCmd").focus();
    }
  }

  /* ------------------------------------------------------------ ssh key */
  function sshScript(ssh, shell) {
    const key = String(ssh.private_key || "").replace(/\r/g, "").replace(/\n+$/, "");
    const file = (ssh.id || "sandbox") + ".key";
    const target = (ssh.user || "sandbox") + "@" + (ssh.host || "127.0.0.1");
    const opts = "-o StrictHostKeyChecking=no";

    if (shell === "pwsh") {
      const lines = [
        '$k = Join-Path $PWD "' + file + '"',
        "if (Test-Path $k) {",
        '    $go = (Read-Host "$k 已存在，是否替换？(y/N)") -match "^y"',
        '    if (-not $go) { Write-Host "保留原文件 $k" }',
        "} else { $go = $true }",
        "if ($go) {",
        "    $key = @'",
        key,
        "'@",
        "    [IO.File]::WriteAllText($k, $key + [char]10, (New-Object System.Text.UTF8Encoding($false)))",
        '    Write-Host "已写入 $k（LF，无 BOM）"',
        "}",
        "ssh -i $k -p " + ssh.port + " " + opts + " -o UserKnownHostsFile=NUL -o IdentitiesOnly=yes " + target,
      ];
      return lines.join("\n");
    }

    // one-liner: the key rides along as base64 so nothing needs line breaks
    if (shell === "bash1") {
      return (
        'KEY="./' + file + '"; ' +
        'if [ -e "$KEY" ]; then printf \'%s 已存在，是否替换？[y/N] \' "$KEY"; read -r ans; ' +
        'case "$ans" in y|Y|yes|YES) W=1 ;; *) W=0 ;; esac; else W=1; fi; ' +
        'if [ "$W" = 1 ]; then printf %s \'' + btoa(key) + '\' | base64 -d > "$KEY"; ' +
        'chmod 600 "$KEY"; echo "已写入 $KEY（权限 600）"; fi; ' +
        'ssh -i "$KEY" -p ' + ssh.port + " " + opts + " -o UserKnownHostsFile=/dev/null " +
        "-o IdentitiesOnly=yes " + target
      );
    }

    return [
      'KEY="./' + file + '"',
      "WRITE=1",
      'if [ -e "$KEY" ]; then',
      '  printf \'%s 已存在，是否替换？[y/N] \' "$KEY"',
      "  read -r ans",
      '  case "$ans" in y|Y|yes|YES) WRITE=1 ;; *) WRITE=0 ;; esac',
      "fi",
      'if [ "$WRITE" = 1 ]; then',
      '  cat > "$KEY" <<\'SBXEOF\'',
      key,
      "SBXEOF",
      '  chmod 600 "$KEY"',
      '  echo "已写入 $KEY（权限 600）"',
      "fi",
      'ssh -i "$KEY" -p ' + ssh.port + " " + opts + " -o UserKnownHostsFile=/dev/null " + target,
    ].join("\n");
  }

  function renderSshScript() {
    const ssh = state.ssh;
    if (!ssh) return;
    $("keyScript").value = sshScript(ssh, state.sshShell);
    $("btnShellBash").className = state.sshShell === "bash" ? "primary" : "ghost";
    $("btnShellSingle").className = state.sshShell === "bash1" ? "primary" : "ghost";
    $("btnShellPwsh").className = state.sshShell === "pwsh" ? "primary" : "ghost";
    const loopback = /^127\.|^localhost$|^0\.0\.0\.0$/.test(ssh.host || "");
    $("scriptHint").textContent = loopback
      ? "脚本里的地址是 " + (ssh.host || "127.0.0.1") + "，只在这台服务器上执行才有用；要从别的机器连，请让服务端把 SANDBOX_SSH_BIND 设成 0.0.0.0 并用公网地址。"
      : "粘贴到终端回车即可；脚本会先检查 " + ssh.id + ".key 是否存在，存在时问你换不换。";
  }

  function showSshKey(name, ssh, hint) {
    $("keyTitle").textContent = name || "";
    $("keyBody").value = (ssh && ssh.private_key) || "";
    $("keyCmd").value = (ssh && ssh.command) || "";
    $("keyHint").textContent = hint || "";
    state.ssh = ssh || null;
    renderSshScript();
    open("ovSshKey");
  }

  async function openSshKey(item) {
    try {
      const data = await api("/api/sandboxes/" + item.id + "/ssh-key");
      showSshKey(item.name, Object.assign({ id: item.id }, data),
        "私钥存在 manager 里，随时可以再复制；销毁沙箱后立刻失效。");
    } catch (err) {
      if (err.status === 404) {
        if (!(await askConfirm("这个沙箱没有存档私钥（早先版本创建的）。现在生成一把新的？旧密钥会立即失效。", "生成"))) return;
        try {
          const rotated = await api("/api/sandboxes/" + item.id + "/ssh", { method: "POST" });
          showSshKey(item.name, Object.assign({ id: item.id }, rotated),
            "已生成新密钥并存入 manager，旧密钥立即失效；下面的脚本已换成新密钥。");
          await loadList(true);
        } catch (e2) {
          toast(e2.message, "err");
        }
        return;
      }
      toast(err.message, "err");
    }
  }

  /* ------------------------------------------------------------ files */
  // 1.7.1: a real browser instead of a pile of inline-styled divs. State lives
  // in one object so sorting and filtering never need another round trip —
  // the whole listing of a directory already came back in a single call.
  const filesView = { path: "/workspace", entries: [], sort: "name", filter: "", active: -1 };

  function openFiles(item) {
    state.current = item;
    $("filesSub").textContent = item.name;
    $("lsOut").textContent = "";
    $("upPath").value = "";
    $("fileFilter").value = "";
    filesView.filter = "";
    filesView.active = -1;
    open("ovFiles");
    browse("/workspace");
  }

  function targetFor(file) {
    const base = $("upPath").value.trim();
    if (!base) return file.name;
    if (base.endsWith("/")) return base + file.name;
    return base;
  }

  async function uploadOne(file, path) {
    const buffer = await file.arrayBuffer();
    return api(filePath(state.current.id, path), {
      method: "PUT", body: buffer, admin: !SHARE_MODE
    });
  }

  async function handleFiles(files) {
    if (!files || !files.length || !state.current) return;
    const drop = $("dropZone");
    drop.querySelector("div").textContent = "上传 " + files.length + " 个文件…";
    try {
      for (const file of files) {
        await uploadOne(file, targetFor(file));
        toast(file.name + " 已上传", "ok");
      }
      browse(filesView.path);
    } catch (err) {
      toast(err.message, "err");
    } finally {
      drop.querySelector("div").innerHTML = "<b>点击或拖拽文件到这里</b>";
    }
  }

  /** 带鉴权地把一个归档/CSV 拉下来存成文件。api() 的 raw 模式给的是 Response。 */
  async function downloadArchive(path, name) {
    try {
      const res = await api(path, { raw: true, admin: !SHARE_MODE });
      const blob = await res.blob();
      const a = el("a");
      a.href = URL.createObjectURL(blob);
      a.download = name || "download";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
      toast("已下载 " + a.download, "ok");
    } catch (err) { toast(err.message, "err"); }
  }

  async function downloadRemote(path) {
    const target = (path || $("dlPath").value.trim() || $("upPath").value.trim());
    if (!target) { toast("先填一个路径", "err"); return; }
    $("dlPath").value = target;
    try {
      const res = await api(filePath(state.current.id, target), { raw: true, admin: !SHARE_MODE });
      const blob = await res.blob();
      const a = el("a");
      a.href = URL.createObjectURL(blob);
      a.download = target.split("/").pop() || "download";
      a.click();
      toast("已下载 " + a.download, "ok");
    } catch (err) { toast(err.message, "err"); }
  }

  async function removeEntry(path, type) {
    if (!state.current) return;
    if (!(await askConfirm("删除 " + path + (type === "dir" ? "（整个目录）" : "") + "？不可恢复", "删除"))) return;
    try {
      await api(filePath(state.current.id, path), { method: "DELETE", admin: true });
      toast("已删除 " + path, "ok");
      browse(filesView.path);
    } catch (err) { toast(err.message, "err"); }
  }

  async function renameEntry(path) {
    if (!state.current) return;
    const to = await askText("新路径（可只写新文件名）", path);
    if (!to || to === path) return;
    try {
      await api(filesBase(state.current.id) + "/rename",
        { method: "POST", json: { path, to }, admin: true });
      toast("已改名", "ok");
      browse(filesView.path);
    } catch (err) { toast(err.message, "err"); }
  }

  async function makeFolder() {
    if (!state.current) return;
    const name = await askText("新文件夹名（在当前目录下）", "");
    if (!name) return;
    try {
      await api(filesBase(state.current.id) + "/mkdir",
        { method: "POST", json: { path: joinPath(filesView.path, name) }, admin: true });
      toast("已创建 " + name, "ok");
      browse(filesView.path);
    } catch (err) { toast(err.message, "err"); }
  }

  function joinPath(base, name) {
    if (!base) return "/" + name;
    return (base.endsWith("/") ? base : base + "/") + name;
  }

  function parentPath(path) {
    const trimmed = String(path || "/").replace(/\/+$/, "");
    if (!trimmed) return "/";
    const cut = trimmed.replace(/\/[^/]*$/, "");
    return cut || "/";
  }

  // Short, sortable age: "刚刚 / 12 分钟前 / 3 小时前 / 2 天前 / 2026-05-01".
  function fmtAge(seconds) {
    if (!seconds) return "—";
    const delta = Math.max(0, Math.floor(Date.now() / 1000) - Number(seconds));
    if (delta < 90) return "刚刚";
    if (delta < 3600) return Math.round(delta / 60) + " 分钟前";
    if (delta < 86400) return Math.round(delta / 3600) + " 小时前";
    if (delta < 86400 * 30) return Math.round(delta / 86400) + " 天前";
    const d = new Date(Number(seconds) * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
  }

  function fileIcon(row) {
    if (row.type === "dir") return "▸";
    if (row.type === "link") return "↗";
    const name = (row.name || "").toLowerCase();
    if (/\.(png|jpe?g|gif|webp|svg|bmp|ico)$/.test(name)) return "▣";
    if (/\.(py|js|ts|go|rs|java|c|h|cpp|rb|php|sh|css|html)$/.test(name)) return "‹›";
    if (/\.(json|ya?ml|toml|ini|conf|env)$/.test(name)) return "≡";
    if (/\.(md|txt|log|csv)$/.test(name)) return "¶";
    if (/\.(zip|tar|gz|xz|7z|whl)$/.test(name)) return "▤";
    return "·";
  }

  function fileRows() {
    // Filter first, then sort: sorting an already filtered array keeps the
    // comparator off every keystroke's full set in the common 20-row case.
    const needle = filesView.filter.trim().toLowerCase();
    let rows = filesView.entries.filter((row) => !needle || row.name.toLowerCase().includes(needle));
    const dirs = (row) => (row.type === "dir" ? 0 : 1);  // directories always float up
    const byName = (a, b) => a.name.localeCompare(b.name, "zh-Hans-CN", { numeric: true });
    rows.sort((a, b) => {
      const d = dirs(a) - dirs(b);
      if (d) return d;
      if (filesView.sort === "size") return (b.bytes || 0) - (a.bytes || 0) || byName(a, b);
      if (filesView.sort === "mtime") return (b.mtime || 0) - (a.mtime || 0) || byName(a, b);
      return byName(a, b);
    });
    return rows;
  }

  function renderCrumbs(path) {
    const nav = $("crumbs");
    nav.textContent = "";
    const parts = String(path || "/").split("/").filter(Boolean);
    const root = el("button", "crumb", path && !path.startsWith("/workspace") && !path.startsWith("/home/sandbox") ? "/" : "/workspace");
    root.onclick = () => browse("/workspace");
    nav.appendChild(root);
    if (path && path.startsWith("/home/sandbox")) {
      const home = el("button", "crumb", "/home/sandbox");
      home.onclick = () => browse("/home/sandbox");
      nav.appendChild(el("span", "crumb-sep", "/"));
      nav.appendChild(home);
    }
    let walk = path && path.startsWith("/home/sandbox") ? "/home/sandbox" : "/workspace";
    const rest = path && path.startsWith("/home/sandbox")
      ? String(path).slice("/home/sandbox".length).split("/").filter(Boolean)
      : (String(path || "").startsWith("/workspace") ? String(path).slice("/workspace".length).split("/").filter(Boolean) : []);
    rest.forEach((part, index) => {
      walk = walk + "/" + part;
      const target = walk;
      nav.appendChild(el("span", "crumb-sep", "/"));
      const chip = el("button", "crumb", part);
      if (index === rest.length - 1) chip.classList.add("on");
      chip.onclick = () => browse(target);
      nav.appendChild(chip);
    });
  }

  function renderFiles() {
    const body = $("fileRows");
    const wrap = $("fileTableWrap");
    body.textContent = "";
    const rows = fileRows();
    $("fileCount").textContent = filesView.entries.length
      ? "（" + filesView.entries.length + " 项" + (rows.length !== filesView.entries.length ? "，匹配 " + rows.length : "") + "）"
      : "";
    wrap.classList.toggle("empty", !rows.length);

    if (!rows.length) {
      const tr = el("tr");
      const td = el("td", "ftable-empty");
      td.colSpan = 4;
      td.appendChild(filesView.entries.length
        ? emptyBox("没有匹配「" + filesView.filter + "」的条目", "清掉上面的筛选，或换个关键词")
        : emptyBox("空目录", "往里放点东西，它会出现在这里"));
      tr.appendChild(td);
      body.appendChild(tr);
      return;
    }

    rows.forEach((row, index) => {
      const tr = el("tr", "ftrow");
      if (index === filesView.active) tr.classList.add("on");
      tr.tabIndex = 0;

      const icon = el("td", "ficon", fileIcon(row));
      tr.appendChild(icon);

      const name = el("td", "fname", row.name + (row.type === "dir" ? "/" : ""));
      tr.appendChild(name);

      tr.appendChild(el("td", "fsize", row.type === "dir" ? "—" : fmtBytes(row.bytes || 0)));
      tr.appendChild(el("td", "fwhen", fmtAge(row.mtime)));

      const act = el("td", "fact");
      if (row.type !== "dir") {
        const get = el("button", "ghost", "下载");
        get.onclick = (ev) => { ev.stopPropagation(); downloadRemote(joinPath(filesView.path, row.name)); };
        act.appendChild(get);
      }
      if (!SHARE_MODE) {
        const ren = el("button", "ghost f-ren", "改名");
        ren.onclick = (ev) => { ev.stopPropagation(); renameEntry(joinPath(filesView.path, row.name)); };
        const del = el("button", "ghost danger-text", "删除");
        del.onclick = (ev) => { ev.stopPropagation(); removeEntry(joinPath(filesView.path, row.name), row.type); };
        act.appendChild(ren);
        act.appendChild(del);
      }
      tr.appendChild(act);

      const open = () => {
        const full = joinPath(filesView.path, row.name);
        if (row.type === "dir") browse(full);
        else downloadRemote(full);
      };
      tr.onclick = open;
      tr.onkeydown = (ev) => {
        if (ev.key === "Enter") { ev.preventDefault(); open(); }
        else if (ev.key === "ArrowDown") { ev.preventDefault(); focusFile(index + 1); }
        else if (ev.key === "ArrowUp") { ev.preventDefault(); focusFile(index - 1); }
        else if (ev.key === "Backspace") { ev.preventDefault(); browse(parentPath(filesView.path)); }
      };
      body.appendChild(tr);
    });
  }

  function focusFile(index) {
    const rows = Array.from($("fileRows").querySelectorAll("tr.ftrow"));
    if (!rows.length) return;
    const clamped = Math.max(0, Math.min(rows.length - 1, index));
    filesView.active = clamped;
    rows.forEach((row, i) => row.classList.toggle("on", i === clamped));
    rows[clamped].focus();
  }

  async function browse(path) {
    if (!state.current) return;
    const body = $("fileRows");
    body.textContent = "";
    const loading = el("tr");
    const cell = el("td", "ftable-empty", "读取中…");
    cell.colSpan = 4;
    loading.appendChild(cell);
    body.appendChild(loading);
    try {
      const res = await api(filePath(state.current.id, path) + "&list=true", { admin: !SHARE_MODE });
      $("lsOut").textContent = JSON.stringify(res);
      filesView.path = res.path || path;
      filesView.entries = res.items || [];
      filesView.active = -1;
      $("lsPath").value = filesView.path;
      renderCrumbs(filesView.path);
      renderFiles();
    } catch (err) {
      filesView.entries = [];
      body.textContent = "";
      const tr = el("tr");
      const td = el("td", "ftable-empty");
      td.colSpan = 4;
      td.appendChild(emptyBox("没取到数据：" + err.message,
                              "点「刷新」重试，或用上面的路径框换一个目录", "err"));
      tr.appendChild(td);
      body.appendChild(tr);
      $("fileCount").textContent = "";
    }
  }

  function gotoPath() {
    if (!state.current) return;
    browse($("lsPath").value.trim() || "/workspace");
  }

  function listWorkspace() {
    if (!state.current) return;
    browse(filesView.path);
  }

  /* ------------------------------------------------------------ share */
  // 1.7.0: one sandbox can hold several links. The token is stored hashed, so
  // this panel shows *which* links exist and lets you kill one; the full URL
  // only ever appears in #shareUrl right after minting it.
  const SHARE_STATE = {
    active: { text: "有效", cls: "done" },
    expired: { text: "已过期", cls: "queued" },
    revoked: { text: "已撤销", cls: "failed" },
  };

  function stamp(seconds) {
    if (!seconds) return "—";
    const d = new Date(seconds * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    const time = pad(d.getHours()) + ":" + pad(d.getMinutes());
    const day = pad(d.getMonth() + 1) + "-" + pad(d.getDate());
    // A 390px phone cannot hold "2026-12-24 08:36" five times over; the year is
    // the part nobody re-reads when deciding whether to revoke.
    if (window.matchMedia && window.matchMedia("(max-width: 720px)").matches) {
      return day + " " + time;
    }
    return d.getFullYear() + "-" + day + " " + time;
  }

  function openShare(item) {
    state.current = item;
    $("shareSub").textContent = item.name;
    $("shareUrl").value = "";
    $("shareLabel").value = "";
    open("ovShare");
    loadShares();
  }

  function shareRow(link) {
    const tr = el("tr");
    const badge = SHARE_STATE[link.state] || SHARE_STATE.active;
    if (link.state !== "active") tr.className = "dead";
    tr.appendChild(el("td", "", link.label || (link.state === "active" ? "（没写备注）" : "—")));
    const scope = el("td", "name", link.scope === "read" ? "read" : "exec");
    tr.appendChild(scope);
    tr.appendChild(el("td", "when", link.created_at ? stamp(link.created_at) : "—"));
    tr.appendChild(el("td", "when", link.expires_at ? stamp(link.expires_at) : "不过期"));
    const cell = el("td");
    cell.appendChild(el("span", "state-tag " + badge.cls, badge.text));
    tr.appendChild(cell);
    const act = el("td");
    if (link.state === "active") {
      const kill = el("button", "ghost", "撤销");
      kill.onclick = () => revokeShareLink(link);
      act.appendChild(kill);
    }
    tr.appendChild(act);
    return tr;
  }

  async function loadShares() {
    const table = $("shareTable");
    const body = table.querySelector("tbody");
    body.textContent = "";
    try {
      const payload = await api("/api/sandboxes/" + state.current.id + "/shares");
      const items = payload.items || [];
      $("shareCount").textContent = items.length
        ? "（" + payload.active + " 条有效 / 共 " + items.length + " 条）"
        : "";
      if (!items.length) {
        const row = el("tr");
        const cell = el("td", "hint", "还没有发过链接");
        cell.colSpan = 6;
        row.appendChild(cell);
        body.appendChild(row);
        return;
      }
      items.forEach((link) => body.appendChild(shareRow(link)));
    } catch (err) {
      body.textContent = "";
      const row = el("tr");
      const cell = el("td", "hint", err.message);
      cell.colSpan = 6;
      row.appendChild(cell);
      body.appendChild(row);
    }
  }

  async function generateShare() {
    const btn = $("btnShare");
    btn.disabled = true;
    try {
      const scope = $("shareScope").value;
      const ttl = $("shareTtl").value;
      const label = $("shareLabel").value.trim();
      const query = "?ttl_seconds=" + encodeURIComponent(ttl) +
        "&scope=" + encodeURIComponent(scope) +
        (label ? "&label=" + encodeURIComponent(label) : "");
      const result = await api("/api/sandboxes/" + state.current.id + "/share" + query, { method: "POST" });
      $("shareUrl").value = result.url;
      $("shareLabel").value = "";
      toast("链接已生成，关掉弹窗就取不回来了", "ok");
      await loadShares();
      await loadList(true);
    } catch (err) { toast(err.message, "err"); }
    finally { btn.disabled = false; }
  }

  async function revokeShareLink(link) {
    const ok = await askConfirm(
      "撤销这条链接？备注：" + (link.label || "（没写备注）") + "，范围 " + link.scope +
        (link.expires_at ? "，原本 " + stamp(link.expires_at) + " 到期" : "，原本不过期") +
        "。撤销后拿到它的人立刻失效，其他链接照常可用。",
      "撤销这一条"
    );
    if (!ok) return;
    try {
      await api("/api/sandboxes/" + state.current.id + "/shares/" + link.id, { method: "DELETE" });
      toast("已撤销这一条", "ok");
      await loadShares();
      await loadList(true);
    } catch (err) { toast(err.message, "err"); }
  }

  async function revokeShare() {
    const ok = await askConfirm(
      "这个沙箱发出的每一条链接都会立刻失效，包括 1.7.0 之前的旧链接。只想停掉一条就点那一行的「撤销」。",
      "全部撤销"
    );
    if (!ok) return;
    try {
      await api("/api/sandboxes/" + state.current.id + "/share", { method: "DELETE" });
      $("shareUrl").value = "";
      toast("全部链接已失效", "ok");
      await loadShares();
      await loadList(true);
    } catch (err) { toast(err.message, "err"); }
  }

  /* ------------------------------------------------------------ logs */
  async function loadLogs() {
    const out = $("logOut");
    out.classList.remove("err");
    out.textContent = "读取中…";
    const needle = ($("logGrep").value || "").trim();
    try {
      // Filtering server-side keeps the whole 2000-line ring searchable, not
      // just whatever the browser happened to receive.
      const qs = "/api/logs?lines=300" + (needle ? "&grep=" + encodeURIComponent(needle) : "");
      const result = await api(qs);
      out.textContent = result.text || (needle ? "没有包含「" + needle + "」的日志" : "(暂无日志)");
      $("logSub").textContent = (needle ? "匹配 " + (result.count || 0) + " 行" : "最近 " + (result.count || 0) + " 行");
      out.scrollTop = out.scrollHeight;
    } catch (err) {
      out.classList.add("err");
      out.textContent = "读取日志失败：" + err.message;
    }
  }

  // 1.9.53: this used to return nothing, so every caller said 已复制 whether or
  // not the clipboard took it. On a plain-http LAN address the Clipboard API is
  // refused outright, and the console then told the operator to go ahead and
  // paste -- with an empty clipboard. Now it answers, and `copyAndSay()` is the
  // only thing that speaks.
  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (e) {
      // The old fallback: a hidden textarea, selected and copied by command.
      // `execCommand` reports its verdict, which is the only signal left here.
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      let took = false;
      try {
        took = document.execCommand("copy") !== false;
      } catch (e2) {
        took = false;
      }
      area.remove();
      return took;
    }
  }

  // One place decides what a copy says. `said` is the success sentence, because
  // each caller knows what it just handed over ("已复制 42 行"); the failure
  // sentence is the same everywhere and says what to do instead.
  async function copyAndSay(text, said) {
    if (await copyText(text)) {
      toast(said, "ok");
      return true;
    }
    toast("复制没成功，请手动选中再复制", "err");
    return false;
  }

  /* ------------------------------------------------------------ theme */
  // Three states, not two: "follow the system" is what people expect and it is
  // the only mode that keeps working at sunset. The choice lives in localStorage
  // and is also applied by the inline script in index.html before first paint.
  const THEME_MODES = ["auto", "dark", "light"];
  const THEME_LABEL = { auto: "跟随系统", dark: "暗色", light: "亮色" };

  function themeMode() {
    return document.documentElement.getAttribute("data-theme-mode") || "auto";
  }

  function resolveTheme(mode) {
    if (mode === "dark" || mode === "light") return mode;
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  }

  function applyTheme(mode, persist) {
    const resolved = resolveTheme(mode);
    const root = document.documentElement;
    root.setAttribute("data-theme", resolved);
    root.setAttribute("data-theme-mode", mode);
    const icon = $("themeIcon");
    if (icon) icon.textContent = mode === "auto" ? "◐" : mode === "light" ? "☀" : "☾";
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", resolved === "light" ? "#f5f8fc" : "#080b10");
    if (persist) { try { localStorage.setItem("sbx_theme", mode); } catch (e) { /* private mode */ } }
    if (state.sparksDrawn) drawAllSparks();
  }

  function cycleTheme() {
    const next = THEME_MODES[(THEME_MODES.indexOf(themeMode()) + 1) % THEME_MODES.length];
    applyTheme(next, true);
    toast("主题：" + THEME_LABEL[next], "ok");
  }

  /* -------------------------------------------------- look: accent + density */
  // 1.10.0: two knobs, no settings page. Both are already on <html> before first
  // paint (the inline script in index.html), so a reload never flashes cyan and
  // airy spacing before applying the operator's choice.
  const ACCENTS = ["cyan", "blue", "violet"];
  const ACCENT_LABEL = { cyan: "青", blue: "蓝", violet: "紫" };
  const ACCENT_ICON = { cyan: "◈", blue: "◆", violet: "◇" };

  function accentNow() {
    return document.documentElement.getAttribute("data-accent") || "cyan";
  }

  function applyAccent(name, persist) {
    const safe = ACCENTS.indexOf(name) >= 0 ? name : "cyan";
    document.documentElement.setAttribute("data-accent", safe);
    const icon = $("accentIcon");
    if (icon) icon.textContent = ACCENT_ICON[safe];
    if (persist) { try { localStorage.setItem("sbx_accent", safe); } catch (e) { /* private mode */ } }
    // The sparklines read their colours from the CSS variables, so a new accent
    // has to re-draw them or the curves stay the old colour until the next tick.
    if (state.sparksDrawn) drawAllSparks();
  }

  function cycleAccent() {
    const next = ACCENTS[(ACCENTS.indexOf(accentNow()) + 1) % ACCENTS.length];
    applyAccent(next, true);
    toast("强调色：" + ACCENT_LABEL[next], "ok");
  }

  const DENSITIES = ["comfortable", "dense"];
  const DENSITY_LABEL = { comfortable: "舒适", dense: "紧凑" };
  const DENSITY_ICON = { comfortable: "▤", dense: "▦" };

  function densityNow() {
    return document.documentElement.getAttribute("data-density") || "comfortable";
  }

  function applyDensity(name, persist) {
    const safe = DENSITIES.indexOf(name) >= 0 ? name : "comfortable";
    document.documentElement.setAttribute("data-density", safe);
    const icon = $("densityIcon");
    if (icon) icon.textContent = DENSITY_ICON[safe];
    if (persist) { try { localStorage.setItem("sbx_density", safe); } catch (e) { /* private mode */ } }
  }

  function cycleDensity() {
    const next = DENSITIES[(DENSITIES.indexOf(densityNow()) + 1) % DENSITIES.length];
    applyDensity(next, true);
    toast("列表密度：" + DENSITY_LABEL[next], "ok");
  }

  /* ------------------------------------------------------------ sparklines */
  // Hand-drawn, because a chart library for three 46px curves would cost more
  // than the whole console. Colours are read from the CSS variables, so the
  // lines follow the theme without a second palette to maintain.
  const spark = { points: [], timer: null };

  function cssColor(name, fallback) {
    const value = getComputedStyle(document.documentElement).getPropertyValue(name);
    return (value || "").trim() || fallback;
  }

  function drawSpark(canvas, values, options) {
    if (!canvas) return;
    const opts = options || {};
    const dpr = window.devicePixelRatio || 1;
    const width = Math.max(60, canvas.clientWidth || 240);
    const height = 46;
    if (canvas.width !== Math.round(width * dpr) || canvas.height !== Math.round(height * dpr)) {
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    const series = values.filter((v) => typeof v === "number" && isFinite(v));
    const stroke = cssColor(opts.colorVar || "--cyan", "#22d3ee");
    if (series.length < 2) {
      // One point is not a trend; show the floor so "no history yet" reads as
      // empty rather than as a dramatic drop to zero.
      ctx.strokeStyle = cssColor("--line-strong", "rgba(128,150,170,0.3)");
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(0, height - 1.5);
      ctx.lineTo(width, height - 1.5);
      ctx.stroke();
      return;
    }
    const max = opts.max !== undefined ? opts.max : Math.max.apply(null, series);
    const min = opts.min !== undefined ? opts.min : Math.min.apply(null, series);
    const span = max - min || 1;
    const stepX = width / (series.length - 1);
    const yOf = (v) => height - 3 - ((v - min) / span) * (height - 8);

    const gradient = ctx.createLinearGradient(0, 0, 0, height);
    gradient.addColorStop(0, stroke + (document.documentElement.getAttribute("data-theme") === "light" ? "38" : "4d"));
    gradient.addColorStop(1, stroke + "00");
    ctx.beginPath();
    series.forEach((v, i) => { const x = i * stepX; const y = yOf(v); if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y); });
    ctx.lineTo(width, height);
    ctx.lineTo(0, height);
    ctx.closePath();
    ctx.fillStyle = gradient;
    ctx.fill();

    ctx.beginPath();
    series.forEach((v, i) => { const x = i * stepX; const y = yOf(v); if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y); });
    ctx.strokeStyle = stroke;
    ctx.lineWidth = 1.6;
    ctx.lineJoin = "round";
    ctx.stroke();

    const lastX = (series.length - 1) * stepX;
    const lastY = yOf(series[series.length - 1]);
    ctx.beginPath();
    ctx.arc(lastX, lastY, 2.4, 0, Math.PI * 2);
    ctx.fillStyle = stroke;
    ctx.fill();
  }

  function drawAllSparks() {
    const items = spark.points;
    if (!items.length) return;
    const running = items.map((p) => p.running);
    const jobs = items.map((p) => (p.jobs_queued || 0) + (p.jobs_running || 0));
    const disk = items.map((p) => p.data_used_percent);
    drawSpark($("sparkRun"), running, { min: 0, colorVar: "--cyan" });
    drawSpark($("sparkJobs"), jobs, { min: 0, colorVar: "--violet" });
    drawSpark($("sparkDisk"), disk, { min: 0, max: 100, colorVar: "--amber" });
    // Canvas is opaque to screen readers; the label carries the same numbers.
    const label = (id, text) => {
      const node = $(id);
      if (node) node.setAttribute("aria-label", text);
    };
    label("sparkRun", "最近运行中沙箱数量 " + (running[running.length - 1] == null ? "未知" : running[running.length - 1]));
    label("sparkJobs", "最近后台任务数 " + jobs[jobs.length - 1]);
    const lastDisk = disk.filter((v) => typeof v === "number").pop();
    label("sparkDisk", "数据盘占用 " + (lastDisk == null ? "未知" : lastDisk + "%"));
    state.sparksDrawn = true;
  }

  function debounce(fn, wait) {
    let handle = null;
    return function () {
      const args = arguments;
      if (handle) clearTimeout(handle);
      handle = setTimeout(() => { handle = null; fn.apply(null, args); }, wait);
    };
  }

  async function loadHistory() {
    if (SHARE_MODE) return;
    try {
      const res = await api("/api/metrics/history?points=90", { etag: true });
      // 304: same samples as last poll, the canvas already shows them.
      if (res === NOT_MODIFIED) return;
      if (res && res.enabled === false) {
        // Sampling turned off server-side (SANDBOX_HISTORY_INTERVAL=0): three
        // permanently flat lines would be a lie, so the strip goes away.
        spark.points = [];
        $("trend").hidden = true;
        return;
      }
      const items = (res.items || []).filter((p) => p && typeof p.t === "number");
      spark.points = items;
      if (!items.length) {
        $("trend").hidden = true;
        return;
      }
      const last = items[items.length - 1];
      const span = Math.max(1, Math.round((last.t - items[0].t) / 60));
      $("trend").hidden = !state.list.length;
      $("sparkRunVal").textContent = (last.running == null ? "—" : last.running) + " 个";
      $("sparkJobVal").textContent = ((last.jobs_queued || 0) + (last.jobs_running || 0)) + " 个";
      $("sparkDiskVal").textContent = last.data_used_percent == null ? "—" : last.data_used_percent + "%";
      $("sparkRun").title = "最近 " + span + " 分钟 · 每 " + res.interval + " 秒采样";
      $("sparkJobs").title = "排队 + 运行中的后台任务";
      $("sparkDisk").title = "SANDBOX_SNAPSHOT_DIR 所在文件系统占用";
      drawAllSparks();
    } catch (err) {
      // A decorative chart never deserves an error toast.
      $("trend").hidden = true;
    }
  }

  window.addEventListener("resize", debounce(() => {
    if (state.sparksDrawn && spark.points.length) drawAllSparks();
  }, 160));

  /* ------------------------------------------------------------ command palette */
  const palette = { items: [], index: 0 };

  function paletteCommands() {
    // 文件 is the one sandbox command a share link keeps, and its entry is built
    // from /api/share/<token>: a missing name would print "文件 · undefined".
    const boxLabel = (item) => item.name || item.id || "沙箱";
    const cmds = [
      { label: "新建沙箱", kind: "act", hint: "n", admin: true, aliases: ["create", "new"], run: () => $("btnNew").click() },
      { label: "刷新沙箱列表", kind: "act", hint: "r", aliases: ["refresh", "reload"], run: () => loadList() },
      { label: "搜索沙箱", kind: "act", hint: "f", aliases: ["filter", "find", "搜索", "筛选"], run: () => {
        const box = $("filterInput");
        if (box && box.offsetParent !== null) { box.focus(); box.select(); }
      } },
      { label: "关闭当前面板", kind: "act", hint: "Esc", aliases: ["close", "dismiss", "关闭"], run: () => closeTopOverlay() },
      { label: "查看后台任务", kind: "view", hint: "j", admin: true, aliases: ["jobs", "queue"], run: () => $("btnJobs").click() },
      { label: "打开资源监控", kind: "view", admin: true, aliases: ["stats", "cpu", "监控"], run: () => $("btnStats").click() },
      { label: "管理 API Key", kind: "view", admin: true, aliases: ["keys", "密钥"], run: () => $("btnKeys").click() },
      { label: "维护：磁盘 / 清理 / compose", kind: "view", admin: true, aliases: ["maintenance", "prune"], run: () => $("btnMaint").click() },
      { label: "终端录像", kind: "view", admin: true, aliases: ["recordings", "cast"], run: () => $("btnRec").click() },
      { label: "检查更新", kind: "view", admin: true, aliases: ["update", "upgrade"], run: () => $("btnUpdate").click() },
      { label: "查看运行日志", kind: "view", admin: true, aliases: ["logs"], run: () => $("btnLogs").click() },
      { label: "审计：谁调了什么", kind: "view", hint: "u", admin: true, aliases: ["audit", "审计", "trail"], run: () => $("btnAudit").click() },
      { label: "用量：每个 key 调了多少", kind: "view", hint: "y", admin: true, aliases: ["usage", "用量", "quota", "计费"], run: () => { $("btnAudit").click(); setTimeout(() => setAuditMode("usage"), 0); } },
      { label: "切换主题（暗 / 亮 / 自动）", kind: "act", hint: "t", aliases: ["theme", "dark", "light"], run: () => cycleTheme() },
      { label: "键盘快捷键帮助", kind: "help", hint: "?", aliases: ["help", "keys"], run: () => open("ovHelp") },
    ];
    state.list.forEach((item) => {
      cmds.push({
        label: "终端 · " + item.name,
        kind: "sandbox",
        admin: true,
        aliases: [item.id, "tty", "terminal"],
        run: () => openTty(item),
      });
      cmds.push({
        label: "快照 · " + item.name,
        kind: "sandbox",
        admin: true,
        aliases: [item.id, "snapshot"],
        run: () => openSnaps(item),
      });
      cmds.push({
        label: "文件 · " + boxLabel(item),
        kind: "sandbox",
        aliases: [item.id, "files"],
        run: () => openFiles(item),
      });
      if (!SHARE_MODE) {
        cmds.push({
          label: "按建议重建 · " + item.name,
          kind: "sandbox",
          aliases: [item.id, "profile", "建议", "sizing"],
          run: () => rebuildFromProfile(item),
        });
      }
    });
    // A read-only share link keeps files, refresh, theme and help; everything
    // else either 403s or opens a panel whose buttons are already hidden.
    return SHARE_MODE ? cmds.filter((cmd) => !cmd.admin) : cmds;
  }

  // Substring hits outrank subsequence hits; a subsequence hit is scored by how
  // tight the gaps are, so "sbxsnap" still finds "快照 · sbx-…".
  function fuzzyScore(needle, haystack) {
    if (!needle) return 1;
    const n = needle.toLowerCase();
    const h = String(haystack || "").toLowerCase();
    const direct = h.indexOf(n);
    if (direct >= 0) return 1000 - Math.min(200, direct);
    let score = 0;
    let at = 0;
    let streak = 0;
    for (let i = 0; i < n.length; i++) {
      const found = h.indexOf(n.charAt(i), at);
      if (found < 0) return 0;
      streak = found === at ? streak + 1 : 0;
      score += 8 + streak * 5 - Math.min(6, found - at);
      at = found + 1;
    }
    return Math.max(1, score);
  }

  // 1.9.79: a sandbox row used to answer only *where* the card is. 「剩 1h 06m」
  // beside the name answers whether walking over is worth it, and 「已到期」
  // answers a question the flash ring cannot. Same words as the card's own
  // clock (fmtDuration / 永久), so the row and the card never disagree.
  function leftText(expires) {
    if (!expires) return "永久";
    const left = Math.floor((new Date(expires).getTime() - Date.now()) / 1000);
    if (!Number.isFinite(left)) return "永久";
    if (left <= 0) return "已到期";
    return "剩 " + fmtDuration(left);
  }

  // 1.9.80: 1.9.79 shipped this text frozen at render time and called that a
  // trade-off. It was not one: tick() already runs every second for the cards'
  // clocks, so a row showing 「剩 59m」 while the card behind it counts down is
  // two answers to one question. It also shipped a second word for the same
  // state -- 已过期 in the row, 已到期 on the clock -- so the row now reads
  // exactly what the clock reads. Writes only on a change: nine rows, no cost.
  function paintLeft(node) {
    const text = leftText(node.dataset.expires || "");
    if (node.textContent !== text) node.textContent = text;
    node.classList.toggle("expired", text === "已到期");
  }

  // 1.9.78: the palette could only find *commands*. `/` then typing a sandbox
  // name was the most natural thing to try -- 「box-07 在哪一屏」 -- and it came
  // back with 「没有匹配的命令」. The list is already in memory, so the boxes are
  // entries now: kind `sbox`, the id on the right, and Enter scrolls that card
  // into view instead of opening anything (a palette that can start a terminal
  // by accident is a palette you learn not to use).
  function paletteBoxes() {
    if (SHARE_MODE) return [];
    return (state.list || []).map((item) => ({
      label: item.name || item.id,
      kind: "sbox",
      hint: item.id,
      expires: item.expires_at || "",
      aliases: [item.id, item.note || ""].concat(Object.keys(item.labels || {})),
      item: item,
      run: () => revealCard(item),
    }));
  }

  // Scroll the card into view and let it say "this one" for a moment. No request,
  // no state change -- except the one case below, where the card is not on
  // screen *because of the filter you left on*.
  function revealCard(item) {
    const find = () => {
      const all = document.querySelectorAll("button.pick[data-pick]");
      for (let i = 0; i < all.length; i++) {
        if (all[i].dataset.pick === item.id) return all[i].closest(".card");
      }
      return null;
    };
    let node = find();
    if (!node) {
      const still = (state.list || []).some((s) => s.id === item.id);
      if (!still) {
        toast((item.name || item.id) + " 已经不在列表里了", "warn");
        return;
      }
      // Filtered away: the palette promised to show you where it is, so take the
      // filter off rather than answering "not here" about a sandbox that is here.
      setFilter("");
      toast("已清掉筛选，好让你看见 " + (item.name || item.id), "warn");
      node = find();
      if (!node) return;
    }
    const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    scrollUnderHeader(node, calm);
    flashCard(node);
    // 1.9.81: the ring used to start with the scroll and live 1.2s flat. A long
    // list scrolls for longer than that, so you arrived at a card that looked
    // like every other card. Ring now, and ring again when the scroll stops.
    if (!calm) {
      let done = false;
      const settle = () => {
        if (done) return;
        done = true;
        flashCard(node);
      };
      if ("onscrollend" in window) {
        window.addEventListener("scrollend", settle, { once: true });
      }
      // Fallback, twice over: scrollend is recent, and a card that is already in
      // view never scrolls, so nothing would fire at all.
      setTimeout(settle, 900);
    }
  }

  // `block: "center"` centres in the *viewport*, and the topbar is sticky: on a
  // 320px phone it is four toolbar rows tall, so "centred" put the card's name
  // behind the header -- you were walked to a card you could not identify.
  // Centre inside the strip the header leaves; when the strip is shorter than
  // the card, put the card's top just under the header instead.
  function scrollUnderHeader(node, calm) {
    const bar = document.querySelector(".topbar");
    const pad = (bar ? bar.getBoundingClientRect().height : 0) + 14;
    const rect = node.getBoundingClientRect();
    const room = Math.max(0, window.innerHeight - pad);
    const offset = Math.max(0, (room - rect.height) / 2);
    const top = Math.max(0, window.scrollY + rect.top - pad - offset);
    window.scrollTo({ top: top, behavior: calm ? "auto" : "smooth" });
  }

  // One ring at a time, so a second reveal cannot leave the first card lit.
  let flashOff = null;
  function flashCard(node) {
    node.classList.remove("flash");
    // Flush the removal before re-adding: restarting on the card that is
    // already lit is otherwise a no-op, and the second ring never appears.
    void node.offsetWidth;
    node.classList.add("flash");
    clearTimeout(flashOff);
    flashOff = setTimeout(() => node.classList.remove("flash"), 1500);
  }

  function scoreCommand(query, cmd) {
    let best = fuzzyScore(query, cmd.label);
    (cmd.aliases || []).forEach((alias) => { best = Math.max(best, fuzzyScore(query, alias)); });
    return best;
  }

  function markPalette() {
    const rows = $("paletteList").querySelectorAll(".palette-item");
    rows.forEach((row, i) => {
      row.classList.toggle("on", i === palette.index);
      row.setAttribute("aria-selected", i === palette.index ? "true" : "false");
    });
  }

  function renderPalette(query) {
    // Nine is the right cap for a *query*: past that the hits are noise. An
    // empty query is the index itself, and capping it at nine silently hid the
    // tail of the table -- 主题 / 帮助 / 审计 sat behind nine rows nobody could
    // scroll to. The list already scrolls (max-height 52vh).
    const rank = (rows, cap) => rows
      .map((cmd) => ({ cmd: cmd, score: scoreCommand(query, cmd) }))
      .filter((row) => row.score > 0)
      .sort((a, b) => b.score - a.score)
      .slice(0, cap);
    let matched;
    if (!query) {
      // The index: commands only. Forty sandbox names under it would bury it.
      matched = rank(paletteCommands(), 40).map((row) => row.cmd);
    } else {
      // One ranked list, not two blocks: 「终端 · box-07」 is a command that
      // happens to mention the name (score 995), while the card itself is an
      // exact hit (1000) -- so 找到它 comes before 操作它, which is the order you
      // meant when you typed the name. Boxes are capped at four so that a query
      // like "b" cannot push every command off the list.
      const merged = rank(paletteCommands(), 40).concat(rank(paletteBoxes(), 4));
      merged.sort((a, b) => b.score - a.score);
      matched = merged.slice(0, 9).map((row) => row.cmd);
    }
    palette.items = matched;
    if (palette.index >= matched.length) palette.index = 0;
    const list = $("paletteList");
    list.innerHTML = "";
    if (!matched.length) {
      list.appendChild(el("div", "palette-empty",
        "没有匹配的命令或沙箱 · 试试 n / 监控 / 快照"));
      return;
    }
    matched.forEach((cmd, i) => {
      const row = el("div", "palette-item" + (i === palette.index ? " on" : ""));
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", i === palette.index ? "true" : "false");
      row.appendChild(el("span", "p-kind", cmd.kind || "act"));
      row.appendChild(el("span", "p-label", cmd.label));
      // 1.9.79/80: only sandbox rows carry a time; commands keep the row they
      // had. `data-expires` is what puts it in tick()'s sweep.
      if (cmd.kind === "sbox") {
        const sub = el("span", "p-sub", "");
        sub.dataset.expires = cmd.expires || "";
        paintLeft(sub);
        row.appendChild(sub);
      }
      if (cmd.hint) {
        const keys = el("span", "p-key");
        keys.appendChild(el("kbd", cmd.kind === "sbox" ? "sid" : "", cmd.hint));
        row.appendChild(keys);
      }
      row.onclick = () => runPalette(cmd);
      row.onmouseenter = () => { palette.index = i; markPalette(); };
      list.appendChild(row);
    });
  }

  function openPalette() {
    $("paletteInput").value = "";
    palette.index = 0;
    renderPalette("");
    open("ovPalette");
    setTimeout(() => $("paletteInput").focus(), 30);
  }

  function runPalette(cmd) {
    close("ovPalette");
    // Let the overlay leave the screen first: a command that opens its own
    // modal should not race the one closing.
    setTimeout(() => { try { cmd.run(); } catch (err) { toast(err.message, "err"); } }, 40);
  }

  $("paletteInput").addEventListener("input", (e) => {
    // A new query is a new list; keeping the old cursor would run whatever
    // happens to sit at that index now.
    palette.index = 0;
    renderPalette(e.target.value.trim());
  });
  $("paletteInput").addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (!palette.items.length) return;
      palette.index = (palette.index + 1) % palette.items.length;
      markPalette();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (!palette.items.length) return;
      palette.index = (palette.index - 1 + palette.items.length) % palette.items.length;
      markPalette();
    } else if (e.key === "Enter") {
      e.preventDefault();
      const cmd = palette.items[palette.index];
      if (cmd) runPalette(cmd);
    } else if (e.key === "Escape") {
      e.preventDefault();
      close("ovPalette");
    }
  });

  /* ------------------------------------------------------------ jobs panel */
  const JOB_STATES = { queued: "排队", running: "运行中", done: "完成", failed: "失败", cancelled: "已撤回" };
  const JOB_KINDS = { snapshot: "快照", restore: "恢复" };
  const JOB_FILTERS = [
    { key: "all", label: "全部" },
    { key: "queued", label: "排队" },
    { key: "running", label: "运行中" },
    { key: "done", label: "完成" },
    { key: "failed", label: "失败" },
    { key: "cancelled", label: "已撤回" },
  ];
  const jobsView = { filter: "all", page: 1, size: 40, timer: null };

  // 1.9.68: the jobs sheet forgot its filter the moment it closed -- exactly what
  // the audit panel did until 1.9.67 and the sandbox list did until 1.9.56. And the
  // errand it is used for ("keep an eye on the failed ones") is precisely the one
  // you re-select every five minutes. Same tab, same errand, same storage.
  const JOB_FILTER_KEY = "sbx_job_filter";
  let jobsRestored = false;

  function saveJobFilter() {
    const on = jobsView.filter !== "all" || jobsView.size !== 40;
    const text = on ? JSON.stringify({
      filter: jobsView.filter, size: jobsView.size
    }) : null;
    let stored = null;
    try { stored = sessionStorage.getItem(JOB_FILTER_KEY); } catch (e) { stored = null; }
    if (stored === text) return;
    try {
      if (text === null) sessionStorage.removeItem(JOB_FILTER_KEY);
      else sessionStorage.setItem(JOB_FILTER_KEY, text);
    } catch (e) { /* private mode or full: it just forgets again */ }
    retireRestoreNote("任务筛选");
  }

  // Paging is deliberately *not* restored: page 3 of 失败 is a position inside a
  // list that has moved on since (jobs finish while the sheet is closed), so the
  // restored panel starts at the top of the same question instead of a stale page.
  function restoreJobFilter() {
    let data = null;
    try { data = JSON.parse(sessionStorage.getItem(JOB_FILTER_KEY) || "null"); } catch (e) { data = null; }
    if (!data || typeof data !== "object") return false;
    if (data.filter && JOB_FILTERS.some((f) => f.key === data.filter)) jobsView.filter = data.filter;
    const size = Number(data.size);
    if (PAGE_SIZES.indexOf(size) >= 0) jobsView.size = size;
    jobsView.page = 1;
    return jobsView.filter !== "all" || jobsView.size !== 40;
  }

  // The way back out, offered by the restored toast. Defaults are the definition
  // of "nothing was asked" here, so it is the same condition saveJobFilter drops
  // the key on -- one rule, two directions.
  function dropJobFilter() {
    jobsView.filter = "all";
    jobsView.size = 40;
    jobsView.page = 1;
    saveJobFilter();
    toast("任务筛选已放掉", "ok");
    loadJobs();
  }

  function jobFilterWords() {
    const bits = [];
    if (jobsView.filter !== "all") bits.push("只看「" + jobFilterLabel(jobsView.filter) + "」");
    if (jobsView.size !== 40) bits.push("每页 " + jobsView.size + " 条");
    return bits;
  }

  function stopJobsTimer() {
    if (jobsView.timer) { clearInterval(jobsView.timer); jobsView.timer = null; }
  }

  // 1.9.51: one chip label table for the bar, the subtitle and the empty card --
  // three places that used to spell the same five states three different ways.
  function jobFilterLabel(key) {
    const f = JOB_FILTERS.find((x) => x.key === key);
    return f ? f.label : (JOB_STATES[key] || key);
  }

  // The bar and the empty card both change the filter, so both go through here;
  // paging is a property of the filter, not of the chips (page 3 of 失败 is not
  // page 3 of 全部).
  function runJobFilter(key) {
    jobsView.filter = key;
    jobsView.page = 1;
    saveJobFilter();
    loadJobs();
  }

  function renderJobChips(summary) {
    const box = $("jobsChips");
    if (!box) return;
    const counts = (summary && summary.counts) || {};
    box.innerHTML = "";
    JOB_FILTERS.forEach((f) => {
      const count = f.key === "all" ? (summary && summary.total) || 0 : counts[f.key] || 0;
      if (f.key !== "all" && !count && jobsView.filter !== f.key) return;
      const btn = el("button", "chip-btn" + (jobsView.filter === f.key ? " on" : ""),
        f.label + (count ? " " + count : ""));
      btn.setAttribute("aria-pressed", jobsView.filter === f.key ? "true" : "false");
      btn.onclick = () => runJobFilter(f.key);
      box.appendChild(btn);
    });
  }

  function shortDuration(seconds) {
    if (!seconds || seconds < 0) return "—";
    if (seconds < 60) return Math.round(seconds) + "s";
    if (seconds < 3600) return Math.round(seconds / 60) + "m";
    return (seconds / 3600).toFixed(1) + "h";
  }

  // ---------------------------------------------------------------- time
  // 1.9.36: one time format for every table cell. This used to be a bare
  // "14:22:31", which on the audit panel -- where the filter *is* a time window,
  // up to seven days wide -- made yesterday and today read identically. Precision
  // drops as the stamp gets older instead: seconds today, minutes yesterday,
  // a date last year, because that is the part the reader actually needs.
  function fullStamp(seconds) {
    const d = new Date(seconds * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
      " " + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }

  function whenText(seconds) {
    if (!seconds) return "—";
    const d = new Date(seconds * 1000);
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const hm = pad(d.getHours()) + ":" + pad(d.getMinutes());
    if (d.toDateString() === now.toDateString()) {
      return hm + ":" + pad(d.getSeconds());
    }
    if (d.toDateString() === new Date(now.getTime() - 86400000).toDateString()) {
      return "昨天 " + hm;
    }
    const md = pad(d.getMonth() + 1) + "-" + pad(d.getDate());
    if (d.getFullYear() === now.getFullYear()) return md + " " + hm;
    return d.getFullYear() + "-" + md;
  }

  // 1.9.72: `whenText()` keeps seconds because a log row is an instant. A window
  // edge is not -- "从 14:53:59 到现在" invites you to wonder about that :59, and
  // the window itself was chosen in whole hours. So the same day/month rules with
  // the seconds dropped.
  function whenClock(seconds) {
    if (!seconds) return "—";
    const d = new Date(seconds * 1000);
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const hm = pad(d.getHours()) + ":" + pad(d.getMinutes());
    if (d.toDateString() === now.toDateString()) return hm;
    if (d.toDateString() === new Date(now.getTime() - 86400000).toDateString()) {
      return "昨天 " + hm;
    }
    const md = pad(d.getMonth() + 1) + "-" + pad(d.getDate());
    if (d.getFullYear() === now.getFullYear()) return md + " " + hm;
    return d.getFullYear() + "-" + md;
  }

  // The cell says the short form; the tooltip keeps the unabbreviated stamp and
  // how long ago it was, so "12-24 08:36" is one hover away from the exact second.
  function whenCellTag(cell, seconds, extraTip) {
    if (!seconds) { cell.textContent = "—"; return cell; }
    const delta = Math.max(0, Math.round(Date.now() / 1000 - seconds));
    cell.textContent = whenText(seconds);
    cell.title = fullStamp(seconds) + " · " + agoLabel(delta) +
      (extraTip ? " · " + extraTip : "");
    return cell;
  }

  // 1.9.40: a row used to say "快照 / 失败" and nothing about *which* sandbox --
  // the only place the name ever appeared was inside the error text, as a tar
  // path. The job keeps the id it was submitted with, so the row can name that
  // sandbox and jump straight to it instead of closing this panel and hunting
  // through the grid.
  function sidKey(value) {
    return String(value || "").replace(/-/g, "").toLowerCase();
  }

  function jobSandboxCell(job) {
    const sid = job && job.payload ? job.payload.sid : null;
    if (!sid) return null;  // rows older than the payload column have no id
    // 1.9.45: the row itself says whether the box is still there. This tab's
    // list is a poll behind -- it still holds a box deleted a minute ago and
    // misses one created a minute ago -- so it may supply a fresher *name*,
    // never the verdict.
    const item = state.list.find((s) => sidKey(s.id) === sidKey(sid)) || null;
    const named = (job && job.sandbox) || null;
    const box = item || named;
    const link = el("button", "tiny link jobs-box",
      box ? (box.name || box.id) : String(sid).slice(0, 8) + "（已删）");
    if (box) {
      link.title = "打开「" + (box.name || box.id) + "」的文件面板";
      link.onclick = () => openSandboxFiles(sid, box);
    } else {
      // The record outlives the box: a snapshot of a deleted sandbox is history,
      // not a door. Say that instead of opening an empty panel.
      link.classList.add("gone");
      link.title = "这台沙箱已经被删了，只剩任务记录";
      link.onclick = () => toast("这个沙箱已经不在了，任务记录还留着", "warn");
    }
    return link;
  }

  function openSandboxFiles(sid, known) {
    // 1.9.45: the row may already know the box this tab has not polled yet.
    const item = state.list.find((s) => sidKey(s.id) === sidKey(sid)) || known || null;
    if (!item) {
      toast("这个沙箱已经不在了，任务记录还留着", "warn");
      return;
    }
    close("ovJobs");
    stopJobsTimer();
    // Let the jobs sheet leave the screen first; two full-screen overlays open at
    // once means the files panel opens behind the one that is closing.
    setTimeout(() => openFiles(item), 40);
  }

  // 1.9.51: same lesson as 1.9.48, one panel over. "这个状态暂时没有任务" never
  // said *which* state, and the way back out was a chip somewhere above the
  // card -- on a 320px screen, off-screen. Name the filter, hand over the door.
  function jobsEmptyBox() {
    if (jobsView.filter === "all") {
      return emptyBox("还没有后台任务。", "快照、恢复这类慢活儿会出现在这里");
    }
    const box = emptyBox("这个状态暂时没有任务。",
                         "当前在看：状态 " + jobFilterLabel(jobsView.filter));
    const back = el("button", "tiny", "看全部任务");
    back.onclick = () => {
      runJobFilter("all");
      toast("已切回「全部」任务", "ok");
    };
    box.appendChild(back);
    return box;
  }

  async function loadJobs() {
    const table = $("jobsTable");
    beginLoad(table, "正在读任务");
    try {
      const res = await api("/api/jobs", { etag: true });
      if (res === NOT_MODIFIED) return;  // nothing moved since the last poll
      const summary = res.summary || null;
      const all = res.items || [];
      const matched = jobsView.filter === "all" ? all : all.filter((j) => j.state === jobsView.filter);
      // The whole list is already in memory (one request, ETag'ed), so paging it
      // is arithmetic, not a second round trip. The old code cut the list at
      // forty rows and said nothing, which is how a failed job aged out of sight.
      const size = jobsView.size;
      const pages = Math.max(1, Math.ceil(matched.length / size));
      const page = Math.min(jobsView.page, pages);
      jobsView.page = page;
      const rows = matched.slice((page - 1) * size, page * size);
      renderJobChips(summary);
      // One entry, not two: `bits.join(" · ")` turned [2, "个任务"] into
      // "2 · 个任务" on every refresh since 1.9.35 -- the unit read like another
      // statistic. Nobody reported it because the number was still right.
      const bits = [((summary && summary.total) || all.length) + " 个任务"];
      if (summary && summary.counts) {
        if (summary.counts.queued) bits.push(summary.counts.queued + " 排队");
        if (summary.counts.running) bits.push(summary.counts.running + " 运行");
      }
      if (summary && summary.finished_avg_seconds != null) {
        bits.push("平均 " + shortDuration(summary.finished_avg_seconds));
      }
      if (summary && summary.resumed) bits.push(summary.resumed + " 条续跑");
      // 1.9.51: on a filter the subtitle said "32 个任务" and showed nine rows.
      // The number that matters is the one the filter matched -- say both.
      if (jobsView.filter !== "all") {
        bits.push("只看「" + jobFilterLabel(jobsView.filter) + "」" + matched.length + " 条");
      }
      $("jobsSub").textContent = bits.join(" · ");
      table.innerHTML = "";
      if (!matched.length) {
        table.replaceChildren(jobsEmptyBox());
        return;
      }
      const head = el("tr", "jobs-head");
      ["类型", "状态", "开始", "耗时", ""].forEach((label, i) => {
        head.appendChild(el("td", i >= 2 && i !== 4 ? "num" : "", label));
      });
      table.appendChild(head);
      rows.forEach((job, index) => {
        const tr = el("tr", index === 0 ? "row-first" : "");
        const kind = el("td", "name");
        kind.appendChild(el("span", "", JOB_KINDS[job.kind] || job.kind));
        // Under the kind, not a sixth column: the ≤640 grid is built for five
        // cells, and a name is a caption for the row, not a measurement.
        const box = jobSandboxCell(job);
        if (box) kind.appendChild(box);
        tr.appendChild(kind);
        const state = el("td");
        state.appendChild(el("span", "state-tag " + job.state, JOB_STATES[job.state] || job.state));
        if (job.resumed) {
          // A job the manager picked back up after a restart: the state tag alone
          // would look like an ordinary first attempt.
          const tag = el("span", "state-tag resumed", "续跑");
          tag.title = "管理器重启时这条任务还没跑完，已自动重新排队";
          state.appendChild(tag);
        }
        tr.appendChild(state);
        tr.appendChild(whenCellTag(el("td", "num"), job.started_at || job.created_at));
        const end = job.finished_at || (job.state === "running" ? Date.now() / 1000 : null);
        const began = job.started_at || job.created_at;
        tr.appendChild(el("td", "num", end && began ? shortDuration(end - began) : "—"));
        const ops = el("td", "num");
        if (job.state === "queued") {
          const cancel = el("button", "tiny danger", "取消");
          cancel.onclick = () => cancelJob(job, cancel);
          ops.appendChild(cancel);
        } else if (job.state === "failed" && job.error) {
          const why = longText(job.error, 60, "全文");
          why.classList.add("hint");
          ops.appendChild(why);
          if (job.payload) ops.appendChild(retryBtn(job));
        } else if (job.state === "cancelled") {
          ops.appendChild(el("span", "hint", "已撤回"));
          if (job.payload) ops.appendChild(retryBtn(job));
        }
        tr.appendChild(ops);
        table.appendChild(tr);
      });
      // Keyed off the smallest page size, not off `size`: pick 100/页 for a
      // ninety-row list and a `> size` test would leave the operator holding a
      // one-page table with no control to ever get back to forty.
      if (matched.length > PAGE_SIZES[0]) {
        table.appendChild(pagerBar({
          total: matched.length, page, pageSize: size,
          onPage: (n) => { jobsView.page = n; loadJobs(); },
          onSize: (n) => { jobsView.size = n; jobsView.page = 1; saveJobFilter(); loadJobs(); },
        }));
      }
    } catch (err) {
      table.replaceChildren(failedBox(err));
    }
  }

  async function cancelJob(job, btn) {
    btn.disabled = true;
    try {
      await api("/api/jobs/" + encodeURIComponent(job.id) + "/cancel", { method: "POST", json: {} });
      toast("已从队列撤回", "ok");
      await loadJobs();
    } catch (err) {
      toast(err.message, "err");
      btn.disabled = false;
    }
  }

  function retryBtn(job) {
    // The repeat usually works: a failed tar is a volume hiccup, not a bad
    // request, and the payload remembers which sandbox and label it was.
    const btn = el("button", "tiny", "重试");
    btn.title = "用同样的参数重新排一次";
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        const res = await api("/api/jobs/" + encodeURIComponent(job.id) + "/retry", { method: "POST", json: {} });
        toast("已重新排队：" + (res.job_id || ""), "ok");
        await loadJobs();
      } catch (err) {
        toast(err.message, "err");
        btn.disabled = false;
      }
    };
    return btn;
  }

  $("btnJobs").onclick = () => {
    open("ovJobs");
    // 1.9.68: put last visit's question back before the first read, once per page,
    // and only when there is something to put back -- "已恢复" over an untouched
    // panel is a notification about nothing.
    if (!jobsRestored) {
      jobsRestored = true;
      if (restoreJobFilter()) {
        const words = jobFilterWords();
        restoredToast("任务筛选", words, dropJobFilter);
      }
    }
    loadJobs();
    stopJobsTimer();
    jobsView.timer = poll(() => { if ($("ovJobs").classList.contains("open")) loadJobs(); else stopJobsTimer(); }, 5000);
  };
  $("btnJobsRefresh").onclick = () => loadJobs();

  /* -------------------------------------------------------------- audit */
  // The audit table is already the answer to "who deleted it"; this panel is
  // just a window onto it. Filters run server side so a 500-row page is never
  // downloaded to throw 490 rows away.
  // `mode` switches the same modal between the row-by-row trail and the
  // per-key totals; both read the same window selector so the numbers a user
  // compares always cover the same span.
  // 1.9.35: `limit` is the page size now and `offset` walks older rows. Neither
  // is part of the export: see auditFilterQuery().
  // `status` holds a class (4xx) or an exact code (404): the server accepts both
  // through status_bounds(), and 1.9.46 lets the status chip set the latter.
  // 1.9.50: `key` is an `api_keys.id`, which is not something the user types --
  // it arrives by clicking a key's 记录, and it is shown as a chip (keyLabel is
  // what that chip says) because a filter you cannot see is one you cannot undo.
  const auditView = { actor: "", status: "", req: "", method: "", since: null, limit: 100,
                      offset: 0, mode: "rows", key: "", keyLabel: "" };

  // 1.9.67: what the panel is asking is worth keeping for the length of this tab --
  // same reasoning as the sandbox list's filter (sbx_filter), so the two panels now
  // have the same temperament instead of one remembering and one forgetting.
  // The window is stored as "how many seconds back", never as the absolute `since`:
  // 「近 1 小时」 found at 10:00 must still mean "the last hour" at 15:00, or the
  // restored panel would be quietly asking about an hour nobody cares about.
  const AUDIT_FILTER_KEY = "sbx_audit_filter";
  let auditRestored = false;

  function saveAuditFilters() {
    // 1.9.73: this runs on every pane switch (setAuditMode reads the boxes), and a
    // write that writes the same bytes is not a change. Skipping it keeps the
    // stored blob stable -- and, since the restored notice is retired here, stops
    // merely looking at the other pane from dismissing the notice that explains
    // what you are looking at.
    const windowSeconds = parseInt($("auditWindow").value || "0", 10) || 0;
    const on = !!(auditFilterQuery() || auditView.method || windowSeconds);
    const text = on ? JSON.stringify({
      actor: auditView.actor, req: auditView.req, status: auditView.status,
      method: auditView.method, key: auditView.key, keyLabel: auditView.keyLabel,
      window: windowSeconds, limit: auditView.limit
    }) : null;
    let stored = null;
    try { stored = sessionStorage.getItem(AUDIT_FILTER_KEY); } catch (e) { stored = null; }
    if (stored === text) return;
    try {
      if (text === null) sessionStorage.removeItem(AUDIT_FILTER_KEY);
      else sessionStorage.setItem(AUDIT_FILTER_KEY, text);
    } catch (e) { /* private mode or full: the panel just forgets again */ }
    retireRestoreNote("审计筛选");
  }

  function restoreAuditFilters() {
    let data = null;
    try { data = JSON.parse(sessionStorage.getItem(AUDIT_FILTER_KEY) || "null"); } catch (e) { data = null; }
    if (!data || typeof data !== "object") return false;
    if (data.key) setAuditKey(data.key, data.keyLabel || "");
    // The actor box doubles as the key chip's display (1.9.50), so it is filled with
    // whichever of the two is the condition.
    if (data.key) $("auditActor").value = data.keyLabel || "";
    else $("auditActor").value = data.actor || "";
    $("auditReq").value = data.req || "";
    if (data.status) {
      // The select only lists classes; an exact code has to be pinned back as one.
      pinAuditCode(/^\d{3}$/.test(data.status) ? data.status : "");
      $("auditStatus").value = data.status;
    }
    if (data.method) auditView.method = String(data.method);
    if (data.window) $("auditWindow").value = String(data.window);
    const size = Number(data.limit);
    if (PAGE_SIZES.indexOf(size) >= 0) auditView.limit = size;
    auditView.offset = 0;
    readAuditFilters();
    return true;
  }

  // Only the narrowing conditions. /api/audit/export takes the same filters but
  // not the page, and it used to be handed the whole auditQuery(): "导出 CSV"
  // therefore stopped at the console's page size -- the bug that made a 200-row
  // export look like the whole trail.
  function auditFilterQuery() {
    const parts = [];
    if (auditView.actor) parts.push("actor=" + encodeURIComponent(auditView.actor));
    if (auditView.key) parts.push("key=" + encodeURIComponent(auditView.key));
    if (auditView.req) parts.push("req=" + encodeURIComponent(auditView.req));
    if (auditView.status) parts.push("status=" + encodeURIComponent(auditView.status));
    if (auditView.method) parts.push("method=" + encodeURIComponent(auditView.method));
    if (auditView.since) parts.push("since=" + auditView.since);
    return parts.join("&");
  }

  function auditQuery() {
    const parts = ["limit=" + auditView.limit, "offset=" + auditView.offset];
    const filters = auditFilterQuery();
    if (filters) parts.push(filters);
    return parts.join("&");
  }

  function pinAuditCode(code) {
    // 1.9.46: the select only lists classes. Pin an exact code as a temporary
    // option so what the panel shows and what it filters stay the same thing.
    const sel = $("auditStatus");
    const pinned = sel.querySelector("option[data-pinned]");
    if (!code) {
      if (pinned) pinned.remove();
      return;
    }
    const opt = pinned || document.createElement("option");
    if (!pinned) {
      opt.dataset.pinned = "1";
      sel.appendChild(opt);
    }
    opt.value = code;
    opt.textContent = "只看 " + code;
    sel.value = code;
  }

  function readAuditFilters() {
    const typed = $("auditActor").value.trim();
    // 1.9.50: the keyed filter has no input of its own -- the actor box doubles
    // as its display. If the box no longer names that key, the user has taken
    // over the question by hand, so the invisible condition goes away instead of
    // silently narrowing their search.
    if (auditView.key && typed !== auditView.keyLabel) setAuditKey("", "");
    // A pinned key answers for the label already; sending both would let a
    // rename hide the rows written before it.
    auditView.actor = auditView.key ? "" : typed;
    auditView.req = $("auditReq").value.trim();
    auditView.status = $("auditStatus").value;
    const windowSeconds = parseInt($("auditWindow").value || "0", 10);
    auditView.since = windowSeconds ? Math.floor(Date.now() / 1000) - windowSeconds : null;
    // New filters mean a new result set: page 4 of the old one addresses rows
    // that are no longer in it.
    auditView.offset = 0;
    saveAuditFilters();
  }

  // 1.9.50: one chip, one meaning -- "these rows are this key's, not this label's".
  // Two keys can both be called ci-bot (one revoked, one reissued), and a label
  // filter then answers for both without saying so.
  function setAuditKey(id, label) {
    auditView.key = String(id || "");
    auditView.keyLabel = String(label || "");
    const pin = $("auditKeyPin");
    if (!pin) return;
    pin.hidden = !auditView.key;
    if (auditView.key) $("auditKeyLabel").textContent = auditView.keyLabel;
  }

  // 1.9.48: an empty panel is a dead end when the reason is a filter the user
  // cannot see. Clicking a chip at 10:00 and coming back at 11:00 leaves
  // "状态 404" in force with no rows and no way out but guessing which of five
  // controls to touch. So: say which conditions are on, in their own words, and
  // offer one button that turns all of them off.
  function auditInForce() {
    const names = [];
    // 1.9.70: the key and the actor now narrow the totals too, so they are named in
    // both modes -- while the three row-only conditions stay out of the usage pane,
    // because a name in force that the request never sent is a lie a user acts on.
    if (auditView.key) names.push("密钥 " + auditView.keyLabel);
    else if (auditView.actor) names.push("操作人 " + auditView.actor);
    if (auditView.mode !== "usage") {
      if (auditView.req) names.push("请求号 " + auditView.req);
      if (auditView.status) names.push("状态 " + auditView.status);
      if (auditView.method) names.push("方法 " + auditView.method);
    }
    if (auditView.since) {
      const opt = $("auditWindow").selectedOptions[0];
      names.push(opt ? opt.textContent.trim() : "限定时间范围");
    }
    return names;
  }

  function clearAuditFilters() {
    $("auditActor").value = "";
    $("auditReq").value = "";
    pinAuditCode("");
    $("auditStatus").value = "";
    $("auditWindow").value = "";
    setAuditKey("", "");
    // method has no box of its own -- it is set by clicking the verb in a row,
    // and the reload puts every chip back to aria-pressed="false".
    auditView.method = "";
    saveAuditFilters();
    reloadAuditView();
    toast("筛选已清空", "ok");
  }

  function auditEmptyBox(names) {
    const box = emptyBox("没有符合这些条件的调用记录。",
                         "当前在看：" + names.join(" · "));
    const clear = el("button", "tiny", "清空筛选并重读");
    clear.onclick = clearAuditFilters;
    box.appendChild(clear);
    return box;
  }

  function auditTone(code) {
    if (code >= 500) return "failed";
    if (code >= 400) return "queued";
    return "done";
  }

  const AUDIT_LABELS = ["时间", "操作人", "方法", "路径", "状态", "耗时", "请求号"];

  // 1.9.41: half of an audit trail reads "/api/sandboxes/<id>/files" -- a path
  // that names the sandbox by a uuid nobody recognises. If that id is still in
  // the list, the row gets the same door the job rows got in 1.9.40.
  function sandboxFromPath(path) {
    const hit = /^\/api\/sandboxes\/([^/?#]+)/.exec(String(path || ""));
    if (!hit) return null;
    const sid = sidKey(decodeURIComponent(hit[1]));
    return state.list.find((s) => sidKey(s.id) === sid) || null;
  }

  // 1.9.44: the row already carries the box the server knows about, so a path
  // whose sandbox was created after this tab's last poll still gets a door.
  // The live list wins when it has an entry (it holds the newer name); the
  // row's own answer is the fallback -- and it is null when the box is gone.
  function auditBox(row) {
    const live = sandboxFromPath(row && row.path);
    if (live) return live;
    const named = row && row.sandbox;
    return named && named.id ? { id: named.id, name: named.name || "" } : null;
  }

  // 1.9.74: 「刷新」 fired one request per click, and whichever reply landed last
  // won -- so a burst of clicks could leave the panel showing the answer to the
  // question you asked *first*, and two overlapping reads could paint rows over
  // each other. One pull at a time; a pull asked for while one is running is
  // remembered and run once after it, so a burst costs two requests, not one per
  // click, and nothing can land out of order.
  const auditPull = { busy: false, again: false };

  async function auditPullNow(fn) {
    if (auditPull.busy) { auditPull.again = true; return; }
    auditPull.busy = true;
    const btn = $("btnAuditRefresh");
    // Deliberately not disabled: a click while a pull is in flight is a real
    // thing to ask for ("show me now"), and the gate remembers it. A greyed out
    // button would swallow that click and leave the newer question unanswered.
    const was = btn ? btn.textContent : "";
    if (btn) {
      btn.setAttribute("aria-busy", "true");
      btn.classList.add("pulling");
      btn.textContent = "正在刷新";
    }
    try {
      return await fn();
    } finally {
      auditPull.busy = false;
      if (btn) {
        btn.removeAttribute("aria-busy");
        btn.classList.remove("pulling");
        btn.textContent = was || "刷新";
      }
      // The remembered pull goes through reloadAuditView() again, so it re-reads
      // the boxes: what runs is the question as it stands *now*, not the one that
      // was asked when the click happened.
      if (auditPull.again) { auditPull.again = false; reloadAuditView(); }
    }
  }

  async function loadAudit() { return auditPullNow(loadAuditRows); }

  async function loadUsage() { return auditPullNow(loadUsageRows); }

  async function loadAuditRows() {
    const table = $("auditTable");
    beginLoad(table, "正在读审计记录");
    try {
      const res = await api("/api/audit?" + auditQuery());
      const rows = res.items || [];
      const total = typeof res.total === "number" ? res.total : auditView.offset + rows.length;
      const failed = rows.filter((r) => r.status >= 400).length;
      // 1.9.48: "这一页 0 条" reads like a paging bug. When nothing matched at all,
      // say that; the empty card below explains why.
      $("auditSub").textContent = !rows.length && !total ? "没有记录"
        : "这一页 " + rows.length + " 条" + (failed ? " · " + failed + " 条失败" : "");
      if (!rows.length && total > 0 && auditView.offset > 0) {
        // The trail is capped by retention: a panel left open on page 5 can lose
        // the rows under it. Land on the last page that still has something
        // instead of pretending the filter matches nothing.
        auditView.offset = Math.max(0, (Math.ceil(total / auditView.limit) - 1) * auditView.limit);
        return loadAuditRows();
      }
      table.innerHTML = "";
      if (!rows.length) {
        const on = auditInForce();
        table.replaceChildren(on.length
          ? auditEmptyBox(on)
          : emptyBox("这个条件下没有调用记录。", "放宽时间范围或去掉筛选项试试"));
        return;
      }
      const head = el("tr", "jobs-head");
      AUDIT_LABELS.forEach((label, i) => {
        head.appendChild(el("td", i >= 4 ? "num" : "", label));
      });
      table.appendChild(head);
      rows.forEach((row, index) => {
        const tr = el("tr", index === 0 ? "row-first" : "");
        const when = whenCellTag(el("td", "num"), row.ts, "点击复制请求号");
        when.style.cursor = "copy";
        when.onclick = () => {
          copyAndSay(row.req || String(row.id), "已复制请求号 " + (row.req || row.id));
        };
        tr.appendChild(when);
        // 1.9.42: "who called this" is the question an audit trail is read to
        // answer, and the answer was dead text -- to see just that key's calls you
        // retyped a label that was already on screen. Click it to narrow, click
        // again to let go.
        const who = el("td", "name");
        if (row.actor) {
          const by = el("button", "tiny link audit-actor", row.actor);
          // 1.9.50: the row knows its own `key_id`, so "this row's caller" can
          // mean this key rather than every key that ever used this label.
          const on = row.key_id
            ? auditView.key === row.key_id
            : !auditView.key && auditView.actor === row.actor;
          by.title = on ? "取消只看「" + row.actor + "」"
            : (row.key_id ? "只看「" + row.actor + "」这一把 key 的调用"
                          : "只看「" + row.actor + "」的调用");
          by.setAttribute("aria-pressed", on ? "true" : "false");
          by.onclick = () => {
            if (on) {
              $("auditActor").value = "";
              setAuditKey("", "");
              auditView.actor = "";
              readAuditFilters();
              toast("已取消按操作人筛选", "warn");
            } else {
              auditNarrow(row.actor, row.key_id);
              toast(row.key_id ? "只看「" + row.actor + "」这一把 key 的调用"
                               : "只看「" + row.actor + "」的调用", "ok");
            }
            loadAudit();
          };
          who.appendChild(by);
        } else {
          who.textContent = "—";
        }
        tr.appendChild(who);
        // 1.9.43: same door as the actor, on the other column worth narrowing by.
        const how = el("td", "");
        if (row.method) {
          const verb = row.method.toUpperCase();
          const pick = el("button", "tiny link audit-method", verb);
          const on = auditView.method === verb;
          pick.title = on ? "取消只看 " + verb : "只看 " + verb;
          pick.setAttribute("aria-pressed", on ? "true" : "false");
          pick.onclick = () => {
            auditView.method = auditView.method === verb ? "" : verb;
            auditView.offset = 0;
            toast(auditView.method ? "只看 " + verb : "已取消按方法筛选",
                  auditView.method ? "ok" : "warn");
            loadAudit();
          };
          how.appendChild(pick);
        }
        tr.appendChild(how);
        const path = el("td", "path-cell");
        // One child for the cell: on a phone the td is a two-column grid (label +
        // value), and two loose children would push the path into the label column.
        const line = el("div", "audit-path");
        const box = auditBox(row);
        if (box) {
          const jump = el("button", "tiny link audit-box", box.name || box.id);
          jump.title = "打开「" + (box.name || box.id) + "」的文件面板";
          jump.onclick = () => {
            close("ovAudit");
            // Same courtesy as the jobs jump: let this sheet leave the screen
            // before the files panel takes the same space.
            setTimeout(() => openFiles(box), 40);
          };
          line.appendChild(jump);
        }
        line.appendChild(longText(row.path || "—", 44, "全路径"));
        path.appendChild(line);
        tr.appendChild(path);
        // 1.9.46: the chip is the filter, not a label. Clicking 404 shows only
        // 404s; clicking it again lets go.
        const status = el("td", "num");
        if (row.status) {
          const code = String(row.status);
          const chip = el("button", "state-tag audit-status " + auditTone(row.status), code);
          const on = auditView.status === code;
          chip.title = on ? "取消只看 " + code : "只看 " + code;
          chip.setAttribute("aria-pressed", on ? "true" : "false");
          chip.onclick = () => {
            const next = auditView.status === code ? "" : code;
            auditView.status = next;
            pinAuditCode(next);
            auditView.offset = 0;
            toast(next ? "只看 " + next + " 的调用" : "已取消按状态码筛选",
                  next ? "ok" : "warn");
            loadAudit();
          };
          status.appendChild(chip);
        } else {
          status.textContent = "—";
        }
        tr.appendChild(status);
        tr.appendChild(el("td", "num", row.ms == null ? "—" : row.ms + "ms"));
        const req = el("td", "num mono", row.req ? row.req.slice(0, 8) : "—");
        req.title = row.req || "";
        tr.appendChild(req);
        // On a phone this table cannot stay seven columns wide without pushing
        // its own content off screen, so each cell carries its header with it and
        // the row stacks. Desktop never renders these.
        AUDIT_LABELS.forEach((label, i) => {
          if (tr.children[i]) tr.children[i].dataset.label = label;
        });
        table.appendChild(tr);
      });
      if (total > PAGE_SIZES[0]) {
        // Page 1 is the newest rows, so 下一页 walks backwards in time.
        table.appendChild(pagerBar({
          total, page: Math.floor(auditView.offset / auditView.limit) + 1, pageSize: auditView.limit,
          onPage: (n) => { auditView.offset = (n - 1) * auditView.limit; loadAudit(); },
          onSize: (n) => { auditView.limit = n; auditView.offset = 0; loadAudit(); },
        }));
      }
    } catch (err) {
      table.replaceChildren(failedBox(err));
    }
  }

  async function verifyAuditChain() {
    const verdict = $("auditVerdict");
    verdict.textContent = "校验中…";
    try {
      const res = await api("/api/audit/verify");
      if (res.ok) {
        verdict.style.color = "var(--green)";
        const span = res.window && res.window.length ? "（#" + res.window[0] + " → #" + res.window[1] + "）" : "";
        verdict.textContent = "哈希链完整：" + res.checked + "/" + res.rows + " 行" + span +
          (res.legacy_hash_rows ? "，其中 " + res.legacy_hash_rows + " 行是旧版拼接" : "");
      } else {
        verdict.style.color = "var(--red)";
        verdict.textContent = "哈希链断了：#" + res.broken_id + " 行" +
          (res.reason ? "（" + res.reason + "）" : "") + "——这行不是管理器写的";
      }
    } catch (err) {
      verdict.style.color = "var(--red)";
      verdict.textContent = "校验失败：" + err.message;
    }
    loadAuditAnchor();
  }

  // 1.9.14: the anchor is the one piece of evidence a full chain rebuild cannot
  // forge, and until now it only existed in `sandboxctl audit` and the docs. One
  // line under the verdict says what head was written down, how long ago, and —
  // when it disagrees with the table — what that most likely means. It comes from
  // /api/audit/anchor (one file read), never from a chain walk: opening this
  // panel on a 20k-row trail must not cost a full recompute.
  const ANCHOR_STATES = {
    match: ["var(--green)", "锚点一致"],
    mismatch: ["var(--red)", "锚点不一致"],
    behind: ["var(--amber)", "锚点比库新"],
    trimmed: ["var(--dim)", "锚点已归档"],
    missing: ["var(--amber)", "锚点缺失"],
    disabled: ["var(--dim)", "锚点关闭"],
  };

  const ANCHOR_NOTES = {
    mismatch: "锚点里的哈希在库里对不上，链很可能被整条重写过（字段级小改不会有这个效果）",
    behind: "库比锚点旧——像恢复了旧备份，或锚点来自另一台机器",
    trimmed: "这一行已被保留策略删掉，长跑机器上是正常态",
    missing: "锚点文件不见了或被写坏，只剩哈希链这一层证据",
    disabled: "SANDBOX_AUDIT_ANCHOR=off，能改库的人可以把整条链重算而不被发现",
  };

  // How long this box has been busy, in the shortest form that still reads:
  // "40 秒" / "5 分钟" / "1.5 小时". Empty below half a minute — a chip that says
  // "执行中 2 秒" flickers on every keystroke-sized command and means nothing.
  function busyFor(since) {
    if (!since) return "";
    const seconds = Math.floor(Date.now() / 1000 - since);
    if (!(seconds >= 30)) return "";
    if (seconds < 3600) return Math.floor(seconds / 60) + " 分钟";
    return (seconds / 3600).toFixed(1).replace(/\.0$/, "") + " 小时";
  }

  function busyWhat(kind) {
    if (kind === "snapshot") return "快照拷贝";
    if (kind === "restore") return "快照还原";
    return "长任务";
  }

  function agoLabel(seconds) {
    if (seconds < 60) return Math.max(1, seconds) + " 秒前";
    if (seconds < 3600) return Math.floor(seconds / 60) + " 分钟前";
    // "1.0 小时前 · 锚点有 1.0 小时没更新过" reads like a log line; drop the .0
    if (seconds < 86400) return (seconds / 3600).toFixed(1).replace(/\.0$/, "") + " 小时前";
    return Math.floor(seconds / 86400) + " 天前";
  }

  function renderAuditAnchor(info) {
    const line = $("auditAnchorLine");
    if (!line) return;
    const state = info.state || (info.enabled ? "match" : "disabled");
    // A green "一致" over an anchor nobody has rewritten for hours is a lie: the
    // head still matches, but the promise "we keep writing it down" is broken —
    // usually a full disk or a frozen process. Server sends `stale` for that.
    const stale = Boolean(info.stale) && state === "match";
    const tone = stale ? ["var(--amber)", "锚点滞后"]
      : (ANCHOR_STATES[state] || ["var(--dim)", "锚点 " + state]);
    line.hidden = false;
    line.textContent = "";
    line.style.color = "var(--dim)";
    const dot = el("span", "", "●");
    dot.style.color = tone[0];
    dot.style.marginRight = "6px";
    line.appendChild(dot);
    const head = el("b", "", tone[1]);
    head.style.color = tone[0];
    head.style.fontWeight = "500";
    line.appendChild(head);
    let tail = "";
    if (info.id) {
      tail += " · #" + info.id;
      if (info.ts) tail += " · " + agoLabel(Math.max(0, Math.floor(Date.now() / 1000) - info.ts));
    }
    let note = ANCHOR_NOTES[state];
    if (stale) {
      note = "锚点有 " + agoLabel(info.age || 0).replace("前", "") + "没更新过（每 " +
        (info.interval || 30) + " 秒写一次），写盘可能一直在失败，或进程被冻住了";
    }
    if (note) tail += "——" + note;
    if (info.errors) tail += "（写盘失败 " + info.errors + " 次）";
    line.appendChild(document.createTextNode(tail));
    if (info.path) {
      line.title = info.path + (info.interval ? "（每 " + info.interval + " 秒写一次）" : "");
    }
  }

  async function loadAuditAnchor() {
    const line = $("auditAnchorLine");
    if (!line) return;
    try {
      renderAuditAnchor(await api("/api/audit/anchor"));
    } catch (err) {
      // A read-only key sees the trail but not the anchor. Saying so is honest;
      // a green line we did not verify would not be.
      line.hidden = false;
      line.textContent = "锚点：需要管理员权限（" + err.message + "）";
      line.style.color = "var(--dim)";
    }
  }

  async function exportAuditCsv(btn) {
    // fetch + blob instead of a query string URL: the key must not land in the
    // browser history or the reverse proxy log.
    // 1.9.49: a 50k-row export on a slow link used to show nothing at all for
    // seconds, and the button stayed live the whole time (two clicks, two files).
    // It now holds the button in `导出中…` and, when it is done, says how many
    // rows went into the file -- including when the cap cut the tail off.
    await withBusy(btn, "导出中…", async () => {
      try {
        const filters = auditFilterQuery();
        const res = await api("/api/audit/export?format=csv" + (filters ? "&" + filters : ""),
                              { raw: true });
        const total = parseInt(res.headers.get("x-audit-total") || "0", 10);
        const cap = parseInt(res.headers.get("x-audit-limit") || "0", 10);
        const blob = await res.blob();
        const a = el("a");
        a.href = URL.createObjectURL(blob);
        a.download = "audit-" + Date.now() + ".csv";
        a.click();
        URL.revokeObjectURL(a.href);
        if (!total) {
          // An older manager without the headers: say what can be said.
          toast("已导出 " + fmtBytes(blob.size), "ok");
        } else if (cap && total > cap) {
          toast("命中 " + fmtCount(total) + " 条，只导出了前 " + fmtCount(cap) +
                " 条；缩小时间范围可以导全", "warn");
        } else {
          toast("已导出 " + fmtCount(total) + " 条 · " + fmtBytes(blob.size), "ok");
        }
      } catch (err) {
        toast(err.message, "err");
      }
    });
  }

  /* -------- 按 key 汇总 -------- */
  // The rows view answers "what happened"; this one answers "who is using the
  // box". Attribution is the key id server side, so renaming or revoking a key
  // does not split its history — and calls without a key (bootstrap, OIDC,
  // one-shot tickets) are listed by label instead of being quietly dropped.
  function setAuditMode(mode) {
    auditView.mode = mode === "usage" ? "usage" : "rows";
    const usage = auditView.mode === "usage";
    $("auditRowsPane").hidden = usage;
    $("auditUsagePane").hidden = !usage;
    Array.prototype.forEach.call($("auditMode").querySelectorAll("button"), (btn) => {
      const on = btn.dataset.mode === auditView.mode;
      btn.classList.toggle("on", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    // Reading the boxes on every switch is what keeps the two panes answering the
    // same question: a window typed while in 明细 mode must survive the switch.
    readAuditFilters();
    if (usage) loadUsage(); else loadAudit();
  }

  function reloadAuditView() {
    readAuditFilters();
    if (auditView.mode === "usage") loadUsage(); else loadAudit();
  }

  // 1.9.70: "how much has *this* key been calling" is the question the keys panel
  // sends you here for, and until now the only thing this pane could be narrowed
  // by was the window -- the key itself had to be read off a table of every key in
  // the box. The server now takes the same `key`/`actor` pair the trail does, so
  // the numbers can answer for one caller. Status/method/req are deliberately not
  // sent: those narrow rows, not totals, and a request id has no "total".
  function usageWindow() {
    const parts = [];
    if (auditView.since) parts.push("since=" + auditView.since);
    if (auditView.key) parts.push("key=" + encodeURIComponent(auditView.key));
    else if (auditView.actor) parts.push("actor=" + encodeURIComponent(auditView.actor));
    return parts.length ? "?" + parts.join("&") : "";
  }

  function dayLabel(ts) {
    const d = new Date(ts * 1000);
    return String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
  }

  function drawUsageBars(days) {
    const bars = $("usageBars");
    const axis = $("usageAxis");
    bars.innerHTML = "";
    axis.innerHTML = "";
    if (!days.length) return;
    let peak = 1;
    days.forEach((day) => { if (day.calls > peak) peak = day.calls; });
    days.forEach((day) => {
      const col = el("div", "usage-col");
      col.title = dayLabel(day.ts) + " · " + day.calls + " 次" + (day.errors ? " · " + day.errors + " 失败" : "");
      if (day.errors) {
        const err = el("span", "err");
        err.style.height = Math.max(1, Math.round((day.errors / peak) * 100)) + "%";
        col.appendChild(err);
      }
      const ok = el("span", "");
      ok.style.height = Math.max(1, Math.round(((day.calls - day.errors) / peak) * 100)) + "%";
      col.appendChild(ok);
      bars.appendChild(col);
    });
    axis.appendChild(el("span", "", dayLabel(days[0].ts)));
    axis.appendChild(el("span", "", days.length + " 天 · 峰值 " + peak));
    axis.appendChild(el("span", "", dayLabel(days[days.length - 1].ts)));
  }

  // The sentence under the hint says two things a total cannot: which condition
  // is in force, and from when. Both come from the response, not from
  // `auditView`, so a server that ignored a parameter shows up as a mismatch
  // instead of a confident lie.
  // 1.9.72: the sentence was right but one-way -- it named the key and then left
  // you to find the pin's 放掉 in the other pane. The name is that door now: it
  // is the same `setAuditKey("", "")` the pin runs, so there is one way to drop a
  // key, not two that can drift.
  function usageLine(res) {
    const filters = res.filters || {};
    const parts = [];
    if (filters.key) {
      const label = auditView.key === filters.key && auditView.keyLabel
        ? auditView.keyLabel : filters.key.slice(0, 8);
      parts.push("只看密钥 ");
      const door = el("button", "tiny link usage-door", label);
      door.title = "放掉这把 key，回到全部来源";
      door.onclick = () => {
        setAuditKey("", "");
        $("auditActor").value = "";
        readAuditFilters();
        loadUsage();
        toast("已放掉这把 key，回到全部来源");
      };
      parts.push(door, " 的调用");
    } else if (filters.actor) {
      const door = el("button", "tiny link usage-door", filters.actor);
      door.title = "放掉这个操作人，回到全部来源";
      door.onclick = () => {
        $("auditActor").value = "";
        readAuditFilters();
        loadUsage();
        toast("已放掉 " + filters.actor + "，回到全部来源");
      };
      parts.push("只看 ", door, " 的调用");
    } else {
      parts.push("全部来源");
    }
    if (res.since) {
      parts.push(res.until ? " · 从 " + whenClock(res.since) + " 到 " + whenClock(res.until)
                           : " · 从 " + whenClock(res.since) + " 到现在");
    } else {
      parts.push(" · 全部时间");
    }
    return parts;
  }

  async function loadUsageRows() {
    const table = $("usageTable");
    beginLoad(table, "正在读用量");
    try {
      const res = await api("/api/usage" + usageWindow());
      const rows = res.items || [];
      const totals = res.totals || { calls: 0, errors: 0 };
      $("auditSub").textContent = totals.calls + " 次调用" + (totals.errors ? " · " + totals.errors + " 次失败" : "") +
        " · " + rows.length + " 个来源";
      const line = $("usageLine");
      line.replaceChildren.apply(line, usageLine(res));
      line.hidden = false;
      drawUsageBars(res.days || []);
      table.innerHTML = "";
      if (!rows.length) {
        // Same dead end as the rows pane, with a single cause: a window that ends
        // before this box was ever called.
        const on = auditInForce();
        table.replaceChildren(on.length
          ? auditEmptyBox(on)
          : emptyBox("这个窗口里没有调用。", "换个时间窗口，或先用 API key 调一次接口"));
        return;
      }
      const head = el("tr", "jobs-head");
      ["密钥", "作用域", "调用", "失败", "平均", "最慢", "最近"].forEach((label, i) => {
        head.appendChild(el("td", i >= 2 ? "num" : "", label));
      });
      table.appendChild(head);
      rows.forEach((row, index) => {
        const tr = el("tr", index === 0 ? "row-first" : "");
        const name = el("td", "name");
        // 1.9.47: the number in this row is the answer to "how much"; the name is
        // the door to "which calls". It reads as text, not a button, because a
        // second underlined word beside every key would be noise.
        const who = el("button", "tiny link audit-actor", row.label);
        // 1.9.50: usage is grouped by `key_id` already, so the door it opens must
        // be that key's rows -- two keys can share one label.
        who.title = row.key_id ? "到审计里只看 " + row.label + " 这一把 key 的调用"
                               : "到审计里只看 " + row.label + " 的调用";
        who.onclick = () => auditForActor(row.label, row.key_id);
        name.appendChild(who);
        if (row.prefix) name.appendChild(el("span", "chip", row.prefix + "…"));
        if (row.source === "actor") name.appendChild(el("span", "chip", "无密钥"));
        if (row.revoked) name.appendChild(el("span", "state-tag failed", "已吊销"));
        tr.appendChild(name);
        tr.appendChild(el("td", "", row.scope || "—"));
        tr.appendChild(el("td", "num", String(row.calls)));
        const errs = el("td", "num", String(row.errors));
        if (row.errors) errs.style.color = "var(--red)";
        tr.appendChild(errs);
        tr.appendChild(el("td", "num", row.calls ? row.avg_ms + "ms" : "—"));
        tr.appendChild(el("td", "num", row.max_ms ? row.max_ms + "ms" : "—"));
        tr.appendChild(whenCellTag(el("td", "num"), row.last_ts));
        table.appendChild(tr);
      });
    } catch (err) {
      table.replaceChildren(failedBox(err));
    }
  }

  function openAudit(keepFilters) {
    open("ovAudit");
    $("auditVerdict").textContent = "";
    $("auditAnchorLine").hidden = true;
    loadAuditAnchor();
    // 1.9.67: the sandbox list has remembered its filter since 1.9.56, and this panel
    // forgot everything the moment you closed it -- so 「状态 404 · 近 1 小时」 was a
    // question you retyped every visit. Put it back before the first read, and say so.
    // A jump in from the keys panel is a different thing: it brings its own question,
    // so it passes keepFilters and this panel's memory is overwritten, not honoured.
    if (!keepFilters && !auditRestored) {
      if (restoreAuditFilters()) {
        const names = auditInForce();
        restoredToast("审计筛选", names, clearAuditFilters);
      }
    }
    auditRestored = true;
    setAuditMode(auditView.mode);
  }

  // 1.9.47: one jump, two doors -- the API key panel and the usage table both
  // know a key *label*, and a label is exactly what the trail stores as `actor`
  // (main.py writes `who.label`). So no new endpoint: fill the panel's own
  // filter boxes, put the panel in rows mode, and let it do the loading. The
  // boxes are written too, not just `auditView`, because a filter the user
  // cannot see is a filter they cannot undo.
  // 1.9.50: a label is not an identity. `keyId` is the row in `api_keys`, so the
  // panel can ask for "this key's calls" instead of "everything that ever called
  // itself ci-bot". Without it (a deleted key, an OIDC session, bootstrap) the
  // label is all there is, and that is said out loud in the toast.
  function auditNarrow(label, keyId) {
    const name = String(label || "").trim();
    const id = String(keyId || "").trim();
    $("auditActor").value = name;
    setAuditKey(id, name);
    // With the key pinned the label stays as the chip's caption, not as a second
    // condition: a renamed key's older rows still say the old label, and
    // `actor =` would quietly drop them.
    auditView.actor = id ? "" : name;
    auditView.offset = 0;
  }

  function auditForActor(label, keyId) {
    const name = String(label || "").trim();
    if (!name) return;
    close("ovKeys");
    auditView.req = "";
    auditView.status = "";
    auditView.since = null;
    auditView.mode = "rows";
    auditNarrow(name, keyId);
    $("auditReq").value = "";
    pinAuditCode("");
    $("auditStatus").value = "";
    // The time window is the one filter that can make a key look idle: a key
    // last used this morning would show an empty panel under "近 1 小时".
    $("auditWindow").value = "";
    // 1.9.67: the jump's question is now the panel's question, so it becomes what
    // the panel remembers -- otherwise closing it and coming back would restore the
    // filter the jump just replaced.
    saveAuditFilters();
    openAudit(true);
    toast(String(keyId || "").trim()
      ? "只看「" + name + "」这一把 key 的调用"
      : "只看 " + name + " 的调用（这个名字下没有 key 记录）", "ok");
  }

  // 1.9.67: the click hands its event in as the first argument, and openAudit now
  // reads that argument as "keep the filters I was given" -- so it must not be
  // passed straight to the handler any more.
  $("btnAudit").onclick = () => openAudit();
  $("btnAuditRefresh").onclick = reloadAuditView;
  $("btnAuditApply").onclick = reloadAuditView;
  $("auditMode").onclick = (ev) => {
    const btn = ev.target.closest("button[data-mode]");
    if (btn) setAuditMode(btn.dataset.mode);
  };
  $("btnAuditVerify").onclick = verifyAuditChain;
  // 1.9.50: the keyed filter has no box of its own, so it gets a chip that says
  // what is in force and a way to drop it.
  $("btnAuditKeyClear").onclick = () => {
    setAuditKey("", "");
    $("auditActor").value = "";
    auditView.actor = "";
    auditView.offset = 0;
    toast("已取消按密钥筛选", "warn");
    loadAudit();
  };
  // Pass the button explicitly: an `onclick = handler` call hands over a
  // MouseEvent, and withBusy would then hold the event instead of the button.
  $("btnAuditCsv").onclick = () => exportAuditCsv($("btnAuditCsv"));
  ["auditActor", "auditReq"].forEach((id) => {
    $(id).addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") reloadAuditView();
    });
  });
  // 1.9.46: picking a class (or 全部状态) lets the pinned code go, so the select
  // stays the only authority on which statuses this panel shows.
  $("auditStatus").addEventListener("change", () => {
    pinAuditCode("");
    reloadAuditView();
  });
  $("auditWindow").addEventListener("change", reloadAuditView);
  $("btnNotices").onclick = () => noticesPanel();
state.notices = loadNotices();
// 1.9.93: which grouped lines are showing their events. Session-only, and
// keyed by name so a reload simply starts collapsed.
state.expandedNotices = Object.create(null);
try {
  const nf = sessionStorage.getItem(NOTICE_FILTER_KEY);
  if (nf === "expired" || nf === "soon") state.noticeFilter = nf;
} catch (e) {
  /* nothing stored, nothing to restore */
}
paintNotices();
$("btnTheme").onclick = () => cycleTheme();
  if ($("btnDensity")) $("btnDensity").onclick = () => cycleDensity();
  if ($("btnAccent")) $("btnAccent").onclick = () => cycleAccent();
  if ($("btnSelfCheck")) $("btnSelfCheck").onclick = () => runSelfCheck();
  if ($("btnTrash")) $("btnTrash").onclick = () => trashPanel();
  applyAccent(accentNow(), false);
  applyDensity(densityNow(), false);

  /* ------------------------------------------------------------ shortcuts */
  function typingInField(target) {
    if (!target) return false;
    const tag = target.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable;
  }

  function openOverlay() {
    return document.querySelector(".overlay.open");
  }

  function closeTopOverlay() {
    // querySelector returns document order, not open order: with two overlays up
    // the first one in the DOM is the one *behind* the panel the user is looking
    // at, so Escape closed the wrong thing. The last match is the top one.
    const all = document.querySelectorAll(".overlay.open");
    const ov = all.length ? all[all.length - 1] : null;
    if (!ov) return false;
    if (ov.id === "ovTty") closeTty();
    if (ov.id === "ovStats" && statsTimer) { clearInterval(statsTimer); statsTimer = null; }
    if (ov.id === "ovJobs") stopJobsTimer();
    ov.classList.remove("open");
    return true;
  }

  // One table, two readers: this handler and the help sheet (renderHelp). The
  // help used to be hand-written HTML, which is how `f` came to work for months
  // without appearing in it. `admin: true` marks a key a share visitor must not
  // get: the buttons for those panels are `hidden` on /s/<token>, but a keydown
  // does not care about `hidden` -- `j` opened the jobs panel and its 403 for
  // anyone holding a read-only link.
  const SHORTCUTS = [
    { key: "n", label: "新建沙箱", admin: true,
      run: () => { open("ovNew"); setTimeout(() => $("fName").focus(), 40); } },
    { key: "r", label: "刷新列表", run: () => loadList() },
    { key: "/", label: "命令面板", run: () => openPalette() },
    { key: "Ctrl K", combo: true, label: "命令面板", run: () => openPalette() },
    { key: "t", label: "切换主题", run: () => cycleTheme() },
    { key: "j", label: "后台任务", admin: true, run: () => openAudit && $("btnJobs").click() },
    { key: "u", label: "审计", admin: true, run: () => openAudit() },
    { key: "y", label: "用量", admin: true, run: () => { openAudit(); setAuditMode("usage"); } },
    { key: "f", label: "搜索沙箱", run: () => {
      const box = $("filterInput");
      // The search row is hidden while the list is empty; focusing an invisible
      // input just eats the keystroke.
      if (!box || box.offsetParent === null) return;
      box.focus();
      box.select();
    } },
    { key: "m", label: "到期提醒", admin: true, run: () => noticesPanel() },
    { key: "?", label: "这份帮助", run: () => open("ovHelp") },
    { key: "Escape", label: "关闭弹窗", esc: true },
  ];

  // The help grid is built from SHORTCUTS, so the sheet cannot claim a key that
  // does not exist or hide one that does.
  function renderHelp() {
    const box = $("helpKeys");
    if (!box) return;
    box.innerHTML = "";
    SHORTCUTS.forEach((s) => {
      if (SHARE_MODE && s.admin) return;
      const cell = el("div");
      String(s.key).split(" ").forEach((part, i) => {
        if (i) cell.appendChild(document.createTextNode("+"));
        cell.appendChild(el("kbd", "", part));
      });
      cell.appendChild(document.createTextNode(" "));
      cell.appendChild(el("b", "", s.label));
      box.appendChild(cell);
    });
  }

  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && String(e.key).toLowerCase() === "k") {
      e.preventDefault();
      if (openOverlay() && openOverlay().id !== "ovPalette") closeTopOverlay();
      openPalette();
      return;
    }
    if (e.key === "Escape") {
      // In-page dialogs own their Escape: they resolve their promise and then
      // remove themselves, so the page must not also close what is behind them.
      if (document.querySelector(".overlay.dlg")) return;
      if (closeTopOverlay()) e.preventDefault();
      return;
    }
    if (typingInField(e.target) || e.metaKey || e.ctrlKey || e.altKey) return;
    if (openOverlay()) return;
    const hit = SHORTCUTS.find((s) => !s.combo && !s.esc && s.key === e.key);
    if (!hit) return;
    if (SHARE_MODE && hit.admin) return;
    e.preventDefault();
    hit.run();
  });

  $("filterInput").addEventListener("input", debounce((e) => {
    setFilter(e.target.value || "");
  }, 120));
  $("filterInput").addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    e.stopPropagation();
    e.target.value = "";
    setFilter("");
    e.target.blur();
  });
  $("filterClear").onclick = () => {
    setFilter("");
    $("filterInput").focus();
  };
  $("btnPickShown").onclick = () => pickShown();

  async function loadInfo() {
    try {
      const info = await api("/api/info");
      if (info && info.version) $("verLine").textContent = "v" + info.version + (info.node ? " · " + info.node : "");
    } catch (err) { /* the footer stays a dash */ }
  }

  /* ------------------------------------------------------------ wiring */
  $("btnKey").onclick = () => { $("keyInput").value = state.apiKey; open("ovKey"); };

  $("btnCopyKey").onclick = async () => {
    const key = $("keyBody").value;
    if (!key) { toast("没有私钥", "err"); return; }
    await copyAndSay(key, "私钥已复制");
  };
  $("btnCopyCmd").onclick = async () => {
    const cmd = $("keyCmd").value;
    if (!cmd) { toast("没有连接命令", "err"); return; }
    await copyAndSay(cmd, "命令已复制");
  };
  $("btnCopyScript").onclick = async () => {
    const script = $("keyScript").value;
    if (!script.trim()) { toast("没有脚本", "err"); return; }
    await copyAndSay(script, "脚本已复制，粘贴到终端回车即可");
  };
  $("btnShellBash").onclick = () => { state.sshShell = "bash"; renderSshScript(); };
  $("btnShellSingle").onclick = () => { state.sshShell = "bash1"; renderSshScript(); };
  $("btnShellPwsh").onclick = () => { state.sshShell = "pwsh"; renderSshScript(); };
  $("keySave").onclick = async () => {
    state.apiKey = $("keyInput").value.trim();
    localStorage.setItem("sbx_key", state.apiKey);
    // Trade the key for a signed cookie as well: the console keeps working
    // after localStorage is cleared, and the raw key stays out of JS on reload.
    if (state.apiKey) {
      try { await api("/api/session", { method: "POST", json: { key: state.apiKey } }); } catch (e) { /* cookie is a bonus */ }
    }
    close("ovKey");
    await loadList();
    await loadTemplates();
    if (state.apiKey) toast("已保存 API Key", "ok");  };
  $("btnNew").onclick = () => open("ovNew");
  wireBulk();
  watchBulkBar();
  // Same dialog from the empty state: the first thing a new install shows
  // should be a button, not only a sentence telling you where the button is.
  $("btnFirstSandbox").onclick = () => open("ovNew");
  $("btnCreate").onclick = createSandbox;

  $("btnUpdate").onclick = async () => {
    const btn = $("btnUpdate");
    btn.disabled = true;
    const label = btn.textContent;
    btn.textContent = "检查中…";
    try {
      const st = await api("/api/update");
      if (!st.update_available) {
        toast("已是最新（" + (st.local_digest || "本地镜像") + "）", "ok");
        return;
      }
      if (!(await askConfirm("发现新版本\n本地 " + st.local_digest + "\n远端 " + st.remote_digest + "\n\n拉取并重启 manager？", "更新"))) return;
      btn.textContent = "拉取中…";
      const r = await api("/api/update", { method: "POST", json: { restart: true } });
      if (!r.changed) {
        toast("镜像未变化", "ok");
      } else if (r.restarted) {
        toast("已拉取 " + r.after + "，正在重启", "ok");
        $("connState").querySelector("span").textContent = "重启中…";
        setTimeout(loadList, 8000);
      } else {
        toast("已拉取 " + r.after + "，但未自动重建：" + ((r.restart || {}).error || "需手动 recreate"), "err");
      }
    } catch (err) {
      toast(err.message || "更新失败", "err");
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  };

  $("btnLogs").onclick = () => { open("ovLogs"); loadLogs(); };
  $("btnLogRefresh").onclick = loadLogs;
  $("logGrep").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); loadLogs(); }
    else if (e.key === "Escape") { e.stopPropagation(); e.target.value = ""; loadLogs(); }
  });
  $("btnLogCopy").onclick = async () => {
    const text = $("logOut").textContent || "";
    if (!text.trim()) { toast("还没有日志", "err"); return; }
    await copyAndSay(text, "已复制 " + text.split("\n").length + " 行");
  };

  $("termRun").onclick = () => {
    const cmd = $("termCmd").value;
    $("termCmd").value = "";
    runCommand(cmd);
  };
  $("termCmd").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      const cmd = $("termCmd").value;
      $("termCmd").value = "";
      runCommand(cmd);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (!state.history.length) return;
      state.histIdx = Math.max(0, state.histIdx - 1);
      $("termCmd").value = state.history[state.histIdx] || "";
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      // Without the guard an empty history turned ArrowDown into "clear the box",
      // which looked like a lost keystroke rather than a no-op.
      if (!state.history.length) return;
      state.histIdx = Math.min(state.history.length, state.histIdx + 1);
      $("termCmd").value = state.history[state.histIdx] || "";
    } else if (e.key === "l" && (e.ctrlKey || e.metaKey)) {
      // Ctrl+L clears the scrollback locally, exactly like a real shell; it does
      // not clear anything inside the sandbox.
      e.preventDefault();
      $("termOut").innerHTML = "";
      appendLine("sys", "（屏幕已清空，沙箱里的历史和进程都没动）");
    }
  });

  $("termHistBtn").onclick = () => {
    const box = $("termHist");
    if (box.hidden) {
      renderTermHistory();
      box.hidden = false;
    } else {
      box.hidden = true;
    }
  };

  const drop = $("dropZone");
  drop.onclick = () => $("filePick").click();
  $("filePick").onchange = (e) => { handleFiles(e.target.files); e.target.value = ""; };
  ["dragenter", "dragover"].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault(); drop.classList.add("hover");
  }));
  ["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault(); drop.classList.remove("hover");
  }));
  drop.addEventListener("drop", (e) => handleFiles(e.dataTransfer.files));
  $("btnDownload").onclick = downloadRemote;
  $("btnMkdir").onclick = makeFolder;
  $("btnLs").onclick = listWorkspace;

  $("btnGo").onclick = gotoPath;
  $("lsPath").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); gotoPath(); } };
  $("fileFilter").oninput = () => { filesView.filter = $("fileFilter").value; filesView.active = -1; renderFiles(); };
  $("fileSort").onchange = () => { filesView.sort = $("fileSort").value; renderFiles(); };
  $("btnShare").onclick = generateShare;
  $("btnRevoke").onclick = revokeShare;
  $("btnCopy").onclick = async () => {
    const value = $("shareUrl").value;
    if (!value) { toast("还没有链接", "err"); return; }
    try { await navigator.clipboard.writeText(value); toast("已复制", "ok"); }
    catch (e) {
      $("shareUrl").select();
      document.execCommand("copy");
      toast("已复制", "ok");
    }
  };

  // 1.9.63: put a fresh-but-real report back on the bar after a reload. Said out
  // loud, with its age, because a silent button that says "看没成的 2 台" on a page
  // you just opened reads as two failures you have somehow already caused.
  function restoreBulkReport() {
    state.reports = readBulkReport();
    if (!state.reports.length) return;
    syncHead();
    renderBulkFail();
    renderBulkBar();
    const head = state.reports[0];
    const more = state.reports.length - 1;
    toast(
      "上次「" + head.verb + "」有 " + head.rows.length + " 台没成（" + reportAge(head.at) + "）" +
        (more ? "，另有 " + more + " 份更早的" : "") + "，点批量条能看",
      "warn"
    );
  }

  /* ------------------------------------------------------------ boot */
  renderHelp();
  applyTheme(themeMode(), false);
  if (window.matchMedia) {
    const query = window.matchMedia("(prefers-color-scheme: light)");
    const onChange = () => { if (themeMode() === "auto") applyTheme("auto", false); };
    if (query.addEventListener) query.addEventListener("change", onChange);
    else if (query.addListener) query.addListener(onChange);
  }

  restoreBulkReport();

  if (SHARE_MODE) {
    $("btnNew").hidden = true;
    $("btnKey").hidden = true;
    $("btnLogs").hidden = true;
    $("btnStats").hidden = true;
    $("btnJobs").hidden = true;
    $("btnAudit").hidden = true;
    $("btnKeys").hidden = true;
    $("btnUpdate").hidden = true;
    $("btnMaint").hidden = true;
    $("btnRec").hidden = true;
    document.title = "Sandbox · 分享";
    loadList();
    state.timer = setInterval(tick, 1000);
    state.refresh = poll(() => loadList(true), 20000);
  } else {
    if (!state.apiKey) {
      open("ovKey");
      setConn(false, "需要 API Key");
    } else {
      // 1.9.56: the filter typed before this reload is still the question being
      // asked. Say so out loud -- a list that is short "for no reason" is the
      // exact failure a remembered filter creates if it stays invisible.
      const kept = readFilter();
      if (kept) {
        state.filter = kept;
        $("filterInput").value = kept;
        restoredToast("筛选", [kept], () => setFilter(""));
      }
      loadList();
      loadTemplates();
      loadInfo();
      loadHistory();
      spark.timer = poll(loadHistory, 15000);
    }
    state.timer = setInterval(tick, 1000);
    state.refresh = poll(() => loadList(true), 15000);
  }

  // Coming back to a backgrounded tab: repaint the countdowns at once (they
  // were frozen while hidden) and pull a fresh list instead of waiting up to
  // 20s for the next tick to notice.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    tick();
    if (SHARE_MODE || state.apiKey) loadList(true);
    if (spark.timer && !SHARE_MODE) loadHistory();
  });
})();
