# Expansion (`-x`)

With `-x` the tool prints only **new** words related to what it found, best first, so `head -n 500` takes the best 500. It works with `-dir`, `-f` (expands file stems), `-p` and the default words mode, not with `-c`.

```
$ ./wordlist_generator.py -d example.com -dir -x --limit 1000
$ ./wordlist_generator.py -d example.com -p --links -x --limit 2000
$ ./wordlist_generator.py -x neighbours --seeds seeds.txt
```

Two sources are merged round-robin, two compose words for every neighbour:

- **compose** recombines the target's own tokens. Needs nothing beyond the standard library.
- **neighbours** finds words that sit inside the semantic clusters of the target's words. Needs `pip3 install -r requirements-semantic.txt`.

Pick one with `-x compose` or `-x neighbours`; plain `-x` uses both.

## compose

Seeds are split into tokens (`getUserById`, `user_profile` and `user-profile` all become `user profile`), then recombined:

- verbs with nouns: `delete_account` + `user_profile` gives `delete_user` (the target's own verbs first, then `data/verbs.txt`);
- nouns with nouns in the slots the target already uses: `user_profile` + `account_settings` gives `user_settings`, `account_profile`;
- singular and plural: `invoices` gives `invoice`;
- for `-p`, the target's names with common endings from `data/param_tails.txt`: `user` gives `user_id`, `user_token`.

Candidates are written in the target's own style (`kebab-case`, `snake_case` or `camelCase`, whichever its multi-word names use most). The score is `log(1 + min(support))` plus a bonus when the joined word is a known path or parameter, so combinations of the target's most used parts come first. At most 20 candidates share a first token. Pairs that are one word twice (`pay-paypal`, `payment-payments`) and reversals of existing names are skipped.

## neighbours

1. Every word is embedded with [snowflake-arctic-embed-xs](https://huggingface.co/Snowflake/snowflake-arctic-embed-xs) (ONNX, CPU, about 1,000 words/s).
2. A pool of candidate words is embedded once and cached. Vectors are mean-centred and normalised, so thresholds do not depend on the model's geometry.
3. The target's words are grouped by average-linkage clustering on cosine distance (cut 0.8, at least 3 members). Clusters with no close pool words (ID-like junk) are dropped.
4. Each cluster admits the pool words that fall inside it (see width below) and ranks them by `2 · cos(word, centre) − hubness(word) + λ / log(2 + popularity rank)`. Hubness (mean similarity to the word's 10 nearest pool words) keeps generic words from showing up everywhere. λ is 8 for paths and 4 for parameter names.
5. At most `--per-cluster` words come from one cluster.

### Cluster width: `--coverage`

```
centre      c   = norm(mean(members))
member i    s_i = cos(member_i, norm(mean(other members)))     # leave-one-out
threshold       = quantile(s, 1 − coverage)
a pool word w is inside the cluster  ⇔  cos(w, c) ≥ threshold
```

In words: a new word must be at least as typical of the cluster as `coverage` of the cluster's own members are. A tight cluster (`car, motorcycle, bicycle`) admits only close words; a loose one admits more. A higher coverage always gives a superset of a lower one.

| `--coverage` | `car, motorcycle, bicycle` admits |
|---|---|
| 0.5 | 23 words: bike, motorcycles, bikes, cycling, vehicle, ... |
| 0.75 (default) | 61 words: adds harley, suzuki, ... |
| 0.9 | 87 words |

### Your own clusters: `--seeds`

```
$ cat seeds.txt
car, motorcycle, bicycle
invoice payment refund
admin
$ ./wordlist_generator.py -x neighbours --seeds seeds.txt --explain
```

A line with several words is a cluster of its own; single words are clustered automatically. `-d` is optional with `--seeds`; with both, the file's words are added to the target's.

### Pools

| `--pool` | Words | First run |
|---|---|---|
| `raft` (default without `-p`) | 50k bundled raft directories | embeds in ~1 min, ~0.75 GB RAM |
| `params` (default with `-p`) | Assetnote's 100k most common parameter names, case kept | downloads 4.6 MB, embeds in ~2 min |
| `web` | raft + Assetnote httparchive directory segments seen 3+ times + 200k common English words (wordfreq), fused by reciprocal rank | downloads 20 MB, embeds in ~6 min, ~1.4 GB RAM |
| a file path | your own list, most important first | depends on size |

Everything is cached in `--cache-dir` (default `~/.cache/wordlist_generator`). Later runs take a few seconds and stay under 1 GB of RAM. No GPU is used.

## `--explain`

Prints a TSV instead of words:

```
word      score   source      sem     prior_rank  cluster_id  cluster_label           nearest_seed  seed_cos
payments  2.0735  neighbours  0.7086  341         1           payment,invoice,refund  payment       0.9138
```

`source` is `neighbours` or `compose:<rule>`; `sem` is the similarity to the cluster centre; `prior_rank` is the word's position in the pool (lower is more common).

## How well it works

The defaults were tuned by holding out half of the real directories of 9 bug bounty targets (from archived URLs) and checking how many the other half's expansion finds, at the same budget as raft alone:

| List of 2,000 words | Held-out directories found |
|---|---|
| raft top 2,000 | 56.4% |
| raft top 1,500 + 500 neighbours | 56.7% |

So neighbours are about as good as more raft for paths that archives already know, and they are a way to explore the target's topics rather than a replacement for big wordlists. Archived paths are the popular ones, so this test under-measures what expansion is for: target-specific paths nobody has crawled yet. The parameter settings (λ = 4) were chosen by inspection, without a ground-truth set.

## Limits

- Compose recombines blindly; some combinations make no sense. They rank below the target's well-supported parts.
- Neighbours from a popular pool lean towards common words (`next`, `view`).
- The model is English-only; translations and non-ASCII words are not suggested.
- URLScan and OTX return URLs without query strings, so `-p` needs gau's Wayback provider to see parameters.
