"""Bounded PubChem evidence fetch for WorkBuddy's unmatched aqueous solutes."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.parse import quote

import requests

from reagent_identity import ReagentIdentityResolver
from reagent_name_catalog import exact_identity, name_key


LOGGER = logging.getLogger(__name__)
PUBCHEM = "https://pubchem.ncbi.nlm.nih.gov"
GHS_CODE = re.compile(r"^\s*(?:H[234]\d{2}[A-Za-z]{0,2}|EUH\d{3})\b")


def _hazard_statements(sections):
    for section in sections:
        for info in section.get("Information", []):
            if (section.get("TOCHeading") != "GHS Hazard Statements"
                    and info.get("Name") != "GHS Hazard Statements"):
                continue
            for value in info.get("Value", {}).get("StringWithMarkup", []):
                statement = str(value.get("String", ""))
                if GHS_CODE.match(statement):
                    yield statement
        yield from _hazard_statements(section.get("Section", []))


class PureEvidenceLookup:
    def __init__(self, directory: Path, catalog: dict):
        self.directory = directory
        self.catalog = catalog
        self.seen = {}
        self.deadline = None

    def lookup(self, solute: str, raw_cas: str, *, cache_only: bool = False) -> dict | None:
        identity = exact_identity(self.catalog, solute)
        local_cas = (identity or {}).get("cas", "")
        if ReagentIdentityResolver.is_valid_cas(raw_cas) and local_cas and local_cas != raw_cas:
            return None
        cas = local_cas or raw_cas
        by_cas = ReagentIdentityResolver.is_valid_cas(cas)
        solute_key = name_key(solute)
        if not solute_key or (not by_cas and solute_key in {name_key(term) for term in self.catalog.get("ambiguous_terms", {})}):
            return None
        query = cas if by_cas else solute
        cache_key = cas if by_cas else f"name-{sha256(solute_key.encode()).hexdigest()}"
        if cache_key not in self.seen:
            profile = self._load(cache_key, query, by_cas)
            if profile or not cache_only:
                self.seen[cache_key] = profile or self._fetch(query, by_cas, cache_key)
        profile = self.seen.get(cache_key)
        if not profile or not ({solute_key, *(name_key(a) for a in (identity or {}).get("aliases", []))}
                               & {name_key(a) for a in profile["aliases"]}):
            return None
        return {**profile, "name": identity["standard_name"]} if identity else profile

    def _load(self, cache_key: str, query: str, by_cas: bool) -> dict | None:
        try:
            profile = json.loads((self.directory / f"{cache_key}.json").read_text(encoding="utf-8"))
            matches = (profile.get("cas") == query if by_cas else
                       profile.get("lookup_basis") == "name" and name_key(profile.get("lookup_query")) == name_key(query))
            if (matches and profile["evidence"] and profile["aliases"]
                    and datetime.now(timezone.utc) - datetime.fromisoformat(profile["retrieved_at"]) < timedelta(days=30)):
                profile.pop("reviewed_nonhazardous", None)
                return profile
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError):
            LOGGER.warning("WorkBuddy 纯品证据缓存不可用 key=%s", cache_key)
        return None

    def _json(self, path: str, **params) -> dict:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("WorkBuddy 单项补查的批次时间预算已用完")
        response = requests.get(PUBCHEM + path, params=params, timeout=min(3, remaining), allow_redirects=False)
        response.raise_for_status()
        return response.json()

    def _fetch(self, query: str, by_cas: bool, cache_key: str) -> dict | None:
        if self.deadline is None:
            self.deadline = monotonic() + 12
        try:
            data = self._json(f"/rest/pug/compound/name/{quote(query, safe='')}/synonyms/JSON")
            records = data.get("InformationList", {}).get("Information", [])
            if len(records) != 1:
                return None
            aliases = records[0]["Synonym"]
            cid = records[0]["CID"]
            cas_values = {alias for alias in aliases if ReagentIdentityResolver.is_valid_cas(alias)}
            if (by_cas and query not in cas_values) or not isinstance(cid, int) or cid <= 0:
                return None
            record = self._json(f"/rest/pug_view/data/compound/{cid}/JSON", heading="GHS Classification")["Record"]
            statements = list(dict.fromkeys(_hazard_statements(record.get("Section", []))))
            title = record.get("RecordTitle")
            if (record.get("RecordNumber") != cid or not title or not statements
                    or not by_cas and name_key(query) not in {name_key(alias) for alias in [title, *aliases]}):
                return None
            cas = query if by_cas else next(iter(cas_values)) if len(cas_values) == 1 else ""
            profile = {"name": title, "aliases": [title, *aliases], "cas": cas,
                       "lookup_basis": "cas" if by_cas else "name", "lookup_query": query,
                       "source_url": f"{PUBCHEM}/compound/{cid}#section=GHS-Classification",
                       "evidence": "\n".join(statements), "retrieved_at": datetime.now(timezone.utc).isoformat()}
        except (requests.RequestException, TimeoutError, ValueError, TypeError, KeyError, AttributeError):
            LOGGER.info("WorkBuddy 纯品补查未取得可用 GHS 资料 key=%s", cache_key)
            return None

        temporary = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="w", dir=self.directory, delete=False, encoding="utf-8") as output:
                temporary = Path(output.name)
                json.dump(profile, output, ensure_ascii=False)
            temporary.replace(self.directory / f"{cache_key}.json")
        except OSError:
            LOGGER.warning("WorkBuddy 纯品证据保存失败 key=%s", cache_key)
            return None
        finally:
            if temporary and temporary.exists():
                temporary.unlink(missing_ok=True)
        return profile
