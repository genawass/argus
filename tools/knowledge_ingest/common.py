"""Shared helpers for the knowledge-ingest pipeline (TAM-852).

Stdlib only, like tools/session_analysis. Reads the board over the HTTP API with
TAM_API_URL / TAM_API_TOKEN from the environment; the token is never written to disk.
"""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SETTLED = ("review", "done", "cancelled")
SCANNER = "scanner"
KINDS = ("result", "ruled_out", "supersedes")


def get(path, params=None):
    url = os.environ["TAM_API_URL"].rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {os.environ['TAM_API_TOKEN']}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.load(resp)
    return body.get("data", body) if isinstance(body, dict) and "ok" in body else body


def post(path, body):
    url = os.environ["TAM_API_URL"].rstrip("/") + path
    req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {os.environ['TAM_API_TOKEN']}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            out = json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:500]
        raise RuntimeError(f"POST {path} -> {exc.code}: {detail}") from None
    return out.get("data", out) if isinstance(out, dict) and "ok" in out else out


def require_env():
    for var in ("TAM_API_URL", "TAM_API_TOKEN"):
        if not os.environ.get(var):
            sys.exit(f"{var} is not set (see docs/ARGUS.md, Setup)")


def read_json(path, default=None):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else default


def write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")


def norm(text):
    """Whitespace- and case-insensitive form, for checking that a quote is verbatim."""
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


NUM_RE = re.compile(r"(?<![\w.])[-+]?\d+(?:[.,]\d+)*(?:\.\d+)?%?")


def numbers_in(text):
    """Numbers as written, minus trivial ones that appear everywhere (0, 1, 2...)."""
    out = set()
    for m in NUM_RE.findall(text or ""):
        v = m.rstrip("%").replace(",", "")
        try:
            if abs(float(v)) <= 10 and "." not in v:
                continue
        except ValueError:
            continue
        out.add(v)
    return out
