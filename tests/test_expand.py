import collections
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import expand  # noqa: E402
import wordlist_generator as wg  # noqa: E402

SCRIPT = ROOT / "wordlist_generator.py"


# ---------- compose (stdlib) ----------

def test_humanize_and_style():
    assert expand.humanize("getUserById") == "get user by id"
    assert expand.humanize("user_profile") == expand.humanize("user-profile") == "user profile"
    assert expand.detect_style(["user-profile", "admin-panel", "x_y"]) == "-"
    assert expand.detect_style(["userProfile", "adminPanel"]) == "camel"
    assert expand.render(["get", "user"], "camel") == "getUser"


def test_plural_variants():
    assert expand.plural_variants("invoice") == ["invoices"]
    assert expand.plural_variants("policies") == ["policy"]
    assert expand.plural_variants("category") == ["categories"]
    assert expand.plural_variants("users") == ["user"]


def test_compose_recombines_target_tokens_in_target_style():
    seeds = collections.Counter({"user_profile": 5, "account_settings": 3, "delete_account": 2, "invoices": 4})
    words = [w for w, _, _ in expand.compose(seeds, limit=1000)]
    assert "user_settings" in words and "account_profile" in words  # noun + noun in seen slots
    assert "delete_user" in words  # observed verb x observed noun
    assert "invoice" in words  # singular of a seed
    assert not {"user_profile", "account_settings", "profile_user"} & set(words)  # seeds and reversals
    assert all("-" not in w for w in words)  # target style is snake_case


def test_compose_skips_same_stem_pairs_and_respects_caps():
    seeds = collections.Counter({"pay": 3, "paypal": 3, "payment": 2, "payments": 2, "refund": 1})
    words = [w for w, _, _ in expand.compose(seeds, limit=1000, per_head=2)]
    assert not {"pay-paypal", "payment-payments", "paypal-pay"} & set(words)
    heads = collections.Counter(expand.tokens(w)[0] for w in words if len(expand.tokens(w)) == 2)
    assert max(heads.values()) <= 2
    assert len(expand.compose(seeds, limit=3)) == 3


def test_compose_prefers_words_from_the_pool():
    seeds = collections.Counter({"get-user": 1, "invoice": 1})
    ranked = [w for w, _, _ in expand.compose(seeds, pool_rank={"get-invoice": 0}, limit=50)]
    assert ranked[0] == "get-invoice"


def test_merge_round_robin_with_weights_and_exclusions():
    a = [("a1", 1), ("a2", 1), ("a3", 1), ("a4", 1)]
    b = [("b1", 1), ("A1", 1), ("b2", 1)]
    merged = [w for w, _ in expand.merge([a, b], limit=10, exclude_keys={"a2"}, weights=[2, 1])]
    assert merged == ["a1", "a3", "b1", "a4", "b2"]
    assert len(expand.merge([a, b], limit=2)) == 2


def test_read_seeds_file(tmp_path):
    path = tmp_path / "seeds.txt"
    path.write_text("car, motorcycle, bicycle\n# comment\nadmin\ninvoice payment refund\n\n")
    words, clusters = expand.read_seeds_file(path)
    assert clusters == [["car", "motorcycle", "bicycle"], ["invoice", "payment", "refund"]]
    assert words["admin"] == 1 and len(words) == 7


# ---------- neighbours with a fake encoder (numpy only) ----------

np = pytest.importorskip("numpy")
semantic = pytest.importorskip("semantic")

AXES = {"vehicle": 0, "money": 1, "admin": 2, "noise": 3}
WORDS = {
    # word: (axis, strength) -> vector mostly along one axis
    "car": ("vehicle", 1.0), "motorcycle": ("vehicle", 0.95), "bicycle": ("vehicle", 0.9),
    "truck": ("vehicle", 0.97), "scooter": ("vehicle", 0.8), "bike": ("vehicle", 0.92),
    "invoice": ("money", 1.0), "payment": ("money", 0.95), "refund": ("money", 0.9), "billing": ("money", 0.85),
    "admin": ("admin", 1.0), "dashboard": ("admin", 0.9), "settings": ("admin", 0.85), "panel": ("admin", 0.8),
}


class FakeEncoder:
    model_sha = "fake-sha"

    def __init__(self):
        self.calls = 0

    def encode(self, words):
        self.calls += 1
        out = []
        for word in words:
            vector = np.full(8, 0.05, np.float32)
            axis, strength = WORDS.get(word, ("noise", 0.3))
            vector[AXES[axis]] = strength
            # a stable per-word wiggle so words are not identical
            vector[4 + (sum(map(ord, word)) % 4)] += 0.15
            out.append(vector / np.linalg.norm(vector))
        return np.stack(out).astype(np.float32)


@pytest.fixture
def pool(tmp_path):
    words = sorted(w for w in WORDS) + [f"zz{i}" for i in range(40)]
    directory = tmp_path / "pool"
    semantic.build_pool(directory, words, list(range(len(words))), FakeEncoder())
    return semantic.Pool(directory)


def test_pool_is_centred_normalised_and_mmapped(pool):
    vectors = np.asarray(pool.vectors, np.float32)
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-2)
    assert isinstance(pool.vectors, np.memmap)
    assert len(pool.words) == len(pool.hub) == len(pool.prior)


def test_chunked_similarity_equals_brute_force(pool):
    queries = np.asarray(pool.vectors[:3], np.float32)
    brute = np.asarray(pool.vectors, np.float32) @ queries.T
    assert np.allclose(pool.similarities(queries, block=7), brute, atol=1e-5)


def test_hubness_matches_definition():
    rng = np.random.default_rng(0)
    vectors = semantic.normalise(rng.normal(size=(50, 6)).astype(np.float32))
    hub = semantic.hubness(vectors, k=5, budget=100)
    sims = vectors @ vectors.T
    np.fill_diagonal(sims, -1)
    expected = np.sort(sims, axis=1)[:, -5:].mean(axis=1)
    assert np.allclose(hub, expected, atol=1e-5)


def test_explicit_cluster_finds_its_neighbours_and_excludes_seeds(pool):
    rows = semantic.neighbours([], FakeEncoder(), pool, coverage=0.9, clusters=[["car", "motorcycle", "bicycle"]],
                               junk_cutoff=-1)
    words = [r["word"] for r in rows]
    assert {"truck", "bike"} <= set(words)
    assert not {"car", "motorcycle", "bicycle"} & set(words)
    assert not {"invoice", "admin"} & set(words[:3])
    assert {"cluster_label", "nearest_seed", "seed_cos", "prior_rank", "sem"} <= set(rows[0])


def test_wider_coverage_is_a_superset(pool):
    sizes, previous = [], set()
    for coverage in (0.3, 0.6, 0.9, 0.99):
        rows = semantic.neighbours([], FakeEncoder(), pool, coverage=coverage, per_cluster=10**6, limit=10**6,
                                   clusters=[["car", "motorcycle", "bicycle", "truck"]], junk_cutoff=-1)
        words = {r["word"] for r in rows}
        assert previous <= words
        previous = words
        sizes.append(len(words))
    assert sizes == sorted(sizes) and sizes[-1] > sizes[0]


def test_auto_clustering_separates_topics(pool):
    seeds = ["car", "motorcycle", "bicycle", "invoice", "payment", "refund", "admin", "dashboard", "settings"]
    rows = semantic.neighbours(seeds, FakeEncoder(), pool, coverage=0.9, cut=0.3, junk_cutoff=-1)
    by_cluster = collections.defaultdict(set)
    for row in rows:
        by_cluster[row["cluster_label"]].add(row["word"])
    assert any({"truck", "bike"} & words for words in by_cluster.values())
    assert any("billing" in words for words in by_cluster.values())
    assert len({r["cluster_id"] for r in rows}) >= 2


def test_per_cluster_and_limit_caps(pool):
    rows = semantic.neighbours([], FakeEncoder(), pool, coverage=0.99, per_cluster=2, limit=100,
                               clusters=[["car", "motorcycle"], ["invoice", "payment"]], junk_cutoff=-1)
    assert collections.Counter(r["cluster_id"] for r in rows).most_common(1)[0][1] <= 2
    assert len(semantic.neighbours([], FakeEncoder(), pool, coverage=0.99, limit=1,
                                   clusters=[["car", "motorcycle"]], junk_cutoff=-1)) == 1


def test_junk_clusters_are_dropped(pool):
    rows = semantic.neighbours([], FakeEncoder(), pool, coverage=0.9, clusters=[["car", "motorcycle", "bicycle"]],
                               junk_cutoff=1.5)
    assert rows == []


def test_seeds_from_the_pool_are_not_re_encoded(pool):
    encoder = FakeEncoder()
    semantic.neighbours([], encoder, pool, clusters=[["car", "motorcycle"]], junk_cutoff=-1)
    assert encoder.calls == 0
    semantic.neighbours([], encoder, pool, clusters=[["car", "unseenword"]], junk_cutoff=-1)
    assert encoder.calls == 1


def test_results_are_deterministic(pool):
    run = lambda: semantic.neighbours(["car", "motorcycle", "bicycle", "invoice", "payment", "refund"],  # noqa: E731
                                      FakeEncoder(), pool, cut=0.3, junk_cutoff=-1)
    assert run() == run()


def test_cache_key_changes_with_inputs():
    key = semantic.pool_key("sha1", ["a", "b"])
    assert key == semantic.pool_key("sha1", ["a", "b"])
    assert key != semantic.pool_key("sha2", ["a", "b"])
    assert key != semantic.pool_key("sha1", ["a", "c"])


def test_load_pool_builds_once_and_then_reuses_the_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(semantic, "pool_source", lambda name, cache: (sorted(WORDS), list(range(len(WORDS)))))
    encoder = FakeEncoder()
    first = semantic.load_pool("raft", encoder, cache_dir=tmp_path)
    calls = encoder.calls
    second = semantic.load_pool("raft", encoder, cache_dir=tmp_path)
    assert encoder.calls == calls and first.directory == second.directory
    assert not list((tmp_path / "pools" / "arctic-xs").glob(".build-*"))


def test_clean_pool_words():
    assert semantic.clean_pool_words(["Admin", "admin", "x", "1abc", "good-word", "a b", "ok_2"]) == [
        "admin", "good-word", "ok_2"]


# ---------- CLI ----------

@pytest.mark.parametrize(
    "argv",
    [["-x"], ["-d", "x.com", "-x", "-c"], ["--seeds", "s.txt"], ["-d", "x.com", "-x", "bogus"],
     ["-d", "x.com", "-x", "--coverage", "1.5"]],
)
def test_bad_expand_arguments(argv):
    with pytest.raises(SystemExit):
        wg.parse_args(argv)


def test_expand_modes_parse():
    assert wg.parse_args(["-d", "x.com", "-x"]).expand == ("compose", "neighbours")
    assert wg.parse_args(["-d", "x.com", "-x", "compose"]).expand == ("compose",)


def test_cli_compose_end_to_end_without_ml_packages(tmp_path):
    urls = ["https://x.com/user_profile/", "https://x.com/account_settings/", "https://x.com/delete_account/",
            "https://x.com/user_profile/zzz/"]
    gau = tmp_path / "gau"
    gau.write_text("#!/bin/sh\n" + "".join(f"echo {u}\n" for u in urls))
    gau.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    # A sitecustomize that makes numpy unimportable proves compose needs no ML packages
    blocker = tmp_path / "block"
    blocker.mkdir()
    (blocker / "sitecustomize.py").write_text("import sys\nsys.modules['numpy'] = None\n")
    env["PYTHONPATH"] = str(blocker)
    result = subprocess.run([sys.executable, str(SCRIPT), "-d", "x.com", "-dir", "-x", "compose", "--limit", "20"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    words = result.stdout.split()
    assert "user_settings" in words and "delete_user" in words
    assert not {"user_profile", "account_settings"} & set(words)
    assert len(words) <= 20


def test_cli_neighbours_reports_missing_packages(tmp_path):
    seeds = tmp_path / "seeds.txt"
    seeds.write_text("car, motorcycle, bicycle\n")
    blocker = tmp_path / "block"
    blocker.mkdir()
    (blocker / "sitecustomize.py").write_text("import sys\nsys.modules['onnxruntime'] = None\n")
    env = {**os.environ, "PYTHONPATH": str(blocker)}
    result = subprocess.run([sys.executable, str(SCRIPT), "-x", "--seeds", str(seeds)], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 2
    assert "pip3 install -r requirements-semantic.txt" in result.stderr
    assert "Traceback" not in result.stderr


def test_plain_import_does_not_load_ml_packages():
    code = "import sys; sys.path.insert(0, %r); import wordlist_generator; print('numpy' in sys.modules)" % str(ROOT)
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip() == "False"


@pytest.mark.skipif(os.environ.get("WG_SEMANTIC_TESTS") != "1", reason="downloads the real model; set WG_SEMANTIC_TESTS=1")
def test_real_model_car_motorcycle_bicycle(tmp_path):
    seeds = tmp_path / "seeds.txt"
    seeds.write_text("car, motorcycle, bicycle\n")
    cache = os.environ.get("WG_SEMANTIC_CACHE", str(tmp_path / "cache"))
    result = subprocess.run([sys.executable, str(SCRIPT), "-x", "neighbours", "--seeds", str(seeds),
                             "--cache-dir", cache, "--limit", "30"], capture_output=True, text=True, timeout=900)
    assert result.returncode == 0, result.stderr
    assert {"bike", "motorcycles", "vehicle"} <= set(result.stdout.split())


# ---------- parameter names (-p) ----------

def test_query_param_names():
    assert wg.query_param_names("https://x.com/a?id=1&x%5B%5D=2&debug&=v&user_id=") == ["id", "x[]", "debug", "user_id"]
    assert wg.query_param_names("https://x.com/a") == []
    assert wg.query_param_names("https://x.com]/a?id=1") == []


def test_extract_params_counts_and_filters():
    urls = ["https://x.com/a?id=1&utm_source=tw&gclid=z", "https://x.com/b?id=2&filter[name]=a&q=1",
            "https://x.com/c?authenticator.2stable.com=1&hsa_acc=1&_rsc=1&Accept-Language=en", "https://x.com/d"]
    assert wg.extract_params(urls) == collections.Counter(
        {"id": 2, "filter[name]": 1, "q": 1, "Accept-Language": 1})


def test_page_params_reads_forms_and_links():
    page = ('<form action="/login?next=/home"><input name="username"><input name="csrf_token" type="hidden">'
            '<select name="role"></select><textarea name="bio"></textarea></form><a href="?debug=1&utm_medium=x">x</a>')
    assert wg.page_params(page, "https://x.com/") == {"next", "username", "csrf_token", "role", "bio", "debug"}


def test_compose_for_params_uses_common_tails_and_snake_case():
    seeds = collections.Counter({"user": 3, "account": 2, "locale": 1})
    words = [w for w, _, _ in expand.compose(seeds, limit=300, verbs=[], extra_tails=expand.load_param_tails(),
                                             default_style="_")]
    assert {"user_id", "account_id", "user_token", "account_email"} <= set(words)
    assert all("-" not in w for w in words)


def run_params_cli(tmp_path, *args):
    urls = ["https://x.com/a?user_id=1&locale=en", "https://x.com/b?account_id=2&utm_source=x", "https://x.com/c"]
    gau = tmp_path / "gau"
    gau.write_text("#!/bin/sh\n" + "".join(f"echo '{u}'\n" for u in urls))
    gau.chmod(0o755)
    cache = tmp_path / "cache"
    (cache / "downloads").mkdir(parents=True)
    (cache / "downloads" / Path(expand.ASSETNOTE_PARAMETERS).name).write_text("session_id\nuser_name\nlocale\n")
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run([sys.executable, str(SCRIPT), "-d", "x.com", "-p", "--cache-dir", str(cache), *args],
                          env=env, capture_output=True, text=True, timeout=60)


def test_cli_params_mode(tmp_path):
    result = run_params_cli(tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["account_id", "locale", "user_id"]


def test_cli_params_compose_offline(tmp_path):
    result = run_params_cli(tmp_path, "-x", "compose", "--limit", "40")
    assert result.returncode == 0, result.stderr
    words = result.stdout.split()
    assert "user_name" in words[:5]  # in the (cached) Assetnote list, so it ranks first
    assert {"account_name", "user_token"} <= set(words)
    assert not {"user_id", "account_id", "locale", "utm_source"} & set(words)


def test_cli_params_without_query_urls(tmp_path):
    gau = tmp_path / "gau"
    gau.write_text("#!/bin/sh\necho https://x.com/a\n")
    gau.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run([sys.executable, str(SCRIPT), "-d", "x.com", "-p"], env=env, capture_output=True,
                            text=True, timeout=60)
    assert result.returncode == wg.EXIT_NO_URLS
    assert "no URLs with parameters" in result.stderr


def test_params_pool_names(tmp_path):
    (tmp_path / "downloads").mkdir()
    (tmp_path / "downloads" / Path(expand.ASSETNOTE_PARAMETERS).name).write_text(
        "id\nsession_id\nsession_id\nuserId\na.b.c\nbad name\nredirect_url\n")
    assert expand.param_names(tmp_path) == ["session_id", "userId", "redirect_url"]
