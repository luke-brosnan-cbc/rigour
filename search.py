"""Cheap prior-art search: public APIs, no LLM. Each source returns hits as {source, title, url, text}.

    py search.py "lag-augmented local projections python"

Keys are optional and come from environment variables only: S2_API_KEY (Semantic Scholar),
OPENALEX_API_KEY (OpenAlex, which needs a key for more than a few calls a day) and GITHUB_TOKEN.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

STOP = set("a an and are as at be by for from in into is it of on or the to with without using via its this that "
           "python package tool tools library small new open".split())
AGENT = {"User-Agent": "rigour-prior-art-check"}


def keywords(text: str, n: int = 6) -> list[str]:
    """The first n content words of a title, in order."""
    seen = []
    for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9+-]*", text):
        if w.lower() not in STOP and len(w) > 2 and w.lower() not in (s.lower() for s in seen):
            seen.append(w)
    return seen[:n]


def get(url: str, headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, headers={**AGENT, **(headers or {})})
    for wait in (2, 4, 8, 0):  # exponential backoff on 429, as the Semantic Scholar and arXiv terms ask
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 or not wait:
                raise
            time.sleep(wait)


def narrowing(fetch, words: list[str], k: int, start: int) -> list[dict]:
    """AND-style search: drop keywords from the end until something matches, down to three."""
    for n in range(min(start, len(words)), 2, -1):  # stop at 3: two words match almost anything
        if hits := fetch(words[:n], k):
            return hits
    return []


def arxiv(words: list[str], k: int) -> list[dict]:
    q = " AND ".join(f"all:{w}" for w in words)
    xml = get("https://export.arxiv.org/api/query?" + urllib.parse.urlencode({"search_query": q, "max_results": k}))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    return [{"source": "arxiv", "title": " ".join(e.findtext("a:title", "", ns).split()),
             "url": e.findtext("a:id", "", ns), "text": " ".join(e.findtext("a:summary", "", ns).split())}
            for e in ET.fromstring(xml).findall("a:entry", ns)]


def semantic_scholar(words: list[str], k: int) -> list[dict]:
    key = os.environ.get("S2_API_KEY")
    data = json.loads(get("https://api.semanticscholar.org/graph/v1/paper/search?" + urllib.parse.urlencode(
        {"query": " ".join(words), "limit": k, "fields": "title,abstract,url,year"}), {"x-api-key": key} if key else None))
    return [{"source": "semantic_scholar", "title": p.get("title") or "", "url": p.get("url") or "",
             "text": p.get("abstract") or ""} for p in data.get("data") or []]


def openalex(words: list[str], k: int) -> list[dict]:
    params = {"search": " ".join(words), "per-page": k}
    if os.environ.get("OPENALEX_API_KEY"):
        params["api_key"] = os.environ["OPENALEX_API_KEY"]
    data = json.loads(get("https://api.openalex.org/works?" + urllib.parse.urlencode(params)))
    out = []
    for w in data.get("results") or []:
        inv = w.get("abstract_inverted_index") or {}  # OpenAlex stores abstracts as word -> positions
        text = " ".join(word for _, word in sorted((i, word) for word, pos in inv.items() for i in pos))
        out.append({"source": "openalex", "title": w.get("title") or "", "url": w.get("id") or "", "text": text})
    return out


def github(words: list[str], k: int) -> list[dict]:
    token = os.environ.get("GITHUB_TOKEN")
    data = json.loads(get("https://api.github.com/search/repositories?" + urllib.parse.urlencode(
        {"q": " ".join(words), "per_page": k, "sort": "stars"}),
        {"Authorization": f"Bearer {token}"} if token else None))
    return [{"source": "github", "title": r["full_name"], "url": r["html_url"],
             "text": f"{r.get('description') or ''} ({r.get('stargazers_count', 0)} stars, {r.get('language') or '?'})"}
            for r in data.get("items") or []]


def pypi(words: list[str], k: int) -> list[dict]:
    """Check PyPI JSON metadata for candidate package names built from the query words."""
    # shortcut: PyPI has no unauthenticated JSON search API; probe likely slugs from the first words
    low = [re.sub(r"[^a-z0-9-]+", "", w.lower()) for w in words[:3] if len(w) > 2]
    slugs = list(dict.fromkeys([*low, *(f"{a}-{b}" for a, b in zip(low, low[1:])),
                                *(f"py{w}" for w in low[:2]), *(f"{w}-py" for w in low[:2])]))
    out = []
    for slug in slugs:
        if len(out) >= k or not slug:
            break
        try:
            info = json.loads(get(f"https://pypi.org/pypi/{urllib.parse.quote(slug)}/json")).get("info") or {}
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        out.append({"source": "pypi", "title": info.get("name") or slug,
                    "url": info.get("project_url") or f"https://pypi.org/project/{slug}/",
                    "text": f"{info.get('summary') or ''} (v{info.get('version') or '?'})"})
    return out


def cran(words: list[str], k: int) -> list[dict]:
    data = json.loads(get("https://r-universe.dev/api/search?" + urllib.parse.urlencode({"q": " ".join(words), "limit": k})))
    return [{"source": "cran", "title": p.get("Package") or "",
             "url": f"https://cran.r-project.org/package={p['Package']}" if p.get("_user") == "cran"
                    else f"https://{p.get('_user', 'r-universe')}.r-universe.dev/{p.get('Package', '')}",
             "text": f"{p.get('Title') or ''}. {p.get('Description') or ''}"}
            for p in data.get("results") or [] if p.get("Package")]


def huggingface(words: list[str], k: int) -> list[dict]:
    data = json.loads(get("https://huggingface.co/api/models?" + urllib.parse.urlencode({"search": " ".join(words), "limit": k})))
    return [{"source": "huggingface", "title": m.get("id") or "", "url": f"https://huggingface.co/{m['id']}",
             "text": f"{m.get('pipeline_tag') or 'model'} ({m.get('downloads', 0)} downloads, {m.get('likes', 0)} likes)"}
            for m in data if isinstance(m, dict) and m.get("id")]


SOURCES = {"arxiv": lambda w, k: narrowing(arxiv, w, k, 4), "semantic_scholar": semantic_scholar, "openalex": openalex,
           "github": lambda w, k: narrowing(github, w, k, 3), "pypi": pypi, "cran": cran, "huggingface": huggingface}


def search(query: str, sources: list[str] | None = None, k: int = 5) -> list[dict]:
    """Top k hits per source. A source that fails (rate limit, no network) is skipped, never fatal."""
    words, hits = keywords(query), []
    for name in ["arxiv", "semantic_scholar", "github", "pypi", "cran", "huggingface"] if sources is None else sources:  # [] turns the search off
        try:
            hits += SOURCES[name](words, k)
        except Exception as e:  # noqa: BLE001  a cheap pre-check must not stop a run
            print(f"  prior-art search: {name} skipped ({type(e).__name__}: {e})", file=sys.stderr)
    for h in hits:
        h["text"] = h["text"][:600]
    return hits


if __name__ == "__main__":
    assert keywords("A Python package for shift-share (Bartik) regressions") == ["shift-share", "Bartik", "regressions"]
    for h in search(" ".join(sys.argv[1:]) or "lag-augmented local projections"):
        print(f"[{h['source']}] {h['title']}  {h['url']}\n    {h['text'][:300]}")
