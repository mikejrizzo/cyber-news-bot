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

For the overlay widgets: at 844x390 click `#past-reports-btn` and `#sources-list-btn`, then assert each panel's `top >= 0` and `bottom <= innerHeight` (panels are capped `max-height: calc(100vh - 24px)` with `overflow-y: auto`; an over-tall centered flex panel is otherwise unreachable).

## 3. Pass criteria (every viewport)

- `h1Covered: false` — the navbar is `position: fixed`, so content offset is the hardcoded `.main-container` top margin (100px, 120px ≤768px); navbar rendered height must stay below it.
- `buttonsClipped: false` and `hOverflow: false` (no horizontal overflow; nav buttons may wrap to a second row, never clip).
- Desktop unchanged: brand font-size at the clamp maximum (24px), navbar ~50px.

## 4. Order

page_shell.py change -> preview + measure green -> regenerate baseline -> update `BASELINE_SHELL_HASH` -> `python3 -m unittest discover -s tests` -> `bot.py` dry-run (`STAGED VALIDATION PASSED`) -> publish. Republish the day's report afterwards — already-published pages keep the old shell (static artifacts do not self-heal).
