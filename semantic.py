"""Semantic neighbours for `--expand neighbours`.

Words are embedded with a small ONNX model on the CPU. A pool of candidate words
(raft by default) is embedded once and cached on disk, mean-centred and normalised.
The target's words are grouped into clusters; for every cluster the tool admits the
pool words that fall inside it. How wide "inside" is comes from `coverage`:

    centroid c = norm(mean(members))
    s_i = cos(member_i, norm(mean(other members)))     (leave-one-out scores)
    threshold = quantile(s, 1 - coverage)
    pool word w is inside the cluster  <=>  cos(w, c) >= threshold

so `coverage` is the share of the cluster's own members a pool word must look as
typical as. Higher coverage gives a wider cluster and always a superset of words.

Needs: numpy, onnxruntime, tokenizers, huggingface_hub, scikit-learn (and wordfreq for
`--pool web`). Install them with `pip3 install -r requirements-semantic.txt`.
"""
import contextlib
import fcntl
import hashlib
import importlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

import expand
from expand import HUMANIZE_VERSION, download, humanize, param_names

BASE_DIR = Path(__file__).resolve().parent
RAFT_FILE = BASE_DIR / "denylists" / "raft-large-directories-lowercase.txt"

MODEL = {
    "name": "arctic-xs",
    "repo": "Snowflake/snowflake-arctic-embed-xs",
    "revision": "d8c86521100d3556476a063fc2342036d45c106f",
    "onnx": "onnx/model.onnx",
    "tokenizer": "tokenizer.json",
    "pooling": "cls",
}
MAX_SEQ = 32
MAX_WORD_CHARS = 64
BATCH = 256
POOL_WORD = re.compile(r"^[a-z][a-z0-9_-]{2,39}$")

# Defaults tuned on centred arctic-xs vectors (see README "Expansion")
CLUSTER_CUT = 0.8  # cosine distance for average-linkage clustering of seeds
MIN_CLUSTER = 3
JUNK_CUTOFF = 0.30  # a cluster whose centroid has no 20 close pool words is noise
HUB_K = 10
LAMBDA = 8.0  # weight of the popularity prior in the ranking
POOL_LAMBDA = {"params": 4.0}  # parameter names: popular names matter, but less than for paths

ASSETNOTE_DIRECTORIES = (
    "https://wordlists-cdn.assetnote.io/data/automated/httparchive_directories_1m_2026_08_27.txt"
)
WEB_ASSETNOTE_MIN_COUNT = 3
WEB_WORDFREQ_TOP = 200_000


class MissingDependency(ImportError):
    pass


def require(module):
    try:
        return importlib.import_module(module)
    except ImportError as error:
        raise MissingDependency(
            f"--expand neighbours needs optional packages ({module} is missing): "
            "pip3 install -r requirements-semantic.txt"
        ) from error


def log(message):
    print(message, file=sys.stderr, flush=True)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class Encoder:
    "CPU sentence encoder: arctic-embed-xs through onnxruntime, CLS pooling, L2-normalised"

    def __init__(self, threads=None):
        hub = require("huggingface_hub")
        ort = require("onnxruntime")
        tokenizers = require("tokenizers")
        onnx_path = hub.hf_hub_download(MODEL["repo"], MODEL["onnx"], revision=MODEL["revision"])
        tokenizer_path = hub.hf_hub_download(MODEL["repo"], MODEL["tokenizer"], revision=MODEL["revision"])
        self.model_sha = sha256_file(onnx_path)
        self.tokenizer = tokenizers.Tokenizer.from_file(tokenizer_path)
        self.tokenizer.enable_truncation(MAX_SEQ)
        self.tokenizer.enable_padding()
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads or min(8, os.cpu_count() or 1)
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(onnx_path, options, providers=["CPUExecutionProvider"])
        self.inputs = {item.name for item in self.session.get_inputs()}

    def encode(self, words):
        texts = [humanize(word)[:MAX_WORD_CHARS] or word for word in words]
        out = None
        for start in range(0, len(texts), BATCH):
            encoded = self.tokenizer.encode_batch(texts[start : start + BATCH])
            feed = {
                "input_ids": np.array([e.ids for e in encoded], np.int64),
                "attention_mask": np.array([e.attention_mask for e in encoded], np.int64),
            }
            if "token_type_ids" in self.inputs:
                feed["token_type_ids"] = np.zeros_like(feed["input_ids"])
            hidden = self.session.run(None, feed)[0][:, 0]
            if out is None:
                out = np.empty((len(texts), hidden.shape[1]), np.float32)  # one allocation for the pool
            out[start : start + len(hidden)] = hidden / np.linalg.norm(hidden, axis=1, keepdims=True)
        return out if out is not None else np.zeros((0, 0), np.float32)


def normalise(matrix):
    norms = np.linalg.norm(matrix, axis=-1, keepdims=True)
    return matrix / np.maximum(norms, 1e-12)


# ---------- candidate pools ----------

def clean_pool_words(words):
    "Unique pool-shaped words in order: lowercase, 3-40 chars, letter first"
    seen, result = set(), []
    for word in words:
        word = word.strip().lower()
        if POOL_WORD.match(word) and word not in seen:
            seen.add(word)
            result.append(word)
    return result


def raft_pool():
    with open(RAFT_FILE, encoding="utf-8", errors="replace") as file:
        words = clean_pool_words(file)
    return words, list(range(len(words)))


def web_pool(cache_dir):
    """raft + Assetnote httparchive directory segments seen 3+ times + wordfreq's top English words.
    Prior rank is the reciprocal rank fusion (k=60) of the three orders."""
    wordfreq = require("wordfreq")
    raft_words, _ = raft_pool()
    assetnote_file = download(ASSETNOTE_DIRECTORIES, cache_dir / "downloads" / Path(ASSETNOTE_DIRECTORIES).name)
    counts = {}
    with open(assetnote_file, encoding="utf-8", errors="replace") as file:
        for line in file:
            for segment in line.strip().lower().split("/"):
                if POOL_WORD.match(segment):
                    counts[segment] = counts.get(segment, 0) + 1
    assetnote_words = [w for w, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])) if c >= WEB_ASSETNOTE_MIN_COUNT]
    english = clean_pool_words(wordfreq.top_n_list("en", WEB_WORDFREQ_TOP, wordlist="large"))

    fused = {}
    for order in (raft_words, assetnote_words, english):
        for rank, word in enumerate(order):
            fused[word] = fused.get(word, 0.0) + 1.0 / (60 + rank)
    words = sorted(fused, key=lambda w: (-fused[w], w))
    return words, list(range(len(words)))


def file_pool(path):
    with open(path, encoding="utf-8", errors="replace") as file:
        words = clean_pool_words(file)
    return words, list(range(len(words)))


def params_pool(cache_dir):
    names = param_names(cache_dir)
    return names, list(range(len(names)))


def pool_source(name, cache_dir):
    if name == "raft":
        return raft_pool()
    if name == "web":
        return web_pool(cache_dir)
    if name == "params":
        return params_pool(cache_dir)
    return file_pool(name)


# ---------- the embedded pool cache ----------

class Pool:
    "Centred, normalised fp16 vectors of the pool words, memory-mapped from the cache"

    def __init__(self, directory):
        self.directory = directory
        self.vectors = np.load(directory / "vectors.npy", mmap_mode="r")
        self.mean = np.load(directory / "mean.npy")
        self.prior = np.load(directory / "prior.npy")
        self.hub = np.load(directory / "hub.npy")
        with open(directory / "words.txt", encoding="utf-8") as file:
            self.words = [line.rstrip("\n") for line in file]
        self.index = {word: i for i, word in enumerate(self.words)}

    def centre(self, vectors):
        return normalise(vectors - self.mean)

    def similarities(self, queries, block=8192):
        "cos(pool, queries) for centred queries, computed in blocks to bound memory"
        queries = np.asarray(queries, np.float32)
        out = np.empty((len(self.words), len(queries)), np.float32)
        for start in range(0, len(self.words), block):
            out[start : start + block] = np.asarray(self.vectors[start : start + block], np.float32) @ queries.T
        return out


def hubness(vectors, k=HUB_K, budget=20_000_000):
    "Mean cosine of every vector to its k nearest neighbours (excluding itself), in blocks"
    n = len(vectors)
    k = min(k, n - 1)
    if k < 1:
        return np.zeros(n, np.float32)
    rows = max(16, budget // max(n, 1))
    full = np.asarray(vectors, np.float32)
    result = np.empty(n, np.float32)
    block = np.empty((rows, n), np.float32)
    for start in range(0, n, rows):
        part = block[: min(rows, n - start)]
        np.matmul(full[start : start + len(part)], full.T, out=part)
        part[np.arange(len(part)), start + np.arange(len(part))] = -1.0
        part.partition(n - k, axis=1)  # in place: the k largest end up last
        result[start : start + len(part)] = part[:, -k:].mean(axis=1)
    return result


def pool_key(model_sha, words):
    digest = hashlib.sha256()
    for part in (model_sha, MODEL["pooling"], str(MAX_SEQ), str(HUMANIZE_VERSION), "centered-v1"):
        digest.update(part.encode() + b"|")
    digest.update("\n".join(words).encode())
    return digest.hexdigest()[:16]


@contextlib.contextmanager
def file_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def build_pool(directory, words, prior, encoder):
    "Embeds the pool once and writes it atomically (tmp dir + rename)"
    started = time.monotonic()
    log(f"Embedding {len(words)} pool words once (cached in {directory})")
    centred = np.asarray(encoder.encode(words), np.float32)
    mean = centred.mean(axis=0).astype(np.float32)
    centred -= mean  # in place: a 250k-word pool is ~380 MB per copy
    centred /= np.maximum(np.linalg.norm(centred, axis=1, keepdims=True), 1e-12)
    hub = hubness(centred)
    temporary = Path(tempfile.mkdtemp(prefix=".build-", dir=directory.parent))
    try:
        np.save(temporary / "vectors.npy", centred.astype(np.float16))
        np.save(temporary / "mean.npy", mean)
        np.save(temporary / "prior.npy", np.asarray(prior, np.uint32))
        np.save(temporary / "hub.npy", hub.astype(np.float32))
        with open(temporary / "words.txt", "w", encoding="utf-8") as file:
            file.write("\n".join(words) + "\n")
        meta = {"model": MODEL, "model_sha256": encoder.model_sha, "max_seq": MAX_SEQ,
                "humanize_version": HUMANIZE_VERSION, "words": len(words), "dim": int(centred.shape[1]),
                "build_seconds": round(time.monotonic() - started, 1)}
        with open(temporary / "meta.json", "w") as file:
            json.dump(meta, file, indent=2)
        os.replace(temporary, directory)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    log(f"Pool ready in {time.monotonic() - started:.0f}s")


def load_pool(name, encoder, cache_dir=None):
    cache_dir = Path(cache_dir) if cache_dir else expand.default_cache_dir()
    words, prior = pool_source(name, cache_dir)
    if not words:
        raise ValueError(f"pool {name!r} has no usable words")
    directory = cache_dir / "pools" / MODEL["name"] / pool_key(encoder.model_sha, words)
    with file_lock(cache_dir / "pools" / ".lock"):
        if not (directory / "meta.json").exists():
            directory.parent.mkdir(parents=True, exist_ok=True)
            build_pool(directory, words, prior, encoder)
    return Pool(directory)


# ---------- clustering and expansion ----------

def cluster_seeds(vectors, cut=CLUSTER_CUT):
    "Average-linkage clustering on cosine distance; returns a label per seed"
    if len(vectors) < 2:
        return np.zeros(len(vectors), int)
    cluster = require("sklearn.cluster")
    model = cluster.AgglomerativeClustering(
        n_clusters=None, metric="cosine", linkage="average", distance_threshold=cut
    )
    return model.fit_predict(vectors)


def cluster_threshold(members, coverage):
    """Leave-one-out conformal threshold: a pool word is inside the cluster if it is at least
    as close to the centroid as the (1 - coverage) quantile of the members themselves."""
    n = len(members)
    total = members.sum(axis=0)
    scores = []
    for i in range(n):
        others = normalise(total - members[i])
        scores.append(float(members[i] @ others))
    return float(np.quantile(scores, 1.0 - coverage))


def neighbours(seeds, encoder, pool, coverage=0.75, per_cluster=50, limit=500, clusters=None,
               cut=CLUSTER_CUT, min_cluster=MIN_CLUSTER, junk_cutoff=JUNK_CUTOFF, lam=LAMBDA):
    """Expands `seeds` (words, most important first) with pool words inside their clusters.
    `clusters` (lists of words) skips automatic clustering. Returns ranked dict rows."""
    seeds = list(dict.fromkeys(seeds))
    groups = [list(dict.fromkeys(c)) for c in clusters] if clusters else None
    words = seeds if groups is None else list(dict.fromkeys(w for g in groups for w in g))
    if not words:
        return []

    rows_in_pool = [pool.index.get(w, pool.index.get(w.lower())) for w in words]
    known = [row is not None for row in rows_in_pool]
    vectors = np.empty((len(words), pool.vectors.shape[1]), np.float32)
    in_pool = [i for i, k in enumerate(known) if k]
    if in_pool:
        vectors[in_pool] = np.asarray(pool.vectors[[rows_in_pool[i] for i in in_pool]], np.float32)
    new = [i for i, k in enumerate(known) if not k]
    if new:
        vectors[new] = pool.centre(encoder.encode([words[i] for i in new]))
    vectors = normalise(vectors)

    if groups is None:
        labels = cluster_seeds(vectors, cut)
        groups = []
        for label in sorted(set(labels)):
            members = [words[i] for i in np.where(labels == label)[0]]
            if len(members) >= min_cluster:
                groups.append(members)
    position = {w: i for i, w in enumerate(words)}
    groups = [g for g in groups if len(g) >= 2]
    if not groups:
        return []

    centroids, thresholds, member_sets = [], [], []
    for group in groups:
        members = vectors[[position[w] for w in group]]
        centroids.append(normalise(members.mean(axis=0)))
        thresholds.append(cluster_threshold(members, coverage))
        member_sets.append(members)
    similarity = pool.similarities(np.stack(centroids))
    prior = lam / np.log(2.0 + pool.prior.astype(np.float32))
    seed_keys = {humanize(w) for w in words}

    best = {}
    for c, group in enumerate(groups):
        sims = similarity[:, c]
        if np.partition(sims, -20)[-20] < junk_cutoff:
            continue  # nothing in the pool is near this cluster: junk tokens, ids
        inside = np.where(sims >= thresholds[c])[0]
        if not len(inside):
            continue
        scores = 2.0 * sims[inside] - pool.hub[inside] + prior[inside]
        order = inside[np.argsort(-scores, kind="stable")]
        label = ",".join(sorted(group, key=lambda w: -float(vectors[position[w]] @ centroids[c]))[:3])
        taken = 0
        for index in order:
            word = pool.words[index]
            if humanize(word) in seed_keys:
                continue
            cos_to_members = member_sets[c] @ np.asarray(pool.vectors[index], np.float32)
            nearest = int(np.argmax(cos_to_members))
            row = {
                "word": word,
                "score": round(float(2.0 * sims[index] - pool.hub[index] + prior[index]), 4),
                "source": "neighbours",
                "sem": round(float(sims[index]), 4),
                "prior_rank": int(pool.prior[index]),
                "cluster_id": c,
                "cluster_label": label,
                "nearest_seed": group[nearest],
                "seed_cos": round(float(cos_to_members[nearest]), 4),
            }
            if word not in best or row["score"] > best[word]["score"]:
                best[word] = row
            taken += 1
            if taken >= per_cluster:
                break
    rows = sorted(best.values(), key=lambda r: (-r["score"], r["word"]))
    return rows[:limit]


def width_size(seed_group, encoder, pool, coverage):
    "How many pool words one explicit cluster admits at a given coverage (for tests and tuning)"
    rows = neighbours(seed_group, encoder, pool, coverage=coverage, per_cluster=10**9, limit=10**9,
                      clusters=[seed_group])
    return len(rows)


def explain_header():
    return "word\tscore\tsource\tsem\tprior_rank\tcluster_id\tcluster_label\tnearest_seed\tseed_cos"


def explain_line(row):
    return "\t".join(str(row.get(k, "")) for k in
                     ("word", "score", "source", "sem", "prior_rank", "cluster_id", "cluster_label",
                      "nearest_seed", "seed_cos"))


def prior_ranks(pool):
    "word -> prior rank, for compose's pool bonus"
    return {word: int(rank) for word, rank in zip(pool.words, pool.prior)}


def import_check(pool_name="raft"):
    "Raises MissingDependency early, before gau and scraping run"
    for module in ("onnxruntime", "tokenizers", "huggingface_hub", "sklearn.cluster"):
        require(module)
    if pool_name == "web":
        require("wordfreq")
