"""1.9.13: the port-proxy budget table must not grow with every sandbox:port.

`_proxy_budget()` keys `_PROXY_HITS` by "<sid>:<port>" and nothing ever removed
a key, so a manager that has proxied a thousand sandboxes kept a thousand lists
forever -- each one still holding the timestamps of its last minute. The table
is now swept once it passes `_PROXY_HITS_MAX`: keys whose newest hit is already
outside the window go first, and only a genuinely flooded table loses its least
recently used keys.

No docker daemon needed: the budget function is called directly.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config  # noqa: E402
import app.main as M  # noqa: E402

checks = 0
fails = 0


def check(label, ok, extra=""):
    global checks, fails
    checks += 1
    text = ("ok    %s  %s" % (label, extra)) if extra != "" else ("ok    %s" % label)
    if ok:
        print(text)
    else:
        fails += 1
        print(text.replace("ok    ", "FAIL  ", 1))


def _reset():
    M._PROXY_HITS.clear()


# Off by default: the endpoint is not even billed, and no table row appears.
config.PORT_PROXY_RPM = 0
_reset()
M._proxy_budget("s1", 8080)
check("rpm=0 records nothing", M._PROXY_HITS == {}, M._PROXY_HITS)

# The budget still bites at rpm=2.
config.PORT_PROXY_RPM = 2
M._proxy_budget("s1", 8080)
M._proxy_budget("s1", 8080)
check("two calls fit the budget", len(M._PROXY_HITS["s1:8080"]) == 2)
try:
    M._proxy_budget("s1", 8080)
    check("the third call is refused", False, "no HTTPException")
except Exception as exc:  # HTTPException(429)
    check("the third call is refused", getattr(exc, "status_code", None) == 429, type(exc).__name__)
check("a refused call does not append", len(M._PROXY_HITS["s1:8080"]) == 2, len(M._PROXY_HITS["s1:8080"]))
check("nor does it create another key", len(M._PROXY_HITS) == 1, len(M._PROXY_HITS))

# Port is part of the key: the same sandbox on 8081 is a separate allowance.
M._proxy_budget("s1", 8081)
check("port is part of the key", sorted(M._PROXY_HITS) == ["s1:8080", "s1:8081"], sorted(M._PROXY_HITS))

# Stale keys go first once the table is over the cap.
_reset()
now = time.time()
for i in range(50):
    M._PROXY_HITS["dead:%d" % i] = [now - 300.0]
for i in range(M._PROXY_HITS_MAX + 50):
    M._PROXY_HITS["live:%d" % i] = [now]
check("the table starts over the cap", len(M._PROXY_HITS) == M._PROXY_HITS_MAX + 100, len(M._PROXY_HITS))
M._proxy_budget("new", 80)
check(
    "the sweep brings it back under the cap (+1 for the caller's key)",
    len(M._PROXY_HITS) <= M._PROXY_HITS_MAX + 1,
    len(M._PROXY_HITS),
)
check(
    "stale keys are dropped first",
    not any(k.startswith("dead:") for k in M._PROXY_HITS),
    [k for k in M._PROXY_HITS if k.startswith("dead:")][:3],
)
check("fresh keys survive", any(k.startswith("live:") for k in M._PROXY_HITS))
check("the caller's own key is there", "new:80" in M._PROXY_HITS)

# A table with nothing stale (every key really was hit in the last minute) is
# trimmed by age instead: 1084 live keys, the 60 least recently used go.
_reset()
span = 0.04  # 1084 keys x 0.04s stays inside the one-minute window
for i in range(M._PROXY_HITS_MAX + 60):
    M._PROXY_HITS["hot:%d" % i] = [now - 50.0 + i * span]
M._proxy_budget("fresh", 81)
check("a flooded table is still capped", len(M._PROXY_HITS) <= M._PROXY_HITS_MAX + 1, len(M._PROXY_HITS))
oldest_kept = min(M._PROXY_HITS.values(), key=lambda v: v[0])[0]
check("exactly the overflow went", len(M._PROXY_HITS) == M._PROXY_HITS_MAX + 1, len(M._PROXY_HITS))
check("the oldest keys are dropped", "hot:0" not in M._PROXY_HITS and "hot:59" not in M._PROXY_HITS)
check("the next key is kept", "hot:60" in M._PROXY_HITS, oldest_kept - (now - 50.0))
check("the newest key survives", ("hot:%d" % (M._PROXY_HITS_MAX + 59)) in M._PROXY_HITS)

# Under the cap nothing is touched, including the timestamps.
_reset()
M._PROXY_HITS["keep:1"] = [now - 600.0]
M._proxy_budget("keep", 1)
check("under the cap a stale key is left alone", "keep:1" in M._PROXY_HITS)

config.PORT_PROXY_RPM = 0
_reset()

print()
print("%d checks passed" % checks if not fails else "%d of %d checks FAILED" % (fails, checks))
sys.exit(1 if fails else 0)
