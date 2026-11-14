"""Similarity neighbours, two-level clusters (regions > mini clusters) and a 2D map of the collection.

Clusters come from shared artists, labels, styles, eras, countries, genre tags and the mood words in the
Discogs notes. With a seed (curated names and memberships, see seed_clusters.py) clusters stay stable and
new records join the closest mini cluster; without one they are computed and named automatically.
"""

import math
import re
from collections import Counter

import numpy as np
from scipy.sparse import csr_matrix
from scipy.spatial import cKDTree
from sklearn.cluster import KMeans
from sklearn.decomposition import TruncatedSVD
from sklearn.manifold import TSNE

# Layout: similarity drives positions; small pulls keep crates and regions together in one compact shape.
LAYOUT = {"similarity": 0.9, "crate": 0.0, "region": 0.1, "perplexity": 60, "exaggeration": 4}
LAYOUT_VERSION = 2  # bump when the layout recipe changes, so builds don't start from the old positions

IGNORED_ARTISTS = {"various", "unknown artist"}
IGNORED_LABELS = {"not on label", "white label", "none", "no label"}
MOODS = {
    "deep": "deep", "intense": "intense", "hit": "hit", "club": "club", "groovy": "groovy", "groove": "groovy",
    "melancholic": "melancholic", "melancholy": "melancholic", "loopy": "loopy", "roller": "roller", "ballad": "ballad",
    "dark": "dark", "darkisant": "dark", "darkos": "dark", "vocoder": "vocoder", "gangster": "gangster",
    "omenous": "ominous", "ominous": "ominous", "solar": "solar", "glitchy": "glitchy", "moody": "moody",
    "dreamy": "dreamy", "funky": "funky", "spooky": "spooky", "chill": "chill", "laidback": "chill", "slow": "slow",
    "fast": "fast", "dub": "dub", "tension": "tension", "breaky": "breaky", "woman-vocal": "female vocal",
    "man-vocal": "male vocal", "raw": "raw", "bassy": "bassy", "melodic": "melodic", "slow-dance": "slow dance",
    "trippy": "trippy", "robotic": "robotic", "lullaby": "lullaby", "weird": "weird", "organic": "organic",
    "epic": "epic", "spacey": "spacey", "emotion": "emotional", "jackin": "jackin", "oriental": "oriental",
    "tribal": "tribal", "jazzy": "jazzy", "trancey": "trancey", "proggy": "proggy", "playful": "playful",
    "indus": "industrial", "dancefloor": "dancefloor", "beatless": "beatless", "mental": "mental",
}


def moods(r: dict) -> set:
    text = ((r.get("notes") or {}).get("Notes") or "").lower()
    return {MOODS[w] for w in re.findall(r"[a-z][a-z-]+", text) if w in MOODS}


def real_label(name: str) -> bool:
    return not any(name.lower().startswith(x) for x in IGNORED_LABELS)


def tokens(r: dict) -> dict:
    t = {}
    for a in r["artists"]:
        if a.lower() not in IGNORED_ARTISTS:
            t[f"a:{a}"] = 3.0
    for label in r["labels"]:
        if real_label(label["name"]):
            t[f"l:{label['name']}"] = 2.0
    for s in r["styles"]:
        t[f"s:{s}"] = 1.5
    for g in r["genres"]:
        t[f"g:{g}"] = 0.6
    if r.get("year"):
        t[f"d:{r['year'] // 10}"] = 0.8
        t[f"y:{r['year'] // 3}"] = 0.5
    if r.get("country"):
        t[f"c:{r['country']}"] = 1.0
    own = (r.get("notes") or {}).get("Genre")
    if own:
        t[f"m:{own}"] = 1.2
    for m in moods(r):
        t[f"w:{m}"] = 0.9
    return t


def feature_matrix(releases: list) -> csr_matrix:
    feats = [tokens(r) for r in releases]
    df = Counter(k for f in feats for k in f)
    vocab = {k: i for i, k in enumerate(df)}
    n = len(releases)
    rows, cols, vals = [], [], []
    for i, f in enumerate(feats):
        for k, w in f.items():
            rows.append(i)
            cols.append(vocab[k])
            vals.append(w * math.log(1 + n / df[k]))
    x = csr_matrix((vals, (rows, cols)), shape=(n, len(vocab)), dtype=np.float32)
    norms = np.sqrt(np.asarray(x.multiply(x).sum(axis=1)).ravel())
    norms[norms == 0] = 1
    return csr_matrix(x.multiply(1 / norms[:, None]))


def embed(x: csr_matrix) -> np.ndarray:
    z = TruncatedSVD(min(80, x.shape[1] - 1), random_state=0).fit_transform(x)
    return z / (np.linalg.norm(z, axis=1, keepdims=True) + 1e-9)


def by_size(labels: np.ndarray) -> np.ndarray:
    order = np.argsort(-np.bincount(labels))
    rank = {c: i for i, c in enumerate(order)}
    return np.array([rank[c] for c in labels])


def _decade(r: dict) -> str:
    return f"{r['year'] // 10 * 10}s" if r.get("year") else ""


def _country(r: dict) -> str:
    return r.get("country") or ""


def _label(r: dict) -> str:
    return next((l["name"] for l in r["labels"] if real_label(l["name"])), "")


def _facet_split(members: list, key, min_sub: int) -> np.ndarray | None:
    """Group a region's records by a single field (decade, country or label). Used when the
    records are too alike for similarity to separate them, so at least the split is nameable.
    Keeps every group with enough records, folds the long tail into one "other" mini or the
    biggest group, and only accepts the split when two real groups cover most of the region."""
    groups: dict = {}
    for i, r in enumerate(members):
        groups.setdefault(key(r) or None, []).append(i)
    big = sorted((v for v, ix in groups.items() if v is not None and len(ix) >= min_sub), key=lambda v: -len(groups[v]))
    if len(big) < 2 or sum(len(groups[v]) for v in big) < 0.6 * len(members):
        return None
    out = np.full(len(members), -1, dtype=int)
    for lab, v in enumerate(big):
        for i in groups[v]:
            out[i] = lab
    rest = np.where(out < 0)[0]
    out[rest] = len(big) if len(rest) >= min_sub else 0
    return out


def _split(zr: np.ndarray, members: list, target: int, min_sub: int) -> tuple:
    """Divide one region into mini clusters. Similarity (the embedding) leads; when it only
    yields a lopsided or single-themed split, fall back to decade, then country, then label."""
    n = len(members)
    if n < 2 * min_sub:
        return np.zeros(n, dtype=int), None
    k = max(2, min(n // min_sub, round(n / target)))
    km = KMeans(k, n_init=10, random_state=0).fit_predict(zr)
    counts = np.bincount(km)
    names = {c: auto_name(describe([members[i] for i in np.where(km == c)[0]], members)) for c in range(k)}
    if counts.min() >= min_sub and len(set(names.values())) >= 2:
        return km, None
    for basis, key in (("decade", _decade), ("country", _country), ("label", _label)):
        fac = _facet_split(members, key, min_sub)
        if fac is not None:
            return fac, basis
    return (km, None) if counts.min() >= min_sub else (np.zeros(n, dtype=int), None)


def hierarchy(z: np.ndarray, releases: list, n_regions: int = 12, target: int = 22, min_sub: int = 6) -> tuple:
    """Two levels: regions from the embedding, then mini clusters inside each region. Returns the
    region and mini label per record, plus the facet ("decade"/"country"/"label") each mini was
    split on, so names can reflect it; None where similarity did the splitting."""
    region = by_size(KMeans(min(n_regions, len(z)), n_init=10, random_state=0).fit_predict(z))
    mini = np.zeros(len(z), dtype=int)
    basis: dict = {}
    next_id = 0
    for reg in range(region.max() + 1):
        idx = np.where(region == reg)[0]
        sub, b = _split(z[idx], [releases[i] for i in idx], target, min_sub)
        sub = by_size(sub)
        mini[idx] = sub + next_id
        for m in range(int(sub.max()) + 1):
            basis[next_id + m] = b
        next_id += int(sub.max()) + 1
    return region, mini, basis


def shares(members: list, values) -> list:
    n = len(members)
    counter = Counter(v for r in members for v in values(r))
    return [[k, round(c / n, 2)] for k, c in counter.most_common(5)]


def describe(members: list, population: list) -> dict:
    """Composition of a cluster, used for its panel and its facts line."""
    pop_moods = Counter(m for r in population for m in moods(r))
    cl_moods = Counter(m for r in members for m in moods(r))
    lifted = sorted(
        ((m, c / len(members), (c / len(members)) / (pop_moods[m] / len(population))) for m, c in cl_moods.items() if c >= 3),
        key=lambda t: -t[1] * math.log(1 + t[2]),
    )
    years = sorted(r["year"] for r in members if r.get("year"))
    span = ""
    if years:
        lo, hi = years[len(years) // 10], years[(len(years) * 9) // 10]
        span = str(lo) if lo == hi else f"{lo}–{hi}"
    info = {
        "styles": shares(members, lambda r: r["styles"]),
        "countries": [s for s in shares(members, lambda r: [r["country"]] if r.get("country") else []) if s[1] >= 0.1][:3],
        "decades": shares(members, lambda r: [f"{r['year'] // 10 * 10}s"] if r.get("year") else [])[:2],
        "labels": [s for s in shares(members, lambda r: [l["name"] for l in r["labels"][:1] if real_label(l["name"])]) if s[1] >= 0.05][:3],
        "own": [s for s in shares(members, lambda r: [r["notes"]["Genre"]] if (r.get("notes") or {}).get("Genre") else []) if s[1] >= 0.2][:2],
        "moods": [[m, round(s, 2)] for m, s, _ in lifted[:5]],
        "span": span,
        "size": len(members),
    }
    parts = [info["styles"][0][0]] if info["styles"] and info["styles"][0][1] >= 0.35 else []
    if info["countries"] and info["countries"][0][1] >= 0.35:
        parts.append(info["countries"][0][0])
    if span:
        parts.append(span)
    parts.append(f"{len(members)} records")
    info["facts"] = " · ".join(parts)
    return info


def auto_name(info: dict, basis: str | None = None) -> str:
    styles = [s for s, v in info["styles"][:2] if v >= 0.35] or [s for s, _ in info["styles"][:1]] or ["Mixed"]
    base = " & ".join(styles)
    # When similarity couldn't separate the records, the split is by one field: name it by that field.
    if basis == "decade" and info["decades"]:
        return f"{info['decades'][0][0]} {base}".strip()
    if basis == "country" and info["countries"]:
        return f"{base} · {info['countries'][0][0]}"
    if basis == "label" and info["labels"]:
        return info["labels"][0][0]
    mood = info["moods"][0][0] if info["moods"] and info["moods"][0][1] >= 0.15 else ""
    return " ".join(x for x in [mood, base] if x)


def spread(xy: np.ndarray, iterations: int = 300) -> np.ndarray:
    """Even out spacing so no two records sit closer than one cover width, keeping neighbours together."""
    xy = (xy - xy.min(axis=0)) / max(np.ptp(xy, axis=0).max(), 1e-9) * 1000
    cell = 1000 / 60
    area = len({(int(x // cell), int(y // cell)) for x, y in xy}) * cell * cell
    dmin = 0.85 * math.sqrt(area / len(xy))
    for _ in range(iterations):
        pairs = cKDTree(xy).query_pairs(dmin, output_type="ndarray")
        if not len(pairs):
            break
        a, b = pairs[:, 0], pairs[:, 1]
        delta = xy[a] - xy[b]
        dist = np.linalg.norm(delta, axis=1)
        delta[dist < 1e-6] = np.random.default_rng(0).normal(size=(int((dist < 1e-6).sum()), 2))
        dist = np.linalg.norm(delta, axis=1) + 1e-6
        push = ((dmin - dist) / 2 / dist)[:, None] * delta * 0.5
        np.add.at(xy, a, push)
        np.add.at(xy, b, -push)
    return xy


def add_map(releases: list, previous: dict, seed: dict | None = None) -> tuple:
    n = len(releases)
    x = feature_matrix(releases)
    sim = (x @ x.T).toarray()
    np.fill_diagonal(sim, 0)
    for i, r in enumerate(releases):
        top = np.argpartition(-sim[i], 8)[:8]
        top = top[np.argsort(-sim[i][top])]
        r["similar"] = [releases[j]["id"] for j in top if sim[i][j] > 0.05]

    z = embed(x)
    basis: dict = {}
    if seed:
        minis = {int(k): v for k, v in seed["minis"].items()}
        mini = np.array([seed["assign"].get(str(r["id"]), -1) for r in releases])
        known = mini >= 0
        if (~known).any():
            ids = sorted(minis)
            centroids = np.stack([z[mini == m].mean(axis=0) if (mini == m).any() else np.zeros(z.shape[1]) for m in ids])
            mini[~known] = np.array(ids)[np.argmax(z[~known] @ centroids.T, axis=1)]
        region = np.array([minis[m]["region"] for m in mini])
    else:
        region, mini, basis = hierarchy(z, releases)

    init = np.random.default_rng(0).normal(size=(n, 2))
    if sum(r["id"] in previous for r in releases) > n * 0.8:
        for i, r in enumerate(releases):
            if r["id"] in previous:
                init[i] = previous[r["id"]]
            else:
                near = [previous[s] for s in r["similar"] if s in previous]
                if near:
                    init[i] = np.mean(near, axis=0)
        init = (init - init.mean(axis=0)) / init.std(axis=0)
    init = (init * 1e-4).astype(np.float32)

    dist = (
        LAYOUT["similarity"] * np.clip(1 - sim, 0, 1)
        + LAYOUT["crate"] * (mini[:, None] != mini[None, :])
        + LAYOUT["region"] * (region[:, None] != region[None, :])
    )
    np.fill_diagonal(dist, 0)
    xy = TSNE(
        n_components=2, metric="precomputed", init=init, perplexity=min(LAYOUT["perplexity"], n - 1),
        early_exaggeration=LAYOUT["exaggeration"], random_state=0,
    ).fit_transform(dist)
    xy = spread(xy)
    xy = (xy - xy.min(axis=0)) / max(np.ptp(xy, axis=0).max(), 1e-9) * 1000

    for i, r in enumerate(releases):
        r["xy"] = [round(float(xy[i, 0]), 1), round(float(xy[i, 1]), 1)]
        r["cluster"] = int(mini[i])
        r["region"] = int(region[i])

    def place(idx, info):
        info.update(x=round(float(np.median(xy[idx, 0])), 1), y=round(float(np.median(xy[idx, 1])), 1))
        return info

    named = (seed or {}).get("minis", {})
    clusters = []
    for m in sorted(set(mini.tolist())):
        idx = np.where(mini == m)[0]
        info = describe([releases[i] for i in idx], releases)
        info.update(id=m, region=int(region[idx[0]]), name=named.get(str(m), {}).get("name") or auto_name(info, basis.get(m)))
        clusters.append(place(idx, info))
    regions = []
    for g in sorted(set(region.tolist())):
        idx = np.where(region == g)[0]
        info = describe([releases[i] for i in idx], releases)
        info.update(id=g, name=(seed or {}).get("regions", {}).get(str(g)) or auto_name(info))
        regions.append(place(idx, info))
    return clusters, regions
