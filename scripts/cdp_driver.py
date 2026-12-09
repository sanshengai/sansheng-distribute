"""Clean CDP driver switch, occlusion-checked clicks and optional human-like input.

Absorbed from the 2026-11 chrome-use evaluation so the skill no longer depends on it.

Switches (all default to the previous behaviour):
- SANSHENG_CDP_DRIVER=playwright (default) | patchright
  patchright is the patched Playwright build that never sends Runtime.enable, so pages
  cannot see the CDP Runtime leak. It is loaded from SANSHENG_PATCHRIGHT_LIB (a pip
  --target directory, default ~/.local/share/sansheng-distribute/runtime/patchright-1.62.3)
  and is never installed into the locked Playwright runtime.
  To keep the old script semantics, evaluate()/evaluate_all()/evaluate_handle() run in
  the page main world like Playwright; SANSHENG_CDP_ISOLATED=1 keeps patchright's
  isolated-world default instead.
- SANSHENG_HUMAN_INPUT=1 turns on curved mouse paths before clicks and per-character
  typing with jitter. Off = straight native click / normal typing.
"""
from __future__ import annotations
import functools
import math
import os
import random
import sys
import time
from pathlib import Path

PATCHRIGHT_VERSION = '1.62.3'
DEFAULT_LIB = Path.home()/'.local/share/sansheng-distribute/runtime'/('patchright-'+PATCHRIGHT_VERSION)

# elementFromPoint occlusion check: centre point must hit the node itself or a descendant.
CLICK_TARGET = '''node => {
  const rect=node.getBoundingClientRect(), style=getComputedStyle(node);
  const x=rect.x+rect.width/2, y=rect.y+rect.height/2;
  let hit=document.elementFromPoint(x,y);
  while (hit && hit.shadowRoot) {
    const deeper=hit.shadowRoot.elementFromPoint(x,y);
    if (!deeper || deeper===hit) break;
    hit=deeper;
  }
  return {x,y,width:rect.width,height:rect.height,
    ready:node.isConnected && !node.disabled && !node.matches(':disabled')
      && !node.closest('[inert],[aria-disabled="true"]')
      && style.visibility==='visible' && style.display!=='none'
      && Number(style.opacity)>0 && rect.width>0 && rect.height>0
      && x>=0 && y>=0 && x<innerWidth && y<innerHeight
      && !!hit && (hit===node || node.contains(hit)),
    blocker: hit && hit!==node && !node.contains(hit) ? (hit.tagName+' '+(hit.innerText||'').trim().slice(0,20)) : null};
}'''


class ClickRefused(RuntimeError):
    """Target not unique, hidden, disabled, outside the viewport or covered; nothing was sent."""


def driver_name() -> str:
    value = os.environ.get('SANSHENG_CDP_DRIVER', 'playwright').strip().lower() or 'playwright'
    if value not in ('playwright', 'patchright'):
        raise RuntimeError('SANSHENG_CDP_DRIVER 只能是 playwright 或 patchright')
    return value


def human_input() -> bool:
    return os.environ.get('SANSHENG_HUMAN_INPUT', '').strip() == '1'


def _load_patchright():
    lib = Path(os.environ.get('SANSHENG_PATCHRIGHT_LIB') or DEFAULT_LIB).expanduser()
    if not (lib/'patchright'/'sync_api'/'__init__.py').exists():
        raise RuntimeError('patchright 未安装到 '+str(lib)+'；先运行 cdp_driver.py --install 或改回 SANSHENG_CDP_DRIVER=playwright')
    if str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    import patchright.sync_api as api
    if os.environ.get('SANSHENG_CDP_ISOLATED', '').strip() != '1' and not getattr(api, '_sansheng_main_world', False):
        for cls in (api.JSHandle, api.Frame, api.Worker, api.Page, api.Locator):
            for name in ('evaluate', 'evaluate_all', 'evaluate_handle'):
                original = cls.__dict__.get(name)
                if original is None:
                    continue
                def wrap(fn):
                    @functools.wraps(fn)
                    def call(self, *args, **kwargs):
                        kwargs.setdefault('isolated_context', False)
                        return fn(self, *args, **kwargs)
                    return call
                setattr(cls, name, wrap(original))
        api._sansheng_main_world = True
    return api


def ensure_available() -> None:
    """Raise ImportError early (callers map it to their setup hint)."""
    if driver_name() == 'patchright':
        try:
            _load_patchright()
        except RuntimeError as exc:
            raise ImportError(str(exc)) from exc
    else:
        import playwright.sync_api  # noqa: F401


def sync_playwright():
    """Drop-in for playwright.sync_api.sync_playwright()."""
    if driver_name() == 'patchright':
        return _load_patchright().sync_playwright()
    from playwright.sync_api import sync_playwright as original
    return original()


def target_state(node) -> dict:
    return node.evaluate(CLICK_TARGET)


def checked_point(node, *, settle: float = .05) -> dict:
    """Two identical, unobscured observations or ClickRefused (no input sent)."""
    if node.count() != 1:
        raise ClickRefused('点击目标不唯一；不猜选')
    first = target_state(node)
    if first.get('ready') is not True:
        raise ClickRefused('点击目标不可见、禁用、被遮挡或位于视口之外' + (('（遮挡：'+first['blocker']+'）') if first.get('blocker') else ''))
    time.sleep(settle)
    if node.count() != 1:
        raise ClickRefused('点击目标已改变；不点击')
    second = target_state(node)
    if second != first or second.get('ready') is not True:
        raise ClickRefused('点击目标尚未稳定；不点击')
    return second


_last = {}


def human_move(page, x: float, y: float, *, rng=random) -> None:
    """Curved, eased pointer path from the last known point to (x, y)."""
    start = _last.get(id(page)) or (x + rng.uniform(-180, 180), y + rng.uniform(-120, 120))
    sx, sy = start
    dist = math.hypot(x - sx, y - sy)
    steps = max(8, min(40, int(dist / 18)))
    # one control point offset perpendicular to the path
    mx, my = (sx + x) / 2, (sy + y) / 2
    nx, ny = -(y - sy), (x - sx)
    norm = math.hypot(nx, ny) or 1
    bend = rng.uniform(-.25, .25) * dist
    cx, cy = mx + nx / norm * bend, my + ny / norm * bend
    for i in range(1, steps + 1):
        t = i / steps
        t = t * t * (3 - 2 * t)  # ease in-out
        px = (1 - t) ** 2 * sx + 2 * (1 - t) * t * cx + t * t * x
        py = (1 - t) ** 2 * sy + 2 * (1 - t) * t * cy + t * t * y
        page.mouse.move(px + rng.uniform(-.6, .6), py + rng.uniform(-.6, .6))
        time.sleep(rng.uniform(.004, .016))
    page.mouse.move(x, y)
    _last[id(page)] = (x, y)


def safe_click(page, node, *, before_input=None, human: bool | None = None, rng=random) -> dict:
    """Occlusion-checked native click; with human input a curved approach and press dwell."""
    point = checked_point(node)
    if before_input is not None:
        before_input()
    if human_input() if human is None else human:
        jx = point['x'] + rng.uniform(-.2, .2) * min(point['width'], 20)
        jy = point['y'] + rng.uniform(-.2, .2) * min(point['height'], 12)
        human_move(page, jx, jy, rng=rng)
        time.sleep(rng.uniform(.06, .2))
        page.mouse.down(); time.sleep(rng.uniform(.04, .12)); page.mouse.up()
        return dict(point, x=jx, y=jy, human=True)
    page.mouse.click(point['x'], point['y'])
    return dict(point, human=False)


def human_type(page, text: str, *, human: bool | None = None, rng=random, min_ms=35, max_ms=140) -> None:
    """Type into the focused element. Human mode: one character at a time with jitter and
    occasional short pauses; otherwise keyboard.insert_text (single native insert)."""
    if not (human_input() if human is None else human):
        page.keyboard.insert_text(text)
        return
    for ch in text:
        page.keyboard.insert_text(ch) if ord(ch) > 127 else page.keyboard.type(ch)
        time.sleep(rng.uniform(min_ms, max_ms) / 1000)
        if ch in '，。！？,.!? ' and rng.random() < .35:
            time.sleep(rng.uniform(.15, .45))


def install(target: Path = DEFAULT_LIB) -> dict:
    """pip --target install of the pinned patchright (no deps: reuses the locked pyee/greenlet)."""
    import subprocess
    target = Path(target).expanduser()
    if (target/'patchright').exists():
        return {'installed': False, 'reused': True, 'path': str(target)}
    target.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([sys.executable, '-m', 'pip', 'install', '--quiet', '--no-deps', '--target', str(target),
                        'patchright=='+PATCHRIGHT_VERSION], capture_output=True, text=True, timeout=600,
                       env=dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK='1'))
    if r.returncode:
        raise RuntimeError('patchright 安装失败：'+r.stderr[-300:])
    return {'installed': True, 'path': str(target)}


if __name__ == '__main__':
    import json
    if '--install' in sys.argv:
        print(json.dumps(install(), ensure_ascii=False))
    else:
        print(json.dumps({'driver': driver_name(), 'human_input': human_input(), 'patchright_lib': str(DEFAULT_LIB),
                          'patchright_ready': (DEFAULT_LIB/'patchright').exists()}, ensure_ascii=False))
