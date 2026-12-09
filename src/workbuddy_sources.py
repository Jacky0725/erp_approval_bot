"""Deterministic source receipts; never attribute a whole search to every URL."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from urllib.parse import urlsplit, urlunsplit

CAS = re.compile(r"(?<!\d)\d{2,7}-\d{2}-\d(?!\d)")


def canonical_url(value: str) -> str:
    try:
        p = urlsplit(str(value).strip())
        if p.scheme not in {"http", "https"} or not p.hostname or p.username or p.password:
            return ""
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))
    except ValueError:
        return ""


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value))).casefold()


def decoded_text(value, depth=0) -> str:
    if depth > 6:
        return ""
    if isinstance(value, list):
        return "\n".join(decoded_text(v, depth+1) for v in value)
    if isinstance(value, dict):
        return "\n".join(decoded_text(value[k], depth+1) for k in ("text", "content", "output") if k in value)
    if not isinstance(value, str):
        return ""
    try:
        loaded = json.loads(value)
    except ValueError:
        # Legacy receipts truncated the JSON wrapper. Recover only its text
        # string prefix, never synthesize omitted page content.
        m = re.search(r'"text"\s*:\s*"', value) if value.lstrip().startswith(("{", "[")) else None
        if m:
            tail = value[m.end():]
            end = re.search(r'(?<!\\)"', tail)
            tail = tail[:end.start()] if end else tail
            while tail.endswith("\\"):
                tail = tail[:-1]
            try:
                return json.loads('"'+tail+'"')
            except ValueError:
                return ""
        return value
    return decoded_text(loaded, depth+1)


def _record(url: str, title: str, body: str) -> dict | None:
    normalized = canonical_url(url)
    if not normalized or not body.strip():
        return None
    original_length = len(body)
    body = body[:12000]
    return {"source_id": "src_"+hashlib.sha256((normalized+"\n"+body).encode()).hexdigest()[:20],
            "url": url.strip(), "canonical_url": normalized, "title": title.strip(), "text": body,
            "cas_numbers": sorted(set(CAS.findall(title+" "+body))),
            **({"retention_truncated": True, "original_text_length": original_length} if original_length > len(body) else {})}


def split_sources(output, tool="", request_url="") -> list[dict]:
    metadata = output
    for _ in range(2):
        if not isinstance(metadata, str):
            break
        try: metadata = json.loads(metadata)
        except ValueError: break
    if tool == "WebFetch" and not request_url and isinstance(metadata, dict):
        request_url = str(metadata.get("url") or metadata.get("source_url") or "")
    final_url = str(metadata.get("final_url") or "") if tool == "WebFetch" and isinstance(metadata, dict) else ""
    text = decoded_text(output)
    headings = list(re.finditer(r"(?m)^##\s+\d+\.\s+\[([^\n]+?)\]\(", text))
    sources = []
    for n, heading in enumerate(headings):
        start, level, pos = heading.end(), 1, heading.end()
        while pos < len(text) and text[pos] != "\n" and level:
            if text[pos] == "(": level += 1
            elif text[pos] == ")": level -= 1
            pos += 1
        if level:
            continue
        url = text[start:pos-1]
        stop = headings[n+1].start() if n+1 < len(headings) else len(text)
        body = text[pos:stop]
        body = re.sub(r"(?m)^\*\*URL:\*\*.*$", "", body)
        body = re.sub(r"\n\s*---+\s*$", "", body).strip()
        record = _record(url, heading[1], body)
        if record:
            sources.append(record)
    if headings:
        return sources
    # Fetch output needs an explicit request URL or a single explicit URL
    # declaration. A bag of reference URLs cannot identify a page.
    declared = re.findall(r"(?im)^(?:\*\*)?(?:URL|Source URL)(?::\*\*|\*\*:|:)\s*(https?://\S+)", text)
    url = request_url or (declared[0] if len(set(declared)) == 1 else "")
    if not url:
        urls = re.findall(r'https?://[^\s<>"\\]+', text)
        if tool == "WebFetch" and len(set(urls)) == 1:
            url = urls[0]
    record = _record(final_url or url, "", text)
    if record and request_url and canonical_url(request_url) != record["canonical_url"]:
        record["requested_url"] = request_url
    return [record] if record else []


def source_index(trace: list[dict]) -> list[dict]:
    records = {}
    for entry in trace:
        sources = entry.get("source_records")
        if not isinstance(sources, list):
            sources = split_sources(entry.get("output", ""), entry.get("tool", ""), entry.get("request_url", ""))
        for source in sources:
            if not isinstance(source, dict):
                continue
            checked = _record(str(source.get("url", "")), str(source.get("title", "")), str(source.get("text", "")))
            if checked:
                if source.get("retention_truncated"):
                    checked["retention_truncated"] = True
                    checked["original_text_length"] = source.get("original_text_length")
                if canonical_url(source.get("requested_url", "")):
                    checked["requested_url"] = source["requested_url"]
                records[checked["source_id"]] = checked
    return list(records.values())


def resolve_source(index: list[dict], reference: dict) -> list[dict]:
    sid = reference.get("source_id")
    if sid:
        return [s for s in index if s["source_id"] == sid]
    url = canonical_url(reference.get("source_url", ""))
    return [s for s in index if url and url in {s["canonical_url"],canonical_url(s.get("requested_url", ""))}]


def source_cas(source: dict) -> str:
    # Mixed-entity pages cannot establish a unique identity automatically.
    values = source.get("cas_numbers", [])
    return values[0] if len(values) == 1 else ""


def _identity_name_match(source: dict, name: str) -> bool:
    # Do not bind ethanol to phenylethanol, or a solvent mentioned under uses
    # to the product that owns the page's CAS.
    text = source["title"]+" "+re.split(
        r"相关推荐|推荐产品|相关产品|物理化学性质|理化性质|溶解性|溶解度|用途|应用|Recommended products|Related products|Solubility",
        source["text"],maxsplit=1,flags=re.I)[0]
    text = unicodedata.normalize("NFKC",text).casefold()
    literal = r"\s*".join(re.escape(c) for c in name)
    return bool(re.search(r"(?<![A-Za-z0-9\u4e00-\u9fff])"+literal+
                          r"(?:(?![A-Za-z0-9\u4e00-\u9fff])|(?=的|等))",text))


def bind_identity(assessment: dict, record: dict, local: dict | None, index: list[dict]) -> tuple[dict, str]:
    a = dict(assessment)
    if a.get("status") not in {"verified", "input_only"}:
        return a, "unchanged"
    if local and a.get("source_ref") == "local_identity":
        a.update(status="verified",source_url=local.get("source_url", ""), verified_cas=local.get("cas", ""),
                 verified_name=local.get("standard_name", ""), verification_basis="verified_local")
        a.setdefault("model_identity_reason",a.get("reason", ""))
        a["reason"] = "程序按身份查询名匹配已核验本地资料；ERP原名与等级/纯度信息保留。"
        return a, "verified_local"
    from workbuddy_identity import identity_query_name
    from reagent_identity import ReagentIdentityResolver
    query = identity_query_name(record.get("试剂名称", ""))["query_name"]
    names = {normalize_text(query)}
    # Bilingual ERP names preserve both original parts, without inventing a translation.
    names.update(normalize_text(v) for v in re.findall(r"[（(]([^()（）]+)[)）]", query))
    erp_cas = str(record.get("CAS号") or "")
    cas = erp_cas if ReagentIdentityResolver.is_valid_cas(erp_cas) else str(a.get("verified_cas") or "")
    direct = resolve_source(index, a)
    matches = []
    for s in index:
        c = source_cas(s)
        if not c or not ReagentIdentityResolver.is_valid_cas(c) or cas and c != cas:
            continue
        named = any((len(n) >= 3 or bool(re.fullmatch(r"[\u4e00-\u9fff]{2}",n)))
                    and _identity_name_match(s,n) for n in names)
        if named or (ReagentIdentityResolver.is_valid_cas(erp_cas) and c == erp_cas) or (
                s in direct and a.get("status") == "verified" and a.get("source_ref") != "local_identity" and c == cas):
            matches.append(s)
    if not matches or len({source_cas(s) for s in matches}) != 1:
        return a, "source_unbound"
    chosen = next((s for s in matches if s in direct), matches[0])
    proposed_name = str(a.get("verified_name") or "")
    if proposed_name and normalize_text(proposed_name) not in normalize_text(chosen["title"]+" "+chosen["text"]):
        proposed_name = chosen["title"] if ReagentIdentityResolver.is_valid_cas(erp_cas) else query
    a.pop("source_ref", None)
    a.setdefault("model_identity_reason",a.get("reason", ""))
    a.update(status="verified", searched=True, verification_basis="verified_web", source_id=chosen["source_id"],
             source_url=chosen["url"], verified_cas=source_cas(chosen), verified_name=proposed_name or query,
             reason="程序复用已完成工具输出中的独立来源条目核对名称/CAS；未新增联网请求。")
    return a, "actual_source_receipt"


def segments(fact: dict) -> list[str]:
    values = fact.get("quotes")
    if values is None:
        values = re.split(r"\s*(?:\.{3,}|…+)\s*", str(fact.get("quote") or ""))
    return [v.strip() for v in values[:20] if isinstance(v, str) and len(v.strip()) >= 4] if isinstance(values, list) else []


def locate(source: dict, fragment: str) -> dict | None:
    text, chars, offsets = source["text"], [], []
    for pos, char in enumerate(text):
        for normalized in unicodedata.normalize("NFKC", char).casefold():
            if not normalized.isspace():
                chars.append(normalized)
                offsets.append(pos)
    needle = normalize_text(fragment)
    normalized = "".join(chars)
    start = normalized.find(needle) if needle else -1
    while start >= 0:
        lo, hi = offsets[start], offsets[start+len(needle)-1]+1
        left = lo > 0 and bool(re.fullmatch(r"[A-Za-z0-9]",text[lo-1])) and bool(re.match(r"[A-Za-z0-9]",text[lo:hi]))
        right = hi < len(text) and bool(re.fullmatch(r"[A-Za-z0-9]",text[hi])) and bool(re.search(r"[A-Za-z0-9]$",text[lo:hi]))
        if not left and not right:
            return {"source_id":source["source_id"],"source_url":source["url"],"quote":text[lo:hi],
                    "start":lo,"end":hi,"basis":"verified_fragment"}
        start = normalized.find(needle,start+1)
    return None


def rule_atoms(source: dict) -> list[dict]:
    text = source["text"]
    atoms = []
    for m in re.finditer(r"(?<![A-Za-z0-9])H\s*\d{3}(?![A-Za-z0-9])|(?<![A-Za-z0-9])R\s*\d{1,2}(?:\s*/\s*\d{1,2})*(?![A-Za-z0-9])", text, re.I):
        context = text[max(0,m.start()-35):min(len(text),m.end()+25)]
        if re.search(r"(?:不含|不适用|不包括|not\s+(?:applicable|classified)|without)\s*[:：]?\s*"+re.escape(m[0]), context, re.I):
            continue
        if re.search(r"(?i)(?:\bno|\bwithout|does\s+not\s+(?:contain|include)|not\s+(?:classified(?:\s+(?:as|under))?|applicable)|不含|不包含)\s*[:：]?\s*$",text[max(0,m.start()-50):m.start()]):
            continue
        if re.match(r"(?i)\s*[:：]?\s*(?:不适用|not\s+(?:applicable|assigned))",text[m.end():m.end()+30]):
            continue
        atoms.append({"source_id":source["source_id"],"source_url":source["url"],"quote":m[0],
                      "start":m.start(),"end":m.end(),"basis":"source_code"})
    numeric = re.compile(r"(?i)(?:闪点|flash\s*point)\s*[:=约]?\s*[<>≤≥]?\s*-?\d+(?:\.\d+)?\s*(?:°C|℃|°F|℉)"
        r"|(?:LD50|LC50)(?:(?!LD50|LC50|LDLo|TDLo)[^;；。\n]){0,65}?"
        r"[<>≤≥]?\s*\d[\d,.]*\s*(?:ug/kg|mg/kg|g/kg|mg/L|mg/m3|ppm)")
    previous_end = 0
    for m in numeric.finditer(text):
        prefix = max(previous_end,m.start()-30) if re.match(r"(?i)L[DC]50",m[0]) else m.start()
        tail = text[m.end():m.end()+35]
        boundary = re.search(r"(?i)LD50|LC50|LDLo|TDLo|[;；。\n]",tail)
        end = m.end()+(boundary.start() if boundary else len(tail))
        atoms.append({"source_id":source["source_id"],"source_url":source["url"],"quote":text[prefix:end],
                      "start":prefix,"end":end,"basis":"source_numeric_context"})
        previous_end = m.end()
    return atoms[:60]
