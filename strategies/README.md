# Your own strategies (paper only)

* **No code:** Strategies › New strategy in the dashboard. Saved as `config/strategies/<name>.json`.
* **Python:** `python -m hlcarry strategy new my-idea` creates `strategies/user/my_idea.py` from
  `_template.py`. The paper loop picks it up within 30 s as its own book and reloads it when you save.

A strategy file may import only math, statistics, collections, dataclasses, typing,
itertools, functools, datetime, random and `hlcarry.strategies`. It trades only through
`ctx` (paper executor + risk engine + kill switch). If it raises, only its book is
disabled; the error is in the Activity log. The API is documented in
`hlcarry/strategies/base.py`. This is a guard against mistakes, not a sandbox for
untrusted code: only run files you wrote or read.

`python -m hlcarry strategy check strategies/user/my_idea.py` checks a file without running the loop.
