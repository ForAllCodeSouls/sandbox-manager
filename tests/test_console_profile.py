"""The console must not ship a half-wired feature.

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
for name in ("openProfile", "ensureOption", "fmtWindow", "renderProfile"):
    check(f"app.js defines {name}()", re.search(rf"function {name}\(", JS) is not None)

check("openProfile() asks the per-sandbox profile endpoint",
      '/api/sandboxes/" + encodeURIComponent(item.id) + "/profile' in JS)
check("the fetch failure path toasts instead of throwing into a blank sheet",
      "读取建议失败" in JS)
check("the build button is wired on click", '$("btnProfBuild").onclick' in JS)

# Prefill, not submit: pressing the sheet's button must never create a sandbox
# behind the user's back, so createSandbox() may not be called from that handler.
handler = JS.split('$("btnProfBuild").onclick = () => {', 1)
check("there is a build-button handler to inspect", len(handler) == 2)
tail = handler[1].split("\n  };", 1)[0] if len(handler) == 2 else ""
check("the handler does not call createSandbox() itself", "createSandbox(" not in tail)
check("it closes the sheet and opens the create form instead",
      'close("ovProfile")' in tail and 'open("ovNew")' in tail)
check("it fills name/ttl/mem/cpus fields",
      all(f'$("{f}")' in tail for f in ("fName", "fTtl", "fMem", "fCpus")))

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

# --- styling --------------------------------------------------------------
check("app.css styles the grid", ".prof-grid {" in CSS and ".prof-grid .k {" in CSS)
check("the highlighted recommended row has its own hook", ".prof-grid .v.strong" in CSS)
check("notes list and note paragraph are styled",
      ".prof-notes {" in CSS and ".prof-note {" in CSS)
check("a phone keeps two columns; only a tiny screen stacks them",
      "@media (max-width: 340px)" in CSS
      and ".prof-grid { grid-template-columns: 1fr;" in CSS)

# --- version anchors ------------------------------------------------------
check("main.py reports 1.9.0", 'version="1.9.0"' in MAIN and '"version": "1.9.0"' in MAIN)
check("no 1.8.9 string is left in main.py", "1.8.9" not in MAIN)
check("index.html pins ?v=194 on both assets",
      "app.css?v=194" in HTML and "app.js?v=194" in HTML)
check("no ?v=193 is left behind", "?v=193" not in HTML)

print(f"{CHECKS} checks passed" if not FAILED else f"{FAILED} of {CHECKS} failed")
sys.exit(1 if FAILED else 0)
