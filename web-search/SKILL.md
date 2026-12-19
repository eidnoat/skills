---
name: web-search
description: Search the web for current information, news, and research sources. Use when you need web results, snippets, or page content for one or more queries.
---

# Web search

Run `scripts/web_search.py` from this skill directory. It needs Python 3.11 or newer and uses only the standard library.

## Usage

```bash
python3 scripts/web_search.py search --query "your search query"
python3 scripts/web_search.py search --queries "first query" "second query"
```

Common options for `search`:

- `--num-results N`: 1 to 20, default 10.
- `--include-content`: include page text when available.
- `--recency day|week|month|year`: only recent results.
- `--include-domain DOMAIN` / `--exclude-domain DOMAIN`: domain filters, repeatable.
- `--category`: one of `general`, `news`, `finance`, `research_paper`, `company`, `people`, `personal_site`, `financial_report`.

