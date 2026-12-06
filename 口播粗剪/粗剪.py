#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
口播视频一键粗剪 → 剪映专业版（电脑版）草稿

流程：
  1. ffmpeg 降噪 + 统一响度（默认 -14 LUFS）→ 输出一条干净的整段音频
  2. Whisper 语音识别（带逐字时间戳）
  3. 剪掉：句间停顿、嗯/呃等语气词、句内结巴重复、重说的句子（保留最后一遍）
  4. 整体 1.1 倍速
  5. 按口播内容给句子配场景图，铺满 9:16 盖在人像上
  6. 生成剪映草稿（主视频静音 + 处理后音频 + 场景图轨道），可选再出一个预览 mp4

用法（在 Mac 终端里）：
  python3 粗剪.py 你的口播视频.mp4
常用参数：
  --speed 1.1          倍速
  --model small        识别模型：small（快）/ medium（更准，慢）
  --no-preview         不导出预览 mp4
  --draft-dir 路径      剪映草稿目录（默认自动找 Mac 版剪映的目录）
"""
import argparse
import difflib
import json
import os
import re
import shutil
import socket
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MAC_DRAFT_DIR = os.path.expanduser("~/Movies/JianyingPro/User Data/Projects/com.lveditor.draft")

FILLERS = set("嗯呃额唔")              # 在哪都剪
SOFT_FILLERS = set("啊哦噢欸诶哎呐")      # 只在句首剪（句末的“等你哦”“好啊”是正常语气）
PUNCT_RE = re.compile(r"[\s，。！？、；：,.!?;:\"'“”‘’（）()《》…—\-]+")


# ---------------------------------------------------------------- 工具
def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:  # pip install imageio-ffmpeg 自带一个 ffmpeg，免装 Homebrew
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        sys.exit("找不到 ffmpeg：brew install ffmpeg，或 pip install imageio-ffmpeg")


FFMPEG = find_ffmpeg()


def probe(path):
    """只用 ffmpeg（不需要 ffprobe）读时长、画面尺寸（已考虑手机竖拍的旋转）、帧率"""
    err = subprocess.run([FFMPEG, "-hide_banner", "-i", path], capture_output=True, text=True).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    vm = re.search(r"Stream #.*Video:.*?(\d{2,5})x(\d{2,5})", err)
    if not vm:
        return dur, None, None, 30
    w, h = int(vm.group(1)), int(vm.group(2))
    rm = re.search(r"rotat(?:e\s*:\s*|ion of )(-?[\d.]+)", err)
    if rm and abs(round(float(rm.group(1)))) % 180 == 90:
        w, h = h, w
    fm = re.search(r"([\d.]+) fps", err)
    fps = round(float(fm.group(1))) if fm else 30
    return dur, w, h, fps


def norm(text):
    return PUNCT_RE.sub("", text)


def fmt(t):
    m, s = divmod(t, 60)
    return f"{int(m):02d}:{s:05.2f}"


# ---------------------------------------------------------------- 1. 音频
def clean_audio(video, out_wav, lufs):
    af = (f"highpass=f=80,lowpass=f=12000,afftdn=nf=-25:tn=1,"
          f"loudnorm=I={lufs}:TP=-1.5:LRA=7")
    run([FFMPEG, "-y", "-loglevel", "error", "-i", video, "-vn", "-af", af,
         "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", out_wav])


def detect_silence(wav, db=-30, min_len=0.2):
    r = subprocess.run([FFMPEG, "-i", wav, "-af", f"silencedetect=n={db}dB:d={min_len}", "-f", "null", "-"],
                       capture_output=True, text=True)
    sil, start = [], None
    for line in r.stderr.splitlines():
        m = re.search(r"silence_start: ([\d.]+)", line)
        if m:
            start = float(m.group(1))
        m = re.search(r"silence_end: ([\d.]+)", line)
        if m and start is not None:
            sil.append((start, float(m.group(1))))
            start = None
    return sil


# ---------------------------------------------------------------- 2. 识别
def use_mirror_if_needed():
    if os.environ.get("HF_ENDPOINT"):
        return
    try:
        socket.create_connection(("huggingface.co", 443), timeout=4).close()
    except OSError:
        os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
        print("  连不上 huggingface.co，改用国内镜像 hf-mirror.com 下载模型")


def transcribe(wav, model_size, cache):
    if os.path.exists(cache):
        print("  使用缓存的识别结果：", cache)
        with open(cache, encoding="utf-8") as f:
            return json.load(f)
    use_mirror_if_needed()
    from faster_whisper import WhisperModel
    print(f"  加载模型 {model_size}（第一次会下载，几百 MB）…")
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segs, _ = model.transcribe(
        wav, language="zh", word_timestamps=True, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 300},
        initial_prompt="以下是普通话口播，使用简体中文，有标点。",
        condition_on_previous_text=False,
    )
    words = []
    for s in segs:
        for w in s.words or []:
            words.append({"t": w.word, "s": round(w.start, 3), "e": round(w.end, 3), "seg": s.id})
        print(f"    {fmt(s.start)}  {s.text.strip()}")
    with open(cache, "w", encoding="utf-8") as f:
        json.dump(words, f, ensure_ascii=False, indent=0)
    return words


# ---------------------------------------------------------------- 3. 分句与去口误
def split_sentences(words, gap=0.45):
    sents, cur = [], []
    for i, w in enumerate(words):
        if cur and (w["s"] - cur[-1]["e"] > gap or w["seg"] != cur[-1]["seg"]):
            sents.append(cur)
            cur = []
        cur.append(w)
        if re.search(r"[。！？!?]$", w["t"].strip()):
            sents.append(cur)
            cur = []
    if cur:
        sents.append(cur)
    return [{"words": s, "text": "".join(x["t"] for x in s).strip()} for s in sents]


def drop_stutters(sent, log):
    """句内结巴：'我们今天我们今天来讲' → 去掉前一遍（至少 2 个字重复）"""
    words = sent["words"]
    changed = True
    while changed:
        changed = False
        chars, owner = [], []
        for wi, w in enumerate(words):
            for c in norm(w["t"]):
                chars.append(c)
                owner.append(wi)
        text = "".join(chars)
        n = len(text)
        for L in range(min(12, n // 2), 1, -1):
            for i in range(0, n - 2 * L + 1):
                if text[i:i + L] != text[i + L:i + 2 * L]:
                    continue
                # 只在词边界上剪
                if i > 0 and owner[i] == owner[i - 1]:
                    continue
                if owner[i + L] == owner[i + L - 1]:
                    continue
                a, b = owner[i], owner[i + L]
                log.append(("结巴重复", words[a]["s"], words[b - 1]["e"], "".join(w["t"] for w in words[a:b])))
                words = words[:a] + words[b:]
                changed = True
                break
            if changed:
                break
    sent["words"] = words
    sent["text"] = "".join(w["t"] for w in words).strip()


def drop_fillers(sent, log):
    keep = []
    for w in sent["words"]:
        t = norm(w["t"])
        at_start = not keep
        if t and len(t) <= 2 and all(c in FILLERS or (at_start and c in SOFT_FILLERS) for c in t):
            log.append(("语气词", w["s"], w["e"], w["t"]))
        else:
            keep.append(w)
    sent["words"] = keep
    sent["text"] = "".join(w["t"] for w in keep).strip()


def is_retake(a, b):
    """a 是不是 b 的一次没说好的版本"""
    na, nb = norm(a), norm(b)
    if len(na) < 3 or not nb:
        return False
    if na in nb:
        return True
    head = nb[:len(na) + 2]
    ratio = difflib.SequenceMatcher(None, na, head).ratio()
    same_start = na[:3] == nb[:3]
    return ratio >= 0.72 or (same_start and ratio >= 0.6 and len(na) <= len(nb))


def drop_retakes(sents, log, lookahead=3, window=20.0):
    keep = []
    for i, s in enumerate(sents):
        if not s["words"]:
            continue
        retake = False
        for j in range(i + 1, min(len(sents), i + 1 + lookahead)):
            t = sents[j]
            if not t["words"] or t["words"][0]["s"] - s["words"][-1]["e"] > window:
                continue
            if is_retake(s["text"], t["text"]):
                retake = True
                break
            # 说半句就重来的短碎片：≤4 个字、字全出现在紧接着的下一句里（如“抱枕呢 / 温度呢要靠抱枕借过来”）
            na, nb = norm(s["text"]), norm(t["text"])
            if (j == i + 1 and 2 <= len(na) <= 4 and len(nb) > len(na)
                    and t["words"][0]["s"] - s["words"][-1]["e"] < 1.5 and all(c in nb for c in na)):
                retake = True
                break
        if retake:
            log.append(("重说的句子(保留后一遍)", s["words"][0]["s"], s["words"][-1]["e"], s["text"]))
        else:
            keep.append(s)
    return keep


def keep_intervals(sents, silences, dur, merge_gap=0.28, pad_in=0.06, pad_out=0.10, sil_pad=0.07):
    """停顿超过 merge_gap 的都压到约 2*sil_pad（≈0.15 秒）"""
    words = [w for s in sents for w in s["words"]]
    ivs = []
    for w in words:
        s, e = max(0.0, w["s"] - pad_in), min(dur, w["e"] + pad_out)
        if ivs and s - ivs[-1][1] <= merge_gap:
            ivs[-1][1] = max(ivs[-1][1], e)
        else:
            ivs.append([s, e])
    # Whisper 的字尾时间常拖进静音里，再用真实静音检测抠一遍
    cut = [(a + sil_pad, b - sil_pad) for a, b in silences if b - a > merge_gap]
    out = []
    for s, e in ivs:
        pieces = [[s, e]]
        for a, b in cut:
            nxt = []
            for p, q in pieces:
                if b <= p or a >= q:
                    nxt.append([p, q])
                    continue
                if a > p:
                    nxt.append([p, a])
                if b < q:
                    nxt.append([b, q])
            pieces = nxt
        out += [p for p in pieces if p[1] - p[0] >= 0.15]
    return out


# ---------------------------------------------------------------- 5. 配图
def match_images(sents, tags, images_dir):
    avail = {k: v for k, v in tags.items() if not k.startswith("_") and os.path.exists(os.path.join(images_dir, k))}
    used = {k: 0 for k in avail}
    picks = []
    for s in sents:
        text = norm(s["text"])
        best, best_score = None, 0
        for img, kws in avail.items():
            score = sum(len(k) for k in kws if k in text)
            if score > best_score or (score == best_score and score > 0 and used[img] < used[best]):
                best, best_score = img, score
        if best:
            used[best] += 1
        picks.append(best)
    # 开头第一句是钩子，留给人脸
    if picks:
        picks[0] = None
    # 一张都没对上（口播里没提到这些关键词）时，隔句轮播，开头一句留给人脸
    if not any(picks) and avail:
        names = sorted(avail)
        k = 0
        for i in range(1, len(picks), 2):
            picks[i] = names[k % len(names)]
            k += 1
    return picks


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser(description="口播一键粗剪 → 剪映草稿")
    ap.add_argument("video")
    ap.add_argument("--images", default=os.path.join(HERE, "场景图"))
    ap.add_argument("--tags", default=os.path.join(HERE, "场景图标签.json"))
    ap.add_argument("--speed", type=float, default=1.1)
    ap.add_argument("--lufs", type=float, default=-14)
    ap.add_argument("--model", default="small")
    ap.add_argument("--name", default=None, help="草稿名称")
    ap.add_argument("--draft-dir", default=None)
    ap.add_argument("--out", default=None, help="中间文件和预览输出目录")
    ap.add_argument("--no-preview", action="store_true")
    ap.add_argument("--no-subs", action="store_true", help="不加字幕")
    ap.add_argument("--fix", default=None,
                    help='字幕错字修正 JSON，如 {"Malbern": "墨尔本"}；默认读输出目录里的 字幕修正.json')
    ap.add_argument("--plan", default=None, help="手动配图方案 JSON（原视频时间），优先于关键词自动配图")
    ap.add_argument("--words-json", default=None, help="（测试用）直接给识别结果")
    args = ap.parse_args()

    video = os.path.abspath(args.video)
    base = os.path.splitext(os.path.basename(video))[0]
    name = args.name or f"{base}_粗剪"
    out = os.path.abspath(args.out or os.path.join(os.path.dirname(video), f"{base}_粗剪素材"))
    os.makedirs(out, exist_ok=True)
    dur, vw, vh, fps = probe(video)
    print(f"视频：{os.path.basename(video)}  {vw}x{vh}  {fps}fps  {fmt(dur)}")

    print("① 降噪 + 统一响度 …")
    wav = os.path.join(out, f"{base}_降噪统一响度.wav")
    clean_audio(video, wav, args.lufs)

    print("② 语音识别 …")
    if args.words_json:
        with open(args.words_json, encoding="utf-8") as f:
            words = json.load(f)
    else:
        words = transcribe(wav, args.model, os.path.join(out, f"识别结果_{args.model}.json"))
    if not words:
        sys.exit("没识别到语音，检查一下视频有没有声音")

    print("③ 去停顿 / 语气词 / 口误 …")
    log = []
    sents = split_sentences(words)
    for s in sents:
        drop_fillers(s, log)
        drop_stutters(s, log)
    sents = drop_retakes(sents, log)
    ivs = keep_intervals(sents, detect_silence(wav), dur)

    # 每句话落在哪些保留区间 → 算出成片时间
    def to_target(t):
        acc = 0.0
        for s, e in ivs:
            if t < s:
                return acc / args.speed
            if t <= e:
                return (acc + t - s) / args.speed
            acc += e - s
        return acc / args.speed

    total = sum(e - s for s, e in ivs) / args.speed
    print(f"  原始 {fmt(dur)} → 粗剪后 {fmt(total)}（{args.speed} 倍速），共 {len(ivs)} 段")

    print("④ 按内容配场景图 …")
    overlays = []  # [img, t0, t1]（成片时间）
    if args.plan:
        # 手动配图方案：[{"从": 原视频秒, "到": 原视频秒, "图": 文件名}, ...]
        with open(args.plan, encoding="utf-8") as f:
            plan = [p for p in json.load(f) if isinstance(p, dict) and p.get("图")]
        for p in sorted(plan, key=lambda p: p["从"]):
            if not os.path.exists(os.path.join(args.images, p["图"])):
                sys.exit(f"配图方案里的图片不存在：{p['图']}")
            overlays.append([p["图"], to_target(p["从"]), to_target(p["到"])])

        def pick_at(t):
            return next((p["图"] for p in plan if p["从"] <= t < p["到"]), None)
        picks = [pick_at((s["words"][0]["s"] + s["words"][-1]["e"]) / 2) for s in sents]
    else:
        with open(args.tags, encoding="utf-8") as f:
            tags = json.load(f)
        picks = match_images(sents, tags, args.images)
        for s, img in zip(sents, picks):
            if not img:
                continue
            t0, t1 = to_target(s["words"][0]["s"]), to_target(s["words"][-1]["e"])
            if overlays and overlays[-1][0] == img and t0 - overlays[-1][2] < 0.6:
                overlays[-1][2] = t1
            else:
                overlays.append([img, t0, t1])
    # 太短的图（<1.5s）往后延，避免闪一下；不和下一张重叠
    for i, o in enumerate(overlays):
        limit = overlays[i + 1][1] if i + 1 < len(overlays) else total
        if o[2] - o[1] < 1.5:
            o[2] = min(limit, o[1] + 1.5)
        if i + 1 < len(overlays) and overlays[i + 1][1] - o[2] < 0.5:
            o[2] = overlays[i + 1][1]
    overlays = [o for o in overlays if o[2] - o[1] >= 0.5]

    subs = []
    if not args.no_subs:
        fix_path = args.fix or os.path.join(out, "字幕修正.json")
        fixes = {}
        if os.path.exists(fix_path):
            with open(fix_path, encoding="utf-8") as f:
                fixes = {k: v for k, v in json.load(f).items() if not k.startswith("_")}
        else:
            with open(fix_path, "w", encoding="utf-8") as f:
                json.dump({"_说明": "识别错的字写在这里：\"错的\": \"对的\"，改完重跑"}, f,
                          ensure_ascii=False, indent=1)
        subs = build_subtitles(sents, to_target, fixes)
        print(f"  字幕 {len(subs)} 行（错字修正：{fix_path}）")

    # 报告
    rep = os.path.join(out, "剪辑报告.txt")
    with open(rep, "w", encoding="utf-8") as f:
        f.write(f"原始时长 {fmt(dur)}  →  成片 {fmt(total)}（{args.speed}x）\n\n【保留的句子 / 配图】\n")
        for s, img in zip(sents, picks):
            f.write(f"{fmt(to_target(s['words'][0]['s']))}  {os.path.basename(img) if img else '（人像）':8s}  {s['text']}\n")
        f.write("\n【剪掉的内容】（原视频时间，请快速核对一遍）\n")
        for kind, a, b, t in sorted(log, key=lambda x: x[1]):
            f.write(f"{fmt(a)}-{fmt(b)}  {kind}：{t}\n")
        if subs:
            f.write("\n【字幕】（成片时间）\n")
            for text, a, b in subs:
                f.write(f"{fmt(a)}-{fmt(b)}  {text}\n")
        f.write("\n【场景图时间轴】（成片时间）\n")
        for img, a, b in overlays:
            f.write(f"{fmt(a)}-{fmt(b)}  {os.path.basename(img)}\n")
    print("  报告：", rep)

    print("⑤ 生成剪映草稿 …")
    draft_dir = args.draft_dir or (MAC_DRAFT_DIR if os.path.isdir(MAC_DRAFT_DIR) else os.path.join(out, "剪映草稿"))
    os.makedirs(draft_dir, exist_ok=True)
    make_draft(draft_dir, name, video, wav, vw, vh, ivs, overlays, subs, args)
    print("  草稿位置：", os.path.join(draft_dir, name))
    if draft_dir != MAC_DRAFT_DIR:
        print("  （没找到剪映的草稿目录，草稿先放在上面这个位置，"
              "把整个文件夹拷到剪映的草稿目录里即可）")

    if not args.no_preview:
        print("⑥ 导出预览 mp4 …")
        prev = os.path.join(out, f"{name}_预览.mp4")
        render_preview(video, wav, ivs, overlays, subs, args, prev)
        print("  预览：", prev)
    print("完成 ✅  打开剪映（已开着的话先退出再打开）就能在草稿里看到：", name)


SUB_Y = -0.55          # 字幕位置：剪映里的垂直位移（单位半个画布高），-0.55 ≈ 画面 78% 高处，避开平台底部按钮
SUB_SIZE = 9.0         # 剪映字号
SUB_PX = 64            # 预览视频里的字号（像素）
SUB_PUNCT = "，。！？、；：,.!?;:… "


NO_LINE_START = set("了的着过呢吗吧啊哦呀们得地")   # 没装 jieba 时，这些字不放行首


def _wlen(ws):
    return len(norm("".join(w["t"] for w in ws)))


def _split_long(ws, max_chars):
    """一个分句超长时，在词边界上尽量平均地切成几行（用 jieba 分词，避免把“管用”切成“管/用”）"""
    k = -(-_wlen(ws) // max_chars)
    if k <= 1 or len(ws) < 2:
        return [ws]
    ends, n = [], 0           # 每个 whisper 词结束处的字数位置
    for w in ws:
        n += len(norm(w["t"]))
        ends.append(n)
    text = "".join(norm(w["t"]) for w in ws)
    try:
        import jieba
        jieba.setLogLevel(60)
        bounds, p = set(), 0
        for tok in jieba.cut(text):
            p += len(tok)
            bounds.add(p)
    except ImportError:
        bounds = {e for i, e in enumerate(ends[:-1]) if norm(ws[i + 1]["t"])[:1] not in NO_LINE_START}
    cands = [i for i, e in enumerate(ends[:-1]) if e in bounds and 2 < e < n - 2] or list(range(len(ws) - 1))
    cuts = []
    for j in range(1, k):
        best = min(cands, key=lambda i: abs(ends[i] - n * j / k))
        if best not in cuts:
            cuts.append(best)
    out, start = [], 0
    for c in sorted(cuts):
        out.append(ws[start:c + 1])
        start = c + 1
    out.append(ws[start:])
    return [o for o in out if o]


def build_subtitles(sents, to_target, fixes, max_chars=14):
    """一句话先按标点/停顿拆成分句；太短的分句合并成一行，太长的在词边界上平均拆开。
    返回 [文字, 起, 止]（成片时间）"""
    chunks = []
    for s in sents:
        clauses, cur = [], []
        for w in s["words"]:
            for a, b in fixes.items():           # 错字先在词上改，断句时按改后的字数算
                if a in w["t"]:
                    w = dict(w, t=w["t"].replace(a, b))
            if cur and w["t"].startswith(" "):
                clauses.append(cur)
                cur = []
            cur.append(w)
            if w["t"].strip() and w["t"].strip()[-1] in SUB_PUNCT:
                clauses.append(cur)
                cur = []
        if cur:
            clauses.append(cur)
        line = []
        for c in clauses:
            if line and _wlen(line) + _wlen(c) <= max_chars:
                line = line + [dict(c[0], t=" " + c[0]["t"].lstrip())] + c[1:]   # 分句之间用空格
                continue
            if line:
                chunks += _split_long(line, max_chars)
            line = c
        if line:
            chunks += _split_long(line, max_chars)
    subs = []
    for c in chunks:
        text = "".join(w["t"] for w in c).strip()
        for a, b in fixes.items():
            text = text.replace(a, b)
        text = re.sub(r"[，、；：,;:]", " ", text).strip(SUB_PUNCT).strip()
        text = re.sub(r"\s+", " ", text)
        if text:
            subs.append([text, to_target(c[0]["s"]), to_target(c[-1]["e"])])
    for i in range(len(subs) - 1):  # 字幕之间小于 0.4 秒的空隙补上，不闪
        if subs[i + 1][1] - subs[i][2] < 0.4:
            subs[i][2] = subs[i + 1][1]
    return [s for s in subs if s[2] - s[1] > 0.15]


def find_cjk_font():
    for p in ["/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/Hiragino Sans GB.ttc",
              "/System/Library/Fonts/STHeiti Medium.ttc", "/Library/Fonts/Arial Unicode.ttf",
              "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
              "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"]:
        if os.path.exists(p):
            return p
    return None


def cover_scale(mw, mh, cw=1080, ch=1920):
    """剪映默认把素材'适应'进画布；要铺满需要放大的倍数"""
    if not mw or not mh:
        return 1.0
    rm, rc = mw / mh, cw / ch
    return max(rm / rc, rc / rm)


def make_draft(draft_dir, name, video, wav, vw, vh, ivs, overlays, subs, args):
    import pyJianYingDraft as draft
    from pyJianYingDraft import (AudioMaterial, AudioSegment, ClipSettings, TextBorder, TextSegment,
                                 TextStyle, TrackSpec, TrackType, VideoMaterial, VideoSegment, trange)
    SEC = 1_000_000
    folder = draft.DraftFolder(draft_dir)
    script = folder.create_draft(name, 1080, 1920, fps=30, allow_replace=True)
    main_t = script.append_track(TrackSpec(TrackType.video, "口播"))
    img_t = script.append_track(TrackSpec(TrackType.video, "场景图"))
    aud_t = script.append_track(TrackSpec(TrackType.audio, "降噪人声"))

    vmat = VideoMaterial(video)
    amat = AudioMaterial(wav)
    script.add_material(vmat).add_material(amat)
    vscale = cover_scale(vw, vh)
    pos = 0
    for s, e in ivs:
        src = trange(int(round(s * SEC)), int(round((e - s) * SEC)))
        tdur = int(round(src.duration / args.speed))
        script.add_segment(VideoSegment(vmat, trange(pos, tdur), source_timerange=src, speed=args.speed,
                                        volume=0.0, clip_settings=ClipSettings(scale_x=vscale, scale_y=vscale)),
                           main_t)
        script.add_segment(AudioSegment(amat, trange(pos, tdur), source_timerange=src, speed=args.speed), aud_t)
        pos += tdur

    from PIL import Image
    mats = {}
    for img, a, b in overlays:
        p = os.path.join(args.images, img)
        if img not in mats:
            mats[img] = VideoMaterial(p)
            script.add_material(mats[img])
        w, h = Image.open(p).size
        sc = cover_scale(w, h)
        t0, t1 = int(round(a * SEC)), int(round(b * SEC))
        script.add_segment(VideoSegment(mats[img], trange(t0, t1 - t0),
                                        clip_settings=ClipSettings(scale_x=sc, scale_y=sc)), img_t)

    if subs:
        sub_t = script.append_track(TrackSpec(TrackType.text, "字幕"))
        style = TextStyle(size=SUB_SIZE, bold=True, color=(1.0, 1.0, 1.0), align=1)
        for text, a, b in subs:
            t0, t1 = int(round(a * SEC)), int(round(b * SEC))
            script.add_segment(TextSegment(text, trange(t0, t1 - t0), style=style,
                                           border=TextBorder(color=(0.0, 0.0, 0.0), width=40.0),
                                           clip_settings=ClipSettings(transform_y=SUB_Y)), sub_t)
    script.save()


def render_preview(video, wav, ivs, overlays, subs, args, outp):
    sp = args.speed
    parts, labels = [], []
    for i, (s, e) in enumerate(ivs):
        parts.append(f"[0:v]trim={s:.3f}:{e:.3f},setpts=PTS-STARTPTS[v{i}];"
                     f"[1:a]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS[a{i}];")
        labels.append(f"[v{i}][a{i}]")
    fc = "".join(parts) + "".join(labels) + f"concat=n={len(ivs)}:v=1:a=1[cv][ca];"
    fc += (f"[cv]setpts=PTS/{sp},scale=1080:1920:force_original_aspect_ratio=increase,"
           f"crop=1080:1920,setsar=1,fps=30[base];[ca]atempo={sp}[aout];")
    inputs = ["-i", video, "-i", wav]
    last = "base"
    for k, (img, a, b) in enumerate(overlays):
        inputs += ["-loop", "1", "-t", f"{b + 0.1:.3f}", "-i", os.path.join(args.images, img)]
        idx = k + 2
        fc += (f"[{idx}:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1[i{k}];"
               f"[{last}][i{k}]overlay=0:0:enable='between(t,{a:.3f},{b:.3f})'[o{k}];")
        last = f"o{k}"

    # 字幕：每行画成一张透明 PNG，用 concat 串成一条字幕流，一次叠上去
    font_path = find_cjk_font()
    if subs and font_path:
        from PIL import Image, ImageDraw, ImageFont
        sub_dir = outp + "_字幕帧"
        os.makedirs(sub_dir, exist_ok=True)
        font = ImageFont.truetype(font_path, SUB_PX)
        boxh = SUB_PX * 2
        blank = os.path.join(sub_dir, "blank.png")
        Image.new("RGBA", (1080, boxh), (0, 0, 0, 0)).save(blank)
        lines, t = [], 0.0
        for k, (text, a, b) in enumerate(subs):
            img = Image.new("RGBA", (1080, boxh), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            w = d.textlength(text, font=font)
            d.text(((1080 - w) / 2, (boxh - SUB_PX) / 2 - 6), text, font=font, fill="white",
                   stroke_width=5, stroke_fill="black")
            p = os.path.join(sub_dir, f"{k:04d}.png")
            img.save(p)
            if a > t:
                lines.append(f"file '{blank}'\nduration {a - t:.3f}")
            lines.append(f"file '{p}'\nduration {b - a:.3f}")
            t = b
        lines.append(f"file '{blank}'\nduration 1\nfile '{blank}'")
        lst = os.path.join(sub_dir, "list.txt")
        with open(lst, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        idx = len(overlays) + 2
        inputs += ["-f", "concat", "-safe", "0", "-i", lst]
        y = int(1920 * (0.5 - SUB_Y / 2) - boxh / 2)
        fc += f"[{idx}:v]fps=30,format=rgba[subs];[{last}][subs]overlay=0:{y}:eof_action=pass[sv];"
        last = "sv"
    elif subs:
        print("  （没找到中文字体，预览视频里不烧字幕；剪映草稿里的字幕不受影响）")
    fc = fc.rstrip(";")
    script_path = outp + ".filter.txt"
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(fc)
    run([FFMPEG, "-y", "-loglevel", "error", *inputs, "-filter_complex_script", script_path,
         "-map", f"[{last}]", "-map", "[aout]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", outp])
    os.remove(script_path)
    if subs and font_path:
        shutil.rmtree(sub_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
