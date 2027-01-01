# -*- coding: utf-8 -*-
"""
下载动物图片数据集并生成多类型图文问答（视觉对齐阶段用）：
    train.jsonl / val.jsonl + images/，行格式与 qwen3-VL.py 的 ImageTextDataset 一致：
        {"image": "cat_000.jpg", "question": "图片中是什么动物？", "answer": "这是一只猫。"}

相对旧版（6 类 × 每类 20 张 × 只有「是什么动物」一种问法），按 README「扩大数据规模、
丰富视觉语义」（视觉对齐加强）改成：
1. 24 个动物类别（README：24 类平均每类 100 / 200～500 / 830～2080 张）。
2. 规模档位 --preset：smoke 20 / minimal 100 / start 300 / expand 1000 张每类
   （约 480 / 2400 / 7200 / 24000 张，对应 README 的冒烟、最小实验、推荐起点、扩展实验）。
3. 7 类视觉问答（物体识别 / 属性（颜色）/ 行为 / 场景 / 数量 / 比较 / 关系），
   标注全部来自 Commons 的可核对信息（分类名/文件名），不凭空编答案：
   - 物体识别：每张图都有，「图片中是什么动物？」→「这是一只猫。」
   - 属性识别（颜色）：分类名/文件名里出现颜色词（White cats、A black cat…）时生成
     「图中的猫是什么颜色的？」→「图中的猫主要是黑色的。」
   - 行为识别：分类名/文件名里出现动作词（Sleeping cats、Cats eating、X walking…）时生成
     「图中的猫正在做什么？」→「图中的猫正在睡觉。」
   - 场景理解 / 关系（位置）：分类名/文件名里出现地点词（Cats in snow、X on grass…）时生成
     「图中的猫处于什么环境中？」/「图中的猫在哪里？」→「图中的猫在雪地里。」
   - 数量识别：Commons 有现成的「按数量」子分类（Cats by quantity → 1 cat / 2 cats / 3 cats …，
     狗的 2 dogs 就有 800+ 张），直接取这些真实照片 →
     「图片中有几只猫？」→「图片中有两只猫。」（鸟类等没有数量子分类的类别就没有这一类）
   - 属性比较：把两种动物的图左右拼成一张（Pillow）→「图中左边和右边分别是什么动物？」
     「左边是猫，右边是狗。」；两边都有颜色标签时再生成一条颜色比较问答。
   只有「属性比较」需要 Pillow 合成图片；没装 Pillow 时自动跳过这一类，其余照常。
4. 先按图片划分 train / val（同类的图片整体分边），再生成问答行，同一张图不会同时
   出现在训练集和验证集。
5. manifest.json（输出目录下）记录「Commons 标题 → 文件名 + 属性标签」，重复运行按标题复用
   已下载图片（不重复下载、不串号），断点续跑。

数据来源：Wikimedia Commons（自由授权），按分类及其子分类取照片缩略图（宽 512px，足够 CLIP 224 预处理）。
用法：
    python download_dataset.py                      # 默认 --preset start：24 类 × 300 张
    python download_dataset.py --preset smoke       # 冒烟：24 类 × 20 张
    python download_dataset.py --preset minimal     # 24 类 × 100 张（2400 张）
    python download_dataset.py --per-category 500   # 自定义每类张数
    python download_dataset.py --classes cat,dog    # 只跑部分类别（调试）
    python download_dataset.py --val-ratio 0        # 不切验证集，全部写 train.jsonl
"""
import argparse
import json
import math
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

try:
    from PIL import Image
except ImportError:  # 没有 Pillow 也能跑，只是不生成数量/比较样本
    Image = None

API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "LihengAnimalDataset/1.0 (https://github.com/lmliheng; contact: lmliheng@users.noreply.github.com) python-requests"
THUMB_WIDTH = 512
MIN_SIDE = 300
DOWNLOAD_INTERVAL_DEFAULT = 0.8  # 下载节流：每张图至少间隔这么久（Wikimedia 对高频缩略图请求会 429 锁一段时间）

# (文件名前缀, 中文动物名, 量词, Commons 分类, 标题里可能出现的英文名/幼崽名)
# 分类名都验证过存在且有图片（部分动物在 Commons 用学名分类：鹅 Anser anser、猫头鹰 Strigidae 等）
ANIMALS = [
    ("cat", "猫", "只", "Cats", ("cat", "cats", "kitten", "kittens")),
    ("dog", "狗", "只", "Dogs", ("dog", "dogs", "puppy", "puppies")),
    ("horse", "马", "匹", "Horses", ("horse", "horses", "foal", "foals", "mare", "stallion")),
    ("cattle", "牛", "头", "Cattle", ("cow", "cows", "cattle", "calf", "calves", "bull", "ox", "oxen")),
    ("sheep", "绵羊", "只", "Sheep", ("sheep", "lamb", "lambs", "ewe", "rams")),
    ("goat", "山羊", "只", "Goats", ("goat", "goats", "kid", "kids")),
    ("pig", "猪", "头", "Pigs", ("pig", "pigs", "piglet", "piglets", "swine", "hog", "boar")),
    ("rabbit", "兔子", "只", "Rabbits", ("rabbit", "rabbits", "bunny", "bunnies", "hare")),
    ("duck", "鸭子", "只", "Ducks", ("duck", "ducks", "duckling", "ducklings")),
    ("chicken", "鸡", "只", "Chickens", ("chicken", "chickens", "hen", "hens", "rooster", "chick", "chicks")),
    ("goose", "鹅", "只", "Anser anser", ("goose", "geese", "gosling", "goslings")),
    ("turkey", "火鸡", "只", "Turkeys", ("turkey", "turkeys")),
    ("pigeon", "鸽子", "只", "Pigeons", ("pigeon", "pigeons", "dove", "doves")),
    ("owl", "猫头鹰", "只", "Strigidae", ("owl", "owls")),
    ("parrot", "鹦鹉", "只", "Psittaciformes", ("parrot", "parrots", "parakeet", "macaw", "macaws", "cockatoo")),
    ("penguin", "企鹅", "只", "Spheniscidae", ("penguin", "penguins")),
    ("bear", "熊", "头", "Ursidae", ("bear", "bears", "cub", "cubs")),
    ("elephant", "大象", "头", "Elephantidae", ("elephant", "elephants")),
    ("lion", "狮子", "头", "Panthera leo", ("lion", "lions", "lioness")),
    ("tiger", "老虎", "头", "Panthera tigris", ("tiger", "tigers", "tigress")),
    ("giraffe", "长颈鹿", "只", "Giraffa camelopardalis", ("giraffe", "giraffes")),
    ("zebra", "斑马", "匹", "Zebras", ("zebra", "zebras")),
    ("deer", "鹿", "只", "Cervidae", ("deer", "stag", "stags", "elk")),
    ("squirrel", "松鼠", "只", "Sciuridae", ("squirrel", "squirrels")),
]

# README 的规模表：每类图片数（24 类）
PRESETS = {
    "smoke": 20,     # 480 张：流程冒烟
    "minimal": 100,  # 2400 张：最小实验
    "start": 300,    # 7200 张：推荐起点（4800～12000）
    "expand": 1000,  # 24000 张：扩展实验（20000～50000）
}

# ---------------- 问答模板 ----------------
OBJECT_QUESTIONS = ["图中是什么动物？", "图片里是什么动物？", "照片里是什么动物？", "这张图片里有哪种动物？"]
COLOR_QUESTIONS = ["图中的{zh}是什么颜色的？", "图中的{zh}主要是什么颜色？"]
BEHAVIOR_QUESTIONS = ["图中的{zh}正在做什么？", "图中的{zh}在干什么？"]
SCENE_QUESTIONS = ["图中的{zh}处于什么环境中？", "图中的{zh}在哪里？"]
COUNT_QUESTIONS = ["图片中有几{measure}{zh}？", "这张图片里有几{measure}{zh}？", "图中一共有几{measure}{zh}？"]

_NUM_CN = {1: "一", 2: "两", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九", 10: "十"}


def _compile(rules):
    return [(re.compile(rx, re.I), label) for rx, label in rules]


# 颜色（属性识别）：分类名/文件名英文关键词 → 中文回答
COLOR_RULES = _compile([
    (r"\bblack\b", "黑色"),
    (r"\bwhite\b", "白色"),
    (r"\bbrown\b", "棕色"),
    (r"\bgrey\b|\bgray\b", "灰色"),
    (r"\borange\b|\bginger\b", "橘色"),
    (r"\bred\b", "红色"),
    (r"\byellow\b", "黄色"),
    (r"\bgolden\b|\bgold\b", "金黄色"),
    (r"\bsilver\b", "银灰色"),
    (r"\bcream\b", "米白色"),
    (r"\bspotted\b|\bspots\b", "带斑点"),
    (r"\bstriped\b|\btabby\b|\bstripes\b", "有条纹"),
    (r"\bcalico\b", "三花"),
    (r"\btortoiseshell\b", "玳瑁色"),
])

# 行为（行为识别）
BEHAVIOR_RULES = _compile([
    (r"\bsleep(?:ing|s)?\b|\bnap(?:ping)?\b|\basleep\b", "睡觉"),
    (r"\beat(?:ing|s)?\b|\bfeed(?:ing)?\b", "进食"),
    (r"\bplay(?:ing|s)?\b", "玩耍"),
    (r"\brun(?:ning|s)?\b", "奔跑"),
    (r"\bwalk(?:ing|s)?\b", "行走"),
    (r"\bstand(?:ing|s)?\b", "站立"),
    (r"\bsit(?:ting|s)?\b|\bseated\b", "坐着"),
    (r"\bjump(?:ing|s)?\b|\bleap(?:ing)?\b", "跳跃"),
    (r"\bswim(?:ming|s)?\b", "游泳"),
    (r"\bfly(?:ing)?\b|\bin flight\b", "飞行"),
    (r"\bhunt(?:ing)?\b", "捕猎"),
    (r"\bdrink(?:ing|s)?\b", "喝水"),
    (r"\bclimb(?:ing|s)?\b", "攀爬"),
    (r"\bperch(?:ed|ing)?\b", "栖息"),
    (r"\bgraz(?:e|ing)\b", "吃草"),
    (r"\bfight(?:ing)?\b", "打斗"),
    (r"\blook(?:ing)? at\b|\blook(?:ing)? (?:at the )?(?:viewer|camera)\b", "看着镜头"),
    (r"\brest(?:ing)?\b", "休息"),
    (r"\bly(?:ing)\b|\breclin(?:e|ing)\b", "趴着"),
    (r"\bgroom(?:ing)?\b", "梳理毛发"),
    (r"\byawn(?:ing)?\b", "打哈欠"),
])

# 场景 / 位置（场景理解、关系）
SCENE_RULES = _compile([
    (r"\bin (?:the )?snow\b|\bsnow(?:y|fall)?\b", "雪地里"),
    (r"\bin (?:the )?water\b|\bnear water\b|\bwater'?s edge\b|\bon (?:the )?water\b", "水里"),
    (r"\bon (?:the )?(?:grass|lawn)\b|\bgrassland\b|\bmeadow\b", "草地上"),
    (r"\bforest\b|\bwoodland\b|\bwoods\b", "森林里"),
    (r"\bbeach\b|\bcoast\b|\bshore\b", "海滩上"),
    (r"\bdesert\b", "沙漠里"),
    (r"\bin (?:a |the )?trees?\b|\bon (?:a |the )?trees?\b", "树上"),
    (r"\bindoor(?:s)?\b|\binside\b|\bin (?:a |the )?room\b|\bon (?:a |the )?(?:sofa|couch|bed|chair)\b|\bat home\b", "室内"),
    (r"\bstreet\b|\broad\b", "街道上"),
    (r"\bzoo\b", "动物园里"),
    (r"\bfarm\b|\bpasture\b|\bfield\b", "农场里"),
    (r"\bgarden\b", "花园里"),
    (r"\bpark\b", "公园里"),
    (r"\bwindow\b|\bwindow ?sill\b", "窗边"),
    (r"\bmountain\b|\bhill\b", "山地"),
    (r"\briver\b|\bstream\b", "河边"),
    (r"\blake\b|\bpond\b", "水边"),
    (r"\bsea\b|\bocean\b", "海边"),
    (r"\bsavann?a(?:h)?\b", "草原上"),
    (r"\bnest\b", "巢穴里"),
    (r"\brocks?\b|\bstone(?:s)?\b", "岩石上"),
    (r"\bsand(?:y)?\b|\bdune(?:s)?\b", "沙地上"),
    (r"\bsky\b|\bin the air\b", "天空中"),
    (r"\bunderwater\b|\bunder water\b", "水下"),
    (r"\bice\b|\bice floe\b", "冰面上"),
])

TYPE_RULES = {"color": COLOR_RULES, "behavior": BEHAVIOR_RULES, "scene": SCENE_RULES}

# 明显不是动物照片的标题关键词（地图、绘画、标本、骨骼、脚印等），直接跳过
_JUNK_TITLE_WORDS = [
    "map", "maps", "distribution", "locator", "diagram", "chart", "graph", "logo", "logos",
    "coat of arms", "heraldry", "flag", "flags", "stamp", "stamps", "coin", "coins",
    "painting", "paintings", "drawing", "drawings", "engraving", "engravings", "lithograph",
    "illustration", "illustrations", "sculpture", "statue", "carving", "taxidermy",
    "specimen", "specimens", "skeleton", "skull", "anatomy", "dissection", "x-ray",
    "micrograph", "histology", "feces", "faeces", "dung", "scat", "paw print", "footprint",
    "footprints", "track", "tracks", "audio", "sound", "video", "icon", "silhouette",
    "cartoon", "plush", "stuffed toy", "mosaic", "relief", "tapestry", "stained glass",
    "fresco", "manuscript", "poster", "advertisement", "sign", "signage", "postage",
    "fossil", "embryo", "bones", "claws", "tooth", "teeth", "eggs", "egg",
]
SKIP_TITLE_RE = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in _JUNK_TITLE_WORDS) + r")\b", re.I)

# 明显不是「动物照片」的子分类（艺术、标本、解剖、手工艺品等），不再进入
_JUNK_SUBCAT_WORDS = _JUNK_TITLE_WORDS + [
    "low quality", "art", "in art", "in culture", "in popular culture", "in heraldry",
    "in literature", "in fiction", "in mythology", "in film", "in media", "in books",
    "information graphics", "sounds", "videos", "books", "literature", "films", "museums",
    "history", "people", "humans", "health", "diseases", "parasites", "veterinary",
    "meat", "food", "husbandry", "genetics", "breeding", "proteins", "genomes", "taxonomy",
    "equipment", "collars", "toys", "popular culture", "fiction", "mythology", "prints",
    "range maps", "distribution maps", "veterinary medicine", "sculptures", "drawings",
    "paintings", "engravings", "maps", "skeletons", "skulls", "fossils", "audio",
    "films", "museums", "feces", "footprints", "diseases", "parasites", "meat", "skin",
    "parasitology", "diseases and disorders", "images", "image", "places",
]
SKIP_SUBCAT_RE = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in _JUNK_SUBCAT_WORDS) + r")\b", re.I)

# 「按颜色/行为/场景/数量…」这种容器型子分类（本身没图，子分类才是带标签的），优先展开
ATTR_WRAPPER_RE = re.compile(
    r"\bby (?:colou?r|behaviou?r|setting|posture|pattern|action|activity|location|habitat|environment|quantity|number)\b"
    r"|\b(?:colou?rs|behaviou?r|settings|postures|patterns|actions|activities)\b",
    re.I,
)

# 数量标签：Commons 的「N <动物>」子分类（如 2 cats / 3 dogs / 1 horse），表示图里有几只动物
COUNT_NAME_RE = re.compile(r"^(\d{1,2})\s+\S")


def extract_tags(text, with_count=False):
    """从分类名/文件名里抽取属性标签，返回 {"color": [..], "behavior": [..], "scene": [..]}。
    with_count=True 时（只对子分类名）再解析「N 只动物」的数量标签 {"count": ["2"]}。
    """
    text = re.sub(r"^File:", "", text).strip()
    tags = {}
    for kind, rules in TYPE_RULES.items():
        labels = []
        for rx, label in rules:
            if label not in labels and rx.search(text):
                labels.append(label)
        if labels:
            tags[kind] = labels[:2]  # 同一类最多取 2 个（如「黑色和白色」）
    if with_count:
        m = COUNT_NAME_RE.match(text)
        if m and 1 <= int(m.group(1)) <= 10:
            tags["count"] = [str(int(m.group(1)))]
    return tags


def merge_tags(*sources):
    """按先后顺序合并多来源标签，先出现的优先、不覆盖。"""
    out = {}
    for src in sources:
        if not src:
            continue
        for kind, labels in src.items():
            if kind in out or not labels:
                continue
            out[kind] = list(labels[:2])
    return out


def windows_system_proxy():
    """读取 Windows 系统代理（注册表），没有设置则返回 None。"""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
            server = winreg.QueryValueEx(key, "ProxyServer")[0]
        if enabled and server:
            if "://" not in server:
                server = "http://" + server
            return server
    except Exception:
        pass
    return None


def make_session(quiet=False):
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    # 先看环境变量，再看 Windows 系统代理
    proxy = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
        or windows_system_proxy()
    )
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
        if not quiet:
            print(f"使用代理: {proxy}")
    return session


_tls = threading.local()


def thread_session():
    """每个下载线程一个自己的 Session。"""
    if not hasattr(_tls, "session"):
        _tls.session = make_session(quiet=True)
    return _tls.session


def request_json(session, params, delay=1.5, retries=6):
    """带限流重试的 API 请求（429 时按 retry-after 等待）。"""
    for attempt in range(retries):
        try:
            resp = session.get(API, params=params, timeout=60)
            if resp.status_code == 429:
                wait = float(resp.headers.get("retry-after") or delay * (2 ** attempt)) + 1
                print(f"  触发限流，等待 {wait:.0f}s 重试…")
                time.sleep(wait)
                continue
            if resp.status_code >= 500:
                wait = delay * (attempt + 1)
                print(f"  服务端错误 {resp.status_code}，{wait:.0f}s 后重试…")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            wait = delay * (attempt + 1)
            print(f"  请求失败（{exc}），{wait:.0f}s 后重试…")
            time.sleep(wait)
    return None


def list_subcats(session, category, delay=1.5):
    """列出分类下的子分类：[(子分类名, 文件数, 子分类数), ...]。"""
    results = []
    cont = None
    while True:
        params = {
            "action": "query",
            "format": "json",
            "generator": "categorymembers",
            "gcmtitle": f"Category:{category}",
            "gcmtype": "subcat",
            "gcmlimit": 200,
            "prop": "categoryinfo",
        }
        if cont:
            params["gcmcontinue"] = cont
        data = request_json(session, params, delay)
        if not data:
            break
        for page in (data.get("query") or {}).get("pages", {}).values():
            info = page.get("categoryinfo") or {}
            results.append((page["title"].split(":", 1)[-1], info.get("files", 0), info.get("subcats", 0)))
        cont = (data.get("continue") or {}).get("gcmcontinue")
        if not cont:
            break
        time.sleep(delay)
    return results


def list_files(session, category, want, delay=1.5):
    """列出分类下的图片文件（按需翻页，最多 want 个），跳过滤掉的标题。"""
    results = []
    cont = None
    while len(results) < want:
        params = {
            "action": "query",
            "format": "json",
            "generator": "categorymembers",
            "gcmtitle": f"Category:{category}",
            "gcmtype": "file",
            "gcmlimit": 50,
            "prop": "imageinfo",
            "iiprop": "url|mime|size",
            "iiurlwidth": THUMB_WIDTH,
        }
        if cont:
            params["gcmcontinue"] = cont
        data = request_json(session, params, delay)
        if not data:
            break
        pages = list((data.get("query") or {}).get("pages", {}).values())
        pages.sort(key=lambda p: p.get("index", 0))
        for page in pages:
            info = (page.get("imageinfo") or [{}])[0]
            mime = info.get("mime")
            if mime not in ("image/jpeg", "image/png"):
                continue
            width, height = info.get("width", 0), info.get("height", 0)
            if width < MIN_SIDE or height < MIN_SIDE:
                continue  # 太小/图标类
            url = info.get("thumburl") or info.get("url")
            title = page.get("title", "")
            if url and not SKIP_TITLE_RE.search(title):
                results.append({"title": title, "mime": mime, "url": url})
        cont = (data.get("continue") or {}).get("gcmcontinue")
        if not cont:
            break
        time.sleep(delay)
    return results[:want]


def collect_candidates(session, category, need, delay=1.5, max_depth=2, max_subcats=30):
    """从主分类及其子分类收集候选图片，并从分类路径/文件名抽取属性标签。

    遍历顺序：带属性标签的子分类（如 Black cats、Sleeping cats）及其下钻优先，
    其次是属性容器分类（如 Cats by color / Cat behaviour），最后是普通大分类。
    """
    candidates = []
    seen_titles = set()
    visited = set()
    visited_count = 0

    per_node_cap = max(6, need // 8)  # 单个子分类最多取这么多张，保证多个来源都有机会

    def take_files(node_name, inherited):
        remaining = min(need - len(candidates), per_node_cap)
        if remaining <= 0:
            return
        files = list_files(session, node_name, remaining, delay)
        for f in files:
            if f["title"] in seen_titles:
                continue
            seen_titles.add(f["title"])
            tags = merge_tags(extract_tags(node_name, with_count=True), inherited, extract_tags(f["title"]))
            candidates.append({**f, "tags": tags})

    def priority_of(name, files):
        # 0：分类名自带属性标签（如 White cats / Sleeping cats）；
        # 1：属性容器分类（如 Cats by color / Cat behaviour，子分类才是带标签的）；
        # 2：普通分类（按文件数从大到小）
        if extract_tags(name, with_count=True):
            return (0, -files)
        if ATTR_WRAPPER_RE.search(name):
            return (1, -files)
        return (2, -files)

    pending = [(priority_of(category, 0), category, 0, {})]
    while pending and len(candidates) < need and visited_count <= max_subcats:
        pending.sort(key=lambda item: item[0])
        _pri, name, depth, inherited = pending.pop(0)
        if name in visited:
            continue
        visited.add(name)
        visited_count += 1
        take_files(name, inherited)
        if depth < max_depth and len(candidates) < need:
            subs = list_subcats(session, name, delay)
            time.sleep(delay)
            for sub_name, n_files, _n_sub in subs:
                if sub_name in visited or SKIP_SUBCAT_RE.search(sub_name):
                    continue
                child_tags = merge_tags(extract_tags(sub_name, with_count=True), inherited)
                pending.append((priority_of(sub_name, n_files), sub_name, depth + 1, child_tags))
        if depth == 0:
            time.sleep(delay)
    return candidates[:need]


def collect_count_candidates(session, category, want, delay=1.5):
    """从 Commons 的「<分类> by quantity」子分类收集带准确数量标注的图片
    （1 cat / 2 cats / 3 dogs …）。没有这类子分类的动物（多为鸟类）返回空列表。
    """
    if want <= 0:
        return []
    subs = list_subcats(session, f"{category} by quantity", delay)
    entries = []
    for name, n_files, _n_sub in subs:
        m = COUNT_NAME_RE.match(name)
        if not m:
            continue
        n = int(m.group(1))
        if 1 <= n <= 6 and n_files > 0:  # 只取「1～6 只」，再多的数量意义不大
            entries.append((n, n_files, name))
    if not entries:
        return []
    time.sleep(delay)

    per_cat = max(1, math.ceil(want / len(entries)))
    out = []
    for n, _n_files, name in sorted(entries, key=lambda e: e[0]):  # 按 1 只、2 只、3 只… 轮流取，数量分布更均匀
        if len(out) >= want:
            break
        files = list_files(session, name, min(per_cat, want - len(out)), delay)
        for f in files:
            out.append({**f, "tags": {"count": [str(n)]}})
        time.sleep(delay)
    return out[:want]


_pace_lock = threading.Lock()
_last_request_time = 0.0
DOWNLOAD_INTERVAL = DOWNLOAD_INTERVAL_DEFAULT  # 所有下载线程共用的最小请求间隔（秒），避免触发缩略图限流


def _pace():
    """全局节流：线程间至少间隔 DOWNLOAD_INTERVAL 秒发一个下载请求。"""
    global _last_request_time
    with _pace_lock:
        wait = _last_request_time + DOWNLOAD_INTERVAL - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_request_time = time.time()


def download_image(url, dest, retries=6):
    """下载单张图片（每个线程用自己的 Session），成功返回 True。"""
    session = thread_session()
    for attempt in range(retries):
        _pace()
        try:
            resp = session.get(url, timeout=60)
            if resp.status_code == 429:  # 缩略图限流：按 Retry-After 退避重试（最多等 60s，避免长锁）
                wait = min(float(resp.headers.get("retry-after") or 2 * (attempt + 1)), 60)
                time.sleep(wait + 1)
                continue
            resp.raise_for_status()
            if len(resp.content) < 1000:  # 基本不是正常图片
                return False
            dest.write_bytes(resp.content)
            return True
        except requests.RequestException:
            time.sleep(1 + attempt)
    return False


def make_composite(image_paths, out_path, cell=384, gap=12, bg=(255, 255, 255)):
    """把多张图片横向拼成一张（正方形格子 + 中心裁剪），用于数量/比较问答。"""
    if Image is None:
        raise RuntimeError("需要 Pillow 才能生成合成图片")
    n = len(image_paths)
    width = n * cell + (n - 1) * gap
    canvas = Image.new("RGB", (width, cell), bg)
    for i, path in enumerate(image_paths):
        with Image.open(path) as im:
            im = im.convert("RGB")
            scale = max(cell / im.width, cell / im.height)
            nw, nh = max(cell, round(im.width * scale)), max(cell, round(im.height * scale))
            im = im.resize((nw, nh))
            left, top = (nw - cell) // 2, (nh - cell) // 2
            im = im.crop((left, top, left + cell, top + cell))
            canvas.paste(im, (i * (cell + gap), 0))
    canvas.save(out_path, quality=92)


# ---------------- 问答行生成 ----------------

def build_basic_rows(records, zh, measure):
    """每张图：物体识别 1 条 +（有标签时）颜色 / 行为 / 场景 / 数量各 1 条。"""
    rows = []
    counts = {"object": 0, "color": 0, "behavior": 0, "scene": 0, "count": 0}
    for i, rec in enumerate(records):
        q = OBJECT_QUESTIONS[i % len(OBJECT_QUESTIONS)]
        rows.append({"image": rec["file"], "question": q, "answer": f"这是一{measure}{zh}。"})
        counts["object"] += 1

        tags = rec.get("tags") or {}

        labels = tags.get("color")
        if labels:
            q = COLOR_QUESTIONS[i % len(COLOR_QUESTIONS)].format(zh=zh)
            rows.append({"image": rec["file"], "question": q,
                         "answer": f"图中的{zh}主要是{'和'.join(labels[:2])}的。"})
            counts["color"] += 1

        labels = tags.get("behavior")
        if labels:
            q = BEHAVIOR_QUESTIONS[i % len(BEHAVIOR_QUESTIONS)].format(zh=zh)
            rows.append({"image": rec["file"], "question": q,
                         "answer": f"图中的{zh}正在{labels[0]}。"})
            counts["behavior"] += 1

        labels = tags.get("scene")
        if labels:
            q = SCENE_QUESTIONS[i % len(SCENE_QUESTIONS)].format(zh=zh)
            rows.append({"image": rec["file"], "question": q,
                         "answer": f"图中的{zh}在{labels[0]}。"})
            counts["scene"] += 1

        labels = tags.get("count")
        if labels:
            n = int(labels[0])
            q = COUNT_QUESTIONS[i % len(COUNT_QUESTIONS)].format(measure=measure, zh=zh)
            rows.append({"image": rec["file"], "question": q,
                         "answer": f"图片中有{_NUM_CN.get(n, str(n))}{measure}{zh}。"})
            counts["count"] += 1
    return rows, counts


_COLLECTIVE_RE = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|group|groups|pair|litter|couple|many|"
    r"herd|flock|family|crowd|bunch|several)\b",
    re.I,
)


def single_subject_records(records, keywords):
    """做「比较」拼接时优先挑标题像只有一只动物的图：
    标题含单数英文名、不含复数名，也没有 two/group 之类词。"""
    singles = [k for k in keywords if not k.endswith("s")]
    plurals = [k for k in keywords if k.endswith("s")]
    single_re = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in singles) + r")\b", re.I) if singles else None
    plural_re = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in plurals) + r")\b", re.I) if plurals else None

    picked = []
    for rec in records:
        title = rec.get("title", "")
        if single_re is None or not single_re.search(title):
            continue
        if plural_re is not None and plural_re.search(title):
            continue
        if _COLLECTIVE_RE.search(title):
            continue
        picked.append(rec)
    return picked


def build_compare_samples(buckets, rng, n, image_dir, split):
    """两种动物左右拼接，生成比较问答；两边都有颜色标签时再补一条颜色比较。"""
    rows, counts = [], {"compare": 0, "color_compare": 0}
    usable = [b for b in buckets if b[3]]
    if n <= 0 or Image is None or len(usable) < 2:
        return rows, counts
    for i in range(n):
        (slug_a, zh_a, _ma, recs_a), (slug_b, zh_b, _mb, recs_b) = rng.sample(usable, 2)
        rec_a, rec_b = rng.choice(recs_a), rng.choice(recs_b)
        out_name = f"compare_{split}_{i:03d}.jpg"
        make_composite([image_dir / rec_a["file"], image_dir / rec_b["file"]], image_dir / out_name)
        rows.append({
            "image": out_name,
            "question": "图中左边和右边分别是什么动物？",
            "answer": f"左边是{zh_a}，右边是{zh_b}。",
        })
        counts["compare"] += 1
        color_a = (rec_a.get("tags") or {}).get("color")
        color_b = (rec_b.get("tags") or {}).get("color")
        if color_a and color_b:
            rows.append({
                "image": out_name,
                "question": "图中左右两只动物的颜色有什么区别？",
                "answer": f"左边的{zh_a}是{'和'.join(color_a[:2])}的，右边的{zh_b}是{'和'.join(color_b[:2])}的。",
            })
            counts["color_compare"] += 1
    return rows, counts


# ---------------- 清单与落盘 ----------------

def load_manifest(path):
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            print(f"警告：{path} 解析失败，当作新清单处理")
    return {"classes": {}}


def save_manifest(path, manifest):
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")


def write_jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def add_counts(total, part):
    for key, value in part.items():
        total[key] = total.get(key, 0) + value


def collect_class(session, slug, category, per_category, args, image_dir, manifest, rng):
    """收集并下载一个类别的图片，返回 records（复用 manifest 里的已有图片）。"""
    print(f"  [{category}] 查询分类与子分类…")
    need = max(int(per_category * 1.3), 10)
    candidates = collect_candidates(
        session, category, need,
        delay=args.delay, max_depth=args.max_depth, max_subcats=args.max_subcats,
    )
    count_want = max(3, per_category // 5)  # 数量类样本最多保留多少张（每张出 1 条数量问答）
    count_cands = collect_count_candidates(session, category, count_want, args.delay)
    print(f"  候选 {len(candidates)} 张，数量子分类 {len(count_cands)} 张")
    seen = {c["title"] for c in candidates}
    candidates.extend(c for c in count_cands if c["title"] not in seen)

    cls_state = manifest["classes"].setdefault(slug, {"next_index": 0, "items": {}})
    items_map = cls_state["items"]

    records, pending = [], []
    reused = 0
    for cand in candidates:
        title = cand["title"]
        cached = items_map.get(title)
        if cached:
            fname = cached["file"]
            if (image_dir / fname).is_file() and (image_dir / fname).stat().st_size > 1000:
                records.append({"file": fname, "title": title, "tags": cached.get("tags", {})})
                reused += 1
                continue
        ext = ".jpg" if cand["mime"] == "image/jpeg" else ".png"
        idx = cls_state["next_index"]
        cls_state["next_index"] = idx + 1
        fname = f"{slug}_{idx:03d}{ext}"
        items_map[title] = {"file": fname, "tags": cand["tags"]}
        pending.append({"title": title, "file": fname, "url": cand["url"], "tags": cand["tags"]})

    downloaded, failed = 0, 0
    if pending:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {
                pool.submit(download_image, item["url"], image_dir / item["file"]): item
                for item in pending
            }
            for fut, item in futures.items():
                if fut.result():
                    downloaded += 1
                    records.append({"file": item["file"], "title": item["title"], "tags": item["tags"]})
                else:
                    failed += 1
                    items_map.pop(item["title"], None)
    print(f"  图片：复用 {reused}，新下载 {downloaded}，失败跳过 {failed}")

    if len(records) > per_category:
        # 数量类样本先占名额（不让随机抽样把它们挤掉），其余名额再随机抽
        count_recs = [r for r in records if (r.get("tags") or {}).get("count")]
        other_recs = [r for r in records if not (r.get("tags") or {}).get("count")]
        keep = count_recs[:count_want]
        slots = max(0, per_category - len(keep))
        records = keep + rng.sample(other_recs, min(len(other_recs), slots))
    return records


def main():
    global DOWNLOAD_INTERVAL
    parser = argparse.ArgumentParser(description="下载动物图片并生成多类型图文问答 train.jsonl / val.jsonl / images/")
    parser.add_argument("--out-dir", default=str(Path(__file__).resolve().parent), help="输出目录（默认脚本所在目录）")
    parser.add_argument("--preset", choices=sorted(PRESETS), default="start",
                        help="规模档位：smoke=20 / minimal=100 / start=300 / expand=1000 张每类（默认 start）")
    parser.add_argument("--per-category", type=int, default=None, help="每类图片张数（覆盖 --preset）")
    parser.add_argument("--val-ratio", type=float, default=0.2, help="验证集比例（默认 0.2；0 表示不分验证集）")
    parser.add_argument("--seed", type=int, default=42, help="随机种子")
    parser.add_argument("--delay", type=float, default=1.5, help="API 请求间隔秒数（默认 1.5）")
    parser.add_argument("--download-interval", type=float, default=DOWNLOAD_INTERVAL_DEFAULT,
                        help="每张图片下载的最小间隔秒数（默认 0.8，太小会被 Wikimedia 限流）")
    parser.add_argument("--workers", type=int, default=8, help="并发图片下载线程数（默认 8）")
    parser.add_argument("--max-depth", type=int, default=2, help="子分类最多下钻几层（默认 2）")
    parser.add_argument("--max-subcats", type=int, default=30, help="每个类别最多访问多少个子分类（默认 30）")
    parser.add_argument("--classes", default=None, help="只处理这些类别（逗号分隔 slug，如 cat,dog）")
    parser.add_argument("--compare-samples", type=int, default=None, help="合成多少张「属性比较」图片（默认每类张数/10）")
    args = parser.parse_args()

    per_category = args.per_category if args.per_category is not None else PRESETS[args.preset]
    DOWNLOAD_INTERVAL = max(0.0, args.download_interval)
    if per_category < 2:
        parser.error("--per-category 至少为 2")
    if not 0 <= args.val_ratio < 1:
        parser.error("--val-ratio 必须在 [0, 1) 之间")

    animals = ANIMALS
    if args.classes:
        wanted = {s.strip() for s in args.classes.split(",") if s.strip()}
        animals = [a for a in ANIMALS if a[0] in wanted]
        unknown = wanted - {a[0] for a in animals}
        if unknown:
            parser.error(f"未知类别：{', '.join(sorted(unknown))}（可用：{', '.join(a[0] for a in ANIMALS)}）")

    out_dir = Path(args.out_dir)
    image_dir = out_dir / "images"
    image_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    manifest = load_manifest(manifest_path)

    if Image is None:
        print("警告：未安装 Pillow，跳过「属性比较」合成问答（其余类型不受影响）")

    n_compare = args.compare_samples if args.compare_samples is not None else max(2, per_category // 10)
    n_compare_val = max(1, n_compare // 4) if args.val_ratio > 0 else 0

    session = make_session()
    rng = random.Random(args.seed)
    train_rows, val_rows = [], []
    stats = {"train": {}, "val": {}}
    buckets = {"train": [], "val": []}

    print(f"规模：{len(animals)} 类 × {per_category} 张（preset={args.preset if args.per_category is None else '自定义'}），"
          f"val_ratio={args.val_ratio}")

    for idx, (slug, zh, measure, category, keywords) in enumerate(animals, start=1):
        print(f"[{idx}/{len(animals)}] {zh}（{slug}）")
        records = collect_class(session, slug, category, per_category, args, image_dir, manifest, rng)
        if not records:
            print(f"  警告：{zh} 没拿到图片，跳过")
            save_manifest(manifest_path, manifest)
            continue

        name_re = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in keywords) + r")\b", re.I)

        def is_clear(rec, name_re=name_re):
            """可信样本：来自带属性标签的子分类，或标题里直接写了动物英文名（做拼接图时优先用）。"""
            return bool(rec.get("tags")) or bool(name_re.search(rec.get("title", "")))

        rng.shuffle(records)
        if args.val_ratio > 0 and len(records) >= 2:
            n_val = max(1, int(round(len(records) * args.val_ratio)))
            n_val = min(n_val, len(records) - 1)  # 训练集至少留 1 张
            val_rec, train_rec = records[:n_val], records[n_val:]
        else:
            n_val = 0
            val_rec, train_rec = [], records
        print(f"  -> train {len(train_rec)} 张 / val {len(val_rec)} 张")

        rows, counts = build_basic_rows(train_rec, zh, measure)
        train_rows += rows
        add_counts(stats["train"], counts)
        clear_train = [r for r in train_rec if is_clear(r)]
        clear_val = [r for r in val_rec if is_clear(r)]
        # 拼接图优先用「标题像单只动物」的图，其次才是带标签/标题带动物名的图，最后兜底全部
        single_train = single_subject_records(train_rec, keywords)
        single_val = single_subject_records(val_rec, keywords)
        bucket_train = single_train or clear_train or train_rec
        bucket_val = single_val or clear_val or val_rec
        buckets["train"].append((slug, zh, measure, bucket_train))
        if val_rec:
            rows, counts = build_basic_rows(val_rec, zh, measure)
            val_rows += rows
            add_counts(stats["val"], counts)
            buckets["val"].append((slug, zh, measure, bucket_val))

        save_manifest(manifest_path, manifest)  # 每类结束就落盘，中断后可续

    for split, rows in (("train", train_rows), ("val", val_rows)):
        n = n_compare if split == "train" else n_compare_val
        cmp_rows, counts = build_compare_samples(buckets[split], rng, n, image_dir, split)
        rows += cmp_rows
        add_counts(stats[split], counts)

    # 校验：字段齐全、图片存在、train/val 不共用原图（合成图按 split 命名，天然分开）
    for split, rows in (("train", train_rows), ("val", val_rows)):
        for row in rows:
            if not (row.get("image") and row.get("question") and row.get("answer")):
                raise ValueError(f"{split} 行字段不完整：{row}")
            if not (image_dir / row["image"]).is_file():
                raise FileNotFoundError(f"{split} 图片缺失：{image_dir / row['image']}")

    rng.shuffle(train_rows)
    rng.shuffle(val_rows)

    train_path = out_dir / "train.jsonl"
    val_path = out_dir / "val.jsonl"
    write_jsonl(train_path, train_rows)
    print(f"完成：train {len(train_rows)} 条 -> {train_path}")
    if args.val_ratio > 0:
        write_jsonl(val_path, val_rows)
        print(f"      val   {len(val_rows)} 条 -> {val_path}")
    print(f"      图片  -> {image_dir}")
    print(f"      清单  -> {manifest_path}")

    types = ["object", "color", "behavior", "scene", "count", "compare", "color_compare"]
    names = {"object": "物体识别", "color": "属性识别", "behavior": "行为识别", "scene": "场景/关系",
             "count": "数量识别", "compare": "属性比较", "color_compare": "颜色比较"}
    print("\n问答类型统计（train / val）：")
    for key in types:
        print(f"  {names[key]:<6} {stats['train'].get(key, 0):>6} / {stats['val'].get(key, 0):<6}")


if __name__ == "__main__":
    main()
