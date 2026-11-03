# Guide

Recipes for using the output with common tools. Only test targets you are allowed to test.

## Content discovery with ffuf

Start with what the target itself uses, then add a general list:

```
$ ./wordlist_generator.py -d example.com -dir > dirs.txt
$ ./wordlist_generator.py -d example.com -dir -x --limit 1000 > new-dirs.txt
$ cat dirs.txt new-dirs.txt raft-large-directories.txt | awk '!seen[$0]++' > wordlist.txt
$ ffuf -u https://example.com/FUZZ -w wordlist.txt -ac
```

`-x` output is ranked, so `head -n` gives the best part when time is short. Keep the order; don't `sort` it.

The same with feroxbuster, which recurses on its own:

```
$ feroxbuster -u https://example.com -w wordlist.txt
```

## Files and backups

```
$ ./wordlist_generator.py -d example.com -f > files.txt
$ ffuf -u https://example.com/FUZZ -w files.txt -mc 200
```

Dotfiles (`.htaccess`, `.env.local`) and years in names (`report-2023.pdf`) are kept.

## Hidden parameters with x8

```
$ ./wordlist_generator.py -d example.com -p --links > seen.txt
$ ./wordlist_generator.py -d example.com -p --links -x --limit 2000 > guessed.txt
$ cat seen.txt guessed.txt > params.txt
$ x8 -u "https://example.com/api/profile" -w params.txt
```

`seen.txt` holds names the target uses somewhere; trying them on other endpoints often finds shared handlers. `guessed.txt` adds names built from them (`account_id` next to `user_id`) and common real-world names close to them.

## Expanding your own words

When you already know a target's domain (cars, payments, healthcare), write the clusters yourself:

```
$ printf 'car, motorcycle, bicycle\ninvoice, payment, refund\n' > seeds.txt
$ ./wordlist_generator.py -x neighbours --seeds seeds.txt --coverage 0.9 --limit 300
```

Raise `--coverage` for more, looser words; lower it for fewer, closer ones. `--explain` shows which cluster and seed each word came from.

## Slow or blocked targets

- gau's providers rate-limit. Exit code 3 means gau returned nothing; wait, or try `gau --providers wayback` yourself to see what it says.
- Behind a WAF, send your session and a proxy: `-H "Cookie: session=..." --proxy http://127.0.0.1:8080`.
- Ctrl-C prints what was collected so far.
