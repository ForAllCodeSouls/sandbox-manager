"""The console must not ship a half-wired feature.

1.9.1 extended the same feature with a palette entry (`按建议重建`), so the
fill path moved into `applyRecommendation()` that both doors call — two copies
would drift, and the palette one would skip the `/profile` read.

1.9.0 added the "资源建议" sheet: a static `#ovProfile` in index.html, a
`openProfile()`/`ensureOption()`/`fmtWindow()` trio in app.js, a `建议` button on
every card, `.prof-grid` styling in app.css, and a version bump. In practice the
easy failure is not a crash — it is *one third* of it landing: the markup merged
without the JS that fills it (dead button), or the JS merged against markup that
never arrived (`$("profSub")` is null → the click throws and the card looks fine
until someone presses it).

There is no JS test runner in this repo, so this file guards the seams between
the three static files plus the two version anchors. It reads the files as text
and checks the contracts both sides must honour; it never re-implements them.

Run: python3 tests/test_console_profile.py     (prints "N checks passed")
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"

HTML = (STATIC / "index.html").read_text(encoding="utf-8")
JS = (STATIC / "app.js").read_text(encoding="utf-8")
CSS = (STATIC / "app.css").read_text(encoding="utf-8")
MAIN = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
STORE = (ROOT / "app" / "store.py").read_text(encoding="utf-8")

CHECKS = 0
FAILED = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global CHECKS, FAILED
    CHECKS += 1
    if not ok:
        FAILED += 1
        print(f"FAIL  {name}  {detail}")


def attr(ident: str) -> bool:
    return f'id="{ident}"' in HTML


# --- the sheet exists, and it is a static overlay --------------------------
overlay = re.search(r'<div class="overlay" id="ovProfile">(.*?)\n\n', HTML, re.S)
check("index.html carries the #ovProfile overlay", overlay is not None)
body = overlay.group(1) if overlay else ""

check("it is a modal, sized for a sheet not a full page", 'class="modal"' in body)
check("it has the head/sub pair the JS writes into",
      attr("profSub") and "<h2>" in body)
check("it has the grid, the note and the notes list the JS fills",
      attr("profGrid") and attr("profNote") and attr("profNotes"))
check("the primary action is a real button id, not a data-close",
      'id="btnProfBuild"' in body and 'id="btnProfBuild" class="primary"' in body)
check("every dismiss target uses the shared data-close convention",
      body.count("data-close") >= 2 and 'id="btnProfBuild" data-close' not in body)

# --- app.js actually fills it ---------------------------------------------
for name in ("openProfile", "ensureOption", "fmtWindow", "renderProfile",
             "fetchProfile", "applyRecommendation", "rebuildFromProfile"):
    check(f"app.js defines {name}()", re.search(rf"function {name}\(", JS) is not None)

check("openProfile() asks the per-sandbox profile endpoint",
      '/api/sandboxes/" + encodeURIComponent(item.id) + "/profile' in JS)
check("the fetch failure path toasts instead of throwing into a blank sheet",
      "读取建议失败" in JS)
check("the build button is wired on click", '$("btnProfBuild").onclick' in JS)
check("the sheet and the palette share one fill function",
      JS.count('ensureOption($("fMem")') == 1 and "applyRecommendation(" in JS)
check("applyRecommendation fills, and closes the sheet instead of a bare submit",
      'close("ovProfile")' in JS.split("function applyRecommendation(", 1)[1].split("\n  }", 1)[0])

# Prefill, not submit: pressing the sheet's button must never create a sandbox
# behind the user's back, so createSandbox() may not be called from that handler.
handler = JS.split('$("btnProfBuild").onclick = () => {', 1)
check("there is a build-button handler to inspect", len(handler) == 2)
tail = handler[1].split("\n  };", 1)[0] if len(handler) == 2 else ""
check("the handler does not call createSandbox() itself", "createSandbox(" not in tail)
# 1.9.1 moved the filling into applyRecommendation(); the handler is now one call.
fill = JS.split("function applyRecommendation(", 1)
check("there is a shared fill function to inspect", len(fill) == 2)
fill_body = fill[1].split("\n  }", 1)[0] if len(fill) == 2 else ""
check("the fill function closes the sheet and opens the create form instead",
      'close("ovProfile")' in fill_body and 'open("ovNew")' in fill_body)
check("it fills name/ttl/mem/cpus fields",
      all(f'$("{f}")' in fill_body for f in ("fName", "fTtl", "fMem", "fCpus")))
check("the build button handler itself only delegates",
      "applyRecommendation(" in tail and "ensureOption(" not in tail)

# Suggested values often are not in the fixed <select> lists (768m, 1800s), so
# they must be appended before being selected — otherwise select.value = "768m"
# silently becomes "" and the form posts an empty memory limit.
check("ensureOption appends a missing <option> and reuses an existing one",
      'for (const opt of select.options)' in JS and "select.appendChild(opt)" in JS)
check("ensureOption is used for both selects, not just value assignment",
      'ensureOption($("fMem")' in JS and 'ensureOption($("fTtl")' in JS)

# --- the card entry point -------------------------------------------------
card_actions = JS.split("if (!SHARE_MODE) {", 1)
check("cards gate the admin actions behind !SHARE_MODE", len(card_actions) == 2)
actions = card_actions[1].split("const snap", 1)[0] if len(card_actions) == 2 else ""
check("a 建议 button sits in the card actions", '"建议"' in actions)
check("it calls openProfile(item), not a bare open()", "openProfile(item)" in actions)

# Palette door: it must go through /profile too, not invent numbers at render time.
check("the palette lists a rebuild-from-measurement command",
      '"按建议重建 · " + item.name' in JS)
check("that command is hidden in share mode",
      re.search(r'if \(!SHARE_MODE\) \{\s*cmds\.push\(\{\s*label: "按建议重建', JS) is not None)
# The function name alone proves nothing (its own definition contains it) — read
# the palette entry itself and require the call inside it.
pal_entry = JS.split('label: "按建议重建 · " + item.name', 1)
check("there is a palette entry block to inspect", len(pal_entry) == 2)
pal_body = pal_entry[1].split("});", 1)[0] if len(pal_entry) == 2 else ""
check("the palette entry runs rebuildFromProfile(item)", "rebuildFromProfile(item)" in pal_body)
check("the palette entry carries no create call of its own", "createSandbox(" not in pal_body)
check("rebuildFromProfile reads the endpoint before filling",
      "await fetchProfile(item)" in JS.split("async function rebuildFromProfile(", 1)[1].split("\n  }", 1)[0])

# --- styling --------------------------------------------------------------
# Deltas: three rows comparing the suggestion with the live quota. They are the
# actual decision, so they must be computed from both sides, not printed as "+".
check("app.js parses docker memory strings to compare quotas",
      "function parseMemory(" in JS and "1024 ** 3" in JS)
check("app.js phrases deltas as 省 / 多 / 持平", "function fmtDelta(" in JS
      and 'return "持平"' in JS and '"省 "' in JS)
check("cpu and memory deltas compare both sides",
      'fmtDelta(Number(rec.cpus), Number(item.cpus)' in JS
      and 'fmtDelta(parseMemory(rec.memory), parseMemory(item.memory), "MiB")' in JS)
# TTL is seconds in the payload but people think in minutes; the row must convert,
# and both sides must go through the same conversion.
check("ttl delta is expressed in minutes from both sides",
      'fmtDelta(Math.round(Number(rec.ttl) / 60),' in JS
      and 'Math.round(ttlLeft / 60)' in JS
      and '"分钟")' in JS)
# The list payload has `ttl_remaining`, never `ttl`; reading the latter made NaN,
# NaN made `!diff` true, and the row claimed "持平" while comparing nothing.
check("the ttl row compares against ttl_remaining, the key the API sends",
      "item.ttl_remaining" in JS and "Number(item.ttl)" not in JS)
check("a permanent sandbox has no ttl row to show",
      "item.permanent ? null" in JS)
check("fmtDelta refuses non-finite input instead of calling it 持平",
      "Number.isFinite(next)" in JS and "Number.isFinite(now)" in JS)
# 1.9.5: `status: running` does not mean the thing inside still answers. The row
# must be gated on the server saying something at all (`data.status`), and an
# unhealthy box must be the amber "rebuild is cheaper", not a silent blank.
check("the sheet shows the sandbox's health next to its quota",
      'row("现在状态"' in JS and "data.health" in JS)
check("the health row only appears when the server reports a status",
      "if (data.status) {" in JS)
check("every healthcheck verdict has its own sentence",
      all(v in JS for v in ('healthy: [', 'unhealthy: [', 'starting: [', 'unknown: [')))
check("an unhealthy sandbox is amber, not red and not silent",
      '重建更划算）", "warn"]' in JS)
check("a non-running status falls back to 已停止 instead of a blank cell",
      '"已停止"' in JS)
check("tone() maps 省 to good and everything else to warn",
      'delta.indexOf("省") === 0 ? "good" : "warn"' in JS)
check("the not-measured note reads the threshold from the server",
      "data.min_samples" in JS and "还差 " in JS)
check("the sample threshold is never hard-coded in the console", "min_samples = 3" not in JS)

# 1.9.6: the same verdict, one level up — on the card, so nobody has to open a
# sandbox to find out it is sick. Only `unhealthy` earns a chip; a chip that is
# always present is a chip nobody reads.
check("a card only chips the one verdict that means 'go look'",
      'item.health === "unhealthy"' in JS and "健康检查失败" in JS)
check("the chip links to the sheet that explains what to do",
      "sick.onclick = () => openProfile(item)" in JS)
check("the unhealthy chip is amber, like every other look-at-this",
      ".chip.bad {" in CSS and "var(--amber)" in CSS)

check("app.css styles the grid", ".prof-grid {" in CSS and ".prof-grid .k {" in CSS)
check("delta colours exist and are not red", ".prof-grid .v.good" in CSS
      and ".prof-grid .v.warn" in CSS and ".prof-grid .v.danger" not in CSS)
check("the highlighted recommended row has its own hook", ".prof-grid .v.strong" in CSS)
check("notes list and note paragraph are styled",
      ".prof-notes {" in CSS and ".prof-note {" in CSS)
check("a phone keeps two columns; only a tiny screen stacks them",
      "@media (max-width: 340px)" in CSS
      and ".prof-grid { grid-template-columns: 1fr;" in CSS)

# --- version anchors ------------------------------------------------------
# Bump these three numbers together or the console ships a cached bundle: the
# version the API reports, and the ?v= cache-buster on both static assets.
check("main.py reports 1.12.0", 'version="1.12.0"' in MAIN and '"version": "1.12.0"' in MAIN)
_versions = set(re.findall(r'version="([^"]+)"', MAIN)) | set(
    re.findall(r'"version":\s*"([^"]+)"', MAIN))
check("no older version string is left in main.py", _versions <= {"1.12.0"}, str(sorted(_versions)))
check("index.html pins ?v=278 on both assets",
      "app.css?v=278" in HTML and "app.js?v=278" in HTML)
check("no older ?v= is left behind",
      all(v not in HTML for v in ("?v=277", "?v=269", "?v=268", "?v=267", "?v=260", "?v=259", "?v=258", "?v=257", "?v=256", "?v=255", "?v=254", "?v=253", "?v=252", "?v=251", "?v=250", "?v=249", "?v=248", "?v=247", "?v=246", "?v=245", "?v=244", "?v=243", "?v=242", "?v=241", "?v=240", "?v=239", "?v=238", "?v=237", "?v=236", "?v=235", "?v=234", "?v=233", "?v=232", "?v=231", "?v=230", "?v=229", "?v=228", "?v=227", "?v=226", "?v=225", "?v=220", "?v=219", "?v=218", "?v=217", "?v=216", "?v=215", "?v=214", "?v=213", "?v=212", "?v=211", "?v=209", "?v=208", "?v=207", "?v=206", "?v=205", "?v=204", "?v=203", "?v=202", "?v=201", "?v=200", "?v=199", "?v=197")))

# 1.9.15: the anchor line under the audit verdict. Three seams: the div exists,
# app.js fills it from the cheap endpoint, and every state the API can return has
# a label (an unlabelled one renders as "锚点 <state>" — honest, but a state added
# server-side without a label is exactly the half-wired feature this file exists
# to catch). The chain walk stays on the explicit button.
ANCHOR_STATES = ("match", "mismatch", "behind", "trimmed", "missing", "disabled")
check("index.html has the anchor line", 'id="auditAnchorLine"' in HTML)
check("app.js asks the cheap endpoint, not /api/audit/verify",
      'api("/api/audit/anchor")' in JS)
for _state in ANCHOR_STATES:
    check(f"app.js labels the `{_state}` anchor state", f"{_state}: [" in JS)
# 1.9.23: a repair that deletes rows/containers/volumes must say so in the UI,
# both in the click verdict and in the unattended-repair line on the main table.
check("app.js reads the repair detail", JS.count("repair_detail") >= 2)
check("app.js has a sentence builder for it", "function repairSentence(" in JS)
check("the repair verdict names what went", "修好了：" in JS and "repairSentence" in JS)
check("the automatic-repair line names what went", "刚修复：" in JS)

# 1.9.24: `repaired: true` only means the pass ran. When docker dies between the
# read pass and the sweeps, the console must say "没修全" instead of "修好了".
check("app.js reads the skipped work", "repair_incomplete" in JS and "skipped" in JS)
check("app.js has a sentence builder for the skips", "function skippedSentence(" in JS)
check("the repair verdict admits an incomplete run", "没修全：" in JS)
check("the automatic-repair line admits a half run", "修了一半：" in JS)

# 1.9.25: startup runs the same three passes and now seeds the summary. The line
# must say the reading came from boot, not from a repair the operator just ran.
check("app.js knows where the reading came from", 's.origin === "startup"' in JS)
check("...and words a boot cleanup as such", "启动时清掉了：" in JS)
check("...and a clean boot reading", "启动时查过：一致" in JS)

# 1.9.26: the line now says how old the reading is, and turns amber when the GC
# loop looks stuck -- "一致" from 40 minutes ago is not reassurance, it is unknown.
check("app.js measures the age of the reading", "function driftAge(" in JS and "checked_at" in JS)
check("...and decides when it is too old", "function driftStale(" in JS)
check("...and says so in words", "巡检可能卡住了" in JS)
check("...and marks the row for the amber tone", '? "warn" : ""' in JS and "var(--amber)" in JS)
# 1.9.27: "off" is a setting, not "every zero seconds". With SANDBOX_DRIFT_CHECK=0
# the panel must not print a 0-minute interval nor keep shouting that the loop is
# stuck -- there is no loop to be stuck.
check("...and stays quiet when automatic checks are off",
      "if (!every) return false;" in JS)
check("...saying off instead of 每 0 分钟", "自动巡检已关闭" in JS
      and "自动巡检已关闭，点「自检漂移」可以现在扫" in JS)
# 1.9.28: a row docker would not describe is kept, but it is not proof of a clean
# host -- the console says how many and goes amber instead of quietly saying 一致.
check("...and says how many records it could not look at",
      "条记录没查成（docker 报错），按现状算" in JS)
# 1.9.30: one empty/error look for every panel, severity-sized toasts, and no
# browser-native confirm left to look like a different product on a phone.
check("empty and failed panels share one look",
      "function emptyBox(" in JS and "function failedBox(" in JS
      and "empty-box" in JS)
check("...as a block, because these panels are divs, not <table>",
      ".empty-box {" in CSS and "empty-row" not in JS)
check("...and inside a real table too, not a second style",
      "ftable-empty err" not in JS and "td.appendChild(failedBox(" in JS)
check("...instead of fifteen inline paddings", "padding:10px 6px" not in JS)
check("a red toast stays long enough to read",
      'kind === "err" ? 6000' in JS and "hold - 400" in JS)
check("warnings are amber, not silent",
      ".toast.warn" in CSS and "var(--amber)" in CSS)
# 1.9.31: a slow panel says it is loading, and only when it has nothing to keep.
check("a waiting panel says so", "function loadingBox(" in JS and "function beginLoad(" in JS
      and ".empty-box.loading" in CSS and "animation: spin" in CSS)
check("...but a refresh does not blink the rows it already has",
      "if (!container.firstElementChild) container.replaceChildren(loadingBox(" in JS)
check("...and the ring stops for prefers-reduced-motion",
      ".empty-box.loading p::before { animation: none;" in CSS)

# 1.9.32: a slow button owns itself until its request settles.
check("a busy button cannot be clicked twice",
      "function withBusy(" in JS and 'btn.dataset.busy === "1"' in JS)
check("...and it goes back to how it started",
      "const wasDisabled = btn.disabled;" in JS and "btn.disabled = wasDisabled;" in JS)
check("...with the maintenance panel wired through it",
      JS.count("withBusy($(\"btn") >= 9)
check("a held button shows progress, not unavailability",
      'button[aria-busy="true"] { cursor: progress; }' in CSS)

# 1.9.33: card actions follow the same rule, and the confirm sits inside it.
_BULK_AT = JS.index("/* ------------------------------------------------------------ bulk */")
_ACTIONS = JS[JS.index("function toggleFreeze"):_BULK_AT]
check("freeze / renew / destroy all hold their own button",
      _ACTIONS.count("return withBusy(btn, ") == 3 and
      '"解冻中…"' in _ACTIONS and '"续期中…"' in _ACTIONS and '"销毁中…"' in _ACTIONS)
check("...and 销毁 cannot ask twice",
      _ACTIONS.count('askText(\n        "销毁 "') == 1 and
      _ACTIONS.index("withBusy(btn, \"销毁中…\"") < _ACTIONS.index('askText(\n        "销毁 "'))
check("...with no leftover hand-rolled disable in those three",
      "btn.disabled" not in _ACTIONS and "btn.textContent" not in _ACTIONS)

# 1.9.34: an emptied box must be able to clear a note or a label set. Before
# this, null meant both "cancelled" and "typed nothing", so 「留空则清除」 lied.
check("the text box can tell cancelled from emptied",
      "allowEmpty" in JS and 'allowEmpty ? "" : null' in JS)
check("...and Enter honours it too",
      "done(input.value.trim() || (allowEmpty ? \"\" : null));" in JS)
check("...and askText passes the flag through",
      "function askText(body, value, allowEmpty)" in JS)
check("...and the two 留空则清 callers ask for it",
      'item.note || "", true)' in JS and "labelsToText(item.labels), true)" in JS)

# 1.9.35: the jobs table used to cut itself off at forty rows with no pager and no
# hint, and the audit panel could never look older than its newest page -- while
# "导出 CSV" reused the same query and stopped at the page size. One pager, a
# server-side offset, and an export that carries only the filters.
check("one pager builder, no per-list copies",
      "function pagerBar(" in JS and JS.count("pagerBar({") >= 2)
check("...with 上/下页, a jump box and a page size",
      '"上一页"' in JS and '"下一页"' in JS and 'jump.placeholder = "页码"' in JS
      and "PAGE_SIZES" in JS)
check("...and it says which page of how many",
      '" / " + pages + " 页"' in JS and "Math.ceil(total / pageSize)" in JS)
check("...and the pager does not vanish when one page swallows the list",
      "if (matched.length > PAGE_SIZES[0]) {" in JS
      and "if (total > PAGE_SIZES[0]) {" in JS)
check("the jobs table pages instead of truncating",
      "const rows = matched.slice((page - 1) * size, page * size);" in JS
      and "slice(0, 40)" not in JS)
# 1.9.51 moved the two statements into runJobFilter(), because the empty card
# changes the filter too and a second copy would forget the page reset.
check("a filter change goes back to page one",
      "jobsView.filter = key;" in JS and "jobsView.page = 1;" in JS
      and JS.count("jobsView.filter = key;") == 1
      and "jobsView.filter = f.key;" not in JS)
# 1.9.51: 1.9.48's lesson, one panel over. On 失败 the subtitle still counted all
# thirty-two jobs and showed two; and the empty card said "这个状态暂时没有任务"
# without naming the state or offering the way back (the chip is off-screen at 320).
check("the jobs subtitle counts what the filter matched",
      '"只看「" + jobFilterLabel(jobsView.filter) + "」" + matched.length + " 条"' in JS)
# The subtitle has joined [2, "个任务"] with " · " since 1.9.35, so it read
# "2 · 个任务 · 平均 2m" on every refresh -- right number, wrong sentence.
check("the total and its unit are one piece, not two statistics",
      '((summary && summary.total) || all.length) + " 个任务"' in JS
      and 'all.length, "个任务"]' not in JS)
check("the empty jobs card names the state in words",
      "function jobsEmptyBox()" in JS
      and '"当前在看：状态 " + jobFilterLabel(jobsView.filter)' in JS)
check("...and carries the way back out of it",
      'el("button", "tiny", "看全部任务")' in JS and 'runJobFilter("all");' in JS)
check("...through the same one filter setter the bar uses",
      "function runJobFilter(" in JS and "btn.onclick = () => runJobFilter(f.key);" in JS)
check("'all' still means 'nothing is being filtered'",
      'if (jobsView.filter === "all") {' in JS
      and '"还没有后台任务。"' in JS)
check("the chip bar says which chip is on, not just which is coloured",
      'btn.setAttribute("aria-pressed", jobsView.filter === f.key ? "true" : "false")' in JS)
check("the audit panel asks for a page, not just a limit",
      '"offset=" + auditView.offset' in JS and 'offset: int = Query(default=0' in MAIN)
check("a filter change resets the audit offset", "auditView.offset = 0;" in JS)
check("the export carries the filters and not the page",
      'api("/api/audit/export?format=csv" + (filters ? "&" + filters : "")' in JS
      and '"/api/audit/export?format=csv&" + auditQuery()' not in JS)
check("the backend counts what matches, for the pager",
      "audit_tail(limit, actor, req, since=since, until=until," in MAIN
      and "total = manager.store.audit_count(" in MAIN)
check("the pager wraps instead of overflowing on a phone",
      ".pager {" in CSS and "flex-wrap: wrap" in CSS
      and re.search(r"@media \(max-width: 420px\) \{\s*\.pager", CSS) is not None)
check("a paging control that cannot be used looks disabled",
      ".pager button:disabled { opacity: .45; cursor: not-allowed; }" in CSS)

# 1.9.36: one time format, and it has to say which day. A bare "14:22:31" on the
# audit panel made yesterday and today read the same, in the one panel whose
# filter is a time window.
check("one time helper, not a bare clock in every cell",
      "function whenText(" in JS and "function clockTime(" not in JS
      and JS.count("whenCellTag(") >= 3)
check("...that names today, yesterday and older",
      '"昨天 " + hm' in JS and "d.getFullYear() === now.getFullYear()" in JS)
check("...with the exact stamp and the relative time on hover",
      "function fullStamp(" in JS and "fullStamp(seconds) + \" · \" + agoLabel(delta)" in JS)
check("...and a column can keep its own hint in that tooltip",
      'whenCellTag(el("td", "num"), row.ts, "点击复制请求号")' in JS)
check("sizes switch units instead of saying 1200 KB",
      "function kbLabel(" not in JS and "fmtBytes(blob.size)" in JS)

# 1.9.37: cut text must be reachable without a mouse. Hover-only `title` was the
# whole story on a phone, where a failed job's error is exactly what you open the
# panel to read.
check("one read overlay, reused by every clipped cell",
      "function askRead(" in JS and JS.count("askRead(") >= 2)
check("...that can be copied and dismissed",
      '"复制全文"' in JS and 'e.key === "Escape"' in JS and ".readbox {" in CSS)
check("truncation cuts at a word, not mid-token", "function clip(" in JS and "…" in JS
      and "head.lastIndexOf" in JS)
check("one helper decides clipped-or-not", "function longText(" in JS
      and "if (s.length <= limit) return span;" in JS)
check("the failed job's error is no longer cut and left there",
      "job.error.slice(0, 60)" not in JS and "longText(job.error, 60" in JS)
check("the audit path can be read in full",
      "longText(row.path || \"—\", 44" in JS
      and ".stat-table .path-cell .clip {" in CSS)
check("a long note unfolds instead of being clamped at two lines",
      ".note.unfold" in CSS and "longText(item.note, 120" in JS)
check("reading a note does not open the editor",
      "more.onclick = (ev) => {" in JS and "ev.stopPropagation();" in JS)

check("a phone gets labels, not seven squeezed columns",
      "@media (max-width: 640px)" in CSS and "#auditTable td::before" in CSS
      and "content: attr(data-label)" in CSS)
check("...from one label list, so header and phone cannot drift",
      JS.count("AUDIT_LABELS.forEach") == 2 and "AUDIT_LABELS = [" in JS)
check("the jobs table stacks too, error and 全文 on their own line",
      "#jobsTable tr.jobs-head { display: none; }" in CSS
      and "grid-template-columns: auto auto 1fr auto" in CSS)
# 1.9.38: 320px is also a phone. A minmax() floor of 330px cannot shrink, so the
# whole page was 30px wider than the screen it was read on.
check("the card grid floor can shrink on a narrow screen",
      "minmax(min(330px, 100%), 1fr)" in CSS
      and "repeat(auto-fill, minmax(330px, 1fr))" not in CSS)
check("API keys stacks too, so 吊销 is inside its own dialog",
      "#keyTable td::before" in CSS and "content: attr(data-label)" in CSS
      and "KEY_LABELS" in JS)
check("...and its time went through the shared formatter",
      "new Date(row.last_used_at * 1000).toLocaleString()" not in JS
      and "whenCellTag(el(\"td\", \"num\"), row.last_used_at)" in JS)
check("reading links are a thumb-sized target on a phone",
      "button.tiny.link { min-height: 28px;" in CSS)
# 1.9.52: two pieces of text on the key panel are meant to leave the browser --
# the key that is shown once, and the prefix a 401 in the log is matched against.
# Both are one click now, through one helper, with the shared success toast.
check("one copy button helper, used by both places",
      "function copyBtn(text, what, cls, label)" in JS and JS.count("copyBtn(") == 3)
check("...that actually writes to the clipboard and says so",
      "copyAndSay(text, " in JS and 'toast("已复制" + what' not in JS
      and "已复制" in JS)
check("the freshly minted key can be copied without selecting it by hand",
      'copyBtn(res.key, "这串 key")' in JS
      and '$("newKeyBox").appendChild(el("code", "key-code", res.key))' in JS)
check("...and the sentence that says 只显示这一次 sits next to that button",
      "newkey-note" in JS and 'el("span", "", "只显示这一次，复制保存好：")' in JS)
check("...with the key styled by a rule, not twenty inline characters",
      ".key-code {" in CSS and "code.style.cssText" not in JS)
check("...selectable in one gesture and wrapping at 320",
      "user-select: all" in CSS
      and "word-break: break-all" in CSS.split(".key-code {")[1].split("}")[0])
check("the prefix in the key table is a copy door",
      'copyBtn(row.prefix, "前缀 " + row.prefix, "link key-prefix", row.prefix)' in JS
      and "已复制" in JS)
check("...that wears the value's own text, not the word 复制 four times",
      'label || "复制"' in JS and "key-prefix" in CSS)
check("...that says what the prefix is for", "日志和审计里用它认这把 key" in JS)
check("...and stands out only on hover, like every other value-length link",
      "button.tiny.link.key-prefix {" in CSS and "button.tiny.link.key-prefix:hover" in CSS)
check("a row with no prefix says so instead of printing null",
      'preCell.textContent = "—";' in JS)
# 1.9.53: `copyText()` returned nothing, so every caller toasted 已复制 whether the
# clipboard took it or not -- on a plain-http LAN address the Clipboard API is
# refused, and the console then told you to paste an empty clipboard.
check("the copy helper reports whether it worked",
      "async function copyText(text)" in JS
      and JS.count("return true;") >= 1)
check("...including the textarea fallback's own verdict",
      'took = document.execCommand("copy") !== false;' in JS)
check("...and removes the helper node even when the command throws",
      "area.remove();" in JS and "} catch (e2) {" in JS)
check("one place turns that verdict into words",
      "async function copyAndSay(text, said)" in JS
      and 'toast("复制没成功，请手动选中再复制", "err")' in JS)
check("no caller talks to the clipboard behind its back",
      JS.count("copyText(") == 2 and JS.count("copyAndSay(") >= 8)
check("a long dialog title wraps instead of breaking mid-word",
      ".modal-head h2 { white-space: nowrap; }" in CSS)

# 1.9.54: the card buttons each act on one sandbox, so "freeze the four boxes CI
# left behind" was four clicks and four dialogs. A tick square per card plus one
# bar under the filter is the smallest thing that answers "which ones, and do it
# to all of them" -- as long as the bar never offers a step that would hit
# nothing, and never deletes anything without naming it first.
check("index.html carries the bulk bar with one button per action",
      'id="bulkBar"' in HTML
      and all(f'id="bulk{name}"' in HTML
              for name in ("Renew", "Freeze", "Thaw", "Kill", "Clear", "Count")))
check("the bar is hidden until something is picked", 'id="bulkBar" class="bulkbar" hidden' in HTML)
check("every card grows a tick square that knows its sandbox",
      'el("button", "pick", "")' in JS
      and 'pick.dataset.pick = item.id;' in JS
      and 'pick.setAttribute("aria-pressed", on ? "true" : "false");' in JS)
check("...and the square is painted back from state after a poll rebuilds the card",
      "picked: {}," in JS and "const on = !!state.picked[item.id];" in JS)
check("a share link never shows the square at all",
      "if (!SHARE_MODE) {" in JS.split('el("button", "pick", "")')[0][-400:])
check("picking paints the squares from state, not the whole grid",
      "function pickSandbox(id, on)" in JS
      and "function paintPicks()" in JS
      and 'document.querySelectorAll("button.pick[data-pick]")' in JS)
check("...through one painter, so twelve ticks and one tick agree",
      JS.count("paintPicks();") >= 3)
# 1.9.76: still dropped, but no longer in silence -- see the pickedGone checks below.
check("an id the poll no longer returns is dropped from the count",
      "if (item) { out.push(item); return; }" in JS and "delete state.picked[id];" in JS)
check("each action only counts the sandboxes it can actually reach",
      'if (kind === "renew") return !!item.expires_at;' in JS
      and 'if (kind === "freeze") return item.status !== "paused";' in JS
      and 'if (kind === "thaw") return item.status === "paused";' in JS)
check("...and the short count is written into the label",
      'btn.textContent = n && hit !== n ? label + " " + hit : label;' in JS
      and "btn.disabled = !hit;" in JS)
check("...and a step that would hit nothing is hidden, not a greyed 0",
      "btn.hidden = !hit;" in JS)
check("bulk destroy names the boxes before it deletes anything",
      "if (!(await askConfirm(" in JS and '"全部销毁"' in JS
      and 'items.slice(0, 5)' in JS)
check("the batch runs one request at a time, not twelve at once",
      "for (const item of items) {" in JS and "delete state.picked[item.id];" in JS)
check("a half-failed batch says how many failed, not a wall of names",
      '" 台没成" + tail, "warn");' in JS and "failed.join(" not in JS.split("function bulkSay")[1][:600])
check("clearing the selection unpresses every square on screen",
      "function bulkClear()" in JS
      and "state.picked = {};" in JS.split("function bulkClear()")[1][:1400]
      and "paintPicks();" in JS.split("function bulkClear()")[1][:1400])
check("the bar wraps instead of overflowing on a phone",
      ".bulkbar {" in CSS and "flex-wrap: wrap" in CSS.split(".bulkbar {")[1].split("}")[0])

# 1.9.55: ten boxes need the same `owner=客户A` far more often than ten dialogs.
# Two rules make a bulk edit safe: it merges (never replaces) what a box already
# carries, and it says how many keys it wrote instead of a bare 已保存.
check("the bulk bar carries 标签 and 备注 next to the lifecycle buttons",
      'id="bulkLabel"' in HTML and 'id="bulkNote"' in HTML)
check("bulk labelling merges into each box's own labels",
      "json: { labels: Object.assign({}, item.labels || {}, add) }" in JS)
check("...refuses a key the server would refuse, before sending anything",
      '/^[A-Za-z0-9_.-]{1,32}$/.test(k)' in JS.split("async function bulkLabels")[1][:1400]
      and '"标签名只能用字母、数字、点、横线或下划线：" + bad' in JS)
check("...and says nothing happened when the box was left blank",
      '"没有要加的标签"' in JS)
check("bulk 备注 asks before it wipes notes off several boxes at once",
      "原有的备注会被清空，继续？" in JS and "async function bulkNote" in JS)
check("...and does not ask when none of them had a note",
      '"这些沙箱本来就没有备注"' in JS)
check("one loop and one sentence serve every bulk action",
      "async function bulkEach(items, btn, label, fn)" in JS
      and "function bulkSay(done, failed, verb, kept, undo)" in JS)
check("...so a half-failed label pass keeps the box that refused, by name",
      "failed.push({ name: item.name || item.id, id: item.id, err: err.message });" in JS
      and "if (out.failed.length) pushReport(verb, out.failed);" in JS)
check("...and the loop is still one request at a time",
      "for (const item of items) {" in JS.split("async function bulkEach")[1][:600])

check("the tick square has a 22px box and a wider hit area",
      "button.pick {" in CSS and "button.pick::before" in CSS
      and 'button.pick[aria-pressed="true"] {' in CSS)

# 1.9.58: the filter is a question asked once. It is remembered per tab, said out
# loud when it comes back, and doubles as a selection ("pick the twelve that
# match") so the bulk bar from 1.9.54 can act on what you just filtered to.
check("the filter lives in sessionStorage, not localStorage",
      'const FILTER_KEY = "sbx_filter";' in JS
      and "sessionStorage.setItem(FILTER_KEY" in JS
      and "sessionStorage.removeItem(FILTER_KEY)" in JS
      and "localStorage.setItem(FILTER_KEY" not in JS)
check("...and a storage that throws is not a broken console",
      "function readFilter()" in JS and "catch (e) { return \"\"; }" in JS)
check("every way of changing the filter goes through setFilter()",
      "function setFilter(text)" in JS
      and JS.count("state.filter = ") == 2)
check("...including the label chip, the empty-state clear and Esc",
      'chip.onclick = () => setFilter(key + "=" + value);' in JS
      and "if (state.filter) setFilter(\"\");" in JS
      and JS.count("setFilter(\"\")") >= 3)
check("a restored filter says so, because a short list otherwise looks broken",
      'restoredToast("筛选", [kept], () => setFilter(""));' in JS)
check("the filterbar offers to tick everything it shows",
      'id="btnPickShown"' in HTML and "function pickShown()" in JS)
check("...and the same button offers the way back out",
      '"取消勾选这 " + ids.length + " 台"' in JS)
check("...counting exactly what the filter shows, not the whole list",
      "function shownIds()" in JS
      and "function shownIds()" in JS.split("function renderPickShown")[0])
check("...and it is only there while a filter is actually on",
      "btn.hidden = !query || !ids.length;" in JS)

# 1.9.58: picks outlive the filter that made them. Narrow the filter afterwards
# and the bar still counts a box that is not on screen -- 销毁 would take
# something you can no longer see. So the bar counts them out loud, can drop
# just those, and can list all names without hovering.
check("the bar says when part of the selection is off screen",
      'id="bulkAway"' in HTML and '"· 其中 " + away.length + " 台被筛选藏住了"' in JS)
check("...and offers to drop exactly those, by name in the tooltip",
      'id="bulkDropAway"' in HTML
      and '"放掉看不见的 " + away.length + " 台"' in JS
      and "away.map((s) => s.name).join(\"、\")" in JS)
check("...which only ever deletes picks, never the boxes themselves",
      "function bulkDropAway()" in JS
      and JS.split("function bulkDropAway()")[1][:260].count("fetch") == 0
      and JS.split("function bulkDropAway()")[1][:260].count("api(") == 0)
check("the one irreversible confirm also names what is off screen",
      "其中 \" + away.length + \" 台当前筛选看不到（" in JS)
check("「已选 N 台」can be read out as names, not hovered",
      'id="bulkPeek"' in HTML and "function bulkPeek()" in JS
      and "askRead(" in JS.split("function bulkPeek()")[1][:300])

# 1.9.58: forty cards down, the bar that owns the selection is above the fold.
# The pill reports the count and takes you back to that one bar -- it is not a
# second toolbar (a second copy of 销毁 that far from the list would be worse).
check("a floating pill admits a selection is still held off screen",
      'id="pickPill"' in HTML and '已选 <b>0</b> 台<span class="pick-names"></span> ↑' in HTML)
check("...and it carries the name, not just the number",
      'tail.textContent = n ? " · " + names[0] + (n > 1 ? " 等" : "") : "";' in JS
      and "const names = items.map((s) => s.name || s.id);" in JS)
check("...with the whole list kept for the tooltip and the screen reader",
      'const list = n ? "已选 " + n + " 台：" + names.join("、") : "";' in JS
      and 'pill.setAttribute("aria-label", (list || "没有勾选") + "，回到批量条");' in JS)
check("...capped, so a big tick cannot grow it across the page",
      ".pick-pill .pick-names {" in CSS and "max-width: 16ch;" in CSS
      and "text-overflow: ellipsis;" in CSS)
check("...tighter still where the phone is narrowest",
      ".pick-pill .pick-names { max-width: 9ch; }" in CSS)
check("...driven by an IntersectionObserver, not a scroll handler",
      "new IntersectionObserver(" in JS and "io.observe($(\"bulkBar\"))" in JS
      and "addEventListener(\"scroll\", () => renderPickPill" not in JS)
check("...hidden whenever the bar itself is on screen",
      "pill.hidden = !n || barInView;" in JS)
check("...and clicking it scrolls to the bar instead of duplicating its buttons",
      "function pickPillGo()" in JS
      and "bar.scrollIntoView({ block: \"center\"" in JS
      and "focus({ preventScroll: true })" in JS)
check("...respecting reduced motion",
      "(prefers-reduced-motion: reduce)" in JS.split("function pickPillGo()")[1][:300])
check("...and it sits under dialogs and above content, never over a toast",
      ".pick-pill {" in CSS and "position: fixed" in CSS.split(".pick-pill {")[1].split("}")[0]
      and "z-index: 90" in CSS.split(".pick-pill {")[1].split("}")[0])

# 1.9.59: a batch of ten that half-fails used to dump every name into one toast
# that vanished in two seconds. Now the toast says the count, the bar keeps a
# button saying how many are pending, and the reason for each is a copyable list.
check("a failed row keeps name, id and reason apart instead of gluing them",
      "failed.push({ name: item.name || item.id, id: item.id, err: err.message });" in JS)
check("the bar grows a button only while some boxes are still undone",
      'id="bulkFail"' in HTML and "btn.hidden = !rows.length;" in JS
      and "function renderBulkFail()" in JS)
check("...and the button carries the number, so a half-failed batch never reads clean",
      '"看没成的 " + rows.length + " 台"' in JS)
check("...opening one copyable block: name, id, then the reason under it",
      "function bulkFailText()" in JS
      and 'r.name + "（" + r.id + "）\\n    " + r.err' in JS
      and "askRead(" in JS.split("function bulkFailShow()")[1][:1400])
check("...and only an empty tick asks before dropping one report",
      "if (!state.reports.length) return;" in JS.split("function bulkClear()")[1][:1400]
      and "state.reports.shift();" in JS.split("function bulkClear()")[1][:1400]
      and "renderBulkFail();" in JS.split("function bulkClear()")[1][:1400])
check("the floating pill carries the same news as one amber dot",
      "pill.classList.toggle(\"has-fail\", !!bad);" in JS
      and ".pick-pill.has-fail::after" in CSS)

# 1.9.60: reading the report almost always ends in "so try those again". The
# move lives in the report itself, as one more footer button on the same dialog
# style -- no second kind of modal, and no re-ticking ten squares by hand.
check("the read-only dialog can carry extra footer buttons",
      "function askRead(title, text, actions)" in JS
      and "(actions || []).forEach((a) => {" in JS
      and "b.onclick = () => a.run(done);" in JS)
check("...which every existing caller still gets without asking for them",
      JS.count("askRead(") >= 4 and "actions || []" in JS)
check("the failure report offers to tick exactly those boxes back",
      "function repickFailed()" in JS and "run: (close) => { close(); repickFailed(); }" in JS)
check("...counting only the ones still in the list, out loud",
      "const alive = new Set(state.list.map((s) => s.id));" in JS
      and '" 台已经不在列表里"' in JS)
check("...and it replaces the selection instead of adding to it",
      JS.split("function repickFailed()")[1][:400].count("state.picked = {};") == 1)
check("...then repaints every square and the bar in one go",
      all(k in JS.split("function repickFailed()")[1][:700] for k in
          ("paintPicks();", "renderBulkBar();", "renderPickShown();", "renderPickPill();")))
check("...and a three-button footer wraps instead of touching the edges",
      "flex-wrap: wrap" in CSS.split(".modal-foot {")[1].split("}")[0])

# 1.9.61: after a batch the tick used to stay exactly as wide as before -- ten
# boxes ticked, eight already renewed, and the next press repeats that work.
# Every action now ends the same way: store, re-read, narrow the tick, say one line.
check("every bulk action ends through one wrapper",
      "async function bulkWrap(out, verb, undoOf)" in JS
      and JS.count("await bulkWrap(out") == 3
      and JS.count("bulkSay(") == 2)
check("...which narrows the tick to what still needs doing",
      "function settlePicks()" in JS
      and "const keep = rows.filter((r) => alive.has(r.id));" in JS
      and JS.split("function settlePicks()")[1][:600].count("state.picked = {};") == 1)
check("...only after the list has been re-read, so it counts what still exists",
      "await loadList(true);\n    const kept = settlePicks();" in JS)
check("a clean batch lets the selection go and says so",
      "，勾选已放开" in JS)
check("...a half-failed one keeps the rest ticked and says which",
      "（还勾着的就是这 " + '" + rest + "' in JS)
check("the bar outlives the selection when something refused",
      "bar.hidden = !n && !ghost && !(state.bulkFail || []).length;" in JS)
check("...but 「看名单」about nothing is not offered",
      '$("bulkPeek").hidden = !n;' in JS)
check("...nor the three actions that can only scold an empty selection",
      '["bulkLabel", "bulkNote", "bulkKill"].forEach((id) => { $(id).hidden = !n; });' in JS)

# 1.9.62: 冻结/解冻/标签/备注 are all reversible, and until now the only way back
# was to remember what each box looked like before. A clean batch now says so on
# its own toast, with the one button that undoes it. 销毁 never offers one, and a
# half-failed batch does not either (undoing half of a mess is a third mess).
check("a toast can carry one action",
      "function toast(message, kind, action)" in JS
      and 'el("button", "toast-act", action.label)' in JS
      and "e.stopPropagation();\n        node.remove();\n        action.run();" in JS)
check("...and it stays long enough to be a decision, not a notice",
      "const hold = action ? Math.max(base, 9000) : base;" in JS)
check("the batch loop hands back what actually went through",
      "ok.push(item);" in JS and "return { done: done, failed: failed, ok: ok };" in JS)
check("a clean, reversible batch offers 撤销 on that sentence",
      'undo = { label: "撤销", run: () => runUndo() };' in JS
      and "if (undoOf && out.ok.length && !out.failed.length) {" in JS)
check("...but a half-failed one does not", "} else {\n      state.lastUndo = null;" in JS)
check("冻结与解冻互为撤销，各自回到原状态",
      'kind === "freeze" ? "/thaw" : "/freeze"' in JS)
check("标签的撤销写回每台自己的旧映射，而不是删掉这几个键",
      "rows: ok.map((s) => ({ id: s.id, name: s.name || s.id, was: s.labels || {} }))," in JS)
check("...备注同理",
      'rows: ok.map((s) => ({ id: s.id, name: s.name || s.id, was: s.note || "" })),' in JS)
check("撤销逐台回写，回不去的点名",
      "async function runUndo()" in JS
      and '" 台没成：" + failed.join("、")' in JS)
check("...撤回之后那几台重新被勾上，好让人看见",
      "plan.rows.forEach((r) => { if (alive.has(r.id)) state.picked[r.id] = r.name || r.id; });" in JS)
check("...and on a phone the button drops below the sentence, not beside it",
      "flex-wrap: wrap; row-gap: 8px;" in CSS.split("@media (max-width: 420px)")[1][:200])

# 1.9.63: the report of a half-failed batch lived in memory, so the Ctrl-R you
# press the moment something refuses ("did it really?") wiped it. Now it is kept
# per tab with an age on it, and a clean batch erases it.
check("the failure list of a batch survives a reload", 
      'const REPORT_KEY = "sbx_bulk_report";' in JS
      and "function saveBulkReport()" in JS
      and "function readBulkReport()" in JS)
check("...written the moment a batch refuses, and taken down when its boxes all pass",
      "if (out.failed.length) pushReport(verb, out.failed);" in JS
      and "else settledHead(out.ok);" in JS)
check("...a report older than half an hour is dropped, not posed as news",
      "const REPORT_TTL = 30 * 60 * 1000;" in JS
      and "if (!at || now - at > REPORT_TTL) return;" in JS)
check("...and rows that no longer look like rows are dropped, not rendered as undefined",
      '.filter((r) => r && typeof r.id === "string" && r.id)' in JS)
check("only an empty tick turns that button into 清掉报告, and it says so out loud",
      'clearBtn.textContent = n ? "取消选择"' in JS
      and ': (state.reports || []).length ? "清掉报告" : "知道了";' in JS
      and '"报告已收起，这份名单不留了", "ok");' in JS
      and '"收起一份，还剩 " + state.reports.length + " 份更早的"' in JS)
check("on boot it comes back on the bar and says out loud how old it is",
      "function restoreBulkReport()" in JS
      and '"，点批量条能看",' in JS
      and '"，另有 " + more + " 份更早的"' in JS
      and "restoreBulkReport();\n\n  if (SHARE_MODE) {" in JS)
check("the report itself wears its age, so 只勾回 is not mistaken for a live task",
      '"　跑完于 " + fullStamp(rep.at / 1000) + "（" + reportAge(rep.at) + "）"' in JS)

# 1.9.64: the report could only leave the page through the clipboard, but the
# sentence it usually travels with ("this one refuses, look for yourself") wants a
# file. One builder now feeds the dialog, 复制全文 and the download, so the three
# cannot drift apart, and the file is named after the batch it describes.
check("one builder draws the report for the dialog, the clipboard and the file",
      "function bulkFailText()" in JS
      and "bulkFailText()," in JS.split("function bulkFailShow()")[1][:1400])
check("...and it opens with what this file is, not just the names",
      '"Sandbox Console · 批量「" + head.verb + "」失败记录\\n"' in JS
      and '"失败：" + head.rows.length + " 台"' in JS)
check("the file is named after its own batch",
      '"sandbox-report-" + d.getFullYear() + p(d.getMonth() + 1) + p(d.getDate()) +' in JS
      and '"-" + p(d.getHours()) + p(d.getMinutes()) + ".txt"' in JS)
check("...saved locally by the browser, with no new endpoint to deploy",
      "URL.createObjectURL(new Blob([text], { type: \"text/plain;charset=utf-8\" }))" in JS
      and "a.download = name;" in JS
      and "URL.revokeObjectURL(url), 4000" in JS)
check("...and it says which file it just made",
      '"已存为 " + name' in JS)
check("a refused download falls back to the clipboard instead of dying",
      '"浏览器不让下载，先「复制全文」也一样"' in JS)
check("the button sits in the report itself, next to 只勾回",
      'label: "存成 txt",' in JS)

# 1.9.65: 取消选择 used to also throw the failure list away -- two unrelated
# errands behind one button, where the second destroyed the first one's evidence.
# Now it un-picks; when there is nothing left to un-pick the *same* button renames
# itself to 清掉报告, so the report leaves only when someone says so.
check("取消选择 only un-picks; the report survives it",
      "if (!Object.keys(state.picked).length) {" in JS
      and "state.pickedGone = [];\n    paintPicks();\n    renderBulkBar();\n    renderPickShown();" in JS)
check("...and it no longer secretly wipes the saved copy",
      "bulkClear()" in JS and "state.bulkFail = [];\n    state.bulkFailAt = 0;" not in JS)
check("the same button becomes 清掉报告 once nothing is ticked",
      'const clearBtn = $("bulkClear");' in JS
      and 'clearBtn.title = n ? "只放开勾选，上次没成的名单留着"' in JS
      and ': (state.reports || []).length ? "不再看这份名单" : "收起「已经不在了」这句话";' in JS)

# 1.9.66: one report slot was one too few. Retrying the two that refused worked;
# then a third batch refused for its own reason and the two you never fixed were
# gone -- not repaired, just un-remembered. The last few batches now sit on a shelf,
# newest first, and the old single-report fields are always its head, so nothing
# else in the file had to learn about a list.
check("the last few failed batches are kept, newest first, and capped",
      "const REPORT_KEEP = 5;" in JS
      and "state.reports.unshift({ verb: verb, at: Date.now(), rows: rows.slice() });" in JS
      and "state.reports = state.reports.slice(0, REPORT_KEEP);" in JS)
check("...while the three old fields are always the shelf's head",
      "function syncHead()" in JS
      and "state.bulkFail = head ? head.rows.slice() : [];" in JS
      and "state.bulkFailVerb = head ? head.verb : \"\";" in JS)
check("a clean batch only takes down the entry it actually repaired",
      "function settledHead(ok)" in JS
      and "if (!ids.every((id) => fixed.has(id))) return false;" in JS
      and "else settledHead(out.ok);" in JS)
check("the shelf is saved as a list, and a 1.9.63-shaped value still loads",
      "JSON.stringify({ reports: keep })" in JS
      and "Array.isArray(data.reports) ? data.reports" in JS)
check("the dialog and the file both carry the older batches",
      "更早的批次（还没清掉）" in JS
      and '（另 " + (state.reports.length - 1) + " 份更早的）' in JS)
check("clearing walks back one entry at a time instead of wiping the shelf",
      "state.reports.shift();\n      syncHead();" in JS
      and '"收起一份，还剩 " + state.reports.length + " 份更早的"' in JS)

# 1.9.74: 「刷新」 fired one request per click and whichever reply landed last won,
# so a burst could leave the panel showing the answer to the first question asked.
check("the audit panel pulls one page of data at a time",
      "const auditPull = { busy: false, again: false };" in JS
      and "async function auditPullNow(fn)" in JS
      and "if (auditPull.busy) { auditPull.again = true; return; }" in JS)
check("...both panes go through it", 
      "async function loadAudit() { return auditPullNow(loadAuditRows); }" in JS
      and "async function loadUsage() { return auditPullNow(loadUsageRows); }" in JS
      and "async function loadAuditRows() {" in JS
      and "async function loadUsageRows() {" in JS)
check("...the retry that walks back from a vanished page stays inside the pull",
      "        return loadAuditRows();" in JS)
check("...the button says it is working without going deaf",
      'btn.setAttribute("aria-busy", "true");' in JS
      and 'btn.classList.add("pulling");' in JS
      and 'btn.textContent = "正在刷新";' in JS
      and 'btn.textContent = was || "刷新";' in JS
      and "btn.disabled" not in JS.split("async function auditPullNow")[1]
                                    .split("async function loadAudit()")[0])
check("...and the dimmed style is a hint, not a wall",
      "button.pulling { opacity: 0.62; cursor: progress; }" in CSS)
check("...and a pull asked for mid-flight re-reads the boxes when it finally runs",
      "if (auditPull.again) { auditPull.again = false; reloadAuditView(); }" in JS)

# 1.9.73: a restored-filter notice outlived the state it described, and kept
# offering to undo a condition the user had already replaced by hand.
check("a notice can be retired once its state changes",
      "function retireRestoreNote(what)" in JS)
check("...from the same code that writes the filters",
      JS.count('retireRestoreNote("审计筛选")') == 1
      and 'retireRestoreNote("筛选")' in JS and 'retireRestoreNote("任务筛选")' in JS)
check("...and only when that write actually changed something",
      "    if (stored === text) return;" in JS
      and JS.count("if (stored === text) return;") == 2)
check("...dropping the notice only on the task after it is posted",
      "restoreNote = { what: what, node: node, armed: false };" in JS
      and "if (!restoreNote || restoreNote.what !== what || !restoreNote.armed) return;" in JS)
check("...and toast() hands back its node so it can",
      "    schedule();\n    return node;" in JS)
check("...while the restored words themselves are unchanged",
      'toast("已恢复上次的" + what + "：" + words.join(" · "), "ok",' in JS)

# 1.9.72: the sentence named the key and then left you to find the pin's 放掉 in
# the other pane -- a correct label with no way out of the state it describes.
check("the key named in the totals line is a door",
      'const door = el("button", "tiny link usage-door", label);' in JS
      and 'door.onclick = () => {' in JS)
check("...running the same drop the pin runs",
      'setAuditKey("", "");' in JS.split("function usageLine(res)")[1][:1200])
check("...and a window edge is said in minutes, not seconds",
      "function whenClock(seconds)" in JS and "whenClock(res.since)" in JS)
check("...while log rows keep their seconds",
      'return hm + ":" + pad(d.getSeconds());' in JS)

# 1.9.71: 1.9.70 taught the server to say which conditions it applied; the pane
# still did not say them back, so "9 次调用" could be nine calls by this key or
# nine by everyone in a window you forgot you set.
check("the totals pane has a line for what it is counting",
      'id="usageLine"' in HTML and "function usageLine(res)" in JS)
check("...written from the server's answer, not from our own intent",
      'const filters = res.filters || {};' in JS and "if (filters.key) {" in JS)
check("...and it names the window it was given",
      'res.until ? " · 从 " + whenClock(res.since) + " 到 " + whenClock(res.until)' in JS)
check("...while an unfiltered read says so plainly",
      'parts.push("全部来源")' in JS)

# 1.9.70: the totals pane could only be narrowed by the window, so "how much has
# this key been calling" -- the question the keys panel sends you there for -- had
# to be read by eye off a table of every key.
check("the totals request carries the key, not just the window",
      'if (auditView.key) parts.push("key=" + encodeURIComponent(auditView.key));' in JS
      and 'else if (auditView.actor) parts.push("actor=" + encodeURIComponent(auditView.actor));' in JS)
check("...and never the row-only conditions",
      "auditView.status" not in JS.split("function usageWindow()")[1][:800])
check("a name in force is a name the request sent",
      'if (auditView.mode !== "usage") {' in JS.split("function auditInForce()")[1][:700])
check("switching panes re-reads the boxes first",
      "readAuditFilters();\n    if (usage) loadUsage(); else loadAudit();" in JS)

# 1.9.69: three panels remember a filter now (1.9.56 / 1.9.67 / 1.9.68) and
# three of them announced it three slightly different ways. One sentence, and one
# press to drop what was restored without being asked.
check("the three restore notices are one sentence in one place",
      "function restoredToast(what, words, drop) {" in JS
      and 'toast("已恢复上次的" + what + "：" + words.join(" · "), "ok",' in JS)
check("...and each carries the same one-press way back out",
      '{ label: "放掉", run: drop }' in JS
      and "restoredToast(\"筛选\", [kept], () => setFilter(\"\"));" in JS
      and "restoredToast(\"审计筛选\", names, clearAuditFilters);" in JS
      and "restoredToast(\"任务筛选\", words, dropJobFilter);" in JS)
check("...and dropping the jobs filter is the default state, in both directions",
      "function dropJobFilter() {" in JS
      and "jobsView.size = 40;\\n    jobsView.page = 1;\\n    saveJobFilter();".replace("\\\\n", "\\n") not in "")

# 1.9.68: the jobs sheet forgot its filter the moment it closed -- and "keep an
# eye on the failed ones" is exactly the errand you re-select every five minutes.
check("the jobs sheet remembers its filter too",
      'const JOB_FILTER_KEY = "sbx_job_filter";' in JS
      and "function saveJobFilter()" in JS
      and "function restoreJobFilter()" in JS)
check("...including the page size",
      "filter: jobsView.filter, size: jobsView.size" in JS
      and "if (PAGE_SIZES.indexOf(size) >= 0) jobsView.size = size;" in JS)
check("...but not which page you were on",
      "jobsView.page = 1;\n    return jobsView.filter !== \"all\"" in JS)
check("every way into the filter writes it down",
      "jobsView.filter = key;\n    jobsView.page = 1;\n    saveJobFilter();" in JS
      and "onSize: (n) => { jobsView.size = n; jobsView.page = 1; saveJobFilter(); loadJobs(); }," in JS)
check("nothing narrowed means no note left behind",
      "if (text === null) sessionStorage.removeItem(JOB_FILTER_KEY);" in JS)
check("the sheet puts the question back once, and says what it was",
      "if (!jobsRestored) {" in JS
      and 'restoredToast("任务筛选", words, dropJobFilter);' in JS
      and "function dropJobFilter()" in JS)

# 1.9.67: the sandbox list has remembered its filter since 1.9.56; the audit panel
# forgot everything the moment you closed it, so 「状态 404 · 最近 1 小时」 was a
# question retyped at every visit. Same tab, same errand, same storage.
check("the audit panel remembers what it was asked",
      'const AUDIT_FILTER_KEY = "sbx_audit_filter";' in JS
      and "function saveAuditFilters()" in JS
      and "function restoreAuditFilters()" in JS)
check("...including the verb chips and the page size",
      "method: auditView.method, key: auditView.key, keyLabel: auditView.keyLabel," in JS
      and "if (PAGE_SIZES.indexOf(size) >= 0) auditView.limit = size;" in JS)
check("...storing the window as \"how far back\", never as an absolute timestamp",
      "window: windowSeconds, limit: auditView.limit" in JS
      and "if (data.window) $(\"auditWindow\").value = String(data.window);" in JS)
check("...an exact status code gets pinned back into the class-only select",
      'pinAuditCode(/^\\d{3}$/.test(data.status) ? data.status : "");' in JS)
check("nothing narrows the panel when there is nothing to remember",
      "if (text === null) sessionStorage.removeItem(AUDIT_FILTER_KEY);" in JS
      and "auditView.method = \"\";\n    saveAuditFilters();" in JS)
check("the restore happens once, before the first read, and says so",
      "if (!keepFilters && !auditRestored) {" in JS
      and "restoredToast(\"审计筛选\", names, clearAuditFilters);" in JS
      and "auditRestored = true;" in JS)
check("...but a jump in from the keys panel brings its own question instead",
      "saveAuditFilters();\n    openAudit(true);" in JS)

check("the stats row is one compact line on a phone",
      ".hero { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px;" in CSS
      and "clamp(15px, 5.4vw, 19px)" in CSS)
check("the toolbar wraps as a group, not as a stray primary button",
      '<div class="tb-actions">' in HTML
      and "flex-wrap: wrap" in CSS.split(".tb-actions {")[1].split("}")[0]
      and ".topbar {" in CSS and "flex-wrap: wrap" in CSS.split(".topbar {")[1].split("}")[0])
# 1.9.39: the keymap and the help sheet are one list. The sheet was hand-written
# HTML, so `f` worked for months and never appeared in it; and a share link, whose
# admin buttons are `hidden`, still answered `j`/`u`/`y` with a panel full of 403s.
check("the help sheet is built from the keymap, not hand-written HTML",
      'id="helpKeys"' in HTML and "function renderHelp()" in JS
      and "renderHelp();" in JS
      and "<kbd>n</kbd> <b>新建沙箱</b>" not in HTML)
check("one SHORTCUTS table feeds both the handler and the sheet",
      "const SHORTCUTS = [" in JS
      and 'const hit = SHORTCUTS.find((s) => !s.combo && !s.esc && s.key === e.key);' in JS)
check("`f` is documented as well as implemented",
      '{ key: "f", label: "搜索沙箱"' in JS
      and 'case "f": e.preventDefault();' not in JS)
check("a share link does not get an admin key",
      'if (SHARE_MODE && hit.admin) return;' in JS
      and 'if (SHARE_MODE && s.admin) return;' in JS)
check("...nor an admin row in the palette",
      "return SHARE_MODE ? cmds.filter((cmd) => !cmd.admin) : cmds;" in JS
      and '{ label: "新建沙箱", kind: "act", hint: "n", admin: true,' in JS)
check("the palette carries the two keys that were keyboard-only",
      'label: "搜索沙箱", kind: "act", hint: "f"' in JS
      and 'label: "关闭当前面板", kind: "act", hint: "Esc"' in JS)
check("Escape closes the overlay on top, not the first in the DOM",
      'const all = document.querySelectorAll(".overlay.open");' in JS
      and "const ov = openQuerySelector" not in JS)
# 1.9.78: same promise, different expression -- the two caps are now one `rank()`
# helper with the box entries merged in for a real query only.
check("an empty palette is the whole index, not the first nine",
      "matched = rank(paletteCommands(), 40).map((row) => row.cmd);" in JS
      and ".palette-list { max-height:" in CSS)
check("a sandbox with no name does not print undefined",
      "const boxLabel = (item) => item.name || item.id" in JS
      and '"文件 · " + item.name' not in JS)
# 1.9.40: a job row said "快照 / 失败" and never named the sandbox it was about;
# the only place the name appeared was inside the error text, as a tar path.
check("a job row names its sandbox",
      "function jobSandboxCell(job)" in JS
      and 'kind.appendChild(box)' in JS)
check("...and a row that knows a box the list has not polled still opens it",
      "openSandboxFiles(sid, box)" in JS)
check("...and clicking it opens that sandbox's files, not a blank panel",
      "function openSandboxFiles(sid, known)" in JS
      and 'setTimeout(() => openFiles(item), 40);' in JS)
check("a job whose sandbox was deleted says so instead of linking nowhere",
      'link.classList.add("gone")' in JS
      and "这个沙箱已经不在了" in JS)
check("the name is a caption, not a sixth column",
      ".jobs-box {" in CSS and "text-overflow: ellipsis" in CSS.split(".jobs-box {")[1].split("}")[0]
      and "max-width: none" in CSS)
# 1.9.41: half of an audit trail reads "/api/sandboxes/<id>/files" -- a path that
# names a sandbox by a uuid nobody recognises. The row now carries a door, but
# only while that sandbox still exists.
check("an audit row whose path names a live sandbox can be walked into",
      "function sandboxFromPath(path)" in JS
      and "line.appendChild(jump)" in JS)
check("...by the same id-matching the job rows use", "sidKey(s.id) === sid" in JS)
check("a path that names nothing gets no door",
      re.search(r"function sandboxFromPath[\s\S]{0,320}return null;", JS) is not None)
check("the door and the path share one child, so the phone grid keeps its label",
      'el("div", "audit-path")' in JS and ".audit-path { display: block;" in CSS)
# 1.9.42: the actor was dead text -- the answer to "who called this" could only
# be turned into a filter by retyping a label already on screen.
check("the actor in an audit row is a door",
      'el("button", "tiny link audit-actor", row.actor)' in JS)
check("...that narrows to that key, and lets go on a second click",
      # 1.9.50: the row carries its own key_id, so the door asks for that key
      # rather than for every key that ever used this label.
      "auditNarrow(row.actor, row.key_id)" in JS
      and 'toast("已取消按操作人筛选", "warn")' in JS
      and 'setAuditKey("", "");' in JS)
check("a row with no actor does not get a button for nothing",
      'who.textContent = "—";' in JS)
check("the actor link stays quiet until hovered",
      "button.tiny.link.audit-actor,\n  button.tiny.link.audit-method {" in CSS
      and "border-bottom: 1px dashed var(--line-strong)" in CSS)
# 1.9.43: the verb is the other column worth narrowing by, and it now has a
# server-side filter to narrow with.
check("the method in an audit row is a door too",
      'el("button", "tiny link audit-method", verb)' in JS)
check("...that also lets go on a second click",
      'auditView.method = auditView.method === verb ? "" : verb;' in JS)
check("...and travels to the server", '"method=" + encodeURIComponent(auditView.method)' in JS)
check("the actor and the verb share one quiet style",
      "button.tiny.link.audit-actor,\n  button.tiny.link.audit-method {" in CSS)
# 1.9.44: the row says which box it names, so the door no longer depends on
# this tab having polled the list since the box was created.
check("the row carries the box the server resolved",
      "function auditBox(row)" in JS and "const named = row && row.sandbox;" in JS)
check("...and the path cell asks it, not the stale list", "const box = auditBox(row);" in JS)
check("the API labels rows from the database, not from the caller",
      "_label_audit_sandboxes(rows)" in MAIN and 'row["sandbox"] = None' in MAIN)
# 1.9.45: a job row had the same stale-list problem the audit rows had -- the
# box it named was matched against the list this tab polled, so a box created
# from the CLI wore "（已删）" on its own snapshot job.
check("a job row takes its verdict from the server, not the list",
      "const named = (job && job.sandbox) || null;" in JS
      and "const box = item || named;" in JS)
check("...while still preferring a fresher name from the list",
      "const item = state.list.find((s) => sidKey(s.id) === sidKey(sid)) || null;" in JS)
check("the jobs API labels its rows the way the audit trail does",
      "_label_job_sandboxes(jobs.listing(kind, state))" in MAIN
      and "_label_job_sandboxes([job])[0]" in MAIN)
# 1.9.46: the status column was the last one you could read but not narrow by --
# the select knew classes only, though the server has always taken exact codes.
check("the status chip is a door",
      'el("button", "state-tag audit-status " + auditTone(row.status), code)' in JS)
check("...that pins the exact code into the only status control",
      "function pinAuditCode(code)" in JS and 'sel.querySelector("option[data-pinned]")' in JS)
check("...and lets go when a class is picked instead",
      'pinAuditCode("");' in JS and 'auditView.status = next;' in JS)
check("the chip reads as a chip, not a link",
      "button.state-tag.audit-status { cursor: pointer;" in CSS)
# 1.9.47: the same question ("what did this key do?") is asked from two places --
# the key panel and the usage table -- so both doors must open the same one jump,
# and that jump must fill the panel's own boxes rather than a hidden variable.
check("there is one jump from a key to its calls", "function auditForActor(label, keyId)" in JS)
check("...opened from the key panel and from the usage table",
      # 1.9.50: both doors hand over the key id they already know.
      JS.count("auditForActor(row.label, row.id)") == 1
      and 'auditForActor(row.label, row.key_id)' in JS)
check("...that leaves the filter visible in the panel",
      '$("auditActor").value = name;' in JS and "setAuditKey(id, name);" in JS)
check("...clears the window that could make a key look idle",
      'auditView.since = null;' in JS and '$("auditWindow").value = "";' in JS)
check("...and drops the status filter it would otherwise inherit",
      'pinAuditCode("");' in JS and '$("auditStatus").value = "";' in JS)
check("the usage name is a door, not bold text",
      'el("button", "tiny link audit-actor", row.label)' in JS)
# 1.9.48: an empty panel used to be a dead end -- the reason (a filter set twenty
# minutes ago, maybe by a chip) was invisible in every control the user could see.
# Now the empty card names the conditions and carries the way out.
check("the empty panel can say which conditions are on", "function auditInForce()" in JS)
check("...and offers one button that turns them all off",
      "function clearAuditFilters()" in JS and 'el("button", "tiny", "清空筛选并重读")' in JS)
check("...wired into both panes (rows and per-key usage)",
      JS.count("auditEmptyBox(on)") == 2)
check("...that resets every box, not just the one in the code path",
      all(s in JS for s in ('$("auditActor").value = "";', '$("auditReq").value = "";',
                            '$("auditStatus").value = "";', '$("auditWindow").value = "";',
                            'auditView.method = "";')))
check("...and says so when it is done", 'toast("筛选已清空", "ok");' in JS)
check("the button is a real target, not 18px of text",
      ".empty-box button { margin-top: 6px; min-height: 32px; }" in CSS)
check("the last native confirm is gone", 'if (!confirm("修复会删掉' not in JS
      and 'await askConfirm(' in JS)

check("...turning the row amber for them too",
      '(res.drift.summary || {}).unread ? "warn" : ""' in JS)
check("opening the audit panel loads the anchor",
      re.search(r"function openAudit\([^)]*\) \{[^}]{0,240}loadAuditAnchor\(\)", JS) is not None)
check("verifying the chain refreshes the anchor line",
      re.search(r"function verifyAuditChain[\s\S]{0,1200}loadAuditAnchor\(\)", JS) is not None)
# 1.9.15: "matches" is not "still being written". A three-day-old anchor keeps
# saying 一致 while the thing it promises (we keep writing the head down) has
# stopped; the server sends `stale` and the console must stop painting it green.
check("the stale anchor gets its own tone, not green",
      "info.stale" in JS and "锚点滞后" in JS and 'stale ? ["var(--amber)"' in JS)
check("the stale line says how old the anchor is and why it matters",
      "没更新过" in JS and "写盘可能一直在失败" in JS)

# 1.9.17: the busy chip. 1.9.16 made the sweep skip a working sandbox, which from
# the outside looks like "this one refuses to idle out" — a bug. The label is the
# whole fix, so pin all three seams: the field, the chip, and the honest tooltip.
check("the card renders a chip for `busy`", '"chip busy"' in JS and "执行中" in JS)
check("the chip keyed off the API field, not a timer",
      "if (item.busy) {" in JS)
check("the tooltip explains who is being protected",
      "空闲巡检不会去停它" in JS)
check("the busy chip is neutral, not a warning", ".chip.busy {" in CSS)
check("...and it uses the dim token, not amber",
      re.search(r"\.chip\.busy \{[^}]*var\(--dim\)", CSS) is not None)

# 1.9.19: "执行中" alone cannot tell eight seconds from forty minutes, and that
# difference decides whether the operator waits or goes looking. The server sends
# `busy_kind` + `busy_since`; the chip appends the elapsed time and the tooltip
# names the operation.
check("the chip appends elapsed time", "busyFor(item.busy_since)" in JS)
check("...below half a minute it stays quiet", "if (!(seconds >= 30)) return \"\";" in JS)
check("the tooltip names the operation", "busyWhat(item.busy_kind)" in JS)
check("...and knows all three kinds",
      all(k in JS for k in ('"snapshot") return "快照拷贝"', '"restore") return "快照还原"')))
# The duration made the head one chip wider than a 390px card can hold, and the
# thing that gave way was the *name* (ellipsised to "lon..."). Verdict chips now
# live in their own wrapping box, and the title has a floor.
check("verdict chips sit in their own box", 'el("div", "flags")' in JS)
check("...and the name cannot be squeezed to nothing", "min-width: 12ch;" in CSS)
check("...which lets the head wrap", re.search(r"\.card-head \{[^}]*flex-wrap: wrap", CSS) is not None)

# 1.9.76: a ticked box can be deleted by someone else between two polls, and the
# tick used to be dropped in silence -- the count fell by one and nothing said why.
# The tick now carries the name it had, and a name is what the sentence needs.
check("a tick remembers the name it was made with",
      "if (on) state.picked[id] = item ? (item.name || id) : true;" in JS)
check("...bulk ticks carry names too", "state.picked[id] = named.get(id) || true;" in JS)
check("...and so does a rebuilt tick after a batch",
      JS.count("state.picked[r.id] = r.name || r.id;") == 3)
check("a vanished tick is collected, not just deleted",
      "state.pickedGone.push(name);" in JS and "state.pickedGone = state.pickedGone.slice(-5);" in JS)
check("...and the bar says the name out loud",
      'gone.textContent = state.pickedGone.length' in JS and '" 已经不在了"' in JS)
check("...with one line where the away count sits",
      'id="bulkGone" class="bulk-away" hidden' in HTML)
check("...and a toast that names the first one",
      '" 已经不在了，从勾选里去掉"' in JS)
check("the bar stays up to be read while it is empty",
      "bar.hidden = !n && !ghost && !(state.bulkFail || []).length;" in JS)
check("...and its one button reads as an acknowledgement then",
      ': (state.reports || []).length ? "清掉报告" : "知道了";' in JS)
check("...which puts the sentence away in one press",
      "if (state.pickedGone.length) {" in JS and "state.pickedGone = [];" in JS)

# 1.9.77: the id is what gets typed into a CLI, and it was the one string on a
# card you could not take away without dragging over 11px of dim monospace.
check("the card id is a button, not a line of text",
      'const sid = el("button", "sid", "id " + item.id);' in JS)
check("...that copies through the only voice that says whether it took",
      'copyAndSay(item.id, "已复制 id " + item.id)' in JS)
check("...and names itself for a screen reader",
      '"复制沙箱 id " + item.id' in JS)
check("...with the button chrome reset back to a plain line",
      re.search(r"button\.sid \{[^}]*border: 0", CSS) is not None
      and re.search(r"button\.sid \{[^}]*padding: 0", CSS) is not None)
check("...a long id ellipsises instead of pushing the card wide",
      re.search(r"button\.sid \{[^}]*text-overflow: ellipsis", CSS) is not None)
check("...hover and keyboard focus both show it is clickable",
      "button.sid:hover" in CSS and "button.sid:focus-visible" in CSS)

# 1.9.78: `/` then a sandbox name was the most natural thing to type, and the
# palette answered "没有匹配的命令" -- the list was already in memory.
check("the palette has sandbox entries, not only commands",
      "function paletteBoxes()" in JS and 'kind: "sbox"' in JS)
check("...found by name, id, note and label keys",
      "aliases: [item.id, item.note || \"\"].concat(Object.keys(item.labels || {}))" in JS)
check("...merged only into a real query, so the index stays an index",
      "rank(paletteCommands(), 40).concat(rank(paletteBoxes(), 4))" in JS)
check("...in one ranked list, so an exact name beats a command mentioning it",
      "merged.sort((a, b) => b.score - a.score);" in JS)
check("...and the id sits on the right where a shortcut would",
      'keys.appendChild(el("kbd", cmd.kind === "sbox" ? "sid" : "", cmd.hint));' in JS)
check("picking one scrolls its card into view instead of opening anything",
      "function revealCard(item)" in JS
      and "scrollUnderHeader(node, calm);" in JS)
check("...marking it as a state, so reduced motion still sees which one",
      "function flashCard(node)" in JS and ".card.flash {" in CSS)
check("...and taking the filter off rather than saying a present sandbox is gone",
      '"已清掉筛选，好让你看见 "' in JS and " 已经不在列表里了" in JS)
check("a sandbox row id is not a key cap", ".palette-item kbd.sid {" in CSS
      and re.search(r"\.palette-item kbd\.sid \{[^}]*border: 0", CSS) is not None)
check("...and it cannot squeeze the name out of the row",
      re.search(r"\.palette-item kbd\.sid \{[^}]*max-width: 14ch", CSS) is not None)
check("the empty palette now names both things it can find",
      "没有匹配的命令或沙箱" in JS)

# 1.9.79: the sbox row said where the card is; it now also says how much time
# that card has left -- two sandboxes with different remaining time, one already
# past its expiry, so the three texts are all reachable.
check("a sandbox row carries its remaining time",
      "function leftText(expires)" in JS and "expires: item.expires_at || \"\"," in JS)
check("...in the same words as the card's own clock",
      '"剩 " + fmtDuration(left)' in JS and '"永久"' in JS and '"已到期"' in JS)
check("...painted only on sandbox rows, so commands keep their row",
      'if (cmd.kind === "sbox") {' in JS
      and 'sub.dataset.expires = cmd.expires || "";' in JS)
check("...with the time as the part that cannot be squeezed away",
      re.search(r"\.palette-item \.p-sub \{[^}]*flex: 0 0 auto", CSS) is not None
      and re.search(r"\.palette-item \.p-label \{[^}]*text-overflow: ellipsis", CSS) is not None)
check("...and an expired one in red, not in the same grey as the id",
      re.search(r"\.p-sub\.expired \{[^}]*color: var\(--red\)", CSS) is not None
      and re.search(r"\.p-sub\.expired \{[^}]*font-weight: 600", CSS) is not None)

# 1.9.80: 1.9.79 froze that text at render time. tick() already runs every
# second, so the row joins the same sweep and stops disagreeing with the card
# behind it -- writing only when the words actually change.
check("the row's time rides the one-second clock sweep, not the render",
      'if (node.classList.contains("p-sub")) return paintLeft(node);' in JS)
check("...writing only when the words change, so nine rows cost nothing",
      "if (node.textContent !== text) node.textContent = text;" in JS)
check("...and flipping the expired colour in the same pass",
      'node.classList.toggle("expired", text === "已到期");' in JS)

# 1.9.81: the ring outlived the scroll only on short lists. It now restarts
# when the scroll settles, and one ring at a time.
check("the ring is restarted when the smooth scroll stops",
      'window.addEventListener("scrollend", settle, { once: true });' in JS
      and "setTimeout(settle, 900);" in JS)
check("...once, so a card already in view does not get two rings",
      "let done = false;" in JS and "if (done) return;" in JS)
check("...and a restart really re-lights the card it is on",
      "function flashCard(node)" in JS and "void node.offsetWidth;" in JS
      and 'flashOff = setTimeout(() => node.classList.remove("flash"), 1500);' in JS)
check("...one card lit at a time, with the previous timer cleared",
      "clearTimeout(flashOff);" in JS)
check("reduced motion still gets its single ring, without a smooth scroll",
      'if (!calm) {' in JS)

# 1.9.81: centring in the viewport put the card behind the sticky topbar on a
# phone -- four toolbar rows tall, most of the screen.
check("a revealed card lands under the header, not behind it",
      "function scrollUnderHeader(node, calm)" in JS
      and 'const bar = document.querySelector(".topbar");' in JS)
check("...centred in the strip the header leaves, top-aligned when there is no room",
      "const room = Math.max(0, window.innerHeight - pad);" in JS
      and "const offset = Math.max(0, (room - rect.height) / 2);" in JS)
check("...and it scrolls the window itself, so scrollend still tells us when",
      "window.scrollTo({ top: top, behavior: calm ? \"auto\" : \"smooth\" });" in JS)

# 1.9.82: the sticky header was 269px of a 320px screen. It stays sticky (it is
# the only navigation), but it is smaller on the phones where it hurts most.
check("a phone gets a smaller header, not a different one",
      re.search(r"@media \(max-width: 480px\) \{[^@]*\.topbar \{ padding: 10px 0 8px;", CSS) is not None)
check("...the logo and the name shrink, the buttons stay the buttons",
      re.search(r"\.logo \{ width: 28px; height: 28px; \}", CSS) is not None
      and re.search(r"\.brand h1 \{ font-size: 15px; \}", CSS) is not None)
check("...the icon-only button becomes a 38px target on a phone",
      re.search(r"button\.icon \{\s*padding: 9px 12px; font-size: 13px;\s*"
                r"min-width: 38px; min-height: 38px;", CSS) is not None)
check("...and 6px gaps, because 8px bought a fifth toolbar row",
      re.search(r"@media \(max-width: 480px\) \{[^@]*\.tb-actions \{ gap: 6px; \}", CSS) is not None)
check("...and the block comes last, so no 720px rule silently wins over it",
      CSS.index("@media (max-width: 480px)") > CSS.index("@media (max-width: 720px)"))

# 1.9.83: the filter box advertised "f 聚焦，Esc 清空" -- neither exists on a
# phone. Now the keys are a hint you can lose and the box has a door to press.
check("the filter box carries a clear button",
      'id="filterClear"' in HTML and 'class="filterclear"' in HTML
      and 'aria-label="清空筛选"' in HTML)
check("...it starts hidden, because an empty box needs no door",
      re.search(r'id="filterClear" class="filterclear" type="button" hidden', HTML) is not None)
check("...and the keyboard advice is its own line, not placeholder text",
      "· f 聚焦，Esc 清空" not in HTML
      and re.search(r'<span class="hint kbdhint">f 聚焦 · Esc 清空</span>', HTML) is not None)
check("...hidden on a phone by the same 720px rule as the rest",
      re.search(r"@media \(max-width: 720px\) \{ \.kbdhint \{ display: none; \} \}", CSS) is not None)
check("syncFilterClear() rides on renderGrid, so a restored filter shows it too",
      "function syncFilterClear()" in JS
      and re.search(r"syncFilterClear\(\);\s*\n\s*// The bulk bar", JS) is not None)
check("...and the browser's own little × is switched off, so there is one door",
      "::-webkit-search-cancel-button" in CSS and "-webkit-appearance: none" in CSS)
check("...and pressing it clears and keeps the caret in the box",
      re.search(r'\$\("filterClear"\)\.onclick = \(\) => \{\s*\n\s*setFilter\(""\);\s*\n\s*\$\("filterInput"\)\.focus\(\);', JS) is not None)

# 1.9.84: a clock turning red is not an announcement. A box that expires while
# you are working should say so, once, by name.
check("tick() watches for expiry, not just for painting a clock",
      "watchExpiry();" in JS and "function watchExpiry()" in JS)
check("...the first pass only takes notes about boxes already gone",
      "if (!state.expiredSeeded) { state.expiredSeeded = true; return; }" in JS)
check("...each id is announced exactly once", "expiredSeen: {}" in JS
      and "if (seen[item.id]) return;" in JS)
check("...and renewal re-arms it", "if (at > now) { delete seen[item.id]; return; }" in JS)
check("...a batch in the same second is one line, not four toasts",
      'just.slice(0, 3).join("、")' in JS and "等 " + '" + just.length + " 台' in JS)
check("...one box says what it cost", "已到期，没做完的活要重来" in JS)

# 1.9.85: saying "it expired" is one minute too late. Two minutes out, 续 1h
# still works -- and the toast offers it.
check("the heads-up runs on the same one-second tick",
      "watchSoon();" in JS and JS.index("watchSoon();") > JS.index("watchExpiry();"))
check("...two minutes out, not two seconds", "const SOON_SECONDS = 120;" in JS)
check("...once per countdown, keyed by expires_at so a renewal re-arms it",
      "soonSeen: {}" in JS and "if (seen[item.id] === key) return;" in JS)
check("...and a page opened inside the window is not scolded",
      "if (!state.soonSeeded) { state.soonSeeded = true; return; }" in JS)
check("...one box carries 续 1h in the toast itself",
      'label: "续 1h"' in JS and "run: () => renewCore(item)," in JS)
check("...several boxes share one line instead of stacking",
      "快到期了（不到 2 分钟）" in JS)
check("renewCore() is the shared errand; the card still shows its spinner",
      "async function renewCore(item)" in JS
      and 'withBusy(btn, "续期中…", () => renewCore(item))' in JS)

# 1.9.86: a toast you were not looking at is a note in a drawer. Hidden tab
# keeps the news; coming back gets one summary, in the present tense.
check("both watchers keep quiet while the tab is hidden",
      JS.count('document.visibilityState === "hidden"') >= 2)
check("...and put the news in a bucket instead of dropping it",
      "awayExpired: []" in JS and "awaySoon: []" in JS
      and "state.awayExpired.push(name)" in JS and "state.awaySoon.push({" in JS)
check("...which is emptied the moment you come back",
      'document.addEventListener("visibilitychange"' in JS
      and 'if (document.visibilityState === "visible") flushAway();' in JS)
check("...as one line, not a replay of every toast you missed",
      "你不在时 " in JS and '台到期：' in JS)
check("...quoting the minutes it has left *now*",
      "Math.round((at - now) / 60000)" in JS and ' 剩 " + s.mins + " 分钟' in JS)
check("...and dropping the ones that expired in the gap from that list",
      ".filter((s) => s.mins > 0)" in JS)

# 1.9.87: the toast is five seconds, the news is not -- every expiry and
# heads-up also leaves a line in 提醒, which survives a reload.
check("the 提醒 button is in the topbar", 'id="btnNotices"' in HTML
      and "noticesPanel" in JS)
check("notices are stored, capped, and de-duplicated by kind",
      'const NOTICE_KEY = "sbx_notices"' in JS and "NOTICE_MAX = 30" in JS
      and "state.notices.slice(0, NOTICE_MAX)" in JS)
check("every way a notice is delivered records it",
      JS.count('recordNotice("expired", name)') == 2
      and JS.count('recordNotice("soon",') == 2)
check("the count rides on the button, capped at 9+",
      'btn.textContent = n ? "提醒 " + (n > 9 ? "9+" : n) : "提醒"' in JS)
check("a row is the whole click target and jumps to the sandbox",
      'row.appendChild(el("span", "nm", g.name))' in JS and "revealCard(hit)" in JS)
check("clearing the history asks first, and only clears the history",
      "清空这 " in JS and "沙箱本身不受影响" in JS)
check("reading the list is what clears the count",
      "function markRead()" in JS and "markRead();" in JS
      and "state.notices.map((n) => (n.r ? n :" in JS)

# 1.9.88: the list groups by sandbox -- a box that runs out, gets renewed and
# runs out again is one line with a tally, not two identical lines.
check("the list is grouped by name, newest event first",
      "function noticeGroups(kind)" in JS and "const seen = Object.create(null);" in JS)
check("...the tally is the count, the chip the newest kind",
      'el("button", "nexpand" + (open ? " on" : ""), "×" + g.count)' in JS
      and "// kind stays the newest one" in JS)
check("...and any unread event keeps the whole group unread",
      "if (!n.r) g.unread = true;" in JS and "const fresh = { name: n.n, k: n.k, t: n.t, r: n.r, count: 1, unread: !n.r };" in JS)
check("the header says how many were merged",
      "合并成 " in JS and 'el("p", "dlg-text notecount"' in JS)

# 1.9.89: 全部 / 到期 / 快到期 inside the panel. The filter narrows the events,
# not the groups -- "到期" must not show a box whose newest event is 快到期.
check("three pills, one of them on",
      'NOTICE_FILTERS = [["all", "全部"], ["expired", "到期"], ["soon", "快到期"]]' in JS
      and 'el("button", "nchip" + (state.noticeFilter === kind ? " on" : ""), label)' in JS)
check("the filter narrows events before grouping",
      'noticeGroups(state.noticeFilter)' in JS
      and 'state.notices.filter((n) => !kind || kind === "all" || n.k === kind)' in JS)
check("it is a view per tab, not a saved preference",
      'const NOTICE_FILTER_KEY = "sbx_notice_filter"' in JS
      and 'sessionStorage.removeItem(NOTICE_FILTER_KEY)' in JS)
check("an empty result says so instead of going blank",
      '"这里没有" + noticeFilterLabel()' in JS and "换一个筛选" in JS)
check("the count line speaks the filter's language",
      'noticeFilterLabel() + " " + total + " 条 · "' in JS)

# 1.9.90: the panel is drivable from the keyboard -- 1/2/3 pick a pill, arrows
# walk the rows. The hint text is built once, next to the pills it describes.
check("1 / 2 / 3 pick a pill",
      'const slot = ["1", "2", "3"].indexOf(e.key);' in JS
      and "const kind = NOTICE_FILTERS[slot][0];" in JS)
check("...and focus lands on the fresh chip after the repaint",
      "chips.length = 0;" in JS and "if (chips[slot]) chips[slot].focus();" in JS
      and "chips[i] = chip;" in JS)
check("the arrows walk the rows, wrapping around",
      'e.key === "ArrowDown" || e.key === "ArrowUp"' in JS
      and "(at + step + rows.length) % rows.length" in JS
      and 'bodyBox.querySelectorAll("button.notice")' in JS)
check("the hint sits in the pill row, not a second copy elsewhere",
      'el("span", "notekeys")' in JS and "bar.appendChild(keys);" in JS
      and ".notekeys {" in CSS)
check("m opens the panel and the help sheet lists it",
      '{ key: "m", label: "到期提醒", admin: true, run: () => noticesPanel() },' in JS
      and "function renderHelp()" in JS)

# 1.9.91: one Tab trap, three panels. It was copy-pasted inside dialog() only,
# so askRead() and (after 1.9.90) the 提醒 panel let Tab walk out behind them.
check("one shared Tab trap",
      "function trapTab(box)" in JS and JS.count("trapTab(box);") == 4)
check("...it wraps both ways and skips hidden or disabled controls",
      "if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }" in JS
      and "!node.disabled && node.offsetParent !== null" in JS)
check("...and dialog() no longer carries its own copy",
      "// Tab must not walk out of a modal" not in JS)

# 1.9.92: a 快到期 row can renew right there. The button is the row's sibling --
# a <button> inside a <button> is not a DOM shape browsers keep.
check("the 续 1h button sits beside the row, not inside it",
      'const line = el("div", "nrow");' in JS and "line.appendChild(row);" in JS
      and "line.appendChild(rn);" in JS and "list.appendChild(line);" in JS)
check("it is offered for 快到期 rows whose sandbox is still on the board",
      'const live = g.k === "soon" ? renewTarget(g.name) : null;' in JS
      and '(state.list || []).find((s) => (s.name || s.id) === name);' in JS)
check("...the click renews without also jumping",
      "e.stopPropagation();" in JS
      and 'withBusy(rn, "续期中…", () => renewCore(live))' in JS)
check("...and it settles on 已续 1h instead of inviting a second click",
      'rn.textContent = "已续 1h";' in JS and "rn.disabled = true;" in JS
      and ".nrenew:disabled {" in CSS)

# 1.9.93: "×2" said how often, never when. It is now the switch that opens the
# events behind the line, in the filter the list is showing.
check("the tally is a switch, and it says whether it is open",
      'ex.setAttribute("aria-expanded", open ? "true" : "false");' in JS
      and "state.expandedNotices[g.name] = !open;" in JS)
check("the history is the events of that name, filtered the same way",
      "function noticeEvents(name, kind)" in JS
      and 'noticeEvents(g.name, state.noticeFilter)' in JS)
check("...and it hangs under the line it belongs to",
      'const hist = el("div", "nhist");' in JS and "list.appendChild(hist);" in JS
      and ".nhist {" in CSS and ".nhevent .nht {" in CSS)
check("opening a history keeps the focus on the switch",
      "let pendingFocus" in JS and "if (back) back.focus();" in JS
      and "pendingFocus = g.name;" in JS)
check("clearing the history clears the expansions with it",
      'state.notices = [];' in JS
      and JS.count("state.expandedNotices = Object.create(null);") == 2)

# 1.10.0: renew every 快到期 sandbox from the panel, with one confirm.
check("the bulk button only shows up for two or more",
      'renewAll.hidden = soon.length < 2;' in JS
      and '"全部续 1h（" + soon.length + "）"' in JS)
check("...it confirms once for the whole batch, and names them",
      'askDo("给 " + who + " 各续 1 小时？", "续 1h")' in JS
      and 'targets.map((t) => t.name || t.id).join("、")' in JS)
check("...with a calm button, since renewing takes nothing away",
      "function askDo(body, okText) {" in JS
      and 'okText: okText || "继续", danger: false' in JS)
check("...and writes one at a time, counting what worked",
      'for (const item of targets) {' in JS
      and 'await api("/api/sandboxes/" + item.id + "/renew",' in JS
      and '" 台没成：" + bad.join' in JS)
check("...targets are recomputed at click time, not trusted from the paint",
      'const targets = noticeGroups("soon")' in JS)
check("a renewed line stops offering 续 1h until a newer 快到期 lands",
      "function renewTarget(name)" in JS
      and 'return newest && newest.k === "soon" ? item : null;' in JS)
check("a renewal is written down as its own fact, already seen",
      'recordNotice("renewed", item.name || item.id, true);' in JS
      and 'recordNotice("renewed", g.name, true);' in JS
      and "state.notices.unshift({ k: kind, n: name, t: Date.now(), r: !!seen });" in JS)
check("...so the row wears 已续 1h in green, not 快到期 in amber",
      'NOTICE_KIND_LABEL = { expired: "到期", soon: "快到期", renewed: "已续 1h" }' in JS
      and 'kind === "renewed" ? " live" : ""' in JS
      and ".notice .nk.live {" in CSS and ".nhevent .nk.live {" in CSS)

# 1.10.0 ---------------------------------------------------------------
# Five things in one wave: accent, density, self-check, and a destroy that
# wants the name typed. Each check below pins one decision that is easy to undo
# by accident later.
check("the accent only moves the main colour, never the semantic ones",
      'html[data-accent="blue"] { --cyan:' in CSS
      and 'html[data-theme="light"][data-accent="violet"] { --cyan:' in CSS
      and "--green:" not in CSS.split('html[data-accent="blue"]')[1].split("}")[0])
check("...and both accent and density land before first paint",
      'localStorage.getItem("sbx_accent")' in HTML
      and 'localStorage.getItem("sbx_density")' in HTML
      and HTML.index('localStorage.getItem("sbx_accent")') < HTML.index("<body>"))
check("...with a cycling button each, remembered in localStorage",
      'const ACCENTS = ["cyan", "blue", "violet"];' in JS
      and 'localStorage.setItem("sbx_accent", safe)' in JS
      and 'const DENSITIES = ["comfortable", "dense"];' in JS
      and 'localStorage.setItem("sbx_density", safe)' in JS)
check("dense only tightens spacing, it does not shrink the type scale",
      'html[data-density="dense"] .grid { gap:' in CSS
      and 'html[data-density="dense"] .card { padding:' in CSS
      and "font-size" not in CSS.split('html[data-density="dense"]')[1].split("/*")[0])
check("the self-check has a real endpoint behind it",
      '"/api/selfcheck"' in MAIN
      and 'items.append({' in MAIN
      and 'for table in ("sandboxes", "snapshots", "audit", "jobs", "api_keys")' in STORE)
check("...that reports a broken thing by name instead of raising",
      "def quick_check(self)" in STORE
      and '"ok": False, "detail": f"quick_check 失败：{exc}"' in STORE)
check("...and the panel says which item is unhappy, one row each",
      'row.appendChild(el("span", "sc-label"' in JS
      and 'it.ok ? "" : " bad"' in JS
      and '" 项不正常：" + bad.map' in JS)
# 1.10.0: 自检行不能用 `item.` 前缀——tests/test_console_contract.py 会把 app.js 里
# 所有 `item.<field>` 拿去 /api/sandboxes 载荷核对，自检那条是另一个形状，
# CI 上会判成「界面读了接口不发的字段」（本轮就是在 Linux 上被抓到的）。
check("...and the self-check rows do not borrow the `item.` name",
      'item.detail' not in JS and 'item.ok' not in JS)
check("destroy now wants the name typed, not a red button clicked",
      'if (typed.trim() !== item.name) {' in JS
      and 'toast("名字不对，没有销毁", "warn")' in JS
      and 'askText(' in JS)
check("...and a single 销毁 no longer takes one click, only the bulk list does",
      'askConfirm("销毁 " + items.length' in JS
      and 'askConfirm("销毁 " + item.name' not in JS)

# ---------------------------------------------------------------- 1.11.0
# 回收站：删掉的东西能找回来。三条路由 + 存储层 + 一行一台的面板。
SANDBOX_PY = (ROOT / "app" / "sandbox.py").read_text(encoding="utf-8")
CONFIG_PY = (ROOT / "app" / "config.py").read_text(encoding="utf-8")
check("the bin has three routes, one per verb an operator needs",
      '@app.get("/api/trash"' in MAIN
      and '@app.post("/api/trash/{tid}/restore"' in MAIN
      and '@app.delete("/api/trash/{tid}"' in MAIN)
check("the bin says up front whether restoring is even possible",
      '"snapshot_on_delete": bool(config.SNAPSHOT_ON_DELETE)' in MAIN
      and '"keep": int(config.TRASH_MAX)' in MAIN)
check("a deleted sandbox parks its whole record, not a pointer to a gone row",
      "CREATE TABLE IF NOT EXISTS trash (" in STORE
      and "record      TEXT NOT NULL" in STORE
      and "def add_trash(" in STORE)
check("the bin hangs off the sandbox delete path",
      "self.store.add_trash(sid, record, snap_id)" in SANDBOX_PY)
check("an internal rollback does not fill the bin with shells",
      "self.delete(sid, trash=False)" in SANDBOX_PY)
check("restoring refuses, in words, when there is no snapshot to unpack",
      "this sandbox was deleted without a snapshot" in SANDBOX_PY
      and "its pre-delete snapshot is gone" in SANDBOX_PY)
check("restoring builds a new sandbox and marks the line used",
      "self.store.mark_trash_restored(trash_id, info.id)" in SANDBOX_PY)
check("purging takes the snapshot with it unless told otherwise",
      "def purge_trash(self, trash_id: str, drop_snapshot: bool = True)" in SANDBOX_PY)
check("the bin has a size and can be turned off",
      'TRASH_MAX = _int("SANDBOX_TRASH_MAX", 50)' in CONFIG_PY)
check("the console has one way into the bin",
      'id="btnTrash"' in HTML and 'if ($("btnTrash")) $("btnTrash").onclick' in JS)
check("a row that cannot be restored says so instead of failing on click",
      "if (!rec.restorable) {" in JS and "back.disabled = true;" in JS)
check("wiping a line asks first",
      "const yes = await askConfirm(" in JS
      and '"/api/trash/" + encodeURIComponent(rec.id), { method: "DELETE" }' in JS
      # 循环变量不能叫 item：test_console_contract 会把 app.js 里所有 item.<field>
      # 拿去 /api/sandboxes 载荷核对，回收站的行不在那个载荷里。
      and "item." not in JS[JS.index("function trashRow("):JS.index("async function trashPanel(")])
check("an empty bin is a sentence, not a blank box",
      'list.appendChild(emptyBox("回收站是空的"' in JS)
check("a row wraps on a phone instead of squeezing the name",
      ".trash-row {" in CSS and "flex-wrap: wrap;" in CSS)

check("a broken deleted_at never turns into a 20812-days-ago lie",
      "? agoLabel(Math.max(0, Math.floor(Date.now() / 1000) - rec.deleted_at)) + \"删除\"" in JS
      and '"删除时间未知"' in JS)


# ---------------------------------------------------------------- 1.12.0
# 三件小事，都是“东西已经在库里，只是取不出来”：快照备注、按日备份、
# 单表 CSV。备注是多出来的一列，所以迁移路径也要在这儿钉住。
MODELS_PY = (ROOT / "app" / "models.py").read_text(encoding="utf-8")
check("a snapshot note has a request model of its own",
      "class SnapshotNoteRequest(" in MODELS_PY
      and "max_length=200" in MODELS_PY)
check("the snapshot row grew a note column, and an old db gains it on open",
      "note        TEXT" in STORE or "note TEXT" in STORE
      and "ALTER TABLE snapshots ADD COLUMN note" in STORE)
check("a note writes only the two label columns",
      "def set_snapshot_note(" in STORE
      and '"UPDATE snapshots SET " + ", ".join(sets)' in STORE)
check("the note route is a PATCH, so a 404 can still mean 404",
      '@app.patch("/api/snapshots/{snap_id}", dependencies=[Depends(require_write)])' in MAIN)
check("one copy a day, and a second click is a no-op rather than an error",
      '@app.post("/api/maintenance/backup/daily"' in MAIN
      and "def backup_daily(self) -> dict:" in SANDBOX_PY
      and '\"skipped\": True' in SANDBOX_PY)
check("downloading the newest one does not require knowing its name",
      '@app.get("/api/maintenance/backups/latest"' in MAIN
      and "def latest_backup(self) -> dict:" in SANDBOX_PY)
check("the latest route is declared before the {name} one, or 'latest' becomes a file",
      MAIN.index('@app.get("/api/maintenance/backups/latest"')
      < MAIN.index('@app.get("/api/maintenance/backups/{name}",'))
check("no backup at all says so in words, not with a 500",
      "no backups yet; run one first" in SANDBOX_PY)
check("the export is a whitelist, not a table name from the URL",
      'EXPORT_TABLES = ("sandboxes", "snapshots", "trash", "jobs", "api_keys", "shares", "audit")' in STORE
      and "if table not in EXPORT_TABLES:" in STORE
      and "raise KeyError(table)" in STORE)
check("secret-looking columns are dropped by name before anything leaves the box",
      '("hash", "secret", "token")' in STORE
      and 'if not any(bad in name.lower() for bad in ("hash", "secret", "token"))' in STORE)
check("the export is csv with a row count header",
      'media_type="text/csv; charset=utf-8"' in MAIN
      and '"X-Rows": str(len(rows))' in MAIN)
check("the console can write a note from the snapshot row",
      'askText("给这份快照写一句备注' in JS
      and '"/api/snapshots/" + encodeURIComponent(row.id),' in JS
      and '{ method: "PATCH", json: { note: text } }' in JS)
check("a note that is already there is readable without opening the snapshot",
      'if (row.note) {' in JS and 'el("span", "snap-note", row.note)' in JS
      and ".snap-note {" in CSS)
check("the three new buttons exist and are wired",
      'id="btnBackupDaily"' in HTML and 'id="btnBackupLatest"' in HTML
      and 'id="btnExportAudit"' in HTML
      and '$("btnBackupDaily").onclick' in JS
      and '$("btnBackupLatest").onclick' in JS
      and '$("btnExportAudit").onclick' in JS)
check("downloading goes through the one raw-response helper",
      "async function downloadArchive(" in JS and "{ raw: true, admin: !SHARE_MODE }" in JS)
check("each backup row can be downloaded on its own",
      'downloadArchive("/api/maintenance/backups/" + encodeURIComponent(row.name), row.name)' in JS)
check("a skipped daily backup is a warning, not a green lie",
      'toast(row.skipped ? "今天那份已经在，就用它" : "已按日备份", row.skipped ? "warn" : "ok")' in JS)

print(f"{CHECKS} checks passed" if not FAILED else f"{FAILED} of {CHECKS} failed")
sys.exit(1 if FAILED else 0)
