# Responsive Shell Verification (page_shell design changes)

Prove the generated page works at every size/orientation BEFORE regenerating the golden baseline, so the baseline is only ever cut from a shell that already passes.

## 1. Throwaway preview — does not touch the baseline

```bash
cd ~/cyber-news-bot && python3 - <<'EOF'
import sys; sys.path.insert(0, 'src'); sys.path.insert(0, 'tests')
from tests.golden import regenerate_baseline as rb   # write sits under __main__ guard -> import is safe
out = '/tmp/shell_preview.html'                       # any scratch path
open(out, 'w').write(rb.build_baseline_html())
print('wrote', out)
EOF
```

The preview's shell is byte-identical to what `regenerate_baseline.py` will produce, so measurements transfer to the gate.

`build_baseline_html()` renders WITHOUT CVE data, so the preview has no CVE box. To verify the CVE detail overlay, build a second preview by calling `bot.build_html(...)` directly with the same fixed date/generated-instant/sources args as `regenerate_baseline.build_baseline_html()` plus `cve_data=json.load(open('tests/fixtures/cves_sample.json'))`.

## 2. Render + measure at worst-case viewports

Use a real browser (browser_exec) with CDP: `Emulation.setDeviceMetricsOverride {width, height, deviceScaleFactor: 2, mobile: true}`. Sweep at minimum: 320x568, 375x667, 390x844 (portrait), 768x1024, **844x390 (short landscape)**, 1440x900 (desktop control).

Per viewport, measure element rects with js() — never eyeball screenshots:

```js
(() => {
  const nav = document.getElementById('navbar').getBoundingClientRect();
  const mc = document.querySelector('.main-container');
  const h1 = document.querySelector('.page-header h1').getBoundingClientRect();
  const btn = document.querySelector('.nav-buttons button:last-child').getBoundingClientRect();
  return { navbarHeight: nav.height, marginTop: getComputedStyle(mc).marginTop,
           h1Top: h1.top, h1Covered: h1.top < nav.bottom,
           buttonsClipped: btn.right > innerWidth,
           hOverflow: document.documentElement.scrollWidth > innerWidth,
           logoFont: getComputedStyle(document.querySelector('.logo-text')).fontSize };
})()
```

For the overlay widgets: at 844x390 click `#past-reports-btn`, `#sources-list-btn`, and a CVE bullet (CVE preview only), then assert each panel's `top >= 0`, `bottom <= innerHeight`, and the close button's rect fully inside the viewport. Passing this does NOT prove mobile-safety — see "Overlay chrome trap" below.

## 2b. Overlay chrome trap (why emulation passes and real phones fail)

A centered flex overlay (`align-items: center`) whose panel is capped with `max-height: calc(100vh - N)` is broken on real mobile browsers: `100vh` is the LARGE viewport (taller than the visible area when toolbars are shown), so a maxed-out panel overflows the overlay and centering clips top and bottom with NO scroll path — the titlebar/close button lands off-screen, unreachable. CDP device emulation can never reproduce this (there `vh == innerHeight`), so a green emulation sweep is not evidence of mobile-safety; only the pattern below is.

Required pattern for every overlay (shared `OVERLAY_CSS` chrome — fix once, all widgets benefit):
- overlay: `overflow-y: auto` + `align-items: flex-start`
- panel: `margin: auto` (centers when it fits, scrolls fully visible when it doesn't — never top-clipped)
- panel max-height: `calc(100dvh - N)` for the live visible viewport, with a plain `100vh` fallback rule immediately before it for older browsers.

## 3. Pass criteria (every viewport)

- `h1Covered: false` — the navbar is `position: fixed`, so content offset is the hardcoded `.main-container` top margin (100px, 120px ≤768px); navbar rendered height must stay below it.
- `buttonsClipped: false` and `hOverflow: false` (no horizontal overflow; nav buttons may wrap to a second row, never clip).
- Desktop unchanged: brand font-size at the clamp maximum (24px), navbar ~50px.

## 4. Order

page_shell.py change -> preview + measure green -> regenerate baseline -> update `BASELINE_SHELL_HASH` -> `python3 -m unittest discover -s tests` -> `bot.py` dry-run (`STAGED VALIDATION PASSED`) -> publish. Republish the day's report afterwards — already-published pages keep the old shell (static artifacts do not self-heal).
