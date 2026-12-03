(function () {
  "use strict";

  const SHARE_MODE = location.pathname.startsWith("/s/");
  const SHARE_TOKEN = SHARE_MODE ? decodeURIComponent(location.pathname.split("/")[2] || "") : null;

  const state = {
    apiKey: localStorage.getItem("sbx_key") || "",
    list: [],
    current: null,
    shareSandbox: null,
    timer: null,
    refresh: null,
    history: [],
    histIdx: -1,
    ssh: null,
    sshShell: "bash",
    busy: false
  };

  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  /* ------------------------------------------------------------ helpers */
  class ApiError extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }

  async function api(path, opts = {}) {
    const { method = "GET", json, body, raw = false, admin = true } = opts;
    const headers = {};
    if (admin && state.apiKey) headers["Authorization"] = "Bearer " + state.apiKey;
    let payload;
    if (json !== undefined) { headers["Content-Type"] = "application/json"; payload = JSON.stringify(json); }
    else if (body !== undefined) { headers["Content-Type"] = "application/octet-stream"; payload = body; }
    let res;
    try {
      res = await fetch(path, { method, headers, body: payload, credentials: "same-origin" });
    } catch (err) {
      throw new ApiError("无法连接 manager：" + err.message, 0);
    }
    if (res.status === 401) throw new ApiError("API Key 无效或未填写", 401);
    if (!res.ok) {
      let detail = res.statusText;
      try { const j = await res.json(); if (j && j.detail) detail = j.detail; } catch (e) {}
      throw new ApiError(detail, res.status);
    }
    if (raw) return res;
    if (res.status === 204) return null;
    const ct = res.headers.get("content-type") || "";
    return ct.indexOf("json") >= 0 ? res.json() : res.text();
  }

  function toast(message, kind) {
    const node = el("div", "toast " + (kind || ""), message);
    $("toasts").appendChild(node);
    setTimeout(() => { node.style.opacity = "0"; node.style.transition = "opacity .3s"; }, 2600);
    setTimeout(() => node.remove(), 3000);
  }

  function fmtDuration(seconds) {
    if (seconds <= 0) return "已到期";
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = Math.floor(seconds % 60);
    if (h > 0) return h + "h " + String(m).padStart(2, "0") + "m";
    return String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
  }

  // ---------------------------------------------------------------- dialogs
  // window.confirm/prompt look like 1998 and block the whole page; these
  // in-page dialogs return a promise instead and match the console styling.
  function dialog({ title, body, value, okText, danger }) {
    return new Promise((resolve) => {
      const ov = el("div", "overlay open");
      const box = el("div", "modal");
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
        resolve(result);
      };
      const onKey = (e) => {
        if (e.key === "Escape") done(value !== undefined ? null : false);
        if (e.key === "Enter" && value !== undefined) { e.preventDefault(); done(input.value.trim() || null); }
      };
      x.onclick = () => done(value !== undefined ? null : false);
      cancel.onclick = () => done(value !== undefined ? null : false);
      ok.onclick = () => done(value !== undefined ? (input.value.trim() || null) : true);
      ov.addEventListener("click", (e) => { if (e.target === ov) done(value !== undefined ? null : false); });
      document.addEventListener("keydown", onKey);
      (input || ok).focus();
      if (input) input.select();
    });
  }

  function askConfirm(body, okText) {
    return dialog({ title: "请确认", body, okText: okText || "继续", danger: true });
  }

  function askText(body, value) {
    return dialog({ title: "输入", body, value, okText: "确定" });
  }

  function open(id) { $(id).classList.add("open"); }
  function close(id) { $(id).classList.remove("open"); }

  document.querySelectorAll("[data-close]").forEach((b) =>
    b.addEventListener("click", () => {
      const ov = b.closest(".overlay");
      if (ov.id === "ovTty") closeTty();
      if (ov.id === "ovStats" && statsTimer) { clearInterval(statsTimer); statsTimer = null; }
      ov.classList.remove("open");
    }));
  document.querySelectorAll(".overlay").forEach((ov) =>
    ov.addEventListener("click", (e) => {
      if (e.target !== ov) return;
      if (ov.id === "ovTty") closeTty();
      if (ov.id === "ovStats" && statsTimer) { clearInterval(statsTimer); statsTimer = null; }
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
    head.appendChild(el("h3", "", item.name));
    head.appendChild(el("span", "status " + statusClass(item.status), item.status));
    card.appendChild(head);
    card.appendChild(el("div", "sid", "id " + item.id));

    const chips = el("div", "chips");
    chips.appendChild(el("span", "chip", item.cpus + " vCPU"));
    chips.appendChild(el("span", "chip", item.memory + " RAM"));
    if (item.ssh && item.ssh.port) chips.appendChild(el("span", "chip", "ssh " + item.ssh.port));
    card.appendChild(chips);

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

  function renderGrid() {
    const grid = $("grid");
    const previous = new Set(state.renderedIds || []);
    grid.innerHTML = "";
    if (!state.list.length) {
      $("empty").hidden = false;
      $("stats").hidden = true;
      return;
    }
    $("empty").hidden = true;
    $("stats").hidden = false;
    state.renderedIds = state.list.map((s) => s.id);
    state.list.forEach((item) => grid.appendChild(cardFor(item, !previous.has(item.id))));
    const running = state.list.filter((s) => s.status === "running").length;
    $("statRunning").innerHTML = running + "<span>个</span>";
    $("statTotal").innerHTML = state.list.length + "<span>个</span>";
    const maxTtl = state.list.reduce((a, s) => Math.max(a, s.ttl_remaining || 0), 0);
    $("statTtl").innerHTML = (maxTtl > 0 ? fmtDuration(maxTtl) : "—");
    tick();
  }

  function tick() {
    document.querySelectorAll("[data-expires]").forEach((node) => {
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
  }

  /* ------------------------------------------------------------ load */
  async function loadList(quiet) {
    try {
      if (SHARE_MODE) {
        const info = await api("/api/share/" + SHARE_TOKEN, { admin: false });
        state.shareSandbox = info;
        state.list = [Object.assign({ id: "shared" }, info)];
        renderGrid();
        setConn(true, "分享模式");
      } else {
        const list = await api("/api/sandboxes");
        state.list = list;
        renderGrid();
        setConn(true, "已连接");
      }
    } catch (err) {
      if (err.status === 401) {
        setConn(false, "需要 API Key");
        if (!quiet) open("ovKey");
        return;
      }
      setConn(false, err.message);
      if (!quiet) toast(err.message, "err");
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
    for (;;) {
      await new Promise((r) => setTimeout(r, 1200));
      const job = await api("/api/jobs/" + jobId);
      if (job.state === "done") { toast("完成（" + Math.round((Date.now() - t0) / 1000) + " 秒）", "ok"); if (reload) await loadSnaps(); return job.result; }
      if (job.state === "failed") { toast("失败：" + job.error, "err"); throw new Error(job.error); }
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

  function fmtBytes(n) {
    if (!n) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0; let v = n;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return v.toFixed(v >= 10 || i === 0 ? 0 : 1) + " " + units[i];
  }

  async function loadSnaps() {
    const table = $("snapTable");
    table.innerHTML = "";
    try {
      const res = await api("/api/sandboxes/" + snaps.item.id + "/snapshots");
      const rows = res.items || [];
      if (!rows.length) { table.innerHTML = '<div class="hint" style="padding:10px 6px">还没有快照。</div>'; return; }
      rows.slice().reverse().forEach((row) => {
        const tr = el("tr");
        tr.appendChild(el("td", "name", new Date(row.created_at * 1000).toLocaleString()));
        tr.appendChild(el("td", "", (row.label || "—") + (row.remote ? " · S3" : "")));
        tr.appendChild(el("td", "num", fmtBytes(row.size_bytes)));
        const ops = el("td", "num");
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
        const del = el("button", "tiny danger", "删除");
        del.onclick = async () => {
          if (!(await askConfirm("删除这个快照文件？", "删除"))) return;
          try { await api("/api/snapshots/" + row.id, { method: "DELETE" }); toast("已删除", "ok"); await loadSnaps(); }
          catch (err) { toast(err.message, "err"); }
        };
        ops.appendChild(restore); ops.appendChild(del);
        tr.appendChild(ops);
        table.appendChild(tr);
      });
    } catch (err) { table.innerHTML = '<div class="hint" style="color:var(--red);padding:10px 6px">' + err.message + "</div>"; }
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
  async function loadMaint() {
    const table = $("maintTable");
    table.textContent = "加载中（docker df 需要几秒）…";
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
        ["快照保留", res.snapshot_ttl ? Math.round(res.snapshot_ttl / 3600) + " 小时后清理" : "永久保留"],
        ["审计 JSONL", res.side_channels && res.side_channels.jsonl ? res.side_channels.jsonl + (res.side_channels.sink ? " · 外发中" : " · 仅本地") : "关闭"],
        ["告警 webhook", res.side_channels && res.side_channels.alert_webhook ? "已配置" : "未配置"],
        ["端口反代", (res.proxy && res.proxy.enabled ? "开启" : "关闭") + (res.proxy && res.proxy.websocket ? " · WebSocket 透传" : "") + (res.proxy && res.proxy.rpm ? " · " + res.proxy.rpm + " rpm 限流" : "")],
        ["OIDC 登录", res.oidc && res.oidc.enabled ? "已启用 · 授予 " + res.oidc.grant_scope : "未启用"],
        ["备份", res.backups && res.backups.enabled ? "每 " + Math.round(res.backups.interval_seconds / 3600) + " 小时 · 保留 " + res.backups.keep + " 份 · 现有 " + res.backups.items.length : "关闭"],
      ];
      rows.forEach(function (pair) {
        try {
          const tr = el("tr");
          tr.appendChild(el("td", "name", String(pair[0])));
          tr.appendChild(el("td", "", String(pair[1] === undefined ? "—" : pair[1])));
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
      table.innerHTML = '<div class="hint" style="color:var(--red);padding:10px 6px">' + ((err && err.message) || err) + "</div>";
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
    try {
      const res = await api("/api/maintenance/backups");
      table.innerHTML = "";
      if (!res.items || !res.items.length) {
        table.innerHTML = '<div class="hint" style="padding:10px 6px">还没有备份</div>';
        return;
      }
      res.items.forEach((row) => {
        const tr = el("tr");
        tr.appendChild(el("td", "name", row.name));
        tr.appendChild(el("td", "", fmtBytes(row.bytes)));
        tr.appendChild(el("td", "", new Date(row.created_at * 1000).toLocaleString()));
        table.appendChild(tr);
      });
    } catch (err) {
      table.innerHTML = '<div class="hint" style="color:var(--red);padding:10px 6px">' + err.message + "</div>";
    }
  }

  $("btnBackup").onclick = async () => {
    const btn = $("btnBackup");
    btn.disabled = true;
    $("backupOut").textContent = "写入中…";
    try {
      const row = await api("/api/maintenance/backup", { method: "POST", json: {} });
      $("backupOut").textContent = "已写入 " + row.path + " · " + fmtBytes(row.bytes || 0) + (row.pruned && row.pruned.length ? " · 轮转掉 " + row.pruned.length + " 份" : "");
      await loadBackups();
    } catch (err) {
      $("backupOut").textContent = "失败：" + err.message;
    } finally { btn.disabled = false; }
  };
  $("btnBackupList").onclick = () => loadBackups();

  async function loadRecordings() {
    const table = $("recTable");
    try {
      const res = await api("/api/recordings");
      table.innerHTML = "";
      $("recSub").textContent = (res.count || 0) + " 份 · " + (res.enabled ? "录制开启" : "录制关闭");
      if (!res.items || !res.items.length) {
        table.innerHTML = '<div class="hint" style="padding:10px 6px">还没有录像，打开任意沙箱的 Web 终端即可生成</div>';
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
      table.innerHTML = '<div class="hint" style="color:var(--red);padding:10px 6px">' + err.message + "</div>";
    }
  }

  $("btnRec").onclick = () => { open("ovRec"); loadRecordings(); };
  $("btnRecRefresh").onclick = () => loadRecordings();

  $("btnMaint").onclick = () => { open("ovMaint"); loadMaint(); loadBackups(); };
  $("btnPruneDry").onclick = () => runPrune(true);
  $("btnPruneNow").onclick = () => runPrune(false);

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
      if (!rows.length) { table.innerHTML = '<div class="hint" style="padding:10px 6px">没有运行中的沙箱。</div>'; return; }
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
    statsTimer = setInterval(refreshStats, 2000);
  };

  /* ------------------------------------------------------------ keys */
  async function loadKeys() {
    const table = $("keyTable");
    try {
      const res = await api("/api/keys");
      table.innerHTML = "";
      (res.items || []).forEach((row) => {
        const tr = el("tr");
        tr.appendChild(el("td", "name", row.label + (row.bootstrap ? " ★" : "")));
        tr.appendChild(el("td", "", row.prefix));
        tr.appendChild(el("td", "", row.scope));
        tr.appendChild(el("td", "num", row.last_used_at ? new Date(row.last_used_at * 1000).toLocaleString() : "—"));
        const ops = el("td", "num");
        if (!row.bootstrap) {
          const del = el("button", "tiny danger", "吊销");
          del.onclick = async () => {
            if (!(await askConfirm("吊销 " + row.label + "？使用它的调用会立刻 401。", "吊销"))) return;
            try { await api("/api/keys/" + row.id, { method: "DELETE" }); toast("已吊销", "ok"); await loadKeys(); }
            catch (err) { toast(err.message, "err"); }
          };
          ops.appendChild(del);
        }
        tr.appendChild(ops);
        table.appendChild(tr);
      });
    } catch (err) {
      table.innerHTML = '<div class="hint" style="color:var(--red);padding:10px 6px">' + err.message + "</div>";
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
      const code = el("code", "", res.key);
      code.style.cssText = "display:block;padding:10px;border:1px solid var(--line-strong);border-radius:10px;word-break:break-all;background:rgba(255,255,255,0.04)";
      $("newKeyBox").appendChild(el("div", "", "只显示这一次，复制保存好："));
      $("newKeyBox").appendChild(code);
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
  async function toggleFreeze(item, btn) {
    const frozen = item.status === "paused";
    btn.disabled = true;
    btn.textContent = frozen ? "解冻中…" : "冻结中…";
    try {
      const row = await api("/api/sandboxes/" + item.id + "/" + (frozen ? "thaw" : "freeze"), { method: "POST", json: {} });
      toast(item.name + (frozen ? " 已解冻" : " 已冻结，内存保留、CPU 归零"), "ok");
      await loadList(true);
    } catch (err) {
      toast(err.message, "err");
      btn.disabled = false;
      btn.textContent = frozen ? "解冻" : "冻结";
    }
  }

  async function renewSandbox(item, btn) {
    btn.disabled = true;
    try {
      await api("/api/sandboxes/" + item.id + "/renew", { method: "POST", json: { ttl_seconds: 3600 } });
      toast("已延长 1 小时", "ok");
      await loadList(true);
    } catch (err) { toast(err.message, "err"); }
    finally { btn.disabled = false; }
  }

  async function destroySandbox(item, btn) {
    if (!(await askConfirm("销毁 " + item.name + "？容器和两个卷都会删除，无法恢复。", "销毁"))) return;
    btn.disabled = true;
    try {
      await api("/api/sandboxes/" + item.id, { method: "DELETE" });
      toast("已销毁", "ok");
      await loadList(true);
    } catch (err) { toast(err.message, "err"); }
    finally { btn.disabled = false; }
  }

  /* ------------------------------------------------------------ terminal */
  function openTerminal(item) {
    state.current = item;
    $("termTitle").textContent = item.name;
    $("termSub").textContent = SHARE_MODE ? "分享链接" : item.id;
    $("termPrompt").textContent = "sandbox:/workspace $";
    $("termOut").innerHTML = "";
    appendLine("sys", "连接到 " + item.name + "（" + item.status + "），工作目录 /workspace");
    open("ovTerm");
    setTimeout(() => $("termCmd").focus(), 60);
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
    state.histIdx = state.history.length;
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
  function openFiles(item) {
    state.current = item;
    $("filesSub").textContent = item.name;
    $("lsOut").textContent = "";
    $("upPath").value = "";
    $("lsPath").value = "/workspace";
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
    } catch (err) {
      toast(err.message, "err");
    } finally {
      drop.querySelector("div").innerHTML = "<b>点击或拖拽文件到这里</b>";
    }
  }

  async function downloadRemote() {
    const path = $("dlPath").value.trim() || $("upPath").value.trim();
    if (!path) { toast("先填一个路径", "err"); return; }
    try {
      const res = await api(filePath(state.current.id, path), { raw: true, admin: !SHARE_MODE });
      const blob = await res.blob();
      const a = el("a");
      a.href = URL.createObjectURL(blob);
      a.download = path.split("/").pop() || "download";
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
      browse($("lsPath").value.trim() || "/workspace");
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
      browse($("lsPath").value.trim() || "/workspace");
    } catch (err) { toast(err.message, "err"); }
  }

  async function makeFolder() {
    if (!state.current) return;
    const base = $("lsPath").value.trim() || "/workspace";
    const name = await askText("新文件夹名（在当前目录下）", "");
    if (!name) return;
    try {
      await api(filesBase(state.current.id) + "/mkdir",
        { method: "POST", json: { path: joinPath(base, name) }, admin: true });
      toast("已创建 " + name, "ok");
      browse(base);
    } catch (err) { toast(err.message, "err"); }
  }

  function joinPath(base, name) {
    if (!base) return "/" + name;
    return (base.endsWith("/") ? base : base + "/") + name;
  }

  async function browse(path) {
    if (!state.current) return;
    const list = $("fileList");
    list.textContent = "加载中…";
    try {
      $("lsPath").value = path;
      const res = await api(filePath(state.current.id, path) + "&list=true", { admin: !SHARE_MODE });
      $("lsOut").textContent = JSON.stringify(res);
      list.innerHTML = "";
      const up = el("div", "filerow", "../");
      up.style.cssText = "padding:7px 12px;cursor:pointer;color:var(--muted)";
      up.onclick = () => browse(path.replace(/\/[^/]+\/?$/, "") || "/");
      list.appendChild(up);
      (res.items || []).forEach((row) => {
        const line = el("div", "filerow");
        line.style.cssText = "display:flex;gap:10px;align-items:center;padding:7px 12px;cursor:pointer;border-top:1px solid var(--line);font-family:var(--mono);font-size:12px";
        line.appendChild(el("span", "", row.type === "dir" ? "📁" : "📄"));
        const name = el("span", "", row.name + (row.type === "dir" ? "/" : ""));
        name.style.flex = "1";
        line.appendChild(name);
        line.appendChild(el("span", "", row.type === "dir" ? "" : fmtBytes(row.bytes || 0)));
        if (!SHARE_MODE) {
          const rename = el("button", "ghost", "改名");
          rename.style.cssText = "padding:2px 8px;font-size:11px";
          rename.onclick = (ev) => { ev.stopPropagation(); renameEntry(joinPath(path, row.name)); };
          const del = el("button", "ghost", "删除");
          del.style.cssText = "padding:2px 8px;font-size:11px;color:#f87171";
          del.onclick = (ev) => { ev.stopPropagation(); removeEntry(joinPath(path, row.name), row.type); };
          line.appendChild(rename);
          line.appendChild(del);
        }
        line.onclick = () => {
          const full = joinPath(path, row.name);
          if (row.type === "dir") browse(full);
          else { $("dlPath").value = full; downloadRemote(); }
        };
        list.appendChild(line);
      });
      if (!(res.items || []).length) list.appendChild(el("div", "hint", "（空目录）"));
    } catch (err) {
      list.innerHTML = '<div class="hint" style="color:var(--red);padding:10px 12px">' + err.message + "</div>";
    }
  }

  async function listWorkspace() {
    if (!state.current) return;
    browse($("lsPath").value.trim() || "/workspace");
  }

  /* ------------------------------------------------------------ share */
  function openShare(item) {
    state.current = item;
    $("shareSub").textContent = item.name;
    $("shareUrl").value = item.share_token
      ? location.origin + "/s/" + item.share_token
      : "";
    open("ovShare");
  }

  async function generateShare() {
    const btn = $("btnShare");
    btn.disabled = true;
    try {
      const result = await api("/api/sandboxes/" + state.current.id + "/share", { method: "POST" });
      $("shareUrl").value = result.url;
      toast("分享链接已生成", "ok");
      await loadList(true);
    } catch (err) { toast(err.message, "err"); }
    finally { btn.disabled = false; }
  }

  async function revokeShare() {
    try {
      await api("/api/sandboxes/" + state.current.id + "/share", { method: "DELETE" });
      $("shareUrl").value = "";
      toast("已撤销，旧链接立即失效", "ok");
      await loadList(true);
    } catch (err) { toast(err.message, "err"); }
  }

  /* ------------------------------------------------------------ logs */
  async function loadLogs() {
    const out = $("logOut");
    out.classList.remove("err");
    out.textContent = "读取中…";
    try {
      const result = await api("/api/logs?lines=300");
      out.textContent = result.text || "(暂无日志)";
      $("logSub").textContent = "最近 " + (result.count || 0) + " 行";
      out.scrollTop = out.scrollHeight;
    } catch (err) {
      out.classList.add("err");
      out.textContent = "读取日志失败：" + err.message;
    }
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
    } catch (e) {
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }
  }

  /* ------------------------------------------------------------ wiring */
  $("btnKey").onclick = () => { $("keyInput").value = state.apiKey; open("ovKey"); };

  $("btnCopyKey").onclick = async () => {
    const key = $("keyBody").value;
    if (!key) { toast("没有私钥", "err"); return; }
    await copyText(key);
    toast("私钥已复制", "ok");
  };
  $("btnCopyCmd").onclick = async () => {
    const cmd = $("keyCmd").value;
    if (!cmd) { toast("没有连接命令", "err"); return; }
    await copyText(cmd);
    toast("命令已复制", "ok");
  };
  $("btnCopyScript").onclick = async () => {
    const script = $("keyScript").value;
    if (!script.trim()) { toast("没有脚本", "err"); return; }
    await copyText(script);
    toast("脚本已复制，粘贴到终端回车即可", "ok");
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
    if (state.apiKey) toast("已保存 API Key", "ok");
  };
  $("btnNew").onclick = () => open("ovNew");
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
  $("btnLogCopy").onclick = async () => {
    const text = $("logOut").textContent || "";
    if (!text.trim()) { toast("还没有日志", "err"); return; }
    await copyText(text);
    toast("已复制 " + text.split("\n").length + " 行", "ok");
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
      state.histIdx = Math.min(state.history.length, state.histIdx + 1);
      $("termCmd").value = state.history[state.histIdx] || "";
    }
  });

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

  /* ------------------------------------------------------------ boot */
  if (SHARE_MODE) {
    $("btnNew").hidden = true;
    $("btnKey").hidden = true;
    $("btnLogs").hidden = true;
    $("btnStats").hidden = true;
    $("btnKeys").hidden = true;
    $("btnUpdate").hidden = true;
    document.title = "Sandbox · 分享";
    loadList();
    state.timer = setInterval(tick, 1000);
    state.refresh = setInterval(() => loadList(true), 20000);
  } else {
    if (!state.apiKey) {
      open("ovKey");
      setConn(false, "需要 API Key");
    } else {
      loadList();
      loadTemplates();
    }
    state.timer = setInterval(tick, 1000);
    state.refresh = setInterval(() => loadList(true), 15000);
  }
})();
