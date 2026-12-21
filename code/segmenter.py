"""话题切点选择器（不依赖大模型“理解”，结果可复现）。
思路：TextTiling 式语义分割 + 真实停顿 + 转折词 + 句子完整性。
 1) 每句算语义向量；每个“句间空隙”取前后各约 WIN 秒的内容，比较相似度，相似度出现“谷”的地方就是话题切换；
 2) 综合打分 = 语义谷深度 + 停顿加分 + 转折词加分 − 句子没说完的扣分 − 残句扣分；
 3) 按目标章长贪心选点，保证最短章长；过长的章再补切点。
"""
import bisect, json, math, re, time
from pathlib import Path

import config
from flashrt_client import FlashRTClient, ResponseError, validate_vectors
from metrics import record
from state import digest_data, digest_file, write_json
WIN = 75.0            # 比较窗口(秒)
MIN_CHAPTER = 90.0    # 最短章长
MAX_CHAPTER = 600.0   # 最长章长(超过会补切点)
TARGET_LEN = 300.0    # 目标平均章长(秒)

MARKERS = ("下面", "接下来", "另外", "首先", "其次", "再次", "最后", "那么最后", "第二", "第三", "第四", "第一", "再来",
           "接着", "好的", "好，", "谢谢", "现在", "下一", "接下去", "下一个", "还有就是", "此外", "除此之外", "最后一", "那我们", "我们来看",
           "有请", "欢迎", "感谢", "提问", "请问", "我想问", "问一下")
STRONG_DANGLING = ("和", "与", "及", "以及", "并", "而", "从而", "更加", "例如", "例如像", "像", "把", "被", "将", "通过", "利用", "因为", "如果", "但是", "所以", "比较", "还要", "要")
WEAK_DANGLING = ("的", "地", "得")
FILLERS = "呢啊呃嗯吧吗呀哦哈噢哎唉，。！？、,.!? "     # 句末口头语/标点，判断前先去掉
# 以这些词开头，说明这句话是接着上一句说的(半句)，不太可能是新话题的开头
CONT_START = ("到", "恢复", "提供", "并", "而且", "以及", "和", "与", "及", "来", "去", "从而", "使", "让", "进行", "实现", "能够", "也", "还", "又", "就", "才", "都", "同时", "其中")


def _norm(t):
    return "".join(ch for ch in t if ch.isalnum())


def embed(texts, cache=None):
    """Fetch validated vectors, keyed by text and non-secret model settings."""
    if not texts or any(not isinstance(t, str) or not t.strip() for t in texts):
        raise ValueError("Embedding inputs must be nonempty text")
    t0 = time.monotonic()
    from cache_migration import embedding_contract
    settings = {k: v for k, v in config.inference_identity().items() if k.startswith("embedding_")}
    identity = digest_data({"version": 3, "texts": texts, "settings": settings, "contract": embedding_contract()})
    if cache and Path(cache).exists():
        try:
            d = json.loads(Path(cache).read_text(encoding="utf-8"))
            legacy = False
            manifest = Path(cache).parent / "cache_import.json"
            if isinstance(d, dict) and manifest.is_file():
                imported = json.loads(manifest.read_text(encoding="utf-8")).get("legacy_embedding_sha256")
                legacy = (imported == digest_file(cache) and
                          d.get("identity") == digest_data({"version": 2, "texts": texts, "settings": settings}))
            old_contract = "49c008c423d240b22508ee3b3885a43d750ab8b8c8f865559109b7b417dca371"
            if isinstance(d, dict) and isinstance(imported if manifest.is_file() else None, str):
                old_identity = digest_data({"version": 3, "texts": texts, "settings": settings, "contract": old_contract})
                legacy = legacy or (imported == digest_file(cache) and d.get("identity") == old_identity)
            if isinstance(d, dict) and (d.get("identity") == identity or legacy):
                dim = validate_vectors(d.get("emb"), len(texts))
                if legacy:
                    write_json(cache, {"identity": identity, "emb": d["emb"]})
                record("embedding", texts=len(texts), requests=0, cache_hit=True, dimension=dim,
                       elapsed_seconds=time.monotonic()-t0)
                return d["emb"]
            record("cache_miss", cache="embedding", reason="text, model or implementation changed")
        except (ValueError, KeyError, ResponseError):
            print("向量缓存无效，将重新计算。", flush=True)
    out = []
    batch_size = int(config._cfg["embedding_batch_size"]) if config._cfg["embedding_batch_supported"] else 1
    client, dim, requests, hits = FlashRTClient(), None, 0, 0
    batch_dir = Path(cache).parent / "embedding_batches" if cache else None
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        key = digest_data({"identity": identity, "start": i, "texts": batch})
        partial = batch_dir / (key + ".json") if batch_dir else None
        vectors = None
        if partial and partial.exists():
            try:
                stored = json.loads(partial.read_text(encoding="utf-8"))
                if stored.get("key") == key:
                    validate_vectors(stored.get("vectors"), len(batch), dim)
                    vectors = stored["vectors"]
                    hits += 1
                    record("embedding_batch_cache_hit", start=i, texts=len(batch))
            except (ValueError, TypeError, AttributeError, ResponseError):
                record("cache_miss", cache="embedding_batch", reason="invalid checkpoint")
        if vectors is None:
            vectors = client.embeddings(batch, single=not config._cfg["embedding_batch_supported"])
            validate_vectors(vectors, len(batch), dim)
            if partial:
                write_json(partial, {"key": key, "vectors": vectors})
            requests += 1
        dim = validate_vectors(vectors, len(batch), dim)
        out.extend(vectors)
    if cache:
        write_json(cache, {"identity": identity, "emb": out})
    elapsed = time.monotonic() - t0
    record("embedding", texts=len(texts), requests=requests, batch_size=batch_size, cache_hit=False,
           dimension=dim, elapsed_seconds=elapsed, texts_per_second=len(texts)/elapsed if elapsed else None,
           cached_batches=hits, total_batches=(len(texts)+batch_size-1)//batch_size)
    return out


def _wmean(vecs, weights):
    dim = len(vecs[0]); acc = [0.0] * dim; tw = sum(weights) or 1.0
    for v, w in zip(vecs, weights):
        for k in range(dim):
            acc[k] += v[k] * w
    return [a / tw for a in acc]


def _cos(a, b):
    na = math.sqrt(sum(x * x for x in a)); nb = math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def _z(xs):
    m = sum(xs) / len(xs); sd = math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs)) or 1.0
    return [(x - m) / sd for x in xs]


def score_gaps(S, P, E):
    """对每个句间空隙(k=1..n-1，即第 k 句之前)打分，返回 [(k, score, parts)]。"""
    n = len(S)
    w = [max(len(_norm(s["text"])), 1) for s in S]
    sim = []
    for k in range(1, n):
        t0 = S[k]["start"]
        L = [i for i in range(k) if S[i]["start"] >= t0 - WIN] or [k - 1]
        R = [i for i in range(k, n) if S[i]["end"] <= t0 + WIN] or [k]
        if len(L) < 2 and k - 2 >= 0: L = [k - 2, k - 1]
        if len(R) < 2 and k + 1 < n: R = [k, k + 1]
        sim.append(_cos(_wmean([E[i] for i in L], [w[i] for i in L]), _wmean([E[i] for i in R], [w[i] for i in R])))
    # 平滑后求“谷深度”
    sm = [sum(sim[max(0, i - 1):i + 2]) / len(sim[max(0, i - 1):i + 2]) for i in range(len(sim))]
    depth = []
    for i in range(len(sm)):
        l = i
        while l > 0 and sm[l - 1] >= sm[l]: l -= 1
        r = i
        while r < len(sm) - 1 and sm[r + 1] >= sm[r]: r += 1
        depth.append((sm[l] - sm[i]) + (sm[r] - sm[i]))
    dz = _z(depth)
    res = []
    for i in range(len(sm)):
        k = i + 1
        txt, prev = S[k]["text"].strip(), S[k - 1]["text"].strip()
        pz = min(P.get(S[k]["id"], 0.0), 1.5) / 1.5            # 停顿 0~1
        head = txt.lstrip(FILLERS)
        marker = 1.0 if head.startswith(MARKERS) else 0.0
        contstart = 1.0 if (not marker and head.startswith(CONT_START)) else 0.0
        pe = prev.rstrip(FILLERS)
        dang = 1.0 if pe.endswith(STRONG_DANGLING) else (0.4 if pe.endswith(WEAK_DANGLING) else 0.0)
        frag = 1.0 if len(_norm(txt)) <= 3 else 0.0
        dzc = max(-1.0, min(dz[i], 4.0))
        score = (0.7 * dzc + 1.2 * pz + 1.6 * marker - 1.2 * dang - 1.0 * contstart - 2.5 * frag
                 - (0.8 if P.get(S[k]["id"], 0.0) < 0.35 else 0.0))
        res.append((k, score, {"depth_z": round(dz[i], 2), "pause": round(P.get(S[k]["id"], 0.0), 2), "marker": marker, "dangling": dang, "contstart": contstart, "frag": frag, "sim": round(sim[i], 3)}))
    return res


THRESHOLD = 1.5       # 综合分达到这个值才当切点
MAX_DENSITY = 150.0   # 平均每章至少这么多秒(防止切太碎)


def choose(S, P, E, total=None, target=None, mode="balanced"):
    """返回 [(k, score, parts)]，k 为章节起始句的下标(不含第 0 句)。
    按综合分从高到低选，分数不够不选，保证最短章长；过长的章再补切点。"""
    if not S:
        raise ValueError("No sentences to segment")
    if len(S) == 1:
        return []
    scored = score_gaps(S, P, E)
    total = total or (S[-1]["end"] - S[0]["start"])
    max_n = max(int(total / MAX_DENSITY) - 1, 0)
    chosen = []
    t_first, t_last = S[0]["start"], S[-1]["end"]

    def ok(k, minlen=MIN_CHAPTER):
        t = S[k]["start"]
        return t - t_first >= minlen and t_last - t >= minlen and all(abs(t - S[c[0]]["start"]) >= minlen for c in chosen)

    for k, sc, parts in sorted(scored, key=lambda x: -x[1]):
        if sc < THRESHOLD or len(chosen) >= max_n:
            break
        if ok(k):
            chosen.append((k, sc, parts))
    if mode == "semantic" or target is None:
        return sorted(chosen)
    if mode == "strict":
        # Sentence boundaries only. Infeasible inputs remain explicit warnings;
        # never invent a timestamp to meet the requested duration.
        eligible = [x for x in scored if S[x[0]]["start"] >= S[x[0]-1]["end"]]
        selected = strict_sentence_plan(S, eligible, target[0], target[1], total)
        if selected is not None:
            return selected
        allowed = {x[0] for x in eligible}
        return rebalance(S, eligible, [x for x in chosen if x[0] in allowed], target[0], target[1], total)
    # 过长的章补切点
    while True:
        bounds = sorted([0] + [c[0] for c in chosen])
        edges = [S[b]["start"] for b in bounds] + [t_last]
        long_i = next((i for i in range(len(bounds)) if edges[i + 1] - edges[i] > MAX_CHAPTER), None)
        if long_i is None:
            break
        lo, hi = edges[long_i], edges[long_i + 1]
        # 补切点时不选残句(“啊。”“嗯。”)；整段全是语气词(等待画面/背景音)的话就不硬切，和千问一样整段一章
        inside = [x for x in scored if lo + MIN_CHAPTER <= S[x[0]]["start"] <= hi - MIN_CHAPTER and ok(x[0])
                  and x[2]["frag"] == 0 and x[1] > -0.5]
        if not inside:
            break
        chosen.append(max(inside, key=lambda x: x[1]))
    if target:
        chosen = target_plan(S, scored, chosen, target[0], target[1], total)
    return sorted(chosen)


def strict_sentence_plan(S, scored, lo, hi, total):
    """Find a globally feasible path, preferring high-scoring real sentence boundaries."""
    candidates = sorted((x for x in scored if 0 < S[x[0]]["start"] < total),
                        key=lambda x: S[x[0]]["start"])
    times = [0.0] + [S[x[0]]["start"] for x in candidates] + [total]
    best, parent = [-float("inf")] * len(times), [None] * len(times)
    best[0] = 0.0
    for j in range(1, len(times)):
        left = bisect.bisect_left(times, times[j]-hi-1e-6, 0, j)
        right = bisect.bisect_right(times, times[j]-lo+1e-6, left, j)
        for i in range(left, right):
            if best[i] == -float("inf"):
                continue
            gain = 0 if j == len(times)-1 else candidates[j-1][1] - 2.5
            if best[i] + gain > best[j]:
                best[j], parent[j] = best[i]+gain, i
    if parent[-1] is None:
        return None
    selected, j = [], parent[-1]
    while j:
        k, score, parts = candidates[j-1]
        selected.append((k, score, dict(parts, forced=score < THRESHOLD)))
        j = parent[j]
    return sorted(selected)


def target_plan(S, scored, chosen, lo, hi, total):
    """Find a feasible sentence-boundary plan using semantic scores."""
    candidates = [x for x in scored if not x[2]["frag"] and x[1] >= -1.0]
    candidates.sort(key=lambda x: S[x[0]]["start"])
    times = [0.0] + [S[x[0]]["start"] for x in candidates] + [total]
    best, parent = [-float("inf")] * len(times), [None] * len(times)
    best[0] = 0.0
    for j in range(1, len(times)):
        t = times[j]
        left = bisect.bisect_left(times, t - hi - 1e-6, 0, j)
        right = bisect.bisect_right(times, t - lo + 1e-6, left, j)
        for i in range(left, right):
            if best[i] == -float("inf"):
                continue
            gain = 0 if j == len(times) - 1 else candidates[j - 1][1] - 2.5
            if best[i] + gain > best[j]:
                best[j], parent[j] = best[i] + gain, i
    if parent[-1] is not None:
        selected, j = [], parent[-1]
        existing = {c[0] for c in chosen}
        while j:
            k, score, parts = candidates[j - 1]
            selected.append((k, score, dict(parts, forced=k not in existing or score < THRESHOLD)))
            j = parent[j]
        return sorted(selected)
    # Some sentence boundaries cannot satisfy both limits. Preserve the
    # semantic plan and add the best available boundaries to long chapters.
    return rebalance(S, scored, chosen, lo, hi, total)


def rebalance(S, scored, chosen, lo, hi, total=None):
    """把章长调到 [lo, hi] 秒：过长的在章内挑得分最高(且尽量居中)的句子边界再切；
    过短的并到相邻章(去掉两侧里得分较低的那个切点)，合并后不超过 hi。
    新切的点 parts['forced']=True，表示是为凑时长切的，话题未必变化。"""
    chosen = sorted(chosen)
    t_first, t_last = 0.0, total if total is not None else S[-1]["end"]
    floor = lo

    def edges():
        return [t_first] + [S[c[0]]["start"] for c in chosen] + [t_last]

    for _ in range(500):                                   # 先拆长章
        e = edges()
        i = max(range(len(e) - 1), key=lambda j: e[j + 1] - e[j])
        a, b = e[i], e[i + 1]
        if b - a <= hi:
            break
        best = None
        for k, sc, parts in scored:
            t = S[k]["start"]
            if any(c[0] == k for c in chosen) or not (a + floor <= t <= b - floor) or parts["frag"] or sc < -1.0:
                continue
            v = sc - 3.0 * abs((t - a) / (b - a) - 0.5)
            if best is None or v > best[0]:
                best = (v, (k, sc, dict(parts, forced=True)))
        if best is None:
            break
        chosen = sorted(chosen + [best[1]])
    for _ in range(500):                                   # 再并短章
        e = edges()
        short = [j for j in range(len(e) - 1) if e[j + 1] - e[j] < lo]
        done = True
        for j in sorted(short, key=lambda j: e[j + 1] - e[j]):
            opts = []                                      # 去掉 chosen[j-1](与前一章合并) 或 chosen[j](与后一章合并)
            if j > 0 and e[j + 1] - e[j - 1] <= hi: opts.append((chosen[j - 1][1], j - 1))
            if j < len(chosen) and e[j + 2] - e[j] <= hi: opts.append((chosen[j][1], j))
            if opts:
                chosen.pop(min(opts)[1])
                done = False
                break
        if done:
            break
    return chosen
