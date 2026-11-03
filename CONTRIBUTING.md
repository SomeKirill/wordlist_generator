# Contributing

## Setup

```
$ python3 -m venv .venv
$ .venv/bin/pip install -r requirements-dev.txt -r requirements-semantic.txt
```

Python 3.11 or newer. The tests run on 3.11 to 3.14.

## Tests

```
$ .venv/bin/python -m pytest tests
```

The suite needs no network and no model: page fetching runs against local aiohttp servers, gau is replaced by small shell scripts, and the semantic code runs with a fake encoder. One test uses the real model and is off by default:

```
$ WG_SEMANTIC_TESTS=1 .venv/bin/python -m pytest tests -k real_model
```

## Layout

| File | What it does |
|------|--------------|
| `wordlist_generator.py` | CLI, gau handling, fetching and parsing pages, the extract modes, filters |
| `expand.py` | `-x compose` and merging, standard library only |
| `semantic.py` | `-x neighbours`: ONNX encoder, pool cache, clustering, cluster width |
| `data/` | verbs and parameter endings used by compose |
| `denylists/`, `*_extensions.txt` | data files, see [docs/usage.md](docs/usage.md) |
| `tests/` | pytest suite |

`wordlist_generator.py` imports `expand` and `semantic` only when `-x` is used, so the base tool needs nothing beyond `requirements.txt`.

Page parsing uses worker processes started with `spawn`. A script that imports the module and calls `scrape()` must keep its own work under `if __name__ == "__main__":`, or every worker re-runs it.

## Changes

- Keep stdout for the wordlist only; logs go to stderr.
- Add a test for every bug fix and every new filter rule, including a test that real words survive it.
- Run the tests on the oldest supported Python (3.11) before sending a pull request.
