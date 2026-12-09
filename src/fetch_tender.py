"""Download a Prozorro tender with all its context into ./bench/<tenderID>/.

Usage:
    uv run src/fetch_tender.py UA-2026-10-29-013442-a [more tender IDs...]

Layout:
    bench/<tenderID>/
        tender.json         full tender from the public API
        contracts/<id>.json contracts (separate API endpoint)
        plans/<id>.json     procurement plans linked to the tender
        docs/<doc_id>/<n>_<title>   every attached file, all versions
        manifest.jsonl      one line per document version
"""

import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

API = "https://public-api.prozorro.gov.ua/api/2.5"
SITE_API = "https://prozorro.gov.ua/api"
BENCH_DIR = Path("bench")
USER_AGENT = "tender-complaints-bench/0.1"


def http_get(url: str, retries: int = 3) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
            time.sleep(2**attempt)
    raise RuntimeError("unreachable")


def get_json(url: str) -> dict:
    return json.loads(http_get(url))


def resolve_internal_id(tender_ref: str) -> str:
    """Accept either a UA-... tenderID or a 32-hex internal id."""
    if re.fullmatch(r"[0-9a-f]{32}", tender_ref):
        return tender_ref
    summary = get_json(f"{SITE_API}/tenders/{tender_ref}/summary")
    return summary.get("data", summary)["id"]


def iter_documents(node, path: str = ""):
    """Yield (json_path, doc) for every document list anywhere in the tree.

    Covers documents, eligibilityDocuments, financialDocuments,
    qualificationDocuments, etc. on tender, bids, awards, complaints, posts...
    """
    if isinstance(node, dict):
        for key, value in node.items():
            sub = f"{path}.{key}" if path else key
            if key.endswith(("documents", "Documents")) and isinstance(value, list):
                for i, doc in enumerate(value):
                    if isinstance(doc, dict) and "url" in doc:
                        yield f"{sub}[{i}]", doc
            else:
                yield from iter_documents(value, sub)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            yield from iter_documents(item, f"{path}[{i}]")


def classify(root_name: str, json_path: str, doc: dict, tender: dict) -> tuple[str, str]:
    """Return (uploader, stage) for a document."""
    stage = root_name
    for part in ("complaints", "cancellations", "qualifications", "awards", "bids"):
        if re.search(rf"(^|\.){part}\[", json_path):
            stage = part.rstrip("s")
            break

    author = doc.get("author")
    uploader = {
        "tender_owner": "buyer",
        "complaint_owner": "complainant",
        "aboveThresholdReviewers": "amcu",
        "reviewers": "amcu",
        "bots": "bot",
        "auction": "auction",
    }.get(author, author)
    if uploader is None:
        m = re.match(r"bids\[(\d+)\]", json_path)
        if root_name == "tender" and m:
            tenderers = tender["bids"][int(m.group(1))].get("tenderers", [])
            edrpou = tenderers[0]["identifier"]["id"] if tenderers else "?"
            uploader = f"bidder:{edrpou}"
        elif root_name == "tender" and json_path.startswith("documents"):
            uploader = "buyer"
        else:
            uploader = "unknown"
    return uploader, stage


def safe_name(title: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title).strip() or "file"
    return name[:150]


def fetch(tender_ref: str) -> Path:
    internal_id = resolve_internal_id(tender_ref)
    tender = get_json(f"{API}/tenders/{internal_id}")["data"]
    out = BENCH_DIR / tender["tenderID"]
    out.mkdir(parents=True, exist_ok=True)
    (out / "tender.json").write_text(json.dumps(tender, ensure_ascii=False, indent=2))

    # Related objects that live outside the tender document.
    roots: list[tuple[str, dict]] = [("tender", tender)]
    for c in get_json(f"{API}/tenders/{internal_id}/contracts").get("data", []):
        contract = get_json(f"{API}/contracts/{c['id']}")["data"]
        (out / "contracts").mkdir(exist_ok=True)
        (out / "contracts" / f"{c['id']}.json").write_text(
            json.dumps(contract, ensure_ascii=False, indent=2)
        )
        roots.append(("contract", contract))
    for p in tender.get("plans", []):
        try:
            plan = get_json(f"{API}/plans/{p['id']}")["data"]
        except urllib.error.HTTPError as e:
            print(f"  plan {p['id']}: HTTP {e.code}, skipped", file=sys.stderr)
            continue
        (out / "plans").mkdir(exist_ok=True)
        (out / "plans" / f"{p['id']}.json").write_text(
            json.dumps(plan, ensure_ascii=False, indent=2)
        )
        roots.append(("plan", plan))

    # Build manifest; a doc id repeated in one list = multiple versions.
    entries = []
    version_count: dict[str, int] = {}
    for root_name, root in roots:
        for json_path, doc in iter_documents(root):
            doc_id = doc.get("id", hashlib.md5(doc["url"].encode()).hexdigest())
            n = version_count.get(doc_id, 0)
            version_count[doc_id] = n + 1
            uploader, stage = classify(root_name, json_path, doc, tender)
            title = doc.get("title", "file")
            rel_file = Path("docs") / doc_id / f"{n}_{safe_name(title)}"
            entries.append({
                "doc_id": doc_id,
                "version": n,
                "title": title,
                "uploader": uploader,
                "stage": stage,
                "root": root_name,
                "root_id": root["id"],
                "json_path": json_path,
                "author": doc.get("author"),
                "document_type": doc.get("documentType"),
                "document_of": doc.get("documentOf"),
                "date_published": doc.get("datePublished"),
                "date_modified": doc.get("dateModified"),
                "format": doc.get("format"),
                "confidentiality": doc.get("confidentiality"),
                "is_signature": title.lower().endswith(".p7s"),
                "url": doc["url"],
                "file": str(rel_file),
            })

    def download(entry: dict) -> None:
        path = out / entry["file"]
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                data = http_get(entry["url"])
            except urllib.error.HTTPError as e:
                entry["error"] = f"HTTP {e.code}"
                return
            tmp = path.with_suffix(path.suffix + ".part")
            tmp.write_bytes(data)
            tmp.rename(path)
        entry["size"] = path.stat().st_size
        entry["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(download, entries))

    with (out / "manifest.jsonl").open("w") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")

    failed = [e for e in entries if "error" in e]
    print(
        f"{tender['tenderID']} ({internal_id}): {len(entries)} documents, "
        f"{len(failed)} failed -> {out}"
    )
    for e in failed:
        print(f"  FAILED {e['error']}: {e['title']} ({e['json_path']})", file=sys.stderr)
    return out


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    for ref in sys.argv[1:]:
        fetch(ref)


if __name__ == "__main__":
    main()
