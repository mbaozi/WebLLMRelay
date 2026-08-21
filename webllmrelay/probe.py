"""平台适配诊断 CLI:供 deepseek/kimi 等平台实测选择器并回填 config。

用法:
    python -m webllmrelay.probe <key> --action probe     # dump 页面按钮/生成信号结构
    python -m webllmrelay.probe <key> --action dump      # dump 对话区元素结构
    python -m webllmrelay.probe <key> --action ask --q "问题"   # 实测一次文本问答
    python -m webllmrelay.probe <key> --action image --p "提示词"  # 实测一次生图

打开页面复用持久化登录态(与正式问答相同的 BrowserManager.session),
可见浏览器,方便观察。诊断结果用于反推该平台的真实选择器,
回填到 webllmrelay/config.py 的 BUILTIN_PROVIDERS。
"""
from __future__ import annotations

import argparse
import sys

from webllmrelay.adapters import get_adapter
from webllmrelay.browser import get_browser_manager
from webllmrelay.config import DEFAULT_TIMEOUT_MS, get_provider


def _dump_buttons(page) -> list[dict]:
    js = """
    () => {
      const buttons = [];
      document.querySelectorAll('button').forEach((b, i) => {
        const r = b.getBoundingClientRect();
        if (r.width > 20 && r.height > 20) {
          const t = ((b.getAttribute('aria-label')||'') + ' | ' +
                     (b.getAttribute('title')||'') + ' | ' + (b.innerText||'')).trim();
          buttons.push({i, t: t.slice(0, 40), w: Math.round(r.width), h: Math.round(r.height)});
        }
      });
      return buttons.slice(0, 40);
    }
    """
    return page.evaluate(js)


def _dump_signals(page) -> list[dict]:
    js = """
    () => {
      const sels = ['generating', 'streaming', 'stop', 'loading', 'sending', 'waiting', 'thinking'];
      const out = [];
      for (const s of sels) {
        document.querySelectorAll('[class*="' + s + '" i]').forEach(el => {
          const r = el.getBoundingClientRect();
          if (r.width > 10 && r.height > 10) {
            out.push({s, cls: (el.className||'').toString().slice(0, 70),
                      t: (el.innerText||'').trim().slice(0, 25)});
          }
        });
      }
      return out.slice(0, 30);
    }
    """
    return page.evaluate(js)


def _dump_messages(page) -> list[dict]:
    js = """
    () => {
      const sels = ['[class*="message"]', '[class*="chat"]', '[class*="conversation"]'];
      const out = [];
      const seen = new Set();
      for (const sel of sels) {
        document.querySelectorAll(sel).forEach(el => {
          if (seen.has(el)) return;
          seen.add(el);
          const r = el.getBoundingClientRect();
          const txt = (el.innerText || '').trim();
          if (r.width > 50 && r.height > 20 && txt) {
            out.push({sel, cls: (el.className||'').toString().slice(0, 60),
                      text: txt.slice(0, 80).replace(/\\n/g, ' | ')});
          }
        });
      }
      return out.slice(0, 40);
    }
    """
    return page.evaluate(js)


def main() -> int:
    parser = argparse.ArgumentParser(description="WebLLMRelay 平台适配诊断")
    parser.add_argument("key", help="平台 key,如 doubao / deepseek / kimi")
    parser.add_argument("--action", choices=["probe", "dump", "ask", "image"],
                        default="probe")
    parser.add_argument("--q", default="用一句话介绍你自己", help="ask 用的问题")
    parser.add_argument("--p", default="一只蓝色的鸟，插画", help="image 用的提示词")
    args = parser.parse_args()

    try:
        spec = get_provider(args.key)
    except KeyError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    print(f"平台 {args.key}({spec.name})  verified={spec.verified}", flush=True)

    manager = get_browser_manager()
    with manager.session(headless=spec.headless) as ctx:
        page = ctx.new_page()
        try:
            page.goto(spec.url, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)
            page.wait_for_timeout(5000)

            if args.action == "probe":
                print("\n== 可见按钮 ==")
                for b in _dump_buttons(page):
                    if b["t"]:
                        print(f"  [{b['i']}] {b['t']} ({b['w']}x{b['h']})")
                print("\n== 生成/状态信号元素 ==")
                for s in _dump_signals(page):
                    print(f"  [{s['s']}] {s['cls']} | {s['t']}")

            elif args.action == "dump":
                print("\n== 对话区元素 ==")
                for m in _dump_messages(page):
                    print(f"  [{m['sel']}] {m['cls']} | {m['text']}")

            elif args.action == "ask":
                driver = get_adapter(page, spec, args.key)
                ans = driver.ask(args.q)
                print(f"\n== 回答 ==\n{ans[:800]}")

            elif args.action == "image":
                driver = get_adapter(page, spec, args.key)
                imgs = driver.gen_image(args.p)
                print(f"\n== 图片 ({len(imgs)}) ==")
                for u in imgs:
                    print(" ", u)
        finally:
            page.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
