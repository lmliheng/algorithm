#!/usr/bin/env python3
"""Adelie SFT 最小对话页面（只用 Python 标准库，不依赖 gradio/flask）。

用法：
    python chat_server.py --ckpt sft_ckpt.pt --device npu:0 --port 8000
然后浏览器打开 http://<机器IP>:8000/

接口：
    GET  /            对话页面
    GET  /api/health  服务状态（device / max_new_tokens / ckpt）
    POST /api/chat    {"messages": [{"role": "user"|"assistant", "content": "..."}]}
                      返回 {"reply": "...", "elapsed_s": 1.23}
"""
import argparse
import json
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import torch  # noqa: E402
import adelie  # noqa: E402


HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Adelie SFT 对话</title>
<style>
:root {
  color-scheme: light;
  --brand-50: #e8f0fe; --brand-100: #d2e3fc; --brand-300: #8ab4f8; --brand-500: #4285f4;
  --brand-600: #1a73e8; --brand-700: #0b57d0;
  --gray-50: #f9fafb; --gray-100: #f3f4f6; --gray-200: #e5e7eb; --gray-300: #d1d5db;
  --gray-400: #9ca3af; --gray-500: #6b7280; --gray-600: #4b5563; --gray-900: #111827;
  --bg: #ffffff; --surface: #ffffff; --border: var(--gray-200); --control-border: var(--gray-300);
  --fg: var(--gray-900); --fg-muted: var(--gray-600); --fg-faint: var(--gray-500);
  --accent-bg: #111827; --accent-fg: #ffffff;
  --radius-control: 6px; --radius-card: 12px;
  --ease: cubic-bezier(0.2, 0.7, 0.3, 1);
}
.dark {
  color-scheme: dark;
  --bg: #000000; --surface: #0d0d0d; --border: #1f1f1f; --control-border: #303030;
  --fg: #f3f4f6; --fg-muted: #9ca3af; --fg-faint: #6b7280;
  --accent-bg: #f3f4f6; --accent-fg: #111827;
  --brand-600: #8ab4f8; --brand-700: #8ab4f8;
  --gray-50: #0d0d0d; --gray-100: #1f1f1f; --gray-200: #1f1f1f; --gray-300: #303030;
}
* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  margin: 0; background: var(--bg); color: var(--fg);
  font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto,
               "PingFang SC", "Microsoft YaHei", sans-serif;
  font-size: 14px; line-height: 1.5; -webkit-font-smoothing: antialiased;
  display: flex; flex-direction: column;
}
button, textarea { font: inherit; color: inherit; }
:focus-visible { outline: 3px solid rgb(107 114 128 / .4); outline-offset: 2px; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
kbd {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px; border: 1px solid var(--border); border-radius: 4px; padding: 1px 5px;
  color: var(--fg-muted); background: var(--gray-50);
}
.nav {
  position: sticky; top: 0; z-index: 10; height: 56px;
  border-bottom: 1px solid var(--border);
  background: color-mix(in srgb, var(--bg) 85%, transparent);
  backdrop-filter: blur(8px);
}
.nav-inner {
  max-width: 48rem; height: 100%; margin: 0 auto; padding: 0 16px;
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
}
.brand { display: flex; align-items: center; gap: 10px; min-width: 0; }
.logo {
  width: 28px; height: 28px; border-radius: 7px; background: var(--accent-bg); color: var(--accent-fg);
  display: grid; place-items: center; font-weight: 600; font-size: 14px; letter-spacing: -0.025em;
  flex: none;
}
.name { font-size: 15px; font-weight: 600; letter-spacing: -0.025em; white-space: nowrap; }
.nav-right { display: flex; align-items: center; gap: 8px; min-width: 0; }
.pill {
  border-radius: 9999px; border: 1px solid var(--border); padding: 4px 10px;
  font-size: 12px; color: var(--fg-muted); white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; max-width: 220px;
}
.pill .dot {
  display: inline-block; width: 6px; height: 6px; border-radius: 9999px;
  background: var(--brand-500); margin-right: 6px; vertical-align: 1px;
}
.pill.offline .dot { background: var(--gray-400); }
.btn {
  border: 1px solid var(--control-border); background: var(--surface); border-radius: var(--radius-control);
  padding: 6px 12px; font-size: 14px; font-weight: 500; cursor: pointer; white-space: nowrap;
  transition: background-color 150ms var(--ease), border-color 150ms var(--ease);
}
.btn:hover { background: var(--gray-100); }
.btn:disabled { opacity: .5; cursor: not-allowed; }
.shell {
  flex: 1; min-height: 0; width: 100%; max-width: 48rem; margin: 0 auto;
  padding: 0 16px; display: flex; flex-direction: column;
}
.messages {
  flex: 1; min-height: 0; overflow-y: auto; padding: 20px 0 8px;
  display: none; flex-direction: column; gap: 16px;
  scrollbar-width: thin; scrollbar-color: var(--control-border) transparent;
}
.messages.has-msg { display: flex; }
.msg { display: flex; flex-direction: column; gap: 4px; animation: rise 280ms var(--ease); }
@keyframes rise { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: none; } }
.msg.user { align-items: flex-end; }
.msg.assistant { align-items: flex-start; }
.bubble {
  max-width: 85%; padding: 8px 14px; border-radius: 12px; white-space: pre-wrap;
  overflow-wrap: anywhere; background: var(--gray-100);
}
.msg.assistant .bubble { background: transparent; padding: 0; border-radius: 0; max-width: 100%; }
.msg.assistant .bubble.pending { color: var(--fg-faint); display: inline-flex; align-items: center; gap: 5px; padding: 2px 0; }
.dotpulse { width: 6px; height: 6px; border-radius: 9999px; background: var(--fg-faint); animation: pulse 1.2s infinite ease-in-out; }
.dotpulse:nth-child(2) { animation-delay: .2s; }
.dotpulse:nth-child(3) { animation-delay: .4s; }
@keyframes pulse { 0%, 80%, 100% { opacity: .25; } 40% { opacity: 1; } }
.error-box {
  font-size: 13px; color: #b91c1c; background: #fef2f2; border-radius: 8px;
  padding: 8px 12px; max-width: 100%;
}
.dark .error-box { color: #f87171; background: #450a0a; }
.error-box button {
  margin-left: 8px; border: 1px solid currentColor; background: transparent; color: inherit;
  border-radius: var(--radius-control); padding: 1px 8px; font-size: 12px; cursor: pointer;
}
.meta { font-size: 12px; color: var(--fg-faint); }
.empty {
  flex: 1; min-height: 0; overflow-y: auto; display: flex; align-items: center; justify-content: center;
  padding: 24px 0;
  background-image: radial-gradient(rgb(26 115 232 / .14) 1px, transparent 1px);
  background-size: 22px 22px;
  -webkit-mask-image: linear-gradient(to bottom, transparent, #000 12%, #000 88%, transparent);
  mask-image: linear-gradient(to bottom, transparent, #000 12%, #000 88%, transparent);
}
.empty-inner { max-width: 30rem; text-align: center; padding: 0 8px; }
.eyebrow {
  margin: 0 0 10px; font-size: 12px; font-weight: 600; letter-spacing: .08em;
  color: var(--brand-700); text-transform: uppercase;
}
.empty h1 { margin: 0 0 8px; font-size: 30px; font-weight: 600; letter-spacing: -0.025em; }
.empty h1 .accent { color: var(--brand-600); }
.empty .sub { margin: 0 0 20px; color: var(--fg-muted); }
.chips { display: grid; grid-template-columns: 1fr; gap: 8px; }
@media (min-width: 640px) { .chips { grid-template-columns: 1fr 1fr; } }
.chip {
  text-align: left; border: 1px solid var(--border); background: var(--surface); border-radius: var(--radius-card);
  padding: 12px 14px; font-size: 13px; cursor: pointer; color: var(--fg);
  transition: border-color 150ms var(--ease);
}
.chip:hover { border-color: var(--gray-400); }
.composer {
  border: 1px solid var(--control-border); border-radius: var(--radius-card); background: var(--surface);
  padding: 10px 10px 8px; margin-top: 8px;
  transition: border-color 150ms var(--ease);
}
.composer:focus-within { border-color: var(--gray-400); }
.composer textarea {
  width: 100%; border: 0; outline: 0; resize: none; background: transparent;
  padding: 2px 4px; min-height: 24px; max-height: 160px; line-height: 1.5;
}
.composer textarea::placeholder { color: var(--fg-faint); }
.composer-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 4px; }
.hint { font-size: 11px; color: var(--fg-faint); }
.hint kbd { margin: 0 1px; }
@media (max-width: 639px) { .hint { display: none; } .pill { max-width: 140px; } }
.send {
  margin-left: auto; min-height: 40px; padding: 0 16px; border: 0; border-radius: var(--radius-control);
  background: var(--accent-bg); color: var(--accent-fg); font-size: 14px; font-weight: 500; cursor: pointer;
  transition: opacity 150ms var(--ease);
}
.send:hover { opacity: .9; }
.send:disabled { opacity: .45; cursor: not-allowed; }
.disclaimer { margin: 8px 0 12px; text-align: center; font-size: 11px; color: var(--fg-faint); }
@media (prefers-reduced-motion: reduce) { * { animation: none !important; transition: none !important; } }
</style>
</head>
<body>
<header class="nav">
  <div class="nav-inner">
    <div class="brand"><span class="logo" aria-hidden="true">A</span><span class="name">Adelie Chat</span></div>
    <div class="nav-right">
      <span class="pill" id="status"><span class="dot"></span><span id="statusText">连接中…</span></span>
      <button class="btn" id="clearBtn" type="button">清空</button>
      <button class="btn" id="themeBtn" type="button" aria-label="切换深浅色">深色</button>
    </div>
  </div>
</header>
<main class="shell">
  <div class="messages" id="messages" role="log" aria-live="polite"></div>
  <section class="empty" id="empty">
    <div class="empty-inner">
      <p class="eyebrow">SFT · Adelie 0.5B</p>
      <h1>和 <span class="accent">Adelie</span> 聊聊</h1>
      <p class="sub">本机 sft_ckpt.pt 实时生成，回答可能不准确。</p>
      <div class="chips" id="chips">
        <button class="chip" type="button">你好，请介绍一下你自己。</button>
        <button class="chip" type="button">中国的首都是哪里？</button>
        <button class="chip" type="button">请用一句话解释什么是人工智能。</button>
        <button class="chip" type="button">给我讲一个简短的睡前故事。</button>
      </div>
    </div>
  </section>
  <form class="composer" id="composer" autocomplete="off">
    <label class="sr-only" for="input">输入消息</label>
    <textarea id="input" rows="1" placeholder="输入消息…"></textarea>
    <div class="composer-foot">
      <span class="hint"><kbd>Enter</kbd> 发送 · <kbd>Shift+Enter</kbd> 换行</span>
      <button class="send" id="sendBtn" type="submit">发送</button>
    </div>
  </form>
  <p class="disclaimer">回答由本地模型实时生成，仅供参考。</p>
</main>
<script>
(function () {
  var messagesEl = document.getElementById('messages');
  var emptyEl = document.getElementById('empty');
  var inputEl = document.getElementById('input');
  var composerEl = document.getElementById('composer');
  var sendBtn = document.getElementById('sendBtn');
  var clearBtn = document.getElementById('clearBtn');
  var themeBtn = document.getElementById('themeBtn');
  var statusEl = document.getElementById('status');
  var statusText = document.getElementById('statusText');
  var state = { history: [], pending: false };

  // 深色模式：默认跟随系统，手动选择存 localStorage
  function applyTheme(dark) {
    document.documentElement.classList.toggle('dark', dark);
    themeBtn.textContent = dark ? '浅色' : '深色';
  }
  var saved = localStorage.getItem('adelie-theme');
  var prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
  applyTheme(saved ? saved === 'dark' : prefersDark);
  themeBtn.addEventListener('click', function () {
    var dark = !document.documentElement.classList.contains('dark');
    applyTheme(dark);
    localStorage.setItem('adelie-theme', dark ? 'dark' : 'light');
  });

  function scrollToBottom() { messagesEl.scrollTop = messagesEl.scrollHeight; }
  function setEmpty(show) {
    emptyEl.style.display = show ? '' : 'none';
    messagesEl.classList.toggle('has-msg', !show);
  }
  function addUser(text) {
    var wrap = document.createElement('div');
    wrap.className = 'msg user';
    var bubble = document.createElement('div');
    bubble.className = 'bubble';
    bubble.textContent = text;
    wrap.appendChild(bubble);
    messagesEl.appendChild(wrap);
    scrollToBottom();
  }
  function addAssistantPending() {
    var wrap = document.createElement('div');
    wrap.className = 'msg assistant';
    var bubble = document.createElement('div');
    bubble.className = 'bubble pending';
    bubble.innerHTML = '<span class="dotpulse"></span><span class="dotpulse"></span><span class="dotpulse"></span><span class="sr-only">正在生成…</span>';
    wrap.appendChild(bubble);
    messagesEl.appendChild(wrap);
    scrollToBottom();
    return wrap;
  }
  function addAssistant(text, elapsed) {
    var wrap = document.createElement('div');
    wrap.className = 'msg assistant';
    var bubble = document.createElement('div');
    bubble.className = 'bubble';
    bubble.textContent = text;
    wrap.appendChild(bubble);
    if (elapsed) {
      var meta = document.createElement('div');
      meta.className = 'meta';
      meta.textContent = '用时 ' + elapsed + ' 秒';
      wrap.appendChild(meta);
    }
    messagesEl.appendChild(wrap);
    scrollToBottom();
  }
  function addError(text, retryText) {
    var wrap = document.createElement('div');
    wrap.className = 'msg assistant';
    var box = document.createElement('div');
    box.className = 'error-box';
    box.textContent = text;
    if (retryText) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.textContent = '重试';
      btn.addEventListener('click', function () { wrap.remove(); send(retryText); });
      box.appendChild(btn);
    }
    wrap.appendChild(box);
    messagesEl.appendChild(wrap);
    scrollToBottom();
  }
  function setPending(p) {
    state.pending = p;
    sendBtn.disabled = p;
  }

  function send(text) {
    text = (text || '').trim();
    if (!text || state.pending) return;
    setEmpty(false);
    addUser(text);
    state.history.push({ role: 'user', content: text });
    setPending(true);
    var pendingEl = addAssistantPending();
    fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ messages: state.history })
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) throw new Error(data.error || ('请求失败（HTTP ' + res.status + '）'));
        return data;
      });
    }).then(function (data) {
      pendingEl.remove();
      var reply = (data.reply || '').trim() || '（空回复）';
      addAssistant(reply, data.elapsed_s);
      state.history.push({ role: 'assistant', content: reply });
    }).catch(function (err) {
      pendingEl.remove();
      state.history.pop();
      addError('生成失败：' + (err && err.message ? err.message : '网络错误'), text);
    }).finally(function () { setPending(false); });
  }

  composerEl.addEventListener('submit', function (e) {
    e.preventDefault();
    var text = inputEl.value;
    inputEl.value = '';
    inputEl.style.height = 'auto';
    send(text);
  });
  inputEl.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey) {
      // 中文/日文输入法选词时的回车只是确认候选，不能发送
      if (e.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      composerEl.requestSubmit ? composerEl.requestSubmit() : composerEl.dispatchEvent(new Event('submit', { cancelable: true }));
    }
  });
  inputEl.addEventListener('input', function () {
    inputEl.style.height = 'auto';
    inputEl.style.height = Math.min(inputEl.scrollHeight, 160) + 'px';
  });
  document.getElementById('chips').addEventListener('click', function (e) {
    var chip = e.target.closest('.chip');
    if (!chip || state.pending) return;
    send(chip.textContent);
  });
  clearBtn.addEventListener('click', function () {
    if (state.pending) return;
    state.history = [];
    messagesEl.innerHTML = '';
    setEmpty(true);
    inputEl.focus();
  });

  fetch('/api/health').then(function (r) { return r.json(); }).then(function (info) {
    statusText.textContent = (info.device || 'cpu') + ' · 最多 ' + info.max_new_tokens + ' token';
  }).catch(function () {
    statusEl.classList.add('offline');
    statusText.textContent = '服务未连接';
  });
  setEmpty(true);
  inputEl.focus();
})();
</script>
</body>
</html>
"""


def build_prompt_ids(tokenizer, messages, max_len):
    """按 ChatML 模板把多轮 messages 拼成 prompt ids，超长从左侧截断。"""
    im_start = adelie._tok_id(tokenizer, adelie.IM_START)
    im_end = adelie._tok_id(tokenizer, adelie.IM_END)
    nl = tokenizer.encode("\n", add_special_tokens=False).ids[0]
    ids = []
    for m in messages:
        role = m["role"]
        ids += [im_start] + tokenizer.encode(role + "\n", add_special_tokens=False).ids
        ids += tokenizer.encode(m["content"], add_special_tokens=False).ids
        ids += [im_end, nl]
    ids += [im_start] + tokenizer.encode("assistant\n", add_special_tokens=False).ids
    if len(ids) > max_len:
        ids = ids[-max_len:]
    return ids


class ChatEngine:
    def __init__(self, ckpt_path, device_arg, max_new_tokens=128, temperature=0.8, top_k=50):
        self.device = adelie.pick_device(device_arg)
        self.config = adelie.AdelieConfig()
        self.model = adelie.Adelie(self.config)
        ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
        state = ckpt["model"] if isinstance(ckpt, dict) and "model" in ckpt else ckpt
        self.model.load_state_dict(state)
        self.model.to(self.device).eval()
        self.tokenizer = adelie._load_tokenizer()
        self.im_end = adelie._tok_id(self.tokenizer, adelie.IM_END)
        self.ckpt_path = ckpt_path
        self.max_new_tokens = max_new_tokens
        self.temperature = temperature
        self.top_k = top_k
        self.lock = threading.Lock()   # 一次只生成一条，避免多请求同时占显存

    def reply(self, messages):
        max_prompt = max(1, self.config.T - self.max_new_tokens)
        prompt_ids = build_prompt_ids(self.tokenizer, messages, max_prompt)
        idx = torch.tensor([prompt_ids], dtype=torch.long, device=self.device)
        with self.lock, torch.no_grad():
            out = self.model.generate(idx, self.max_new_tokens,
                                      temperature=self.temperature, top_k=self.top_k,
                                      stop_id=self.im_end)[0]
        out = out[len(prompt_ids):].tolist()
        if self.im_end in out:
            out = out[:out.index(self.im_end)]
        return self.tokenizer.decode(out, skip_special_tokens=True).strip()


ENGINE = None


class Handler(BaseHTTPRequestHandler):
    server_version = "AdelieChat/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def _send(self, code, body, ctype):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, HTML, "text/html; charset=utf-8")
        elif path == "/api/health":
            info = {"ok": True, "device": ENGINE.device, "ckpt": os.path.basename(ENGINE.ckpt_path),
                    "max_new_tokens": ENGINE.max_new_tokens,
                    "temperature": ENGINE.temperature, "top_k": ENGINE.top_k}
            self._send(200, json.dumps(info, ensure_ascii=False), "application/json; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/api/chat":
            self._send(404, "not found", "text/plain; charset=utf-8")
            return
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
            if n <= 0 or n > 1_000_000:
                raise ValueError("请求体为空或过大")
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            messages = req.get("messages")
            if not isinstance(messages, list) or not messages:
                raise ValueError("messages 不能为空")
            clean = []
            for m in messages[-40:]:      # 只保留最近 40 条，防止请求无限增长
                if (isinstance(m, dict) and m.get("role") in ("user", "assistant")
                        and isinstance(m.get("content"), str)):
                    clean.append({"role": m["role"], "content": m["content"][:8000]})
            if not clean or clean[-1]["role"] != "user":
                raise ValueError("最后一条必须是 user 消息")
            t0 = time.time()
            reply = ENGINE.reply(clean)
            body = json.dumps({"reply": reply, "elapsed_s": round(time.time() - t0, 2)},
                              ensure_ascii=False)
            self._send(200, body, "application/json; charset=utf-8")
        except ValueError as e:
            self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False),
                       "application/json; charset=utf-8")
        except Exception as e:
            traceback.print_exc()
            self._send(500, json.dumps({"error": f"服务端错误：{e}"}, ensure_ascii=False),
                       "application/json; charset=utf-8")


def main():
    parser = argparse.ArgumentParser(description="Adelie SFT 最小对话页面")
    parser.add_argument("--ckpt", default="sft_ckpt.pt")
    parser.add_argument("--device", default=None,
                        help="npu / npu:0 / cuda:0 / mps / cpu；不写自动检查")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--max-new-tokens", type=int, default=128)
    parser.add_argument("--temperature", type=float, default=0.8)
    parser.add_argument("--top-k", type=int, default=50)
    args = parser.parse_args()

    if not os.path.exists(args.ckpt):
        raise SystemExit(f"找不到 checkpoint: {args.ckpt}")
    global ENGINE
    t0 = time.time()
    print(f"加载 {args.ckpt} ...", flush=True)
    ENGINE = ChatEngine(args.ckpt, args.device, args.max_new_tokens, args.temperature, args.top_k)
    print(f"加载完成，用时 {time.time() - t0:.1f}s，device={ENGINE.device}", flush=True)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"对话页面: http://{args.host}:{args.port}/ （Ctrl+C 退出）", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
