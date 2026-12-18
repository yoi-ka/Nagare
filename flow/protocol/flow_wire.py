"""Pure batchexecute URL/body builder and Wiz token extractor for flow.google.com."""

import json
import re
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

_ORIGIN = "https://flow.google.com"
_BATCHEXECUTE = f"{_ORIGIN}/_/AiSandboxAngularFrontend/data/batchexecute"
_reqid = 1000 + secrets.randbelow(9000)


@dataclass(frozen=True)
class Tokens:
    at: str
    fsid: str | None = None
    bl: str | None = None


def extract_wiz_token(text: str, key: str) -> str | None:
    match = re.search(rf'"{key}":"([^"]*)"', text)
    return match.group(1) if match else None


def build_rpc_url_and_body(
    rpcid: str,
    tokens: Tokens,
    payload: list[Any] | None = None,
    *,
    source_path: str = "/",
    hl: str = "en",
) -> tuple[str, str]:
    """Build batchexecute URL and form-encoded body."""
    global _reqid
    _reqid += 100_000
    query = {
        "rpcids": rpcid,
        "source-path": source_path,
        "bl": tokens.bl,
        "f.sid": tokens.fsid,
        "hl": hl,
        "_reqid": str(_reqid),
        "rt": "c",
    }
    inner_json = (
        json.dumps(payload, separators=(",", ":")) if payload is not None else "[]"
    )
    body = urlencode(
        {"f.req": json.dumps([[[rpcid, inner_json, None, "generic"]]]), "at": tokens.at}
    )
    url = f"{_BATCHEXECUTE}?{urlencode({k: v for k, v in query.items() if v is not None})}"
    return url, body
