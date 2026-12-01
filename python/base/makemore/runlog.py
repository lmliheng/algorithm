"""runlog.py —— makemore 训练记录器

一次训练 = 一行 JSON（runs.jsonl），同时自动生成给人看的 RUNS.md 和每步 loss 轨迹。

用法（三步）：

    from runlog import Run
    # 有模型容器就直接传 model，层和参数会自动取（Sequential 也行）
    run = Run(stage="mlp+bn", note="6层tanh", model=model,
              block_size=3, n_embd=10, batch_size=32, lr=0.1, n_steps=200000)
    # 没有容器时照旧：Run(stage=..., layers=Layers, params=parameters, ...)

    for i in range(n_steps):
        ...
        if i % 100 == 0:
            run.step(i, loss.item())      # 训练 loss 曲线

    run.finish(train=split_loss("train"), dev=split_loss("dev"), test=split_loss("test"))

    from runlog import table
    table()          # 打印所有历史记录（表格）

注意：split_loss 现在只 print，要在函数末尾加一行 `return loss.item()`，才能把数传进来。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import unicodedata
from datetime import datetime
from pathlib import Path

# 所有记录都落在 runlog.py 同级目录（不受 notebook 的 cwd 影响）；测试时可用 RUNLOG_DIR 覆盖
_ROOT = Path(os.environ.get("RUNLOG_DIR") or Path(__file__).resolve().parent)
JSONL_PATH = _ROOT / "runs.jsonl"
MD_PATH = _ROOT / "RUNS.md"
TRACE_DIR = _ROOT / "runs"

# 表格里固定显示的列（其余配置项收进 cfg，用 detail() 看）
_COLS = ["#", "stage", "arch", "params", "steps", "bs", "lr", "train", "dev", "test", "ms/step", "note"]


# ---------------------------------------------------------------- 小工具

def _git_sha() -> str:
    # 用 runlog.py 所在目录（而不是可被 RUNLOG_DIR 覆盖的记录目录）去问 git
    repo_dir = Path(__file__).resolve().parent
    try:
        r = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3,
        )
        return r.stdout.strip()
    except Exception:
        return ""


def count_params(params) -> int | None:
    """参数总量（含所有 requires_grad 与否的叶子张量）。"""
    try:
        return int(sum(p.nelement() for p in params))
    except Exception:
        return None


def _iter_layers(obj):
    """list / 有 .layers 的容器（Sequential）/ 单层 → 可遍历的层序列。"""
    if obj is None:
        return []
    if hasattr(obj, "layers"):
        return list(obj.layers)
    try:
        return list(obj)
    except TypeError:
        return [obj]


def _flat_layers(obj):
    """递归展开嵌套容器（Sequential 里套 Sequential）。"""
    out = []
    for layer in _iter_layers(obj):
        if hasattr(layer, "layers"):
            out.extend(_flat_layers(layer))
        else:
            out.append(layer)
    return out


def auto_arch(layers) -> str:
    """从层列表/容器认出结构，生成 "E10→30→300bnt→…→27bn"。

    E=嵌入维度，t=tanh，bn=BatchNorm；Sequential 这类容器会被展开。
    """
    toks: list[str] = []
    expect_fan_in = True
    for layer in _flat_layers(layers):
        cls = type(layer).__name__
        try:
            if cls == "Linear":
                w = layer.weight
                # torch.nn.Linear 的 weight 是 (out, in)，本 notebook 自写的 Linear 是 (in, out)
                if hasattr(layer, "in_features"):
                    fan_in, fan_out = int(layer.in_features), int(layer.out_features)
                else:
                    fan_in, fan_out = int(w.shape[0]), int(w.shape[1])
                if expect_fan_in:
                    toks.append(str(fan_in))
                toks.append(str(fan_out))
                expect_fan_in = False
            elif cls in ("Embedding", "EmbeddingBag"):
                toks.append(f"E{int(layer.weight.shape[1])}")
                expect_fan_in = True
            elif cls == "Tanh":
                if toks:
                    toks[-1] += "t"
            elif cls.startswith("BatchNorm"):
                if toks:
                    toks[-1] += "bn"
        except Exception:
            continue
    return "→".join(toks)


def _fmt_num(v, nd=4):
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def _fmt_params(v):
    if not v:
        return "-"
    for unit, div in (("M", 1_000_000), ("k", 1_000)):
        if v >= div:
            return f"{v / div:.1f}{unit}"
    return str(v)


def _dw(s) -> int:
    """显示宽度：中日韩全角字符算 2 格。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in str(s))


def _pad(s, width, align="left"):
    s = str(s)
    fill = " " * max(0, width - _dw(s))
    return fill + s if align == "right" else s + fill


def _render(headers, rows, aligns):
    widths = [max([_dw(h)] + [_dw(r[i]) for r in rows]) for i, h in enumerate(headers)]
    line = "  ".join(_pad(h, widths[i]) for i, h in enumerate(headers))
    sep = "  ".join("-" * w for w in widths)
    out = [line, sep]
    for r in rows:
        out.append("  ".join(_pad(c, widths[i], aligns[i]) for i, c in enumerate(r)))
    return "\n".join(out)


# ---------------------------------------------------------------- 记录器

class Run:
    """一次训练。step() 记曲线，finish() 落盘一行记录。"""

    def __init__(self, stage: str, note: str = "", layers=None, params=None,
                 model=None, trace=True, **cfg):
        self.stage = stage
        self.note = note
        # 传了容器（Sequential 之类）就自动取它的层和参数，不用再手抄一遍
        if model is not None:
            layers = model
            if params is None and hasattr(model, "parameters"):
                params = model.parameters()
        self.arch = cfg.pop("arch", None) or auto_arch(layers)
        self.n_params = cfg.pop("n_params", None) or count_params(params)
        self.cfg = dict(cfg)
        self.t0 = time.time()
        self.history: list[tuple[int, float | None, float | None]] = []
        self._trace = None
        if trace:
            try:
                TRACE_DIR.mkdir(parents=True, exist_ok=True)
                self.id = datetime.now().strftime("%Y-%m-%dT%H-%M-%S") + "_" + stage
                self._trace = open(TRACE_DIR / f"{self.id}.csv", "w", encoding="utf-8")
                self._trace.write("step,train,dev\n")
            except Exception:
                self._trace = None

    # -- 训练循环里调用
    def step(self, i: int, train: float | None = None, dev: float | None = None):
        self.history.append((int(i), train, dev))
        if self._trace is not None:
            try:
                self._trace.write(f"{i},{'' if train is None else train},{'' if dev is None else dev}\n")
                if len(self.history) % 200 == 0:
                    self._trace.flush()
            except Exception:
                pass

    # -- 收尾
    def finish(self, train=None, dev=None, test=None, evaluate=None, note=None):
        if evaluate is not None:
            for name in ("train", "dev", "test"):
                if {"train": train, "dev": dev, "test": test}[name] is not None:
                    continue
                try:
                    v = evaluate(name)
                    if name == "train":
                        train = v
                    elif name == "dev":
                        dev = v
                    else:
                        test = v
                except Exception:
                    pass

        secs = time.time() - self.t0
        steps = [h[0] for h in self.history]
        n_steps = self.cfg.get("n_steps") or (steps[-1] + 1 if steps else None)
        ms = (secs / n_steps * 1000) if n_steps else None

        # dev 曲线里的最优值与步数
        devs = [(h[0], h[2]) for h in self.history if h[2] is not None]
        best_dev, best_dev_step = (min(devs, key=lambda t: t[1])[1], min(devs, key=lambda t: t[1])[0]) if devs else (None, None)

        if train is None and self.history:
            train = self.history[-1][1]

        if self._trace is not None:
            try:
                self._trace.close()
            except Exception:
                pass

        rec = {
            "seq": _next_seq(),
            "id": getattr(self, "id", datetime.now().strftime("%Y-%m-%dT%H-%M-%S")),
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "stage": self.stage,
            "arch": self.arch,
            "n_params": self.n_params,
            "n_steps": n_steps,
            "secs": round(secs, 1),
            "ms_per_step": None if ms is None else round(ms, 2),
            "train_loss": None if train is None else float(train),
            "dev_loss": None if dev is None else float(dev),
            "test_loss": None if test is None else float(test),
            "best_dev": None if best_dev is None else float(best_dev),
            "best_dev_step": best_dev_step,
            "note": note if note is not None else self.note,
            "git": _git_sha(),
            "cfg": self.cfg,
        }
        _append_jsonl(rec)
        write_markdown()
        return rec


def _next_seq() -> int:
    return len(_load()) + 1


def _append_jsonl(rec: dict):
    JSONL_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(JSONL_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _load() -> list[dict]:
    if not JSONL_PATH.exists():
        return []
    out = []
    with open(JSONL_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


# ---------------------------------------------------------------- 看板

def _row(r, key="seq"):
    return [
        r.get("seq", "?"),
        r.get("stage", "-"),
        r.get("arch") or "-",
        _fmt_params(r.get("n_params")),
        r.get("n_steps") or "-",
        (r.get("cfg") or {}).get("batch_size", "-"),
        (r.get("cfg") or {}).get("lr", "-"),
        _fmt_num(r.get("train_loss")),
        _fmt_num(r.get("dev_loss")),
        _fmt_num(r.get("test_loss")),
        _fmt_num(r.get("ms_per_step"), 2),
        r.get("note") or "",
    ]


_ALIGNS = ["right", "left", "left", "right", "right", "right", "right",
           "right", "right", "right", "right", "left"]


def table(sort: str = "seq", limit: int | None = None) -> str:
    """打印历史记录。sort='dev' 按 dev loss 升序排（排行榜）。"""
    recs = _load()
    if not recs:
        print("（还没有记录，跑一次训练并调用 run.finish() 之后就有了）")
        return ""
    if sort == "dev":
        recs.sort(key=lambda r: (r.get("dev_loss") is None, r.get("dev_loss") or 9e9))
    else:
        recs.sort(key=lambda r: r.get("seq", 0))
    if limit:
        recs = recs[-limit:]
    txt = _render(_COLS, [_row(r) for r in recs], _ALIGNS)
    print(txt)
    return txt


def detail(seq: int):
    """看某一次的完整配置（把 cfg 里的所有键展开打印）。"""
    for r in _load():
        if r.get("seq") == seq:
            for k, v in r.items():
                if k == "cfg":
                    continue
                print(f"{k:>14}: {v:.4f}" if isinstance(v, float) else f"{k:>14}: {v}")
            if r.get("cfg"):
                print(f"{'cfg':>14}:")
                for k, v in r["cfg"].items():
                    print(f"                {k} = {v}")
            return r
    print(f"没有第 {seq} 号记录")


def curves(seqs=None, smooth: int = 0):
    """画 loss 曲线（train 实线 / dev 虚线）。smooth>1 做移动平均。"""
    import matplotlib.pyplot as plt

    recs = _load()
    if seqs:
        recs = [r for r in recs if r.get("seq") in seqs]
    fig, ax = plt.subplots(figsize=(8, 4.5))
    for r in recs:
        p = TRACE_DIR / f"{r['id']}.csv"
        if not p.exists():
            continue
        xs, tr, dv = [], [], []
        for line in p.read_text(encoding="utf-8").splitlines()[1:]:
            parts = line.split(",")
            if len(parts) < 3:
                continue
            xs.append(int(parts[0]))
            tr.append(float(parts[1]) if parts[1] else float("nan"))
            dv.append(float(parts[2]) if parts[2] else float("nan"))
        if smooth and smooth > 1:
            tr = _smooth(tr, smooth)
            dv = _smooth(dv, smooth)
        ax.plot(xs, tr, label=f"#{r['seq']} {r.get('stage','')} train")
        if any(v == v for v in dv):
            ax.plot(xs, dv, "--", label=f"#{r['seq']} {r.get('stage','')} dev")
    ax.set_xlabel("step")
    ax.set_ylabel("loss")
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8)
    ax.set_title("makemore training")
    return fig


def _smooth(vals, k):
    import math
    out = []
    for i in range(len(vals)):
        w = [v for v in vals[max(0, i - k + 1):i + 1] if v == v]
        out.append(sum(w) / len(w) if w else math.nan)
    return out


def write_markdown():
    """重新生成 RUNS.md（GitHub 上直接可读的成绩单）。"""
    recs = _load()
    if not recs:
        return
    recs.sort(key=lambda r: r.get("seq", 0))
    lines = ["# makemore 训练记录", "",
             "由 `runlog.py` 自动生成，别手改（跑一次训练会整体重写）。",
             "表格列：参数=参数总量，train/dev/test=全量 split 的交叉熵，ms/step=每步耗时。", "",
             "| # | stage | 结构 | 参数 | steps | bs | lr | train | dev | test | ms/step | git | 备注 |",
             "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|"]
    for r in recs:
        cfg = r.get("cfg") or {}
        lines.append("| {seq} | {stage} | {arch} | {p} | {steps} | {bs} | {lr} | {tr} | {dv} | {te} | {ms} | {git} | {note} |".format(
            seq=r.get("seq", "?"), stage=r.get("stage", "-"), arch=r.get("arch") or "-",
            p=_fmt_params(r.get("n_params")), steps=r.get("n_steps") or "-",
            bs=cfg.get("batch_size", "-"), lr=cfg.get("lr", "-"),
            tr=_fmt_num(r.get("train_loss")), dv=_fmt_num(r.get("dev_loss")),
            te=_fmt_num(r.get("test_loss")), ms=_fmt_num(r.get("ms_per_step"), 2),
            git=r.get("git") or "-", note=(r.get("note") or "").replace("|", "/"),
        ))
    best = [r for r in recs if r.get("dev_loss") is not None]
    if best:
        b = min(best, key=lambda r: r["dev_loss"])
        lines += ["", f"当前最好：**#{b['seq']} {b['stage']}**，dev = {b['dev_loss']:.4f}"
                      f"（{b.get('n_steps') or '?'} 步，{_fmt_params(b.get('n_params'))} 参数）"]
    MD_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
