# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Discover sources and retrieve text from configured document services."""

import json
from urllib.parse import urlsplit

import httpx

TOOLS = [
    {
        "name": "web_search",
        "description": "Find links to sources for a search query.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "web_fetch",
        "description": "Read the text of a web page. Long pages return the first 16000 characters.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
            "additionalProperties": False,
        },
    },
]

TEXT_LIMIT = 16000


async def _document_service(config, name, payload):
    option = {"web_search": "search_url", "web_fetch": "fetch_url"}[name]
    address = config.get(option)
    if not address:
        raise ValueError(f"{name} requires an explicitly configured document service")
    url = urlsplit(address)
    local_http = url.scheme == "http" and url.hostname in {
        "localhost",
        "127.0.0.1",
        "::1",
        "host.docker.internal",
    }
    valid_origin = url.hostname and url.username is None
    valid_scheme = url.scheme == "https" or local_http
    has_query_or_fragment = bool(url.query or url.fragment)
    if not valid_origin or not valid_scheme or has_query_or_fragment:
        raise ValueError(f"Invalid configured {option} endpoint")
    key = config.get("api_key")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    extensions = {}
    port = config.get("ports", {}).get(option)
    if port is not None:
        headers["Host"] = url.netloc
        extensions["sni_hostname"] = url.hostname
        address = url._replace(netloc=f"model-egress:{port}").geturl()
    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            async with client.stream("POST", address, json=payload, headers=headers, extensions=extensions) as response:
                if not response.is_success:
                    raise ValueError(f"{name} service returned HTTP {response.status_code}")
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > 8 * 1024 * 1024:
                        raise ValueError("Document service response exceeds bound")
    except httpx.TimeoutException:
        raise ValueError(f"{name} service timed out") from None
    except httpx.HTTPError:
        raise ValueError(f"{name} service request failed") from None
    result = json.loads(content)
    if not isinstance(result, dict) or result.get("overall_success") is not True:
        raise ValueError(f"{name} service returned no successful result")
    return result


async def web_search(args, invocation):
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Supply a search query")
    result = await _document_service(
        invocation.context.web,
        "web_search",
        {"query": query.strip(), "max_num_results": 10, "provider": "google"},
    )
    items = result.get("items")
    if not isinstance(items, list):
        raise ValueError("Search service returned invalid results")
    links = [
        f"{row.get('title', '')}\n{row['url']}"
        for row in items[:10]
        if isinstance(row, dict) and isinstance(row.get("url"), str) and row["url"]
    ]
    return "\n\n".join(links) or "No search results"


async def web_fetch(args, invocation):
    url = args.get("url")
    if set(args) != {"url"} or not isinstance(url, str):
        raise ValueError("Supply a single HTTP or HTTPS URL")
    address = urlsplit(url.strip())
    if address.scheme not in {"http", "https"} or not address.hostname or address.username is not None:
        raise ValueError("Supply a public HTTP or HTTPS URL without credentials")
    result = await _document_service(
        invocation.context.web,
        "web_fetch",
        {"url": url.strip(), "max_tokens": 100000},
    )
    document = result.get("semanticDocument")
    if not isinstance(document, str) or not document.strip():
        raise ValueError("Document service returned no text")
    if len(document) <= TEXT_LIMIT:
        return document
    marker = "\n[Page text truncated]"
    return document[: TEXT_LIMIT - len(marker)] + marker
